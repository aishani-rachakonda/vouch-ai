"""Live progress for one check: each step, tool call and short reasoning note as it happens.

The streaming endpoints set a sink for the request; pipeline code calls emit() and never needs
to know whether anyone is listening (with no sink, emit() does nothing). The sink is a ContextVar,
so tasks started inside the request (asyncio.gather, create_task) report to the same stream.

Events (one dict each; the page builds a small tree from them):
  step       a stage starts                      id, text
  step_done  that stage finished, with a finding id, text
  note       a finding under a stage             parent, text
  tool       a tool call starts                  id, parent, text
  tool_done  that call's finding                 id, text, ok
  thought    the model's thought summary         parent, title, text
"""

from __future__ import annotations

import re
import time
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional

_sink: ContextVar[Optional[Callable[[Dict[str, Any]], None]]] = ContextVar("vouch_progress_sink", default=None)
_t0: ContextVar[float] = ContextVar("vouch_progress_t0", default=0.0)

_TITLE = re.compile(r"^\s*\*\*(.+?)\*\*\s*(.*)$", re.S)


def set_sink(sink: Optional[Callable[[Dict[str, Any]], None]]) -> None:
    _sink.set(sink)
    _t0.set(time.perf_counter())


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def split_thought(raw: str) -> Dict[str, str]:
    """Gemini's thought summaries start with a bold title: '**Checking the Domain**\n\nI looked at...'."""
    m = _TITLE.match(str(raw))
    title, body = (m.group(1), m.group(2)) if m else ("", str(raw))
    body = body.replace("**", "")
    return {"title": _clip(title, 90) if title else _clip(body, 90), "text": _clip(body, 700)}


def emit(kind: str, text: str = "", **extra: Any) -> None:
    sink = _sink.get()
    if sink is None or (not text and kind != "step_done"):  # a step can finish with nothing to add
        return
    try:
        event: Dict[str, Any] = {"kind": kind, "t": round(time.perf_counter() - _t0.get(), 1)}
        if kind == "thought":
            event.update(split_thought(text))
        else:
            event["text"] = _clip(text, 300)
        event.update(extra)
        sink(event)
    except Exception:  # progress must never break a check
        pass
