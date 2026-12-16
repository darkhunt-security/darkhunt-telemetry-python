"""Lets a span be started with ids that were chosen before it, which is what a
trace opened with a token needs (see ``_token.py``) — port of ``src/ids.ts``.

OpenTelemetry gives a span its ids when it starts and takes none from the caller.
It does ask the provider's id generator for them, so the generator here hands out
the ids that were asked for, once, and the client's own the rest of the time: random
ones, unless it was given an ``id_generator``.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Dict, Optional

from opentelemetry.sdk.trace.id_generator import IdGenerator, RandomIdGenerator
from opentelemetry.trace import Span, Tracer

from ._token import TokenIds

# The ids of the span being started by ``start_span_as``, for the thread or task
# that is starting it: another one starting a span meanwhile gets ids of its own.
_asked: ContextVar[Optional[Dict[str, int]]] = ContextVar("darkhunt_asked_ids", default=None)


class TokenIdGenerator(IdGenerator):
    """The id generator of every tracer provider this SDK builds: the ids asked for
    with :func:`start_span_as` come first, ``own`` makes all the others."""

    def __init__(self, own: Optional[IdGenerator] = None) -> None:
        self._own = own if own is not None else RandomIdGenerator()

    def generate_trace_id(self) -> int:
        asked = _asked.get()
        trace_id = asked.pop("trace_id", None) if asked is not None else None
        return trace_id if trace_id is not None else self._own.generate_trace_id()

    def generate_span_id(self) -> int:
        asked = _asked.get()
        span_id = asked.pop("span_id", None) if asked is not None else None
        return span_id if span_id is not None else self._own.generate_span_id()


def start_span_as(tracer: Tracer, ids: TokenIds, name: str, **kwargs: Any) -> Span:
    """Starts a span with the given ids. Only a tracer whose provider uses
    :class:`TokenIdGenerator` takes them: any other gives the span ids of its own."""
    reset = _asked.set({"trace_id": int(ids.trace_id, 16), "span_id": int(ids.span_id, 16)})
    try:
        return tracer.start_span(name, **kwargs)
    finally:
        _asked.reset(reset)


__all__ = ["TokenIdGenerator", "start_span_as"]
