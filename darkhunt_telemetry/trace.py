"""Trace — port of ``src/trace.ts``.

A :class:`Trace` is a single user-facing interaction. It owns an always-exported
root span carrying the routing fields (tenant / workspace / application) and is
the factory for the generations / spans / events beneath it. Multi-agent handoff
edges are expressed via ``handoff_from`` (which both nests the root under its
caller and records an ``agent_handoff`` link) and :meth:`handoff_token`.

A run that several processes record has no process to own that root span. Each
holds a *share* of the trace (:meth:`Trace.join`): what it records hangs under the
run's token, and the span itself is recorded by whoever opens the trace with that
token.
"""

from __future__ import annotations

import warnings
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator, List, Literal, Optional, Sequence, Type, Union

from opentelemetry import context as context_api
from opentelemetry import trace as trace_api
from opentelemetry.context import Context
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from ._current import use_observation
from ._ids import start_span_as
from ._token import TokenIds, token_ids
from .attributes import ATTR
from .span import (
    ActiveChildHost,
    AttributeWriter,
    HandoffToken,
    span_context_to_token,
    to_otel_links,
    token_to_context,
)
from .types import GuardContext, Metadata, ObservationType

if TYPE_CHECKING:
    from types import TracebackType


def _to_handoff_contexts(
    handoff_from: Optional[Sequence[Union[HandoffToken, Context]]],
) -> List[Context]:
    """Normalize ``handoff_from`` entries (tokens or contexts) into OTel contexts."""
    if not handoff_from:
        return []
    out: List[Context] = []
    for h in handoff_from:
        ctx = token_to_context(h) if isinstance(h, str) else h
        if ctx is not None:
            out.append(ctx)
    return out


def _ids_of(token: HandoffToken) -> TokenIds:
    """What a trace's token says. A token that says nothing is the caller's mistake."""
    ids = token_ids(token)
    if ids is None:
        raise ValueError(
            "DarkhuntTelemetry: `token` is not the token of a trace. Make one with trace_token()."
        )
    return ids


def _to_roles(roles: Optional[Sequence[str]]) -> Optional[List[str]]:
    if roles is None:
        return None
    # One role given as a bare string is one role, not its letters.
    return [roles] if isinstance(roles, str) else list(roles)


