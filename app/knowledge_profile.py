"""仅在用户点击时读取一对 JOIN 键的汇总数字。"""
from datetime import datetime

import streamlit as st

from app.i18n import _t
from app.knowledge_annotation import _key
from core.knowledge import join_validation
from core.knowledge.graph_scope import GraphConflict
from core.live_db import DatabaseConfigStore
from core.live_db.join_profile import JoinProfileError

PROFILE_CACHE = "_kb_join_profile"


def _summary(result, when):
    st.caption(_t("核验时间 {when} · 仅反映当时的数据，重新核验可更新统计。").format(when=when))
    st.dataframe([{
        _t("位置"): label, _t("记录数"): total, _t("空值数"): total - non_null,
        _t("非空去重数"): distinct, _t("非空重复行数"): non_null - distinct,
    } for label, total, non_null, distinct in (
        (_t("源字段"), result.source_rows, result.source_non_null, result.source_distinct),
        (_t("目标字段"), result.target_rows, result.target_non_null, result.target_distinct),
    )], use_container_width=True, hide_index=True)
    if not result.target_non_null:
        st.warning(_t("目标没有非空键，无法判断唯一性。"))
    elif result.target_duplicates:
        st.warning(_t("目标存在 {n} 条重复记录，可能放大统计结果。请确认是否还需要其他关联条件。")
                   .format(n=result.target_duplicates))
    else:
        st.success(_t("本次检查中，目标字段的非空值没有重复。"))
    if result.source_non_null:
        st.caption(_t("非空源记录匹配率 {rate}，匹配 {matched} 条，未匹配 {missing} 条。空值不计入分母。").format(
            rate=f"{result.matched_rows / result.source_non_null:.1%}",
            matched=result.matched_rows, missing=result.unmatched_rows,
        ))
    else:
        st.warning(_t("源字段没有非空记录，无法计算匹配率。"))
    if result.unmatched_rows or result.source_nulls:
        st.info(_t("使用 INNER JOIN 将丢失 {n} 条空键或未匹配的源记录。").format(
            n=result.source_nulls + result.unmatched_rows))


def render_profile(client, data, plan, previous):
    """更新结果后生成新的确认键，避免复用核验前的勾选。"""
    state = st.session_state
    if data.get("db_type") not in ("mysql", "sqlite") or not str(data.get("database_id")).startswith("livedb:"):
        st.caption(_t("本库未绑定支持核验的 MySQL 或 SQLite 连接，请自行核对目标键唯一性。"))
        return None
    store = DatabaseConfigStore()
    try:
        src = join_validation.source_for(data, store)
    except GraphConflict as exc:
        st.caption(_t(str(exc)))
        return None
    except Exception:
        st.warning(_t("无法核对已测试连接，请检查数据库配置。"))
        return None
    scope = _key(plan, src.revision, state.get("_graph_seen"))
    edges = plan.joins or (plan.revoke,)
    if len(edges) > 1:
        choices = {f"{i} · {e.from_table}.{e.from_column} = {e.to_table}.{e.to_column}": e
                   for i, e in enumerate(edges, 1)}
        edge = choices[st.selectbox(_t("本次核验的字段对"), list(choices), key=f"profile_edge_{scope}")]
    else:
        edge, = edges
    token = _key(scope, edge)
    st.text(_t("核验连接 · {name} · {dialect} · {database}").format(
        name=src.name, dialect=src.dialect, database=src.database))
    st.caption(_t("点击后仅读取这两列的聚合统计，可能扫描两张表。不显示业务值，不写入源库或图库。"))
    ready = True
    if src.legacy:
        st.text(_t("当前服务器 · {server}").format(server=src.server))
        ready = st.checkbox(_t("旧版知识库没有连接版本，我已确认上述连接仍指向原数据源"),
                            key=f"profile_legacy_{token}")
    saved = previous if previous and previous[0] == token and ready else None
    if st.button(_t("只读核验关联键"), key=f"check_join_{token}", disabled=not ready) and ready:
        state["_join_attempt"] = state.get("_join_attempt", 0) + 1
        saved = None
        try:
            with st.spinner(_t("正在核对目标键唯一性与源记录匹配率...")):
                report = join_validation.validate(client, store, plan, edge, src)
            saved = (token, datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"), report)
        except (GraphConflict, JoinProfileError) as exc:
            st.warning(_t(str(exc)))
        except Exception:
            st.warning(_t("核验未完成，请重新检查连接及表结构。"))
    if saved:
        state[PROFILE_CACHE] = saved
        _summary(saved[2], saved[1])
    return _key(token, saved)
