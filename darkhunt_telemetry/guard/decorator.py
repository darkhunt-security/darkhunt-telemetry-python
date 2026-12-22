"""``@guard`` — ask Darkhunt before a tool runs, and before its output is used.

A guarded call makes up to two checks against the guardrail manager's
``/verify``:

* ``TOOL_CALL`` with the arguments, before the function runs. A block here means
  the function never runs.
* ``TOOL_RESULT`` with what it returned (``after=True``, the default), before the
  caller sees it. A block here means the function ran but its output is withheld.

A rule can also mask part of either and let the rest through: the function then runs
with the masked arguments, and the caller gets the masked result.

Each check is recorded as a ``guardrail`` span under the tool's span. The tool
span is the active one when the caller already opened it for this tool (it is
reused, not nested), otherwise the guard opens one under the current trace.
Outside any trace the checks still run — routed by the guard configuration — but
nothing is recorded and there is no session to tie them together.

The decorator does not depend on an agent framework: it wraps the function, so it
works wherever the function is called from. Put it *under* the framework's own
tool decorator, so the framework still reads the original name, docstring and
type hints (``functools.wraps`` carries them over)::

    @function_tool
    @guard
    def send_to_insurer(claim_id: str, documents: list[str]) -> str: ...
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import math
import re
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple, Union

from .._current import current_observation
from ..serialization import safe_json_dumps
from .client import VerifyClient
from .config import GuardConfig, get_config
from .verdict import DarkhuntBlocked, MaskedContent, Verdict, refusal

OnDeny = Union[str, Callable[[Verdict], Any]]
#: ``(masked, original) -> arguments``, each by parameter name.
ApplyArgs = Callable[[Dict[str, Any], Dict[str, Any]], Mapping[str, Any]]
#: ``(masked, original) -> result``.
ApplyResult = Callable[[Any, Any], Any]
#: Puts masked content to use. False when it cannot be: the call is then blocked.
TakeMasked = Callable[[MaskedContent], bool]

# Framework context objects (the OpenAI Agents SDK's RunContextWrapper, a bound
# method's self) are not the tool's arguments and are often not serializable.
DEFAULT_EXCLUDE = ("self", "cls", "ctx", "context", "run_context", "wrapper")

_client = VerifyClient()
_warned: set = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        warnings.warn(message, stacklevel=4)


def _json_safe(value: Any) -> Any:
    """``value`` as plain JSON types, via the SDK's lenient encoder."""
    return json.loads(safe_json_dumps(value))


def _capped(value: Any, limit: int) -> Any:
    encoded = safe_json_dumps(value)
    if len(encoded.encode("utf-8")) <= limit:
        return json.loads(encoded)
    # Too big to send whole: send the beginning as text and say so. A rule on
    # content sees the first `limit` bytes; one on the tool name is unaffected.
    head = encoded.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    return {"truncated": True, "bytes": len(encoded.encode("utf-8")), "head": head}


# What /verify accepts: more roles, or a longer one, and it refuses the whole check.
_MAX_ROLES = 20
_MAX_ROLE_LENGTH = 64


def _units(text: str) -> Optional[int]:
    """The length in UTF-16 units, as the TypeScript SDK counts it, so both SDKs send
    the same. It is never more lenient than counting characters. ``None`` for half a
    surrogate pair, which is not text: it is left out and never fails the check."""
    try:
        return len(text.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        return None


def _sendable(role: Any) -> bool:
    units = _units(role) if isinstance(role, str) else None
    return units is not None and 0 < units <= _MAX_ROLE_LENGTH


_MAX_CONTEXT_NAMES = 20
_MAX_CONTEXT_VALUES = 20
_MAX_CONTEXT_VALUE_LENGTH = 256
_CONTEXT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")


def _context_scalar(value: Any) -> bool:
    if isinstance(value, str):
        units = _units(value)
        return units is not None and units <= _MAX_CONTEXT_VALUE_LENGTH
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, int)  # a bool is one too


