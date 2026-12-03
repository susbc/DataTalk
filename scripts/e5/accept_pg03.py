"""Run PG-03 from an E5.0 acceptance deployment with injected Secrets."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import warnings
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

TARGET = "LIVE_DB_POSTGRESQL_CONFIG_FILE"
ACCEPTANCE = "DATATALK_PG03_ACCEPTANCE_FILE"
APP_DSN = "DATATALK_E1_APP_DSN"
CHECKPOINT_DSN = "DATATALK_E1_CHECKPOINT_DSN"
APP_SCHEMA = "DATATALK_E1_POSTGRESQL_SCHEMA"
A2A_DSN = "DATATALK_A2A_POSTGRESQL_DSN"
A2A_SCHEMA = "DATATALK_A2A_POSTGRESQL_SCHEMA"
REQUIRED_ENV = (TARGET, APP_DSN, CHECKPOINT_DSN, APP_SCHEMA, A2A_DSN, A2A_SCHEMA, ACCEPTANCE)
TARGET_FIELDS = (
    "dialect", "tenant_id", "data_source_id", "database_connection_id", "schema",
    "connection_config_version", "secret_version", "permission_policy_version",
    "statement_timeout_ms", "secret_ref",
)
ACCEPTANCE_FIELDS = (
    "isolated_acceptance", "review_ref", "migration_role", "sample_table",
    "denied_schema", "denied_table", "business_select", "business_join", "business_distribution",
    "rotation_secret_version", "revoked_secret_version", "concurrency", "max_rows",
)


class ConfigError(Exception):
    """A present value failed validation. Only a public configuration key is retained."""


def _load_config(path: str, key: str, missing: list[str]) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError:
        missing.append(key)
        return {}
    except (UnicodeError, ValueError):
        raise ConfigError(key) from None
    if not isinstance(value, dict):
        raise ConfigError(key)
    return value


def _missing_fields(config: dict, key: str, fields: tuple[str, ...], missing: list[str]) -> None:
    if key not in missing:
        missing.extend(
            f"{key}.{field}" for field in fields
            if field not in config or config[field] is None
            or (isinstance(config[field], str) and not config[field].strip())
        )


def _configurations(environ) -> tuple[list[str], dict, dict]:
    """Read only explicitly injected files. No dependency import or network on missing input."""
    missing = [key for key in REQUIRED_ENV if not environ.get(key, "").strip()]
    if missing:
        return missing, {}, {}
    target = _load_config(environ[TARGET], TARGET, missing)
    acceptance = _load_config(environ[ACCEPTANCE], ACCEPTANCE, missing)
    _missing_fields(target, TARGET, TARGET_FIELDS, missing)
    _missing_fields(acceptance, ACCEPTANCE, ACCEPTANCE_FIELDS, missing)
    if missing:
        return missing, target, acceptance
    if acceptance["isolated_acceptance"] is not True:
        raise ConfigError(f"{ACCEPTANCE}.isolated_acceptance")
    for field in ("concurrency", "max_rows"):
        minimum = 2 if field == "concurrency" else 1
        if type(acceptance[field]) is not int or acceptance[field] < minimum:
            raise ConfigError(f"{ACCEPTANCE}.{field}")
    for field in ACCEPTANCE_FIELDS:
        if field not in {"isolated_acceptance", "concurrency", "max_rows"} and not isinstance(
            acceptance[field], str
        ):
            raise ConfigError(f"{ACCEPTANCE}.{field}")
    if not isinstance(target["secret_ref"], str) or not Path(target["secret_ref"]).is_absolute():
        raise ConfigError(f"{TARGET}.secret_ref")
    versions = (
        (target["secret_version"], f"{TARGET}.secret_version"),
        (acceptance["rotation_secret_version"], f"{ACCEPTANCE}.rotation_secret_version"),
        (acceptance["revoked_secret_version"], f"{ACCEPTANCE}.revoked_secret_version"),
    )
    for version, key in versions:
        if not isinstance(version, str) or Path(version).name != version or version in {".", ".."}:
            raise ConfigError(key)
        secret = Path(target["secret_ref"]) / version
        try:
            with secret.open(encoding="utf-8") as stream:
                if not stream.read().strip():
                    missing.append(key)
        except OSError:
            missing.append(key)
        except (UnicodeError, ValueError):
            raise ConfigError(key) from None
    if len({version for version, _ in versions}) != len(versions):
        raise ConfigError(f"{ACCEPTANCE}.rotation_secret_version/{ACCEPTANCE}.revoked_secret_version")
    return missing, target, acceptance


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def main(argv=None, *, environ=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("pg03-evidence.json"))
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    report = {"gate": "PG-03", "stage": "E5.0", "started_at": _timestamp(), "checks": {}}
    try:
        missing, target, acceptance = _configurations(environ)
        if missing:
            for key in missing:
                print(key)
            return 2
    except ConfigError as error:
        report.update(status="failed", invalid_configuration=str(error))

    try:
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        print("PG03_OUTPUT")
        return 3
    with os.fdopen(fd, "w", encoding="utf-8") as evidence:
        if "invalid_configuration" not in report:
            _run_probe(environ, target, acceptance, report)
        report["finished_at"] = _timestamp()
        try:
            json.dump(report, evidence, ensure_ascii=False, indent=2)
            evidence.write("\n")
            evidence.flush()
        except OSError:
            print("PG03_OUTPUT")
            return 3
    print(f"PG-03 {report['status']}")
    return 0 if report["status"] == "passed" else 1


def _run_probe(environ, target: dict, acceptance: dict, report: dict) -> None:
    report["review_reference_sha256"] = hashlib.sha256(
        acceptance["review_ref"].encode("utf-8"),
    ).hexdigest()
    # This dedicated CLI process keeps SDK/driver exceptions and logs out of evidence.
    with open(os.devnull, "w", encoding="utf-8") as sink:
        with redirect_stdout(sink), redirect_stderr(sink), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            logging.disable(logging.CRITICAL)
            try:
                from loguru import logger
                logger.remove()
                from scripts.e5.pg03_checks import run_checks
                run_checks(environ, target, acceptance, report["checks"])
                report["status"] = "passed"
            except Exception as error:
                report.update(status="failed", error_type=type(error).__name__)


if __name__ == "__main__":
    raise SystemExit(main())
