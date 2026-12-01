"""第二阶段多 Agent 系统端到端验证脚本。

覆盖 SQL 优化、业务语义检查、方言能力注册表、AST 转换、多轮上下文继承、
不兼容项显式报告与无效输入拦截。使用离线 Mock SQLGenerator，不访问真实数据库。
"""
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parents[1]))

from core.agents.base import AgentContext
from core.agents.service import build_default_agent_service
from core.conversation.context_manager import ConversationContextManager


def build_service():
    tmpdir = tempfile.TemporaryDirectory(prefix="datatalk_phase2_verify_")
    context_manager = ConversationContextManager(str(Path(tmpdir.name) / "verify.db"))
    sql_generator = Mock()
    sql_generator.generate_sql.return_value = {
        "sql": "SELECT COUNT(*) FROM orders",
        "status": "success",
        "validation": {"valid": True},
        "allowed_tables": ["orders"],
        "history_id": 1,
    }
    sql_generator.sql_chain.dialect = "mysql"
    context = AgentContext(
        llm=None,
        sql_generator=sql_generator,
        context_manager=context_manager,
    )
    service = build_default_agent_service(context)
    # 将临时目录生命周期绑定到服务，脚本退出时统一清理。
    service._verification_tmpdir = tmpdir
    return service


def print_response(title, response):
    print(f"\n{'=' * 68}\n【{title}】")
    print(f"Agent: {response.agent} | Status: {response.status.value}")
    print(f"Artifacts: {[artifact.type for artifact in response.artifacts]}")
    print(f"Diagnostics: {json.dumps(response.diagnostics, ensure_ascii=False, default=str)[:360]}")
    if response.error:
        print(f"Error: {response.error}")


def main():
    service = build_service()
    results = []

    response = service.handle_message(
        user_query="帮我优化这段 SQL：SELECT * FROM users ORDER BY id",
        conversation_id="phase2-opt-inline",
    )
    print_response("场景 1：内联 SQL 静态优化分析", response)
    issue_types = {item["type"] for item in response.data.get("issues", [])}
    results.append((
        "内联 SQL 优化",
        response.agent == "sql_optimization_agent"
        and {"select_star", "full_table_scan", "order_by_without_limit"}.issubset(issue_types),
    ))

    first = service.handle_message(
        user_query="查询订单数量",
        conversation_id="phase2-opt-context",
    )
    response = service.handle_message(
        user_query="优化一下",
        conversation_id="phase2-opt-context",
    )
    print_response("场景 2：生成后优化并继承会话 SQL", response)
    results.append((
        "优化上下文继承",
        first.agent == "sql_generation_agent"
        and response.data.get("original_sql") == "SELECT COUNT(*) FROM orders",
    ))

    response = service.handle_message(
        user_query="把 Hive SQL 转成 PostgreSQL：SELECT DATE_FORMAT(dt, 'yyyy-MM-dd') FROM orders",
        conversation_id="phase2-convert-inline",
    )
    print_response("场景 3：Hive 到 PostgreSQL 确定性转换", response)
    results.append((
        "AST 方言转换",
        response.data.get("conversion_status") == "converted"
        and "TO_CHAR" in response.data.get("converted_sql", "").upper()
        and not response.data.get("compatibility_issues"),
    ))

    service.handle_message(
        user_query="查询订单数量",
        conversation_id="phase2-convert-context",
    )
    response = service.handle_message(
        user_query="转换成 PostgreSQL",
        conversation_id="phase2-convert-context",
    )
    print_response("场景 4：生成后转换并继承 SQL 与方言", response)
    results.append((
        "转换上下文继承",
        response.data.get("source_sql") == "SELECT COUNT(*) FROM orders"
        and response.data.get("source_dialect") == "mysql"
        and response.data.get("target_dialect") == "postgresql",
    ))

    response = service.handle_message(
        user_query="把 Hive SQL 转成 MySQL：SELECT EXPLODE(items) FROM orders",
        conversation_id="phase2-convert-partial",
    )
    print_response("场景 5：无法可靠映射时显式报告", response)
    results.append((
        "不兼容项拦截",
        response.data.get("conversion_status") == "partial"
        and any(i["name"] == "EXPLODE" for i in response.data.get("compatibility_issues", []))
        and response.data.get("executable") is False,
    ))

    response = service.handle_message(
        user_query="把 MySQL SQL 转成 PostgreSQL：SELECT 1; SELECT 2",
        conversation_id="phase2-convert-invalid",
    )
    print_response("场景 6：多语句输入安全拦截", response)
    results.append((
        "多语句拦截",
        response.status.value == "failed" and "解析失败" in (response.error or ""),
    ))

    print(f"\n{'=' * 68}\n验证结果汇总：")
    all_passed = True
    for name, passed in results:
        print(f"  {name}: {'✅ 通过' if passed else '❌ 失败'}")
        all_passed = all_passed and passed
    print(f"\n总体结果：{'✅ 全部通过' if all_passed else '❌ 存在失败'}")
    return all_passed


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
