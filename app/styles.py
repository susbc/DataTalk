"""数语 DataTalk 工作台全局样式（对话式 SQL 工作台）。

视觉基准：暖白纸面 + 朱红主操作色（新建会话/发送/执行），
对话流卡片化、直角细边框，克制无渐变光效。

结构：
1. 设计变量（:root）
2. 全局底色
3. 按钮基线（primary=朱红主操作 / secondary=描边）
4. 侧边栏三段式（顶部冻结 / 中部滚动 / 底部冻结）+ 用户菜单浮层
5. 侧栏控件（会话行 / 用户卡片 / 分组标签）
6. 页头 dt-header（全部页面统一入口 render_page_header）
7. 对话流（气泡 / 助手卡片 / SQL 卡 / 结果卡 / 欢迎卡）
8. 通用控件收敛（代码块 / 表格 / 上传器 / 输入框 / 提示）
"""
import streamlit as st

WORKBENCH_CSS = """
<style>
    :root {
        --dt-accent: #E0492F;
        --dt-accent-dark: #C23A24;
        --dt-ink: #20242B;
        --dt-muted: #6B7280;
        --dt-line: #E7E4DD;
        --dt-paper: #FBFAF7;
        --dt-panel: #F4F2EC;
        --dt-ok: #2E7D32;
        --dt-bad: #B91C1C;
        --dt-card: #FFFFFF;
    }

    /* ---------- 全局底色 ---------- */
    .stApp, [data-testid="stAppViewContainer"] {
        background-color: var(--dt-paper);
    }
    [data-testid="stSidebar"] {
        background-color: var(--dt-card);
        border-right: 1px solid var(--dt-line);
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlock"] {
        gap: 0.4rem;
    }

    /* ---------- 按钮基线 ---------- */
    .stButton > button {
        transition: all .15s ease;
        border-radius: 8px;
    }
    .stButton > button[kind="primary"] {
        background-color: var(--dt-accent);
        border-color: var(--dt-accent);
        color: #FFFFFF;
        font-weight: 600;
    }
    .stButton > button[kind="primary"]:hover {
        background-color: var(--dt-accent-dark);
        border-color: var(--dt-accent-dark);
        color: #FFFFFF;
    }
    .stButton > button[kind="secondary"] {
        border-color: var(--dt-line);
        color: var(--dt-ink);
    }
    .stButton > button:hover {
        border-color: var(--dt-accent);
        color: var(--dt-accent);
    }

    /* ---------- 侧边栏三段式：顶部冻结 / 中部滚动 / 底部冻结 ---------- */
    [data-testid="stSidebar"] > [data-testid="stSidebarContent"] {
        height: 100vh; display: flex; flex-direction: column;
    }
    /* Streamlit 默认 padding 为 96px 24px（上下各 96px），导致商标离顶、
       用户块离底各空出一大截；收紧后顶部商标贴顶、底部用户块贴底 */
    [data-testid="stSidebarUserContent"] {
        flex: 1; min-height: 0; display: flex; flex-direction: column; overflow: hidden;
        padding-top: 4px;
        padding-bottom: 4px;
    }
    [data-testid="stSidebarUserContent"] > div {
        flex: 1; min-height: 0; display: flex; flex-direction: column;
    }
    [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlockBorderWrapper"] {
        flex: 1; min-height: 0; display: flex; flex-direction: column;
    }
    [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlockBorderWrapper"] > div {
        flex: 1; min-height: 0; display: flex; flex-direction: column;
    }
    /* 关键：分区所在的 stVerticalBlock 也必须约束，否则被内容撑爆 */
    [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlockBorderWrapper"] > div > [data-testid="stVerticalBlock"] {
        flex: 1; min-height: 0; display: flex; flex-direction: column;
    }
    /* 三个分区容器：中部吃满剩余空间并滚动，顶部/底部自然高度冻结 */
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-mid) {
        flex: 1; min-height: 0; overflow-y: auto;
    }
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-top),
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) {
        flex: none;
    }
    /* 冻结区白底遮罩，避免滚动内容透出 */
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-top) {
        background: var(--dt-card); padding-bottom: 4px;
        border-bottom: 1px solid var(--dt-line);
    }
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) {
        background: var(--dt-card); padding-top: 2px;
        border-top: 1px solid var(--dt-line);
    }
    /* 底部分区：用户菜单为悬浮浮层（不占布局、覆盖在会话列表上方），用户按钮钉底 */
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) > div {
        min-height: 0; display: flex; flex-direction: column;
    }
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) > div > [data-testid="stVerticalBlock"] {
        position: relative; display: flex; flex-direction: column;
    }
    /* 浮层卡片：白底圆角阴影，悬浮在用户块上方；弹出时覆盖侧栏内容（含顶部冻结区），
       高度优先吃满用户块以上空间，超出内部滚动 */
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap) {
        position: absolute;
        bottom: 58px; left: 4px; right: 4px;
        z-index: 1001;
        margin: 0;
        background: var(--dt-card);
        border: 1px solid var(--dt-line);
        border-radius: 12px;
        box-shadow: 0 -4px 24px rgba(32,36,43,.10), 0 8px 28px rgba(32,36,43,.16);
        max-height: calc(100vh - 130px);
        overflow-y: auto;
        padding: 8px 10px;
    }
    /* 浮层内导航按钮：整行 hover 高亮 */
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap) .stButton > button {
        border-radius: 8px;
        text-align: left;
        padding: 4px 10px;
        min-height: 0;
        font-size: .88rem;
    }
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap) .stButton > button:hover {
        background: var(--dt-panel);
        border-color: transparent !important;
        color: var(--dt-ink) !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="element-container"]:has(.dt-user-btn),
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="element-container"]:has(.dt-user-btn) + [data-testid="element-container"] {
        flex: none;
    }

    /* ---------- 品牌区（小 logo + 数语 DataTalk 文字标） ---------- */
    .dt-brand {
        display: flex; align-items: center; gap: 10px;
        padding: 6px 2px 10px;
    }
    .dt-brand-logo { width: 40px; height: 40px; }
    .dt-brand-zh {
        font-size: 1.15rem; font-weight: 700;
        color: var(--dt-ink); line-height: 1.15;
    }
    .dt-brand-en {
        font-size: .76rem; color: var(--dt-muted);
        letter-spacing: .04em; line-height: 1.2;
    }

    /* ---------- 商标点击放大 ---------- */
    /* Streamlit 原生全屏按钮（悬停才出现、挂在图片右上角外侧）在侧栏里几乎点不到，
       改为只覆盖小 logo（40px，品牌区内 padding-left 2px）的透明热区：
       用负边距把紧随其后的透明按钮容器拉回与品牌区同高，
       宽度收窄到 44px，仅点图标放大，文字标区域不响应 */
    .dt-logo-btn {
        display: none;
    }
    [data-testid="element-container"]:has(.dt-logo-btn) + [data-testid="element-container"] {
        /* 覆盖层是品牌区的下一个兄弟容器（不是子级），无法用 absolute 对齐父级，
           用负边距把它拉回与品牌区（实测高 56px）同高同起点，宽度只留图标热区 */
        width: 44px; height: 56px;
        margin-top: -52.8px;
        position: relative; z-index: 6;
    }
    /* Streamlit 会给 .stButton 写内联 width（实测 287px），样式表压不过，必须 !important */
    [data-testid="element-container"]:has(.dt-logo-btn) + [data-testid="element-container"] .stButton {
        height: 100%; width: 44px !important;
    }
    [data-testid="element-container"]:has(.dt-logo-btn) + [data-testid="element-container"] .stButton > button {
        width: 100%; height: 100%; padding: 0; min-width: 0 !important;
        background: transparent; border: none; border-radius: 8px;
        color: transparent; cursor: zoom-in;
    }
    [data-testid="element-container"]:has(.dt-logo-btn) + [data-testid="element-container"] .stButton > button:hover {
        background: rgba(32,36,43,.05); border: none; color: transparent;
    }
    /* 放大浮层：暗色遮罩按钮（点击任意处关闭）+ 居中白色大图卡片 */
    [data-testid="element-container"]:has(.dt-logo-zoom) + [data-testid="element-container"] {
        position: fixed; top: 0; left: 0; width: 100vw; height: 100vh; z-index: 1002;
    }
    [data-testid="element-container"]:has(.dt-logo-zoom) + [data-testid="element-container"] .stButton { height: 100%; }
    [data-testid="element-container"]:has(.dt-logo-zoom) + [data-testid="element-container"] .stButton > button {
        position: absolute; inset: 0; width: 100%; height: 100%; padding: 0;
        background: rgba(20,20,25,.55); border: none; border-radius: 0;
        color: transparent; cursor: zoom-out;
    }
    [data-testid="element-container"]:has(.dt-logo-zoom) + [data-testid="element-container"] + [data-testid="element-container"] {
        position: fixed; top: 50vh; left: 50vw; transform: translate(-50%,-50%);
        z-index: 1003; pointer-events: none;
    }

    /* ---------- 侧栏控件基线 ---------- */
    /* 侧栏普通按钮：透明无边框整行（会话条目 / 菜单导航共用） */
    [data-testid="stSidebar"] .stButton > button {
        text-align: left;
        border: none;
        background: transparent;
        padding: 6px 10px;
        font-weight: 500;
        color: var(--dt-ink);
        width: 100%;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
        display: block;
    }
    [data-testid="stSidebar"] .stButton > button:hover {
        background: var(--dt-panel);
        color: var(--dt-accent);
    }
    [data-testid="stSidebar"] .stButton > button[kind="primary"] {
        background: var(--dt-accent);
        color: #FFFFFF;
        text-align: center;
        border: 1px solid var(--dt-accent);
    }

    /* ---------- 会话列表：轻卡片 + 悬浮操作菜单 ---------- */
    /* 隐藏仅用于定位的标记，并把下一容器中的原生分栏收敛为 42px 卡片。 */
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row) {
        display: none;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] {
        position: relative;
        height: 42px;
        margin: 2px 0;
        border: 1px solid transparent;
        border-radius: 9px;
        background: transparent;
        transition: background-color .15s ease, border-color .15s ease;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"]:hover,
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"]:focus-within {
        background: var(--dt-panel);
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"],
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"]:hover,
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"]:focus-within {
        background: #FCEEE9;
        border-color: transparent;
    }
    /* 左侧强调条独立于按钮，选中态仍保留完整点击与操作能力。 */
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"]::before {
        content: "";
        position: absolute; left: 0; top: 10px; bottom: 10px;
        width: 3px; border-radius: 0 3px 3px 0;
        background: var(--dt-accent);
        z-index: 2;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] {
        align-items: center;
        flex-direction: row;
        flex-wrap: nowrap;
        gap: 0;
        overflow: visible;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] > [data-testid="column"]:first-child {
        flex: 1 1 auto !important;
        width: auto !important;
        min-width: 0 !important;
        max-width: calc(100% - 34px) !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton,
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton > button {
        width: 100% !important;
        min-width: 0 !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton > button {
        height: 40px;
        min-height: 40px;
        padding: 0 8px 0 12px;
        border: none !important;
        border-radius: 8px;
        background: transparent !important;
        color: var(--dt-ink) !important;
        font-size: .88rem;
        font-weight: 500;
        line-height: 40px;
        text-align: left;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton > button p {
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton > button {
        padding-left: 15px;
        color: var(--dt-ink) !important;
        font-weight: 600;
    }
    /* 操作列与普通圆点按钮：默认隐藏，悬停、聚焦或菜单打开时显示。 */
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] > [data-testid="column"]:last-child {
        position: relative;
        flex: 0 0 34px !important;
        width: 34px !important;
        min-width: 34px !important;
        max-width: 34px !important;
        background: transparent !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow) {
        display: none;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] {
        height: 40px;
        opacity: 0;
        pointer-events: none;
        background: transparent !important;
        transition: opacity .15s ease;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"]:hover [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"],
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"]:focus-within [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"],
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-menu-open)
        + [data-testid="stHorizontalBlock"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] {
        opacity: 1;
        pointer-events: auto;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton {
        width: 24px !important;
        min-width: 24px !important;
        height: 32px;
        margin: 4px auto;
        background: transparent !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button,
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button:hover,
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button:focus,
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button:active {
        display: flex;
        align-items: center;
        justify-content: center;
        width: 24px !important;
        min-width: 24px !important;
        height: 32px;
        min-height: 32px;
        margin: 0;
        padding: 0;
        border: none !important;
        border-radius: 0;
        outline: none;
        background: transparent !important;
        box-shadow: none !important;
        color: var(--dt-muted) !important;
        font-size: 17px;
        font-weight: 500;
        line-height: 17px;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button:focus-visible {
        outline: 1px solid var(--dt-line);
        outline-offset: 1px;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button p {
        margin: 0;
        line-height: 17px;
        transform: translateY(-3px);
    }
    /* 独立浮层：绝对定位，不占会话行高度，也不使用原生展开组件。 */
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] > [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow)) {
        position: absolute;
        top: 36px;
        right: 0;
        width: 208px;
        z-index: 1000;
        padding: 6px;
        border: 1px solid var(--dt-line);
        border-radius: 10px;
        background: var(--dt-card);
        box-shadow: 0 10px 30px rgba(32,36,43,.14), 0 2px 8px rgba(32,36,43,.08);
    }
    .dt-conv-popover { display: none; }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow)) .stButton > button {
        min-height: 34px;
        padding: 5px 10px;
        border: none !important;
        border-radius: 7px;
        background: transparent !important;
        color: var(--dt-ink) !important;
        font-size: .84rem;
        font-weight: 500;
        text-align: left;
    }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow)) .stButton > button:hover {
        background: var(--dt-panel) !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow)) [data-testid="element-container"]:has(.dt-conv-delete-action)
        + [data-testid="element-container"] .stButton > button {
        color: var(--dt-bad) !important;
    }
    .dt-conv-confirm-title {
        padding: 5px 9px 2px;
        color: var(--dt-ink);
        font-size: .86rem;
        font-weight: 650;
    }
    .dt-conv-confirm-copy {
        padding: 0 9px 8px;
        color: var(--dt-muted);
        font-size: .77rem;
        line-height: 1.55;
        overflow-wrap: anywhere;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-cancel-action),
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-confirm-action) {
        display: none;
    }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow))
        [data-testid="element-container"]:has(.dt-conv-cancel-action)
        + [data-testid="element-container"] .stButton > button,
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow))
        [data-testid="element-container"]:has(.dt-conv-confirm-action)
        + [data-testid="element-container"] .stButton > button {
        min-height: 32px;
        padding: 4px 6px;
        text-align: center;
    }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow))
        [data-testid="element-container"]:has(.dt-conv-cancel-action)
        + [data-testid="element-container"] .stButton > button {
        background: var(--dt-panel) !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow))
        [data-testid="element-container"]:has(.dt-conv-confirm-action)
        + [data-testid="element-container"] .stButton > button {
        background: var(--dt-accent) !important;
        color: #FFFFFF !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow))
        [data-testid="element-container"]:has(.dt-conv-confirm-action)
        + [data-testid="element-container"] .stButton > button:hover {
        background: var(--dt-accent-dark) !important;
    }

    /* 左下角用户入口：扁平行，不再使用厚重的描边卡片。 */
    [data-testid="element-container"]:has(.dt-user-btn)
        + [data-testid="element-container"] .stButton > button {
        position: relative;
        display: flex; align-items: center;
        padding: 0 6px 0 40px; min-height: 44px;
        background: transparent !important;
        border: none !important;
        border-radius: 8px;
        width: 100%;
        text-align: left;
        font-weight: 500;
        font-size: .86rem;
        color: var(--dt-ink) !important;
    }
    [data-testid="element-container"]:has(.dt-user-btn)
        + [data-testid="element-container"] .stButton > button:hover {
        background: var(--dt-panel) !important;
        border: none !important;
        color: var(--dt-ink) !important;
    }
    [data-testid="element-container"]:has(.dt-user-btn)
        + [data-testid="element-container"] .stButton > button::before {
        content: "数";
        position: absolute; left: 6px; top: 50%;
        transform: translateY(-50%);
        width: 28px; height: 28px; border-radius: 50%;
        background: var(--dt-accent); color: #fff;
        display: flex; align-items: center; justify-content: center;
        font-weight: 600; font-size: .82rem;
    }

    /* ---------- 页头（全部页面统一，见 render_page_header） ---------- */
    .dt-header {
        display: flex; align-items: baseline; gap: 12px;
        padding: 4px 0 12px 0; border-bottom: 1px solid var(--dt-line);
        margin-bottom: 8px;
    }
    .dt-header-title { font-size: 1.35rem; font-weight: 700; color: var(--dt-ink); }
    .dt-header-crumb { font-size: .85rem; color: var(--dt-muted); }

    /* ---------- 对话工作台 ---------- */
    /* 主区按钮：不换行（示例问题等 chips） */
    [data-testid="stMain"] .stButton > button {
        white-space: nowrap;
    }

    /* 用户气泡：右对齐浅底圆角 */
    .dt-user-bubble {
        background: #F6E9E6;
        border: 1px solid #F0D8D2;
        border-radius: 12px 12px 4px 12px;
        padding: 10px 14px;
        max-width: 78%;
        margin-left: auto;
        color: var(--dt-ink);
        line-height: 1.6;
    }

    /* 助手卡片 */
    .dt-assistant-head {
        display: flex; align-items: center; gap: 8px;
        font-weight: 700; color: var(--dt-ink); margin-bottom: 6px;
    }
    .dt-assistant-badge {
        display: inline-flex; align-items: center; justify-content: center;
        width: 26px; height: 26px; border-radius: 6px;
        background: var(--dt-accent); color: #fff; font-size: 13px;
    }
    .dt-steps { color: var(--dt-ok); font-size: .82rem; margin: 2px 0 8px 34px; }

    .dt-sql-card {
        border: 1px solid var(--dt-line);
        border-radius: 10px;
        background: var(--dt-card);
        padding: 6px 6px 10px 6px;
        margin: 4px 0 10px 0;
    }
    .dt-sql-card .dt-sql-tag {
        display: inline-block; font-size: .72rem; color: var(--dt-muted);
        border: 1px solid var(--dt-line); border-radius: 4px;
        padding: 0 6px; margin: 4px 6px;
    }

    .dt-result-card {
        border: 1px solid var(--dt-line);
        border-radius: 10px;
        background: var(--dt-card);
        padding: 10px 14px;
        margin-bottom: 10px;
    }
    .dt-result-ok { color: var(--dt-ok); font-weight: 600; }
    .dt-result-meta { color: var(--dt-muted); font-size: .82rem; }

    /* 空会话欢迎卡 */
    .dt-welcome {
        border: 1px dashed var(--dt-line);
        border-radius: 12px;
        background: var(--dt-card);
        padding: 28px 32px;
        margin: 10vh auto 24px auto;
        max-width: 720px;
    }
    .dt-welcome h3 { margin: 0 0 6px 0; color: var(--dt-ink); }
    .dt-welcome p { color: var(--dt-muted); margin: 0; }

    /* ---------- 侧栏分组标签 / 状态行 ---------- */
    .dt-side-label {
        font-size: .75rem; color: var(--dt-muted);
        letter-spacing: .08em; margin: 10px 0 2px 0;
    }
    .dt-conv-group {
        margin: 13px 10px 4px;
        color: var(--dt-muted);
        font-size: .7rem;
        font-weight: 500;
        letter-spacing: .04em;
        line-height: 16px;
        opacity: .78;
    }
    .dt-dot {
        display: inline-block; width: 8px; height: 8px;
        border-radius: 50%; margin-right: 7px; vertical-align: 1px;
    }
    .dt-dot-ok { background: var(--dt-ok); }
    .dt-dot-bad { background: var(--dt-bad); }
    .dt-status-line {
        font-size: .82rem; color: var(--dt-ink);
        padding: 3px 0; line-height: 1.5;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }

    /* ---------- 通用控件收敛 ---------- */
    /* 代码块 / 表格 / 提示 */
    .stCode { border-radius: 8px; border: 1px solid var(--dt-line); }
    [data-testid="stDataFrame"] { border: 1px solid var(--dt-line); border-radius: 8px; }
    .stAlert { border-radius: 8px; }

    /* 文件上传器：默认蓝色 dropzone 收进暖色主题 */
    [data-testid="stFileUploaderDropzone"] {
        background: var(--dt-panel);
        border: 1px dashed var(--dt-line) !important;
        border-radius: 10px;
    }
    [data-testid="stFileUploaderDropzone"] button {
        border-color: var(--dt-line) !important;
        color: var(--dt-ink) !important;
    }

    /* 输入框 */
    .stChatInput textarea {
        border-radius: 10px !important;
        border-color: var(--dt-line) !important;
    }

    /* 页脚：居中弱化，跟在内容后（不钉底，避免盖住 chat_input） */
    .dt-footer {
        text-align: center; color: var(--dt-muted);
        font-size: .82rem; padding: 16px 0 8px 0;
        border-top: 1px solid var(--dt-line);
        margin-top: 24px;
    }

    /* 隐藏 Streamlit 默认页头留白 */
    [data-testid="stHeader"] { background: transparent; }
</style>
"""

