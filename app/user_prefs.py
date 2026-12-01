"""用户界面偏好（夜间模式 / 语言）持久化。

存项目根 `.datatalk_prefs.json`（不进版本库语义，随工作区走）：
- lang: "zh" | "en"
- dark: bool
"""
import json
from pathlib import Path

from loguru import logger

PREFS_FILE = Path(__file__).resolve().parent.parent / ".datatalk_prefs.json"

_DEFAULTS = {"lang": "zh", "dark": False}


def load_prefs() -> dict:
    """读取本地偏好；文件缺失/损坏时回落默认。"""
    try:
        if PREFS_FILE.exists():
            data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
            return {
                "lang": data.get("lang") if data.get("lang") in ("zh", "en") else "zh",
                "dark": bool(data.get("dark")),
            }
    except Exception as e:  # noqa: BLE001 - 偏好文件损坏不应影响启动
        logger.warning(f"读取界面偏好失败，使用默认值：{e}")
    return dict(_DEFAULTS)


def save_prefs(lang: str | None = None, dark: bool | None = None) -> None:
    """写回偏好文件；失败仅记日志不影响界面。"""
    current = load_prefs()
    if lang in ("zh", "en"):
        current["lang"] = lang
    if dark is not None:
        current["dark"] = bool(dark)
    try:
        PREFS_FILE.write_text(
            json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"保存界面偏好失败：{e}")


def apply_prefs_to_session(st_module) -> None:
    """启动时把持久化偏好灌入 session_state（不覆盖本会话已有值）。"""
    prefs = load_prefs()
    if "ui_lang" not in st_module.session_state:
        st_module.session_state.ui_lang = prefs["lang"]
    if "theme_dark" not in st_module.session_state:
        st_module.session_state.theme_dark = prefs["dark"]