def _context_to_send(trace: Any, cfg: GuardConfig) -> Optional[Dict[str, Any]]:
    """What the caller says about the situation as ``/verify`` takes it, or ``None``
    when there is nothing to send. One value it would not take refuses the whole
    check, so that value is left out instead."""
    said = getattr(trace, "guard_context", None)
    context: Any = cfg.context if said is None else said
    if context is None:
        return None
    # Not always a mapping of values: untyped code may pass anything here.
    complete = isinstance(context, Mapping)
    usable: Dict[str, Any] = {}
    for name, value in context.items() if complete else ():
        if value is None:
            continue  # Nothing said, as anywhere else in the SDK.
        sent: Any = None
        if isinstance(name, str) and _CONTEXT_NAME.fullmatch(name):
            if isinstance(value, (list, tuple, set, frozenset)):
                sent = [v for v in value if _context_scalar(v)][:_MAX_CONTEXT_VALUES] or None
                complete = complete and sent is not None and len(sent) == len(value)
            elif _context_scalar(value):
                sent = value
        if sent is None or len(usable) == _MAX_CONTEXT_NAMES:
            complete = False
            continue
        usable[name] = sent
    if not complete:
        _warn_once(
            "context",
            "darkhunt guard: part of the context was not sent: a check carries at most "
            f"{_MAX_CONTEXT_NAMES} names of 1 to 64 letters, digits, '_', '-' or '.', starting "
            f"with a letter, each with at most {_MAX_CONTEXT_VALUES} strings (up to "
            f"{_MAX_CONTEXT_VALUE_LENGTH} characters), numbers or booleans. Rules that read the "
            "context may decide differently.",
        )
    return usable or None


def _place_of(g: Any) -> Dict[str, str]:
    """Where a check is recorded, as ``/verify`` takes it: the trace, and the
    check's own ``guardrail`` span. Darkhunt keeps them with the decision, which
    is what ties a rule event to its place in the trace. Empty for a check that
    is not recorded."""
    otel = getattr(g, "otel_span", None)
    recorded = otel.get_span_context() if otel is not None else None
    if recorded is None or not recorded.is_valid:
        return {}
    return {
        "traceId": format(recorded.trace_id, "032x"),
        "spanId": format(recorded.span_id, "016x"),
    }


def _roles_to_send(roles: Any) -> Optional[List[str]]:
    """The person's roles as ``/verify`` takes them, or ``None`` when there are
    none to send."""
    if not roles:
        return None
    # Not always a list: one role may arrive as a bare string, and an AGT snapshot
    # holds whatever the host put in it.
    given = list(roles) if isinstance(roles, (list, tuple, set, frozenset)) else [roles]
    sendable = [r for r in given if _sendable(r)]
    usable = list(dict.fromkeys(sendable))
    if len(sendable) != len(given) or len(usable) > _MAX_ROLES:
        _warn_once(
            "roles",
            "darkhunt guard: some of the person's roles were not sent: a check carries at "
            f"most {_MAX_ROLES} roles of 1 to {_MAX_ROLE_LENGTH} characters. Rules that read "
            "roles may decide differently.",
        )
    return usable[:_MAX_ROLES] or None


def _trace_of(host: Any) -> Any:
    if host is None:
        return None
    return getattr(host, "trace", host)  # a Span has .trace; a Trace is its own


def _service_name(trace: Any) -> Optional[str]:
    resource = getattr(getattr(trace, "_tracer_obj", None), "resource", None)
    attrs = getattr(resource, "attributes", None) or {}
    name = attrs.get("service.name")
    return str(name) if name else None


def _status(v: Verdict) -> Optional[str]:
    """One line for the check's span, or ``None`` for a check that found nothing."""
    if v.blocked:
        return f"Blocked: {v.reason}"
    if v.denied or v.mask_missing:
        return f"Would block ({v.mode}): {v.reason}"
    if v.masked is not None:
        return f"Masked: {v.reason}"
    if not v.unanswered and (v.masked_findings or any(r.action == "ALLOW" for r in v.mask_rules)):
        return f"Would mask ({v.mode}): {v.reason}"
    if v.observed_rules:
        return f"Observed: {v.observed_rules[0].rule_name}"
    return v.reason if v.unanswered else None