# ---------- 夜间模式：覆盖设计变量 + Streamlit 原生控件 ----------
# 说明：自定义组件全部走 --dt-* 变量，自动换肤；Streamlit 原生控件在此覆盖。
# 已知限制：st.dataframe 表格为 canvas 绘制，保持浅色主题。
DARK_CSS = """
<style>
    :root {
        --dt-ink: #E7E5E0;
        --dt-muted: #9AA0AB;
        --dt-line: #363A43;
        --dt-paper: #131519;
        --dt-panel: #1E2128;
        --dt-card: #1C1F26;
        color-scheme: dark;
    }
    .stApp, [data-testid="stAppViewContainer"] {
        background-color: var(--dt-paper);
        color: var(--dt-ink);
    }
    [data-testid="stSidebar"] { background-color: #181B21; }
    /* 正文 / 标题 / 说明文字 */
    .stApp h1, .stApp h2, .stApp h3, .stApp h4,
    .stApp [data-testid="stMarkdownContainer"],
    .stApp [data-testid="stMarkdownContainer"] p,
    .stApp [data-testid="stMarkdownContainer"] li,
    .stApp [data-testid="stMarkdownContainer"] span {
        color: var(--dt-ink);
    }
    .stApp [data-testid="stCaptionContainer"],
    .stApp .stCaption { color: var(--dt-muted); }
    /* 按钮（非主操作） */
    .stApp .stButton > button:not([kind="primary"]) {
        background: transparent;
        color: var(--dt-ink);
        border-color: var(--dt-line);
    }
    /* 输入类控件 */
    .stApp [data-testid="stTextInput"] input,
    .stApp [data-testid="stTextArea"] textarea,
    .stApp [data-testid="stNumberInput"] input {
        background-color: var(--dt-panel) !important;
        color: var(--dt-ink) !important;
        border-color: var(--dt-line) !important;
        caret-color: var(--dt-ink);
        -webkit-text-fill-color: var(--dt-ink);
    }
    .stApp [data-testid="stTextInput"] label,
    .stApp [data-testid="stTextArea"] label,
    .stApp [data-testid="stNumberInput"] label,
    .stApp [data-testid="stSelectbox"] label,
    .stApp [data-testid="stCheckbox"] label,
    .stApp [data-testid="stRadio"] label,
    .stApp [data-testid="stFileUploader"] label {
        color: var(--dt-muted) !important;
    }
    /* 下拉选择（含弹层） */
    .stApp [data-baseweb="select"] > div {
        background-color: var(--dt-panel) !important;
    }
    .stApp [data-baseweb="select"] div,
    .stApp [data-baseweb="select"] span,
    .stApp [data-baseweb="select"] input {
        color: var(--dt-ink) !important;
        -webkit-text-fill-color: var(--dt-ink);
    }
    /* 下拉弹层挂在 body 下（portal），不能用 .stApp 限定 */
    [role="listbox"], [role="listbox"] > div {
        background-color: var(--dt-panel) !important;
    }
    /* baseweb 高亮项会在 li 或其子 div 上写内联浅色背景，全部压掉 */
    [role="option"] { color: var(--dt-ink) !important; background-color: transparent !important; }
    [role="option"] > div, [role="option"] > ul > li { background-color: transparent !important; }
    [role="option"]:hover, [role="option"][aria-selected="true"], [role="option"][aria-selected="true"] > div {
        background-color: #2A2E37 !important;
    }
    /* 对话输入框：白底容器是 .stChatInputContainer（textarea 是其子级，
       data-testid="stChatInput" 直接挂在 textarea 上），连同占位符与发送按钮 */
    .stApp .stChatInputContainer {
        background-color: var(--dt-panel) !important;
        border-color: var(--dt-line) !important;
    }
    /* 底部悬浮包装层（1.29 钉底输入框的白底外框） */
    .stApp .stChatFloatingInputContainer {
        background-color: var(--dt-paper) !important;
        border-top: 1px solid var(--dt-line);
    }
    .stApp .stChatInputContainer textarea {
        background-color: var(--dt-panel) !important;
        color: var(--dt-ink) !important;
        -webkit-text-fill-color: var(--dt-ink);
    }
    .stApp .stChatInputContainer textarea::placeholder {
        color: var(--dt-muted) !important;
        -webkit-text-fill-color: var(--dt-muted);
    }
    .stApp .stChatInputContainer button {
        background-color: transparent !important;
        border: none !important;
        color: var(--dt-muted) !important;
    }
    .stApp .stChatInputContainer button:hover { color: var(--dt-accent) !important; }
    /* 当前会话：深色浅品牌底 + 强调条，与浅色模式结构一致 */
    .stApp [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] {
        background-color: rgba(224, 73, 47, .16);
        border-color: rgba(240, 151, 127, .2);
    }
    .stApp [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton > button {
        color: #F0977F !important;
    }
    /* 代码块 */
    .stApp [data-testid="stCodeBlock"] pre,
    .stApp [data-testid="stCodeBlock"] code {
        background-color: #14161B !important;
        color: var(--dt-ink) !important;
    }
    /* 折叠面板 / 分隔线 / 指标 */
    .stApp [data-testid="stExpander"] summary,
    .stApp [data-testid="stExpander"] summary p { color: var(--dt-ink) !important; }
    .stApp hr { border-color: var(--dt-line) !important; }
    .stApp [data-testid="stMetricLabel"] { color: var(--dt-muted) !important; }
    .stApp [data-testid="stMetricValue"] { color: var(--dt-ink) !important; }
    /* 文件上传器 */
    .stApp [data-testid="stFileUploaderDropzone"] {
        background-color: var(--dt-panel) !important;
    }
    .stApp [data-testid="stFileUploaderDropzone"] * {
        color: var(--dt-muted) !important;
    }
    /* 弹层/浮层通用底色（用户菜单等） */
    .stApp [data-testid="stPopoverBody"] { background-color: var(--dt-card); }
</style>
"""


def inject_global_styles() -> None:
    st.markdown(WORKBENCH_CSS, unsafe_allow_html=True)
    if st.session_state.get("theme_dark"):
        st.markdown(DARK_CSS, unsafe_allow_html=True)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_page_header(title: str, crumb: str) -> None:
    """统一页头：页面标题 + 面包屑（全部导航页共用，与对话页同款）。"""
    st.markdown(
        f'<div class="dt-header"><span class="dt-header-title">{_escape(title)}</span>'
        f'<span class="dt-header-crumb">{_escape(crumb)}</span></div>',
        unsafe_allow_html=True,
    )


def render_user_bubble(text: str) -> None:
    """渲染右对齐用户气泡。"""
    st.markdown(f'<div class="dt-user-bubble">{_escape(text)}</div>',
                unsafe_allow_html=True)
