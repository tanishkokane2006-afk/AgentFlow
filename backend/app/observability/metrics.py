from __future__ import annotations

import threading
from typing import Any


def _escape_label_val(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape_label_val(v)}"' for k, v in labels)
    return "{" + inner + "}"


class MetricsRegistry:
    """Minimal thread-safe metrics registry exporting Prometheus text format and JSON."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._durations: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, float]] = {}

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + value

    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._gauges[key] = float(value)

    def observe_ms(self, name: str, duration_ms: float, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            slot = self._durations.get(key)
            if slot is None:
                self._durations[key] = {
                    "count": 1.0,
                    "sum": float(duration_ms),
                    "max": float(duration_ms),
                }
            else:
                slot["count"] += 1.0
                slot["sum"] += float(duration_ms)
                if duration_ms > slot["max"]:
                    slot["max"] = float(duration_ms)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = [
                {"name": name, "labels": dict(labels), "value": val}
                for (name, labels), val in sorted(self._counters.items())
            ]
            gauges = [
                {"name": name, "labels": dict(labels), "value": val}
                for (name, labels), val in sorted(self._gauges.items())
            ]
            durations = [
                {"name": name, "labels": dict(labels), **stats}
                for (name, labels), stats in sorted(self._durations.items())
            ]
        return {"counters": counters, "gauges": gauges, "durations_ms": durations}

    def render_prometheus(self) -> str:
        lines: list[str] = []
        seen_types: set[str] = set()
        with self._lock:
            for (name, labels), val in sorted(self._counters.items()):
                if name not in seen_types:
                    lines.append(f"# TYPE {name} counter")
                    seen_types.add(name)
                lines.append(f"{name}{_format_labels(labels)} {val}")

            for (name, labels), val in sorted(self._gauges.items()):
                if name not in seen_types:
                    lines.append(f"# TYPE {name} gauge")
                    seen_types.add(name)
                lines.append(f"{name}{_format_labels(labels)} {val}")

            for (name, labels), stats in sorted(self._durations.items()):
                if name not in seen_types:
                    lines.append(f"# TYPE {name}_count counter")
                    lines.append(f"# TYPE {name}_sum counter")
                    lines.append(f"# TYPE {name}_max gauge")
                    seen_types.add(name)
                lbl = _format_labels(labels)
                lines.append(f"{name}_count{lbl} {stats['count']}")
                lines.append(f"{name}_sum{lbl} {round(stats['sum'], 3)}")
                lines.append(f"{name}_max{lbl} {round(stats['max'], 3)}")

        return "\n".join(lines) + ("\n" if lines else "")
