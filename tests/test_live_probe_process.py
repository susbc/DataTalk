"""在进程边界测试超时、取消、崩溃、凭据隔离和名额回收，不访问外部数据库。"""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep

import pytest

from core.live_db import DatabaseConfigStore, LiveDbError, LiveDbManager, probe
from core.live_db.manager import LiveDbProbeBusy, LiveDbProbeTimeout, ProbeRequest
from core.utils.deadline import DeadlineRunner

TARGET = "live:sqlite:local"


@pytest.fixture
def local(tmp_path, monkeypatch):
    database = tmp_path / "测试库 #1.db"
    database.touch()
    store = DatabaseConfigStore(tmp_path / "config.json")
    store.save(dict(id="local", name="local", dialect="sqlite", database=str(database)), tested=True)
    manager = LiveDbManager(environ={}, connection_store=store)
    monkeypatch.setattr("core.live_db.manager._probe_calls", DeadlineRunner("test-isolated-probe", 4))
    try:
        yield manager
    finally:
        manager.dispose()


def _check(manager, request=None):
    revision = manager.target_revision(TARGET)
    if request is None:
        return manager.check_target_connection(TARGET, expected_revision=revision)
    with request.activate():
        return manager.check_target_connection(TARGET, expected_revision=revision)


def _until(condition, timeout):
    end = monotonic() + timeout
    while not condition() and monotonic() < end:
        sleep(0.01)
    assert condition()


@pytest.mark.parametrize("cancel", [False, True])
def test_four_permanently_blocked_processes_are_reaped_and_all_slots_reusable(local, tmp_path, monkeypatch, cancel):
    # 模拟完全不实现超时、永不返回的驱动。标记只记录进程号，不含连接信息。
    script = tmp_path / "blocked.py"
    script.write_text("""
import os, sys, threading
from pathlib import Path
sys.stdout.buffer.write(b"R")
sys.stdout.flush()
sys.stdin.buffer.readline()
sys.stdout.buffer.write(b"C")
sys.stdout.flush()
assert sys.stdin.buffer.read(1) == b"Y"
Path(__file__).with_name(str(os.getpid()) + ".ready").touch()
threading.Event().wait()
""", encoding="utf-8")
    workers = []
    launch = probe._start_worker

    def capture():
        worker = launch()
        workers.append(worker)
        return worker

    monkeypatch.setattr(probe, "_start_worker", capture)
    key = local.legacy_target_catalog().probe_keys[TARGET]
    with ThreadPoolExecutor(max_workers=4) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(probe, "_command", lambda: [sys.executable, "-I", "-B", str(script)])
            end = monotonic() + (5 if cancel else 1.5)
            requests = [ProbeRequest(end, key) for _ in range(4)]
            jobs = [pool.submit(_check, local, request) for request in requests]
            _until(lambda: len(list(tmp_path.glob("*.ready"))) == 4, 2)
            assert len(workers) == 4 and all(worker.poll() is None for worker in workers)
            with pytest.raises(LiveDbProbeBusy):
                _check(local)
            if cancel:
                for request in requests:
                    request.cancelled.set()
            for job in jobs:
                with pytest.raises(LiveDbProbeTimeout):
                    job.result(timeout=2.5)
            _until(lambda: all(worker.poll() is not None for worker in workers), 1)

        # 同时占用回收的 4 个名额，走真正的 SQLite 子进程。
        gate = Barrier(4, timeout=4)

        def start_together():
            gate.wait()
            return launch()

        monkeypatch.setattr(probe, "_start_worker", start_together)
        checks = [pool.submit(_check, local) for _ in range(4)]
        for job in checks:
            job.result(timeout=6)


@pytest.mark.parametrize("code, error", [
    ("raise RuntimeError('private-driver-error')", LiveDbError),
    ("import sys; print('R', end='', flush=True); sys.stdin.buffer.readline(); print('S')", LiveDbError),
    ("import sys; print('R', end='', flush=True); sys.stdin.buffer.readline(); print('T')", LiveDbProbeTimeout),
    ("import time; time.sleep(60)", LiveDbProbeTimeout),
])
def test_worker_failure_is_sanitized_and_never_reports_success(local, monkeypatch, code, error, capfd):
    monkeypatch.setattr(probe, "_command", lambda: [sys.executable, "-I", "-B", "-c", code])
    request = ProbeRequest(monotonic() + 1, local.legacy_target_catalog().probe_keys[TARGET])
    with pytest.raises(error) as caught:
        _check(local, request)
    assert type(caught.value) is error
    out, err = capfd.readouterr()
    assert "private-driver-error" not in out + err + str(caught.value)


def test_worker_does_not_receive_application_secrets_or_target_in_command_line(local, monkeypatch):
    monkeypatch.setenv("LIVE_DB_MYSQL_URL", "private-unrelated-connection")
    monkeypatch.setenv("LLM_API_KEY", "private-model-key")
    start = subprocess.Popen
    calls = []

    def capture(command, **kwargs):
        calls.append((command, kwargs))
        return start(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", capture)
    _check(local)
    (command, kwargs), = calls
    assert "LIVE_DB_MYSQL_URL" not in kwargs["env"] and "LLM_API_KEY" not in kwargs["env"]
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["stdin"] == kwargs["stdout"] == subprocess.PIPE
    assert TARGET not in repr(command) and "测试库" not in repr(command)


def test_packaged_worker_route_bypasses_desktop_startup(local, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(sys, "frozen", True, raising=False)
        assert probe._command() == [sys.executable, "--live-db-probe"]
    launcher = Path(__file__).resolve().parents[1] / "launcher.py"
    monkeypatch.setattr(probe, "_command", lambda: [sys.executable, "-B", str(launcher), "--live-db-probe"])
    _check(local)


def test_packaged_hook_dispatches_before_third_party_imports(local, monkeypatch):
    hook = Path(__file__).resolve().parents[1] / "packaging" / "pyi_rth_live_probe.py"
    code = (
        "import runpy,sys; sys.frozen=True; "
        "sys.modules['nltk']=sys.modules['streamlit']=sys.modules['config']=None; "
        f"runpy.run_path({str(hook)!r}); raise RuntimeError('worker did not exit')"
    )
    monkeypatch.setattr(probe, "_command", lambda: [sys.executable, "-B", "-c", code, "--live-db-probe"])
    _check(local)


@pytest.mark.parametrize("args", [[], ["-c", "pass"], ["--live-db-probe", "extra"]])
def test_packaged_hook_leaves_other_invocations_alone(monkeypatch, args):
    import runpy

    hook = Path(__file__).resolve().parents[1] / "packaging" / "pyi_rth_live_probe.py"
    monkeypatch.setattr(sys, "argv", ["app", *args])
    assert "worker_main" not in runpy.run_path(str(hook))
