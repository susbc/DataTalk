"""编译发布、回滚和读取应始终指向同一份已提交的语义快照。"""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.semantic.compiler import SemanticCompileError, SemanticCompiler
from core.semantic.registry import SemanticRegistry, SemanticRegistryError
from core.semantic.storage import SemanticStorageError, read_bytes_no_follow


def _source(root, version="1.0.0", name="sales"):
    path = root / f"{name}.yaml"
    path.write_text(f"""
schema_version: 1
model_version: {version}
datasource: {name}
dialect: mysql
entities:
  - name: orders
    name_cn: 订单
    fields:
      - {{name: id, name_cn: 订单号, data_type: bigint, role: identifier}}
""", encoding="utf-8")
    return path


def test_first_activation_of_distinct_sources_and_explicit_rollback(tmp_path):
    root = tmp_path / ".compiled"
    compiler = SemanticCompiler()
    sales = compiler.compile_file(_source(tmp_path), root)
    support = compiler.compile_file(_source(tmp_path, "2.0.0", "support"), root)
    sales_bytes = (root / "sales/1.0.0.json").read_bytes()
    compiler.compile_file(_source(tmp_path, "1.1.0"), root)
    assert compiler.compile_file(_source(tmp_path), root) == sales
    assert (root / "sales/1.0.0.json").read_bytes() == sales_bytes
    assert SemanticRegistry(root, "sales").load_active() == sales
    assert SemanticRegistry(root, "support").load_active() == support


