"""PG-03 probes that run only after acceptance configuration is present."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import psycopg
import sqlglot
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlglot import exp

from core.a2a_agents.operations import postgres_task_stores
from core.live_db import LiveDbError, LiveDbManager
from core.live_db.deployment import PostgreSQLDeployment
from core.live_db.execution_binding import ExecutionBindingError
from core.metadata.service import MetadataService
from core.sql.validator import constrain_read_query, is_safe_read_query, validate_query_scope
from core.workflow.a2a import A2AFeatureConfig
from core.workflow.factory import WorkflowFeatureConfig
from core.workflow.mcp import MCPFeatureConfig
from core.workflow.operation_graph import ReliableOperationRunner, build_operation_state
from core.workflow.postgres import WorkflowThreadStore, make_runtime_pool
from core.workflow.reliability import BusinessStateStore
from scripts.e5.accept_pg03 import APP_DSN, APP_SCHEMA, A2A_DSN, A2A_SCHEMA, CHECKPOINT_DSN, TARGET
from scripts.e5.inventory_control_plane import A2A_TABLES, CHECKPOINT_TABLES, E0_TABLES, inventory


class CheckFailed(Exception):
    """A probe failed. Its message is a fixed non-secret reason code."""

    def __init__(self, code: str, *, evidence: dict | None = None):
        super().__init__(code)
        self.evidence = evidence


def require(condition, code: str) -> None:
    if not condition:
        raise CheckFailed(code)


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "pgcode", None)


def _denied_sql(connection, statement: str, expected: str) -> None:
    # A savepoint keeps the outer transaction usable after PostgreSQL rejects the statement.
    try:
        with connection.begin_nested():
            connection.exec_driver_sql(statement)
    except DBAPIError as error:
        require(_sqlstate(error) == expected, "UNEXPECTED_SQLSTATE")
    else:
        raise CheckFailed("STATEMENT_NOT_REJECTED")


def _elapsed(call) -> tuple[object, float]:
    start = time.perf_counter()
    return call(), round((time.perf_counter() - start) * 1000, 3)


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


ROLE_STATUS = """
    SELECT current_user, NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb),
           COALESCE((SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()), false),
           inet_server_addr() IS NULL OR inet_server_addr() <<= inet '127.0.0.0/8'
               OR inet_server_addr() = inet '::1'
    FROM pg_roles WHERE rolname=current_user
