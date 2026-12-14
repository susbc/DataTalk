"""
血缘知识库测试（方案 §1-§13 落地验证）。

覆盖：AST 解析黄金集、引用/唯一性校验、Neo4j 幂等导入、
Text2SQL 上下文构建、标准 JSON 模板、查询仓库 Cypher。
"""
import json
from contextlib import contextmanager

import pytest

from core.lineage import (
    HiveSqlLineageParser,
    LineageContextBuilder,
    LineageDocument,
    LineageNeo4jLoader,
    LineageQueryRepository,
    LineageValidator,
    clear_lineage_edges_for_db,
    count_lineage_edges_for_db,
    extract_terms,
    lineage_template_json,
    list_knowledge_bases,
    validate_document,
)
from core.lineage.models import ColumnLineageEdge, ParseStatus

# 方案 §4.2 示例 SQL：INSERT OVERWRITE + 静态分区 + CAST
SAMPLE_SQL = """
INSERT OVERWRITE TABLE dwd.dwd_order_detail PARTITION (dt='2024-01-01')
SELECT oi.order_id AS order_id,
       oi.user_id,
       CAST(oi.pay_amount AS DECIMAL(18,2)) AS pay_amount
FROM ods.ods_order_info oi
WHERE oi.dt = '2024-01-01'
"""

SAMPLE_HINT = {
    "ods.ods_order_info": {
        "order_id": "BIGINT", "user_id": "BIGINT",
        "pay_amount": "DECIMAL(18,2)", "dt": "STRING",
    },
    "dwd.dwd_order_detail": {
        "order_id": "BIGINT", "user_id": "BIGINT",
        "pay_amount": "DECIMAL(18,2)", "dt": "STRING",
    },
}


def _parse(sql, hint=None, **kwargs):
    parser = HiveSqlLineageParser(
        catalog="hive", environment="prod",
        schema_hint=hint or SAMPLE_HINT, **kwargs)
    return parser.parse(sql, task_id="54968467",
                        process_name="dwd_order_detail_daily")


# ==================== 解析器黄金集 ====================

