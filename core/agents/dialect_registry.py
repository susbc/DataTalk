"""数据库方言能力注册表与兼容性检查。

注册表记录常见且可确定的函数、数据类型和语法差异，供 Dialect Conversion
Agent 在 AST 转换前后检查。它不是目标数据库完整功能清单；版本相关能力通过
``conditional_features`` 明示，最终仍需在目标数据库验证。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import sqlglot
from sqlglot import exp


@dataclass(frozen=True)
class DialectCapability:
    """一个目标方言的能力基线。"""

    name: str
    sqlglot_name: str
    sqlfluff_name: str
    aliases: Tuple[str, ...] = ()
    unsupported_functions: Mapping[str, str] = field(default_factory=dict)
    unsupported_data_types: Mapping[str, str] = field(default_factory=dict)
    unsupported_syntax: Mapping[str, str] = field(default_factory=dict)
    conditional_features: Mapping[str, str] = field(default_factory=dict)
    baseline: str = ""


@dataclass
class CompatibilityIssue:
    """目标方言兼容性问题。"""

    category: str  # function / data_type / syntax
    name: str
    description: str
    alternative: str = ""
    severity: str = "error"
    status: str = "unresolved"  # unresolved / auto_resolved
    location: str = ""

    @property
    def key(self) -> Tuple[str, str]:
        return self.category, self.name.upper()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


_COMMON_TABLE_FUNCTIONS = {
    "EXPLODE": "需改写为目标数据库支持的数组/集合展开方式，并核对行数与 NULL 语义",
    "POSEXPLODE": "需改写为带序号的集合展开，并核对行数与 NULL 语义",
    "INLINE": "需展开为明确字段，并核对嵌套结构展开语义",
    "STACK": "需按目标数据库能力改写为 UNION ALL 或集合展开",
    "COLLECT_LIST": "可评估 GROUP_CONCAT / STRING_AGG / ARRAY_AGG / LISTAGG，顺序与去重语义需另行确认",
    "COLLECT_SET": "可评估去重聚合函数；集合与字符串结果并非天然等价",
    "STR_TO_MAP": "需使用目标数据库的 JSON/MAP 构造能力或明确字段展开",
    "MAP_KEYS": "需使用目标数据库的 JSON/MAP 键提取能力",
    "MAP_VALUES": "需使用目标数据库的 JSON/MAP 值提取能力",
    "ARRAY_CONTAINS": "需使用目标数据库的数组、JSON 或 EXISTS 表达式改写",
}


def _capabilities() -> Dict[str, DialectCapability]:
    return {
        "mysql": DialectCapability(
            name="mysql",
            sqlglot_name="mysql",
            sqlfluff_name="mysql",
            aliases=("mariadb",),
            unsupported_functions={
                **_COMMON_TABLE_FUNCTIONS,
                "SIZE": "可使用 JSON_LENGTH 或改写为明确字段计数；数组语义需确认",
                "GET_JSON_OBJECT": "可使用 JSON_EXTRACT / JSON_UNQUOTE，注意返回类型差异",
            },
            unsupported_data_types={
                "MAP": "MySQL 无通用 MAP 类型，可使用 JSON 或关联表，访问语义需改写",
                "ARRAY": "MySQL 无通用 ARRAY 类型，可使用 JSON 或关联表",
                "STRUCT": "MySQL 无通用 STRUCT 类型，可展开为字段或使用 JSON",
            },
            unsupported_syntax={
                "QUALIFY": "可通过窗口函数子查询改写",
                "LATERAL_VIEW": "Hive LATERAL VIEW 不能直接用于 MySQL，需改写集合展开逻辑",
                "PIVOT": "MySQL 无通用 PIVOT 语法，可使用条件聚合",
            },
            conditional_features={
                "JSON": "函数与索引能力取决于 MySQL 具体版本",
                "WINDOW": "窗口函数要求 MySQL 8.0+",
            },
            baseline="MySQL 8.x 常用能力基线",
        ),
        "starrocks": DialectCapability(
            name="starrocks",
            sqlglot_name="mysql",
            sqlfluff_name="mysql",
            aliases=("sr",),
            unsupported_functions={
                "STR_TO_MAP": "可使用 MAP 构造或 JSON 函数改写，需核对 StarRocks 版本",
                "INLINE": "可评估 UNNEST / 表函数改写，嵌套字段需展开",
                "STACK": "可评估 UNION ALL 或 UNNEST 改写",
            },
            unsupported_data_types={},
            unsupported_syntax={
                "QUALIFY": "低版本可能不支持，可改写为窗口函数子查询",
                "LATERAL_VIEW": "不同版本对 Hive LATERAL VIEW 兼容程度不同，需核验",
            },
            conditional_features={
                "MAP": "MAP/STRUCT/ARRAY 及对应函数依赖 StarRocks 版本与表模型",
                "QUALIFY": "需按实际 StarRocks 版本确认",
            },
            baseline="StarRocks 3.x 常用能力基线；SQLGlot 使用 MySQL 协议方言生成",
        ),
        "postgresql": DialectCapability(
            name="postgresql",
            sqlglot_name="postgres",
            sqlfluff_name="postgres",
            aliases=("postgres", "pg"),
            unsupported_functions={
                **_COMMON_TABLE_FUNCTIONS,
                "DATE_FORMAT": "可使用 TO_CHAR，格式串必须转换",
                "FROM_UNIXTIME": "可使用 TO_TIMESTAMP，注意时区语义",
                "UNIX_TIMESTAMP": "可使用 EXTRACT(EPOCH FROM ...)，注意时区语义",
                "IF": "可使用 CASE WHEN",
                "IFNULL": "可使用 COALESCE",
                "NVL": "可使用 COALESCE",
                "DATE_ADD": "可使用日期时间 + INTERVAL",
                "DATE_SUB": "可使用日期时间 - INTERVAL",
                "GET_JSON_OBJECT": "可使用 JSON/JSONB 操作符或 JSON_EXTRACT_PATH",
                "GROUP_CONCAT": "可使用 STRING_AGG；分隔符与排序规则需确认",
            },
            unsupported_data_types={
                "MAP": "PostgreSQL 无通用 MAP 类型，可使用 JSONB、HSTORE 或关联表",
                "STRUCT": "可评估复合类型、JSONB 或明确字段展开",
            },
            unsupported_syntax={
                "QUALIFY": "可通过窗口函数子查询改写",
                "LATERAL_VIEW": "Hive LATERAL VIEW 需改写为 LATERAL + UNNEST 等目标语法",
                "PIVOT": "可使用条件聚合或 crosstab 扩展，二者语义并不完全相同",
            },
            conditional_features={
                "NULLS_ORDER": "窗口排序的 NULLS FIRST/LAST 默认行为可能与源方言不同",
            },
            baseline="PostgreSQL 14+ 常用能力基线",
        ),
        "oracle": DialectCapability(
            name="oracle",
            sqlglot_name="oracle",
            sqlfluff_name="oracle",
            aliases=(),
            unsupported_functions={
                **_COMMON_TABLE_FUNCTIONS,
                "DATE_FORMAT": "可使用 TO_CHAR，格式串必须转换",
                "FROM_UNIXTIME": "需按 Epoch 数值、日期基数和时区显式改写",
                "UNIX_TIMESTAMP": "需通过日期差与 Epoch 显式计算，注意时区",
                "IF": "可使用 CASE WHEN",
                "IFNULL": "可使用 NVL 或 COALESCE",
                "GROUP_CONCAT": "可使用 LISTAGG；长度限制与排序规则需确认",
                "GET_JSON_OBJECT": "可使用 JSON_VALUE / JSON_QUERY，返回类型需确认",
            },
            unsupported_data_types={
                "MAP": "Oracle 无通用 MAP 类型，可使用 JSON、对象类型或关联表",
                "STRUCT": "可评估对象类型、JSON 或明确字段展开",
            },
            unsupported_syntax={
                "LATERAL_VIEW": "Hive LATERAL VIEW 需改写为 Oracle 支持的集合/表函数表达式",
            },
            conditional_features={
                "QUALIFY": "Oracle 版本相关；可由 AST 改写为窗口函数子查询",
                "TRY_CAST": "TRY_CAST 支持与目标 Oracle 版本相关",
            },
            baseline="Oracle 19c/21c 常用能力基线；23ai 新能力需单独确认",
        ),
        "sqlite": DialectCapability(
            name="sqlite",
            sqlglot_name="sqlite",
            sqlfluff_name="sqlite",
            aliases=(),
            unsupported_functions={
                **_COMMON_TABLE_FUNCTIONS,
                "DATE_FORMAT": "可使用 STRFTIME，格式串必须转换",
                "FROM_UNIXTIME": "可使用 DATETIME(..., 'unixepoch')，注意时区",
                "UNIX_TIMESTAMP": "可使用 STRFTIME('%s', ...) 或 UNIXEPOCH，版本与时区需确认",
                "IF": "可使用 CASE WHEN 或 IIF（版本允许时）",
                "NVL": "可使用 COALESCE 或 IFNULL",
                "DATE_ADD": "可使用 DATETIME/DATE 的修饰参数",
                "DATE_SUB": "可使用 DATETIME/DATE 的负间隔修饰参数",
                "GET_JSON_OBJECT": "可使用 JSON_EXTRACT，需确认 JSON1 扩展可用",
                "REGEXP_REPLACE": "SQLite 无通用内置 REGEXP_REPLACE，需要扩展或应用层处理",
            },
            unsupported_data_types={
                "MAP": "SQLite 无 MAP 类型，可使用 JSON 文本或关联表",
                "ARRAY": "SQLite 无 ARRAY 类型，可使用 JSON 文本或关联表",
                "STRUCT": "SQLite 无 STRUCT 类型，可使用 JSON 文本或明确字段",
            },
            unsupported_syntax={
                "QUALIFY": "可通过窗口函数子查询改写",
                "LATERAL_VIEW": "SQLite 不支持 Hive LATERAL VIEW，需改写集合展开",
                "PIVOT": "SQLite 不支持 PIVOT，可使用条件聚合",
            },
            conditional_features={
                "TYPE_AFFINITY": "SQLite 类型采用动态类型与类型亲和性，声明类型不等于强制存储类型",
                "JSON": "JSON 函数依赖构建选项与 SQLite 版本",
            },
            baseline="SQLite 3.x 常用能力基线",
        ),
        "hive": DialectCapability(
            name="hive",
            sqlglot_name="hive",
            sqlfluff_name="hive",
            aliases=(),
            unsupported_functions={
                "GROUP_CONCAT": "可评估 CONCAT_WS + COLLECT_LIST/COLLECT_SET，顺序与去重语义需确认",
                "STRING_AGG": "可评估 CONCAT_WS + COLLECT_LIST/COLLECT_SET",
                "LISTAGG": "可评估 CONCAT_WS + COLLECT_LIST/COLLECT_SET",
                "JSON_EXTRACT": "可使用 GET_JSON_OBJECT / JSON_TUPLE，返回类型需确认",
            },
            unsupported_data_types={
                "SERIAL": "Hive 无 SERIAL 自增类型，需使用其他键生成策略",
            },
            unsupported_syntax={
                "QUALIFY": "可通过窗口函数子查询改写",
                "PIVOT": "Hive 无通用 PIVOT 语法，可使用条件聚合",
            },
            conditional_features={
                "TRANSACTION": "事务、更新与约束能力依赖 Hive 表格式和配置",
            },
            baseline="Hive 3.x 常用查询能力基线",
        ),
        "sparksql": DialectCapability(
            name="sparksql",
            sqlglot_name="spark",
            sqlfluff_name="sparksql",
            aliases=("spark",),
            unsupported_functions={
                "GROUP_CONCAT": "可评估 CONCAT_WS + COLLECT_LIST/COLLECT_SET，顺序与去重语义需确认",
                "STRING_AGG": "可评估 CONCAT_WS + COLLECT_LIST/COLLECT_SET",
                "LISTAGG": "可评估 CONCAT_WS + COLLECT_LIST/COLLECT_SET",
            },
            unsupported_data_types={
                "SERIAL": "Spark SQL 无 SERIAL 自增类型，需使用其他键生成策略",
            },
            unsupported_syntax={
                "QUALIFY": "Apache Spark 与 Databricks 能力可能不同，可改写为窗口函数子查询",
            },
            conditional_features={
                "QUALIFY": "需区分 Apache Spark SQL 与 Databricks SQL",
                "MAP": "复杂类型函數依 Spark 版本而异",
            },
            baseline="Apache Spark 3.x 常用查询能力基线",
        ),
    }


class DialectCapabilityRegistry:
    """方言归一化、能力查询与 AST 兼容性检查。"""

    version = "phase2-v1"

    def __init__(self, capabilities: Optional[Mapping[str, DialectCapability]] = None):
        self._capabilities = dict(capabilities or _capabilities())
        self._aliases: Dict[str, str] = {}
        for name, capability in self._capabilities.items():
            self._aliases[name.lower()] = name
            for alias in capability.aliases:
                self._aliases[alias.lower()] = name

    @property
    def supported_dialects(self) -> List[str]:
        return sorted(self._capabilities)

    def normalize(self, dialect: str) -> str:
        value = (dialect or "").strip().lower().replace("-", "").replace("_", "")
        # spark_sql 等书写形式归一；postgres_sql 不在支持列表中， fail closed。
        compact = value.replace(" ", "")
        if compact == "spark":
            compact = "sparksql"
        if compact not in self._aliases:
            raise ValueError(
                f"不支持的数据库方言：{dialect}；可选：{', '.join(self.supported_dialects)}"
            )
        return self._aliases[compact]

    def get(self, dialect: str) -> DialectCapability:
        return self._capabilities[self.normalize(dialect)]

    def capability_manifest(self) -> Dict[str, Any]:
        """返回可序列化的注册表清单，便于诊断与测试。"""
        return {
            "version": self.version,
            "coverage": "常见函数、数据类型和语法的确定性规则；非完整数据库功能清单",
            "dialects": {
                name: {
                    "sqlglot_name": cap.sqlglot_name,
                    "sqlfluff_name": cap.sqlfluff_name,
                    "baseline": cap.baseline,
                    "unsupported_functions": dict(cap.unsupported_functions),
                    "unsupported_data_types": dict(cap.unsupported_data_types),
                    "unsupported_syntax": dict(cap.unsupported_syntax),
                    "conditional_features": dict(cap.conditional_features),
                }
                for name, cap in self._capabilities.items()
            },
        }

    def analyze(
        self,
        statement: exp.Expression,
        target_dialect: str,
        *,
        render_dialect: Optional[str] = None,
    ) -> List[CompatibilityIssue]:
        """识别 AST 中目标方言不支持的函数、类型与语法。"""
        capability = self.get(target_dialect)
        render_name = (
            self.get(render_dialect).sqlglot_name
            if render_dialect
            else capability.sqlglot_name
        )
        issues: Dict[Tuple[str, str], CompatibilityIssue] = {}

        for item in statement.walk():
            node = item[0] if isinstance(item, tuple) else item
            if isinstance(node, exp.Func):
                name = self._function_name(node, render_name)
                alternative = capability.unsupported_functions.get(name.upper())
                if alternative:
                    self._add_issue(
                        issues,
                        CompatibilityIssue(
                            category="function",
                            name=name.upper(),
                            description=f"目标方言 {capability.name} 不直接支持函数 {name.upper()} 或该用法",
                            alternative=alternative,
                            location=self._short_sql(node, render_name),
                        ),
                    )
            elif isinstance(node, exp.DataType):
                type_name = getattr(node.this, "name", str(node.this)).upper()
                alternative = capability.unsupported_data_types.get(type_name)
                if alternative:
                    self._add_issue(
                        issues,
                        CompatibilityIssue(
                            category="data_type",
                            name=type_name,
                            description=f"目标方言 {capability.name} 不支持通用 {type_name} 数据类型",
                            alternative=alternative,
                            location=self._short_sql(node, render_name),
                        ),
                    )

            syntax_key = self._syntax_key(node)
            alternative = capability.unsupported_syntax.get(syntax_key)
            if alternative:
                self._add_issue(
                    issues,
                    CompatibilityIssue(
                        category="syntax",
                        name=syntax_key,
                        description=f"目标方言 {capability.name} 对语法 {syntax_key} 存在兼容性限制",
                        alternative=alternative,
                        location=self._short_sql(node, render_name),
                    ),
                )
        return list(issues.values())

    @staticmethod
    def _add_issue(
        issues: Dict[Tuple[str, str], CompatibilityIssue], issue: CompatibilityIssue
    ) -> None:
        issues.setdefault(issue.key, issue)

    @staticmethod
    def _function_name(node: exp.Func, dialect: str) -> str:
        """按指定方言语法还原文函数名，兼容 SQLGlot 内部函数类名。"""
        try:
            rendered = node.sql(dialect=dialect)
            match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", rendered)
            if match:
                return match.group(1).upper()
        except Exception:
            pass
        if isinstance(node, exp.Anonymous) and node.name:
            return node.name.upper()
        try:
            return node.sql_name().upper()
        except Exception:
            return type(node).__name__.upper()

    @staticmethod
    def _syntax_key(node: exp.Expression) -> str:
        if isinstance(node, exp.Lateral) and node.args.get("view"):
            return "LATERAL_VIEW"
        return type(node).__name__.upper()

    @staticmethod
    def _short_sql(node: exp.Expression, dialect: str) -> str:
        try:
            return node.sql(dialect=dialect)[:240]
        except Exception:
            return node.sql()[:240]


DEFAULT_DIALECT_REGISTRY = DialectCapabilityRegistry()
