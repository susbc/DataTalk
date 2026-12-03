"""Non-secret connection identity stored with managed execution and approval records."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


MANAGED_SQL_OPERATION = "sql_execute"


class ExecutionBindingError(PermissionError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ConnectionVersionBinding:
    tenant_id: str
    data_source_id: str
    database_connection_id: str
    connection_config_version: int
    secret_version: str
    permission_policy_version: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> ConnectionVersionBinding:
        try:
            binding = cls(**value)
        except TypeError:
            raise ExecutionBindingError("CONNECTION_BINDING_REQUIRED") from None
        if any(
            not isinstance(item, str) or not item.strip()
            for item in (binding.tenant_id, binding.data_source_id,
                         binding.database_connection_id, binding.secret_version)
        ) or any(
            type(item) is not int or item < 1
            for item in (binding.connection_config_version, binding.permission_policy_version)
        ):
            raise ExecutionBindingError("CONNECTION_BINDING_REQUIRED")
        return binding
