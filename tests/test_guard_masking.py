"""Rules that mask, against a stub /verify server: what the tool runs with, what the
caller gets, what is recorded, and that the original never goes on by mistake."""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest
from conftest import CARD, MARKER

from darkhunt_telemetry.agt import DarkhuntPolicy
from darkhunt_telemetry.attributes import ATTR
from darkhunt_telemetry.guard import (
    GuardConfig,
    acheck_output,
    check_input,
    check_output,
    configure_guard,
    guard,
    refusal,
)
from darkhunt_telemetry.trace import Trace

META = ATTR.METADATA_PREFIX


def _configure(verify, **kw):
    kw.setdefault("mode", "enforce")
    kw.setdefault("fail", "open")
    return configure_guard(GuardConfig(url=verify.url, api_key="dh-test", **kw))


def _trace(mem, **kw):
    return Trace(
        mem.tracer, name="agent", tenant_id="t1", workspace_id="ws1", application_id="app1", **kw
    )


def _recorded(mem):
    return json.dumps([dict(s.attributes) for s in mem.spans()], default=str)


# --- a tool's arguments ---


def test_the_tool_runs_with_the_masked_arguments_and_those_are_recorded(mem, verify):
    seen = []
    _configure(verify, on_verdict=seen.append)
    verify.mask("TOOL_CALL", "send")
    ran = []

    @guard
    def send(to: str, *lines: str, note: str = "", **more: object) -> str:
        ran.append((to, lines, note, more))
        return "sent"

    t = _trace(mem)
    with t.activate():
        assert send("gp", "a", f"card {CARD}", note="n", ref=CARD, count=3) == "sent"
    t.end()

    assert ran == [("gp", ("a", f"card {MARKER}"), "n", {"ref": MARKER, "count": 3})]
    assert all(r["body"]["acceptsMasked"] is True for r in verify.requests)
    # The check of the result says what the tool ran with, not what was asked for.
    assert verify.requests[1]["body"]["tool"]["arguments"]["ref"] == MARKER
    v = seen[0]
    assert v.decision == "ALLOW" and not v.blocked and v.reason == "Mask card numbers"
    assert v.masked.findings == {"credit_card": 2} and v.masked_findings == ("credit_card",)
    assert [r.rule_id for r in v.mask_rules] == ["r-5"]
    (check,) = mem.by_name("darkhunt.guard.tool_call")
    assert check.attributes[ATTR.STATUS_MESSAGE] == "Masked: Mask card numbers"
    assert check.attributes[ATTR.OBSERVATION_LEVEL] == "WARNING"
    assert check.attributes[META + "guard.masked"] is True
    assert json.loads(check.attributes[META + "guard.masked_findings"]) == ["credit_card"]
    assert CARD not in _recorded(mem) and MARKER in _recorded(mem)


def test_what_was_not_masked_reaches_the_tool_as_it_was_given(mem, verify):
    _configure(verify)
    verify.mask("TOOL_CALL", "book")
    ran = []

    @guard
    def book(ctx, day: date, cards: tuple, on_done) -> None:
        ran.append((ctx, day, cards, on_done))

    ctx, done = object(), print
    with _trace(mem).activate():
        book(ctx, date(2026, 12, 22), ("x", CARD), done)
    assert ran == [(ctx, date(2026, 12, 22), ("x", MARKER), done)]


class Payment:
    """A typed argument, as a model class would be: its JSON is only its text."""

    def __init__(self, card):
        self.card = card

    def __str__(self):
        return f"Payment({self.card})"


