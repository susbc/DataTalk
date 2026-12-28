"""侧边栏（对话工作台版 · Kimi 网页版布局）。

结构（对齐 Kimi Code 网页版）：
- 顶部吸顶区（滚动不丢失）：初始化系统 + 新建会话（主操作）
- 品牌 Logo、新版提示横幅
- 会话搜索 + 按时间分组的会话列表（悬浮菜单内两步确认删除）
- 赞助与合作二维码入口
- 底部左下角用户块：点击弹出菜单（类似 Kimi Code）——
  系统状态 / 功能导航（知识库管理 / 知识图谱构建 / 执行历史 / 系统信息）/ 关于
"""
import base64
import html
import io
import re
import time
from functools import lru_cache
from pathlib import Path

import streamlit as st

from app.bootstrap import initialize_system
from app.database_catalog import ConversationTarget, DatabaseCatalog
from app.i18n import SUPPORTED_LANGS, _t, current_lang, set_lang
from app.state import cancel_connection_check, prune_chat_results, request_connection_check
from app.user_prefs import save_prefs
from config import APP_VERSION, NEO4J_ENABLED
from core.update_checker import get_cached_update, start_update_checker

project_root = Path(__file__).resolve().parent.parent
# 侧栏默认展示无文字的轨道标志；点击放大后展示带「溯算编程」文字的徽标
LOGO_PATH = project_root / "assets" / "logo_mark.png"
LOGO_ZOOM_PATH = project_root / "assets" / "logo_badge.png"
QR_ASSET_DIR = project_root / "assets" / "qr"

NAV_ITEMS = [
    "SQL 对话", "知识库管理", "知识图谱构建", "数据库配置管理", "执行历史", "系统信息",
]
DEFAULT_NAV = "SQL 对话"

_ONE_DAY = 86400


def group_conversations(conversations: list) -> list:
    """按更新时间分组：今天 / 最近 7 天 / 更早（键保持中文，展示时翻译）。"""
    groups = [("今天", []), ("最近 7 天", []), ("更早", [])]
    now = time.time()
    for conv in conversations:
        age = now - float(conv.get("updated_at") or 0)
        if age < _ONE_DAY:
            groups[0][1].append(conv)
        elif age < 7 * _ONE_DAY:
            groups[1][1].append(conv)
        else:
            groups[2][1].append(conv)
    return [(label, items) for label, items in groups if items]


def _render_update_banner() -> None:
    """新版提示横幅（自动更新）。"""
    update = get_cached_update()
    if update is None:
        return
    latest = update["latest_version"]
    if st.session_state.get("update_dismissed") == latest:
        return
    st.info(_t("发现新版本 v{latest}（当前 v{APP_VERSION}）").format(
        latest=latest, APP_VERSION=APP_VERSION))
    st.link_button(_t("下载更新"), update["url"])
    if st.button(_t("关闭"), key="dismiss_update"):
        st.session_state["update_dismissed"] = latest
        st.rerun()


def _render_init_button() -> None:
    """吸顶区：初始化 / 重新初始化系统（与「新建会话」一起冻结在顶部）。"""
    initialized = bool(st.session_state.get("initialized")
                        and st.session_state.get("app_context"))
    if initialized:
        if st.button(_t("重新初始化系统"), key="reinit_top", type="secondary",
                     use_container_width=True):
            cancel_connection_check()
            if st.session_state.get("app_context"):
                st.session_state.app_context.reset()
            st.session_state.pop("chat_exec_results", None)
            for key in ["initialized", "app_context", "_live_checks", "_opened_live_chat",
                        "_check_connection_cid"]:
                if key in st.session_state:
                    del st.session_state[key]
            st.success(_t("系统状态已重置，正在重新初始化..."))
            st.rerun()
    else:
        if st.button(_t("初始化系统"), key="init_top", type="secondary",
                     use_container_width=True):
            with st.spinner(_t("正在初始化系统...")):
                init_result = initialize_system()
            if init_result:
                st.rerun()
            else:
                st.error(
                    st.session_state.get("initialization_error")
                    or _t("初始化失败，请检查配置")
                )