def record_verdict(g: Any, span: Any, v: Verdict) -> None:
    """Write one check onto its ``guardrail`` span ``g`` and, when it blocked,
    mark the tool ``span``. Shared with the AGT integration."""
    if g is None:
        return
    meta: Dict[str, Any] = {
        "guard.stage": v.stage,
        "guard.decision": v.decision or "NONE",
        "guard.blocked": v.blocked,
        "guard.mode": v.mode,
        "guard.latency_ms": round(v.latency_ms, 1),
    }
    deciding = v.deciding_rule
    if deciding is not None:
        meta["guard.rule_id"] = deciding.rule_id
        meta["guard.rule_name"] = deciding.rule_name
        meta["guard.matched_rules"] = [r.rule_name for r in v.matched_rules]
    if v.observed_rules:
        meta["guard.observed_rules"] = [r.rule_name for r in v.observed_rules]
    if v.requires_approval:
        meta["guard.requires_approval"] = True
    if v.excepted_rules:
        meta["guard.excepted_rules"] = [r.rule_name for r in v.excepted_rules]
        meta["guard.approved_by"] = list(
            dict.fromkeys(r.exception_rule_name for r in v.excepted_rules)
        )
    if v.masked is not None:
        meta["guard.masked"] = True
    if v.masked_findings:
        meta["guard.masked_findings"] = list(v.masked_findings)
    if v.failed:
        meta["guard.failed"] = True
    if v.error:
        meta["guard.error"] = v.error
    g.update(metadata=meta, output={k.split(".", 1)[1]: val for k, val in meta.items()})
    status = _status(v)
    flagged = status is not None or v.failed
    g.end(level="WARNING" if flagged else None, status_message=status)
    if v.blocked and getattr(span, "observation_type", None) == "tool":
        span.update(
            level="WARNING",
            status_message=status,
            metadata={"guard.blocked_at": v.stage, "guard.executed": v.stage != "TOOL_CALL"},
        )


def blocks(cfg: GuardConfig, v: Verdict) -> bool:
    """Whether ``v`` stops the step under ``cfg``'s mode and fail mode."""
    if cfg.mode != "enforce":
        return False
    if v.mask_missing:
        return True
    if v.unanswered:
        return cfg.fail == "closed"
    return v.denied


def settle(
    cfg: GuardConfig, answer: Verdict, session_id: Optional[str], take: Optional[TakeMasked] = None
) -> Verdict:
    """What an answer comes to under ``cfg``: whether it blocks, and what to use
    instead. ``take`` is called with the masked content in enforce mode only, as only
    enforce blocks. Shared with the content checks and the AGT integration."""
    enforced = cfg.mode == "enforce"
    v = answer
    if enforced and v.masked is not None and take is not None and not take(v.masked):
        v = replace(v, mask_missing=True, error="masked content could not be put to use")
    blocked = blocks(cfg, v)
    return replace(
        v,
        mode=cfg.mode,
        blocked=blocked,
        session_id=session_id,
        masked=v.masked if enforced and not blocked else None,
    )


def _is_plain(value: Any) -> bool:
    """Whether ``value`` is what its JSON says it is, so that JSON can stand in for it.
    Not so for a model, a date or an enum: the tool gets something else than it wants."""
    if type(value) in (list, tuple):
        return all(_is_plain(v) for v in value)
    if type(value) is dict:
        return all(type(k) is str and _is_plain(v) for k, v in value.items())
    return value is None or type(value) in (str, int, float, bool)


def _apply_masked(masked: Any, sent: Any, original: Any) -> Any:
    """One argument with what was masked in its place. Raises when there is no exact
    way back."""
    if masked == sent:
        return original
    if not _is_plain(original):
        raise ValueError("masked inside an argument that is not plain data")
    return tuple(masked) if type(original) is tuple else masked


