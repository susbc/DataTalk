"""DataTalk E2 MCP 领域工具适配层。

本包不修改 Legacy 业务路径；第三方 `mcp` 依赖仅在显式启动服务或客户端时导入。
"""
from .security import Principal, RequestIdentity
from .spec import CONTRACT_VERSION, DomainResult, ToolRegistry, ToolSpec

__all__ = [
    "CONTRACT_VERSION", "DomainResult", "Principal", "RequestIdentity",
    "ToolRegistry", "ToolSpec",
]