"""


async def _a2a_inventory(env) -> tuple[dict, tuple]:
    # Use the same driver and connection options that back the real A2A TaskStore.
    engine, _, _ = postgres_task_stores(env[A2A_DSN], schema=env[A2A_SCHEMA])
    try:
        async with asyncio.timeout(10), engine.begin() as connection:
            await connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            await connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            role = (await connection.exec_driver_sql(ROLE_STATUS)).one()
            version, schema_exists, tables = (await connection.execute(text("""
                SELECT current_setting('server_version_num'),
                       EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = :schema),
                       ARRAY(SELECT c.relname FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
                             WHERE n.nspname=:schema AND c.relkind IN ('r','p'))
            """), {"schema": env[A2A_SCHEMA]})).one()
    finally:
        await engine.dispose()
    present = set(tables)
    return {
        "status": "complete" if schema_exists and A2A_TABLES <= present else "gap",
        "server_version_num": version, "schema_exists": schema_exists,
        "present_expected_tables": sorted(A2A_TABLES & present),
        "missing_tables": sorted(A2A_TABLES - present), "other_table_count": len(present - A2A_TABLES),
    }, tuple(role)


def _control_plane(env) -> dict:
    targets = (
        ("app", APP_DSN, APP_SCHEMA, E0_TABLES),
        ("checkpoint", CHECKPOINT_DSN, APP_SCHEMA, CHECKPOINT_TABLES),
    )
    a2a, a2a_role = asyncio.run(_a2a_inventory(env))
    inventories = {"a2a": a2a}
    roles = {"a2a": a2a_role}
    for name, dsn, schema, tables in targets:
        inventories[name] = inventory(env[dsn], env[schema], tables, approvals=name == "app")
        with psycopg.connect(env[dsn], connect_timeout=5) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            roles[name] = conn.execute(ROLE_STATUS).fetchone()
    for name, role in roles.items():
        require(role is not None and role[1], "CONTROL_PLANE_ROLE_NOT_RESTRICTED")
        inventories[name]["tls"] = role[2]
        require(role[2] or role[3], "CONTROL_PLANE_TLS_REQUIRED")
    require(len({role[0] for role in roles.values()}) == len(roles), "CONTROL_PLANE_ROLES_NOT_DISTINCT")
    if not all(item["status"] == "complete" for item in inventories.values()):
        raise CheckFailed("CONTROL_PLANE_GAP", evidence={"inventory": inventories})
    return {"roles_distinct": True, "inventory": inventories}


def _target_catalog(manager, config, approved) -> dict:
    with manager._connection("postgresql", tenant_id=config.tenant_id) as (conn, schema):
        sample = conn.execute(text("""
            SELECT c.oid, owner.rolname = :migration_role AS migration_is_owner,
                   NOT pg_has_role(c.relowner, 'MEMBER') AS runtime_is_not_owner,
                   has_table_privilege(c.oid, 'SELECT') AS runtime_can_read,
                   NOT has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') AS runtime_no_writes
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_roles owner ON owner.oid=c.relowner
            WHERE n.nspname=:schema AND c.relname=:table AND c.relkind IN ('r','p')
        """), {
            "migration_role": approved["migration_role"], "schema": schema,
            "table": approved["sample_table"],
        }).mappings().one_or_none()
        require(sample is not None and all((
            sample["migration_is_owner"], sample["runtime_is_not_owner"],
            sample["runtime_can_read"], sample["runtime_no_writes"],
        )), "TARGET_SAMPLE_ROLE_OR_GRANTS")
        denied = conn.execute(text("""
            SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                           WHERE n.nspname=:schema AND c.relname=:table AND c.relkind IN ('r','p'))
        """), {"schema": approved["denied_schema"], "table": approved["denied_table"]}).scalar_one()
        require(denied, "DENIED_TABLE_NOT_PRESENT")
        quote = conn.dialect.identifier_preparer.quote_identifier
        sample_table = f'{quote(schema)}.{quote(approved["sample_table"])}'
        denied_table = f'{quote(approved["denied_schema"])}.{quote(approved["denied_table"])}'
        _denied_sql(conn, f"DELETE FROM {sample_table} WHERE FALSE", "25006")
        _denied_sql(conn, f"SELECT 1 FROM {denied_table} LIMIT 0", "42501")
        counters = conn.execute(text("""
            SELECT (SELECT count(*) FROM pg_constraint WHERE conrelid=:oid) AS constraint_count,
                   (SELECT count(*) FROM pg_index WHERE indrelid=:oid AND indisvalid) AS index_count,
                   (SELECT count(*) FROM pg_attribute WHERE attrelid=:oid
                       AND attnum > 0 AND NOT attisdropped) AS column_count,
                   current_setting('server_version_num')::integer AS server_version_num,
                   COALESCE((SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()), false) AS tls,
                   current_setting('transaction_read_only')='on' AS transaction_read_only
        """), {"oid": sample["oid"]}).mappings().one()
        remote = config.connection_url().host not in {None, "localhost", "127.0.0.1", "::1"}
        require(counters["transaction_read_only"] and (not remote or counters["tls"]), "TARGET_TLS_OR_READ_ONLY")
    return {
        **dict(counters), "migration_runtime_separated": True, "restricted_runtime_preflight": True,
        "write_denial_sqlstate": "25006", "out_of_scope_read_sqlstate": "42501",
    }


APPROVED_FUNCTIONS = {"AVG", "CAST", "COALESCE", "COUNT", "MAX", "MIN", "NULLIF", "SUM"}


def _approved_query(query: str, *, schema: str, allowed: list[str], max_rows: int, join: bool) -> str:
    require(is_safe_read_query(query, dialect="postgres"), "UNSAFE_BUSINESS_SELECT")
    statement = sqlglot.parse_one(query, read="postgres")
    require(all(
        not isinstance(function, exp.Anonymous) and function.sql_name() in APPROVED_FUNCTIONS
        for function in statement.find_all(exp.Func)
    ), "UNAPPROVED_FUNCTION")
    require(not join or statement.find(exp.Join) is not None, "JOIN_PROBE_REQUIRES_JOIN")
    scope = validate_query_scope(query, allowed_tables=allowed, allowed_schemas=[schema], dialect="postgres")
    require(scope["valid"] and scope["tables"], "BUSINESS_SELECT_OUT_OF_SCOPE")
    return constrain_read_query(query, max_rows=max_rows, dialect="postgres")


def _query_probes(manager, config, approved) -> dict:
    schema = manager.get_schema(
        "postgresql", max_tables=None, include_columns=False, tenant_id=config.tenant_id,
    )
    allowed = [table["table_name"] for table in schema["tables"]]
    maximum = approved["max_rows"]
    reports = {}
    quote_sql = {}
    for name, is_join in (("business_select", False), ("business_join", True)):
        query = _approved_query(
            approved[name], schema=config.schema, allowed=allowed, max_rows=maximum, join=is_join,
        )
        # Hash each result row inside PostgreSQL so projection values are evaluated and
        # compared without returning data rows or retaining hashes in the report.
        quote_sql[name] = (
            "SELECT pg_catalog.array_agg(pg_catalog.md5(pg_catalog.row_to_json(pg03_sample)::text)) "
            f"FROM ({query}) AS pg03_sample"
        )

    def read_query(query):
        with manager._connection("postgresql", tenant_id=config.tenant_id) as (connection, schema):
            quoted_schema = connection.dialect.identifier_preparer.quote_identifier(schema)
            connection.exec_driver_sql(f"SET LOCAL search_path TO pg_catalog, {quoted_schema}")
            return connection.exec_driver_sql(query).one()

    for name, query in quote_sql.items():
        manager.dispose()
        (cold_hashes,), cold_ms = _elapsed(lambda: read_query(query))
        (warm_hashes,), warm_ms = _elapsed(lambda: read_query(query))
        with ThreadPoolExecutor(max_workers=approved["concurrency"]) as pool:
            parallel, parallel_ms = _elapsed(
                lambda: list(pool.map(read_query, [query] * approved["concurrency"])),
            )
        comparable = sorted(warm_hashes or [])
        require(
            sorted(cold_hashes or []) == comparable
            and all(sorted(hashes or []) == comparable for (hashes,) in parallel),
            "QUERY_RESULT_DRIFT",
        )
        warm_rows = len(comparable)
        require(warm_rows <= maximum + 1, "ROW_BOUND_EXCEEDED")
        with manager._connection("postgresql", tenant_id=config.tenant_id) as (connection, schema):
            quoted_schema = connection.dialect.identifier_preparer.quote_identifier(schema)
            connection.exec_driver_sql(f"SET LOCAL search_path TO pg_catalog, {quoted_schema}")
            plan = connection.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {query}").scalar_one()[0]["Plan"]
        nodes = [plan]
        for node in nodes:
            nodes.extend(node.get("Plans", []))
        reports[name] = {
            "bounded_rows": min(warm_rows, maximum), "truncated": warm_rows > maximum,
            "bounded_results_match": True,
            "fresh_connection_ms": cold_ms, "warm_ms": warm_ms, "concurrent_ms": parallel_ms,
            "concurrency": approved["concurrency"], "plan_node_count": len(nodes),
            "plan_index_node_count": sum("Index Name" in node for node in nodes),
        }
    distribution = _approved_query(
        approved["business_distribution"], schema=config.schema, allowed=allowed, max_rows=maximum, join=False,
    )
    require(
        sqlglot.parse_one(distribution, read="postgres").find(exp.Group) is not None,
        "DISTRIBUTION_PROBE_REQUIRES_GROUP_BY",
    )
    groups, smallest, largest = read_query(
        f"SELECT count(*), min(bucket_size), max(bucket_size) FROM ({distribution}) AS pg03_distribution",
    )
    require(
        groups > 0 and type(smallest) is int and type(largest) is int and 0 <= smallest <= largest,
        "INVALID_DISTRIBUTION_COUNTS",
    )
    reports["business_distribution"] = {
        "bounded_group_count": min(groups, maximum), "truncated": groups > maximum,
        "min_sampled_bucket_size": smallest, "max_sampled_bucket_size": largest,
    }
    with manager._connection("postgresql", tenant_id=config.tenant_id) as (connection, _):
        connection.exec_driver_sql("SET LOCAL statement_timeout = '20ms'")
        _denied_sql(connection, "SELECT pg_catalog.pg_sleep(0.2)", "57014")
    reports["statement_timeout_sqlstate"] = "57014"
    return reports


def _rotate_pool(manager, tenant_id, publish, change) -> dict:
    with manager._connection("postgresql", tenant_id=tenant_id) as (old, _):
        old_engine = manager._postgres_pool[1]
        old_driver = old.connection.driver_connection
        old_pid = old.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        old_connect = old_engine.connect
        queued = Event()
        release = Event()

        def wait_before_checkout():
            queued.set()
            require(release.wait(15), "QUEUED_PROBE_TIMEOUT")
            return old_connect()

        def borrow_queued():
            try:
                with manager._connection("postgresql", tenant_id=tenant_id):
                    return False
            except LiveDbError:
                return True

        with ThreadPoolExecutor(max_workers=1) as workers:
            with patch.object(old_engine, "connect", side_effect=wait_before_checkout):
                pending = workers.submit(borrow_queued)
                try:
                    require(queued.wait(5), "QUEUED_PROBE_NOT_STARTED")
                    publish(**change)
                    with manager._connection("postgresql", tenant_id=tenant_id) as (new, _):
                        new_pid = new.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                    require(new_pid != old_pid and manager._postgres_pool[1] is not old_engine, "OLD_POOL_REUSED")
                    require(not old_driver.closed, "IN_FLIGHT_CONNECTION_CLOSED_EARLY")
                finally:
                    release.set()
                require(pending.result(timeout=10), "QUEUED_REQUEST_USED_RETIRED_POOL")
    require(old_driver.closed, "DRAINED_CONNECTION_NOT_CLOSED")
    return {"queued_old_pool_rejected": True, "new_connection": True, "closed_on_return": True}


class _NoExecutionGateway:
    def query(self, **_):
        return None

    def execute(self, **_):
        raise CheckFailed("STALE_REQUEST_REACHED_GATEWAY")


def _version_and_drain_probes(env, manager, config, approved, publish) -> dict:
    report = {}
    pool = make_runtime_pool(env[APP_DSN], schema=env[APP_SCHEMA])
    try:
        business = BusinessStateStore(pool, resolve_connection_binding=manager.resolve_execution_binding)
        runner = ReliableOperationRunner(
            checkpointer=InMemorySaver(), business_store=business, gateway=_NoExecutionGateway(),
            thread_store=WorkflowThreadStore(pool),
        )
        for field, value in (
            ("connection_config_version", config.connection_config_version + 1),
            ("secret_version", approved["rotation_secret_version"]),
            ("permission_policy_version", config.permission_policy_version + 1),
        ):
            state = runner.bind_execution_context(build_operation_state(
                tenant_id=config.tenant_id, conversation_id=f"pg03-{uuid4().hex}",
                thread_id=f"pg03-{uuid4().hex}", operation="sql_execute",
                database_connection_id=config.database_connection_id, requested_by="pg03-acceptance",
                request_payload={"probe": "stale_connection_binding"},
            ))
            require(runner.start(state).status == "waiting_for_approval", "APPROVAL_NOT_PERSISTED")
            identity = {"tenant_id": state["tenant_id"], "approval_id": state["approval_id"]}
            business.decide_approval(**identity, approved=True, decided_by="pg03-acceptance")
            result = {}
            if field in {"connection_config_version", "secret_version"}:
                result["drain"] = _rotate_pool(manager, config.tenant_id, publish, {field: value})
            else:
                publish(**{field: value})
            try:
                business.consume_approval(
                    **identity, run_id=state["run_id"], request_payload_sha256=state["request_payload_sha256"],
                )
            except ExecutionBindingError as error:
                require(error.code == "CONNECTION_BINDING_STALE", "WRONG_APPROVAL_REJECTION")
            else:
                raise CheckFailed("STALE_APPROVAL_CONSUMED")
            resumed = runner.resume(state, approval_id=state["approval_id"])
            require(resumed.status == "security_denied" and resumed.response["error"] == {
                "code": "CONNECTION_BINDING_STALE",
            }, "STALE_EXECUTION_CONTEXT_NOT_REJECTED")
            report[field] = {**result, "stale_approval_denied": True, "stale_dispatch_denied": True}
    finally:
        pool.close()
    return report


def _same_endpoint(url, other_url) -> bool:
    return (url.host, url.port, url.database, url.query) == (
        other_url.host, other_url.port, other_url.database, other_url.query,
    )


def _credential_inputs(source_path: Path, target: dict, config, approved) -> None:
    base = config.connection_url()
    for field in ("rotation_secret_version", "revoked_secret_version"):
        variant_path = source_path.parent / "secret-probe.json"
        variant_path.write_text(json.dumps({**target, "secret_version": approved[field]}), encoding="utf-8")
        alternate = PostgreSQLDeployment.load(str(variant_path)).connection_url()
        require(_same_endpoint(base, alternate), "SECRET_PROBES_DIFFERENT_ENDPOINT")
        require(
            (base.username, base.password) != (alternate.username, alternate.password),
            "SECRET_PROBES_REUSE_CREDENTIAL",
        )


def _fault_and_recovery(manager, config, approved, publish, current_path) -> dict:
    # Kill only the session this probe opened. Maintenance roles and global service restarts
    # are never used for fault injection here.
    with manager._connection("postgresql", tenant_id=config.tenant_id) as (victim, _):
        pid = victim.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        with manager._connection("postgresql", tenant_id=config.tenant_id) as (controller, _):
            killed = controller.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one()
        require(killed, "TEST_BACKEND_NOT_TERMINATED")
        try:
            victim.exec_driver_sql("SELECT 1")
        except DBAPIError as error:
            require(error.connection_invalidated, "TEST_DISCONNECTION_NOT_OBSERVED")
        else:
            raise CheckFailed("TEST_DISCONNECTION_NOT_OBSERVED")
    with manager._connection("postgresql", tenant_id=config.tenant_id) as (new, _):
        require(new.exec_driver_sql("SELECT 1").scalar_one() == 1, "DISCONNECTION_RECOVERY_FAILED")

    publish(secret_version=approved["revoked_secret_version"])
    revoked_url = PostgreSQLDeployment.load(str(current_path)).connection_url()
    engine = create_engine(revoked_url, hide_parameters=True, connect_args={"connect_timeout": 5})
    try:
        with engine.connect():
            raise CheckFailed("REVOKED_CREDENTIAL_ACCEPTED")
    except DBAPIError as error:
        code = _sqlstate(error)
        # libpq can omit SQLSTATE if authentication failed before establishing the connection.
        require(
            (code is not None and code.startswith("28"))
            or "password authentication failed" in str(error.orig).lower(),
            "REVOKED_CREDENTIAL_FAILURE_NOT_AUTHENTICATION",
        )
    finally:
        engine.dispose()
    try:
        manager.get_schema("postgresql", tenant_id=config.tenant_id)
    except LiveDbError:
        pass
    else:
        raise CheckFailed("REVOKED_CREDENTIAL_FELL_BACK_TO_OLD_POOL")
    publish(
        secret_version=approved["rotation_secret_version"],
        connection_config_version=config.connection_config_version + 2,
    )
    service = MetadataService(live_manager=manager)
    after = service.get_table_schema(
        config.database_connection_id, approved["sample_table"], tenant_id=config.tenant_id,
    )
    require(after.data is not None and after.source_info.source.value == "live_db", "CREDENTIAL_RECOVERY_FAILED")
    return {
        "owned_backend_termination_detected": True, "connection_recovered": True,
        "revoked_credential_denied": True, "old_pool_fallback_denied": True, "credential_recovered": True,
    }


def _feature_flags(env) -> dict:
    legacy = WorkflowFeatureConfig.from_environ({}).engine == "legacy"
    mcp_off = not MCPFeatureConfig.from_environ({}).enabled
    a2a_off = not A2AFeatureConfig.from_environ({}).enabled
    require(legacy and mcp_off and a2a_off, "LEGACY_DEFAULTS_CHANGED")
    workflow = WorkflowFeatureConfig.from_environ(env)
    mcp = MCPFeatureConfig.from_environ(env)
    a2a = A2AFeatureConfig.from_environ(env)
    return {
        "legacy_defaults": True, "configured_workflow": workflow.engine,
        "configured_mcp_enabled": mcp.enabled, "configured_a2a_enabled": a2a.enabled,
        "configured_a2a_local_fallback": a2a.fallback_enabled,
    }


def run_checks(env, target: dict, approved: dict, report: dict) -> None:
    from scripts.e5.pg03_chain import metadata_chain

    def check(name, call, *args):
        try:
            report[name] = {"status": "passed", "evidence": call(*args)}
        except CheckFailed as error:
            report[name] = {"status": "failed", "reason": str(error)}
            if error.evidence is not None:
                report[name]["evidence"] = error.evidence
            raise
        except Exception as error:
            report[name] = {"status": "failed", "error_type": type(error).__name__}
            raise

    with TemporaryDirectory(prefix="datatalk-pg03-") as directory:
        scratch = Path(directory) / "target.json"
        config_data = dict(target)

        def publish(**values):
            config_data.update(values)
            temporary = scratch.with_suffix(".new")
            temporary.write_text(json.dumps(config_data), encoding="utf-8")
            temporary.replace(scratch)

        publish()
        config = PostgreSQLDeployment.load(str(scratch))
        require(
            asdict(PostgreSQLDeployment.load(env[TARGET])) == asdict(config),
            "DEPLOYMENT_CONFIG_CHANGED_DURING_PREFLIGHT",
        )
        _credential_inputs(scratch, target, config, approved)
        check("control_plane", _control_plane, env)
        manager = LiveDbManager(environ={TARGET: str(scratch)})
        try:
            check("target_catalog_and_permission_denials", _target_catalog, manager, config, approved)
            check("direct_mcp_a2a_parity", metadata_chain, env, manager, config, approved["sample_table"])
            check("approved_business_queries", _query_probes, manager, config, approved)
            check("version_binding_and_drain", _version_and_drain_probes, env, manager, config, approved, publish)
            check("connection_fault_and_recovery", _fault_and_recovery, manager, config, approved, publish, scratch)
            check("feature_flags", _feature_flags, env)
        finally:
            manager.dispose()
