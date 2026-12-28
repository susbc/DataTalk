"""图谱文件校验预览。离线时只在本地解析，不创建驱动。"""
import json

import streamlit as st

from app.i18n import _t
from config import GRAPH_MAX_DEPTH, GRAPH_MAX_EDGES, GRAPH_MAX_NODES, GRAPH_MAX_STRING_LENGTH, UPLOAD_MAX_BYTES
from core.knowledge import backup
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.neo4j_client import Neo4jClient
from core.lineage import LineageDocument, LineageValidator


def graph_connection(ctx, *, enabled: bool):
    if not ctx:
        st.info(_t("系统未初始化，请先在侧边栏完成初始化"))
    elif not enabled:
        st.info(_t("Neo4j 未启用。请启用 NEO4J_ENABLED 并重启应用后再写入。"))
    elif not ctx.neo4j_client or not ctx.neo4j_client.driver:
        st.warning(_t("Neo4j 连接失败。请检查服务地址和凭据，再从侧边栏重新初始化。"))
    else:
        return ctx.neo4j_client
    st.caption(_t("仍可在本地解析和下载预览，无法核对现有图谱或写入。"))
    return None


def backup_preview(summary: dict, comparison: dict | None = None) -> None:
    """在线和离线共用摘要，不显示备份节点、属性或 SQL 原文。"""
    st.info(_t("完整备份 · {nodes} 个节点 · {relationships} 条关系").format(**summary))
    st.caption(_t("文件结构与图谱数据的 SHA-256 校验通过。每个节点按完整标签组合计一次。"))
    current = comparison["current"] if comparison else None
    rows = []

    def add(category, name, count, actual):
        row = {_t("类别"): category, _t("类型"): name, _t("备份文件"): count}
        if current is not None:
            row.update({_t("图库"): actual, _t("差值（图库减备份）"): actual - count})
        rows.append(row)

    for key, label in (("nodes", _t("节点数")), ("relationships", _t("关系数")),
                       ("isolated_nodes", _t("孤立节点数"))):
        add(_t("汇总"), label, summary[key], current[key] if current is not None else None)
    for key, label in (("node_types", _t("节点标签组合")), ("relationship_types", _t("关系类型"))):
        before = summary[key]
        after = current[key] if current is not None else {}
        for name in sorted(before.keys() | after.keys()):
            add(label, name or _t("（无标签）"), before.get(name, 0), after.get(name, 0))
    st.dataframe(rows, hide_index=True, use_container_width=True)
    if comparison is None:
        return
    if comparison["status"] == "equal":
        st.success(_t("内容一致。已逐项核对节点标签、属性类型和值、关系方向、端点和重复次数。"))
    elif comparison["status"] == "different":
        reasons = {
            "counts": _t("节点、孤立节点或关系的数量或分类不同。"),
            "node_properties": _t("数量相同，节点的标签与属性组合不同。"),
            "edge_properties": _t("数量相同，关系的类型与属性组合不同。"),
            "topology": _t("数量相同，关系的方向、端点或重复次数不同。"),
        }
        st.warning(_t("内容不同。") + " " + reasons[comparison["reason"]])
    else:
        st.warning(_t("无法确认内容是否一致。数量和属性分布相同，部分节点的对应关系仍不明确。"))


def offline_graph_preview(data, *, lineage: bool) -> None:
    client = Neo4jClient("", "", "", graph_max_nodes=GRAPH_MAX_NODES, graph_max_edges=GRAPH_MAX_EDGES,
                         graph_max_depth=GRAPH_MAX_DEPTH, graph_max_string_length=GRAPH_MAX_STRING_LENGTH)
    try:
        if isinstance(data, dict) and data.get("format") == backup.FORMAT:
            summary = backup.preview_restore(client, data)
            backup_preview(summary)
            payload = json.dumps(summary, ensure_ascii=False, indent=2).encode()
        elif lineage:
            if "nodes" in data or "edges" in data:
                st.error(_t("文件混用了血缘与图谱格式，请分开上传。"))
                return
            doc = LineageDocument.from_dict(data)
            result = LineageValidator().validate(doc)
            if result["errors"]:
                st.error(_t("血缘 JSON 校验失败：{errs}").format(errs="；".join(result["errors"][:5])))
                return
            st.info(_t("解析完成 · {tables} 张表 · {columns} 个字段").format(
                tables=len(doc.tables), columns=sum(len(t.columns) for t in doc.tables)))
            payload = json.dumps(doc.to_dict(), ensure_ascii=False, indent=2).encode()
        else:
            doc, errors = client._prepare_graph(data)
            if errors:
                st.error(_t("知识图谱 JSON 结构异常："))
                for error in errors[:10]:
                    st.write(f"- {error}")
                return
            payload = backup.metadata_bytes(client, doc, UPLOAD_MAX_BYTES)
            nodes = doc["nodes"]
            st.info(_t("文件中有 {tables} 张表、{columns} 个字段、{edges} 条关系。").format(
                tables=sum(n["label"] == "Table" for n in nodes),
                columns=sum(n["label"] == "Column" for n in nodes), edges=len(doc["edges"])))
            st.caption(_t("导入文件包含数据库：{names}").format(
                names="、".join(str(r.get("name") or r["database_id"]) for r in client.get_import_database_refs(doc))))
    except GraphConflict as exc:
        st.error(_t(str(exc)))
        return
    except (ValueError, TypeError, KeyError, RecursionError):
        st.error(_t("无法解析预览，请核对 JSON 结构与文件类型。"))
        return
    st.download_button(_t("下载校验预览"), payload, "graph_preview.json", "application/json",
                       key="offline_graph_preview")