def test_concurrent_first_activation_keeps_both_datasources(tmp_path):
    root = tmp_path / ".compiled"
    paths = [_source(tmp_path, name=name) for name in ("support", "sales")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = [pool.submit(SemanticCompiler().compile_file, path, root) for path in paths]
        for path, result in zip(paths, future):
            assert result.result(timeout=10) == SemanticRegistry(root, path.stem).load_active()


def test_slow_compile_cannot_reactivate_source_superseded_before_lock(tmp_path):
    root = tmp_path / ".compiled"
    source = _source(tmp_path)
    published = []

    def publish_newer():
        published.append(SemanticCompiler().compile_file(_source(tmp_path, "2.0.0"), root))
        return "2026-09-09T00:00:00Z"

    with pytest.raises(SemanticCompileError):
        SemanticCompiler(clock=publish_newer).compile_file(source, root)
    assert SemanticRegistry(root, "sales").load_active() == published[0]
    assert not (root / "sales/1.0.0.json").exists()


@pytest.mark.parametrize("prior", [True, False])
def test_source_edited_during_manifest_publication_keeps_prior_activation(tmp_path, monkeypatch, prior):
    root = tmp_path / ".compiled"
    manifest = root / "manifest.json"
    if prior:
        SemanticCompiler().compile_file(_source(tmp_path), root)
        original = manifest.read_bytes()
    source = _source(tmp_path, "2.0.0")
    replace = os.replace

    def change_source(src, dst, **kwargs):
        replace(src, dst, **kwargs)
        if Path(dst).name == manifest.name:
            _source(tmp_path, "3.0.0")

    monkeypatch.setattr(os, "replace", change_source)
    with pytest.raises(SemanticCompileError):
        SemanticCompiler().compile_file(source, root)
    if prior:
        assert manifest.read_bytes() == original
    else:
        assert not manifest.exists()
    assert "3.0.0" in source.read_text()


@pytest.mark.parametrize("prior", [True, False])
def test_rollback_never_overwrites_a_different_writers_manifest(tmp_path, monkeypatch, prior):
    root = tmp_path / ".compiled"
    manifest = root / "manifest.json"
    if prior:
        SemanticCompiler().compile_file(_source(tmp_path), root)
    other = tmp_path / "other.json"
    foreign = b'{"active":{"support":"1.3.0"}}'
    other.write_bytes(foreign)
    replace = os.replace

    def external_update(src, dst, **kwargs):
        replace(src, dst, **kwargs)
        if Path(dst).name == manifest.name and other.exists():
            replace(other, manifest)

    monkeypatch.setattr(os, "replace", external_update)
    with pytest.raises(SemanticCompileError):
        SemanticCompiler().compile_file(_source(tmp_path, "2.0.0"), root)
    assert manifest.read_bytes() == foreign


def test_registry_never_reads_tentative_manifest_before_rollback(tmp_path, monkeypatch):
    root = tmp_path / ".compiled"
    original = SemanticCompiler().compile_file(_source(tmp_path), root)
    registry = SemanticRegistry(root, "sales")
    registry.load_active()
    published = threading.Event()
    release = threading.Event()
    reading = threading.Event()
    replace = os.replace

    def publish_then_fail(src, dst, **kwargs):
        replace(src, dst, **kwargs)
        if Path(dst).name == "manifest.json" and not published.is_set():
            published.set()
            assert release.wait(5)
            (root / "sales/2.0.0.json").write_text("{}")

    def reload():
        reading.set()
        return registry.load_active()

    monkeypatch.setattr(os, "replace", publish_then_fail)
    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(SemanticCompiler().compile_file, _source(tmp_path, "2.0.0"), root)
        assert published.wait(5)
        read = pool.submit(reload)
        try:
            assert reading.wait(5)
            assert registry.get_snapshot() == original
            with pytest.raises(TimeoutError):
                read.result(timeout=0.2)
        finally:
            release.set()
        with pytest.raises(SemanticCompileError):
            write.result(timeout=5)
        assert read.result(timeout=5) == original
        assert registry.get_snapshot() == original


def test_registry_can_read_deployed_snapshot_without_creating_a_lock(tmp_path):
    root = tmp_path / ".compiled"
    expected = SemanticCompiler().compile_file(_source(tmp_path), root)
    lock = root / ".semantic-compile.lock"
    lock.unlink()
    assert SemanticRegistry(root, "sales").load_active() == expected
    assert not lock.exists()
    with pytest.raises(SemanticRegistryError):
        SemanticRegistry(tmp_path / "missing", "sales").load_active()
    assert not (tmp_path / "missing").exists()


def test_nested_registry_load_keeps_committed_snapshot_without_waiting_on_self(tmp_path, monkeypatch):
    from core.semantic import storage

    root = tmp_path / ".compiled"
    SemanticCompiler().compile_file(_source(tmp_path), root)
    registry = SemanticRegistry(root, "sales")
    original = registry.load_active()
    with storage.semantic_transaction_lock(root):
        with monkeypatch.context() as patch:
            patch.setattr(storage._fcntl, "flock", lambda *_: pytest.fail("recursive flock"))
            with pytest.raises(SemanticRegistryError):
                registry.load_active()
    assert registry.get_snapshot() is original


def test_failed_read_of_just_published_manifest_restores_old_bytes(tmp_path, monkeypatch):
    root = tmp_path / ".compiled"
    compiler = SemanticCompiler()
    compiler.compile_file(_source(tmp_path), root)
    manifest = root / "manifest.json"
    original = manifest.read_bytes()
    read = compiler._read_verified

    def fail_once(path):
        if path == manifest:
            raise SemanticCompileError("manifest unavailable")
        return read(path)

    monkeypatch.setattr(compiler, "_read_verified", fail_once)
    with pytest.raises(SemanticCompileError):
        compiler.compile_file(_source(tmp_path, "2.0.0"), root)
    assert manifest.read_bytes() == original


def test_directory_token_accepts_sibling_but_rejects_parent_replacement(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    source = _source(parent)
    verified = read_bytes_no_follow(source)
    (parent / "sibling").mkdir()
    verified.verify()
    parent.rename(tmp_path / "old")
    parent.mkdir()
    os.link(tmp_path / "old/sales.yaml", source)
    with pytest.raises(SemanticStorageError):
        verified.verify()


def test_runtime_does_not_load_another_compile_after_its_own(tmp_path, monkeypatch):
    from core.app_context import ApplicationConfigurationError, ApplicationContext

    _source(tmp_path)
    ctx = ApplicationContext.__new__(ApplicationContext)
    original = SemanticRegistry.load_active
    active = []

    def switched(registry):
        SemanticCompiler().compile_file(_source(tmp_path, "2.0.0"), registry.compiled_root)
        active.append(original(registry))
        return active[-1]

    monkeypatch.setattr(SemanticRegistry, "load_active", switched)
    config = {"semantic_governance_enabled": True, "semantic_model_dir": str(tmp_path),
              "semantic_datasource": "sales", "sql_dialect": "mysql"}
    with pytest.raises(ApplicationConfigurationError):
        ctx._build_governance_components(config)
    assert active[0].model_version == "2.0.0"
    assert json.loads((tmp_path / ".compiled/manifest.json").read_text())["active"] == {"sales": "2.0.0"}


def test_explicit_reload_picks_up_a_yaml_rollback_with_no_widget_changes(tmp_path):
    from tests.test_governance_panel import BASE_CONFIG, FakeContext, _panel, _save

    class Context(FakeContext):
        def reload_governance(self, **updates):
            super().reload_governance(**updates)
            root = tmp_path / ".compiled"
            SemanticCompiler().compile_file(tmp_path / "sales.yaml", root)
            self.semantic_registry = SemanticRegistry(root, "sales")
            self.semantic_registry.load_active()

    ctx = Context(dict(BASE_CONFIG, semantic_governance_enabled=True,
                       semantic_model_dir=str(tmp_path), semantic_datasource="sales"))
    _source(tmp_path, "2.0.0")
    ctx.reload_governance()
    app = _panel(ctx, tmp_path)
    _source(tmp_path)
    _save(app)
    assert not app.exception
    assert ctx.semantic_registry.get_snapshot().model_version == "1.0.0"
    assert ctx.reload_calls == [{}, {}]


def test_governance_panel_rejects_stale_save_after_policy_change(tmp_path):
    from tests.test_governance_panel import FakeContext, _panel, _save

    ctx = FakeContext()
    app = _panel(ctx, tmp_path)
    ctx.reload_governance(sql_blocked_tables=["newly_blocked"])
    app.number_input(key="cfg_gov_sql_query_max_rows").set_value(200)
    _save(app)
    assert not app.exception
    assert ctx.reload_calls == [{"sql_blocked_tables": ["newly_blocked"]}]
    assert app.warning
    assert app.text_area(key="cfg_gov_sql_blocked_tables").value == "newly_blocked"


def test_output_may_not_overwrite_the_source(tmp_path):
    output = tmp_path / ".compiled"
    schema = tmp_path / "schema/semantic-model.schema.json"
    schema.parent.mkdir()
    original = _source(tmp_path).read_bytes()
    schema.write_bytes(original)
    with pytest.raises(SemanticCompileError):
        SemanticCompiler().compile_file(schema, output, expected_datasource="sales")
    assert schema.read_bytes() == original
    assert not output.exists()
