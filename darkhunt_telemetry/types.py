"""Shared type aliases mirroring ``src/types.ts``.

These are lightweight typing helpers — the SDK accepts plain ``dict`` values at
runtime, so callers never have to construct ``TypedDict`` instances explicitly.
"""

from __future__ import annotations

# Literal and TypedDict are in typing since 3.8; the package floor is 3.9.
from typing import Any, Dict, Literal, Mapping, Optional, Sequence, TypedDict, Union

ObservationType = Literal[
    "span",
    "tool",
    "agent",
    "generation",
    "event",
    "chain",
    "retriever",
    "evaluator",
    "embedding",
    "guardrail",
]

ObservationLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

# The set of valid observation types, used for light runtime documentation.
OBSERVATION_TYPES = (
    "span",
    "tool",
    "agent",
    "generation",
    "event",
    "chain",
    "retriever",
    "evaluator",
    "embedding",
    "guardrail",
)


#: One thing said about the situation a guard check is made in.
GuardContextValue = Union[str, int, float, bool, Sequence[Union[str, int, float, bool]]]

#: What the caller knows about the situation a guard check is made in, by name. A
#: rule's condition reads it as ``context.<name>``: ``context.conversation==channel``.
#: At most 20 names of 1 to 64 letters, digits, ``_``, ``-`` or ``.``, starting with a
#: letter; at most 20 values under a name; a string of at most 256 characters.
#: Anything else is left out with a warning.
GuardContext = Mapping[str, GuardContextValue]


class Usage(TypedDict, total=False):
    """Token-usage details for a generation. Extra keys are allowed and are
    JSON-encoded into ``darkhunt.observation.usage_details``."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int


class Cost(TypedDict, total=False):
    """Cost details for a generation. ``total`` maps to ``gen_ai.usage.cost``."""

    total: float


class ChatMessage(TypedDict, total=False):
    """A single chat-style message ``{"role": ..., "content": ...}`` for the
    OTel GenAI ``gen_ai.input.messages`` / ``gen_ai.output.messages`` attrs."""

    role: str
    content: str


Metadata = Dict[str, Any]

__all__ = [
    "ObservationType",
    "ObservationLevel",
    "OBSERVATION_TYPES",
    "Usage",
    "Cost",
    "ChatMessage",
    "GuardContext",
    "GuardContextValue",
    "Metadata",
    "Any",
    "Optional",
]
