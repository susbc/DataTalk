"""图谱构建和说明草拟共用的已生效模型配置。"""
from app.model_config import _active_model_config
from core.provider_catalog import LLM_PROVIDERS, provider_requires_api_key


def active_graph_model() -> tuple[dict, str]:
    settings = _active_model_config()
    provider = (settings.get("llm_provider") or "").strip().lower()
    if provider == "local":
        provider = "ollama"
    model = (settings.get("llm_model") or "").strip()
    if provider not in LLM_PROVIDERS or not model:
        return {}, "model"
    entry = LLM_PROVIDERS[provider]
    url = (settings.get("llm_base_url") or "").strip() or entry["default_base_url"]
    options = dict(provider=provider, model=model, base_url=url or None, api_key=None)
    if provider_requires_api_key(LLM_PROVIDERS, provider):
        options["api_key"] = (settings.get("llm_api_key") or "").strip()
        if not options["api_key"]:
            return options, "api_key"
    if entry["needs_base_url"] and not url:
        return options, "base_url"
    return options, ""
