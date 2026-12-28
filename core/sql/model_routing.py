"""同一台本机 Ollama 上的请求级路由。禁止下载模型或切换服务地址。"""

from __future__ import annotations

from copy import copy
from urllib.parse import urlsplit

import requests

from ..utils.deadline import remaining_seconds

SMALL = "gemma4:E4B"
LARGE = "gemma4:26b"


def eligible(model):
    if str(getattr(model, "model", "")).casefold() != SMALL.casefold():
        return False
    if callable(getattr(type(model), "with_sql_model", None)):
        return True
    if getattr(model, "_llm_type", None) != "ollama-chat":
        return False
    uri = urlsplit(model.base_url)
    return (
        uri.scheme in {"http", "https"}
        and uri.hostname in {"127.0.0.1", "::1", "localhost"}
        and not (uri.username or uri.password or uri.query or uri.fragment)
        and uri.path in {"", "/"}
    )


def upgrade(chain):
    """只对确认可用且仍有预算的本机模型创建副本，原链可供其他请求继续使用。"""
    try:
        model = chain.llm
        seconds = remaining_seconds()
        if not eligible(model) or (seconds is not None and seconds < 20):
            return
        if callable(getattr(type(model), "with_sql_model", None)):
            target = model.with_sql_model(LARGE)
        else:
            with requests.Session() as session:
                session.trust_env = False
                tags = session.get(
                    model.base_url.rstrip("/") + "/api/tags", timeout=0.5, allow_redirects=False
                )
                if tags.status_code != 200 or not any(
                    m.get("name") == LARGE for m in tags.json()["models"]
                ):
                    return
            clone = getattr(model, "model_copy", None) or model.copy
            target = clone(update={"model": LARGE})
        if target is not None and target is not model and target.model == LARGE:
            backup = copy(chain)
            backup.llm = target
            return backup
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError, OSError):
        return


def needs_large(goal):
    """多层统计、跨角色或组合筛选才值得直接使用大模型。"""
    # 连接多时，额外模型也可能误加快照日等式。只凭连接数或单层统计不升级。
    if not goal or goal.complexity < 4:
        return False
    return len(goal.layers) > 1 or bool({"weighted", "bounds", "prior"} & set(goal.checks))
