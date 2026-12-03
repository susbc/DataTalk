"""E1 独立 HTTP 幂等外部测试服务（非 A2A Server）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def canonical_hash(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def prepare_external_schema(dsn: str, schema: str) -> None:
    conn = psycopg.connect(dsn, autocommit=True)
    try:
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS external_operation (
                operation text NOT NULL,
                idempotency_key text NOT NULL,
                external_operation_id text NOT NULL UNIQUE,
                request_payload_sha256 text NOT NULL,
                result jsonb NOT NULL,
                attempt_count integer NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (operation, idempotency_key)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS external_attempt (
                attempt_id bigserial PRIMARY KEY,
                operation text NOT NULL,
                idempotency_key text NOT NULL,
                outcome text NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now()
            )
        """)
    finally:
        conn.close()


class ExternalService(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, *, dsn: str, schema: str):
        super().__init__(address, handler)
        self.dsn = dsn
        self.schema = schema


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stdout.write(json.dumps({"event": "http", "message": fmt % args}) + "\n")
        sys.stdout.flush()

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok", "pid": os.getpid()})
            return
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "operations":
            self._json(404, {"error": "not_found"})
            return
        operation, key = unquote(parts[1]), unquote(parts[2])
        conn = psycopg.connect(self.server.dsn, autocommit=True, row_factory=dict_row)
        try:
            conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(self.server.schema)))
            row = conn.execute(
                "SELECT * FROM external_operation WHERE operation=%s AND idempotency_key=%s",
                (operation, key),
            ).fetchone()
            if not row:
                self._json(404, {"error": "not_found"})
            else:
                self._json(200, self._receipt(row))
        finally:
            conn.close()

    def do_POST(self):
        if self.path != "/execute":
            self._json(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length))
            operation = str(body["operation"])
            key = str(body["idempotency_key"])
            payload = dict(body["request_payload"])
            request_hash = str(body["request_payload_sha256"])
            if canonical_hash(payload) != request_hash:
                self._json(400, {"error": "hash_mismatch"})
                return
        except Exception:
            self._json(400, {"error": "invalid_request"})
            return

        behavior = str(payload.get("test_behavior") or "normal")
        conn = psycopg.connect(self.server.dsn, autocommit=False, row_factory=dict_row)
        disconnect = False
        try:
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(self.server.schema)))
            existing = conn.execute(
                "SELECT * FROM external_operation WHERE operation=%s AND idempotency_key=%s FOR UPDATE",
                (operation, key),
            ).fetchone()
            if existing:
                if existing["request_payload_sha256"] != request_hash:
                    conn.rollback()
                    self._json(409, {"error": "idempotency_conflict"})
                    return
                conn.execute(
                    "INSERT INTO external_attempt (operation,idempotency_key,outcome) VALUES (%s,%s,'replayed')",
                    (operation, key),
                )
                conn.commit()
                self._json(200, self._receipt(existing))
                return
            conn.execute(
                "INSERT INTO external_attempt (operation,idempotency_key,outcome) VALUES (%s,%s,'attempt')",
                (operation, key),
            )
            attempts = conn.execute(
                "SELECT COUNT(*) AS n FROM external_attempt WHERE operation=%s AND idempotency_key=%s AND outcome='attempt'",
                (operation, key),
            ).fetchone()["n"]
            if behavior == "flaky_2" and attempts <= 2:
                conn.commit()
                self._json(503, {"error": "retryable_not_executed"})
                return
            external_id = f"external-{uuid.uuid4().hex}"
            result = {
                "service": "e1-http-idempotent-service",
                "echo": {k: v for k, v in payload.items() if k != "test_behavior"},
            }
            row = {
                "operation": operation, "idempotency_key": key,
                "external_operation_id": external_id,
                "request_payload_sha256": request_hash,
                "result": result, "attempt_count": attempts,
            }
            conn.execute(
                """INSERT INTO external_operation
                   (operation,idempotency_key,external_operation_id,request_payload_sha256,result,attempt_count)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (operation, key, external_id, request_hash, Jsonb(result), attempts),
            )
            conn.commit()
            if behavior == "disconnect":
                disconnect = True
            else:
                self._json(200, self._receipt(row))
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if disconnect:
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection.close()

    @staticmethod
    def _receipt(row) -> dict:
        return {
            "operation": row["operation"], "idempotency_key": row["idempotency_key"],
            "external_operation_id": row["external_operation_id"],
            "request_payload_sha256": row["request_payload_sha256"],
            "result": row["result"], "attempt_count": row["attempt_count"],
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", default=os.environ.get("E1_POSTGRESQL_DSN", ""))
    parser.add_argument("--schema", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if not args.dsn:
        raise SystemExit("需要 --dsn 或 E1_POSTGRESQL_DSN")
    prepare_external_schema(args.dsn, args.schema)
    server = ExternalService(("127.0.0.1", args.port), Handler, dsn=args.dsn, schema=args.schema)
    print(json.dumps({"event": "ready", "pid": os.getpid(), "port": args.port, "schema": args.schema}), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