class Trace(ActiveChildHost):
    def __init__(
        self,
        tracer,
        *,
        name: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        application_id: Optional[str] = None,
        assessment_run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        user_roles: Optional[Sequence[str]] = None,
        context: Optional[GuardContext] = None,
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Metadata] = None,
        release: Optional[str] = None,
        environment: Optional[str] = None,
        agent: Optional[str] = None,
        links: Optional[Sequence[Context]] = None,
        handoff_from: Optional[Sequence[Union[HandoffToken, Context]]] = None,
        observation_type: ObservationType = "agent",
        input: Any = None,
        output: Any = None,
        start_time: Optional[float] = None,
        token: Optional[HandoffToken] = None,
        _joined: bool = False,
    ) -> None:
        """``token`` is the token this trace is known by, made with
        :func:`~darkhunt_telemetry.trace_token` before the trace is recorded:
        :meth:`handoff_token` returns it.

        It is for a run that several processes record. Each records its steps under
        the token with ``DarkhuntTelemetry.join_trace``, and none of them holds the
        trace while the others work. The one that knows when the run began and ended
        records the trace itself, with this, a ``start_time`` and ``end()``: the steps
        the others recorded are then its children, whichever was sent first.

        The trace is in the token's trace. Its root nests under ``handoff_from[0]``
        when that is in the same trace, as it is for a token made ``within`` it. An
        upstream in another trace stays an ``agent_handoff`` link and is not the
        parent.

        ``_joined`` is internal: use :meth:`Trace.join`.
        """
        self._tracer_obj = tracer
        self._name = name
        # Routing fields are validated upstream by DarkhuntTelemetry.trace().
        self._tenant_id = tenant_id or ""
        self._workspace_id = workspace_id or ""
        self._application_id = application_id or ""
        self._assessment_run_id = assessment_run_id or ""
        self._session_id = session_id
        self._user_id = user_id
        self._user_email = user_email
        self._user_roles = _to_roles(user_roles)
        self._guard_context = context
        self._tags = list(tags) if tags else None
        self._metadata = metadata
        self._release = release
        self._environment = environment
        self._agent = agent
        self._observation_type = observation_type or "agent"
        self._input = input
        self._output = output

        from .span import _to_nanos  # local import to avoid re-export churn

        ids = _ids_of(token) if token is not None else None
        self._root_span: Optional[trace_api.Span]
        self._writer: Optional[AttributeWriter]
        if _joined:
            if ids is None:
                raise ValueError("DarkhuntTelemetry: join_trace needs a `token`.")
            # No span of its own: the trace's span is recorded by another process.
            # What is recorded here hangs under the span the token names.
            self._root_span = None
            self._writer = None
            self._root_context = trace_api.set_span_in_context(
                NonRecordingSpan(
                    SpanContext(
                        trace_id=int(ids.trace_id, 16),
                        span_id=int(ids.span_id, 16),
                        is_remote=True,
                        trace_flags=TraceFlags(ids.trace_flags),
                    )
                ),
                Context(),
            )
            return

        handoff_contexts = _to_handoff_contexts(handoff_from)
        root_links = to_otel_links(list(links or []) + handoff_contexts)
        # Auto-parent the root under handoff_from[0] (the first resolvable handoff
        # context) so a downstream agent's trace NESTS under its caller — the
        # cross-service parentSpanId chain is what the platform reconstructs the
        # topology from. That upstream also stays an agent_handoff LINK. A declared
        # handoff_from[0] wins over any ambient active span. When handoff_from is
        # empty/unresolvable, fall back to the active context.
        #
        # EXCEPT when ``agent`` is set. Node identity is resolved once per trace id,
        # from that group's merged attributes, so two agents sharing a trace collapse
        # onto whichever service.name merged first — silently, and dependent on span
        # order. Rather than document "don't nest agents", make it unrepresentable: an
        # agent-scoped trace is always a fresh root, ignoring handoff_from[0] AND any
        # ambient span (a shared HTTP/server span would otherwise merge every agent
        # running beneath it). An empty Context() carries no span, hence no parent.
        # Upstreams stay agent_handoff LINKS above — which is what topology
        # reconstruction resolves edges from — so only the cross-agent parentSpanId
        # chain is given up, not the edge.
        #
        # AND when a ``token`` names another trace than the parent's. A span is in
        # its parent's trace, and the steps other processes recorded under the token
        # are in the token's: nested under that parent, the root would leave them
        # behind.
        if agent is not None:
            parent_context = Context()
        else:
            parent_context = handoff_contexts[0] if handoff_contexts else context_api.get_current()
        if ids is not None:
            parent = trace_api.get_current_span(parent_context).get_span_context()
            if not parent.is_valid or format(parent.trace_id, "032x") != ids.trace_id:
                parent_context = Context()
        if ids is None:
            self._root_span = tracer.start_span(
                name or "trace",
                context=parent_context,
                links=root_links or None,
                start_time=_to_nanos(start_time),
            )
        else:
            self._root_span = start_span_as(
                tracer,
                ids,
                name or "trace",
                context=parent_context,
                links=root_links or None,
                start_time=_to_nanos(start_time),
            )
            got = self._root_span.get_span_context()
            if self._root_span.is_recording() and format(got.span_id, "016x") != ids.span_id:
                # A tracer that is not this SDK's: what was recorded under the token
                # by others is not under this span.
                warnings.warn(
                    "darkhunt-telemetry: this tracer does not take a trace's token; it is ignored",
                    stacklevel=2,
                )
        self._root_context = trace_api.set_span_in_context(self._root_span, parent_context)
        self._writer = AttributeWriter(self._root_span)
        self._apply_trace_attrs()

    @classmethod
    def join(
        cls,
        tracer,
        token: HandoffToken,
        *,
        name: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        application_id: Optional[str] = None,
        assessment_run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        user_roles: Optional[Sequence[str]] = None,
        context: Optional[GuardContext] = None,
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Metadata] = None,
        release: Optional[str] = None,
        environment: Optional[str] = None,
        agent: Optional[str] = None,
    ) -> "Trace":
        """A share of a trace that another process records: see
        ``DarkhuntTelemetry.join_trace``.

        It takes who and what the run is for, which every step recorded here
        carries. What only the trace's own span says, such as its input, its links
        and when it began, belongs to the process that records the trace itself.
        """
        return cls(
            tracer,
            name=name,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            application_id=application_id,
            assessment_run_id=assessment_run_id,
            session_id=session_id,
            user_id=user_id,
            user_email=user_email,
            user_roles=user_roles,
            context=context,
            tags=tags,
            metadata=metadata,
            release=release,
            environment=environment,
            agent=agent,
            token=token,
            _joined=True,
        )

    # --- ActiveChildHost wiring ---
    @property
    def _tracer(self):
        return self._tracer_obj

    @property
    def _trace_ref(self) -> "Trace":
        return self

    @property
    def _parent_context(self) -> Context:
        return self._root_context

    # --- accessors ---
    @property
    def name(self) -> Optional[str]:
        return self._name

    @property
    def context(self) -> Context:
        """OTel context of the trace's root span."""
        return self._root_context

    def handoff_token(self) -> HandoffToken:
        """A serializable :data:`HandoffToken` for this agent's entry span. Pass
        it to a downstream agent's ``handoff_from`` to record the handoff as an
        ``agent_handoff`` span link. The root span is always exported, so it
        resolves."""
        return span_context_to_token(
            trace_api.get_current_span(self._root_context).get_span_context()
        )

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def workspace_id(self) -> str:
        return self._workspace_id

    @property
    def application_id(self) -> str:
        return self._application_id

    @property
    def assessment_run_id(self) -> str:
        return self._assessment_run_id

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def user_id(self) -> Optional[str]:
        return self._user_id

    @property
    def user_email(self) -> Optional[str]:
        return self._user_email

    @property
    def user_roles(self) -> Optional[List[str]]:
        """The roles your application says the person has, such as
        ``administrator``. Sent with guard checks, where a rule's condition can
        read them; not recorded on spans."""
        return self._user_roles

    @property
    def guard_context(self) -> Optional[GuardContext]:
        """What your application says about the situation, by name, such as
        ``{"conversation": "channel"}``: the ``context`` this trace was given. Sent
        with guard checks, where a rule's condition reads it as ``context.<name>``;
        not recorded on spans. (:attr:`context` is OpenTelemetry's.)"""
        return self._guard_context

    @property
    def agent(self) -> Optional[str]:
        """Logical agent owning this trace — the topology node identity."""
        return self._agent

    # --- mutation ---
    def update(
        self,
        *,
        name: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        application_id: Optional[str] = None,
        assessment_run_id: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        user_email: Optional[str] = None,
        user_roles: Optional[Sequence[str]] = None,
        context: Optional[GuardContext] = None,
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Metadata] = None,
        release: Optional[str] = None,
        environment: Optional[str] = None,
        observation_type: Optional[ObservationType] = None,
        output: Any = None,
    ) -> "Trace":
        if name is not None:
            self._name = name
        if tenant_id is not None:
            self._tenant_id = tenant_id
        if workspace_id is not None:
            self._workspace_id = workspace_id
        if application_id is not None:
            self._application_id = application_id
        if assessment_run_id is not None:
            self._assessment_run_id = assessment_run_id
        if session_id is not None:
            self._session_id = session_id
        if user_id is not None:
            self._user_id = user_id
        if user_email is not None:
            self._user_email = user_email
        if user_roles is not None:
            self._user_roles = _to_roles(user_roles)
        if context is not None:
            self._guard_context = context
        if tags is not None:
            self._tags = list(tags)
        if metadata is not None:
            self._metadata = metadata
        if release is not None:
            self._release = release
        if environment is not None:
            self._environment = environment
        if observation_type is not None:
            self._observation_type = observation_type
        if output is not None:
            self._output = output
        self._apply_trace_attrs()
        return self

    def end(self, end_time: Optional[float] = None) -> None:
        """Ends the trace's span. A share of a trace recorded elsewhere has none
        to end."""
        from .span import _to_nanos

        if self._root_span is not None:
            self._root_span.end(end_time=_to_nanos(end_time))

    @contextmanager
    def activate(self) -> Iterator["Trace"]:
        """Make this trace the current run for the ``with`` block.

        Two things become current: the root span, in the ambient OTel context
        (so spans opened without an explicit parent nest under it), and this
        trace, as :func:`~darkhunt_telemetry.current_observation` — which is how
        code the agent framework calls, such as a guarded tool, finds the run it
        belongs to.

        Lifecycle is unchanged: this neither starts nor ends the trace. Combine
        it with the trace's own ``with`` block when you want both::

            with dh.trace("claims", session_id=claim_id) as t, t.activate():
                ...
        """
        token = context_api.attach(self._root_context)
        try:
            with use_observation(self):
                yield self
        finally:
            context_api.detach(token)

    # --- context manager (lifecycle only) ---
    def __enter__(self) -> "Trace":
        """Enter a ``with`` block that guarantees the trace's root span is ended
        on exit.

        NOTE: this only guarantees END; it does NOT make the root span the
        ACTIVE OTel context. Use the ``start_active_*`` helpers on the trace when
        you also need child/ambient spans to nest under it.
        """
        return self

    def __exit__(
        self,
        exc_type: "Optional[Type[BaseException]]",
        exc: "Optional[BaseException]",
        tb: "Optional[TracebackType]",
    ) -> Literal[False]:
        """End the root span on ``with``-block exit. Never suppresses the
        exception."""
        self.end()
        return False

    # --- internals ---
    def _apply_trace_attrs(self) -> None:
        span = self._root_span
        if span is None or self._writer is None:
            return
        span.set_attribute(ATTR.OBSERVATION_TYPE, self._observation_type)
        # Overrides the Resource service.name for this trace group — see ``agent``.
        if self._agent:
            span.set_attribute(ATTR.SERVICE_NAME, self._agent)
        span.set_attribute(ATTR.TENANT_ID, self._tenant_id)
        span.set_attribute(ATTR.WORKSPACE_ID, self._workspace_id)
        span.set_attribute(ATTR.APPLICATION_ID, self._application_id)
        span.set_attribute(ATTR.ASSESSMENT_RUN_ID, self._assessment_run_id)
        if self._name:
            span.set_attribute(ATTR.TRACE_NAME, self._name)
        if self._session_id:
            span.set_attribute(ATTR.SESSION_ID, self._session_id)
        if self._user_id:
            span.set_attribute(ATTR.USER_ID, self._user_id)
        if self._user_email:
            span.set_attribute(ATTR.USER_EMAIL, self._user_email)
        if self._tags:
            span.set_attribute(ATTR.TRACE_TAGS, ",".join(self._tags))
        if self._release:
            span.set_attribute(ATTR.RELEASE, self._release)
        if self._environment:
            span.set_attribute(ATTR.ENVIRONMENT, self._environment)
        if self._metadata:
            self._writer.apply_metadata(self._metadata)
        self._writer.set_io(ATTR.OBSERVATION_INPUT, self._input)
        self._writer.set_io(ATTR.OBSERVATION_OUTPUT, self._output)


__all__ = ["Trace", "HandoffToken"]