def _render_conversation_list(search: str, catalog: DatabaseCatalog | None = None) -> None:
    """按时间分组的会话列表；删除确认留在悬浮菜单，不插入列表。"""
    ctx = st.session_state.get("app_context")
    store = getattr(ctx, "conversation_store", None) if ctx else None
    if store is None:
        st.caption(_t("会话存储不可用"))
        return

    conversations = store.list_conversations(
        limit=200, search=search or None
    )
    if not conversations:
        st.caption(_t("暂无会话，点击上方「新建会话」开始"))
        return

    catalog = catalog or DatabaseCatalog(ctx)
    current_id = st.session_state.get("current_conversation_id")
    for label, items in group_conversations(conversations):
        st.markdown(f'<div class="dt-conv-group">{_t(label)}</div>',
                    unsafe_allow_html=True)
        for conv in items:
            _render_conversation_row(store, conv, conv["id"] == current_id, catalog.conversation_target(conv))


def _close_conversation_menus() -> None:
    """关闭全部会话浮层，确保同时最多只有一个操作菜单。"""
    for key in list(st.session_state.keys()):
        if key.startswith(("confirm_del_", "menu_open_")):
            del st.session_state[key]


def _select_conversation(cid: str) -> None:
    """按钮回调：切换会话后由 Streamlit 自然完成一次刷新。"""
    st.session_state.current_conversation_id = cid
    st.session_state.active_nav = DEFAULT_NAV
    request_connection_check(cid)
    _close_conversation_menus()


def _toggle_conversation_menu(cid: str) -> None:
    """切换轻量浮层；再次点击圆点即可关闭。"""
    menu_key = f"menu_open_{cid}"
    was_open = bool(st.session_state.get(menu_key))
    _close_conversation_menus()
    if not was_open:
        st.session_state[menu_key] = True


def _request_delete(cid: str) -> None:
    """进入同一浮层内的确认态。"""
    _close_conversation_menus()
    st.session_state[f"menu_open_{cid}"] = True
    st.session_state[f"confirm_del_{cid}"] = True


def _delete_conversation(store, cid: str, confirm_key: str) -> None:
    """删除会话并清理相关 UI 状态；存储层负责实际持久化。"""
    store.delete_conversation(cid)
    prune_chat_results(store)
    if st.session_state.get("current_conversation_id") == cid:
        st.session_state.current_conversation_id = None
    st.session_state.pop(confirm_key, None)
    st.session_state.pop(f"menu_open_{cid}", None)


def _target_caption(target: ConversationTarget) -> tuple[str, str]:
    """第二行保留类型和状态，按钮的悬停提示可查看被截断的全名。"""
    kind = {"graph": _t("知识库"), "live": _t("活体数据库"), "unbound": _t("未绑定数据库")}[target.kind]
    name = " ".join(target.name.splitlines()).strip()
    if not name and target.kind != "unbound":
        name = _t("名称未知")
    status = _t(target.status) if target.status else ""
    details = " · ".join(part for part in (kind, name, status) if part)
    if target.checked_at:
        details += " · " + _t("上次检测 {time}").format(time=target.checked_at)
    parts = [f'<span class="dt-target-kind">{html.escape(kind)}</span>']
    if name:
        parts.append(f'<span class="dt-target-name">{html.escape(name)}</span>')
    if status:
        level = {"已失效": "invalid", "连接失败": "invalid", "连接正常": "ok",
                 "未检测": "unchecked"}.get(target.status, "pending")
        parts.append(f'<span class="dt-target-status {level}">{html.escape(status)}</span>')
    caption = f'<div class="dt-conv-target {target.kind}">{"".join(parts)}</div>'
    # Streamlit 的 help 支持 Markdown，连接的显示名只应作为纯文本。
    return caption, re.sub(r"([\\`*_[\]<>!~$|])", r"\\\1", details)