def test_masked_inside_an_argument_that_is_not_plain_data_blocks_without_apply_args(mem, verify):
    seen = []
    _configure(verify, on_verdict=seen.append)
    verify.mask("TOOL_CALL", "pay")
    ran = []

    def pay(payment: Payment, note: str) -> str:
        ran.append((payment, note))
        return "paid"

    def back(masked, original):
        assert masked == {"payment": f"Payment({MARKER})", "note": "n"}
        return {**original, "payment": Payment(MARKER)}

    def refuses(masked, original):
        raise ValueError("no exact way back")

    with _trace(mem).activate():
        out = guard(pay)(Payment(CARD), "n")
        assert out == "Blocked by Darkhunt: Mask card numbers. The pay tool was not run."
        assert ran == [] and seen[0].blocked and seen[0].mask_missing and seen[0].masked is None
        assert guard(apply_args=refuses)(pay)(Payment(CARD), "n") == out
        assert guard(apply_args=lambda m, o: {"note": "n"})(pay)(Payment(CARD), "n") == out
        assert ran == []
        assert guard(apply_args=back)(pay)(Payment(CARD), "n") == "paid"
    ((payment, note),) = ran
    assert (payment.card, note) == (MARKER, "n")


# --- a tool's result ---


def test_the_caller_gets_the_masked_result_and_it_is_what_is_recorded(mem, verify):
    _configure(verify)
    verify.mask("TOOL_RESULT", "get_customer")

    @guard
    def get_customer() -> dict:
        return {"name": "Example Person", "card": CARD}

    @guard(name="get_customer")
    async def get_customer_async() -> dict:
        return {"name": "Example Person", "card": CARD}

    t = _trace(mem)
    with t.activate():
        assert get_customer() == {"name": "Example Person", "card": MARKER}
        assert asyncio.run(get_customer_async()) == {"name": "Example Person", "card": MARKER}
    t.end()
    assert CARD not in _recorded(mem)


def test_a_masked_result_over_the_limit_is_the_masked_beginning_never_the_original(mem, verify):
    _configure(verify, max_result_bytes=64)
    verify.mask("TOOL_RESULT", "read_file")

    @guard
    def read_file() -> str:
        return f"{CARD} " + "x" * 500

    with _trace(mem).activate():
        out = read_file()
    assert out["truncated"] is True and MARKER in out["head"]
    assert CARD not in json.dumps(out)


def test_apply_result_decides_what_a_masked_result_becomes_or_refuses_it(mem, verify):
    _configure(verify)
    verify.mask("TOOL_RESULT", "find")

    def find() -> list:
        return [{"id": "o-1", "note": CARD}]

    def keep(masked, original):
        assert original == [{"id": "o-1", "note": CARD}]
        return [r["note"] for r in masked]

    def refuses(masked, original):
        raise ValueError("an id was masked")

    with _trace(mem).activate():
        assert guard(apply_result=keep)(find)() == [MARKER]
        assert guard(apply_result=refuses)(find)() == (
            "Withheld by Darkhunt: Mask card numbers. "
            "The find tool ran, but its output was withheld."
        )


# --- the modes, and answers that cannot be used ---


def test_shadow_replaces_nothing_and_says_what_would_be_masked(mem, verify):
    seen = []
    configure_guard(GuardConfig(url=verify.url, mode="shadow", on_verdict=seen.append))
    verify.mask("TOOL_CALL", "echo")
    verify.mask("TOOL_RESULT", "echo")

    @guard
    def echo(text: str) -> str:
        return text

    with _trace(mem).activate():
        assert echo(CARD) == CARD
        verify.mask("OUTPUT", "")
        v = check_output(CARD, accepts_masked=True)
    assert v.masked is None and v.masked_text is None and not v.blocked
    assert [(s.masked, s.masked_findings) for s in seen] == [(None, ("credit_card",))] * 3
    (check,) = mem.by_name("darkhunt.guard.tool_call")
    assert check.attributes[ATTR.STATUS_MESSAGE] == "Would mask (shadow): Mask card numbers"
    assert META + "guard.masked" not in check.attributes


