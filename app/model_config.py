"""模型配置辅助函数（自 app.py「模型配置辅助函数」段迁入）。"""
import sys

import streamlit as st
from loguru import logger

from app.i18n import _t
from app.ui_icons import icon_header
from config import (
    EMBEDDING_API_BASE,
    EMBEDDING_API_KEY,
    EMBEDDING_MODEL,
    EMBEDDING_PROVIDER,
    EMBEDDING_PROVIDERS,
    FAISS_EMBEDDING_DIM,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    LLM_PROVIDER,
    LLM_PROVIDERS,
)
from core.app_context import ApplicationConfigurationError
from core.config_persistence import write_env_config
from core.utils.log_sanitizer import log_safe_exception


_CONFIG_LOG_HINT = _t("详情请查看 logs/app.log 中的错误编号")


def _persist_config(updates: dict) -> bool:
    """热重载成功后把配置写入 DATA_DIR/.env，跨重启存活（打包 spec §5.3/Q1）。

    仅冻结态（打包应用）持久化：冻结态 config 启动时读 DATA_DIR/.env，保存后
    重启不丢。开发态 config 只读根 .env（无参 load_dotenv()），写 data/.env
    重启也不会生效，故保持会话级（R7：与门控前行为一致，不承诺重启存活）；
    开发者自管根 .env。两种模式均不碰根目录用户 .env。
    持久化失败保留本次会话已生效的配置，同时提醒用户重试。
    """
    if not getattr(sys, "frozen", False):
        return True
    try:
        write_env_config(updates)
        return True
    except Exception as e:
        log_safe_exception("config_persist", e)
        return False


def _apply_llm_config(provider: str, model: str, api_key: str, base_url: str) -> tuple[bool, str]:
    """应用 LLM 配置变更，热重载 LLM 相关组件。

    返回 (是否成功, 可直接展示的详情)。成功时详情是"提供商 / 模型"，由调用方
    加自己的前缀；失败时详情就是完整消息。`ApplicationConfigurationError` 的
    消息按设计只含配置键名、不含取值，因此可以原样呈现；其他异常只给日志指引，
    避免把连接串或栈信息带回浏览器。
    """
    ctx = st.session_state.get("app_context")
    if not ctx:
        return False, _t("系统未初始化，无法切换 LLM")
    label = LLM_PROVIDERS.get(provider, {}).get("label", provider)
    try:
        ctx.reload_llm(
            llm_provider=provider,
            llm_model=model,
            llm_api_key=api_key,
            llm_base_url=base_url,
        )
    except ApplicationConfigurationError as e:
        log_safe_exception("llm_config_reload", e)
        return False, _t("LLM 配置未生效：{err}").format(err=e)
    except Exception as e:
        log_safe_exception("llm_config_reload", e)
        return False, _t("LLM 加载失败，{hint}").format(hint=_CONFIG_LOG_HINT)
    logger.info(f"LLM 配置已更新：{provider}/{model}")
    return True, f"{label} / {model}"


def _apply_embedding_config(
    provider: str, model: str, api_key: str, api_base: str
) -> tuple[bool, str]:
    """应用 Embedding 配置变更，热重载 Embedding 和检索器。返回值语义同 LLM。"""
    ctx = st.session_state.get("app_context")
    if not ctx:
        return False, _t("系统未初始化，无法切换 Embedding")
    label = EMBEDDING_PROVIDERS.get(provider, {}).get("label", provider)
    # 维度回落到 FAISS_EMBEDDING_DIM，与既有索引保持一致
    dim = EMBEDDING_PROVIDERS.get(provider, {}).get("dimensions", FAISS_EMBEDDING_DIM)
    try:
        ctx.reload_embedding(
            embedding_provider=provider,
            embedding_model=model,
            embedding_api_key=api_key,
            embedding_api_base=api_base,
            faiss_embedding_dim=dim,
        )
    except ApplicationConfigurationError as e:
        log_safe_exception("embedding_config_reload", e)
        return False, _t("Embedding 配置未生效：{err}").format(err=e)
    except Exception as e:
        log_safe_exception("embedding_config_reload", e)
        return False, _t("Embedding 加载失败，{hint}").format(hint=_CONFIG_LOG_HINT)
    logger.info(f"Embedding 配置已更新：{provider}/{model}")
    return True, f"{label} / {model}"