def _render_conversation_row(store, conv, is_current: bool, target: ConversationTarget) -> None:
    """统一的会话卡片：标题切换会话，普通圆点按钮打开独立浮层。"""
    cid = conv["id"]
    title = (conv.get("title") or "新会话").strip() or "新会话"
    confirm_key = f"confirm_del_{cid}"
    confirming = bool(st.session_state.get(confirm_key))
    menu_open = confirming or bool(st.session_state.get(f"menu_open_{cid}"))
    row_classes = ["dt-conv-row"]
    if is_current:
        row_classes.append("is-active")
    if menu_open:
        row_classes.append("is-menu-open")

    # 标记只负责定位紧随其后的原生分栏，不额外占据列表高度。
    st.markdown(f'<div class="{" ".join(row_classes)}"></div>', unsafe_allow_html=True)
    c_title, c_actions = st.columns([6, 1])
    with c_title:
        caption, details = _target_caption(target)
        st.button(title, key=f"conv_{cid}", use_container_width=True, help=details,
                  on_click=_select_conversation, args=(cid,))
        st.markdown(caption, unsafe_allow_html=True)

    with c_actions:
        # 普通按钮 + 绝对定位容器，避免原生 expander 的描边和底板样式。
        st.markdown('<div class="dt-conv-overflow"></div>', unsafe_allow_html=True)
        st.button("⋯", key=f"menu_{cid}", on_click=_toggle_conversation_menu,
                  args=(cid,))
        if menu_open:
            with st.container():
                st.markdown('<div class="dt-conv-popover"></div>',
                            unsafe_allow_html=True)
                if confirming:
                    st.markdown(
                        f'<div class="dt-conv-confirm-title">{_t("删除该会话")}</div>'
                        f'<div class="dt-conv-confirm-copy">'
                        f'{_t("删除「{title}」？").format(title=html.escape(title))}'
                        f'<br>{_t("此操作不可撤销")}</div>',
                        unsafe_allow_html=True,
                    )
                    st.markdown('<div class="dt-conv-confirm-action"></div>',
                                unsafe_allow_html=True)
                    st.button(_t("确认删除"), key=f"ok_del_{cid}",
                              use_container_width=True, on_click=_delete_conversation,
                              args=(store, cid, confirm_key))
                    st.markdown('<div class="dt-conv-cancel-action"></div>',
                                unsafe_allow_html=True)
                    st.button(_t("取消"), key=f"cancel_del_{cid}",
                              use_container_width=True,
                              on_click=_close_conversation_menus)
                else:
                    st.markdown('<div class="dt-conv-delete-action"></div>',
                                unsafe_allow_html=True)
                    st.button(_t("删除会话"), key=f"ask_del_{cid}",
                              use_container_width=True, on_click=_request_delete,
                              args=(cid,))


def _render_system_status() -> None:
    """在菜单内显示系统就绪状态。"""
    ctx = st.session_state.get("app_context")
    ready = False
    label = "系统未初始化"
    if st.session_state.get("initialized") and ctx:
        db_ok = bool(ctx.db_client and ctx.db_client.engine)
        neo4j_ok = bool(NEO4J_ENABLED and ctx.neo4j_client and ctx.neo4j_client.driver)
        llm_ok = bool(getattr(ctx, "llm", None))
        ready = db_ok and llm_ok and (neo4j_ok or not NEO4J_ENABLED)
        label = "系统就绪" if ready else "存在未就绪组件"

    st.markdown(
        f'<div class="dt-menu-status{" is-ready" if ready else ""}" role="status">'
        f'{_t(label)}</div>',
        unsafe_allow_html=True,
    )


