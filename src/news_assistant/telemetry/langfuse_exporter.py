"""Official Langfuse SDK adapter with explicit OTel IDs, timing and transport status.

Public OTel span construction preserves original timestamps when queued operations
are exported later. Langfuse's public wrappers attach its observation attributes.
No global tracer provider, automatic instrumentation or content capture is used.
"""

import base64
import os
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep
from urllib.parse import urlsplit

from langfuse import Langfuse, LangfuseGeneration, LangfuseOtelSpanAttributes, LangfuseSpan
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

from news_assistant.telemetry.exporter import Observation


class TelemetrySetupError(ValueError):
    """Safe setup error without credentials or raw validation input."""


@dataclass(frozen=True)
class LangfuseCredentials:
    base_url: str
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)

    def __post_init__(self) -> None:
        try:
            parsed = urlsplit(self.base_url)
            valid = (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.port != 0
                and not parsed.username
                and not parsed.password
                and not parsed.query
                and not parsed.fragment
                and not any(c.isspace() for c in self.base_url)
            )
        except ValueError:
            valid = False
        if not valid or not self.public_key.strip() or not self.secret_key.strip():
            raise TelemetrySetupError("Langfuse endpoint and credentials are required.")

    @classmethod
    def from_environment(
        cls, base_url: str, environ: Mapping[str, str] | None = None
    ) -> "LangfuseCredentials":
        env = os.environ if environ is None else environ
        # Development/smoke profile only; .env is not loaded implicitly.
        return cls(
            base_url=base_url,
            public_key=env.get("LANGFUSE_PUBLIC_KEY", ""),
            secret_key=env.get("LANGFUSE_SECRET_KEY", ""),
        )


_IDS: ContextVar[tuple[int, int] | None] = ContextVar("telemetry_span_ids", default=None)


class _ExplicitIds(RandomIdGenerator):
    def generate_trace_id(self) -> int:
        ids = _IDS.get()
        return ids[0] if ids else super().generate_trace_id()

    def generate_span_id(self) -> int:
        ids = _IDS.get()
        return ids[1] if ids else super().generate_span_id()


class _Transport(SpanExporter):
    """SDK flush alone does not report OTLP failures; retain the transport result."""

    def __init__(self, delegate: SpanExporter):
        self.delegate = delegate
        self.failed = False
        self.acknowledged = 0

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            result = self.delegate.export(spans)
        except Exception:
            self.failed = True
            return SpanExportResult.FAILURE
        if result == SpanExportResult.SUCCESS:
            self.acknowledged += len(spans)
        else:
            self.failed = True
        return result

    def shutdown(self) -> None:
        self.delegate.shutdown()


