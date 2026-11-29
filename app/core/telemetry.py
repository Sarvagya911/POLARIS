"""Structured telemetry, metrics, and observability for POLARIS."""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Any


class JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON for observability."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if hasattr(record, "extra_data"):
            payload["data"] = record.extra_data
        return json.dumps(payload, default=str)


def get_logger(name: str = "polaris") -> logging.Logger:
    """Return a configured JSON-structured logger."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


@dataclass
class TelemetryCollector:
    """In-memory thread-safe collector for agent latency, tool calls, tokens, and errors."""

    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    total_missions: int = 0
    total_tool_calls: int = 0
    total_errors: int = 0
    blocked_injections: int = 0
    hallucination_flags: int = 0
    total_tokens_estimated: int = 0
    agent_invocations: dict[str, int] = field(default_factory=dict)
    tool_invocations: dict[str, int] = field(default_factory=dict)
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=200))
    recent_spans: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=50))

    def record_mission(self, duration_ms: float, tokens: int = 0) -> None:
        with self._lock:
            self.total_missions += 1
            self.total_tokens_estimated += tokens
            self.latencies_ms.append(round(duration_ms, 2))

    def record_agent(self, agent_name: str, duration_ms: float, status: str = "ok") -> None:
        with self._lock:
            self.agent_invocations[agent_name] = self.agent_invocations.get(agent_name, 0) + 1
            self.recent_spans.appendleft(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "type": "agent",
                    "name": agent_name,
                    "duration_ms": round(duration_ms, 2),
                    "status": status,
                }
            )

    def record_tool(self, tool_name: str, duration_ms: float, status: str = "ok") -> None:
        with self._lock:
            self.total_tool_calls += 1
            self.tool_invocations[tool_name] = self.tool_invocations.get(tool_name, 0) + 1
            if status != "ok":
                self.total_errors += 1
            self.recent_spans.appendleft(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "type": "tool",
                    "name": tool_name,
                    "duration_ms": round(duration_ms, 2),
                    "status": status,
                }
            )

    def record_security_block(self) -> None:
        with self._lock:
            self.blocked_injections += 1

    def record_hallucination_flag(self) -> None:
        with self._lock:
            self.hallucination_flags += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            avg_latency = (
                round(sum(self.latencies_ms) / len(self.latencies_ms), 2)
                if self.latencies_ms
                else 0.0
            )
            return {
                "total_missions": self.total_missions,
                "total_tool_calls": self.total_tool_calls,
                "total_errors": self.total_errors,
                "blocked_injections": self.blocked_injections,
                "hallucination_flags": self.hallucination_flags,
                "total_tokens_estimated": self.total_tokens_estimated,
                "avg_mission_latency_ms": avg_latency,
                "agent_invocations": dict(self.agent_invocations),
                "tool_invocations": dict(self.tool_invocations),
                "recent_spans": list(self.recent_spans),
            }


telemetry = TelemetryCollector()


class Timer:
    """Context manager for measuring elapsed milliseconds."""

    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.elapsed_ms = 0.0

    def __enter__(self) -> "Timer":
        self.start = time.perf_counter()
        return self

    def __exit__(self, *_: Any) -> None:
        self.elapsed_ms = (time.perf_counter() - self.start) * 1000.0