def _active_model_config() -> dict:
    """当前生效的模型配置。

    `ctx.config` 是热重载后原子发布的只读快照，因此它是唯一真相源；不再另存
    一份 `_llm_*` / `_emb_*` 覆盖键，避免"界面显示的值"与"实际生效的值"分叉。
    """
    values = {
        'llm_provider': LLM_PROVIDER,
        'llm_model': LLM_MODEL,
        'llm_api_key': LLM_API_KEY,
        'llm_base_url': LLM_BASE_URL,
        'embedding_provider': EMBEDDING_PROVIDER,
        'embedding_model': EMBEDDING_MODEL,
        'embedding_api_key': EMBEDDING_API_KEY,
        'embedding_api_base': EMBEDDING_API_BASE,
    }
    ctx = st.session_state.get("app_context")
    if ctx:
        # 运行时快照不完整时，不能将环境中的密钥或地址拼到另一家提供商上。
        for name in ("llm_api_key", "llm_base_url", "embedding_api_key", "embedding_api_base"):
            values[name] = ""
        try:
            live = ctx.config
        except Exception as e:
            log_safe_exception("model_config_read", e)
            live = {}
        values.update({k: v for k, v in live.items() if k in values})
    return values


def _clear_pending_key(prefix: str) -> None:
    """提供商或服务地址改变时，丢弃前一目标尚未提交的密钥。"""
    st.session_state[f"cfg_{prefix}_api_key"] = ""


def _provider_changed(prefix: str) -> None:
    _clear_pending_key(prefix)
    st.session_state.pop(f"cfg_{prefix}_model", None)
    st.session_state.pop(f"cfg_{prefix}_base_url", None)


def _resolve_key(prefix: str, *, same_target: bool, current_key: str) -> str | None:
    """只有同一提供商和服务地址可沿用密钥。None 表示必须重新填写。"""
    entered_key = st.session_state.get(f"cfg_{prefix}_api_key", "").strip()
    return entered_key or (current_key if same_target else None)


def _submit_model(prefix: str, *, reset: bool = False) -> None:
    """在按钮回调内应用配置，成功后立即让该组控件从新配置读取初值。"""
    is_llm = prefix == "llm"
    catalog = LLM_PROVIDERS if is_llm else EMBEDDING_PROVIDERS
    if reset:
        if is_llm:
            provider, model, key, url = LLM_PROVIDER, LLM_MODEL, LLM_API_KEY, LLM_BASE_URL
            progress = _t("正在恢复 .env 默认 LLM 配置...")
            success = _t("已恢复 .env 默认 LLM：{detail}")
        else:
            provider, model = EMBEDDING_PROVIDER, EMBEDDING_MODEL
            key, url = EMBEDDING_API_KEY, EMBEDDING_API_BASE
            progress = _t("正在恢复 .env 默认 Embedding 配置...")
            success = _t("已恢复 .env 默认 Embedding：{detail}")
    else:
        active = _active_model_config()
        label = st.session_state[f"cfg_{prefix}_provider"]
        provider = next(k for k, info in catalog.items() if info["label"] == label)
        info = catalog[provider]
        model = st.session_state.get(f"cfg_{prefix}_model", info["default_model"])
        if is_llm:
            default_url = info["default_base_url"]
            url = st.session_state.get("cfg_llm_base_url", default_url).strip()
            same_target = (
                provider == active["llm_provider"]
                and (url or default_url) == (active["llm_base_url"] or default_url)
            )
            current_key = active["llm_api_key"]
            progress = _t("正在重新加载 LLM...")
            success = _t("LLM 已切换为：{detail}")
        else:
            same_target = provider == active["embedding_provider"]
            url = active["embedding_api_base"] if same_target else ""
            current_key = active["embedding_api_key"]
            progress = _t("正在重新加载 Embedding 和知识库索引...")
            success = _t("Embedding 已切换为：{detail}")
        key = _resolve_key(prefix, same_target=same_target, current_key=current_key)

    if not catalog[provider]["needs_api_key"]:
        key = ""
    if key is None:
        st.error(_t("提供商或服务地址已变更，请填写对应的 API Key。"))
        return
    apply_config = _apply_llm_config if is_llm else _apply_embedding_config
    with st.spinner(progress):
        ok, detail = apply_config(provider, model, key, url)
    if not ok:
        if reset:
            detail = _t("恢复默认失败，当前生效配置保持不变。{detail}").format(detail=detail)
        st.error(detail)
        return
    for name in list(st.session_state.keys()):
        if name.startswith(f"cfg_{prefix}_"):
            st.session_state.pop(name, None)
    env_prefix = "LLM" if is_llm else "EMBEDDING"
    saved = _persist_config({
        f"{env_prefix}_PROVIDER": provider,
        f"{env_prefix}_MODEL": model,
        f"{env_prefix}_API_KEY": key,
        ("LLM_BASE_URL" if is_llm else "EMBEDDING_API_BASE"): url,
    })
    if saved:
        st.success(success.format(detail=detail))
    else:
        st.warning(_t("本次配置已生效，但保存到本机失败。重启后将使用原配置，请检查配置内容和写入权限后重试。"))


def _api_key_input(prefix: str) -> None:
    st.text_input(
        _t("API Key"),
        type="password",
        key=f"cfg_{prefix}_api_key",
        help=_t("密钥不会回显。提供商和服务地址不变时，留空可沿用当前密钥。"),
    )