def _render_user_menu() -> None:
    """渲染底部用户菜单。"""
    active = st.session_state.get("active_nav", DEFAULT_NAV)

    # 系统状态
    _render_system_status()

    # 功能导航
    st.markdown(f'<div class="dt-menu-heading" role="heading" aria-level="2">{_t("功能导航")}</div>',
                unsafe_allow_html=True)
    for item in NAV_ITEMS:
        if st.button(_t(item), key=f"nav_{item}", use_container_width=True,
                     type="primary" if item == active else "secondary"):
            st.session_state.active_nav = item
            st.session_state.user_menu_open = False
            st.rerun()

    # 偏好设置（夜间模式 / 语言切换，持久化到 .datatalk_prefs.json）
    st.markdown(f'<div class="dt-menu-heading" role="heading" aria-level="2">{_t("偏好设置")}</div>',
                unsafe_allow_html=True)
    lang_options = list(SUPPORTED_LANGS.values())
    lang_idx = lang_options.index(SUPPORTED_LANGS[current_lang()])
    chosen_lang = st.selectbox(
        _t("语言 / Language"), options=lang_options, index=lang_idx,
        key="pref_lang",
    )
    lang_code = next(
        code for code, name in SUPPORTED_LANGS.items() if name == chosen_lang
    )
    if lang_code != current_lang():
        set_lang(lang_code)
        save_prefs(lang=lang_code)
        st.rerun()
    dark = st.checkbox(
        _t("夜间模式"),
        value=bool(st.session_state.get("theme_dark")),
        key="pref_dark",
    )
    if dark != bool(st.session_state.get("theme_dark")):
        st.session_state.theme_dark = dark
        save_prefs(dark=dark)
        st.rerun()

    # 关于
    with st.expander(_t("关于我们")):
        st.markdown(f"""
**数语 DataTalk v{APP_VERSION}**

{_t("数语 · AI 数据智能助手")}

{_t("出品 · 溯算编程")}

{_t("© 2026 溯算编程")}
""")


