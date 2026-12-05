"""What Darkhunt said about one step, and what the guard did about it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

Stage = str  # "INPUT" | "TOOL_CALL" | "TOOL_RESULT" | "OUTPUT"


@dataclass(frozen=True)
class RuleMatch:
    rule_id: str
    rule_name: str
    action: str
    #: The rule denied, and an approval would let the call past it.
    requires_approval: bool = False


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
    def unanswered(self) -> bool:
        return self.decision is None

    @property
    def reason(self) -> str:
        """The rule that decided it, or why there was no decision."""
        if self.matched_rules:
            return self.matched_rules[0].rule_name
        if self.error:
            return f"Darkhunt unavailable ({self.error})"
        if self.failed:
            return "Darkhunt could not classify this in time"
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
