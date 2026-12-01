"""血缘知识库（方案 §1-§13 的 MVP 落地）。

模块边界（方案 §19）：Neo4j 只负责存储查询，准确性由元数据、SQL AST
解析、作用域解析与质量校验保证。

- models：标准 JSON 数据模型与稳定 ID（§3/§4）
- sql_parser：Hive SQL AST → 血缘 JSON（§6，sqlglot 作用域解析）
- validator：引用完整性与 ID 唯一性校验（§9.3）
- neo4j_loader：UNWIND+MERGE 幂等导入（§7）
- queries：表/字段上下游、影响范围、任务 SQL 版本查询（§8）
- context：按问题检索局部子图，组装 Text2SQL 上下文（§13）
- template：标准 JSON 导入模板（§4.2）
"""
from .models import (  # noqa: F401
    LineageDocument,
    ParseIssue,
    ParseStatus,
    RelationType,
    DependencyType,
    VerificationStatus,
    column_id,
    process_id,
    sql_version_id,
    table_id,
)
from .sql_parser import HiveSqlLineageParser  # noqa: F401
from .validator import LineageValidator, validate_document  # noqa: F401
from .neo4j_loader import LineageNeo4jLoader  # noqa: F401
from .knowledge_base import (  # noqa: F401
    clear_lineage_edges_for_db,
    count_lineage_edges_for_db,
    list_knowledge_bases,
)
from .queries import LineageQueryRepository  # noqa: F401
from .context import LineageContextBuilder, extract_terms  # noqa: F401
from .template import LINEAGE_TEMPLATE, lineage_template_json  # noqa: F401
