"""侧栏与对话页在同一次 Streamlit 渲染中共享的目标目录。"""
from collections import Counter
from dataclasses import dataclass
from functools import cached_property

from loguru import logger

from config import NEO4J_ENABLED
from core.database_id import same_database_id
from core.live_db import LiveDbError, dialect_label, parse_live_target
from core.live_db.manager import LegacyTargetCatalog


def load_graph_choices(ctx, *, enabled: bool) -> list[dict] | None:
    """None 表示目录不可核验，空列表表示查询成功且确实没有可用库。"""
    client = getattr(ctx, "neo4j_client", None)
    if not enabled or not getattr(client, "driver", None):
        return None

    from core.lineage import list_knowledge_bases

    choices = []
    seen = set()
    try:
        for db in list_knowledge_bases(client):
            db_id = db.get("id")
            name = db.get("name")
            if (
                type(db_id) not in (str, int) or db_id in seen
                or (isinstance(db_id, str) and (not db_id.strip() or db_id.startswith("live:")))
                or name is None or not str(name).strip()
            ):
                continue
            dialect = str(db.get("db_type") or "hive").lower()
            choices.append({
                "id": db_id,
                "label": f"{name} ({dialect})",
                "dialect": dialect,
                "name": str(name),
            })
            seen.add(db_id)
    except Exception as e:
        logger.warning("获取数据库列表失败 ({})", type(e).__name__)
        return None
    return choices


def choices_by_label(choices: list[dict], *, field: str = "label") -> dict[str, dict]:
    """同名目标展示稳定的来源 ID，避免后一个目标覆盖前一个。"""
    counts = Counter(choice[field] for choice in choices)
    labels = {}
    for choice in choices:
        label, target = choice[field], choice["id"]
        if counts[label] > 1:
            # 同名库可能同时存在整数 0 和文本 "0"，保留可见的类型差异。
            suffix = repr(target) if isinstance(target, str) and target.removeprefix("-").isdigit() else target
            if isinstance(target, str) and target.startswith("livedb:"):
                # 从同一连接构建的不同快照可能重名。不要在侧栏打印完整版本串。
                version = target.rsplit(":", 1)[-1]
                if len(version) == 64:
                    suffix = version[:8]
            label = f"{label} [{suffix}]"
        # 原始库名本身也可能包含方括号，不能覆盖已有的选项。
        base = label
        index = 1
        while label in labels:
            index += 1
            label = f"{base} ({index})"
        labels[label] = choice
    return labels


@dataclass(frozen=True)
class ConversationTarget:
    kind: str
    name: str = ""
    status: str = ""
    checked_at: str = ""


# 业务目标版本保持会话隔离，最后一项仅使旧检测结果在换凭据、复测后失效。
ProbeKey = tuple[str, str, str]


@dataclass(frozen=True)
class ConnectionCheck:
    status: str
    checked_at: str


class DatabaseCatalog:
    """只在当前页面内复用查询。切换、生成和执行仍各自核对最新绑定。"""

    def __init__(self, ctx, *, graph_choices: list[dict] | None = None):
        self.ctx = ctx
        self.checks: dict[ProbeKey, ConnectionCheck] = {}
        self.checking: ProbeKey | None = None
        self.waiting_for_slot = False
        self.check_started: float = 0
        if graph_choices is not None:
            self.graph_choices = graph_choices

    @cached_property
    def graph_choices(self) -> list[dict] | None:
        return load_graph_choices(self.ctx, enabled=NEO4J_ENABLED)

    @cached_property
    def live(self) -> LegacyTargetCatalog | None:
        manager = getattr(self.ctx, "live_manager", None)
        if manager is None:
            return None
        try:
            read_catalog = getattr(manager, "legacy_target_catalog", None)
            if callable(read_catalog):
                catalog = read_catalog()
                if isinstance(catalog, LegacyTargetCatalog):
                    return catalog
            # 兼容只有单目标版本接口的管理器。每个连接只核对一次。
            result = LegacyTargetCatalog()
            for row in manager.list_legacy_targets():
                target = row["id"]
                try:
                    revision = manager.target_revision(target)
                except (LiveDbError, ValueError, OSError):
                    revision = None
                if isinstance(revision, str) and revision.strip():
                    result.targets.append({**row, "target_revision": revision})
                else:
                    result.unverified_ids.add(target)
            return result
        except Exception as exc:
            logger.warning("读取活体数据库清单失败 ({})", type(exc).__name__)
            return None

    @cached_property
    def _graph_names(self) -> dict[str | int, str]:
        labels = choices_by_label(self.graph_choices or [], field="name")
        return {row["id"]: name for name, row in labels.items()}

    @cached_property
    def _live_targets(self) -> dict[str, dict]:
        return {row["id"]: row for row in self.live.targets} if self.live else {}

    def connection_key(self, database_id: str) -> ProbeKey | None:
        """仅使用本次目录，列出会话时绝不访问业务数据库。"""
        target = parse_live_target(database_id)
        if (not target or not self.live or database_id in self.live.unverified_ids
                or (target[1] is not None and not self.live.named_catalog_available)):
            return None
        row = self._live_targets.get(database_id)
        if not row:
            return None
        return database_id, row["target_revision"], self.live.probe_keys.get(database_id, "")

    def refresh_live(self) -> None:
        """连接检测期间配置可能被其他窗口修改，只刷新本地目录。"""
        self.__dict__.pop("live", None)
        self.__dict__.pop("_live_targets", None)

    def resolve_selection(self, choice: dict) -> dict | None:
        """用旧选项的 ID 和版本核对本次目录，不能根据同名新选项推断目标。"""
        target = choice["id"]
        if isinstance(target, str) and target.startswith("live:"):
            current = self._live_targets.get(target)
            if current and current["target_revision"] == choice.get("target_revision"):
                return current
            return None
        return next((row for row in self.graph_choices or []
                     if same_database_id(row["id"], target) and row["dialect"] == choice["dialect"]), None)

    def conversation_target(self, conv: dict) -> ConversationTarget:
        database_id = conv.get("database_id")
        if conv.get("database_id_ambiguous"):
            return ConversationTarget("graph", status="需重选")
        if database_id is None:
            return ConversationTarget("unbound", status="需重选" if conv.get("message_count") else "")

        saved = conv.get("database_name") or ""
        if not (isinstance(database_id, str) and database_id.startswith("live:")):
            if self.graph_choices is None:
                return ConversationTarget("graph", saved, "待核验")
            if database_id not in self._graph_names:
                return ConversationTarget("graph", saved, "已失效")
            return ConversationTarget("graph", self._graph_names[database_id])

        target = parse_live_target(database_id)
        if target and target[1] is None and not saved:
            saved = dialect_label(target[0])
        revision = conv.get("target_revision")
        if not target or not revision:
            return ConversationTarget("live", saved, "已失效")
        if (self.live is None or database_id in self.live.unverified_ids
                or (target[1] is not None and not self.live.named_catalog_available)):
            return ConversationTarget("live", saved, "待核验")
        key = self.connection_key(database_id)
        if not key or key[1] != revision:
            # 同一连接 ID 改指另一数据库时，不能拿新库的名字标识原会话。
            return ConversationTarget("live", saved, "已失效")
        name = self._live_targets[database_id]["name"]
        if self.checking == key:
            return ConversationTarget("live", name, "检测中")
        check = self.checks.get(key)
        if not check:
            return ConversationTarget("live", name, "未检测")
        return ConversationTarget("live", name, check.status, check.checked_at)
