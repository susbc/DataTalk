"""在独立进程中启动、恢复或审批恢复 E1 工作流；供真实 SIGKILL 故障注入使用。"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.workflow.operation_graph import ReliableOperationRunner, ReliableOperationState
from core.workflow.postgres import AuthorizedPostgresSaver, WorkflowThreadStore, make_runtime_pool
from core.workflow.reliability import BusinessStateStore, HttpExternalOperationGateway


def role_dsn(dsn: str, role: str) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "127.0.0.1"
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme, f"{role}@{host}{port}", parts.path, parts.query, parts.fragment))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", default=os.environ.get("E1_POSTGRESQL_DSN", ""))
    parser.add_argument("--schema", required=True)
    parser.add_argument("--external-base-url", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--action", choices=["start", "resume", "recover"], required=True)
    args = parser.parse_args()
    if not args.dsn:
        raise SystemExit("需要 --dsn 或 E1_POSTGRESQL_DSN")
    state = ReliableOperationState(**json.loads(Path(args.state_file).read_text(encoding="utf-8")))
    app_pool = make_runtime_pool(role_dsn(args.dsn, "datatalk_e1_app"), schema=args.schema)
    saver = AuthorizedPostgresSaver.from_dsn(
        role_dsn(args.dsn, "datatalk_e1_checkpoint"), schema=args.schema
    )
    try:
        runner = ReliableOperationRunner(
            checkpointer=saver, business_store=BusinessStateStore(app_pool),
            gateway=HttpExternalOperationGateway(args.external_base_url),
            thread_store=WorkflowThreadStore(app_pool), retry_delay_seconds=0.01,
        )
        if args.action == "start":
            result = runner.start(state)
        elif args.action == "resume":
            result = runner.resume(state, approval_id=state["approval_id"])
        else:
            result = runner.recover(state)
        print(json.dumps({
            "worker_pid": os.getpid(), "action": args.action, "status": result.status,
            "state": result.state, "interrupt": result.interrupt,
        }, ensure_ascii=False, default=str), flush=True)
    finally:
        saver.close()
        app_pool.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
