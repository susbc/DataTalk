"""连接检测子进程的生命周期。只有父进程负责并发名额和检测截止时间。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import Future, wait
from contextvars import copy_context
from pathlib import Path
from threading import Thread
from time import monotonic


def _command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--live-db-probe"]
    return [sys.executable, "-I", "-B", str(Path(__file__).with_name("probe_worker.py"))]


def _start_worker() -> subprocess.Popen:
    # 保留系统动态库、证书、驱动和打包运行环境，不传应用中的其他数据库和模型凭据。
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("LIVE_DB_", "LLM_", "NEO4J_", "EMBEDDING_"))}
    return subprocess.Popen(
        _command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=env, close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _exchange(process: subprocess.Popen, target: dict, revalidate) -> None:
    with process.stdin as writer, process.stdout as reader:
        if reader.read(1) != b"R":
            raise ValueError("检测进程启动失败")
        revalidate()
        writer.write(json.dumps(target).encode("ascii") + b"\n")
        writer.flush()
        for expected in (b"C", b"S"):
            status = reader.read(1)
            if status == b"T":
                raise TimeoutError
            if status != expected:
                raise ValueError("检测进程未完成查询")
            if status == b"C":
                revalidate()
                writer.write(b"Y")
                writer.flush()
    if process.wait(timeout=max(0, target["deadline"] - monotonic())) != 0:
        raise ValueError("检测进程异常退出")


def run_isolated_probe(target: dict, *, check_time, revalidate) -> None:
    """监控线程不读写管道。即使驱动或管道永久阻塞，也能终止本次检测。"""
    check_time()
    process = _start_worker()
    result = Future()

    def communicate() -> None:
        try:
            _exchange(process, target, revalidate)
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(None)

    try:
        Thread(target=copy_context().run, args=(communicate,), name="datatalk-probe-pipe", daemon=True).start()
        while not result.done():
            check_time()
            wait((result,), timeout=min(0.025, max(0, target["deadline"] - monotonic())))
        result.result()
        check_time()
    finally:
        if process.poll() is None:
            process.kill()
            # 不对异常的系统进程状态无限等待，正常情况下 wait 立即回收已终止的子进程。
            process.wait(timeout=0.5)
