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
        --dt-primary: #C23A24;
        --dt-primary-hover: #A72F1E;
        --dt-focus: #AA3626;
        --dt-ink: #20242B;
        --dt-muted: #6B7280;
        --dt-line: #E7E4DD;
        --dt-paper: #FBFAF7;
        --dt-panel: #F4F2EC;
        --dt-graph: #545E99;
        --dt-live: #167363;
        --dt-ok: #2E7D32;
        --dt-bad: #B91C1C;
        --dt-card: #FFFFFF;
        --dt-user-panel: #F6E9E6;
        --dt-user-line: #F0D8D2;
        --dt-main-gutter: clamp(1rem, 4vw, 3.5rem);
    }

    /* ---------- 全局底色 ---------- */
    .stApp, [data-testid="stAppViewContainer"] {
        background-color: var(--dt-paper);
    }
    :is(.main, [data-testid="stMain"]) > :is(.block-container, [data-testid="stMainBlockContainer"]) {
        padding: 4rem var(--dt-main-gutter) 2rem;
    }
    .main > .block-container:has(.stChatFloatingInputContainer) {
        padding-bottom: calc(6rem + env(safe-area-inset-bottom, 0px));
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
        transition: background-color .15s ease, border-color .15s ease, color .15s ease;
        border-radius: 8px;
    }
    .stButton > button[kind="primary"] {
        background-color: var(--dt-primary);
        border-color: var(--dt-primary);
        color: #FFFFFF;
        font-weight: 600;
    }
    .stButton > button[kind="primary"]:not(:disabled):hover {
        background-color: var(--dt-primary-hover);
        border-color: var(--dt-primary-hover);
        color: #FFFFFF;
    }
    .stButton > button[kind="secondary"] {
        border-color: var(--dt-line);
        color: var(--dt-ink);
    }
    .stButton > button:not([kind="primary"]):not(:disabled):hover {
        border-color: var(--dt-accent);
        color: var(--dt-accent);
    }
    .stButton > button:focus-visible {
        outline: 2px solid var(--dt-focus);
        outline-offset: 2px;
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
        container: dt-conversations / inline-size;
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
    /* 用户菜单以底部按钮为锚，矮窗口内只滚动菜单内容。 */
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot)) {
        position: absolute;
        bottom: calc(100% + 6px); inset-inline: 0;
        z-index: 1001;
        background: var(--dt-card);
        border: 1px solid var(--dt-line);
        border-radius: 14px;
        box-shadow: 0 8px 24px rgba(0, 0, 0, .14);
        max-height: calc(100vh - 6.5rem);
        max-height: calc(100dvh - 6.5rem);
        overflow-y: auto;
        overscroll-behavior: contain;
        scrollbar-width: thin;
        padding: .55rem;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        > div > [data-testid="stVerticalBlock"] {
        gap: .2rem;
    }
    [data-testid="stSidebar"] .element-container:has(.dt-menu-wrap) { display: none; }
    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"]:has(> :is(.dt-menu-status, .dt-menu-heading)) {
        margin-bottom: 0;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        .stButton > button {
        display: flex; justify-content: flex-start;
        min-height: 36px; padding: .35rem .7rem;
        border: 0; border-radius: 7px;
        text-align: left; white-space: normal;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        .stButton > button p {
        margin: 0; font-size: .875rem; line-height: 1.35;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        .stButton > button:hover {
        background: var(--dt-panel); color: var(--dt-ink);
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        .stButton > button:is([kind="primary"], [kind="primary"]:not(:disabled):hover) {
        background: var(--dt-user-panel); color: var(--dt-ink); font-weight: 600;
        box-shadow: inset 3px 0 var(--dt-focus);
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        .stButton > button:focus-visible {
        outline: 2px solid var(--dt-focus); outline-offset: -2px;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        [data-testid="stSelectbox"] label {
        min-height: 0; margin-bottom: .2rem;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        :is([data-testid="stSelectbox"], [data-testid="stCheckbox"]) label p {
        font-size: .8125rem; line-height: 1.4;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        [data-testid="stExpander"] {
        margin-top: .35rem;
    }
    [data-testid="stSidebar"] [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-menu-wrap):not(:has(.sb-zone-bot))
        [data-testid="stExpander"] summary {
        min-height: 36px; padding: .4rem .65rem;
    }
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="element-container"]:has(.dt-user-btn),
    [data-testid="stSidebarUserContent"] [data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:has(.sb-zone-bot) [data-testid="element-container"]:has(.dt-user-btn) + [data-testid="element-container"] {
        flex: none;
    }

    /* ---------- 赞助与合作二维码 ---------- */
    .dt-qr-links {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: .5rem;
    }
    .dt-qr-links button, .dt-qr-header button {
        background: var(--dt-card);
        color: var(--dt-ink);
        border: 1px solid var(--dt-line);
        border-radius: 8px;
    }
    .dt-qr-links button {
        min-height: 2.25rem;
        padding: .25rem;
        font-size: .875rem;
        overflow-wrap: anywhere;
    }
    :is(.dt-qr-links, .dt-qr-header) button:hover {
        background: var(--dt-panel);
        color: var(--dt-focus);
    }
    :is(.dt-qr-links, .dt-qr-header) button:focus-visible {
        outline: 2px solid var(--dt-focus);
        outline-offset: 2px;
    }
    .dt-qr-popover {
        display: none;
        position: fixed;
        inset: 0;
        width: min(34rem, calc(100% - 2rem));
        max-height: calc(100% - 2rem);
        margin: auto;
        padding: 1.25rem;
        overflow-y: auto;
        overscroll-behavior: contain;
        border: 1px solid var(--dt-line);
        border-radius: 16px;
        background: var(--dt-card);
        color: var(--dt-ink);
        box-shadow: 0 16px 48px rgba(0, 0, 0, .24);
    }
    .dt-qr-popover:popover-open { display: block; }
    .dt-qr-popover::backdrop { background: rgba(20, 20, 25, .48); }
    .dt-qr-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 1rem;
        margin-bottom: 1rem;
    }
    .dt-qr-header h2 { margin: 0; padding: 0; font-size: 1.25rem; }
    .dt-qr-header button {
        flex: 0 0 2.25rem;
        height: 2.25rem;
        padding: 0;
        font-size: 1.25rem;
        line-height: 1;
    }
    .dt-qr-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: .75rem;
    }
    .dt-qr-card {
        margin: 0;
        padding: .75rem;
        background: var(--dt-paper);
        border: 1px solid var(--dt-line);
        border-radius: 12px;
        text-align: center;
    }
    .dt-qr-image {
        position: relative;
        aspect-ratio: 1;
        overflow: hidden;
        border-radius: 8px;
        background: #fff;
    }
    .dt-qr-image img {
        display: block;
        width: 100%;
        height: 100%;
        object-fit: contain;
    }
    /* 保留 QQ 原图，显示时取二维码及周围留白。 */
    .dt-qr-image img.dt-qr-qq {
        position: absolute;
        top: -75%;
        left: -17.52%;
        width: 135.05%;
        max-width: none;
        height: auto;
    }
    .dt-qr-card figcaption { margin-top: .5rem; }
    .dt-qr-card figcaption strong, .dt-qr-card figcaption small { display: block; }
    .dt-qr-card figcaption small { color: var(--dt-muted); font-size: .8125rem; }
    @media (max-width: 480px) {
        .dt-qr-grid { grid-template-columns: minmax(0, 14rem); justify-content: center; }
    }
    @supports not selector(:popover-open) {
        .dt-qr-links { display: none; }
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
        background: var(--dt-primary);
        color: #FFFFFF;
        text-align: center;
        border: 1px solid var(--dt-primary);
    }
    [data-testid="stSidebar"] .stButton > button[kind="primary"]:not(:disabled):hover {
        background: var(--dt-primary-hover);
        border-color: var(--dt-primary-hover);
    }

    /* ---------- 会话列表：轻卡片 + 悬浮操作菜单 ---------- */
    /* 隐藏仅用于定位的标记，并把下一容器中的原生分栏收敛为双行卡片。 */
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row) {
        display: none;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] {
        position: relative;
        height: 56px;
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
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton button {
        width: 100% !important;
        min-width: 0 !important;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton button {
        height: 54px;
        min-height: 54px;
        display: block;
        padding: 0 8px 19px 12px;
        border: none !important;
        border-radius: 8px;
        background: transparent !important;
        color: var(--dt-ink) !important;
        font-size: .88rem;
        font-weight: 500;
        line-height: 20px;
        text-align: left;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton button p {
        margin: 0;
        line-height: 20px;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton button {
        padding-left: 15px;
        color: var(--dt-ink) !important;
        font-weight: 600;
    }
    /* 名称可以截断，类型和失效状态始终完整显示。两行共用同一个按钮。 */
    [data-testid="stSidebarUserContent"] [data-testid="column"]:has(.dt-conv-target) [data-testid="tooltipHoverTarget"],
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-target) .stMarkdown {
        width: 100% !important;
        min-width: 0;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-target) {
        position: absolute;
        left: 12px;
        right: 8px;
        bottom: 6px;
        width: auto !important;
        height: 17px;
        pointer-events: none;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] [data-testid="element-container"]:has(.dt-conv-target) {
        left: 15px;
    }
    [data-testid="stSidebarUserContent"] .dt-conv-target {
        display: flex;
        align-items: center;
        gap: 6px;
        white-space: nowrap;
        font-size: .75rem;
        line-height: 17px;
        color: var(--dt-muted);
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target span {
        color: inherit;
        flex-shrink: 0;
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target .dt-target-name {
        flex-shrink: 1;
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target.graph .dt-target-kind {
        color: var(--dt-graph);
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target.live .dt-target-kind {
        color: var(--dt-live);
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target .dt-target-status {
        font-weight: 600;
        color: var(--dt-focus);
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target .dt-target-status.invalid {
        color: var(--dt-bad);
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target .dt-target-status.ok {
        color: var(--dt-ok);
    }
    .stApp [data-testid="stMarkdownContainer"] .dt-conv-target .dt-target-status.unchecked {
        color: var(--dt-muted);
        font-weight: 400;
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
        outline: 2px solid var(--dt-focus);
        outline-offset: 1px;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
        + [data-testid="element-container"] .stButton > button p {
        margin: 0;
        line-height: 17px;
        transform: translateY(-3px);
    }
    @media (hover: none), (pointer: coarse) {
        [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-overflow)
            + [data-testid="element-container"] {
            opacity: 1;
            pointer-events: auto;
        }
    }
    /* 独立浮层：绝对定位，不占会话行高度，也不使用原生展开组件。 */
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
        + [data-testid="stHorizontalBlock"] > [data-testid="column"]:last-child
        [data-testid="stVerticalBlockBorderWrapper"]:has(.dt-conv-popover):not(:has(.dt-conv-overflow)) {
        position: absolute;
        top: var(--dt-conv-menu-top, 50px);
        right: 0;
        width: 208px;
        max-width: calc(100cqw - 2px);
        z-index: 1000;
        padding: 6px;
        border: 1px solid var(--dt-line);
        border-radius: 10px;
        background: var(--dt-card);
        box-shadow: 0 10px 30px rgba(32,36,43,.14), 0 2px 8px rgba(32,36,43,.08);
    }
    /* 侧栏可独立拖窄。带状态的条目将类型单列一行，库名与状态共用下一行。 */
    @container dt-conversations (max-width: 15rem) {
        [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
            + [data-testid="stHorizontalBlock"]:has(.dt-target-status) {
            height: 73px;
            --dt-conv-menu-top: 58px;
        }
        [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row)
            + [data-testid="stHorizontalBlock"]:has(.dt-target-status) [data-testid="column"]:first-child .stButton button {
            height: 71px;
            min-height: 71px;
            padding-bottom: 36px;
        }
        [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-target .dt-target-status) {
            height: 34px;
        }
        [data-testid="stSidebarUserContent"] .dt-conv-target:has(.dt-target-status) {
            display: grid;
            grid-template-columns: minmax(0, 1fr) max-content;
            row-gap: 0;
        }
        .dt-conv-target .dt-target-kind {
            grid-column: 1 / -1;
        }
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
    .element-container:has(.dt-user-btn) + .element-container .stButton > button {
        position: relative;
        display: flex; align-items: center; justify-content: flex-start;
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
    .element-container:has(.dt-user-btn) + .element-container .stButton > button:hover {
        background: var(--dt-panel) !important;
        border: none !important;
        color: var(--dt-ink) !important;
    }
    .element-container:has(.dt-user-btn) + .element-container .stButton > button::before {
        content: "数";
        position: absolute; left: 6px; top: 50%;
        transform: translateY(-50%);
        width: 28px; height: 28px; border-radius: 50%;
        background: var(--dt-accent); color: #fff;
        display: flex; align-items: center; justify-content: center;
        font-weight: 600; font-size: .82rem;
    }

    /* ---------- 页头（全部页面统一，见 render_page_header） ---------- */
    [data-testid="stMarkdownContainer"]:has(> :is(.dt-header, .dt-welcome, .dt-footer)) {
        margin-bottom: 0;
    }
    .dt-header {
        display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 12px;
        padding: 2px 0 12px; border-bottom: 1px solid var(--dt-line);
    }
    .dt-header-title {
        margin: 0; padding: 0;
        font-size: clamp(1.35rem, 2.2vw, 1.65rem); font-weight: 700;
        line-height: 1.25; color: var(--dt-ink); overflow-wrap: anywhere;
    }
    .dt-header-crumb { font-size: .85rem; color: var(--dt-muted); }

    /* ---------- 对话工作台 ---------- */
    :is(.main, [data-testid="stMain"]) .stButton > button {
        white-space: normal;
        overflow-wrap: anywhere;
    }
    [data-testid="stHorizontalBlock"]:has(.dt-header):has([data-testid="stSelectbox"]) {
        flex-wrap: wrap; align-items: start; gap: .6rem 1rem;
        padding-bottom: .85rem; border-bottom: 1px solid var(--dt-line);
    }
    [data-testid="stHorizontalBlock"]:has(.dt-header):has([data-testid="stSelectbox"])
        > :is([data-testid="column"], [data-testid="stColumn"]) {
        width: auto;
        min-width: 0;
    }
    [data-testid="stHorizontalBlock"]:has(.dt-header)
        > :is([data-testid="column"], [data-testid="stColumn"]):first-child {
        flex: 1 1 14rem;
    }
    [data-testid="stHorizontalBlock"]:has(.dt-header):has([data-testid="stSelectbox"])
        > :is([data-testid="column"], [data-testid="stColumn"]):last-child {
        flex: 0 1 16.5rem;
    }
    [data-testid="stHorizontalBlock"]:has(.dt-header):has([data-testid="stSelectbox"])
        > :is([data-testid="column"], [data-testid="stColumn"]):last-child [data-testid="stVerticalBlock"] {
        gap: .4rem;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stSelectbox"]) .dt-header {
        padding-bottom: 0;
        border: 0;
    }

    /* 用户气泡：右对齐浅底圆角 */
    .dt-user-bubble {
        background: var(--dt-user-panel);
        border: 1px solid var(--dt-user-line);
        border-radius: 12px 12px 4px 12px;
        padding: 10px 14px;
        max-width: 78%;
        margin-left: auto;
        color: var(--dt-ink);
        line-height: 1.6;
        overflow-wrap: anywhere;
    }

    /* 助手卡片 */
    .dt-assistant-head {
        display: flex; align-items: center; gap: 8px;
        font-weight: 700; color: var(--dt-ink); margin-bottom: 6px;
    }
    .dt-assistant-badge {
        display: inline-flex; align-items: center; justify-content: center;
        width: 26px; height: 26px; border-radius: 6px;
        background: var(--dt-primary); color: #fff; font-size: 13px;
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

    /* 空会话与示例问题共用窄栏，窄屏时示例可自然换行。 */
    .dt-welcome {
        padding: 0 .5rem;
        margin: clamp(1.5rem, 8vh, 5rem) auto 0;
        max-width: 38rem;
        text-align: center;
    }
    .dt-welcome h2 {
        margin: 0 0 .5rem; padding: 0;
        font-size: clamp(1.5rem, 2.7vw, 2.2rem);
        line-height: 1.25; color: var(--dt-ink);
    }
    .dt-welcome p { color: var(--dt-muted); margin: 0; }
    :is([data-testid="element-container"], [data-testid="stElementContainer"]):has(.dt-welcome)
        + [data-testid="stHorizontalBlock"] {
        flex-wrap: wrap; justify-content: center; gap: .5rem;
        width: min(100%, 48rem); margin-inline: auto;
    }
    :is([data-testid="element-container"], [data-testid="stElementContainer"]):has(.dt-welcome)
        + [data-testid="stHorizontalBlock"] > :is([data-testid="column"], [data-testid="stColumn"]) {
        flex: 0 1 8.75rem; width: 100%; min-width: 0;
    }
    :is([data-testid="element-container"], [data-testid="stElementContainer"]):has(.dt-welcome)
        + [data-testid="stHorizontalBlock"] .stButton > button {
        min-height: 44px; padding: .4rem .35rem;
        background: var(--dt-card);
    }
    :is([data-testid="element-container"], [data-testid="stElementContainer"]):has(.dt-welcome)
        + [data-testid="stHorizontalBlock"] .stButton > button p {
        font-size: .875rem; line-height: 1.35;
    }

    /* ---------- 侧栏分组标签 / 状态行 ---------- */
    .dt-side-label {
        font-size: .75rem; color: var(--dt-muted);
        letter-spacing: .08em; margin: 10px 0 2px 0;
    }
    [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-group) {
        min-height: 21px;
    }
    .dt-conv-group {
        margin: 5px 10px 0;
        color: var(--dt-muted);
        font-size: .7rem;
        font-weight: 500;
        letter-spacing: .04em;
        line-height: 16px;
    }
    .dt-menu-status {
        display: flex; align-items: center; gap: .45rem;
        width: fit-content; max-width: 100%;
        padding: .3rem .6rem; border-radius: 99px;
        background: var(--dt-panel); color: var(--dt-ink);
        font-size: .8125rem; font-weight: 600; line-height: 1.4;
        overflow-wrap: anywhere;
    }
    .dt-menu-status::before {
        content: "";
        flex: 0 0 7px; height: 7px; border-radius: 50%;
        background: var(--dt-bad);
    }
    .dt-menu-status.is-ready::before { background: var(--dt-ok); }
    .dt-menu-heading {
        margin-top: .4rem; padding: .45rem .7rem .15rem;
        border-top: 1px solid var(--dt-line);
        color: var(--dt-muted); font-size: .75rem; font-weight: 600; line-height: 1.35;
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

    /* Streamlit 1.29 的悬浮输入和 1.42 的底栏共用同一组间距。 */
    .stChatFloatingInputContainer,
    [data-testid="stBottom"] {
        background: var(--dt-paper);
    }
    .stChatFloatingInputContainer,
    [data-testid="stBottomBlockContainer"] {
        padding-block: .5rem calc(.75rem + env(safe-area-inset-bottom, 0px));
    }
    [data-testid="stBottomBlockContainer"] { padding-inline: var(--dt-main-gutter); }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]) {
        background: var(--dt-card);
        border: 1px solid var(--dt-line);
        border-radius: 12px;
    }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]):focus-within {
        outline: 2px solid var(--dt-focus);
        outline-offset: 2px;
    }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]) [data-baseweb="textarea"] {
        background: transparent;
        border: 0;
    }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]) textarea {
        min-height: 44px;
        padding-inline-start: .75rem;
        color: var(--dt-ink);
        caret-color: var(--dt-ink);
    }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]) textarea::placeholder {
        color: var(--dt-muted);
        opacity: 1;
    }
    [data-testid="stTextInput"] input::placeholder,
    [data-testid="stTextArea"] textarea::placeholder {
        color: var(--dt-muted);
        -webkit-text-fill-color: var(--dt-muted);
        opacity: 1;
    }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]) button:not(:disabled) {
        color: var(--dt-focus);
    }
    :is(.stChatInputContainer, div[data-testid="stChatInput"]) button:disabled {
        color: var(--dt-muted);
        opacity: .6;
    }

    /* 管理页页脚跟在内容后。 */
    .dt-footer {
        text-align: center; color: var(--dt-muted);
        font-size: .78rem; padding: 12px 0 4px;
        border-top: 1px solid var(--dt-line);
        margin-top: 12px;
    }

    [data-testid="stHeader"] { background: transparent; }
    [data-testid="stDecoration"] { display: none; }
    @media (max-width: 600px) {
        [data-testid="stHorizontalBlock"]:has(.dt-header):has([data-testid="stSelectbox"])
            > :is([data-testid="column"], [data-testid="stColumn"]):is(:first-child, :last-child) {
            flex-basis: 100%;
        }
        .dt-welcome { margin-top: clamp(1.25rem, 6vh, 3rem); }
        .dt-user-bubble { max-width: 92%; }
    }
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
        --dt-focus: #F0977F;
        --dt-user-panel: #352624;
        --dt-user-line: #60443E;
        --dt-graph: #B8BFF8;
        --dt-live: #77CCB9;
        --dt-ok: #81C88B;
        --dt-bad: #FFA59C;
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
    .stApp :is(.dt-welcome p, .dt-header-crumb) { color: var(--dt-muted); }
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
    /* 当前会话：深色浅品牌底 + 强调条，与浅色模式结构一致 */
    .stApp [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] {
        background-color: rgba(224, 73, 47, .16);
        border-color: rgba(240, 151, 127, .2);
    }
    .stApp [data-testid="stSidebarUserContent"] [data-testid="element-container"]:has(.dt-conv-row.is-active)
        + [data-testid="stHorizontalBlock"] [data-testid="column"]:first-child .stButton button {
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
        f'<div class="dt-header"><div class="dt-header-title" role="heading" aria-level="1">{_escape(title)}</div>'
        f'<span class="dt-header-crumb">{_escape(crumb)}</span></div>',
        unsafe_allow_html=True,
    )


def render_user_bubble(text: str) -> None:
    """渲染右对齐用户气泡。"""
    st.markdown(f'<div class="dt-user-bubble">{_escape(text)}</div>',
                unsafe_allow_html=True)
