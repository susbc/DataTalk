"""会话状态初始化。"""
import uuid

import streamlit as st

from app.user_prefs import apply_prefs_to_session


def init_session_state() -> None:
    # 界面偏好（语言 / 夜间模式）：本地持久化 → session_state
    apply_prefs_to_session(st)

    if 'initialized' not in st.session_state:
        st.session_state.initialized = False

    if 'session_id' not in st.session_state:
        st.session_state.session_id = str(uuid.uuid4())

    if 'app_context' not in st.session_state:
        st.session_state.app_context = None

    # 对话工作台
    if 'current_conversation_id' not in st.session_state:
        st.session_state.current_conversation_id = None

    if 'chat_exec_results' not in st.session_state:
        st.session_state.chat_exec_results = {}

    # 遗留：旧版 Tab 页的历史状态（保留兼容，新界面不再写入）
    if 'history' not in st.session_state:
        st.session_state.history = []

    if 'last_sql' not in st.session_state:
        st.session_state.last_sql = None

    if 'last_result' not in st.session_state:
        st.session_state.last_result = None
