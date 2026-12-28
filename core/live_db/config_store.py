"""命名数据库连接配置的本地持久化。

配置文件位于应用数据目录、不进版本库，并以 0600 权限原子写入。测试通过状态
与连接参数指纹绑定：任何主机、端口、账号、密码、库名或 Schema 变更都会使
旧测试结果自动失效。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.utils.local_config import replace_private_text, settings_update

from .connections import connection_fingerprint, normalize_connection


class DatabaseConfigError(ValueError):
    """数据库配置文件或配置内容无效。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DatabaseConfigStore:
    def __init__(self, path: Optional[Path] = None):
        # 检测子进程只使用管道传来的单个快照，导入模块时不加载应用 .env。
        if path is None:
            import config

            path = Path(config.DATA_DIR) / "database_connections.json"
        self.path = Path(path)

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
        ids, names = set(), set()
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                raise DatabaseConfigError("数据库配置记录格式无效")
            # 仅在明确保存当前记录时固定 SQLite 路径，避免顺带改写其他旧记录。
            normalized = normalize_connection(row, resolve_sqlite_path=False)
            normalized.update({
                "id": str(row["id"]),
                "tested_at": row.get("tested_at"),
                "tested_fingerprint": row.get("tested_fingerprint"),
            })
            # 表单、选择器和目标解析必须指向同一条记录，不能由显示顺序决定。
            name = normalized["name"].casefold()
            if normalized["id"] in ids or name in names:
                raise DatabaseConfigError("数据库配置 ID 或名称重复，请检查配置文件")
            ids.add(normalized["id"])
            names.add(name)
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

    def require_tested_snapshot(self, previous: Dict[str, Any]) -> None:
        """连接和测试记录均须与操作开始时一致，避免发布已撤销目标的元数据。"""
        current = self.get(previous["id"])
        if current is None or current != previous or not self.is_tested(current):
            raise DatabaseConfigError("连接参数已变化，请刷新后重新核对")

    @staticmethod
    def revision(connection: Dict[str, Any]) -> tuple[str, str]:
        """编辑冲突也要检查显示名，连接测试仍只绑定实际连接参数。"""
        return connection["name"], connection_fingerprint(connection)

    def save(
        self, config: Dict[str, Any], *, tested: bool = False,
        expected_revision: tuple[str, str] | None = None,
        expected_fingerprint: str | None = None,
    ) -> Dict[str, Any]:
        with settings_update(self.path):
            return self._save_locked(
                config, tested=tested, expected_revision=expected_revision,
                expected_fingerprint=expected_fingerprint,
            )

    def _save_locked(
        self, config: Dict[str, Any], *, tested: bool, expected_revision: tuple[str, str] | None,
        expected_fingerprint: str | None,
    ) -> Dict[str, Any]:
        rows = self.list()
        connection_id = str(config.get("id") or uuid.uuid4().hex)
        existing = next((row for row in rows if row["id"] == connection_id), None)

        if expected_revision is not None and (
            existing is None or self.revision(existing) != expected_revision
        ):
            raise DatabaseConfigError("连接参数已变化，请刷新后重新核对")
        normalized = normalize_connection(config, existing=existing)
        duplicate = next((
            row for row in rows
            if row["id"] != connection_id
            and row["name"].casefold() == normalized["name"].casefold()
        ), None)
        if duplicate:
            raise DatabaseConfigError("配置名称已存在，请使用其他名称")

        fingerprint = connection_fingerprint(normalized)
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            raise DatabaseConfigError("连接参数已变化，请刷新后重新核对")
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

    def mark_tested(
        self, connection_id: str, *, expected_fingerprint: str | None = None,
        previous: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        with settings_update(self.path):
            existing = self.get(connection_id)
            if existing is None:
                raise DatabaseConfigError("数据库配置不存在，请重新选择")
            if previous is not None and existing != previous:
                raise DatabaseConfigError("连接参数已变化，请刷新后重新核对")
            return self._save_locked(
                existing, tested=True, expected_revision=None, expected_fingerprint=expected_fingerprint,
            )

    def invalidate_test(self, previous: Dict[str, Any]) -> bool:
        """只撤销本次复测开始时的成功记录，保留其他窗口刚更新的结果。"""
        if not previous.get("tested_at") or not previous.get("tested_fingerprint"):
            return False
        with settings_update(self.path):
            rows = self.list()
            for row in rows:
                if (
                    row["id"] == previous["id"]
                    and row["tested_at"] == previous["tested_at"]
                    and row["tested_fingerprint"] == previous["tested_fingerprint"]
                ):
                    row.update(tested_at=None, tested_fingerprint=None)
                    self._write(rows)
                    return True
            return False

    def _write(self, rows: List[Dict[str, Any]]) -> None:
        payload = {"version": 1, "connections": rows}
        try:
            content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            replace_private_text(self.path, content)
        except Exception as exc:
            raise DatabaseConfigError("数据库配置保存失败") from exc
