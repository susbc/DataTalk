"""命名数据库连接配置的本地持久化。

配置文件位于应用数据目录、不进版本库，并以 0600 权限原子写入。测试通过状态
与连接参数指纹绑定：任何主机、端口、账号、密码、库名或 Schema 变更都会使
旧测试结果自动失效。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import config as app_config

from .connections import connection_fingerprint, normalize_connection


class DatabaseConfigError(ValueError):
    """数据库配置文件或配置内容无效。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DatabaseConfigStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else (
            Path(app_config.DATA_DIR) / "database_connections.json"
        )

    def list(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DatabaseConfigError("数据库配置文件无法读取") from exc
        rows = data.get("connections") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise DatabaseConfigError("数据库配置文件格式无效")
        result = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                raise DatabaseConfigError("数据库配置记录格式无效")
            normalized = normalize_connection(row)
            normalized.update({
                "id": str(row["id"]),
                "tested_at": row.get("tested_at"),
                "tested_fingerprint": row.get("tested_fingerprint"),
            })
            result.append(normalized)
        return sorted(result, key=lambda item: item["name"].casefold())

    def get(self, connection_id: str) -> Optional[Dict[str, Any]]:
        return next((row for row in self.list() if row["id"] == connection_id), None)

    def is_tested(self, connection: Dict[str, Any]) -> bool:
        fingerprint = connection.get("tested_fingerprint")
        return bool(
            fingerprint
            and connection.get("tested_at")
            and fingerprint == connection_fingerprint(connection)
        )

    def list_tested(self) -> List[Dict[str, Any]]:
        return [row for row in self.list() if self.is_tested(row)]

    def save(self, config: Dict[str, Any], *, tested: bool = False) -> Dict[str, Any]:
        rows = self.list()
        connection_id = str(config.get("id") or uuid.uuid4().hex)
        existing = next((row for row in rows if row["id"] == connection_id), None)

        candidate = dict(config)
        candidate["id"] = connection_id
        # 编辑时密码留空表示沿用，绝不会把空密码意外覆盖到已保存配置。
        if existing and not candidate.get("password"):
            candidate["password"] = existing.get("password", "")
        normalized = normalize_connection(candidate)
        duplicate = next((
            row for row in rows
            if row["id"] != connection_id
            and row["name"].casefold() == normalized["name"].casefold()
        ), None)
        if duplicate:
            raise DatabaseConfigError("配置名称已存在，请使用其他名称")

        fingerprint = connection_fingerprint(normalized)
        unchanged_test = bool(
            existing and self.is_tested(existing)
            and existing.get("tested_fingerprint") == fingerprint
        )
        normalized.update({
            "id": connection_id,
            "tested_at": existing.get("tested_at") if unchanged_test else None,
            "tested_fingerprint": (
                existing.get("tested_fingerprint") if unchanged_test else None
            ),
        })
        if tested:
            normalized.update({
                "tested_at": _utc_now(), "tested_fingerprint": fingerprint,
            })

        rows = [row for row in rows if row["id"] != connection_id]
        rows.append(normalized)
        self._write(rows)
        return normalized

    def mark_tested(self, connection_id: str) -> Dict[str, Any]:
        existing = self.get(connection_id)
        if existing is None:
            raise DatabaseConfigError("数据库配置不存在，请重新选择")
        return self.save(existing, tested=True)

    def _write(self, rows: List[Dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "connections": rows}
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            temporary.replace(self.path)
            os.chmod(self.path, 0o600)
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            raise DatabaseConfigError("数据库配置保存失败") from exc
