"""The ``/verify`` client: one POST per check, no retries.

A retry would spend the latency budget of the tool call it guards; an answer that
does not arrive in time is handled by the fail mode instead.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from .config import GuardConfig
from .verdict import ExceptedRule, MaskedContent, RuleMatch, Verdict


def _rules(raw: Any) -> Tuple[RuleMatch, ...]:
    out = []
    for r in raw or ():
        if isinstance(r, dict):
            out.append(
                RuleMatch(
                    rule_id=str(r.get("ruleId", "")),
                    rule_name=str(r.get("ruleName", "")),
                    action=str(r.get("action", "")),
                    requires_approval=r.get("requiresApproval") is True,
                    masks=r.get("masks") is True,
                )
            )
    return tuple(out)


def _excepted(raw: Any) -> Tuple[ExceptedRule, ...]:
    out = []
    for r in raw or ():
        if isinstance(r, dict):
            expires_at = r.get("expiresAt")
            out.append(
                ExceptedRule(
                    rule_id=str(r.get("ruleId", "")),
                    rule_name=str(r.get("ruleName", "")),
                    exception_rule_id=str(r.get("exceptionRuleId", "")),
                    exception_rule_name=str(r.get("exceptionRuleName", "")),
                    expires_at=str(expires_at) if expires_at else None,
                )
            )
    return tuple(out)


def _masked_messages(given: Any, sent: Any) -> Optional[List[Dict[str, str]]]:
    """The masked messages, when they are the ones that were sent: as many, each
    with a text."""
    if not isinstance(given, list) or not isinstance(sent, list) or len(given) != len(sent):
        return None
    out = []
    for message, asked in zip(given, sent):
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            return None
        out.append({"role": asked["role"], "content": message["content"]})
    return out


def _usable_masked(stage: str, masked: Any, body: Dict[str, Any]) -> Optional[MaskedContent]:
    """The masked part of an answer, or ``None`` when it does not hold what the
    stage needs."""
    # A caller that did not say it uses masked content would go on with its own.
    if body.get("acceptsMasked") is not True or not isinstance(masked, dict):
        return None
    raw = masked.get("findings")
    findings = {
        str(name): count
        for name, count in (raw.items() if isinstance(raw, dict) else ())
        if isinstance(count, int) and not isinstance(count, bool)
    }
    if stage == "TOOL_CALL":
        arguments = masked.get("arguments")
        if not isinstance(arguments, dict):
            return None
        return MaskedContent(arguments=arguments, findings=findings)
    if stage == "TOOL_RESULT":
        if "result" not in masked:
            return None
        return MaskedContent(result=masked["result"], findings=findings)
    messages = _masked_messages(masked.get("messages"), body.get("messages"))
    return None if messages is None else MaskedContent(messages=messages, findings=findings)


class VerifyClient:
    def __init__(self) -> None:
        # One pooled session per process: a guarded agent makes many small calls,
        # and a fresh TLS handshake each time would dominate their latency.
        self._session = requests.Session()

    def verify(
        self,
        config: GuardConfig,
        *,
        tenant_id: str,
        body: Dict[str, Any],
        timeout_s: float,
    ) -> Verdict:
        tool = (body.get("tool") or {}).get("name", "")
        stage = body["stage"]
        headers = {"Content-Type": "application/json", **config.headers}
        if config.api_key:
            headers["Authorization"] = f"Bearer {config.api_key}"
        url = f"{config.url}/api/t/{tenant_id}/verify"
        start = time.perf_counter()

        def unanswered(error: str) -> Verdict:
            return Verdict(
                tool=tool,
                stage=stage,
                decision=None,
                error=error,
                latency_ms=(time.perf_counter() - start) * 1000,
                session_id=body.get("sessionId"),
            )

        try:
            resp = self._session.post(url, json=body, headers=headers, timeout=timeout_s)
        except requests.Timeout:
            return unanswered(f"timeout after {timeout_s:g}s")
        except requests.RequestException as err:
            return unanswered(type(err).__name__)
        if resp.status_code != 200:
            return unanswered(f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            return unanswered("unreadable response")
        decision: Optional[str] = data.get("decision")
        if decision not in ("ALLOW", "DENY"):
            return unanswered("unreadable response")
        matched_rules = _rules(data.get("matchedRules"))
        # Allowed, but not as it was sent: without the masked content there is nothing
        # to go on with.
        masks = decision == "ALLOW" and (
            isinstance(data.get("masked"), dict)
            or any(r.masks and r.action == "ALLOW" for r in matched_rules)
        )
        masked = _usable_masked(stage, data.get("masked"), body) if masks else None
        mask_missing = masks and masked is None
        return Verdict(
            tool=tool,
            stage=stage,
            decision=decision,
            matched_rules=matched_rules,
            observed_rules=_rules(data.get("observedRules")),
            excepted_rules=_excepted(data.get("exceptedRules")),
            failed=bool(data.get("failed")),
            error="masked content missing or unusable" if mask_missing else None,
            masked=masked,
            masked_findings=tuple(sorted(masked.findings)) if masked is not None else (),
            mask_missing=mask_missing,
            latency_ms=(time.perf_counter() - start) * 1000,
            session_id=body.get("sessionId"),
        )