class LangfuseExporter:
    def __init__(
        self,
        credentials: LangfuseCredentials,
        *,
        span_exporter: SpanExporter | None = None,
        timeout_s: int = 3,
    ):
        if timeout_s < 1:
            raise ValueError("Transport timeout must be positive.")
        self.timeout_s = timeout_s
        if span_exporter is None:
            authorization = base64.b64encode(
                f"{credentials.public_key}:{credentials.secret_key}".encode()
            ).decode("ascii")
            span_exporter = OTLPSpanExporter(
                endpoint=credentials.base_url.rstrip("/") + "/api/public/otel/v1/traces",
                headers={
                    "Authorization": f"Basic {authorization}",
                    "x-langfuse-ingestion-version": "4",
                },
                timeout=timeout_s,
            )
        self._transport = _Transport(span_exporter)
        self.provider = TracerProvider(id_generator=_ExplicitIds(), shutdown_on_exit=False)
        self.client = Langfuse(
            public_key=credentials.public_key,
            secret_key=credentials.secret_key,
            base_url=credentials.base_url,
            timeout=timeout_s,
            debug=False,
            sample_rate=1,
            tracer_provider=self.provider,
            span_exporter=self._transport,
            should_export_span=lambda span: (
                span.instrumentation_scope is not None
                and span.instrumentation_scope.name == "news_assistant.telemetry"
            ),
        )
        self._tracer = self.provider.get_tracer("news_assistant.telemetry")

    @property
    def acknowledged(self) -> int:
        return self._transport.acknowledged

    def export(self, observation: Observation) -> None:
        trace_id, span_id = int(observation.trace_id, 16), int(observation.span_id, 16)
        context = Context()
        if observation.parent_span_id:
            parent = trace.SpanContext(
                trace_id=trace_id,
                span_id=int(observation.parent_span_id, 16),
                is_remote=True,
                trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
            )
            context = trace.set_span_in_context(trace.NonRecordingSpan(parent), context)
        ids_token = _IDS.set((trace_id, span_id))
        try:
            span = self._tracer.start_span(
                observation.name, context=context, start_time=observation.started_ns
            )
        finally:
            _IDS.reset(ids_token)
        try:
            span.set_attribute(
                LangfuseOtelSpanAttributes.TRACE_SESSION_ID, observation.metadata["session_id"]
            )
            content = observation.content or {}
            kwargs = {
                "otel_span": span,
                "langfuse_client": self.client,
                "metadata": observation.metadata,
                "input": content.get("input", content.get("args_redacted")),
                "output": content.get("output"),
                "level": "ERROR"
                if observation.metadata["status"] in {"error", "rejected", "interrupted"}
                else "DEFAULT",
                "status_message": observation.metadata["status"],
            }
            if observation.kind == "generation":
                LangfuseGeneration(
                    **kwargs,
                    model=observation.metadata.get("model"),
                    usage_details=observation.metadata.get("usage"),
                )
            else:
                LangfuseSpan(**kwargs)
                span.set_attribute(LangfuseOtelSpanAttributes.OBSERVATION_TYPE, observation.kind)
            # Completed children arrive before their parents. Override SDK root inference
            # based on explicit topology rather than its live-context bookkeeping.
            span.set_attribute(
                LangfuseOtelSpanAttributes.IS_APP_ROOT, observation.parent_span_id is None
            )
        finally:
            span.end(end_time=observation.ended_ns)
        # The worker serializes this call: SDK queue contains at most one operation.
        if not self.provider.force_flush(timeout_millis=self.timeout_s * 1000):
            raise RuntimeError("Langfuse flush timed out.")
        if self._transport.failed:
            raise RuntimeError("Langfuse transport failed.")

    def verify_trace(
        self, trace_id: str, *, root_span_id: str, run_id: str, wait_s: float = 40
    ) -> bool:
        """Explicit live smoke only; acknowledgement does not prove query visibility."""
        deadline = monotonic() + wait_s
        while monotonic() < deadline:
            try:
                now = datetime.now(UTC)
                result = self.client.api.observations.get_many(
                    trace_id=trace_id,
                    fields="core,basic,metadata",
                    limit=100,
                    from_start_time=now - timedelta(hours=1),
                    to_start_time=now + timedelta(minutes=5),
                    request_options={"timeout_in_seconds": self.timeout_s, "max_retries": 0},
                )
                if self._matches_smoke(result, trace_id, root_span_id, run_id):
                    return True
            except Exception:
                pass
            sleep(min(1, max(0, deadline - monotonic())))
        return False

    @staticmethod
    def _matches_smoke(result, trace_id: str, root_span_id: str, run_id: str) -> bool:
        observations = result.data
        if len(observations) != 6:
            return False
        roots = [o for o in observations if o.parent_observation_id is None]
        generations = [o for o in observations if o.type.upper() == "GENERATION"]
        tools = [o for o in observations if o.type.upper() == "TOOL"]
        if len(roots) != 1 or roots[0].id != root_span_id:
            return False
        if len(generations) != 2 or len(tools) != 3:
            return False
        if any(o.parent_observation_id != root_span_id for o in generations):
            return False
        first = next((o for o in generations if (o.metadata or {}).get("round") == 1), None)
        if first is None or any(o.parent_observation_id != first.id for o in tools):
            return False
        if sorted(o.status_message for o in tools) != ["rejected", "success", "success"]:
            return False
        return all(
            o.trace_id == trace_id
            and o.end_time is not None
            and (o.metadata or {}).get("run_id") == run_id
            for o in observations
        )

    def close(self) -> None:
        try:
            self.client.shutdown()
        finally:
            self.provider.shutdown()
