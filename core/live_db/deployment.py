"""Server-owned PostgreSQL connection versions and mounted Secret references."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import URL, make_url


@dataclass(frozen=True)
class PostgreSQLDeployment:
    tenant_id: str
    data_source_id: str
    database_connection_id: str
    schema: str
    connection_config_version: int
    secret_version: str
    permission_policy_version: int
    statement_timeout_ms: int
    secret_ref: str

    @classmethod
    def load(cls, path: str) -> PostgreSQLDeployment:
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(document, dict) or document.pop("dialect") != "postgresql":
                raise ValueError
            config = cls(**document)
            for value in (config.connection_config_version, config.permission_policy_version,
                          config.statement_timeout_ms):
                if type(value) is not int or value <= 0:
                    raise ValueError
            for value in (config.tenant_id, config.data_source_id, config.database_connection_id,
                          config.schema, config.secret_version, config.secret_ref):
                if not isinstance(value, str) or not value.strip():
                    raise ValueError
            if config.database_connection_id != "live:postgresql":
                raise ValueError
            if (
                not Path(config.secret_ref).is_absolute()
                or Path(config.secret_version).name != config.secret_version
                or config.secret_version in {".", ".."}
            ):
                raise ValueError
            return config
        except (OSError, KeyError, TypeError, ValueError):
            raise ValueError("服务端 PostgreSQL 连接配置无效") from None

    def connection_url(self) -> URL:
        try:
            secret_path = Path(self.secret_ref) / self.secret_version
            url = make_url(secret_path.read_text(encoding="utf-8").strip())
            if url.drivername not in {"postgresql", "postgresql+psycopg2"}:
                raise ValueError
            if not url.database:
                raise ValueError
            if {"host", "hostaddr", "dbname"} & url.query.keys():
                raise ValueError
            if url.host not in {None, "127.0.0.1", "::1", "localhost"} and (
                url.query.get("sslmode") != "verify-full"
            ):
                raise ValueError
            return url.set(drivername="postgresql+psycopg2")
        except Exception:
            raise ValueError("无法读取 PostgreSQL Secret 版本") from None