class TestLineageParser:
    """方案 §6 解析规则黄金用例。"""

    def test_sample_insert_overwrite(self):
        """方案 §4.2 示例：字段级血缘、分类与依赖与期望一致。"""
        doc = _parse(SAMPLE_SQL)
        d = doc.to_dict()

        # 表级血缘：ods → dwd
        assert [(e["source_table_id"], e["target_table_id"])
                for e in d["table_lineage"]] == [(
                    "table:hive:prod:ods.ods_order_info",
                    "table:hive:prod:dwd.dwd_order_detail")]

        # 字段级血缘：3 条，来源/分类正确
        edges = {e["target_column_id"].rsplit(".", 1)[-1]: e
                 for e in d["column_lineage"]}
        assert set(edges) == {"order_id", "user_id", "pay_amount"}
        assert edges["order_id"]["source_column_ids"] == [
            "column:hive:prod:ods.ods_order_info.order_id"]
        assert edges["order_id"]["relation_type"] == "DIRECT"
        assert edges["pay_amount"]["relation_type"] == "CAST"
        assert edges["pay_amount"]["source_column_ids"] == [
            "column:hive:prod:ods.ods_order_info.pay_amount"]

        # 依赖：WHERE 过滤 + 静态分区 PARTITION_FILTER
        dtypes = sorted(e["dependency_type"] for e in d["dependency_lineage"])
        assert dtypes == ["FILTER", "PARTITION_FILTER"]

        assert d["parse_issues"] == []
        assert d["sql_versions"][0]["parse_status"] == ParseStatus.SUCCESS.value

    def test_join_aggregation_case_classification(self):
        """JOIN/聚合/CASE 分类与 JOIN_KEY 依赖（§6.5）。"""
        sql = """
        INSERT OVERWRITE TABLE dws.dws_user_summary
        SELECT u.user_id,
               COUNT(o.order_id) AS order_cnt,
               CASE WHEN SUM(o.pay_amount) > 100 THEN 1 ELSE 0 END AS is_high
        FROM ods.ods_user u
        JOIN ods.ods_order o ON u.user_id = o.user_id
        GROUP BY u.user_id
        """
        hint = {
            "ods.ods_user": {"user_id": "BIGINT"},
            "ods.ods_order": {"order_id": "BIGINT", "user_id": "BIGINT",
                              "pay_amount": "DECIMAL(18,2)"},
            "dws.dws_user_summary": {"user_id": "BIGINT",
                                     "order_cnt": "BIGINT",
                                     "is_high": "INT"},
        }
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        edges = {e["target_column_id"].rsplit(".", 1)[-1]: e
                 for e in d["column_lineage"]}
        assert edges["order_cnt"]["relation_type"] == "AGGREGATION"
        assert edges["is_high"]["relation_type"] == "CONDITIONAL"
        assert edges["user_id"]["relation_type"] == "DIRECT"
        # JOIN 条件产生 JOIN_KEY 依赖，GROUP BY 产生 GROUP_BY 依赖
        dtypes = {e["dependency_type"] for e in d["dependency_lineage"]}
        assert "JOIN_KEY" in dtypes
        assert "GROUP_BY" in dtypes

    def test_cte_scope_passthrough(self):
        """CTE 穿透：引用 CTE 输出列应解析到物理源表（§6.2）。"""
        sql = """
        INSERT OVERWRITE TABLE dwd.dwd_order_detail
        WITH src AS (
            SELECT order_id, pay_amount FROM ods.ods_order_info
        )
        SELECT s.order_id, s.pay_amount FROM src s
        """
        hint = {
            "ods.ods_order_info": {"order_id": "BIGINT",
                                   "pay_amount": "DECIMAL(18,2)"},
            "dwd.dwd_order_detail": {"order_id": "BIGINT",
                                     "pay_amount": "DECIMAL(18,2)"},
        }
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        edges = {e["target_column_id"].rsplit(".", 1)[-1]: e
                 for e in d["column_lineage"]}
        assert edges["order_id"]["source_column_ids"] == [
            "column:hive:prod:ods.ods_order_info.order_id"]
        assert edges["pay_amount"]["source_column_ids"] == [
            "column:hive:prod:ods.ods_order_info.pay_amount"]
        assert d["parse_issues"] == []

    def test_ambiguous_column_no_edge(self):
        """同名字段歧义：只记 issue 不连边，状态 PARTIAL（§1.3 不猜）。"""
        sql = """
        INSERT OVERWRITE TABLE dwd.dwd_join_result
        SELECT id, a.val FROM ods.ods_a a JOIN ods.ods_b b ON a.key = b.key
        """
        hint = {
            "ods.ods_a": {"id": "BIGINT", "val": "STRING", "key": "BIGINT"},
            "ods.ods_b": {"id": "BIGINT", "key": "BIGINT"},
            "dwd.dwd_join_result": {"id": "BIGINT", "val": "STRING"},
        }
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        issues = [i["issue_code"] for i in d["parse_issues"]]
        assert "AMBIGUOUS_COLUMN_REFERENCE" in issues
        # 歧义字段不连边；可解析的 val 正常连边
        targets = {e["target_column_id"].rsplit(".", 1)[-1]
                   for e in d["column_lineage"]}
        assert "id" not in targets
        assert "val" in targets
        assert d["sql_versions"][0]["parse_status"] == ParseStatus.PARTIAL.value

    def test_select_star_expansion(self):
        """单源 SELECT * + 已知 Schema 展开；多源不展开（§6.4）。"""
        doc = _parse(
            "INSERT OVERWRITE TABLE dwd.dwd_copy "
            "SELECT * FROM ods.ods_order_info",
            hint={"ods.ods_order_info": dict(SAMPLE_HINT["ods.ods_order_info"]),
                  "dwd.dwd_copy": dict(SAMPLE_HINT["dwd.dwd_order_detail"])})
        d = doc.to_dict()
        # hint 4 列全部展开
        assert len(d["column_lineage"]) == 4

        doc2 = _parse(
            "INSERT OVERWRITE TABLE dwd.dwd_bad "
            "SELECT * FROM ods.ods_order_info a JOIN ods.ods_user b "
            "ON a.user_id = b.user_id",
            hint={"ods.ods_order_info": dict(SAMPLE_HINT["ods.ods_order_info"]),
                  "ods.ods_user": {"user_id": "BIGINT"},
                  "dwd.dwd_bad": {"order_id": "BIGINT"}})
        d2 = doc2.to_dict()
        assert any(i["issue_code"] == "SELECT_STAR_UNRESOLVED"
                   for i in d2["parse_issues"])

    def test_cast_and_constant(self):
        """CAST 与常量投影分类（§6.5）。"""
        sql = """
        INSERT OVERWRITE TABLE dwd.dwd_cast_const
        SELECT CAST(oi.order_id AS STRING) AS order_id_str, 1 AS one_col
        FROM ods.ods_order_info oi
        """
        hint = {
            "ods.ods_order_info": {"order_id": "BIGINT"},
            "dwd.dwd_cast_const": {"order_id_str": "STRING",
                                   "one_col": "INT"},
        }
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        edges = {e["target_column_id"].rsplit(".", 1)[-1]: e
                 for e in d["column_lineage"]}
        assert edges["order_id_str"]["relation_type"] == "CAST"
        assert edges["one_col"]["relation_type"] == "CONSTANT"

    def test_multi_statement(self):
        """多语句：每个 INSERT 一个 SqlVersion，全部成功。"""
        sql = """
        INSERT OVERWRITE TABLE dwd.dwd_a SELECT order_id FROM ods.ods_order_info;
        INSERT OVERWRITE TABLE dwd.dwd_b SELECT user_id FROM ods.ods_order_info;
        """
        hint = {
            "ods.ods_order_info": {"order_id": "BIGINT", "user_id": "BIGINT"},
            "dwd.dwd_a": {"order_id": "BIGINT"},
            "dwd.dwd_b": {"user_id": "BIGINT"},
        }
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        assert len(d["sql_versions"]) == 2
        assert all(s["parse_status"] == ParseStatus.SUCCESS.value
                   for s in d["sql_versions"])
        assert len(d["table_lineage"]) == 2

    def test_pure_select_records_source_tables(self):
        """纯 SELECT：不产字段边，但源表节点落库（READS 语义可见）。"""
        doc = _parse("SELECT order_id FROM ods.ods_order_info")
        d = doc.to_dict()
        assert [t["id"] for t in d["tables"]] == [
            "table:hive:prod:ods.ods_order_info"]
        assert d["column_lineage"] == []
        assert d["table_lineage"] == []
        assert d["sql_versions"][0]["parse_status"] == ParseStatus.SUCCESS.value

    def test_unparseable_sql_failed(self):
        """无法解析的 SQL：FAILED + SQL_PARSE_ERROR。"""
        doc = _parse("INSERT OVERWRITE TABLE;;;;")
        d = doc.to_dict()
        assert d["sql_versions"][0]["parse_status"] == ParseStatus.FAILED.value
        assert any(i["issue_code"] == "SQL_PARSE_ERROR"
                   for i in d["parse_issues"])

    def test_create_table_ddl_registers_metadata(self):
        """CREATE TABLE DDL：注册表/字段/分区，状态 SUCCESS（真实脚本形态）。"""
        sql = """
        CREATE TABLE IF NOT EXISTS ods.user_order (
            order_id     string COMMENT '订单ID',
            pay_amount   decimal(18,2) NOT NULL,
            dt           string
        )
        PARTITIONED BY (dt string)
        STORED AS ORC
        COMMENT '订单原始表'
        """
        doc = _parse(sql)
        d = doc.to_dict()
        assert d["sql_versions"][0]["parse_status"] == ParseStatus.SUCCESS.value
        assert d["parse_issues"] == []
        node = doc.table_index()["table:hive:prod:ods.user_order"]
        assert node.comment == "订单原始表"
        assert node.storage_format == "ORC"
        cols = {c.name: c for c in node.columns}
        # dt 同时写在列列表与 PARTITIONED BY：只登记一次且带分区标记
        assert list(cols) == ["order_id", "pay_amount", "dt"]
        assert cols["dt"].is_partition_key is True
        assert cols["pay_amount"].is_nullable is False
        assert cols["order_id"].comment == "订单ID"
        assert node.partition_keys == ["dt"]

    def test_ddl_schema_reused_for_later_insert(self):
        """同脚本 DDL 沉淀为 schema：后续 INSERT 目标按位置对齐（§6.4）。"""
        sql = """
        CREATE TABLE IF NOT EXISTS dwd.dwd_order_detail (
            order_id    string,
            pay_amount  decimal(18,2),
            dt          string
        ) PARTITIONED BY (dt string);
        INSERT OVERWRITE TABLE dwd.dwd_order_detail PARTITION (dt = '2024-01-01')
        SELECT oi.order_id, oi.pay_amount
        FROM ods.ods_order_info oi
        WHERE oi.dt = '2024-01-01'
        """
        hint = {"ods.ods_order_info": {"order_id": "STRING",
                                       "pay_amount": "DECIMAL(18,2)",
                                       "dt": "STRING"}}
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        assert [s["parse_status"] for s in d["sql_versions"]] == \
            [ParseStatus.SUCCESS.value, ParseStatus.SUCCESS.value]
        assert d["parse_issues"] == []
        edges = {e["target_column_id"].rsplit(".", 1)[-1]: e
                 for e in d["column_lineage"]}
        # 静态分区 dt 被剔除出目标对齐：两条投影分别对齐 order_id/pay_amount
        assert set(edges) == {"order_id", "pay_amount"}
        assert edges["order_id"]["source_column_ids"] == [
            "column:hive:prod:ods.ods_order_info.order_id"]

    def test_unknown_target_reports_actionable_hint(self):
        """目标表无 DDL/元数据：不猜，issue 提示可附 CREATE TABLE DDL。"""
        sql = """
        INSERT OVERWRITE TABLE dwd.dwd_no_ddl PARTITION (dt = '2024-01-01')
        SELECT oi.order_id FROM ods.ods_order_info oi
        """
        doc = _parse(sql)
        d = doc.to_dict()
        issues = [i for i in d["parse_issues"]
                  if i["issue_code"] == "INSERT_TARGET_UNRESOLVED"]
        assert len(issues) == 1
        assert "CREATE TABLE DDL" in issues[0]["suggestion"]
        # 表级血缘仍保留，状态 PARTIAL
        assert len(d["table_lineage"]) == 1
        assert d["sql_versions"][0]["parse_status"] == ParseStatus.PARTIAL.value

    def test_create_database_and_set_statements(self):
        """CREATE DATABASE / SET：真实脚本常见，登记库节点、SET 记 SUCCESS。"""
        sql = """
        CREATE DATABASE IF NOT EXISTS ods COMMENT '操作数据层';
        SET hive.exec.dynamic.partition = true;
        CREATE TABLE IF NOT EXISTS ods.t1 (a string);
        """
        doc = _parse(sql)
        d = doc.to_dict()
        assert [s["parse_status"] for s in d["sql_versions"]] == \
            [ParseStatus.SUCCESS.value] * 3
        assert [db["name"] for db in d["databases"]] == ["ods"]
        assert d["parse_issues"] == []

    def test_union_all_multi_branch(self):
        """UNION ALL 多分支 INSERT：两分支各自解析并对齐同一目标表。"""
        sql = """
        CREATE TABLE dim.dim_user_zip (
            user_id string, user_name string, start_date string, end_date string
        );
        INSERT OVERWRITE TABLE dim.dim_user_zip
        SELECT old.user_id, old.user_name, old.start_date,
               CASE WHEN new.user_id IS NOT NULL
                    THEN date_sub('2024-01-01', 1) ELSE old.end_date END AS end_date
        FROM dim.dim_user_zip old
        LEFT JOIN (SELECT DISTINCT user_id FROM ods.ods_user) new
            ON old.user_id = new.user_id
        WHERE old.end_date = '9999-12-31'
        UNION ALL
        SELECT user_id, user_name, '2024-01-01' AS start_date,
               '9999-12-31' AS end_date
        FROM ods.ods_user WHERE dt = '2024-01-01'
        """
        hint = {"ods.ods_user": {"user_id": "STRING", "user_name": "STRING",
                                 "dt": "STRING"}}
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        # DDL + INSERT 均成功，无歧义/不支持报错
        assert [s["parse_status"] for s in d["sql_versions"]] == \
            [ParseStatus.SUCCESS.value, ParseStatus.SUCCESS.value]
        assert d["parse_issues"] == []
        zip_edges = [e for e in d["column_lineage"]
                     if "dim_user_zip" in e["target_column_id"]]
        assert len(zip_edges) == 8  # 两分支各 4 条
        # 边 ID 全局唯一（分支序号隔离）
        ids = [e["id"] for e in d["column_lineage"]]
        assert len(ids) == len(set(ids))
        # 第二分支 user_id 来自 ods.ods_user
        branch1 = [e for e in zip_edges if ":b1:" in e["id"]]
        user_id_edge = next(e for e in branch1
                            if e["target_column_id"].endswith("user_id"))
        assert user_id_edge["source_column_ids"] == [
            "column:hive:prod:ods.ods_user.user_id"]
        # 自引用 + 新用户两路表级血缘
        pairs = {(e["source_table_id"].split(":")[-1],
                  e["target_table_id"].split(":")[-1])
                 for e in d["table_lineage"]}
        assert ("dim.dim_user_zip", "dim.dim_user_zip") in pairs
        assert ("ods.ods_user", "dim.dim_user_zip") in pairs

    def test_sibling_cte_not_ambiguous(self):
        """兄弟 CTE 的同名列不算歧义：只按各自 FROM 源解析。"""
        sql = """
        CREATE TABLE ads.t (category_id string, city_order_cnt bigint)
            PARTITIONED BY (dt string);
        INSERT OVERWRITE TABLE ads.t PARTITION (dt = '2024-01-01')
        WITH category_stat AS (
            SELECT category_id, order_cnt FROM dws.dws_category_sales_d
        ),
        city_stat AS (
            SELECT city_code, order_cnt FROM dws.dws_city_sales_d
        )
        SELECT c.category_id, ci.order_cnt AS city_order_cnt
        FROM category_stat c
        LEFT JOIN city_stat ci ON 1 = 1
        """
        hint = {
            "dws.dws_category_sales_d": {"category_id": "STRING",
                                         "order_cnt": "BIGINT"},
            "dws.dws_city_sales_d": {"city_code": "STRING",
                                     "order_cnt": "BIGINT"},
        }
        doc = _parse(sql, hint=hint)
        d = doc.to_dict()
        assert d["parse_issues"] == []
        assert d["sql_versions"][1]["parse_status"] == ParseStatus.SUCCESS.value
        edge = next(e for e in d["column_lineage"]
                    if e["target_column_id"].endswith("city_order_cnt"))
        assert edge["source_column_ids"] == [
            "column:hive:prod:dws.dws_city_sales_d.order_cnt"]

    def test_partition_only_column_registered(self):
        """分区列只写在 PARTITIONED BY：补登记字段节点，校验零错误。"""
        sql = """
        CREATE TABLE ods.t2 (a string COMMENT '字段A')
        PARTITIONED BY (dt string) STORED AS ORC
        """
        doc = _parse(sql)
        node = doc.table_index()["table:hive:prod:ods.t2"]
        assert [c.name for c in node.columns] == ["a", "dt"]
        assert node.columns[-1].is_partition_key is True
        assert LineageValidator().validate(doc)["errors"] == []

    def test_dynamic_partition_tail_alignment(self):
        """动态分区：目标 Schema 尾部列对齐分区列（§6.4）。"""
        sql = """
        INSERT OVERWRITE TABLE dwd.dwd_order_detail PARTITION (dt)
        SELECT oi.order_id, oi.user_id, oi.pay_amount, oi.dt
        FROM ods.ods_order_info oi
        """
        doc = _parse(sql)
        d = doc.to_dict()
        targets = {e["target_column_id"].rsplit(".", 1)[-1]
                   for e in d["column_lineage"]}
        assert "dt" in targets
        assert "order_id" in targets


