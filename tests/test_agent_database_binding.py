"""工作台的对话绑定优先于请求参数，失效请求不更新任务上下文。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.agents.response import AgentResponse, AgentStatus
from core.agents.service import DataTalkAgentService
from core.conversation.store import ConversationStore
from core.live_db import DatabaseConfigStore, LiveDbManager


@pytest.fixture
def service():
    store = ConversationStore(":memory:")
    manager = Mock()
    manager.get_prompt_context.return_value = {"version": 3}
    orchestrator = SimpleNamespace(
        context=SimpleNamespace(live_manager=None),
        config=SimpleNamespace(request_timeout_seconds=10),
        execute=Mock(return_value=AgentResponse(
            conversation_id="test", message_id="reply", intent="sql_generate",
            agent="sql_generation_agent", status=AgentStatus.COMPLETED, content="仅原目标可见",
        )),
    )
    try:
        yield DataTalkAgentService(
            router=Mock(), orchestrator=orchestrator, context_manager=manager, conversation_store=store,
        )
    finally:
        store.close()


def _assert_rejected(service, response):
    assert response.status == AgentStatus.FAILED
    assert response.diagnostics["target_mismatch"]
    assert "仅原目标可见" not in response.content
    assert not response.context_update and not response.artifacts
    service.context_manager.apply_response.assert_not_called()


@pytest.mark.parametrize("target", [0, "0", "orders"])
def test_missing_target_uses_persisted_identity(service, target):
    store = service.conversation_store
    cid = store.create_conversation(database_id=target)
    store.add_message(cid, "user", "当前问题", meta={"database_connection_id": target})
    service.context_manager.get_prompt_context.return_value["current_task"] = {
        "database_connection_id": "foreign", "sql": "SELECT private",
    }
    response = service.handle_message(user_query="继续", conversation_id=cid, conversation_context="旧摘要")
    assert response.status == AgentStatus.COMPLETED
    args = service.orchestrator.execute.call_args.kwargs
    assert args["context_snapshot"]["target_database_id"] == target
    assert args["context_snapshot"]["current_task"]["sql"] is None
    assert args["conversation_context"] == "用户：当前问题"
    service.context_manager.apply_response.assert_called_once()


@pytest.mark.parametrize("row,request_target", [
    ({"database_id": 0}, "0"),
    ({"database_id": 0}, False),
    ({"database_id": "a"}, "b"),
    ({"database_id": None, "message_count": 2}, "a"),
    ({"database_id": None, "message_count": 0}, None),
    ({"database_id": None, "database_id_ambiguous": True}, 0),
    ({"database_id": "live:mysql", "message_count": 0}, "live:mysql"),
    ({"database_id": "live:mysql", "message_count": 2}, "live:mysql"),
])
def test_unknown_or_conflicting_binding_does_not_load_context(service, row, request_target):
    service.conversation_store = SimpleNamespace(get_conversation=lambda _: row)
    response = service.handle_message(
        user_query="继续", conversation_id="persisted", target_database_id=request_target,
    )
    _assert_rejected(service, response)
    if row.get("message_count") and request_target == "live:mysql":
        assert "新建会话" in response.error
    service.context_manager.get_prompt_context.assert_not_called()
    service.router.route.assert_not_called()


def test_store_failure_does_not_fall_back_to_standalone_mode(service):
    service.conversation_store = SimpleNamespace(get_conversation=Mock(side_effect=OSError("private")))
    response = service.handle_message(user_query="继续", conversation_id="unavailable")
    _assert_rejected(service, response)
    assert "private" not in response.error
    service.router.route.assert_not_called()


def test_independent_tool_without_persisted_record_keeps_its_context(service):
    service.context_manager.get_prompt_context.return_value["current_task"] = {"sql": "SELECT 1"}
    response = service.handle_message(user_query="优化一下", conversation_id="standalone")
    assert response.status == AgentStatus.COMPLETED
    assert service.router.route.call_args.kwargs["context_snapshot"]["current_task"]["sql"] == "SELECT 1"


def test_workbench_does_not_fall_back_to_standalone_after_deletion(service):
    service.context_manager.requires_conversation = True
    store = service.conversation_store
    cid = store.create_conversation(database_id="orders")
    store.delete_conversation(cid)
    response = service.handle_message(user_query="继续", conversation_id=cid, target_database_id="orders")
    _assert_rejected(service, response)
    service.router.route.assert_not_called()


@pytest.mark.parametrize("stage", ["read", "route", "execute"])
def test_conversation_deleted_during_request_rejects_reply(service, stage):
    store = service.conversation_store
    cid = store.create_conversation(database_id="orders")
    operation = {
        "read": service.context_manager.get_prompt_context,
        "route": service.router.route,
        "execute": service.orchestrator.execute,
    }[stage]

    def delete(*args, **kwargs):
        store.delete_conversation(cid)
        return operation.return_value

    operation.side_effect = delete
    response = service.handle_message(user_query="继续", conversation_id=cid)
    _assert_rejected(service, response)
    assert service.router.route.call_count == int(stage != "read")
    assert service.orchestrator.execute.call_count == int(stage == "execute")


@pytest.fixture
def live(service, tmp_path):
    configs = DatabaseConfigStore(tmp_path / "connections.json")
    first, second = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    first.touch()
    second.touch()
    record = configs.save({"name": "测试", "dialect": "sqlite", "database": str(first)}, tested=True)
    target = f"live:sqlite:{record['id']}"
    manager = LiveDbManager(environ={}, connection_store=configs)
    service.orchestrator.context.live_manager = manager
    revision = manager.target_revision(target)
    cid = service.conversation_store.create_conversation(database_id=target, target_revision=revision)

    def redirect():
        updated = configs.save({**record, "database": str(second)}, tested=True)
        assert updated["id"] == record["id"]

    try:
        yield cid, target, revision, redirect
    finally:
        manager.dispose()


@pytest.mark.parametrize("stage", ["request", "before", "route", "execute"])
def test_same_connection_id_cannot_be_redirected(service, live, stage):
    cid, target, revision, redirect = live
    if stage == "before":
        redirect()
    elif stage in ("route", "execute"):
        operation = service.router.route if stage == "route" else service.orchestrator.execute

        def change(*args, **kwargs):
            redirect()
            return operation.return_value

        operation.side_effect = change
    response = service.handle_message(
        user_query="继续", conversation_id=cid, target_database_id=target,
        target_revision="wrong" if stage == "request" else revision,
    )
    _assert_rejected(service, response)
    assert service.router.route.call_count == int(stage in ("route", "execute"))
    assert service.orchestrator.execute.call_count == int(stage == "execute")


@pytest.mark.parametrize("retry", [False, True])
def test_only_messages_from_persisted_live_revision_are_reused(service, live, retry):
    cid, target, revision, _ = live
    store = service.conversation_store
    # 混合来源仅可能来自旧客户端，当前存储入口会拒绝这种写入。
    for version, sql, origin in [
        (None, "SELECT legacy", target), ("older", "SELECT private", target),
        (revision, "SELECT unrelated", "live:mysql"),
    ]:
        tail = store.add_message(cid, "assistant", sql=sql)
        with store.database.connect() as db:
            db.execute("""UPDATE chat_messages SET meta = json_object(
                'database_connection_id', ?, 'target_revision', ?, 'db_target', ?) WHERE id = ?""",
                (target, version, origin, tail))
    reply = store.append_turn(
        cid, tail, question="当前问题", title="对话", content="答复", sql="SELECT visible",
        status="success", error=None, thinking=None, meta={}, database_id=target, target_revision=revision,
    )
    assert reply
    response = service.handle_message(
        user_query="继续", conversation_id=cid, target_dialect="mysql",
        before_message_id=reply + 1 if retry else None, conversation_context="旧库摘要",
    )
    assert response.status == AgentStatus.COMPLETED
    args = service.orchestrator.execute.call_args.kwargs
    assert args["context_snapshot"]["target_database_id"] == target
    assert args["context_snapshot"]["target_dialect"] == "sqlite"
    assert args["conversation_context"] == "用户：当前问题\n助手：答复\nSQL: SELECT visible"
    if retry:
        assert args["context_snapshot"]["current_task"]["sql"] == "SELECT visible"
        assert not service._context_before(cid, tail + 1, target, revision)
        assert not service._context_before(cid, tail, target, revision)
