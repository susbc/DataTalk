"""构建窗口不得把旧点击应用到重新排序或已变更的连接。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest


@pytest.fixture
def builder(tmp_path):
    records = [
        {"id": key, "name": key.upper(), "dialect": "sqlite", "database": str(tmp_path / f"{key}.db")}
        for key in ("a", "b")
    ]
    for key in ("a", "b"):
        (tmp_path / f"{key}.db").touch()
    store = Mock()
    store.list_tested.side_effect = lambda: sorted(
        [dict(row) for row in records if store.is_tested(row)], key=lambda row: row["name"],
    )
    store.get.side_effect = lambda key: next((dict(row) for row in records if row["id"] == key), None)
    store.is_tested.side_effect = lambda row: row.get("tested", True)
    build = Mock(return_value={"extract": {"databases": 1, "tables": 1, "columns": 1}})
    app = AppTest.from_string("""
from unittest.mock import patch
import streamlit as st
from app.pages import kg_builder
with (
    patch.object(kg_builder, "DatabaseConfigStore", return_value=st.session_state.store),
    patch.object(kg_builder, "build_three_layer_graph", st.session_state.build),
    patch.object(kg_builder, "_refresh_app_context"),
):
    kg_builder.render_graph_builder()
""")
    app.session_state["store"] = store
    app.session_state["build"] = build
    app.session_state["app_context"] = SimpleNamespace(
        neo4j_client=SimpleNamespace(driver=True, execute_query=lambda *_: []),
    )
    app.run()
    assert not app.exception
    return app, records, store, build


def _run(app):
    app.run()
    assert not app.exception


@pytest.mark.parametrize("change", ["rename", "endpoint", "replace", "untested", "removed"])
def test_changed_connection_blocks_stale_build(builder, change):
    app, records, _, build = builder
    if change == "rename":
        records[0]["name"] = "Z"  # 已测试状态保留，同时排序移至末尾
    elif change == "endpoint":
        records[0]["database"] = "other.db"  # 另一窗口已经重新测试
    elif change == "replace":
        records[0]["id"] = "other"  # 同显示名、同参数、不同连接
    elif change == "untested":
        records[0]["tested"] = False
    else:
        records.pop(0)
    app.button(key="build_db").click()
    _run(app)
    build.assert_not_called()
    assert app.warning


@pytest.mark.parametrize("change", [{"database": "other.db"}, {"tested": False}, {"name": "Z"}])
def test_build_rechecks_config_after_listing(builder, change):
    app, records, store, build = builder
    store.get.side_effect = lambda key: {**records[0], **change}
    app.button(key="build_db").click()
    _run(app)
    build.assert_not_called()


def test_reordering_preserves_the_selected_connection(builder):
    app, records, _, build = builder
    records[1]["name"] = "0"  # 别的连接排到当前选择之前
    app.button(key="build_db").click()
    _run(app)
    build.assert_called_once()
    assert build.call_args.args[0]["id"] == "a"


def test_user_can_select_another_connection_and_retry_after_review(builder):
    app, records, _, build = builder
    app.selectbox(key="live_metadata_config").select("B · SQLite")
    _run(app)
    records[1]["name"] = "C"
    app.button(key="build_db").click()
    _run(app)
    build.assert_not_called()
    assert app.selectbox(key="live_metadata_config").value == "C · SQLite"
    app.button(key="build_db").click()
    _run(app)
    build.assert_called_once()
    assert build.call_args.args[0] == records[1]


@pytest.fixture(params=["json", "sql"])
def lineage(request):
    from app.pages.kg_builder import _lineage_key
    from core.lineage.template import LINEAGE_TEMPLATE, lineage_template_json

    bases = [{"id": key, "name": key.upper(), "db_type": "hive"} for key in ("a", "b")]
    listing = Mock(side_effect=lambda _: [dict(row) for row in bases])
    counts = Mock(return_value=0)
    loader = Mock()
    loader.load.return_value = {"written": 1}
    app = AppTest.from_string("""
from unittest.mock import patch
import streamlit as st
from app.pages import kg_builder

def upload(label, **kwargs):
    return st.session_state.upload if label == "上传 DDL 或 JSON 文件" else None

with (
    patch.object(kg_builder, "DatabaseConfigStore") as store,
    patch.object(kg_builder, "list_knowledge_bases", st.session_state.listing),
    patch.object(kg_builder, "count_lineage_edges_for_db", st.session_state.counts),
    patch.object(kg_builder, "LineageNeo4jLoader", return_value=st.session_state.loader),
    patch.object(kg_builder.st, "file_uploader", upload),
    patch.object(kg_builder, "read_uploaded_text", return_value=st.session_state.source),
    patch.object(kg_builder, "_refresh_app_context"),
):
    store.return_value.list_tested.return_value = []
    kg_builder.render_graph_builder()