# ==================== 校验器 ====================

class TestLineageValidator:
    """§9.3 引用完整性与 ID 唯一性。"""

    @pytest.fixture()
    def base_doc(self):
        return LineageDocument.from_dict(json.loads(lineage_template_json()))

    def test_template_is_clean(self, base_doc):
        result = LineageValidator().validate(base_doc)
        assert result["errors"] == []
        assert result["warnings"] == []

    def test_duplicate_id_detected(self, base_doc):
        base_doc.tables.append(base_doc.tables[0])
        result = LineageValidator().validate(base_doc)
        assert any("ID 重复" in e for e in result["errors"])

    def test_dangling_table_lineage(self, base_doc):
        edge = base_doc.table_lineage[0]
        edge.source_table_id = "table:hive:prod:ghost.no_such"
        result = LineageValidator().validate(base_doc)
        assert any("源表不存在" in e for e in result["errors"])

    def test_partition_key_must_exist(self, base_doc):
        base_doc.tables[0].partition_keys = ["not_a_column"]
        result = LineageValidator().validate(base_doc)
        assert any("partition_key" in e for e in result["errors"])

    def test_type_mismatch_is_warning_not_error(self, base_doc):
        col = base_doc.tables[0].columns[0]
        col.data_type = "STRING"
        # 找一个字段血缘边让其源/目标类型不同
        for edge in base_doc.column_lineage:
            for c in base_doc.tables[1].columns:
                if c.id == edge.target_column_id:
                    c.data_type = "INT"
        result = LineageValidator().validate(base_doc)
        assert any("类型不一致" in w for w in result["warnings"])

    def test_validate_document_bad_structure(self):
        result = validate_document({"tables": "not-a-list",
                                  "metadata": {"schema_version": "1.0.0"}})
        assert result["errors"] and "结构不合法" in result["errors"][0]

    def test_unknown_layer_allowed(self, base_doc):
        base_doc.tables[0].layer_id = "layer:UNKNOWN_CUSTOM"
        result = LineageValidator().validate(base_doc)
        assert not any("layer" in e for e in result["errors"])


