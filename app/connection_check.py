"""活体连接的后台检测。工作线程不读写 Streamlit 状态，也不触发页面更新。"""
import time
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import Thread

from app.database_catalog import ConnectionCheck, ProbeKey
from core.live_db.manager import PROBE_TIMEOUT_SECONDS, LiveDbProbeBusy, LiveDbProbeTimeout, ProbeRequest

_SWITCH_DELAY = 0.25


def _result(status: str) -> ConnectionCheck:
    return ConnectionCheck(status, time.strftime("%Y-%m-%d %H:%M:%S"))


def _check(probe, key: ProbeKey, request: ProbeRequest, delay: float, result: Future) -> None:
    if request.cancelled.wait(delay):
        result.set_result(None)
        return
    try:
        with request.activate():
            probe(key[0], expected_revision=key[1])
        status = "连接正常"
    except LiveDbProbeBusy:
        status = "检测繁忙"
    except (LiveDbProbeTimeout, TimeoutError):
        status = "检测超时"
    except Exception:
        # 异常可能包含驱动参数，跨线程只传递固定状态和时间。
        status = "连接失败"
    result.set_result(None if request.cancelled.is_set() else _result(status))


@dataclass(eq=False)
class PendingCheck:
    owner: object = field(repr=False)
    cid: str
    key: ProbeKey = field(repr=False)
    future: Future = field(default_factory=Future, init=False)
    started: float = field(default_factory=time.monotonic, init=False)
    request: ProbeRequest = field(init=False, repr=False)
    graphs: list[dict] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.request = ProbeRequest(self.started + PROBE_TIMEOUT_SECONDS, self.key[2])

    def cancel(self) -> None:
        self.request.cancelled.set()

    def start(self, probe, *, switching: bool) -> None:
        # 只有打断前一次检测时才等用户停下。等待期间不获取数据库检测名额。
        delay = _SWITCH_DELAY if switching else 0
        thread = Thread(target=copy_context().run, args=(_check, probe, self.key, self.request, delay, self.future),
                        name="datatalk-chat-check", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            self.future.set_result(_result("检测繁忙"))

    def read(self, *, initial: bool) -> ConnectionCheck | None:
        # 本地快速连接可直接返回，慢连接只在首次渲染让出至多 20ms。
        try:
            return self.future.result(timeout=0.02 if initial else 0)
        except TimeoutError:
            # 工作线程异常退出时也要终止页面的自动刷新。
            if time.monotonic() >= self.request.deadline:
                self.cancel()
                return _result("检测繁忙" if self.request.waiting.is_set() else "检测超时")
            return None


@lru_cache(maxsize=1)
def _timer():
    from streamlit.components.v1 import declare_component
    return declare_component("connection_tick", path=str(Path(__file__).with_name("connection_tick")))


def schedule_check_update(elapsed: float) -> None:
    """Streamlit 1.29 没有定时 fragment。仅检测中发出一次延迟更新，下一轮按需续约。"""
    delay = 250 if elapsed < 0.6 else 650 if elapsed < 2 else 1000
    # 接近截止时间时合并最后两次刷新，避免刚好错过超时状态再多等一秒。
    remaining = round((PROBE_TIMEOUT_SECONDS - elapsed) * 1000)
    if remaining <= delay + 250:
        delay = max(50, remaining + 20)
    _timer()(key="chat_connection_tick", delay=delay, tick=str(time.monotonic_ns()))
