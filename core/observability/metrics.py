"""低开销、无外部依赖且标签基数受限的运行指标。"""
from __future__ import annotations

import math
import os
import re
import threading
from collections import defaultdict
from typing import Any

DATA_CLASSES = frozenset({"test", "manual", "business", "unknown"})
ALLOWED_LABELS = frozenset({
    "operation", "status", "transport", "source", "error_code", "data_class",
    "result", "kind", "layer",
})
FORBIDDEN_LABELS = frozenset({
    "sql", "original_sql", "sql_sha256", "prompt", "token", "access_token", "user_query",
    "question", "tenant_id", "user_id", "task_id", "run_id", "thread_id", "snapshot_id",
    "event_id", "source_sql_id", "trace_id", "database_id", "table_name",
})
_NAME = re.compile(r"^datatalk_[a-z][a-z0-9_]{1,120}$")
_VALUE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}$")
DEFAULT_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 120.0)


def configured_data_class() -> str:
    value = os.environ.get("DATATALK_DATA_CLASS", "unknown").strip().lower()
    if value not in DATA_CLASSES:
        # 配置错误不能被猜成 business；fail closed 到 unknown 并保留可观测性。
        return "unknown"
    return value


def _labels(labels: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    resolved = {**labels}
    resolved.setdefault("data_class", configured_data_class())
    unknown = set(resolved) - ALLOWED_LABELS
    forbidden = set(resolved) & FORBIDDEN_LABELS
    if unknown or forbidden:
        raise ValueError(f"指标标签不在低基数白名单：{sorted(unknown | forbidden)}")
    output = []
    for key, value in sorted(resolved.items()):
        text = str(value)
        if not _VALUE.fullmatch(text):
            raise ValueError(f"指标标签值无效或过长：{key}")
        output.append((key, text))
    return tuple(output)


def _name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ValueError(f"无效指标名：{name}")
    return name


class MetricsRegistry:
    """Counter、固定桶 Histogram、Gauge；所有操作仅持锁更新内存。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._counters: dict[str, dict[tuple, float]] = defaultdict(lambda: defaultdict(float))
        self._gauges: dict[str, dict[tuple, float]] = defaultdict(dict)
        self._histograms: dict[str, dict[tuple, dict[str, Any]]] = defaultdict(dict)
        self._buckets = DEFAULT_BUCKETS

    def inc(self, name: str, amount: float = 1.0, **labels: Any) -> None:
        _name(name)
        if isinstance(amount, bool) or not math.isfinite(amount) or amount < 0:
            raise ValueError("Counter 增量必须是非负有限数")
        key = _labels(labels)
        with self._lock:
            self._counters[name][key] += amount

    def set_gauge(self, name: str, value: float, **labels: Any) -> None:
        _name(name)
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("Gauge 必须是有限数")
        key = _labels(labels)
        with self._lock:
            self._gauges[name][key] = value

    def observe(self, name: str, seconds: float, **labels: Any) -> None:
        _name(name)
        if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Histogram 观测值必须是非负有限秒数")
        key = _labels(labels)
        with self._lock:
            item = self._histograms[name].get(key)
            if item is None:
                item = {"buckets": [0] * (len(self._buckets) + 1), "count": 0, "sum": 0.0}
                self._histograms[name][key] = item
            for index, boundary in enumerate(self._buckets):
                if seconds <= boundary:
                    item["buckets"][index] += 1
            item["buckets"][-1] += 1
            item["count"] += 1
            item["sum"] += seconds

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = {
                name: [{"labels": dict(key), "value": value} for key, value in sorted(series.items())]
                for name, series in sorted(self._counters.items())
            }
            gauges = {
                name: [{"labels": dict(key), "value": value} for key, value in sorted(series.items())]
                for name, series in sorted(self._gauges.items())
            }
            histograms = {
                name: [{
                    "labels": dict(key), "bucket_boundaries": [*self._buckets, None],
                    "buckets": list(value["buckets"]), "count": value["count"], "sum": value["sum"],
                } for key, value in sorted(series.items())]
                for name, series in sorted(self._histograms.items())
            }
        return {"data_class": configured_data_class(), "counters": counters,
                "gauges": gauges, "histograms": histograms}

    @staticmethod
    def _prometheus_name(name: str, labels: tuple, extra: tuple[str, str] | None = None) -> str:
        values = list(labels)
        if extra:
            values.append(extra)
        rendered = ",".join(f'{key}="{value}"' for key, value in values)
        return f"{name}{{{rendered}}}" if rendered else name

    def prometheus(self) -> str:
        lines: list[str] = []
        data = self.snapshot()
        for name, series in data["counters"].items():
            lines.append(f"# TYPE {name} counter")
            for item in series:
                key = tuple(sorted(item["labels"].items()))
                lines.append(f"{self._prometheus_name(name, key)} {item['value']}")
        for name, series in data["gauges"].items():
            lines.append(f"# TYPE {name} gauge")
            for item in series:
                key = tuple(sorted(item["labels"].items()))
                lines.append(f"{self._prometheus_name(name, key)} {item['value']}")
        for name, series in data["histograms"].items():
            lines.append(f"# TYPE {name} histogram")
            for item in series:
                key = tuple(sorted(item["labels"].items()))
                for boundary, count in zip(item["bucket_boundaries"], item["buckets"]):
                    le = "+Inf" if boundary is None else str(boundary)
                    lines.append(f"{self._prometheus_name(name + '_bucket', key, ('le', le))} {count}")
                lines.append(f"{self._prometheus_name(name + '_count', key)} {item['count']}")
                lines.append(f"{self._prometheus_name(name + '_sum', key)} {item['sum']}")
        return "\n".join(lines) + ("\n" if lines else "")

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._histograms.clear()


metrics = MetricsRegistry()
