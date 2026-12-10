"""Live progress for one check: each step, tool call and short reasoning note as it happens.

The streaming endpoint sets a sink for the request; pipeline code calls emit() and never needs
to know whether anyone is listening (with no sink, emit() does nothing). The sink is a ContextVar,
so tasks started inside the request (asyncio.gather, create_task) report to the same stream.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional

_sink: ContextVar[Optional[Callable[[Dict[str, Any]], None]]] = ContextVar("vouch_progress_sink", default=None)
_t0: ContextVar[float] = ContextVar("vouch_progress_t0", default=0.0)


def set_sink(sink: Optional[Callable[[Dict[str, Any]], None]]) -> None:
    _sink.set(sink)
    _t0.set(time.perf_counter())


def emit(kind: str, text: str, **extra: Any) -> None:
    """kind: "step" (a stage starts), "done" (a stage's result), "tool" (a tool call),
    "result" (a tool call's result) or "thought" (a short reasoning note from the model)."""
    sink = _sink.get()
    if sink is None or not text:
        return
    try:
        text = str(text).strip()
        if len(text) > 600:
            text = text[:600].rsplit(" ", 1)[0] + "…"
        sink({"kind": kind, "text": text, "t": round(time.perf_counter() - _t0.get(), 1), **extra})
    except Exception:  # progress must never break a check
        pass
