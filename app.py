"""
数语 DataTalk - Streamlit 主入口
对话式 SQL 智能工作台（多轮对话 + 长短期记忆）
"""
# ruff: noqa: E402
import sys
from pathlib import Path

import streamlit as st

# 添加项目根目录到路径
project_root = Path(__file__).resolve().parent
sys.path.insert(0, str(project_root))

# 品牌资源
LOGO_ICON_PATH = project_root / "assets" / "logo_icon.png"

from loguru import logger

from app.i18n import _t
from app.ui_icons import inject_icon_styles
from config import APP_VERSION, LOG_FILE, LOG_LEVEL
from core.utils.log_sanitizer import make_safe_streamlit_sink, safe_log_format


# 配置日志（级别与路径由 LOG_LEVEL / LOG_FILE 控制）
logger.remove()
logger.add(
    make_safe_streamlit_sink(st.write),
    level=LOG_LEVEL,
    format=safe_log_format,
)
logger.add(
    LOG_FILE,
    level=LOG_LEVEL,
    rotation="1 day",
    format=safe_log_format,
)

# ==================== 页面配置 ====================
st.set_page_config(
    page_title="数语 · AI 数据智能助手",
    page_icon=str(LOGO_ICON_PATH),
    layout="wide",
    initial_sidebar_state="expanded",
    menu_items={
        'Get Help': 'https://github.com/susbc/DataTalk',
        'Report a bug': 'https://github.com/susbc/DataTalk/issues',
        'About': '# 数语 DataTalk\n数语 · AI 数据智能助手 · 基于本地知识库的 SQL 智能生成系统\n\n核心技术：BM25+FAISS 检索 + LangChain + SQLFluff'
    }
)

# 图标组件基础样式（幂等）
inject_icon_styles()

# ==================== 会话状态初始化（须先于全局样式，确保夜间模式偏好已就绪） ====================
from app.state import init_session_state, prepare_database_catalog

init_session_state()

# ==================== 全局样式 ====================
from app.styles import inject_global_styles

inject_global_styles()

# ==================== 侧边栏（含功能导航） ====================
from app.sidebar import render_sidebar
from app.graph_updates import follow_graph_updates, show_index_warning

follow_graph_updates(st.session_state.get("app_context"))
catalog = prepare_database_catalog(st.session_state.get("app_context"))
nav = render_sidebar(catalog)

# ==================== 页面路由 ====================
if nav == "SQL 对话":
    from app.pages.chat import show_chat
    show_index_warning()
    show_chat(catalog)
elif nav == "知识库管理":
    from app.pages.knowledge_management import show_knowledge_management
    show_knowledge_management()
elif nav == "知识图谱构建":
    from app.pages.kg_builder import show_kg_builder
    show_kg_builder()
elif nav == "数据库配置管理":
    from app.pages.database_settings import show_database_settings
    show_database_settings()
elif nav == "执行历史":
    from app.pages.history import show_history
    show_history()
elif nav == "系统信息":
    from app.pages.system_info import show_system_info
    show_system_info()

if nav != "SQL 对话":
    st.markdown(
        '<div class="dt-footer">'
        + _t("数语 DataTalk v{version} ｜ 基于本地知识库的 SQL 智能生成系统 ｜ © 2026 溯算编程"
             ).format(version=APP_VERSION)
        + "</div>",
        unsafe_allow_html=True,
    )