class _Use:
    """What one call goes on with: its own arguments and result, or the masked ones."""

    def __init__(self, guarded: "_Guarded", a: tuple, kw: dict, args: Dict[str, Any]) -> None:
        self.guarded = guarded
        self.a = a
        self.kw = kw
        #: The arguments as they are sent and recorded.
        self.args = args
        self.result: Any = None

    def take_arguments(self, masked: MaskedContent) -> bool:
        arguments = masked.arguments or {}
        try:
            self.a, self.kw = self.guarded.with_masked(arguments, self.args, self.a, self.kw)
        except Exception:  # noqa: BLE001 — no way back means the call is blocked
            return False
        self.args = arguments
        return True

    def take_result(self, masked: MaskedContent) -> bool:
        # Of a result over the size limit this is the masked beginning, in the shape it
        # was sent in: the rest was not checked, and the original holds what was masked.
        apply = self.guarded.apply_result
        try:
            self.result = masked.result if apply is None else apply(masked.result, self.result)
        except Exception:  # noqa: BLE001 — the caller's code cannot go on with it
            return False
        return True


class _Guarded:
    def __init__(
        self,
        fn: Callable[..., Any],
        name: str,
        after: bool,
        on_deny: OnDeny,
        exclude: Tuple[str, ...],
        config: Union[GuardConfig, Callable[[], GuardConfig], None],
        apply_args: Optional[ApplyArgs],
        apply_result: Optional[ApplyResult],
    ) -> None:
        self.fn = fn
        self.name = name
        self.after = after
        self.on_deny = on_deny
        self.exclude = exclude
        self._config = config
        self.apply_args = apply_args
        self.apply_result = apply_result
        self._signature = inspect.signature(fn)

    # --- inputs ---
    def config(self) -> GuardConfig:
        if self._config is None:
            return get_config()
        return self._config() if callable(self._config) else self._config

    def arguments(self, a: tuple, kw: dict) -> Dict[str, Any]:
        """The call's arguments by parameter name — ``/verify`` takes an object."""
        try:
            named = self._named(self._signature.bind_partial(*a, **kw))
        except TypeError:
            return _json_safe({"args": list(a), **kw})
        return _json_safe(named)

    def _named(self, bound: inspect.BoundArguments) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for pname, value in bound.arguments.items():
            if pname in self.exclude:
                continue
            kind = self._signature.parameters[pname].kind
            if kind is inspect.Parameter.VAR_KEYWORD:
                out.update(value)
            else:
                out[pname] = value
        return out

    def with_masked(self, masked: Dict[str, Any], sent: dict, a: tuple, kw: dict) -> tuple:
        """The call as ``(args, kwargs)`` with the masked arguments in place: the way
        back from :meth:`arguments`. Raises when there is no exact one."""
        bound = self._signature.bind_partial(*a, **kw)
        original = self._named(bound)
        now: Mapping[str, Any]
        if self.apply_args is not None:
            now = self.apply_args(masked, dict(original))
        else:
            now = {n: _apply_masked(masked[n], sent[n], v) for n, v in original.items()}
        if set(now) != set(original) or set(masked) != set(sent):
            raise ValueError("the masked arguments are not the ones that were sent")
        for pname, value in list(bound.arguments.items()):
            if pname in self.exclude:
                continue
            if self._signature.parameters[pname].kind is inspect.Parameter.VAR_KEYWORD:
                bound.arguments[pname] = {n: now[n] for n in value}
            else:
                bound.arguments[pname] = now[pname]
        return bound.args, bound.kwargs

    # --- the tool span ---
    @contextmanager
    def tool_span(self, host: Any, args: Dict[str, Any]) -> Iterator[Tuple[Any, bool]]:
        """``(span, opened)``. Reuses the active span when it is already this
        tool's; opens one under the current trace or span otherwise."""
        if host is None:
            yield None, False
            return
        if (
            getattr(host, "observation_type", None) == "tool"
            and getattr(host, "tool_name", None) == self.name
        ):
            yield host, False
            return
        with host.start_active_span(
            self.name, observation_type="tool", tool_name=self.name, tool_arguments=args
        ) as span:
            yield span, True

    # --- one check ---
    def request(
        self, cfg: GuardConfig, host: Any, stage: str, call_id: str, args: dict, result: Any
    ) -> Tuple[Optional[str], dict]:
        trace = _trace_of(host)
        tenant = getattr(trace, "tenant_id", None) or cfg.tenant_id
        tool: Dict[str, Any] = {"name": self.name, "callId": call_id, "arguments": args}
        if stage == "TOOL_RESULT":
            tool["result"] = _capped(result, cfg.max_result_bytes)
        body = {
            "stage": stage,
            "workspaceId": getattr(trace, "workspace_id", None) or cfg.workspace_id,
            "applicationId": getattr(trace, "application_id", None) or cfg.application_id,
            "sessionId": getattr(trace, "session_id", None),
            "userId": getattr(trace, "user_id", None),
            "userEmail": getattr(trace, "user_email", None),
            "userRoles": _roles_to_send(getattr(trace, "user_roles", None)),
            "context": _context_to_send(trace, cfg),
            "source": cfg.source or getattr(trace, "agent", None) or _service_name(trace),
            "acceptsMasked": True,
            "tool": tool,
        }
        return tenant, {k: v for k, v in body.items() if v}

    def check(
        self,
        cfg: GuardConfig,
        host: Any,
        span: Any,
        stage: str,
        call_id: str,
        args: dict,
        result: Any,
        take: TakeMasked,
    ) -> Verdict:
        tenant, body = self.request(cfg, host, stage, call_id, args, result)
        if host is None:
            _warn_once(
                "no-run",
                f"darkhunt guard: {self.name} was called outside an active trace, so its "
                "checks carry no session — rules over a session's history cannot apply. "
                "Wrap the agent run in `with trace.activate():`.",
            )
        g = (
            span.span(f"darkhunt.guard.{stage.lower()}", observation_type="guardrail")
            if span is not None
            else None
        )
        body.update(_place_of(g))
        if not tenant:
            _warn_once(
                "no-tenant", "darkhunt guard: no tenant id (DARKHUNT_TENANT_ID); checks are skipped"
            )
            v = Verdict(tool=self.name, stage=stage, decision=None, error="no tenant configured")
        else:
            timeout = cfg.call_timeout_s if stage == "TOOL_CALL" else cfg.result_timeout_s
            v = _client.verify(cfg, tenant_id=tenant, body=body, timeout_s=timeout)
        v = settle(cfg, v, body.get("sessionId"), take)
        self.record(g, span, v)
        if cfg.on_verdict is not None:
            try:
                cfg.on_verdict(v)
            except Exception as err:  # noqa: BLE001 — a reporting hook must not break the tool
                _warn_once("hook", f"darkhunt guard: on_verdict raised {err!r}")
        return v

    record = staticmethod(record_verdict)

    # --- what the caller gets instead ---
    def refuse(self, v: Verdict, span: Any, opened: bool) -> Any:
        if self.on_deny == "raise":
            raise DarkhuntBlocked(v)
        value = self.on_deny(v) if callable(self.on_deny) else refusal(v)
        if opened:
            span.update(output=value)
        return value

    # --- the call ---
    def call(self, a: tuple, kw: dict) -> Any:
        cfg = self.config()
        if cfg.mode == "off":
            return self.fn(*a, **kw)
        args = self.arguments(a, kw)
        host = current_observation()
        with self.tool_span(host, args) as (span, opened):
            call_id = (
                span.otel_span.get_span_context().span_id.to_bytes(8, "big").hex()
                if span is not None
                else uuid.uuid4().hex
            )
            use = _Use(self, a, kw, args)
            pre = self.check(cfg, host, span, "TOOL_CALL", call_id, args, None, use.take_arguments)
            if pre.blocked:
                return self.refuse(pre, span, opened)
            if pre.masked is not None and opened:
                span.update(tool_arguments=use.args)
            use.result = self.fn(*use.a, **use.kw)
            if self.after:
                post = self.check(
                    cfg, host, span, "TOOL_RESULT", call_id, use.args, use.result, use.take_result
                )
                if post.blocked:
                    return self.refuse(post, span, opened)
            if opened:
                span.update(output=use.result)
            return use.result

    async def acall(self, a: tuple, kw: dict) -> Any:
        cfg = self.config()
        if cfg.mode == "off":
            return await self.fn(*a, **kw)
        args = self.arguments(a, kw)
        host = current_observation()
        with self.tool_span(host, args) as (span, opened):
            call_id = (
                span.otel_span.get_span_context().span_id.to_bytes(8, "big").hex()
                if span is not None
                else uuid.uuid4().hex
            )
            use = _Use(self, a, kw, args)
            pre = await self._acheck(
                cfg, host, span, "TOOL_CALL", call_id, args, None, use.take_arguments
            )
            if pre.blocked:
                return self.refuse(pre, span, opened)
            if pre.masked is not None and opened:
                span.update(tool_arguments=use.args)
            use.result = await self.fn(*use.a, **use.kw)
            if self.after:
                post = await self._acheck(
                    cfg, host, span, "TOOL_RESULT", call_id, use.args, use.result, use.take_result
                )
                if post.blocked:
                    return self.refuse(post, span, opened)
            if opened:
                span.update(output=use.result)
            return use.result

    async def _acheck(
        self,
        cfg: GuardConfig,
        host: Any,
        span: Any,
        stage: str,
        call_id: str,
        args: dict,
        result: Any,
        take: TakeMasked,
    ) -> Verdict:
        # requests is synchronous; to_thread keeps the event loop free and copies
        # the context, so the check still sees the current run.
        return await asyncio.to_thread(
            self.check, cfg, host, span, stage, call_id, args, result, take
        )


