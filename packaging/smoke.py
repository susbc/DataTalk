"""Start the installed application and query the bundled SQLite seed data."""

from pathlib import Path
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request

TIMEOUT = 240  # 冻结首启需导入 faiss/sklearn/streamlit 等重依赖

if len(sys.argv) != 2:
    sys.exit("Usage: python smoke.py <installed executable or AppImage>")
exe = str(Path(sys.argv[1]).absolute())
is_appimage = exe.endswith(".AppImage")
if not os.path.exists(exe):
    sys.exit(f"SMOKE FAIL: artifact not found: {exe}")


def launch(command, log_path):
    with open(log_path, "wb") as log:
        return subprocess.Popen(
            command, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )

def stop(proc):
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], check=False)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(timeout=10)

def tail_log(log_path, n=40):
    try:
        with open(log_path, "rb") as f:
            return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-n:])
    except OSError:
        return "<no log>"

def logged_port(log_path):
    try:
        with open(log_path, "rb") as f:
            m = re.search(rb"http://127\.0\.0\.1:(\d+)", f.read())
        return int(m.group(1)) if m else None
    except OSError:
        return None

def health(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=3) as r:
            return r.status == 200 and r.read().decode().strip() == "ok"
    except Exception:
        return False

def wait_port(proc, log_path, deadline):
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None
        port = logged_port(log_path)
        if port:
            return port
        time.sleep(1)
    return None

command = [exe]
log_path = "smoke-server.log"
mode = "direct"
is_linux = sys.platform.startswith("linux")
proc = launch(command, log_path)
try:
    port = wait_port(proc, log_path, time.monotonic() + TIMEOUT)
    if port is None and is_appimage and proc.poll() is not None:
        print(f"AppImage direct launch exited {proc.returncode}\n{tail_log(log_path)}", flush=True)
        stop(proc)
        command = [exe, "--appimage-extract-and-run"]
        log_path = "smoke-server-extracted.log"
        mode = "extract-and-run"
        proc = launch(command, log_path)
        port = wait_port(proc, log_path, time.monotonic() + TIMEOUT)
    if port is None and not is_linux:
        # 没有控制台日志时，在全新 runner 上扫描默认端口范围。
        deadline = time.monotonic() + 60
        while port is None and time.monotonic() < deadline and proc.poll() is None:
            for p in range(8501, 8511):
                if health(p):
                    port = p
                    break
            if port is None:
                time.sleep(2)
    if port is None:
        sys.exit(f"SMOKE FAIL: no port detected ({mode}, exit={proc.poll()})\n{tail_log(log_path)}")

    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline and not health(port):
        if proc.poll() is not None:
            sys.exit(f"SMOKE FAIL: artifact exited {proc.returncode}\n{tail_log(log_path)}")
        time.sleep(2)
    if not health(port):
        sys.exit(f"SMOKE FAIL: health not ok on port {port}\n{tail_log(log_path)}")

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=15) as r:
        body = r.read().decode("utf-8", "replace")
        if r.status != 200 or "streamlit" not in body.lower():
            sys.exit(f"SMOKE FAIL: home status={r.status}")
    print(f"SMOKE OK: health=ok home=200 port={port} mode={mode}", flush=True)
finally:
    stop(proc)

# --- 冻结态 SQLite 直查探针（无 LLM）：launcher 的 multiprocessing -c
# 拦截在冻结环境内执行 Python，对 bundled 种子库做只读 COUNT 查询 ---
probe = (
    "import config\n"
    "import os\n"
    "expected = os.getenv('DATATALK_EXPECTED_VERSION')\n"
    "assert not expected or config.APP_VERSION == expected, config.APP_VERSION\n"
    "from core.history.sqlite_client import SQLiteClient\n"
    "c = SQLiteClient(config.SQLITE_PATH)\n"
    "assert c.connect(), 'sqlite connect failed'\n"
    "n = c.execute_query('SELECT COUNT(*) AS n FROM sql_generation_history', "
    "raise_on_error=True)[0]['n']\n"
    "assert n > 0, 'history seed empty'\n"
    "b = c.execute_query('SELECT COUNT(*) AS n FROM transaction_record', "
    "raise_on_error=True)[0]['n']\n"
    "assert b > 0, 'business seed empty'\n"
    "import tempfile, time\n"
    "from pathlib import Path\n"
    "from core.live_db import DatabaseConfigStore, LiveDbManager\n"
    "with tempfile.TemporaryDirectory() as root:\n"
    "    store = DatabaseConfigStore(Path(root) / 'connections.json')\n"
    "    store.save(dict(id='seed', name='seed', dialect='sqlite', database=config.SQLITE_PATH), tested=True)\n"
    "    manager = LiveDbManager(environ={}, connection_store=store)\n"
    "    target = 'live:sqlite:seed'\n"
    "    started = time.monotonic()\n"
    "    manager.check_target_connection(target, expected_revision=manager.target_revision(target))\n"
    "    print('FROZEN_CONNECTION_OK seconds=%.3f' % (time.monotonic() - started))\n"
    "    manager.dispose()\n"
    "print('FROZEN_SQLITE_OK history_rows=%s business_rows=%s' % (n, b))\n"
)
r = subprocess.run([*command, "-c", probe], capture_output=True, timeout=300)
sys.stdout.write(r.stdout.decode("utf-8", "replace"))
sys.stderr.write(r.stderr.decode("utf-8", "replace"))
if r.returncode != 0 or b"FROZEN_SQLITE_OK" not in r.stdout:
    print(f"SMOKE FAIL: frozen sqlite probe exit={r.returncode}", flush=True)
    sys.exit(1)
print("SMOKE OK: frozen sqlite probe passed", flush=True)
