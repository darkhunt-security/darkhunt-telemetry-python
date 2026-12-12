"""The token of a trace, made before the trace is recorded — port of ``src/token.ts``.

A trace is normally known by the token its root span is given when it opens, in
the process that opens it. A run that several processes record has no such
process: each records its share, and none of them holds the root while the others
work. So the token is made first, by whatever starts the run, and handed to all
of them. Each records its steps under it (``join_trace``), and one records the
trace itself, with it (``trace(token=...)``).

This module only computes: no imports beyond the standard library, and no
randomness or clock of its own. A Temporal workflow must stay deterministic, so
the caller brings the randomness.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple, Optional, Union

if TYPE_CHECKING:
    from uuid import UUID

_TOKEN = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_SEED = re.compile(r"^[0-9a-f]{32}$")
_NO_TRACE = "0" * 32
_NO_SPAN = "0" * 16


class TokenIds(NamedTuple):
    """What a token says: the trace, the span in it, and whether it is sampled."""

    trace_id: str
    span_id: str
    trace_flags: int


def token_ids(token: str) -> Optional[TokenIds]:
    """Reads a token. ``None`` when it is not one."""
    parts = _TOKEN.match(token) if isinstance(token, str) else None
    if parts is None:
        return None
    trace_id, span_id, flags = parts.group(1), parts.group(2), parts.group(3)
    if trace_id == _NO_TRACE or span_id == _NO_SPAN:
        return None
    return TokenIds(trace_id, span_id, int(flags, 16))


def trace_token(seed: Union[str, "UUID"], within: Optional[str] = None) -> str:
    """The token of a trace that is yet to be recorded.

    Hand it to every process that records a share of the run. Each records its
    steps under it with ``join_trace(token)``, and the one that knows when the run
    began and ended records the trace itself with ``trace(token=token)``.

    :param seed: 32 hex digits of randomness, as a UUID is: dashes are ignored, and
        a ``uuid.UUID`` is taken as it is. In a Temporal workflow pass
        ``workflow.uuid4()``, which replays to the same value; anywhere else,
        ``uuid.uuid4()``. The same seed gives the same token.
    :param within: The token of the upstream the run answers: the new trace is in
        its trace, so that ``trace(token=token, handoff_from=[within])`` nests under
        it. Left out, or not a token, the trace is one of its own.
    :raises ValueError: when the seed is not 32 hex digits, or is all zeros.
    """
    hex_seed = str(seed).replace("-", "").lower()
    if not _SEED.match(hex_seed):
        raise ValueError(
            "darkhunt-telemetry: trace_token() needs a seed of 32 hex digits, such as a UUID"
        )
    span_id = hex_seed[16:]
    if hex_seed == _NO_TRACE or span_id == _NO_SPAN:
        raise ValueError("darkhunt-telemetry: trace_token() needs a seed that is not all zeros")
    upstream = token_ids(within) if within is not None else None
    trace_id = upstream.trace_id if upstream is not None else hex_seed
    flags = format(upstream.trace_flags if upstream is not None else 1, "02x")
    return f"00-{trace_id}-{span_id}-{flags}"


__all__ = ["TokenIds", "token_ids", "trace_token"]