def render_model_config_panel():
    """渲染模型配置 UI 面板（LLM + Embedding）"""
    st.markdown(icon_header(_t("模型配置"), "sliders-horizontal", level=3),
                unsafe_allow_html=True)
    st.caption(_t("切换大语言模型或向量模型后点击保存，系统将自动重载相关组件。"))

    # 读取当前生效配置（来自 ctx.config 快照，否则回落到环境变量）
    active = _active_model_config()
    current_llm_provider = active['llm_provider']
    current_llm_model = active['llm_model']
    current_llm_base_url = active['llm_base_url']

    current_emb_provider = active['embedding_provider']
    current_emb_model = active['embedding_model']

    # ── LLM 配置 ──
    with st.expander(_t("── 大语言模型 (LLM) ──"), expanded=False):
        provider_labels = {k: v["label"] for k, v in LLM_PROVIDERS.items()}
        provider_keys = list(LLM_PROVIDERS.keys())
        provider_display = [provider_labels[k] for k in provider_keys]

        current_idx = provider_keys.index(current_llm_provider) if current_llm_provider in provider_keys else 0

        selected_label = st.selectbox(
            _t("提供商"),
            options=provider_display,
            index=current_idx,
            key="cfg_llm_provider",
            on_change=_provider_changed,
            args=("llm",),
        )
        selected_provider = provider_keys[provider_display.index(selected_label)]
        provider_info = LLM_PROVIDERS[selected_provider]

        # 默认模型：如果用户手动填过就用用户的，否则用提供商推荐
        same_provider = selected_provider == current_llm_provider
        if same_provider:
            default_model = current_llm_model
        else:
            default_model = provider_info["default_model"]

        st.text_input(
            _t("模型名称"),
            value=default_model,
            key="cfg_llm_model",
            help=_t("输入模型名称，如 gpt-4o、qwen-max、qwen2.5 等"),
        )

        default_url = provider_info["default_base_url"]
        active_url = current_llm_base_url if same_provider else ""
        if provider_info["needs_base_url"] or (selected_provider == "openai" and active_url):
            st.text_input(
                _t("Base URL"),
                value=active_url or default_url,
                key="cfg_llm_base_url",
                help=_t("默认：{url}").format(url=default_url or _t("（无）")),
                on_change=_clear_pending_key,
                args=("llm",),
            )
        else:
            st.caption(_t("使用官方默认 API 地址"))

        if provider_info["needs_api_key"]:
            _api_key_input("llm")
        else:
            st.caption(_t("此提供商无需 API Key"))

        save, reset = st.columns([1, 1])
        save.button(_t(" 保存并重新加载 LLM"), use_container_width=True, type="primary",
                    key="btn_save_llm", on_click=_submit_model, args=("llm",))
        reset.button(_t("恢复默认 LLM 配置"), use_container_width=True, key="btn_reset_llm",
                     on_click=_submit_model, args=("llm",), kwargs={"reset": True})

    st.markdown("")

    # ── Embedding 配置 ──
    with st.expander(_t("── 向量模型 (Embedding) ─"), expanded=False):
        emb_provider_labels = {k: v["label"] for k, v in EMBEDDING_PROVIDERS.items()}
        emb_provider_keys = list(EMBEDDING_PROVIDERS.keys())
        emb_provider_display = [emb_provider_labels[k] for k in emb_provider_keys]

        current_emb_idx = emb_provider_keys.index(current_emb_provider) if current_emb_provider in emb_provider_keys else 0

        selected_emb_label = st.selectbox(
            _t("提供商"),
            options=emb_provider_display,
            index=current_emb_idx,
            key="cfg_emb_provider",
            on_change=_provider_changed,
            args=("emb",),
        )
        selected_emb_provider = emb_provider_keys[emb_provider_display.index(selected_emb_label)]
        emb_provider_info = EMBEDDING_PROVIDERS[selected_emb_provider]

        same_emb_provider = selected_emb_provider == current_emb_provider
        if same_emb_provider:
            emb_default_model = current_emb_model
        else:
            emb_default_model = emb_provider_info["default_model"]

        st.text_input(
            _t("模型名称"),
            value=emb_default_model,
            key="cfg_emb_model",
            help=_t("输入 Embedding 模型名称，如 text-embedding-v3、nomic-embed-text 等"),
        )

        if emb_provider_info["needs_api_key"]:
            _api_key_input("emb")
        else:
            st.caption(_t("此提供商无需 API Key（本地模型）"))

        save, reset = st.columns([1, 1])
        save.button(_t("保存并重新加载 Embedding"), use_container_width=True, type="primary",
                    key="btn_save_emb", on_click=_submit_model, args=("emb",))
        reset.button(_t("↩恢复默认 Embedding 配置"), use_container_width=True, key="btn_reset_emb",
                     on_click=_submit_model, args=("emb",), kwargs={"reset": True})
