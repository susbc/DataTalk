"""本机设置文件的读改写锁和原子替换。"""

from __future__ import annotations

import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

_SETTINGS_LOCK = threading.Lock()


@contextmanager
def settings_update(path: Path):
    """在读取前加锁，直到替换成功。锁不能绑定会被替换的目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SETTINGS_LOCK:
        if os.name == "nt":
            import msvcrt

            with (path.parent / ".datatalk-settings.lock").open("a+b") as lock:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                fcntl.flock(directory_fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(directory_fd)


def replace_private_text(path: Path, content: str) -> None:
    """独立临时文件从创建起就限定权限，写入失败保留旧文件。"""
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