@lru_cache(maxsize=4)
def _qr_data_uri(filename: str) -> str:
    encoded = base64.b64encode((QR_ASSET_DIR / filename).read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _render_qr_links() -> None:
    """用 HTML Popover 显示二维码，兼容项目固定的 Streamlit 1.29。"""
    sections = (
        ("sponsor", "赞助", (
            ("wechat-payment.jpg", "微信收款码", "用微信扫一扫赞助"),
            ("alipay-payment.jpg", "支付宝收款码", "用支付宝扫一扫赞助"),
        )),
        ("contact", "合作", (
            ("wechat-contact.jpg", "作者微信二维码", "用微信扫一扫添加作者"),
            ("qq-group.jpg", "QQ群二维码", "用 QQ 扫一扫加入群聊"),
        )),
    )
    buttons = []
    popovers = []
    close_label = html.escape(_t("关闭弹窗"))
    for section, label, codes in sections:
        popover_id = f"dt-qr-{section}"
        title = html.escape(_t(label))
        buttons.append(f'<button type="button" popovertarget="{popover_id}">{title}</button>')

        cards = []
        for filename, name, instruction in codes:
            image_class = ' class="dt-qr-qq"' if filename == "qq-group.jpg" else ""
            caption = html.escape(_t(name))
            cards.append(
                '<figure class="dt-qr-card">'
                f'<div class="dt-qr-image"><img{image_class} src="{_qr_data_uri(filename)}" '
                f'alt="{caption}" loading="lazy"></div>'
                f'<figcaption><strong>{caption}</strong>'
                f'<small>{html.escape(_t(instruction))}</small></figcaption></figure>'
            )
        popovers.append(
            f'<section class="dt-qr-popover" id="{popover_id}" popover="auto" '
            f'role="dialog" aria-labelledby="{popover_id}-title">'
            '<header class="dt-qr-header">'
            f'<h2 id="{popover_id}-title">{title}</h2>'
            f'<button type="button" popovertarget="{popover_id}" popovertargetaction="hide" '
            f'aria-label="{close_label}">×</button></header>'
            f'<div class="dt-qr-grid">{"".join(cards)}</div></section>'
        )
    st.markdown(
        f'<div class="dt-qr-links">{"".join(buttons)}</div>{"".join(popovers)}',
        unsafe_allow_html=True,
    )


def _render_user_block() -> None:
    """左下角用户块（整块可点击）：点击展开/收起弹窗菜单。"""
    menu_open = bool(st.session_state.get("user_menu_open"))

    # 弹窗菜单渲染在用户块上方（独立滚动，不顶走用户按钮）
    if menu_open:
        with st.container():
            st.markdown('<div class="dt-menu-wrap"></div>',
                        unsafe_allow_html=True)
            _render_user_menu()

    label = (f"数语 DataTalk · v{APP_VERSION} ▴" if menu_open
             else f"数语 DataTalk · v{APP_VERSION} ▾")
    # 标记 div：样式表据此把紧随其后的按钮渲染成用户卡片
    st.markdown('<div class="dt-user-btn"></div>', unsafe_allow_html=True)
    if st.button(label, key="user_menu_toggle", use_container_width=True):
        st.session_state.user_menu_open = not menu_open
        st.rerun()


def _on_new_conversation() -> None:
    """「新建会话」点击处理：当次运行内原子创建（不延迟到下一轮渲染），
    并做 600ms 防抖——连点/网络重发只建一个。

    未初始化时回退为延迟标志，由对话页初始化后接管。
    """
    now = time.time()
    if now - float(st.session_state.get("_last_new_conv_ts") or 0) < 0.6:
        return
    st.session_state["_last_new_conv_ts"] = now

    ctx = st.session_state.get("app_context")
    store = getattr(ctx, "conversation_store", None) if ctx else None
    if store is not None:
        st.session_state.current_conversation_id = store.create_conversation()
        prune_chat_results(store)
    else:
        st.session_state.pending_new_conversation = True
    st.session_state.active_nav = DEFAULT_NAV
    st.rerun()


@lru_cache(maxsize=1)
def _brand_logo_data_uri() -> str:
    """把轨道标志缩到 96px 并以 data URI 内联（侧栏头部小图，避免额外请求）。"""
    from PIL import Image

    im = Image.open(LOGO_PATH).convert("RGBA")
    im.thumbnail((96, 96), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _render_logo() -> None:
    """品牌区：小 logo + 数语 DataTalk 文字标（横向一排，不再占大方块）；
    仅小 logo 可点击（透明热区只覆盖图标，文字标不响应），
    点击弹出带「溯算编程」文字的大图徽标浮层。"""
    st.markdown(
        '<div class="dt-brand">'
        f'<img class="dt-brand-logo" src="{_brand_logo_data_uri()}" alt="logo"/>'
        '<div class="dt-brand-text">'
        '<div class="dt-brand-zh">数语</div>'
        '<div class="dt-brand-en">DataTalk</div>'
        '</div>'
        '</div>',
        unsafe_allow_html=True,
    )
    # 标记 div：样式表把紧随其后的透明按钮盖到品牌区上
    st.markdown('<div class="dt-logo-btn"></div>', unsafe_allow_html=True)
    if st.button("", key="logo_zoom_toggle"):
        st.session_state.logo_zoom_open = not bool(st.session_state.get("logo_zoom_open"))
        st.rerun()
    if st.session_state.get("logo_zoom_open"):
        with st.container():
            st.markdown('<div class="dt-logo-zoom"></div>', unsafe_allow_html=True)
            # 遮罩按钮：点击任意处（含大图）关闭浮层
            if st.button("", key="logo_zoom_close"):
                st.session_state.logo_zoom_open = False
                st.rerun()
            st.image(str(LOGO_ZOOM_PATH), width=420)


def render_sidebar(catalog: DatabaseCatalog | None = None) -> str:
    """渲染侧边栏（三段式：顶部冻结 / 中部滚动 / 底部冻结），返回选中的导航项。"""
    start_update_checker()
    with st.sidebar:
        # ── 顶部冻结区 ──
        with st.container():
            st.markdown('<div class="sb-zone-top"></div>', unsafe_allow_html=True)
            if LOGO_PATH.exists():
                _render_logo()

            _render_update_banner()

            # 初始化系统 + 新建会话（冻结在顶部）
            _render_init_button()
            if st.button(_t("＋ 新建会话"), type="primary",
                         use_container_width=True):
                _on_new_conversation()

            search = st.text_input(
                _t("搜索会话"), placeholder=_t("🔍  搜索会话"), key="conv_search",
                label_visibility="collapsed",
            )

        # ── 中部滚动区 ──
        with st.container():
            st.markdown('<div class="sb-zone-mid"></div>', unsafe_allow_html=True)
            _render_conversation_list(search, catalog)

        # ── 底部冻结区 ──
        with st.container():
            st.markdown('<div class="sb-zone-bot"></div>', unsafe_allow_html=True)
            _render_qr_links()
            _render_user_block()

    return st.session_state.get("active_nav", DEFAULT_NAV)
