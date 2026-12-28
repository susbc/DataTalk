"""
SQLite 数据库客户端（应用存储唯一后端，替代已移除的 MySQL 客户端）
负责元数据存储、历史记录管理；应用表与业务表同处一个嵌入式 SQLite 文件库。

设计决策（spec §5.1/§5.2/§5.3，Task 2）：
- 引擎：create_engine("sqlite:///<path>", connect_args={"check_same_thread": False})。
  文件库用 NullPool（每次 checkout 新建连接、归还即关闭）——嵌入式单文件库并发低，
  避免池化连接残留 progress_handler/interrupt 状态；:memory: 用 StaticPool 保持单连接。
  每连接 PRAGMA foreign_keys=ON（user_feedback→history 的 ON DELETE CASCADE 依赖它）。
- 初始化：6 应用表 DDL 内联幂等创建（逐字镜像 data/seed_history.sql 的 canonical DDL，
  索引名按表命名空间化）。种子加载**原子**（complete_statement 切分 + 事务内逐句执行，
  失败整体回滚）＋**收敛完成门**（history 空/缺→重种子，业务表全缺→重种子；
  PRAGMA user_version 完成标记防已初始化库重放）——中途失败重试必收敛 50/30（spec §5.2）。
- 事务：pysqlite 驱动默认隔离级别会绕过事务 DDL；connect 事件置 isolation_level=None
  并由 SQLAlchemy begin 事件显式 BEGIN（官方 transactional-DDL recipe），DDL/DML 同事务。
- 超时看门狗（Q4）：SQLite 无 MAX_EXECUTION_TIME hint；execute_query_limited 用
  threading.Timer 调 Connection.interrupt + progress_handler 双保险实现 timeout_ms；
  仅精确匹配 sqlite3.OperationalError("interrupted") 才转超时异常；fire_lock+active
  标志杜绝 Timer 迟发射 interrupt 污染后续语句。默认预算惰性读取
  config.SQL_QUERY_TIMEOUT_MS（不改构造签名），失败回退 10s。
- :memory:（StaticPool 单共享连接）：per-client RLock 序列化全部 DB 访问，防并发死锁；
  文件库 NullPool 保持并发 checkout 不受影响。
- database 属性＝"main"（SQLite 真实 schema 名；spec §5.3 allowed_schemas 按 main 处理）。
- get_table_schema/get_column_schema 共用 sqlite_master + pragma_table_info，仅返回
  业务表（排除应用表，**大小写归一**——SQLite 标识符 ASCII 大小写不敏感），
  供安全边界（Task 4）；返回键形与迁移前客户端对齐。
- ON UPDATE CURRENT_TIMESTAMP 已去除：所有应用 UPDATE 显式置 updated_at（行为不变）。
"""
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Lock, RLock, Timer
from time import monotonic
from typing import Any, Dict, List, Optional

from loguru import logger
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError
from sqlalchemy.pool import NullPool, StaticPool
from sqlglot import exp, parse_one

from ..config_validation import validate_history_max_records
from ..database_id import database_id_type, decode_database_id
from ..sql.preflight import ExplainDeadlineExceeded, run_with_wall_clock_deadline
from ..sqlite_tables import HISTORY_TABLES, SQLITE_APP_TABLES, SQLITE_KEY_KIND, annotate_column_key
from ..utils.log_sanitizer import log_safe_exception, text_fingerprint
from ..utils.result_columns import unique_column_names
from .proof import (
    GovernedHistoryFinalization,
    GovernedHistorySave,
    HistoryMutationProof,
    HistoryProofVerifier,
)

_SEMANTIC_CONTENT_SHA256 = re.compile(r"[0-9a-f]{64}")
_HISTORY_GOVERNANCE_COLUMNS = (
    ("semantic_datasource", "TEXT"),
    ("semantic_dialect", "TEXT"),
    ("semantic_version", "TEXT"),
    ("semantic_content_sha256", "TEXT"),
    ("governance_validated", "INTEGER NOT NULL DEFAULT 0"),
)
# SQLite 索引名全库唯一：沿用 Task 1 命名空间化后的名字（<table>_<源索引名>）。
_GOVERNED_FEW_SHOT_INDEX = "sql_generation_history_idx_governed_few_shot"
_DUPLICATE_SCHEMA_MARKERS = ("duplicate column name", "already exists")

_BUSINESS_TABLES = frozenset(
    (
        "users", "transaction_record", "user_account", "risk_blacklist",
        "prediction_results", "account_freeze_log", "daily_account_check",
        "fee_rate_config",
    )
)
_SEED_DIR = Path(__file__).resolve().parents[2] / "data"
_DEFAULT_QUERY_TIMEOUT_MS = 10_000
# 种子完成标记（PRAGMA user_version）：已初始化库跳过重种子；全 wipe 库按状态门重新收敛。
_SEED_VERSION = 1

