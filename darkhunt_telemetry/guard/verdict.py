"""What Darkhunt said about one step, and what the guard did about it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

Stage = str  # "INPUT" | "TOOL_CALL" | "TOOL_RESULT" | "OUTPUT"


@dataclass(frozen=True)
class RuleMatch:
    rule_id: str
    rule_name: str
    action: str
    #: The rule denied, and an approval would let the call past it.
    requires_approval: bool = False
    #: The rule masks: ``action`` is then ``ALLOW``, or ``DENY`` for a caller that
    #: cannot use masked content.
    masks: bool = False


@dataclass(frozen=True)
class MaskedContent:
    """The content to go on with, where a rule masked part of it."""

    #: ``INPUT`` / ``OUTPUT``: every message of the check, in the same order.
    messages: Optional[List[Dict[str, str]]] = None
    #: ``TOOL_CALL``: the arguments to run the tool with, by parameter name.
    arguments: Optional[Dict[str, Any]] = None
    #: ``TOOL_RESULT``: what to use as the tool's result.
    result: Any = None
    #: How many of what was masked, by name (``credit_card``). Never a value.
    findings: Dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ExceptedRule:
    """A rule left out of the decision because an approval matched the call."""

    rule_id: str
    rule_name: str
    #: The approval (a rule with the "Approved" action) that let the call past.
    exception_rule_id: str
    exception_rule_name: str
    #: When that approval ends (ISO 8601), if it has an end.
    expires_at: Optional[str] = None


@dataclass(frozen=True)
class Verdict:
    """One ``/verify`` answer.

    ``decision`` is ``None`` when there was no answer — a timeout, a network
    error or an error status; ``error`` then says which. ``blocked`` is what the
    guard did with it under the configured mode and fail mode, and is the field
    to act on: a DENY in shadow mode is ``denied`` but not ``blocked``.
    """

    tool: str
    stage: Stage
    decision: Optional[str]
    matched_rules: Tuple[RuleMatch, ...] = ()
    observed_rules: Tuple[RuleMatch, ...] = ()
    failed: bool = False
    error: Optional[str] = None
    latency_ms: float = 0.0
    session_id: Optional[str] = None
    mode: str = "shadow"
    blocked: bool = False
    #: Rules an approval let the call past.
    excepted_rules: Tuple[ExceptedRule, ...] = ()
    #: A rule masked part of the content: use this in place of your own. Set only in
    #: enforce mode, and only for a caller that said it uses it (``accepts_masked``;
    #: ``@guard`` uses it by itself). In shadow, ``masked_findings`` says what would
    #: be masked.
    masked: Optional[MaskedContent] = None
    #: What was masked, or would be in shadow, by name and sorted. Never a value.
    masked_findings: Tuple[str, ...] = ()
    #: A rule masked, and the masked content did not come or cannot be used. Going on
    #: with the original would undo the rule, so enforce mode blocks, whatever its
    #: fail mode is.
    mask_missing: bool = False

    @property
    def denied(self) -> bool:
        return self.decision == "DENY"

    @property
    def approval_rules(self) -> Tuple[RuleMatch, ...]:
        """The matched rules that deny until somebody approves."""
        return tuple(r for r in self.matched_rules if r.requires_approval)

    @property
    def requires_approval(self) -> bool:
        """The call was denied, and an approval would let it through: every rule
        that denied it is one that asks for approval. False when any rule denies
        outright, since no approval gets past that one."""
        if not self.denied:
            return False
        denying = [r for r in self.matched_rules if r.action == "DENY"]
        return bool(denying) and all(r.requires_approval for r in denying)

    @property
    def mask_rules(self) -> Tuple[RuleMatch, ...]:
        """The matched rules that mask."""
        return tuple(r for r in self.matched_rules if r.masks)

    @property
    def masked_text(self) -> Optional[str]:
        """The masked text of a check of one text or message (``masked`` holds it
        too). ``None`` when nothing was masked: the text you checked is the one to
        use. Also ``None`` for a list of two or more messages: use
        ``masked.messages`` there."""
        messages = self.masked.messages if self.masked is not None else None
        return messages[0]["content"] if messages is not None and len(messages) == 1 else None

    @property
    def unanswered(self) -> bool:
        """Darkhunt gave no answer that can be followed: none at all (a timeout, a
        network error, an error status, no tenant), or one that masks without the
        masked content."""
        return self.decision is None or self.mask_missing

    @property
    def deciding_rule(self) -> Optional[RuleMatch]:
        """The matched rule the decision comes from: one that denied, when the call
        is denied, even where a rule that masks matched it too and stands first."""
        deciding = (
            [r for r in self.matched_rules if r.action == "DENY"]
            if self.denied
            else self.mask_rules
        )
        return next(iter(deciding or self.matched_rules), None)

    @property
    def reason(self) -> str:
        """The rule that decided it, or why there was no decision."""
        rule = self.deciding_rule
        if rule is not None:
            return rule.rule_name
        if self.error:
            return f"Darkhunt unavailable ({self.error})"
        if self.failed:
            return "Darkhunt could not classify this in time"
        if self.masked is not None:
            return "masked by policy"
        return ""


def refusal(verdict: Verdict) -> str:
    """What to show in place of whatever ``verdict`` blocked."""
    text = _blocked_text(verdict)
    return f"{text} It needs approval." if verdict.requires_approval else text


def _blocked_text(verdict: Verdict) -> str:
    if verdict.stage == "INPUT":
        return f"Blocked by Darkhunt: {verdict.reason}. The request was not processed."
    if verdict.stage == "OUTPUT":
        return f"Withheld by Darkhunt: {verdict.reason}. The answer was not shown."
    if verdict.stage == "TOOL_CALL":
        return f"Blocked by Darkhunt: {verdict.reason}. The {verdict.tool} tool was not run."
    return (
        f"Withheld by Darkhunt: {verdict.reason}. "
        f"The {verdict.tool} tool ran, but its output was withheld."
    )


class DarkhuntBlocked(Exception):
    """Raised by a guarded tool declared with ``on_deny="raise"``."""

    def __init__(self, verdict: Verdict) -> None:
        self.verdict = verdict
        what = {
            "INPUT": "the request was blocked by Darkhunt",
            "OUTPUT": "the answer was withheld by Darkhunt",
            "TOOL_CALL": f"{verdict.tool} blocked by Darkhunt before it ran",
        }.get(verdict.stage, f"{verdict.tool} blocked by Darkhunt after it ran; output withheld")
        approval = ". It needs approval." if verdict.requires_approval else ""
        super().__init__(f"{what}: {verdict.reason}{approval}")
