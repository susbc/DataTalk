"""受管 PostgreSQL 反射结果只在原权限和连接版本有效时发布。"""
import pytest

from core.metadata.service import MetadataService
from tests.e5.test_postgresql_target import target  # noqa: F401


@pytest.mark.parametrize("switch", [{"permission_policy_version": 2}, {"secret_version": "v2"}])
def test_postgres_rotation_while_reading_metadata(target, switch, monkeypatch):  # noqa: F811
    manager, publish, _, _ = target
    service = MetadataService(live_manager=manager)
    reflect = manager._reflect_schema
    captured = []

    def rotate_after_read(*args, **kwargs):
        result = reflect(*args, **kwargs)
        captured.append(len(result["tables"]))
        publish(**switch)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_reflect_schema", rotate_after_read)
        stale = service.list_tables("live:postgresql", tenant_id="tenant-a")
    assert captured == [32]
    assert stale.data is None and not stale.source_info.is_complete
    current = service.list_tables("live:postgresql", tenant_id="tenant-a")
    assert current.source_info.is_complete
    assert {table.name for table in current.data} == {f"orders_{i:02}" for i in range(32)}