# 应用表以 data/seed_history.sql 为基础，历史表额外区分活体库和本地知识库来源。
# sql_dialect 新行默认 'sqlite'；索引名按表命名空间化。
# 表与索引分两阶段执行（先建表→列迁移→再建索引）：MySQL 的 CREATE TABLE IF NOT EXISTS
# 对已存在旧表整体 no-op（内联 INDEX 子句不执行），SQLite 独立 CREATE INDEX 若先于
# 治理列迁移会因缺列失败，故索引必须在 _migrate_history_schema 之后创建。
_APP_TABLE_DDL = (
    """
    CREATE TABLE IF NOT EXISTS sql_generation_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT,
        user_query TEXT NOT NULL,
        generated_sql TEXT,
        sql_dialect TEXT DEFAULT 'sqlite',
        semantic_datasource TEXT,
        semantic_dialect TEXT,
        semantic_version TEXT,
        semantic_content_sha256 TEXT,
        governance_validated INTEGER NOT NULL DEFAULT 0,
        validation_status TEXT DEFAULT 'pending',
        validation_error TEXT,
        execution_status TEXT DEFAULT 'pending',
        execution_error TEXT,
        execution_result TEXT,
        matched_knowledge TEXT,
        retrieval_query TEXT,
        feedback_score INTEGER,
        feedback_comment TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        is_live_target INTEGER,
        target_database_id TEXT,
        target_database_id_type TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        history_id INTEGER NOT NULL,
        feedback_type TEXT NOT NULL,
        feedback_content TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (history_id) REFERENCES sql_generation_history (id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS table_schema (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        table_name TEXT NOT NULL,
        table_comment TEXT,
        properties TEXT,
        database_name TEXT DEFAULT 'text2sql_db',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT uk_table_name UNIQUE (table_name, database_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS column_schema (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        table_id INTEGER NOT NULL,
        column_name TEXT NOT NULL,
        column_type TEXT NOT NULL,
        is_nullable INTEGER DEFAULT 1,
        is_primary_key INTEGER DEFAULT 0,
        column_comment TEXT,
        default_value TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_metadata (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL,
        node_type TEXT NOT NULL,
        node_label TEXT NOT NULL,
        description TEXT,
        properties TEXT,
        related_tables TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS retrieval_terms (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        term TEXT NOT NULL,
        node_id TEXT NOT NULL,
        term_type TEXT,
        weight REAL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
)

# 12 条命名空间化索引（canonical，镜像 seed_history.sql）；列迁移完成后幂等创建。
_APP_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS sql_generation_history_idx_created_at "
    "ON sql_generation_history (created_at)",
    "CREATE INDEX IF NOT EXISTS sql_generation_history_idx_execution_status "
    "ON sql_generation_history (execution_status)",
    "CREATE INDEX IF NOT EXISTS sql_generation_history_idx_governed_few_shot "
    "ON sql_generation_history (governance_validated, semantic_datasource, "
    "semantic_dialect, semantic_version, semantic_content_sha256, "
    "validation_status, execution_status, created_at)",
    "CREATE INDEX IF NOT EXISTS sql_generation_history_idx_session "
    "ON sql_generation_history (session_id)",
    "CREATE INDEX IF NOT EXISTS sql_generation_history_idx_validation_status "
    "ON sql_generation_history (validation_status)",
    "CREATE INDEX IF NOT EXISTS user_feedback_idx_history_id "
    "ON user_feedback (history_id)",
    "CREATE INDEX IF NOT EXISTS column_schema_idx_table_id ON column_schema (table_id)",
    "CREATE INDEX IF NOT EXISTS knowledge_metadata_idx_node_label "
    "ON knowledge_metadata (node_label)",
    "CREATE INDEX IF NOT EXISTS knowledge_metadata_idx_node_type "
    "ON knowledge_metadata (node_type)",
    "CREATE INDEX IF NOT EXISTS knowledge_metadata_idx_related_tables "
    "ON knowledge_metadata (related_tables)",
    "CREATE INDEX IF NOT EXISTS retrieval_terms_idx_node_id ON retrieval_terms (node_id)",
    "CREATE INDEX IF NOT EXISTS retrieval_terms_idx_term ON retrieval_terms (term)",
)


class QueryTimeoutExceeded(TimeoutError):
    """查询超过 wall-clock 预算，被看门狗 interrupt 取消。"""


def _enable_foreign_keys(dbapi_connection, _connection_record) -> None:
    """每个新建 DBAPI 连接：开启外键 + 置 DBAPI autocommit（SQLAlchemy 显式驱动 BEGIN）。

    isolation_level=None 关闭 pysqlite 隐式事务（否则 DDL 自动提交、无法整体回滚），
    配合 _begin_transaction 实现事务 DDL（SQLAlchemy 官方 pysqlite recipe）。
    PRAGMA foreign_keys 须在事务外设置，connect 事件时机满足。
    """
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def _begin_transaction(conn) -> None:
    """SQLAlchemy begin 事件：显式 BEGIN（DBAPI autocommit 下由 SQLAlchemy 掌控事务）。"""
    conn.exec_driver_sql("BEGIN")


def _has_sql_content(statement: str) -> bool:
    """判断语句是否含可执行内容（仅用于跳过纯注释片段；不改动执行文本）。"""
    return bool(re.sub(r"--[^\n]*", "", statement).strip())


def _split_sql_script(script: str) -> List[str]:
    """用 sqlite3.complete_statement 正确切分多语句 SQL 脚本。

    SQLite 自身 tokenizer 判定语句完整性：字符串内分号（种子 id=35）、转义引号
    （id=25 ''R3''）、注释均正确处理。前导注释随其后的语句一并保留（SQLite 可执行）；
    纯注释/空白片段跳过。切分结果经事务内逐句执行实现原子加载（替代 executescript
    的逐句自动提交）。
    """
    statements: List[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            buffer = ""
            if statement and _has_sql_content(statement):
                statements.append(statement)
    tail = buffer.strip()
    if tail and _has_sql_content(tail):
        statements.append(tail)
    return statements


HISTORY_SNAPSHOT_FIELDS = (
    "id", "session_id", "user_query", "generated_sql", "sql_dialect", "is_live_target",
    "target_database_id", "target_database_id_type", "validation_status", "validation_error", "execution_status",
    "execution_error", "created_at",
)


def _decode_history_target(row: Dict) -> Dict:
    """保留无法确定类型的旧 ID 供历史快照核对，但不得将其当作已确认的文本 ID。"""
    value = row.get("target_database_id")
    if value is not None or row.get("target_database_id_type") is not None:
        target = decode_database_id(value, row.get("target_database_id_type"))
        if target is None:
            row["target_database_id_ambiguous"] = True
        else:
            row["target_database_id"] = target
    return row


def delete_history_snapshot(client: "SQLiteClient", record: Dict) -> bool:
    """仅当页面看到的记录、来源和状态仍一致时删除，允许旧记录的字段为 NULL。"""
    if not all(field in record for field in HISTORY_SNAPSHOT_FIELDS):
        return False
    if (not record.get("target_database_id_ambiguous")
            and database_id_type(record["target_database_id"]) != record["target_database_id_type"]):
        return False
    where = " AND ".join(f"{field} IS :{field}" for field in HISTORY_SNAPSHOT_FIELDS)
    return client.execute_update(
        f"DELETE FROM sql_generation_history WHERE {where}",
        {field: record[field] for field in HISTORY_SNAPSHOT_FIELDS},
    ) == 1


class SQLiteClient:
    """SQLite 数据库客户端 - 沿用迁移前历史客户端公开接口（SQLAlchemy-SQLite 引擎）"""

    explain_query_enforces_wall_clock_deadline = True

    def __init__(self, path: str, *, history_max_records: int = 1000,
                 governance_proof_verifier: HistoryProofVerifier | None = None):
        """
        初始化 SQLite 客户端

        Args:
            path: SQLite 文件路径（":memory:" 为内存库，StaticPool 单连接）
            history_max_records: 历史上限（pruning 保留条数）
            governance_proof_verifier: 治理凭证校验器（None 时治理路径 fail-closed）
        """
        self.path = str(path)
        # SQLite 无 MySQL 式 database 名；真实 schema 恒为 "main"（spec §5.3）。
        self.database = "main"
        self.history_max_records = validate_history_max_records(
            history_max_records, key="history_max_records"
        )
        self._governance_proof_verifier = governance_proof_verifier
        self.engine = None
        # :memory: StaticPool 单共享连接 + check_same_thread=False 并发会死锁：
        # per-client RLock 序列化全部 DB 访问（可重入：connect 内部复用 get_connection）。
        # 文件库 NullPool 每次 checkout 独立连接，无需序列化（保持并发）。
        self._access_lock = RLock() if self.path == ":memory:" else None

    def connect(self) -> bool:
        """
        连接 SQLite 文件库并幂等初始化（应用表 DDL + schema 迁移 + fresh 种子）。

        Returns:
            bool: 连接是否成功
        """
        try:
            with self._access_lock or nullcontext():
                if self.engine is not None:
                    self.engine.dispose()
                memory = self.path == ":memory:"
                if memory:
                    db_url = "sqlite://"
                    poolclass = StaticPool
                else:
                    path = Path(self.path).expanduser().resolve()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    # 文件名中的问号属于路径，不能当作 URL 查询参数截掉。
                    db_url = URL.create("sqlite", database=str(path))
                    poolclass = NullPool
                self.engine = create_engine(
                    db_url,
                    connect_args={"check_same_thread": False},
                    poolclass=poolclass,
                    echo=False,
                )
                event.listen(self.engine, "connect", _enable_foreign_keys)
                event.listen(self.engine, "begin", _begin_transaction)
                # 验证连接，并在任何 DDL 之前快照已有表（种子门控依据）。
                # 过滤 sqlite_% 内部表（如 sqlite_sequence）：全 wipe 库正确判为 fresh。
                with self.engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
                    existing_tables = {
                        row[0]
                        for row in conn.execute(
                            text(
                                "SELECT name FROM sqlite_master "
                                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                            )
                        )
                    }
                self._ensure_app_tables()
                self._migrate_history_schema()
                self._migrate_table_schema()
                self._ensure_app_indexes()
                self._load_seeds(existing_tables=existing_tables)
            logger.info(
                "SQLite 初始化成功：path_id={}, database={}",
                text_fingerprint(self.path),
                self.database,
            )
            return True
        except Exception as exc:
            log_safe_exception("sqlite_connect", exc)
            failed_engine = self.engine
            self.engine = None
            if failed_engine is not None:
                try:
                    failed_engine.dispose()
                except Exception as cleanup_exc:
                    log_safe_exception(
                        "sqlite_connect_cleanup", cleanup_exc, level="warning"
                    )
            return False

    def _ensure_app_tables(self) -> None:
        """幂等创建 6 应用表（canonical DDL 镜像 seed_history.sql）。"""
        for statement in _APP_TABLE_DDL:
            self.execute_update(statement, raise_on_error=True)

    def _ensure_app_indexes(self) -> None:
        """列迁移完成后幂等创建 12 条命名空间化索引（旧库缺列时先迁移再建索引）。"""
        for statement in _APP_INDEX_DDL:
            self.execute_update(statement, raise_on_error=True)

    def _load_seeds(self, *, existing_tables: set) -> None:
        """原子种子加载 + 收敛完成门 + 外部库保护（显式 id INSERT 不可对已填充表重放）。

        外部库保护（Task 9 FIX-2）：pre-init 快照含**非应用用户表** → 外部既有库
        （用户把 SQLITE_PATH 指向自有库）→ 跳过两个演示种子，绝不注入演示业务表/历史。
        app 自有 fresh/pending 库快照为空或仅应用表（演示业务种子原子加载：要么 8 表
        全在要么全缺），不触发本守卫，失败收敛不受影响。

        状态门（大小写归一）：
        - seed_history.sql：history 表缺/空 → 加载（最多保留上限和 50 行中的较小值）。中途失败整体
          回滚 → 重试时仍空 → 重种子，必收敛（修复存在性门永不重种子的缺陷）。
        - seed_business.sql：8 业务表全缺 → 加载；部分已存在则整体跳过（避免 PK 冲突）。
        完成标记（PRAGMA user_version）：两维度均满足且种子文件齐备 → 置标记；
        已标记库快速跳过，但**全 wipe**（应用表和业务表均已删除）按状态门重新收敛。
        标记亦防止已初始化库被刻意清空 history 后重放旧种子。
        """
        normalized = {name.lower() for name in existing_tables}
        history_rows = self._history_count()
        business_present = bool(normalized & _BUSINESS_TABLES)
        version_rows = self.execute_query("PRAGMA user_version", raise_on_error=True)
        version = version_rows[0].get("user_version", 0) if version_rows else 0
        if version >= _SEED_VERSION and (history_rows > 0 or normalized):
            return
        # 仅历史客户端自己创建的表可作为播种依据。外部库可能恰好也含有
        # conversations 等同名表，不能因此将其判为未初始化的演示库。
        external_tables = normalized.difference(HISTORY_TABLES)
        if external_tables:
            logger.info(
                "检测到外部既有库（含非应用表），跳过演示种子以防污染：external_table_count={}",
                len(external_tables),
            )
            return

        history_seed = _SEED_DIR / "seed_history.sql"
        business_seed = _SEED_DIR / "seed_business.sql"
        history_ready = history_rows > 0
        business_ready = business_present
        if not history_ready and history_seed.is_file():
            self._execute_seed_file(
                history_seed,
                stage="sqlite_seed_history",
                populated=lambda: self._history_count() > 0,
                history=True,
            )
            history_ready = True
        if not business_ready and business_seed.is_file():
            self._execute_seed_file(
                business_seed,
                stage="sqlite_seed_business",
                populated=self._business_tables_present,
            )
            business_ready = True
        if (
            history_ready and business_ready
            and history_seed.is_file() and business_seed.is_file()
        ):
            self.execute_update(
                f"PRAGMA user_version = {_SEED_VERSION}", raise_on_error=True
            )

    def _history_count(self) -> int:
        rows = self.execute_query(
            "SELECT COUNT(*) AS n FROM sql_generation_history", raise_on_error=True
        )
        return rows[0]["n"] if rows else 0

    def _business_tables_present(self) -> bool:
        rows = self.execute_query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        return bool({row["name"].lower() for row in rows} & _BUSINESS_TABLES)

    def _execute_seed_file(self, seed_path: Path, *, stage: str, populated, history: bool = False) -> None:
        """事务内逐句执行种子脚本：中途失败整体回滚（含 DDL），重试 pristine 重种子。

        并发首 init：原子加载下 PK 冲突只能来自并发赢家的**完整**提交——校验目标
        确已填充后容忍（类比 _is_duplicate_schema_change）；否则原样抛出（fail-closed）。
        """
        if not seed_path.is_file():
            logger.warning("种子文件缺失，跳过初始化：stage={}", stage)
            return
        script = seed_path.read_text(encoding="utf-8")
        statements = _split_sql_script(script)
        try:
            with self.get_connection() as conn:
                # 只裁剪本事务新建的示例，不能影响启动期间其他窗口写入的记录。
                if history and conn.exec_driver_sql("SELECT 1 FROM sql_generation_history LIMIT 1").first():
                    return
                for statement in statements:
                    # exec_driver_sql 直达 DBAPI：不做 :name 绑定参数解析（种子字面量安全）。
                    conn.exec_driver_sql(statement)
                if history:
                    self._prune_history(conn)
        except SQLAlchemyIntegrityError as exc:
            if not populated():
                raise
            log_safe_exception(stage, exc, level="warning")
            logger.info("种子并发初始化冲突，视为已由并发启动完成：stage={}", stage)
            return
        logger.info("种子初始化完成：stage={}", stage)

    def _migrate_history_schema(self) -> None:
        """幂等补齐历史表的治理身份和查询来源。"""
        column_rows = self.execute_query(
            "PRAGMA table_info(sql_generation_history)", raise_on_error=True
        )
        existing_columns = {
            row.get("name") for row in column_rows if row.get("name")
        }
        # 仅迁移应用历史表。旧行缺少可靠来源信息，保持 NULL，不按 SQL 或方言推断。
        history_fields = {"session_id", "user_query", "generated_sql", "sql_dialect"}
        columns = _HISTORY_GOVERNANCE_COLUMNS
        if history_fields <= existing_columns:
            columns += (
                ("is_live_target", "INTEGER"), ("target_database_id", "TEXT"),
                ("target_database_id_type", "TEXT"),
            )
        for column_name, definition in columns:
            if column_name not in existing_columns:
                self._apply_history_schema_change(
                    "ALTER TABLE sql_generation_history "
                    f"ADD COLUMN {column_name} {definition}",
                )

        if history_fields <= existing_columns and "target_database_id_type" not in existing_columns:
            # 旧 TEXT 列中的整数十进制表示有歧义。只恢复不可能由整数转换来的字符串。
            self.execute_update(
                """UPDATE sql_generation_history SET target_database_id_type = 'text'
                   WHERE target_database_id_type IS NULL AND target_database_id IS NOT NULL
                     AND CAST(CAST(target_database_id AS INTEGER) AS TEXT) <> target_database_id""",
                raise_on_error=True,
            )

        index_rows = self.execute_query(
            "PRAGMA index_list(sql_generation_history)", raise_on_error=True
        )
        existing_indexes = {
            row.get("name") for row in index_rows if row.get("name")
        }
        if _GOVERNED_FEW_SHOT_INDEX not in existing_indexes:
            self._apply_history_schema_change(
                "CREATE INDEX IF NOT EXISTS sql_generation_history_idx_governed_few_shot "
                "ON sql_generation_history "
                "(governance_validated, semantic_datasource, semantic_dialect, "
                "semantic_version, semantic_content_sha256, "
                "validation_status, execution_status, created_at)"
            )

    def _migrate_table_schema(self) -> None:
        """为已存在的 table_schema 表幂等补齐 properties 列（旧库缺该列会导致 upsert 静默失败）。"""
        column_rows = self.execute_query(
            "PRAGMA table_info(table_schema)", raise_on_error=True
        )
        existing_columns = {
            row.get("name") for row in column_rows if row.get("name")
        }
        if "properties" not in existing_columns:
            # SQLite ALTER ADD COLUMN 只能追加到末尾（MySQL 的 AFTER 仅影响列序，无语义）。
            self._apply_history_schema_change(
                "ALTER TABLE table_schema ADD COLUMN properties TEXT"
            )

    def _apply_history_schema_change(self, query: str) -> None:
        """Apply a migration DDL statement while tolerating only a concurrent winner."""
        try:
            self.execute_update(query, raise_on_error=True)
        except Exception as exc:
            duplicate = self._is_duplicate_schema_change(exc)
            log_safe_exception(
                "sqlite_history_schema_migration",
                exc,
                fingerprint_source=query,
                level="warning" if duplicate else "error",
            )
            if not duplicate:
                raise
            logger.info("历史治理迁移已由并发启动完成")

    @staticmethod
    def _is_duplicate_schema_change(error: Exception) -> bool:
        """Recognize SQLite's duplicate-column / duplicate-index error messages."""
        pending = [error]
        seen = set()
        while pending:
            current = pending.pop()
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            message = str(current).lower()
            if any(marker in message for marker in _DUPLICATE_SCHEMA_MARKERS):
                return True
            pending.extend(
                (
                    getattr(current, "orig", None),
                    getattr(current, "__cause__", None),
                    getattr(current, "__context__", None),
                )
            )
        return False

    def close(self):
        """关闭引擎（NullPool 下归还连接即关闭，dispose 释放引擎资源）"""
        with self._access_lock or nullcontext():
            if self.engine:
                self.engine.dispose()
                self.engine = None
                logger.info("SQLite 引擎已关闭")

    @contextmanager
    def get_connection(self):
        """
        获取数据库连接（上下文管理器）

        :memory: StaticPool 下 per-client RLock 序列化整个事务窗口（含 yield），
        杜绝单共享连接的并发死锁；文件库 NullPool 无锁（nullcontext）。

        Yields:
            SQLAlchemy Connection
        """
        if not self.engine:
            logger.error("SQLite 未连接")
            raise RuntimeError("SQLite 未连接")

        with self._access_lock or nullcontext():
            conn = self.engine.connect()
            try:
                yield conn
                conn.commit()
            except Exception as exc:
                log_safe_exception("sqlite_transaction", exc)
                try:
                    conn.rollback()
                except Exception as rollback_exc:
                    log_safe_exception(
                        "sqlite_transaction_rollback", rollback_exc, level="warning"
                    )
                raise
            finally:
                conn.close()

    def execute_query(self, query: str, params: Optional[dict] = None,
                      raise_on_error: bool = False) -> List[Dict]:
        """
        执行查询

        Args:
            query: SQL 查询语句
            params: 查询参数（字典格式）
            raise_on_error: 失败时是否显式抛错

        Returns:
            List[Dict]: 查询结果
        """
        try:
            with self.get_connection() as conn:
                # 由 SQLite 区分真实参数和 JSON、文本中的冒号，避免改写字面量。
                result = conn.exec_driver_sql(query, params or {})
                columns = unique_column_names(result.keys())
                return [dict(zip(columns, row)) for row in result]
        except Exception as exc:
            log_safe_exception("sqlite_query", exc, fingerprint_source=query)
            if raise_on_error:
                raise
            return []

    def execute_query_limited(self, query: str, max_rows: int,
                              params: Optional[dict] = None, *,
                              timeout_ms: Optional[int] = None) -> tuple[List[Dict], bool]:
        """流式获取有限结果，避免将无界结果集一次性载入内存。

        超时看门狗（spec §5.1 Q4）：threading.Timer 到期调 Connection.interrupt，
        progress_handler 每 1000 个 VM opcode 复核 deadline 作同线程双保险；
        被取消的查询抛 QueryTimeoutExceeded（TimeoutError 子类）。
        LIMIT 注入仍由上游 constrain_read_query 完成（与 MySQL 路径一致）。
        """
        if max_rows <= 0:
            raise ValueError("max_rows 必须大于 0")
        budget_ms = self._resolve_query_timeout_ms(timeout_ms)
        with self.get_connection() as conn:
            dbapi_connection = conn.connection.dbapi_connection
            deadline = monotonic() + budget_ms / 1000
            # 迟发射竞态守卫：cancel() 止不了已启动的 Timer 回调；active 标志与
            # interrupt() 同锁，finally 持锁置 inactive → 归还连接后绝不再发射。
            fire_lock = Lock()
            active = True

            def _fire() -> None:
                nonlocal active
                with fire_lock:
                    if active:
                        dbapi_connection.interrupt()

            watchdog = Timer(budget_ms / 1000, _fire)
            watchdog.daemon = True
            dbapi_connection.set_progress_handler(
                lambda: 1 if monotonic() >= deadline else 0, 1000
            )
            watchdog.start()
            try:
                result = conn.exec_driver_sql(query, params or {})
                # 按位置取值。映射按列名读取会丢失 JOIN 中的同名列。
                columns = unique_column_names(result.keys())
                rows = result.fetchmany(max_rows + 1)
            except SQLAlchemyOperationalError as exc:
                # 精确匹配真实取消消息（探针证实恰为 "interrupted"）；
                # 含 'interrupt' 的真实 SQL 错误（interrupt_log/interrupt()）不得误转超时。
                orig = getattr(exc, "orig", None)
                if isinstance(orig, sqlite3.OperationalError) and str(orig) == "interrupted":
                    raise QueryTimeoutExceeded(
                        f"查询执行超过 {budget_ms}ms 超时预算，已被看门狗取消"
                    ) from exc
                raise
            finally:
                with fire_lock:
                    active = False
                watchdog.cancel()
                dbapi_connection.set_progress_handler(None, 0)
            truncated = len(rows) > max_rows
            return [dict(zip(columns, row)) for row in rows[:max_rows]], truncated

    def _resolve_query_timeout_ms(self, timeout_ms: Optional[int]) -> int:
        """显式 timeout_ms 优先；缺省惰性读取 config.SQL_QUERY_TIMEOUT_MS。"""
        if timeout_ms is not None:
            if (
                isinstance(timeout_ms, bool)
                or not isinstance(timeout_ms, int)
                or timeout_ms <= 0
            ):
                raise ValueError("timeout_ms 必须大于 0")
            return timeout_ms
        try:
            import config

            budget = int(config.SQL_QUERY_TIMEOUT_MS)
        except Exception:
            return _DEFAULT_QUERY_TIMEOUT_MS
        return budget if budget > 0 else _DEFAULT_QUERY_TIMEOUT_MS

    def explain_query(self, query: str, timeout_ms: int) -> List[Dict]:
        """Run EXPLAIN QUERY PLAN on a disposable checkout within a wall-clock deadline."""
        if timeout_ms <= 0:
            raise ValueError("timeout_ms 必须大于 0")

        statement = parse_one(query, read="sqlite")
        if not isinstance(statement, exp.Select):
            raise ValueError("仅支持 SELECT 预检")

        explain_sql = f"EXPLAIN QUERY PLAN {query}"
        if self.engine is None:
            raise RuntimeError("SQLite 未连接")

        def execute(cancelled) -> List[Dict]:
            with self._access_lock or nullcontext():
                conn = self.engine.connect()
                try:
                    if cancelled.is_set():
                        raise ExplainDeadlineExceeded("EXPLAIN deadline exceeded")
                    result = conn.exec_driver_sql(explain_sql)
                    rows = [dict(row._mapping) for row in result]
                    if cancelled.is_set():
                        raise ExplainDeadlineExceeded("EXPLAIN deadline exceeded")
                    return rows
                finally:
                    if cancelled.is_set():
                        try:
                            conn.invalidate()
                        except Exception as exc:
                            log_safe_exception(
                                "sqlite_explain_invalidate", exc, level="warning"
                            )
                    conn.close()

        return run_with_wall_clock_deadline(execute, timeout_ms)

    def execute_update(self, query: str, params: Optional[dict] = None,
                       raise_on_error: bool = False) -> int:
        """
        执行更新操作

        Args:
            query: SQL 语句
            params: 参数（字典格式）
            raise_on_error: 失败时是否显式抛错

        Returns:
            int: 受影响的行数
        """
        try:
            with self.get_connection() as conn:
                result = conn.execute(text(query), params or {})
                return result.rowcount
        except Exception as exc:
            log_safe_exception("sqlite_update", exc, fingerprint_source=query)
            if raise_on_error:
                raise
            return 0

    def upsert_table_schema(self, table_name: str, table_comment: str = "",
                           properties: Optional[Dict] = None) -> bool:
        """
        插入或更新表结构信息（ON DUPLICATE KEY → ON CONFLICT(table_name, database_name)）

        Args:
            table_name: 表名
            table_comment: 表注释
            properties: 额外属性

        Returns:
            bool: 是否成功
        """
        query = """
        INSERT INTO table_schema (table_name, table_comment, properties)
        VALUES (:table_name, :table_comment, :properties)
        ON CONFLICT(table_name, database_name) DO UPDATE SET
            table_comment = excluded.table_comment,
            properties = excluded.properties,
            updated_at = CURRENT_TIMESTAMP
        """
        params = {
            "table_name": table_name,
            "table_comment": table_comment,
            "properties": json.dumps(properties) if properties else None
        }
        # raise_on_error=True：写失败必须显式抛错，
        # 否则返回 0 会被 >= 0 吞掉，造成同步静默丢失
        result = self.execute_update(query, params, raise_on_error=True)
        return result >= 0

    def upsert_column_schema(self, table_name: str, column_name: str,
                            column_type: str = "VARCHAR", column_comment: str = "",
                            is_nullable: bool = True, is_primary_key: bool = False) -> bool:
        """
        插入或更新字段信息

        忠实 port 注记：canonical column_schema 除自增 PK 外无任何唯一键（与 MySQL
        活体库一致），MySQL 的 ON DUPLICATE KEY UPDATE 永不触发、实为纯插入；
        SQLite 侧以 ON CONFLICT(id) DO UPDATE 忠实对译（id 从不显式提供 → 亦纯插入）。
        不新增唯一约束（canonical DDL 冻结，Task 1 report §3）。

        Args:
            table_name: 表名
            column_name: 字段名
            column_type: 字段类型
            column_comment: 字段注释
            is_nullable: 是否可为空
            is_primary_key: 是否主键

        Returns:
            bool: 是否成功
        """
        # 先获取表 ID
        table_query = "SELECT id FROM table_schema WHERE table_name = :table_name"
        table_results = self.execute_query(table_query, {"table_name": table_name})

        if not table_results:
            logger.warning("表不存在：table_id={}", text_fingerprint(table_name))
            return False

        table_id = table_results[0]['id']

        query = """
        INSERT INTO column_schema (table_id, column_name, column_type, column_comment,
                                   is_nullable, is_primary_key)
        VALUES (:table_id, :column_name, :column_type, :column_comment, :is_nullable, :is_primary_key)
        ON CONFLICT(id) DO UPDATE SET
            column_type = excluded.column_type,
            column_comment = excluded.column_comment,
            is_nullable = excluded.is_nullable,
            is_primary_key = excluded.is_primary_key,
            updated_at = CURRENT_TIMESTAMP
        """
        params = {
            "table_id": table_id,
            "column_name": column_name,
            "column_type": column_type,
            "column_comment": column_comment,
            "is_nullable": 1 if is_nullable else 0,
            "is_primary_key": 1 if is_primary_key else 0
        }
        result = self.execute_update(query, params, raise_on_error=True)
        return result >= 0

    def save_sql_history(self, user_query: str, generated_sql: str,
                        session_id: Optional[str] = None,
                        matched_knowledge: Optional[List] = None,
                        retrieval_query: Optional[str] = None,
                        validation_status: str = "pending",
                        validation_error: Optional[str] = None,
                        *,
                        live_dialect: Optional[str] = None,
                        target_database_id: str | int | None = None,
                        sql_dialect: str = "sqlite",
                        semantic_datasource: Optional[str] = None,
                        semantic_dialect: Optional[str] = None,
                        semantic_version: Optional[str] = None,
                        semantic_content_sha256: Optional[str] = None,
                        governance_validated: bool = False) -> Optional[int]:
        """
        保存 SQL 生成历史

        Args:
            user_query: 用户查询
            generated_sql: 生成的 SQL
            session_id: 会话 ID
            matched_knowledge: 匹配的知识
            retrieval_query: 检索查询
            validation_status: 验证状态
            validation_error: 验证错误
            live_dialect: 活体库目标方言，仅记录方言，不存储连接名称或凭据
            target_database_id: 本地知识库标识，未选择知识库时为 None
            sql_dialect: 本地查询使用的生成方言

        Returns:
            Optional[int]: 插入的记录 ID
        """
        if not session_id:
            session_id = str(uuid.uuid4())

        # This is the legacy/public writer. Persisted governance claims are audit
        # metadata issued by the governed pipeline, never caller assertions.
        semantic_datasource = None
        semantic_dialect = None
        semantic_version = None
        semantic_content_sha256 = None
        governance_validated = False
        self._validate_governance_identity(
            semantic_datasource=semantic_datasource,
            semantic_dialect=semantic_dialect,
            semantic_version=semantic_version,
            semantic_content_sha256=semantic_content_sha256,
            governance_validated=governance_validated,
        )

        query = """
        INSERT INTO sql_generation_history
        (session_id, user_query, generated_sql, sql_dialect, is_live_target, target_database_id, target_database_id_type,
         matched_knowledge, retrieval_query,
         validation_status, validation_error, semantic_datasource, semantic_dialect,
         semantic_version, semantic_content_sha256, governance_validated)
        VALUES (:session_id, :user_query, :generated_sql, :sql_dialect, :is_live_target, :target_database_id, :target_database_id_type,
         :matched_knowledge, :retrieval_query,
         :validation_status, :validation_error, :semantic_datasource, :semantic_dialect,
         :semantic_version, :semantic_content_sha256, :governance_validated)
        """
        params = {
            "session_id": session_id,
            "user_query": user_query,
            "generated_sql": generated_sql,
            "sql_dialect": live_dialect or sql_dialect,
            "is_live_target": live_dialect is not None,
            "target_database_id": None if live_dialect is not None else target_database_id,
            "target_database_id_type": None if live_dialect is not None else database_id_type(target_database_id),
            "matched_knowledge": json.dumps(matched_knowledge, ensure_ascii=False) if matched_knowledge else None,
            "retrieval_query": retrieval_query,
            "validation_status": validation_status,
            "validation_error": validation_error,
            "semantic_datasource": semantic_datasource,
            "semantic_dialect": semantic_dialect,
            "semantic_version": semantic_version,
            "semantic_content_sha256": semantic_content_sha256,
            "governance_validated": governance_validated,
        }

        try:
            with self.get_connection() as conn:
                result = conn.execute(text(query), params)
                history_id = result.lastrowid
                self._prune_history(conn, history_id)
            logger.info(f"保存 SQL 历史记录，ID={history_id}")
            return history_id
        except Exception as exc:
            log_safe_exception(
                "sqlite_history_save", exc, fingerprint_source=generated_sql
            )
            return None

    def save_governed_sql_history(
        self,
        command: GovernedHistorySave,
        proof: HistoryMutationProof,
    ) -> Optional[int]:
        """Persist governed audit identity only with a matching one-use proof."""
        verifier = self._governance_proof_verifier
        if verifier is None or not verifier.consume(command, proof):
            logger.warning("governed_history_save_rejected reason=invalid_proof")
            return None
        self._validate_governance_identity(
            semantic_datasource=command.semantic_datasource,
            semantic_dialect=command.semantic_dialect,
            semantic_version=command.semantic_version,
            semantic_content_sha256=command.semantic_content_sha256,
            governance_validated=False,
        )
        params = {
            "session_id": command.session_id,
            "user_query": command.user_query,
            "generated_sql": command.generated_sql,
            "matched_knowledge": command.matched_knowledge_json,
            "retrieval_query": command.retrieval_query,
            "validation_status": command.validation_status,
            "validation_error": command.validation_error,
            "semantic_datasource": command.semantic_datasource,
            "semantic_dialect": command.semantic_dialect,
            "semantic_version": command.semantic_version,
            "semantic_content_sha256": command.semantic_content_sha256,
            "governance_validated": False,
        }
        query = """
        INSERT INTO sql_generation_history
        (session_id, user_query, generated_sql, sql_dialect, matched_knowledge, retrieval_query,
         validation_status, validation_error, semantic_datasource, semantic_dialect,
         semantic_version, semantic_content_sha256, governance_validated)
        VALUES (:session_id, :user_query, :generated_sql, :semantic_dialect, :matched_knowledge, :retrieval_query,
         :validation_status, :validation_error, :semantic_datasource, :semantic_dialect,
         :semantic_version, :semantic_content_sha256, :governance_validated)
        """
        try:
            with self.get_connection() as conn:
                result = conn.execute(text(query), params)
                history_id = result.lastrowid
                self._prune_history(conn, history_id)
            logger.info("保存受治理 SQL 历史记录，ID={}", history_id)
            return history_id
        except Exception as exc:
            log_safe_exception(
                "sqlite_governed_history_save",
                exc,
                fingerprint_source=command.generated_sql,
            )
            return None

    def finalize_governed_sql_execution(
        self,
        command: GovernedHistoryFinalization,
        proof: HistoryMutationProof,
    ) -> bool:
        """Consume proof and CAS one pending governed audit row to a final state."""
        verifier = self._governance_proof_verifier
        if verifier is None or not verifier.consume(command, proof):
            logger.warning("governed_history_update_rejected reason=invalid_proof")
            return False
        if command.execution_status not in {"success", "fail"}:
            return False
        self._validate_governance_identity(
            semantic_datasource=command.semantic_datasource,
            semantic_dialect=command.semantic_dialect,
            semantic_version=command.semantic_version,
            semantic_content_sha256=command.semantic_content_sha256,
            governance_validated=False,
        )
        governance_validated = command.execution_status == "success"
        query = """
        UPDATE sql_generation_history
        SET execution_status = :execution_status,
            execution_error = :execution_error,
            execution_result = :execution_result,
            governance_validated = :governance_validated,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = :history_id
          AND session_id = :session_id
          AND user_query = :user_query
          AND generated_sql = :generated_sql
          AND validation_status = 'success'
          AND execution_status = 'pending'
          AND governance_validated = 0
          AND semantic_datasource = :semantic_datasource
          AND semantic_dialect = :semantic_dialect
          AND semantic_version = :semantic_version
          AND semantic_content_sha256 = :semantic_content_sha256
        """
        params = {
            "history_id": command.history_id,
            "session_id": command.session_id,
            "user_query": command.user_query,
            "generated_sql": command.generated_sql,
            "execution_status": command.execution_status,
            "execution_error": command.execution_error,
            "execution_result": command.execution_result_json,
            "semantic_datasource": command.semantic_datasource,
            "semantic_dialect": command.semantic_dialect,
            "semantic_version": command.semantic_version,
            "semantic_content_sha256": command.semantic_content_sha256,
            "governance_validated": governance_validated,
        }
        try:
            return self.execute_update(query, params, raise_on_error=True) > 0
        except Exception as exc:
            log_safe_exception(
                "sqlite_governed_history_finalize",
                exc,
                fingerprint_source=command.generated_sql,
            )
            return False

    @staticmethod
    def _validate_governance_identity(
        *,
        semantic_datasource: Optional[str],
        semantic_dialect: Optional[str],
        semantic_version: Optional[str],
        semantic_content_sha256: Optional[str],
        governance_validated: bool,
    ) -> None:
        identity = (
            semantic_datasource,
            semantic_dialect,
            semantic_version,
            semantic_content_sha256,
        )
        if type(governance_validated) is not bool:
            raise ValueError("governance_validated must be a boolean")
        if all(value is None for value in identity):
            if governance_validated:
                raise ValueError("governed history requires a semantic identity")
            return
        if (
            not all(isinstance(value, str) and value for value in identity)
            or len(semantic_datasource or "") > 191
            or len(semantic_dialect or "") > 32
            or len(semantic_version or "") > 64
            or _SEMANTIC_CONTENT_SHA256.fullmatch(semantic_content_sha256 or "") is None
        ):
            raise ValueError("semantic history identity is invalid")

    def delete_history(self, history_id: int, *, expected_sql: str | None) -> bool:
        """原子核对 ID 和页面上的 SQL。生成失败的旧记录可能为 NULL。"""
        return self.execute_update(
            "DELETE FROM sql_generation_history WHERE id = :id AND generated_sql IS :sql",
            {"id": history_id, "sql": expected_sql},
        ) == 1

    def _prune_history(self, conn, history_id: int | None = None) -> None:
        """普通写入为本次记录保留一个位置以防时钟回拨，批量播种按时间保留。"""
        conn.execute(
            text("""
            DELETE FROM sql_generation_history
            WHERE id IN (
                SELECT id FROM sql_generation_history
                WHERE id IS NOT :history_id
                ORDER BY created_at DESC, id DESC
                LIMIT -1 OFFSET :history_limit
            )
            """),
            {"history_id": history_id, "history_limit": self.history_max_records - int(history_id is not None)},
        )

    def update_sql_execution(self, history_id: int, execution_status: str,
                            execution_error: Optional[str] = None,
                            execution_result: Optional[Any] = None,
                            session_id: Optional[str] = None,
                            generated_sql: Optional[str] = None,
                            require_validation_success: bool = False,
                            *,
                            expected_user_query: Optional[str] = None,
                            expected_semantic_datasource: Optional[str] = None,
                            expected_semantic_dialect: Optional[str] = None,
                            expected_semantic_version: Optional[str] = None,
                            expected_semantic_content_sha256: Optional[str] = None,
                            require_governance_validated: bool = False) -> bool:
        """
        更新 SQL 执行结果

        Args:
            history_id: 历史记录 ID
            execution_status: 执行状态
            execution_error: 执行错误
            execution_result: 执行结果

        Returns:
            bool: 是否成功
        """
        expected_identity = (
            expected_semantic_datasource,
            expected_semantic_dialect,
            expected_semantic_version,
            expected_semantic_content_sha256,
        )
        if require_governance_validated or any(
            value is not None for value in expected_identity
        ):
            logger.warning("legacy_history_update_rejected reason=governed_arguments")
            return False
        predicates = [
            "id = :history_id",
            "(governance_validated = 0 OR governance_validated IS NULL)",
            "semantic_datasource IS NULL",
            "semantic_dialect IS NULL",
            "semantic_version IS NULL",
            "semantic_content_sha256 IS NULL",
        ]
        if session_id is not None:
            predicates.append("session_id = :session_id")
        if generated_sql is not None:
            predicates.append("generated_sql = :generated_sql")
        if expected_user_query is not None:
            predicates.append("user_query = :expected_user_query")
        if require_validation_success:
            predicates.append("validation_status = 'success'")
        where_clause = " AND ".join(predicates)
        query = f"""
        UPDATE sql_generation_history
        SET execution_status = :execution_status,
            execution_error = :execution_error,
            execution_result = :execution_result,
            updated_at = CURRENT_TIMESTAMP
        WHERE {where_clause}
        """
        params = {
            "execution_status": execution_status,
            "execution_error": execution_error,
            "execution_result": json.dumps(execution_result, ensure_ascii=False, default=str)
            if execution_result is not None else None,
            "history_id": history_id,
        }
        if session_id is not None:
            params["session_id"] = session_id
        if generated_sql is not None:
            params["generated_sql"] = generated_sql
        if expected_user_query is not None:
            params["expected_user_query"] = expected_user_query
        result = self.execute_update(query, params, raise_on_error=True)
        return result > 0

    def get_history_list(self, session_id: Optional[str] = None,
                        limit: int = 50, offset: int = 0,
                        status_filter: Optional[str] = None) -> List[Dict]:
        """
        获取历史记录列表

        Args:
            session_id: 会话 ID 过滤
            limit: 限制数量
            offset: 偏移量
            status_filter: 状态过滤 (success/fail/pending)

        Returns:
            List[Dict]: 历史记录列表
        """
        conditions = []
        params = {}

        if session_id is not None:
            conditions.append("session_id = :session_id")
            params["session_id"] = session_id

        if status_filter:
            conditions.append("execution_status = :status_filter")
            params["status_filter"] = status_filter

        where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

        # 统计与分页共用一个读取快照，避免并发增删造成总数与列表不符。
        query = f"""
        WITH totals AS (
            SELECT COUNT(*) AS total_records,
                   COUNT(CASE WHEN execution_status = 'success' THEN 1 END) AS successful_records,
                   COUNT(CASE WHEN COALESCE(execution_status, 'pending') = 'pending'
                              AND validation_status = 'success' THEN 1 END) AS pending_records
            FROM sql_generation_history {where_clause}
        )
        SELECT id, session_id, user_query, generated_sql, sql_dialect, is_live_target, target_database_id,
               target_database_id_type, validation_status, validation_error,
               execution_status, execution_error, execution_result, created_at, totals.*
        FROM sql_generation_history CROSS JOIN totals
        {where_clause}
        ORDER BY created_at DESC, id DESC
        LIMIT :limit OFFSET :offset
        """
        params["limit"] = limit
        params["offset"] = offset

        return [_decode_history_target(row) for row in self.execute_query(query, params)]

    def get_successful_history_for_few_shot(
        self,
        limit: int = 100,
        *,
        dialect: Optional[str] = None,
        target_database_id: str | int | None = None,
        semantic_datasource: Optional[str] = None,
        semantic_dialect: Optional[str] = None,
        semantic_version: Optional[str] = None,
        semantic_content_sha256: Optional[str] = None,
        governance_validated: Optional[bool] = None,
    ) -> List[Dict]:
        """
        获取成功的历史记录用于 Few-Shot 检索

        Args:
            limit: 限制数量
            target_database_id: 仅普通路径使用。None 匹配未指定知识库的本地历史。
            dialect: 按 sql_dialect 过滤（spec §5.4）：legacy 路径传当前生成方言，
                迁移旧行（mysql）不注入 SQLite 提示；None 保持旧行为（不过滤）。
                治理路径沿用 governance_validated + semantic_* 身份过滤，不传本参数。

        Returns:
            List[Dict]: 成功历史记录列表
        """
        identity = (
            semantic_datasource,
            semantic_dialect,
            semantic_version,
            semantic_content_sha256,
        )
        governed = governance_validated is not None or any(
            value is not None for value in identity
        )
        conditions = [
            "validation_status = 'success'",
            "execution_status = 'success'",
            # 和即时索引一致。旧记录的执行结果可能为空或不是 JSON。
            "CASE WHEN json_valid(execution_result) THEN "
            "COALESCE(json_array_length(execution_result, '$.semantic_warnings'), 0) ELSE 0 END = 0",
        ]
        params = {"limit": limit}
        if governed:
            if governance_validated is not True:
                raise ValueError("governed Few-Shot retrieval requires validation")
            self._validate_governance_identity(
                semantic_datasource=semantic_datasource,
                semantic_dialect=semantic_dialect,
                semantic_version=semantic_version,
                semantic_content_sha256=semantic_content_sha256,
                governance_validated=True,
            )
            conditions.extend(
                (
                    "governance_validated = :governance_validated",
                    "semantic_datasource = :semantic_datasource",
                    "semantic_dialect = :semantic_dialect",
                    "semantic_version = :semantic_version",
                    "semantic_content_sha256 = :semantic_content_sha256",
                )
            )
            params.update(
                {
                    "semantic_datasource": semantic_datasource,
                    "semantic_dialect": semantic_dialect,
                    "semantic_version": semantic_version,
                    "semantic_content_sha256": semantic_content_sha256,
                    "governance_validated": True,
                }
            )
        else:
            # 旧记录缺少目标标记，只兼容未指定知识库的本地检索。
            conditions.extend((
                "COALESCE(governance_validated, 0) = 0",
                "semantic_datasource IS NULL",
                "semantic_dialect IS NULL",
                "semantic_version IS NULL",
                "semantic_content_sha256 IS NULL",
            ))
            if target_database_id is None:
                conditions.extend((
                    "COALESCE(is_live_target, 0) = 0", "target_database_id IS NULL",
                    "target_database_id_type IS NULL",
                ))
            else:
                conditions.extend((
                    "is_live_target = 0", "target_database_id = :target_database_id",
                    "target_database_id_type = :target_database_id_type",
                ))
                params["target_database_id"] = target_database_id
                params["target_database_id_type"] = database_id_type(target_database_id)
        if dialect is not None:
            conditions.append("sql_dialect = :dialect")
            params["dialect"] = dialect
        where_clause = " AND ".join(conditions)
        query = f"""
        SELECT id, user_query, generated_sql, validation_status, execution_status, target_database_id,
               target_database_id_type,
               semantic_datasource, semantic_dialect, semantic_version,
               semantic_content_sha256, governance_validated
        FROM sql_generation_history
        WHERE {where_clause}
        ORDER BY created_at DESC, id DESC
        LIMIT :limit
        """
        return [_decode_history_target(row) for row in self.execute_query(query, params)]

    def session_history_sql(self, session_id: str, history_ids: list[int]) -> dict[int, str]:
        """一次核对聊天窗口的历史归属。执行时仍须复核完整的授权与 SQL。"""
        if not session_id or not history_ids:
            return {}
        rows = self.execute_query(
            """SELECT id, generated_sql FROM sql_generation_history
               WHERE session_id = :session AND validation_status = 'success'
                 AND id IN (SELECT value FROM json_each(:ids))
                 AND (target_database_id IS NULL OR target_database_id_type IN ('integer', 'text'))
                 AND (semantic_version IS NULL OR execution_status = 'pending')""",
            {"session": session_id, "ids": json.dumps(history_ids)},
        )
        return {row["id"]: row["generated_sql"] for row in rows}

    def get_history_detail(self, history_id: int) -> Optional[Dict]:
        """
        获取历史记录详情

        Args:
            history_id: 历史记录 ID

        Returns:
            Optional[Dict]: 历史记录详情
        """
        query = "SELECT * FROM sql_generation_history WHERE id = :history_id"
        results = self.execute_query(query, {"history_id": history_id})
        return _decode_history_target(results[0]) if results else None

    def get_schema_snapshot(self, table_name: Optional[str] = None) -> Dict[str, List[Dict]]:
        """在同一条 SQLite 查询中读取业务表和字段，按表名与字段序号排序。"""
        # CROSS JOIN 让 sqlite_master 先筛选表，再由 SQLite 内部展开对应的 PRAGMA。
        # 表名作为表值函数参数传入，带引号等特殊字符的标识符也无需拼接。
        params = {f"app_{i}": name for i, name in enumerate(sorted(SQLITE_APP_TABLES))}
        placeholders = ", ".join(f":{key}" for key in params)
        params["table_name"] = table_name
        rows = self.execute_query(
            f"""
            SELECT m.name AS table_name, c.cid AS id, c.name AS column_name,
                   c.type AS column_type, c."notnull" AS is_not_null,
                   c.pk AS pk, c.dflt_value AS default_value,
                   {SQLITE_KEY_KIND} AS key_kind
            FROM main.sqlite_master AS m
            CROSS JOIN pragma_table_xinfo(m.name, 'main') AS c
            WHERE m.type = 'table' AND c.hidden != 1 AND lower(m.name) NOT GLOB 'sqlite_*'
              AND lower(m.name) NOT IN ({placeholders})
              AND (:table_name IS NULL OR m.name = :table_name COLLATE NOCASE)
            ORDER BY m.name, c.cid
            """,
            params,
        )
        names_by_table: Dict[str, List[str]] = {}
        for column in rows:
            names_by_table.setdefault(column["table_name"], []).append(column["column_name"])
            annotate_column_key(column, column.pop("key_kind"))
            column.update(
                table_id=None, is_nullable=int(not column.pop("is_not_null")),
                is_primary_key=int(bool(column.pop("pk"))), column_comment="",
                created_at=None, updated_at=None,
            )
        tables = [
            {
                "id": None, "table_name": name, "table_comment": "", "properties": None,
                "database_name": self.database, "created_at": None, "updated_at": None,
                "columns": ",".join(names),
            }
            for name, names in names_by_table.items()
        ]
        return {"tables": tables, "columns": rows, "relationships": []}

    def get_table_schema(self, table_name: Optional[str] = None) -> List[Dict]:
        """返回业务表，保留历史客户端的列名拼接格式。"""
        return self.get_schema_snapshot(table_name or None)["tables"]

    def get_column_schema(self, table_name: str) -> List[Dict]:
        """按 SQLite 标识符规则查找业务表，返回规范表名及按列序排列的字段。"""
        if not table_name:
            return []
        return self.get_schema_snapshot(table_name)["columns"]

    def get_statistics(self) -> Dict:
        """
        获取统计信息。

        total_history/success_rate/avg_feedback_score：单合并查询（减少往返）。
        total_tables/total_columns：派生自 sqlite_master 真实业务表（复用
        get_schema_snapshot 边界：排除应用表及 SQLite 内部表，大小写归一）——
        迁移后注册表 table_schema/column_schema 已退化（0 行），不再是计数来源，
        否则 UI 显示"表数:0"而实有 8 业务表 102 列（Task 9 FIX-1）。

        Returns:
            Dict: 统计数据
        """
        query = """
            SELECT
                (SELECT COUNT(*) FROM sql_generation_history) AS total_history,
                (SELECT CASE WHEN COUNT(*) = 0 THEN NULL
                        ELSE SUM(CASE WHEN execution_status = 'success' THEN 1 ELSE 0 END) * 100.0 / COUNT(*)
                   END
                 FROM sql_generation_history WHERE execution_status != 'pending') AS success_rate,
                (SELECT AVG(feedback_score) FROM sql_generation_history WHERE feedback_score IS NOT NULL) AS avg_feedback_score
        """
        results = self.execute_query(query)
        if results:
            row = results[0]
            snapshot = self.get_schema_snapshot()
            return {
                'total_history': row.get('total_history', 0),
                'success_rate': row.get('success_rate'),
                'avg_feedback_score': row.get('avg_feedback_score'),
                'total_tables': len(snapshot['tables']),
                'total_columns': len(snapshot['columns']),
            }
        return {}