def guard(
    fn: Optional[Callable[..., Any]] = None,
    *,
    name: Optional[str] = None,
    after: bool = True,
    on_deny: OnDeny = "return",
    exclude: Tuple[str, ...] = DEFAULT_EXCLUDE,
    config: Union[GuardConfig, Callable[[], GuardConfig], None] = None,
    apply_args: Optional[ApplyArgs] = None,
    apply_result: Optional[ApplyResult] = None,
) -> Any:
    """Guard a tool function. Use bare (``@guard``) or with options.

    ``name``      the tool name rules match on; defaults to the function's name.
    ``after``     also check the result before returning it (default ``True``).
    ``on_deny``   ``"return"`` (default) returns a refusal string the model can read;
                  ``"raise"`` raises :class:`DarkhuntBlocked`; a callable receives the
                  :class:`Verdict` and its return value is returned instead.
    ``exclude``   parameters left out of the arguments sent for checking.
    ``config``    a :class:`GuardConfig`, or a callable returning one, instead of the
                  process-wide configuration.
    ``apply_args``
                  how arguments a rule masked become the arguments of the call: gets the
                  masked ones, plain JSON, and the originals, each by parameter name, and
                  returns the ones to use, by the same names. Needed only when something
                  can be masked inside an argument that is not plain data (a model, a
                  date): without it the call is then blocked. Raise when there is no exact
                  way back; the call is blocked too.
    ``apply_result``
                  what the caller gets for a result a rule masked: gets its masked form,
                  plain JSON, and the original. For a caller whose code reads the result,
                  e.g. an id in it. Raise when that code could not go on with it; the
                  result is then withheld. Never return a part of the original that
                  differs from the masked form: that is what was masked. Default: the
                  masked form.
    """

    def wrap(f: Callable[..., Any]) -> Callable[..., Any]:
        if not (inspect.isroutine(f) or isinstance(f, functools.partial)):
            raise TypeError(
                f"darkhunt guard: cannot guard {f!r} — it is not a function. If a framework "
                "decorator already turned it into a tool object, put @guard below it."
            )
        if inspect.isgeneratorfunction(f) or inspect.isasyncgenfunction(f):
            raise TypeError(
                f"darkhunt guard: {getattr(f, '__name__', f)} is a generator; streaming tools "
                "cannot be guarded yet — their output is not complete until it has been consumed."
            )
        tool_name = name or getattr(f, "__name__", None) or repr(f)
        guarded = _Guarded(
            f, tool_name, after, on_deny, tuple(exclude), config, apply_args, apply_result
        )
        if inspect.iscoroutinefunction(f):

            @functools.wraps(f)
            async def async_wrapper(*a: Any, **kw: Any) -> Any:
                return await guarded.acall(a, kw)

            async_wrapper.__darkhunt_guard__ = guarded  # type: ignore[attr-defined]
            return async_wrapper

        @functools.wraps(f)
        def wrapper(*a: Any, **kw: Any) -> Any:
            return guarded.call(a, kw)

        wrapper.__darkhunt_guard__ = guarded  # type: ignore[attr-defined]
        return wrapper

    return wrap(fn) if fn is not None else wrap