# ==================== Neo4j 导入 ====================

class _RecordingClient:
    """录制查询的假 Neo4j 客户端。"""

    def __init__(self):
        self.driver = True
        self.queries = []
        self.query_atomic = []
        self.results = []
        self.atomic_entered = False
        self.atomic_depth = 0

    def execute_query(self, cypher, params=None, *, raise_on_error=False):
        self.queries.append((cypher, params))
        self.query_atomic.append(self.atomic_depth > 0)
        return self.results.pop(0) if self.results else []

    def _execute_write(self, cypher, params=None):
        return self.execute_query(cypher, params)

    @contextmanager
    def atomic_writes(self, *, validator=None):
        self.validator = validator
        self.atomic_entered = True
        self.atomic_depth += 1
        try:
            yield
        finally:
            self.atomic_depth -= 1


class TestLineageLoader:
    """§7 幂等导入：约束、MERGE、证据属性、原子批次。"""

    @pytest.fixture()
    def client(self):
        return _RecordingClient()

    def _load_template(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        return LineageNeo4jLoader(client).load(doc)

    def test_constraints_and_indexes_created(self, client):
        self._load_template(client)
        ddls = [q for q, _ in client.queries
                if q.strip().upper().startswith(("CREATE CONSTRAINT",
                                                 "CREATE INDEX"))]
        assert len(ddls) == 7 + 4  # §7.1 七约束 + §7.2 四索引

    def test_all_writes_are_merge(self, client):
        self._load_template(client)
        writes = [q for q, _ in client.queries
                  if q.strip().upper().startswith("UNWIND")]
        assert writes, "应有 UNWIND 批量写入"
        assert all("MERGE" in q for q in writes), "幂等导入禁止 CREATE"

    def test_load_inside_atomic_writes(self, client):
        self._load_template(client)
        assert client.atomic_entered is True

    def test_requires_connected_client(self):
        class NoDriver:
            driver = None
        with pytest.raises(ConnectionError):
            LineageNeo4jLoader(NoDriver())

    def test_multi_source_edge_shared_group(self, client):
        """多源字段拆边后共用 lineage_group_id（§7.5）。"""
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        doc.column_lineage.append(ColumnLineageEdge(
            id="column-lineage:multi:1", lineage_group_id="group:multi:1",
            source_column_ids=[doc.tables[0].columns[0].id,
                               doc.tables[0].columns[1].id],
            target_column_id=doc.tables[1].columns[0].id,
            relation_type="EXPRESSION", process_id=doc.processes[0].id,
            sql_version_id=doc.sql_versions[0].id,
        ))
        LineageNeo4jLoader(client).load(doc)
        col_rows = []
        for q, params in client.queries:
            if "lineage_group_id" in q and params and "rows" in params:
                col_rows.extend(params["rows"])
        groups = [r for r in col_rows
                  if r["lineage_group_id"] == "group:multi:1"]
        assert len(groups) == 2
        assert {g["lineage_group_id"] for g in groups} == {"group:multi:1"}
        assert {g["source"] for g in groups} == {
            doc.tables[0].columns[0].id, doc.tables[0].columns[1].id}

    def test_target_database_is_single_shared_warehouse(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        target = {"id": "kb:warehouse", "name": "企业数仓", "db_type": "hive"}
        stats = LineageNeo4jLoader(client).load(doc, target_database=target)

        assert stats["written"] > len(doc.tables)
        db_writes = [(q, p) for q, p in client.queries
                     if "MERGE (n:Database" in q]
        assert len(db_writes) == 1
        assert "MERGE (n:Database {id: row.id})" in db_writes[0][0]
        assert db_writes[0][1]["rows"][0]["id"] == "kb:warehouse"
        assert db_writes[0][1]["rows"][0]["db_language"] == "SQL"
        # 目标模式下不再按 ods/dwd 等物理库创建 Database 节点。
        assert not any("MERGE (d:Database" in q for q, _ in client.queries)

        contains = next(p["rows"] for q, p in client.queries
                        if "MATCH (d:Database), (t:Table" in q)
        assert len(contains) == len(doc.tables)
        assert {row["database_id"] for row in contains} == {"kb:warehouse"}

    def test_existing_id_only_database_merges_by_id(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        target = {
            "id": "database:hive:prod:ods", "name": "ods",
            "_merge_property": "id",
        }
        LineageNeo4jLoader(client).load(doc, target_database=target)
        query = next(q for q, _ in client.queries
                     if "MERGE (n:Database" in q)
        assert "MERGE (n:Database {id: row.id})" in query
        assert "coalesce(n.database_id, row.id)" in query

    def test_target_load_infers_all_hive_layers(self, client):
        doc = _parse("""
            CREATE TABLE dim.dim_user (user_id string);
            CREATE TABLE dwm.dwm_user (user_id string);
            CREATE TABLE dws.dws_user (user_id string);
        """)
        LineageNeo4jLoader(client).load(
            doc, target_database={"id": "kb:hive", "name": "Hive 数仓"})
        layer_query, layer_params = next(
            (q, p) for q, p in client.queries
            if "MERGE (n:Layer" in q)
        assert "MERGE" in layer_query
        assert {row["id"] for row in layer_params["rows"]} == {
            "layer:DIM", "layer:DWM", "layer:DWS"}
        contains = next(p["rows"] for q, p in client.queries
                        if "MERGE (l)-[r:CONTAINS]->(t)" in q)
        assert {row["layer_id"] for row in contains} == {
            "layer:DIM", "layer:DWM", "layer:DWS"}

    def test_replace_clears_before_merges_inside_atomic_batch(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        LineageNeo4jLoader(client).load(
            doc,
            target_database={"id": "kb:warehouse", "name": "企业数仓"},
            replace_existing=True,
        )
        clear_index = next(i for i, (q, _) in enumerate(client.queries)
                           if "DELETE r" in q)
        first_merge = next(i for i, (q, _) in enumerate(client.queries)
                           if q.strip().startswith("UNWIND"))
        assert clear_index < first_merge
        assert client.query_atomic[clear_index]
        assert all(client.query_atomic[clear_index:])
        clear_query = client.queries[clear_index]
        assert clear_query[1] == {"db": "kb:warehouse"}
        assert "DERIVES_TO|DEPENDS_ON" in clear_query[0]
        assert "CONNECTS" not in clear_query[0]

    def test_replace_without_target_is_rejected(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        with pytest.raises(ValueError, match="目标知识库"):
            LineageNeo4jLoader(client).load(doc, replace_existing=True)

    def test_collision_with_other_database_aborts_even_without_ui_revision(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        LineageNeo4jLoader(client).load(doc, {"id": "sales"})
        revision = next(p["rows"][0]["revision"] for q, p in client.queries if "MERGE (n:Database" in q)

        class MixedOwners:
            def run(self, query, params):
                assert params["db"] == "sales"
                if "AS revision" in query:
                    return [{"revision": revision}]
                assert set(params["tables"]) == set(doc.table_index())
                assert set(params["columns"]) == set(doc.column_index())
                assert set(params["processes"]) == set(doc.process_index())
                assert set(params["versions"]) == set(doc.sql_version_index())
                return [{"conflict": 1}]

        with pytest.raises(ValueError, match="其他知识库"):
            client.validator(MixedOwners())

    def test_unknown_lineage_endpoint_fails_before_writes(self, client):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        doc.table_lineage[0].source_table_id = "not-in-document"
        with pytest.raises(ValueError, match="无效引用"):
            LineageNeo4jLoader(client).load(doc, {"id": "sales"}, replace_existing=True)
        assert not client.queries

    @pytest.mark.parametrize("expected", [None, "", "earlier"])
    def test_revision_conflict_aborts_atomic_batch(self, client, expected):
        doc = LineageDocument.from_dict(json.loads(lineage_template_json()))
        target = {"id": "kb:sales", "name": "订单", "_lineage_revision": expected}

        class ChangedTransaction:
            def run(self, query, params):
                assert params == {"db": "kb:sales"}
                return [{"revision": "changed"}]

        @contextmanager
        def atomic_writes(*, validator):
            yield
            validator(ChangedTransaction())
            pytest.fail("未拦截失效版本")

        client.atomic_writes = atomic_writes
        with pytest.raises(ValueError, match="已变更"):
            LineageNeo4jLoader(client).load(doc, target, replace_existing=expected is not None)
        query, params = next((q, p) for q, p in client.queries if "MERGE (n:Database" in q)
        assert "ON MATCH SET n.lineage_revision" in query
        assert params["rows"][0]["expected_revision"] == expected


# ==================== 查询仓库 ====================

class TestLineageQueries:
    """§8 Cypher：深度上限、方向、知识库范围与关键模式。"""

    def test_depth_clamped(self):
        client = _RecordingClient()
        repo = LineageQueryRepository(client)
        repo.table_upstream("table:x", depth=999)
        cypher = client.queries[-1][0]
        assert "*1..10" in cypher  # 深度上限 10

    def test_upstream_direction(self):
        client = _RecordingClient()
        repo = LineageQueryRepository(client)
        repo.table_direct_upstream("table:x")
        cypher = client.queries[-1][0]
        assert "<-[r:DERIVES_TO]-" in cypher

    def test_search_tables_filters_empty_terms(self):
        client = _RecordingClient()
        repo = LineageQueryRepository(client)
        assert repo.search_tables([]) == []
        assert client.queries == []

    def test_search_tables_scopes_to_database(self):
        client = _RecordingClient()
        LineageQueryRepository(client).search_tables(
            ["order"], database_id="kb:warehouse")
        query, params = client.queries[-1]
        assert "$db IS NULL OR EXISTS" in query
        assert "coalesce(d.database_id, d.id) = $db" in query
        assert params == {
            "terms": ["order"], "limit": 8, "db": "kb:warehouse"}

    def test_list_knowledge_bases_supports_legacy_primary_keys(self):
        client = _RecordingClient()
        client.results = [[{
            "database_id": "legacy-db", "node_id": None,
            "legacy_database_id": "legacy-db", "name": "旧版库",
            "db_type": "mysql", "db_language": "SQL", "description": "",
        }]]
        bases = list_knowledge_bases(client)
        assert bases[0]["id"] == "legacy-db"
        assert bases[0]["_merge_property"] == "database_id"
        assert "coalesce(d.database_id, d.id)" in client.queries[0][0]

    def test_mixed_identifiers_and_legacy_numeric_id_are_preserved(self):
        client = _RecordingClient()
        client.results = [[{
            "database_id": 0, "node_id": "other", "legacy_database_id": 0,
            "name": "旧版库", "db_type": "mysql", "db_language": "SQL", "description": "",
        }]]
        target = list_knowledge_bases(client)[0]
        assert target["_merge_property"] == "database_id"
        assert target["_lineage_revision"] == ""
        assert LineageNeo4jLoader._normalize_target(target)["id"] == 0

    def test_count_and_clear_lineage_edges(self):
        client = _RecordingClient()
        client.results = [[{"count": 7}]]
        assert count_lineage_edges_for_db(client, "kb:warehouse") == 7
        query, params = client.queries[-1]
        assert "count(DISTINCT r)" in query
        assert "none(endpoint IN [n, m]" in query
        assert params == {"db": "kb:warehouse"}

        clear_lineage_edges_for_db(client, "kb:warehouse")
        query, params = client.queries[-1]
        assert "WITH DISTINCT r" in query
        assert "DELETE r" in query
        assert "coalesce(d.database_id, d.id) = $db" in query
        assert "CONNECTS" not in query
        assert params == {"db": "kb:warehouse"}


# ==================== Text2SQL 上下文 ====================

class _FakeRepo:
    """按表 ID 返回固定行，模拟 Neo4j 查询结果。"""

    def __init__(self):
        self.rows = {
            "table:hive:prod:dwd.dwd_order_detail": {
                "id": "table:hive:prod:dwd.dwd_order_detail",
                "qualified_name": "hive.prod.dwd.dwd_order_detail",
                "name": "dwd_order_detail",
                "comment": "订单明细事实表",
                "data_grain": "一行代表一笔订单",
                "partition_keys": ["dt"],
            },
        }
        self.cols = [{
            "id": "column:hive:prod:dwd.dwd_order_detail.order_id",
            "name": "order_id", "comment": "订单ID", "data_type": "BIGINT",
            "is_primary_key": True, "is_partition_key": False,
            "ordinal_position": 1,
        }]
        self.join_keys = [{"name": "order_id", "usage_count": 3}]
        self.rules = [{
            "target_name": "pay_amount", "source_name": "pay_amount",
            "relation_type": "CAST", "expression": "CAST(x AS DECIMAL(18,2))",
            "confidence": 1.0, "verification_status": None,
        }]
        self.database_id = None

    def search_tables(self, terms, limit=8, database_id=None):
        self.database_id = database_id
        return [r for r in self.rows.values()
                if any(t in r["name"] or t in (r["comment"] or "") for t in terms)]

    def table_columns(self, table_id, database_id=None):
        return self.cols if table_id in self.rows else []

    def table_join_keys(self, table_id, database_id=None):
        return self.join_keys if table_id in self.rows else []

    def column_lineage_for_table(self, table_id, limit=20, database_id=None):
        return self.rules if table_id in self.rows else []


class TestLineageContext:
    """§13 上下文：术语检索、证据标注、失败降级。"""

    def _builder(self, repo=None):
        builder = LineageContextBuilder(_RecordingClient())
        builder.repo = repo or _FakeRepo()
        return builder

    def test_render_includes_evidence_annotations(self):
        notes = self._builder().build_notes("查询订单明细表的支付金额")
        assert "dwd_order_detail" in notes
        assert "订单明细事实表" in notes
        assert "分区字段：dt" in notes
        assert "务必带分区过滤" in notes
        assert "主键：order_id" in notes
        assert "推荐 JOIN 键" in notes
        assert "confidence=1.0" in notes
        assert "CAST(x AS DECIMAL(18,2))" in notes
        assert "verification=PENDING" in notes

    def test_extra_table_ids_force_included(self):
        repo = _FakeRepo()
        builder = self._builder(repo)
        notes = builder.build_notes("无关问题",
                                    extra_table_ids=[
                                        "table:hive:prod:dwd.dwd_order_detail"])
        assert "dwd_order_detail" in notes

    def test_no_candidates_returns_empty(self):
        builder = self._builder(_FakeRepo())
        assert builder.build_notes("zzz 不存在的词汇qqq") == ""

    def test_database_scope_is_forwarded(self):
        repo = _FakeRepo()
        self._builder(repo).build_notes("订单", database_id="kb:warehouse")
        assert repo.database_id == "kb:warehouse"

    def test_exception_degrades_to_empty(self):
        class BoomRepo:
            def search_tables(self, terms, limit=8, database_id=None):
                raise RuntimeError("neo4j down")
        builder = self._builder(BoomRepo())
        assert builder.build_notes("订单") == ""

    def test_extract_terms(self):
        assert extract_terms("查询订单order明细2024") == \
            ["查询", "询订", "订单", "order", "明细"]
        # 英文统一小写，便于 CONTAINS 匹配
        assert "order" in extract_terms("ORDER Detail")


# ==================== SQL 生成侧知识库范围 ====================

class TestGeneratorLineageScope:
    @staticmethod
    def _generator(client):
        from core.sql.generator import SQLGenerator
        generator = SQLGenerator.__new__(SQLGenerator)
        generator.neo4j_client = client
        generator.db_client = None
        return generator

    def test_schema_reads_unified_lineage_graph(self):
        client = _RecordingClient()
        client.results = [[{
            "table_id": "table:hive:prod:dwd.orders",
            "table_name": "orders", "table_comment": "订单表",
            "columns": [{
                "column_name": "order_id", "column_type": "BIGINT",
                "column_comment": "订单 ID", "is_primary_key": True,
                "is_nullable": False, "table_name": "orders",
            }],
        }], []]
        schema = self._generator(client)._get_schema_from_neo4j("kb:warehouse")
        assert schema["tables"] == [{
            "table_id": "table:hive:prod:dwd.orders",
            "table_name": "orders", "table_comment": "订单表",
        }]
        assert schema["columns"][0]["column_type"] == "BIGINT"
        query, params = client.queries[0]
        assert "HAS_TABLE|CONTAINS" in query
        assert "coalesce(c.type, c.data_type)" in query
        assert "d.id = $database_id" in query
        assert params == {"database_id": "kb:warehouse"}

    def test_notes_receive_current_database_and_schema_table_ids(self, monkeypatch):
        captured = {}

        class Builder:
            def __init__(self, client):
                captured["client"] = client

            def build_notes(self, question, extra_table_ids, database_id=None):
                captured.update(question=question, table_ids=extra_table_ids,
                                database_id=database_id)
                return "数仓知识"

        monkeypatch.setattr("core.lineage.LineageContextBuilder", Builder)
        client = _RecordingClient()
        schema = {"tables": [{"table_id": "table:hive:prod:dwd.orders"}]}
        self._generator(client)._attach_lineage_notes(
            schema, "查询订单", database_id="kb:warehouse")
        assert schema["notes"] == "数仓知识"
        assert captured["table_ids"] == ["table:hive:prod:dwd.orders"]
        assert captured["database_id"] == "kb:warehouse"


# ==================== 标准模板 ====================

class TestLineageTemplate:
    """§4.2 标准 JSON 模板可被直接导入。"""

    def test_template_valid_json(self):
        data = json.loads(lineage_template_json())
        assert data["metadata"]["schema_version"]
        for key in ("layers", "domains", "databases", "tables", "processes",
                    "sql_versions", "table_lineage", "column_lineage",
                    "dependency_lineage", "parse_issues"):
            assert key in data

    def test_template_passes_validation(self):
        data = json.loads(lineage_template_json())
        doc = LineageDocument.from_dict(data)
        result = LineageValidator().validate(doc)
        assert result["errors"] == []

    def test_template_has_four_layers(self):
        data = json.loads(lineage_template_json())
        assert {layer["name"] for layer in data["layers"]} == \
            {"ODS", "DWD", "DWS", "ADS"}