@pytest.mark.parametrize("masked", [None, {}, {"arguments": "x"}, {"arguments": {"other": 1}}])
@pytest.mark.parametrize("fail", ["open", "closed"])
def test_never_goes_on_with_the_original_when_the_masked_content_is_no_use(
    mem, verify, masked, fail
):
    _configure(verify, fail=fail)
    verify.rules[("TOOL_CALL", "echo")] = {
        "decision": "ALLOW",
        "matchedRules": [
            {"ruleId": "r-5", "ruleName": "Mask card numbers", "action": "ALLOW", "masks": True}
        ],
        "masked": masked,
    }
    ran = []

    @guard
    def echo(text: str) -> None:
        ran.append(text)

    with _trace(mem).activate():
        assert echo(CARD).startswith("Blocked by Darkhunt: Mask card numbers.")
    assert ran == []


def test_the_rule_that_denied_is_named_where_one_that_masks_matched_first(mem, verify):
    _configure(verify)
    verify.rules[("TOOL_CALL", "echo")] = {
        "decision": "DENY",
        "matchedRules": [
            {"ruleId": "r-5", "ruleName": "Mask card numbers", "action": "ALLOW", "masks": True},
            {"ruleId": "r-1", "ruleName": "No keys", "action": "DENY"},
        ],
    }

    @guard
    def echo(text: str) -> str:
        return text

    with _trace(mem).activate():
        assert echo("x") == "Blocked by Darkhunt: No keys. The echo tool was not run."
    (check,) = mem.by_name("darkhunt.guard.tool_call")
    assert check.attributes[META + "guard.rule_id"] == "r-1"


# --- the request and the answer ---


def test_a_caller_that_uses_it_gets_the_masked_text_and_that_is_recorded(mem, verify):
    _configure(verify)
    verify.mask("OUTPUT", "")
    with _trace(mem).activate():
        v = check_output(f"Card {CARD}.", accepts_masked=True)
        plain = check_output("No card.", accepts_masked=True)
        from_async = asyncio.run(acheck_output(CARD, accepts_masked=True))
    assert not v.blocked and v.masked_text == f"Card {MARKER}."
    assert plain.masked_text is None and plain.masked is None
    assert from_async.masked_text == MARKER
    assert CARD not in _recorded(mem)


def test_without_accepts_masked_such_a_rule_blocks(mem, verify):
    _configure(verify)
    verify.mask("INPUT", "")
    with _trace(mem).activate():
        v = check_input(CARD)
    assert "acceptsMasked" not in verify.requests[0]["body"]
    assert v.blocked and v.masked is None
    assert refusal(v).startswith("Blocked by Darkhunt: Mask card numbers.")


def test_masked_messages_come_back_in_their_places_and_not_as_one_text(mem, verify):
    _configure(verify)
    verify.mask("INPUT", "")
    messages = [{"role": "system", "content": "Be brief."}, {"content": f"Card {CARD}"}]
    with _trace(mem).activate():
        v = check_input(messages, accepts_masked=True)
    assert v.masked.messages == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": f"Card {MARKER}"},
    ]
    assert v.masked_text is None


@pytest.mark.parametrize("messages", [[], [{"role": "assistant"}], "x"])
def test_messages_that_are_not_the_ones_sent_block(mem, verify, messages):
    _configure(verify)
    verify.rules[("OUTPUT", "")] = {"decision": "ALLOW", "masked": {"messages": messages}}
    with _trace(mem).activate():
        v = check_output(CARD, accepts_masked=True)
    assert v.blocked and v.unanswered and v.masked is None
    assert v.reason == "Darkhunt unavailable (masked content missing or unusable)"


# --- AGT ---


def test_agt_denies_where_a_rule_masks_since_it_cannot_use_masked_content(mem, verify):
    _configure(verify)
    verify.mask("TOOL_CALL", "send_wire")
    call = {"name": "send_wire", "args": {"memo": CARD}, "id": "c"}
    with _trace(mem, context={"conversation": "channel"}).activate():
        verdict = DarkhuntPolicy().evaluate(
            {
                "input": {
                    "intervention_point": "pre_tool_call",
                    "snapshot": {"tool_call": call},
                }
            }
        )
    assert verdict["decision"] == "deny" and verdict["message"] == "Mask card numbers"
    body = verify.requests[0]["body"]
    assert "acceptsMasked" not in body and body["context"] == {"conversation": "channel"}
