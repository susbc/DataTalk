"""独立数据库配置页面：命名连接的新增、测试与保存。"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict

import streamlit as st

from app.i18n import _t
from app.styles import render_page_header
from core.live_db import (
    CONFIG_DIALECTS,
    DatabaseConfigStore,
    connection_fingerprint,
    default_port,
    dialect_label,
    normalize_connection,
    test_connection,
)
from core.utils.log_sanitizer import mask_sensitive

_NEW = "new"
_SELECTED_KEY = "database_config_selected"
_LABELS_KEY = "database_config_labels"
_TESTED_KEY = "database_config_tested"
_VIEW_KEY = "database_config_view"
_PASSWORD_BINDING = "database_config_password_binding"
_PASSWORD_RESET = "database_config_password_reset"


def _start_new() -> None:
    st.session_state[_SELECTED_KEY] = _NEW
    st.session_state.pop(_TESTED_KEY, None)
    st.session_state.pop(_PASSWORD_BINDING, None)
    for key in list(st.session_state.keys()):
        if key.startswith("database_config_new_"):
            del st.session_state[key]


def _safe_error(exc: Exception) -> str:
    text = re.sub(r"://[^:@\s/]+:[^@\s/]+@", "://***:***@", str(exc))
    return mask_sensitive(text)


def _check_password_target(prefix: str) -> None:
    """提交回调在控件重新渲染前运行，可清除上一目标残留的输入。"""
    key = f"{prefix}_password"
    password = st.session_state.get(key, "")
    previous = st.session_state.pop(_PASSWORD_BINDING, None)
    if not password:
        return
    destination = tuple(
        st.session_state.get(f"{prefix}_{field}")
        for field in ("dialect", "host", "port", "user", "database", "schema")
    )
    digest = hashlib.sha256(password.encode()).digest()
    if previous and previous[0] == digest and previous[1] != destination:
        st.session_state[key] = ""
        st.session_state.pop(_TESTED_KEY, None)
        st.session_state[_PASSWORD_RESET] = True
    else:
        st.session_state[_PASSWORD_BINDING] = (digest, destination)


def _collect_form(record, prefix: str, dialect: str) -> Dict[str, Any]:
    return normalize_connection({
        "id": record.get("id") if record else None,
        "name": st.session_state.get(f"{prefix}_name", ""),
        "dialect": dialect,
        "host": st.session_state.get(f"{prefix}_host", ""),
        "port": st.session_state.get(f"{prefix}_port"),
        "user": st.session_state.get(f"{prefix}_user", ""),
        "password": st.session_state.get(f"{prefix}_password", ""),
        "database": st.session_state.get(f"{prefix}_database", ""),
        "schema": st.session_state.get(f"{prefix}_schema", ""),
    }, existing=record)


def _render_feedback() -> None:
    feedback = st.session_state.pop("database_config_flash", None)
    if feedback:
        level, message = feedback
        getattr(st, level)(message)


def render_database_settings(store: DatabaseConfigStore | None = None,
                             tester=test_connection) -> None:
    """渲染新增、编辑、测试和保存；只有保存后的测试状态供构建页使用。"""
    store = store or DatabaseConfigStore()
    with st.container():
        pending = st.session_state.pop("database_config_pending", None)
        if pending:
            st.session_state[_SELECTED_KEY] = pending
            st.session_state.pop(f"database_config_{pending}_password", None)
            st.session_state.pop(_PASSWORD_BINDING, None)
        _render_feedback()
        try:
            records = store.list()
        except Exception as exc:
            st.error(_t("读取数据库配置失败：{err}").format(err=_safe_error(exc)))
            return

        by_id = {row["id"]: row for row in records}
        options = [_NEW, *by_id.keys()]

        def option_label(value: str) -> str:
            if value == _NEW:
                return _t("＋ 新增数据库配置")
            row = by_id[value]
            status = _t("已测试") if store.is_tested(row) else _t("未测试")
            return f"{row['name']} · {dialect_label(row['dialect'])} · {status}"

        # 直接使用展示标签作为控件值，避免测试环境把 format_func 的标签
        # 与原始 ID 混用；内部仍通过映射取得不可变连接 ID。
        # 用户提交的是上次显示的标签，测试状态或名称变化后仍按原连接 ID 恢复。
        selected_value = pending or st.session_state.get(_SELECTED_KEY)
        selected_id = st.session_state.get(_LABELS_KEY, {}).get(selected_value, selected_value)
        if selected_id:
            st.session_state[_SELECTED_KEY] = option_label(selected_id if selected_id in options else _NEW)
        labels = {option_label(value): value for value in options}
        st.session_state[_LABELS_KEY] = labels
        selected_label = st.selectbox(
            _t("数据库配置"), options=list(labels), key=_SELECTED_KEY,
        )
        selected = labels[selected_label]
        st.button(_t("＋ 新增数据库"), key="database_config_add",
                  on_click=_start_new, use_container_width=True)
        record = by_id.get(selected)
        source = record or {}
        prefix = f"database_config_{selected}"
        version = store.revision(record) if record else None
        previous_id, previous_version = st.session_state.get(_VIEW_KEY, (None, None))
        stale = selected == previous_id and not pending and previous_version != version
        st.session_state[_VIEW_KEY] = (selected, version)
        if selected != previous_id or stale:
            st.session_state.pop(_TESTED_KEY, None)
            st.session_state.pop(_PASSWORD_BINDING, None)
        if stale:
            for key in list(st.session_state):
                if key.startswith(prefix + "_"):
                    del st.session_state[key]
            st.error(_t("其他窗口已更改此连接。已重新加载，请核对后再操作。"))
        dialect_options = {dialect_label(value): value for value in CONFIG_DIALECTS}
        selected_dialect = st.selectbox(
            _t("数据库类型"), options=list(dialect_options),
            index=list(dialect_options.values()).index(source.get("dialect", "mysql")),
            key=f"{prefix}_dialect",
        )
        dialect = dialect_options[selected_dialect]
        # 输入与测试/保存按钮组成同一表单：提交时 Streamlit 会批量发送
        # 当前值，避免用户未按 Enter 就点击按钮时后端仍读到旧值。
        form = st.form(f"{prefix}_form", clear_on_submit=False)
        form.text_input(
            _t("配置名称"), value=source.get("name", ""), key=f"{prefix}_name",
            placeholder=_t("例如：生产订单库"),
        )
        if dialect == "sqlite":
            form.text_input(
                _t("SQLite 文件路径"), value=source.get("database", ""),
                key=f"{prefix}_database",
            )
        else:
            col_host, col_port = form.columns([3, 1])
            with col_host:
                col_host.text_input(
                    _t("主机地址"), value=source.get("host", ""),
                    key=f"{prefix}_host", placeholder="127.0.0.1",
                )
            with col_port:
                col_port.number_input(
                    _t("端口"), min_value=1, max_value=65535,
                    value=int(source.get("port") or default_port(dialect)),
                    key=f"{prefix}_port",
                )
            form.text_input(
                _t("数据库名"), value=source.get("database", ""),
                key=f"{prefix}_database",
            )
            form.text_input(
                _t("Schema（可选）"), value=source.get("schema", ""),
                key=f"{prefix}_schema",
            )
            col_user, col_password = form.columns(2)
            with col_user:
                col_user.text_input(
                    _t("用户名"), value=source.get("user", ""),
                    key=f"{prefix}_user",
                )
            with col_password:
                col_password.text_input(
                    _t("密码"), type="password", value="", key=f"{prefix}_password",
                    placeholder=_t("连接参数不变时，留空沿用已保存密码") if record else "",
                )

        if record:
            status = _t("连接测试已通过") if store.is_tested(record) else _t(
                "尚未测试通过，或连接参数已变更"
            )
            form.caption(status)

        col_test, col_save = form.columns(2)
        with col_test:
            test_clicked = col_test.form_submit_button(
                _t("测试连接"), use_container_width=True,
                on_click=_check_password_target, args=(prefix,),
            )
        with col_save:
            save_clicked = col_save.form_submit_button(
                _t("保存配置"), type="primary", use_container_width=True,
                on_click=_check_password_target, args=(prefix,),
            )

        if st.session_state.pop(_PASSWORD_RESET, False):
            st.warning(_t("连接参数已更改。已清空上次输入的密码，请核对目标并重新输入。"))
            return
        if stale or pending:
            return
        if test_clicked:
            st.session_state.pop(_TESTED_KEY, None)
            refresh_status = False
            try:
                candidate = _collect_form(record, prefix, dialect)
                fingerprint = connection_fingerprint(candidate)
                saved_target = record and connection_fingerprint(record) == fingerprint
                with st.spinner(_t("正在测试数据库连接...")):
                    try:
                        tester(candidate)
                    except Exception:
                        if saved_target:
                            refresh_status = store.invalidate_test(record)
                        raise
                # 已保存且未修改的配置立即记录测试状态；编辑中的配置须先保存。
                if saved_target:
                    store.mark_tested(record["id"], expected_fingerprint=fingerprint, previous=record)
                    refresh_status = not store.is_tested(record)
                    feedback = ("success", _t("连接测试通过，可用于构建知识图谱"))
                else:
                    if connection_fingerprint(candidate) != fingerprint:
                        raise ValueError(_t("其他窗口已更改此连接。已重新加载，请核对后再操作。"))
                    st.session_state[_TESTED_KEY] = {"id": selected, "fingerprint": fingerprint}
                    feedback = ("success", _t("连接测试通过，请保存配置后用于知识图谱构建"))
            except Exception as exc:
                feedback = ("error", _t("连接测试失败：{err}").format(err=_safe_error(exc)))
            st.session_state["database_config_flash"] = feedback
            if refresh_status:
                st.rerun()
            _render_feedback()

        if save_clicked:
            try:
                candidate = _collect_form(record, prefix, dialect)
                fingerprint = connection_fingerprint(candidate)
                tested = st.session_state.get(_TESTED_KEY) == {"id": selected, "fingerprint": fingerprint}
                if selected == _NEW:
                    candidate.pop("id", None)
                saved = store.save(
                    candidate, tested=tested, expected_revision=version,
                    expected_fingerprint=fingerprint if tested else None,
                )
                st.session_state[_TESTED_KEY] = {}
                st.session_state["database_config_pending"] = saved["id"]
                st.session_state["database_config_flash"] = (
                    "success",
                    _t("配置已保存，可在活体数据库构建中选择") if store.is_tested(saved)
                    else _t("配置已保存，请先通过连接测试"),
                )
                st.rerun()
            except Exception as exc:
                st.error(_t("保存数据库配置失败：{err}").format(err=_safe_error(exc)))


def show_database_settings(store: DatabaseConfigStore | None = None,
                           tester=test_connection) -> None:
    """功能导航对应的独立页面；表单逻辑复用 render_database_settings。"""
    render_page_header(_t("数据库配置管理"), _t("系统设置"))
    st.caption(_t(
        "管理知识图谱构建所需的数据库连接；仅保存且测试通过的连接会出现在活体数据库构建页。"
    ))
    render_database_settings(store=store, tester=tester)