""")
    app.session_state["listing"] = listing
    app.session_state["source"] = lineage_template_json()
    app.session_state["counts"] = counts
    app.session_state["loader"] = loader
    app.session_state["app_context"] = SimpleNamespace(
        neo4j_client=SimpleNamespace(driver=True, execute_query=lambda *_: []),
    )
    app.session_state["upload"] = SimpleNamespace(name="test.json") if request.param == "json" else None
    if request.param == "sql":
        app.session_state["lineage_doc"] = LINEAGE_TEMPLATE
        app.session_state["lineage_source_key"] = _lineage_key("", "0", "hive", "prod", "", None)
    app.run()
    assert not app.exception

    def submit():
        label = "开始构建" if request.param == "json" else "导入 Neo4j"
        next(button for button in app.button if button.label == label).click()
        _run(app)

    return SimpleNamespace(
        app=app, bases=bases, listing=listing, counts=counts, load=loader.load,
        prefix=f"{request.param}_lineage_target", submit=submit,
    )


@pytest.mark.parametrize("lineage", ["sql"], indirect=True)
def test_parse_and_submit_preserves_missing_catalog_attributes(lineage):
    app = lineage.app
    app.text_area[0].set_value("INSERT INTO ads.x (amount) SELECT t.amount FROM ods.t t")
    app.button(key="lineage_parse").click()
    _run(app)
    assert not app.error
    lineage.submit()
    lineage.load.assert_called_once()
    doc = lineage.load.call_args.args[0]
    assert doc.column_lineage[0].source_column_ids == ["column:hive:prod:ods.t.amount"]
    col = doc.column_index()["column:hive:prod:ods.t.amount"]
    assert not ({"ordinal_position", "is_primary_key", "is_nullable"} & col.model_fields_set)


def test_lineage_reordering_keeps_the_original_target(lineage):
    lineage.bases.reverse()
    lineage.submit()
    lineage.load.assert_called_once()
    assert lineage.load.call_args.kwargs["target_database"]["id"] == "a"
    assert not lineage.load.call_args.kwargs["replace_existing"]


def test_lineage_confirmation_requires_same_input(lineage):
    lineage.counts.return_value = 3
    _run(lineage.app)
    checkbox = f"{lineage.prefix}_replace"
    lineage.app.checkbox(key=checkbox).check()
    _run(lineage.app)
    if lineage.prefix.startswith("sql"):
        lineage.app.text_area[0].set_value("SELECT * FROM new_table")
    else:
        lineage.app.session_state["source"] += " "
    lineage.submit()
    lineage.load.assert_not_called()
    if lineage.prefix.startswith("sql"):
        assert "lineage_doc" not in lineage.app.session_state
        assert not any(b.label == "导入 Neo4j" for b in lineage.app.button)
    else:
        assert not lineage.app.checkbox(key=checkbox).value


def test_lineage_confirmation_requires_same_connection(lineage):
    lineage.counts.return_value = 2
    _run(lineage.app)
    checkbox = f"{lineage.prefix}_replace"
    lineage.app.checkbox(key=checkbox).check()
    _run(lineage.app)
    lineage.app.session_state["app_context"].neo4j_client.database = "another"
    lineage.submit()
    lineage.load.assert_not_called()
    assert not lineage.app.checkbox(key=checkbox).value


def test_lineage_same_name_uses_selected_id(lineage):
    lineage.bases[1]["name"] = "A"
    _run(lineage.app)
    selector = lineage.app.selectbox(key=f"{lineage.prefix}_existing")
    assert selector.options == ["A（hive） [a]", "A（hive） [b]"]
    selector.select_index(1)
    _run(lineage.app)
    lineage.submit()
    assert lineage.load.call_args.kwargs["target_database"]["id"] == "b"


def test_lineage_rechecks_edge_count_before_loading(lineage):
    lineage.counts.side_effect = [0, 4]
    lineage.submit()
    lineage.load.assert_not_called()


@pytest.mark.parametrize("conflict", [False, True])
def test_new_lineage_target_cannot_overwrite_a_concurrent_creation(lineage, conflict):
    mode = lineage.app.radio(key=f"{lineage.prefix}_mode")
    mode.set_value(mode.options[1])
    _run(lineage.app)
    lineage.app.text_input(key=f"{lineage.prefix}_new_name").set_value("new_db")
    _run(lineage.app)
    if conflict:
        concurrent = {"id": "kb:new_db", "name": "new_db", "db_type": "hive"}
        lineage.listing.side_effect = [lineage.bases, [*lineage.bases, concurrent]]
    lineage.submit()
    if conflict:
        lineage.load.assert_not_called()
    else:
        assert lineage.load.call_args.kwargs["target_database"]["id"] == "kb:new_db"
        assert not lineage.load.call_args.kwargs["replace_existing"]


@pytest.mark.parametrize("change", ["remove", "rename", "replace", "before_write"])
def test_stale_import_does_not_write_another_knowledge_base(lineage, change):
    if change == "remove":
        lineage.bases.pop(0)
    elif change == "rename":
        lineage.bases[0]["name"] = "Z"
    elif change == "replace":
        lineage.bases[0]["id"] = "other"
    else:
        lineage.listing.side_effect = [lineage.bases, lineage.bases[1:]]
    lineage.submit()
    lineage.load.assert_not_called()


@pytest.mark.parametrize("change", ["target", "count", "revision"])
def test_replace_confirmation_cannot_be_reused(lineage, change):
    lineage.counts.return_value = 3
    _run(lineage.app)
    checkbox = f"{lineage.prefix}_replace"
    lineage.app.checkbox(key=checkbox).check()
    _run(lineage.app)
    if change == "target":
        lineage.app.selectbox(key=f"{lineage.prefix}_existing").select_index(1)
        _run(lineage.app)
    elif change == "revision":
        lineage.bases[0]["_lineage_revision"] = "updated"
    else:
        lineage.counts.return_value = 5
    lineage.submit()
    lineage.load.assert_not_called()
    assert not lineage.app.checkbox(key=checkbox).value
    lineage.app.checkbox(key=checkbox).check()
    _run(lineage.app)
    lineage.submit()
    lineage.load.assert_called_once()
    assert lineage.load.call_args.kwargs["replace_existing"]
    assert lineage.load.call_args.kwargs["target_database"]["id"] == ("b" if change == "target" else "a")
