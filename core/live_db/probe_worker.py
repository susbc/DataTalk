"""一次性连接探测。通过父进程的私有管道接收单个目标，不接受 SQL。"""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from threading import Timer
from time import monotonic


def run_driver(target: dict, *, check_time, revalidate) -> None:
    """驱动加载、登录、读取、关闭及连接池销毁都只在子进程内执行。"""
    from core.live_db.connections import check_connection_query, create_connection_engine, create_server_probe_engine
    from core.live_db.manager import LiveDbManager
    from core.live_db.registry import parse_live_target

    check_time()
    database_id = target["id"]
    dialect, name = parse_live_target(database_id)
    config = target["config"]
    # 启动期间 SQLite 文件或驱动配置文件可能被替换。
    revision = LiveDbManager._revision(database_id, config, named=name is not None)
    if revision != target["revision"]:
        raise ValueError("检测目标已改变")
    check_time()
    timeout = max(1, math.ceil(target["deadline"] - monotonic()))
    if name is not None:
        engine = create_connection_engine(config, sqlite_read_only=True, probe_timeout=timeout)
    else:
        engine = create_server_probe_engine(config["url"], timeout)
    try:
        check_time()
        with engine.connect() as connection:
            try:
                check_time()
                # 登录后再次由持有配置的父进程核验，未确认前不得发出查询。
                revalidate()
                check_time()
                check_connection_query(connection, dialect, check_time=check_time)
            except TimeoutError:
                connection.invalidate()
                raise
    finally:
        engine.dispose()


def _pipe(stream, fd: int):
    if stream is not None:
        return stream.buffer
    # Windows 无控制台的冻结应用可能没有 sys.stdin/stdout，但 Popen 显式传了管道句柄。
    if os.name == "nt":
        import _winapi
        import msvcrt

        handle = _winapi.GetStdHandle(-10 if fd == 0 else -11)
        flags = os.O_RDONLY if fd == 0 else os.O_WRONLY
        return os.fdopen(msvcrt.open_osfhandle(handle, flags | os.O_BINARY), "rb" if fd == 0 else "wb")
    return os.fdopen(fd, "rb" if fd == 0 else "wb")


def worker_main() -> int:
    """协议只返回固定标记和退出码，不回传驱动异常、服务器响应或连接串。"""
    try:
        from core.live_db.manager import _probe_timed_out

        reader = _pipe(sys.stdin, 0)
        writer = _pipe(sys.stdout, 1)

        def send(message: bytes) -> None:
            writer.write(message)
            writer.flush()

        send(b"R")
        target = json.loads(reader.readline())
        # 正常由父进程强制回收。应用意外退出时，子进程也有独立的退出时限。
        watchdog = Timer(max(0, target["deadline"] - monotonic()) + 1, os._exit, args=(1,))
        watchdog.daemon = True
        watchdog.start()

        def check_time() -> None:
            if monotonic() >= target["deadline"]:
                raise TimeoutError

        def revalidate() -> None:
            send(b"C")
            if reader.read(1) != b"Y":
                raise TimeoutError

        try:
            run_driver(target, check_time=check_time, revalidate=revalidate)
            check_time()
        except Exception as exc:
            send(b"T" if _probe_timed_out(exc) else b"F")
            return 1
        send(b"S")
        return 0
    except BaseException:
        return 1


if __name__ == "__main__":
    # -I 不从当前工作目录加载模块，也不改变驱动解析相对路径时的工作目录。
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    raise SystemExit(worker_main())
