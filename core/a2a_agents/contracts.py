"""A2A Protocol 1.0 Message、DataPart 与版本化 Artifact 绑定。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from typing import Any

from core.agents.base import AgentInput
from core.agents.response import AgentResponse

CONTRACT_VERSION = "1.0.0"
AGENT_RESPONSE_SCHEMA = "datatalk.agent-response.v1"
AGENT_RESPONSE_ARTIFACT_NAME = "datatalk.agent-response"
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,190}$")


class A2AContractError(ValueError):
    """远程契约不可信、版本不兼容或摘要不一致。"""


def canonical_json(payload: Any) -> bytes:
    try:
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise A2AContractError("A2A 数据必须是确定性 JSON") from exc


def payload_sha256(payload: Any) -> str:
    """对 A2A Protobuf JSON 的实际数值语义计算稳定摘要。

    Struct 使用 double 表示数字；直接对发送前的 Python float 文本哈希，会在
    MessageToDict 后产生不同的合法浮点文本。先做一次协议等价规范化，再计算
    摘要，接收端重复同一规范化即可验证内容，且不会放宽 SHA-256 校验。
    """
    from google.protobuf import json_format, struct_pb2

    canonical_json(payload)  # 在协议转换前拒绝 NaN、Infinity 和非 JSON 类型。
    container = struct_pb2.Struct()
    try:
        json_format.ParseDict({"value": payload}, container)
        normalized = json_format.MessageToDict(container)["value"]
    except (TypeError, ValueError) as exc:
        raise A2AContractError("A2A 数据无法规范化为 Protobuf JSON") from exc
    return hashlib.sha256(canonical_json(normalized)).hexdigest()


def _validated_input_dict(agent_input: AgentInput) -> dict[str, Any]:
    payload = asdict(agent_input)
    for field in ("conversation_id", "message_id", "intent"):
        value = payload.get(field)
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise A2AContractError(f"AgentInput.{field} 格式无效")
    if not isinstance(payload.get("user_query"), str) or not payload["user_query"].strip():
        raise A2AContractError("AgentInput.user_query 不能为空")
    if len(payload["user_query"]) > 20_000:
        raise A2AContractError("AgentInput.user_query 超过长度限制")
    # 身份只来自已验证的 Delegation Token，不允许消息体自报租户或主体。
    forbidden = {"tenant_id", "access_token", "authorization", "dsn", "password"}
    if forbidden.intersection(payload):
        raise A2AContractError("AgentInput 不得包含身份凭据或自报租户")
    canonical_json(payload)
    return payload


def make_send_request(agent_input: AgentInput, *, task_id: str):
    from google.protobuf import json_format
    from a2a.types import Message, Part, Role, SendMessageRequest

    if not _ID.fullmatch(task_id):
        raise A2AContractError("task_id 格式无效")
    payload = _validated_input_dict(agent_input)
    part = Part()
    json_format.ParseDict({"data": {"agent_input": payload}}, part)
    message = Message(
        message_id=agent_input.message_id,
        context_id=agent_input.conversation_id,
        role=Role.ROLE_USER,
        parts=[part],
    )
    request = SendMessageRequest(message=message)
    request.metadata["datatalk"] = {
        "contract_version": CONTRACT_VERSION,
        "request_sha256": payload_sha256(payload),
        # 新任务由服务端生成 ID；客户端稳定标识仅作为幂等关联键。
        "idempotency_key": task_id,
    }
    return request


def agent_input_from_request(request: Any, *, expected_task_id: str) -> AgentInput:
    from google.protobuf import json_format

    metadata = json_format.MessageToDict(request.metadata)
    binding = metadata.get("datatalk") or {}
    if binding.get("contract_version") != CONTRACT_VERSION:
        raise A2AContractError("A2A 请求契约版本不受支持")
    message = request.message
    if message.task_id != expected_task_id:
        raise A2AContractError("Message.task_id 与任务上下文不一致")
    data_parts = [p for p in message.parts if p.HasField("data")]
    if len(message.parts) != 1 or len(data_parts) != 1:
        raise A2AContractError("Metadata QA 请求必须且只能包含一个 DataPart")
    body = json_format.MessageToDict(data_parts[0].data)
    payload = body.get("agent_input")
    if not isinstance(payload, dict):
        raise A2AContractError("DataPart 缺少 agent_input")
    if binding.get("request_sha256") != payload_sha256(payload):
        raise A2AContractError("AgentInput 请求摘要不一致")
    if message.message_id != payload.get("message_id"):
        raise A2AContractError("Message.message_id 与 AgentInput 不一致")
    if message.context_id != payload.get("conversation_id"):
        raise A2AContractError("Message.context_id 与 AgentInput 不一致")
    try:
        agent_input = AgentInput(**payload)
    except (TypeError, ValueError) as exc:
        raise A2AContractError("AgentInput 字段不符合现有契约") from exc
    _validated_input_dict(agent_input)
    return agent_input


def response_artifact_parts(response: AgentResponse) -> tuple[list[Any], dict[str, Any]]:
    from google.protobuf import json_format
    from a2a.types import Part

    payload = response.to_dict()
    digest = payload_sha256(payload)
    part = Part()
    json_format.ParseDict({
        "data": {
            "schema": AGENT_RESPONSE_SCHEMA,
            "sha256": digest,
            "response": payload,
        }
    }, part)
    metadata = {
        "schema": AGENT_RESPONSE_SCHEMA,
        "sha256": digest,
        "contract_version": CONTRACT_VERSION,
    }
    return [part], metadata


def response_from_task(task: Any, *, expected_task_id: str) -> tuple[AgentResponse, dict[str, Any]]:
    from google.protobuf import json_format
    from a2a.types import TaskState

    if task.id != expected_task_id:
        raise A2AContractError("返回 Task ID 与请求不一致")
    if task.status.state not in {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_INPUT_REQUIRED,
        TaskState.TASK_STATE_CANCELED,
    }:
        raise A2AContractError("任务尚未进入可核对的终态")
    if task.status.state == TaskState.TASK_STATE_CANCELED and not task.artifacts:
        response = AgentResponse.error_response(
            conversation_id=task.context_id, message_id=task.id, intent="metadata_qa",
            agent="metadata_qa_agent", error="A2A_TASK_CANCELED", content="远程元数据任务已取消。",
        )
        return response, {
            "task_id": task.id, "context_id": task.context_id,
            "artifact_schema": None, "artifact_sha256": None,
            "task_state": TaskState.Name(task.status.state),
        }
    matching = [a for a in task.artifacts if a.name == AGENT_RESPONSE_ARTIFACT_NAME]
    if len(task.artifacts) != 1 or len(matching) != 1:
        raise A2AContractError("任务必须包含唯一的 AgentResponse Artifact")
    artifact = matching[0]
    metadata = json_format.MessageToDict(artifact.metadata)
    if metadata.get("schema") != AGENT_RESPONSE_SCHEMA:
        raise A2AContractError("Artifact Schema 不受支持")
    if len(artifact.parts) != 1 or not artifact.parts[0].HasField("data"):
        raise A2AContractError("AgentResponse Artifact 必须包含单个 DataPart")
    body = json_format.MessageToDict(artifact.parts[0].data)
    payload = body.get("response")
    if body.get("schema") != AGENT_RESPONSE_SCHEMA or not isinstance(payload, dict):
        raise A2AContractError("Artifact DataPart 结构无效")
    expected_hash = metadata.get("sha256")
    if body.get("sha256") != expected_hash or payload_sha256(payload) != expected_hash:
        raise A2AContractError("Artifact SHA-256 校验失败")
    response = AgentResponse.from_dict(payload)
    return response, {
        "task_id": task.id,
        "context_id": task.context_id,
        "artifact_schema": AGENT_RESPONSE_SCHEMA,
        "artifact_sha256": expected_hash,
        "task_state": TaskState.Name(task.status.state),
    }
