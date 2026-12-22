"""Thread-safe web façade for the existing long-lived OpenCode agents."""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from config.environments import (
    ENVIRONMENT_MAP,
    OPENCODE_ALLOWED_MCP_KEY,
    OPENCODE_MAX_CONTEXT_CHARS_KEY,
    OPENCODE_MESSAGE_QUEUE_KEY,
    OPENCODE_REFERENCE_INLINE_MAX_BYTES_KEY,
    OPENCODE_REFERENCE_INLINE_MAX_ITEMS_KEY,
    OPENCODE_REFERENCE_INLINE_TOTAL_BYTES_KEY,
    OPENCODE_REPOSITORY_GIT_PULL_KEY,
    OPENCODE_REPOSITORY_MCP_KEY,
)
from config.mcp_profiles import (
    AUTODEPLOY_COPILOT_TOOLS,
    AUTODEPLOY_MCP_NAME,
    setting_enabled,
)
from forms.registry import FormRegistry
from opencode_integration.agent import ConversationEvent, FormExtractorAgent
from opencode_integration.client import opencode_context_tokens, opencode_message_duration
from opencode_integration.client_v2 import supports_native_chat
from opencode_integration.copilot import (
    CopilotOutcome,
    UnifiedCopilot,
    detect_ticket_reference,
    visible_assistant_text,
)
from opencode_integration.context_builder import (
    DEFAULT_MAX_CONTEXT_CHARS,
    HARD_MAX_CONTEXT_CHARS,
    MAX_ITSM_AI_INSTRUCTIONS_CHARS,
    BuiltContext,
    fit_context_to_budget,
    redact_text,
    sanitize,
)
from opencode_integration.form_search import SemanticFormSearchSession
from opencode_integration.researcher import RepositoryResearcher
from opencode_integration.thinking import decide_copilot_thinking, decide_extractor_thinking
from opencode_integration.workflow import ExtractionDirective
from webapp.ai_drafts import FormDraftStore
from webapp.form_runtime import form_version
from webapp.reference_mentions import ReferenceMentionService


_log = logging.getLogger("web.ai")


@dataclass
class WebEvent:
    sequence: int
    kind: str
    timestamp: float
    payload: dict[str, Any]


@dataclass
class WebCopilotSession:
    id: str
    copilot: UnifiedCopilot
    provider_id: str
    model_id: str
    default_variant: str
    variants: tuple[str, ...]
    form_search: SemanticFormSearchSession
    title: str = "Новый диалог"
    title_custom: bool = False
    context_limit: int = 0
    tokens_used: int = 0
    generation_started_at: float = 0.0
    created_at: float = field(default_factory=time.time)
    events: list[WebEvent] = field(default_factory=list)
    sequence: int = 0
    busy: bool = False
    queue_supported: bool = False
    queue_ready: bool = False
    active_thinking: str = ""
    job_id: str = ""
    cancel_event: Optional[threading.Event] = None
    last_progress: str = ""
    operator_messages: list[str] = field(default_factory=list)
    turn_candidates: list[dict[str, Any]] = field(default_factory=list)
    turn_candidates_job_id: str = ""
    turn_draft_id: str = ""
    turn_draft_ids: list[str] = field(default_factory=list)
    turn_draft_job_id: str = ""
    refining_draft_id: str = ""
    active_environment: str = ""
    active_researcher: Optional[RepositoryResearcher] = None
    condition: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def emit(self, kind: str, payload: Mapping[str, Any]) -> WebEvent:
        with self.condition:
            self.sequence += 1
            event = WebEvent(
                self.sequence,
                kind,
                time.time(),
                dict(payload),
            )
            self.events.append(event)
            self.events = self.events[-1000:]
            self.condition.notify_all()
            return event

    def after(self, sequence: int, timeout: float = 15.0) -> list[WebEvent]:
        with self.condition:
            available = [item for item in self.events if item.sequence > sequence]
            if not available:
                self.condition.wait(timeout)
                available = [item for item in self.events if item.sequence > sequence]
            return list(available)


@dataclass(frozen=True)
class AIHandoff:
    token: str
    session_id: str
    form_id: str
    context: Any
    extraction: ExtractionDirective
    provider_id: str
    model_id: str
    variants: tuple[str, ...]
    created_at: float


@dataclass
class ExtractionJob:
    id: str
    handoff: AIHandoff
    environment: str
    current_values: dict[str, Any]
    status: str = "pending"
    progress: str = "Подготовка…"
    result: Optional[dict[str, Any]] = None
    error: str = ""
    draft_id: str = ""
    agent: Optional[FormExtractorAgent] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class WebAIService:
    def __init__(self, container: Any) -> None:
        self.container = container
        self._sessions: dict[str, WebCopilotSession] = {}
        self._native_sessions: dict[str, WebCopilotSession] = {}
        self._handoffs: dict[str, AIHandoff] = {}
        self._extractions: dict[str, ExtractionJob] = {}
        self._drafts = FormDraftStore(container)
        self._reference_mentions = ReferenceMentionService(container)
        self._lock = threading.RLock()
        self._session_discovery_at = 0.0
        self._session_discovery_client = 0

    def create_session(self) -> dict[str, Any]:
        session = self._new_session()
        with self._lock:
            self._sessions[session.id] = session
        return self.snapshot(session.id, include_events=True)

    def open_native_chat(self, environment: str, ticket_id: str = "") -> dict[str, Any]:
        manager = self.container.opencode_manager
        client = manager.client
        status = manager.status
        if environment not in ENVIRONMENT_MAP:
            raise ValueError("Неизвестное окружение")
        if not client or status.state != "ready" or not supports_native_chat(status.version):
            raise RuntimeError("Для встроенного чата нужен подключённый OpenCode 2.6.6 или новее в ветке 2.x")
        session = self._new_session(native=True)
        session.active_environment = environment
        try:
            sid = session.copilot.prepare_native_chat(
                environment=environment, ticket_id=ticket_id.strip(), provider_id=session.provider_id,
                model_id=session.model_id, variant=session.default_variant,
            )
            if manager.client is not client or client.base_url != status.address.rstrip("/"):
                raise RuntimeError("Подключение OpenCode изменилось. Повторите попытку.")
            # Never grant a browser automatic access to an independently managed server.
            pair = client.native_pair_code() if status.ownership == "owned" else None
        except Exception:
            session.copilot.close()
            raise
        with self._lock:
            self._native_sessions[session.id] = session
        return {"address": client.base_url, "session_id": sid, "pair": pair, "mcp": self.container.settings.mcp_enabled,
                "provider": session.provider_id, "model": session.model_id}

    def _new_session(self, *, native: bool = False) -> WebCopilotSession:
        client = self.container.opencode_manager.client
        if client is None:
            raise RuntimeError("OpenCode Server не подключён")
        model_catalog = client.configured_model_catalog(agent_name="autodeploy-copilot")
        if not model_catalog.models:
            raise RuntimeError("В opencode.json не найдено настроенных моделей")
        selected = model_catalog.default
        if native and selected is None:
            raise RuntimeError("Настройте модель по умолчанию в OpenCode и повторите попытку")
        if selected is None:
            first = model_catalog.models[0]
            provider_id, model_id, default_variant = first.provider_id, first.model_id, ""
        else:
            provider_id, model_id, default_variant = (
                selected.provider_id,
                selected.model_id,
                selected.variant,
            )
        model = next((
            item for item in model_catalog.models
            if item.provider_id == provider_id and item.model_id == model_id
        ), None)
        if model is None:
            raise RuntimeError(
                "Модель по умолчанию отсутствует среди доступных моделей opencode.json"
            )
        workflow_id = secrets.token_urlsafe(24)
        session = self._compose_session(
            workflow_id=workflow_id,
            provider_id=provider_id,
            model_id=model_id,
            default_variant=default_variant,
            variants=tuple(model.variants),
            context_limit=model.context_limit,
        )
        session.emit("system", {
            "title": "Сессия готова",
            "detail": "История и контекст сохраняются между сообщениями.",
        })
        return session

    def _compose_session(
        self,
        *,
        workflow_id: str,
        provider_id: str,
        model_id: str,
        default_variant: str,
        variants: tuple[str, ...],
        context_limit: int = 0,
        title: str = "Новый диалог",
        title_custom: bool = False,
        opencode_session_id: str = "",
        created_at: Optional[float] = None,
        events: Optional[list[WebEvent]] = None,
    ) -> WebCopilotSession:
        client = self.container.opencode_manager.client
        if client is None:
            raise RuntimeError("OpenCode Server не подключён")
        values = self.container.env_manager.load()
        services = self.container.service_provider(
            self.container.env_manager, self.container.new_http_client()
        )
        allowed_mcp = self._csv(values.get(OPENCODE_ALLOWED_MCP_KEY, ""))
        if self.container.settings.mcp_enabled:
            allowed_mcp = list(dict.fromkeys((*allowed_mcp, AUTODEPLOY_MCP_NAME)))
        forms = tuple(FormRegistry().all_forms())
        plugin_allow_tools, plugin_ask_tools = (
            self.container.plugin_ai_policy.copilot_tools()
            if self.container.settings.mcp_enabled
            else ((), ())
        )
        copilot = UnifiedCopilot(
            client,
            services.itsm,
            services.tfs,
            forms=forms,
            allowed_mcp=allowed_mcp,
            repository_mcp=values.get(OPENCODE_REPOSITORY_MCP_KEY, ""),
            allow_repository_git_pull=setting_enabled(
                values.get(OPENCODE_REPOSITORY_GIT_PULL_KEY), default=True
            ),
            max_context_chars=self._integer(
                values.get(OPENCODE_MAX_CONTEXT_CHARS_KEY), 120_000
            ),
            trusted_mcp_tools=(
                {
                    AUTODEPLOY_MCP_NAME: tuple(dict.fromkeys(
                        (*AUTODEPLOY_COPILOT_TOOLS, *plugin_allow_tools)
                    ))
                }
                if self.container.settings.mcp_enabled
                else {}
            ),
            trusted_mcp_ask_tools=(
                {AUTODEPLOY_MCP_NAME: plugin_ask_tools}
                if self.container.settings.mcp_enabled and plugin_ask_tools
                else {}
            ),
            workflow_id=workflow_id,
            prompt_override=self.container.itsm_prompt_settings.prompt_for,
            mcp_configuration=self.container.mcp_management.session_configuration,
        )
        if opencode_session_id:
            copilot.resume_session(opencode_session_id)
        restored_events = list(events or [])
        restored_tokens = next((
            int(event.payload.get("tokens_used") or 0)
            for event in reversed(restored_events)
            if event.kind == "assistant"
        ), 0)
        return WebCopilotSession(
            id=workflow_id,
            copilot=copilot,
            provider_id=provider_id,
            model_id=model_id,
            default_variant=default_variant,
            variants=variants,
            form_search=SemanticFormSearchSession(client, forms=forms),
            queue_supported=getattr(client, "supports_message_queue", False) is True,
            title=title,
            title_custom=title_custom,
            context_limit=max(0, int(context_limit)),
            tokens_used=max(0, restored_tokens),
            created_at=created_at or time.time(),
            events=restored_events,
            sequence=max((event.sequence for event in restored_events), default=0),
        )

    def list_sessions(self) -> dict[str, Any]:
        """List Copilot workflows that can be resumed by the web client.

        OpenCode persists its own session transcript.  This list intentionally
        contains only sessions created through AutoDeploy because they also own
        Python-side draft, permission and form-search state.
        """
        self._restore_sessions_from_opencode()
        with self._lock:
            sessions = list(self._sessions.values())
        items = []
        for session in sessions:
            updated_at = (
                session.events[-1].timestamp
                if session.events
                else session.created_at
            )
            items.append({
                "id": session.id,
                "title": session.title,
                "created_at": session.created_at,
                "updated_at": updated_at,
                "busy": session.busy,
                "provider_id": session.provider_id,
                "model_id": session.model_id,
                "opencode_session_id": session.copilot.session_id,
            })
        items.sort(key=lambda item: float(item["updated_at"]), reverse=True)
        return {"items": items}

    def _restore_sessions_from_opencode(self) -> None:
        client = self.container.opencode_manager.client
        if client is None:
            return
        now = time.monotonic()
        client_identity = id(client)
        with self._lock:
            if (
                self._session_discovery_client == client_identity
                and now - self._session_discovery_at < 5.0
            ):
                return
            self._session_discovery_client = client_identity
            self._session_discovery_at = now
        try:
            remote_sessions = client.list_sessions(timeout=min(10.0, client.timeout))
            catalog = client.configured_model_catalog(agent_name="autodeploy-copilot")
        except Exception:
            _log.debug("opencode session discovery failed", exc_info=True)
            return
        default = catalog.default
        fallback_model = catalog.models[0] if catalog.models else None
        for remote in remote_sessions:
            metadata = remote.get("metadata")
            if (
                not isinstance(metadata, Mapping)
                or metadata.get("source") != "gravitee-autodeploy-ui-copilot"
            ):
                continue
            workflow_id = str(metadata.get("workflow_id") or "").strip()
            remote_id = str(remote.get("id") or "").strip()
            if not workflow_id or not remote_id:
                continue
            with self._lock:
                if workflow_id in self._sessions:
                    continue
            raw_model = (
                remote.get("model")
                if isinstance(remote.get("model"), Mapping)
                else {}
            )
            provider_id = str(
                raw_model.get("providerID")
                or (default.provider_id if default else "")
                or (fallback_model.provider_id if fallback_model else "")
            )
            model_id = str(
                raw_model.get("modelID")
                or raw_model.get("id")
                or (default.model_id if default else "")
                or (fallback_model.model_id if fallback_model else "")
            )
            model = next(
                (
                    item
                    for item in catalog.models
                    if item.provider_id == provider_id and item.model_id == model_id
                ),
                fallback_model,
            )
            if model is None:
                continue
            try:
                history = self._history_from_opencode(client.list_session_messages(remote_id))
                raw_time = remote.get("time") if isinstance(remote.get("time"), Mapping) else {}
                created_at = self._timestamp_seconds(raw_time.get("created")) or time.time()
                fallback_title = next((
                    self._short_title(str(event.payload.get("text") or ""))
                    for event in history
                    if event.kind == "user"
                ), "Новый диалог")
                remote_title = self._usable_opencode_title(remote.get("title"))
                restored = self._compose_session(
                    workflow_id=workflow_id,
                    provider_id=provider_id,
                    model_id=model_id,
                    default_variant=str(
                        raw_model.get("variant")
                        or (default.variant if default else "")
                    ),
                    variants=tuple(model.variants),
                    context_limit=model.context_limit,
                    title=remote_title[:80] if remote_title else fallback_title,
                    opencode_session_id=remote_id,
                    created_at=created_at,
                    events=history,
                )
            except Exception:
                _log.debug("opencode session restore failed id=%s", remote_id, exc_info=True)
                continue
            with self._lock:
                self._sessions.setdefault(workflow_id, restored)

    @classmethod
    def _history_from_opencode(
        cls, messages: Sequence[Mapping[str, Any]]
    ) -> list[WebEvent]:
        events: list[WebEvent] = []
        sequence = 0
        assistant_messages: list[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = []

        def append(kind: str, timestamp: float, payload: Mapping[str, Any]) -> None:
            nonlocal sequence
            sequence += 1
            events.append(WebEvent(sequence, kind, timestamp, dict(payload)))

        def flush_assistant_turn() -> None:
            """Restore the exact text/tool order of one OpenCode turn."""
            nonlocal assistant_messages
            if not assistant_messages:
                return

            flattened: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
            for info, parts in assistant_messages:
                flattened.extend((info, part) for part in parts)
            text_indexes = [
                index
                for index, (_info, part) in enumerate(flattened)
                if visible_assistant_text(part)
            ]
            tool_indexes = [
                index
                for index, (_info, part) in enumerate(flattened)
                if part.get("type") == "tool"
            ]
            if tool_indexes:
                last_tool_index = tool_indexes[-1]
                final_text_indexes = {
                    index for index in text_indexes if index > last_tool_index
                }
            else:
                final_text_indexes = set(text_indexes)

            final_text: list[str] = []
            final_info: Mapping[str, Any] = assistant_messages[-1][0]
            message_drafts: list[dict[str, Any]] = []
            message_candidates: list[dict[str, Any]] = []
            started_at: Optional[float] = None
            completed_at: Optional[float] = None
            started_ms: Optional[float] = None
            completed_ms: Optional[float] = None
            tokens_used = 0

            for info, _parts in assistant_messages:
                timing = info.get("time") if isinstance(info.get("time"), Mapping) else {}
                raw_created = timing.get("created")
                raw_completed = timing.get("completed")
                if isinstance(raw_created, (int, float)) and not isinstance(raw_created, bool):
                    started_ms = (
                        float(raw_created)
                        if started_ms is None
                        else min(started_ms, float(raw_created))
                    )
                if isinstance(raw_completed, (int, float)) and not isinstance(raw_completed, bool):
                    completed_ms = (
                        float(raw_completed)
                        if completed_ms is None
                        else max(completed_ms, float(raw_completed))
                    )
                created = cls._timestamp_seconds(timing.get("created"))
                completed = cls._timestamp_seconds(timing.get("completed"))
                if created is not None:
                    started_at = created if started_at is None else min(started_at, created)
                if completed is not None:
                    completed_at = completed if completed_at is None else max(completed_at, completed)
                current_tokens = opencode_context_tokens(info)
                if current_tokens:
                    tokens_used = current_tokens

            for index, (info, part) in enumerate(flattened):
                info_time = info.get("time") if isinstance(info.get("time"), Mapping) else {}
                fallback_timestamp = (
                    cls._timestamp_seconds(info_time.get("created")) or time.time()
                )
                part_type = str(part.get("type") or "")
                if part_type == "text":
                    text = visible_assistant_text(part)
                    if not text:
                        continue
                    if index in final_text_indexes:
                        final_text.append(text)
                        final_info = info
                    else:
                        part_time = (
                            part.get("time")
                            if isinstance(part.get("time"), Mapping)
                            else {}
                        )
                        append(
                            "assistant_note",
                            cls._timestamp_seconds(part_time.get("start"))
                            or fallback_timestamp,
                            {
                                "text": text,
                                "part_id": str(part.get("id") or ""),
                                "thinking": str(info.get("variant") or "—"),
                            },
                        )
                    continue
                if part_type != "tool":
                    continue

                state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
                status = str(state.get("status") or "completed")
                output_value = state.get("output", "")
                tool_name = str(part.get("tool") or state.get("title") or "MCP tool")
                decoded_output: Any = output_value
                if isinstance(decoded_output, str):
                    try:
                        decoded_output = json.loads(decoded_output)
                    except (TypeError, ValueError):
                        pass
                if (
                    status == "completed"
                    and tool_name.endswith("semantic_search_forms")
                    and isinstance(decoded_output, Mapping)
                    and isinstance(decoded_output.get("items"), list)
                ):
                    message_candidates = [
                        {key: item.get(key) for key in ("form_id", "title", "reason", "score")}
                        for item in decoded_output["items"] if isinstance(item, Mapping)
                    ]
                if (
                    status == "completed"
                    and tool_name.endswith("prepare_form_draft")
                    and isinstance(decoded_output, Mapping)
                    and decoded_output.get("draft_id")
                    and decoded_output.get("form_id")
                ):
                    message_drafts.append({
                        "draft_id": str(decoded_output["draft_id"]),
                        "form_id": str(decoded_output["form_id"]),
                        "environment": str(decoded_output.get("environment") or ""),
                        "valid": bool(decoded_output.get("valid")),
                        "revision": int(decoded_output.get("revision") or 1),
                    })
                event = ConversationEvent(
                    "error" if status == "error" else "tool",
                    tool_name,
                    cls._safe_detail(state.get("input", "")),
                    call_id=str(part.get("id") or part.get("callID") or ""),
                    status=status,
                    input_detail=cls._safe_detail(state.get("input", "")),
                    output_detail=cls._safe_detail(
                        state.get("error", "")
                        if status == "error"
                        else state.get("output", "")
                    ),
                    duration_seconds=UnifiedCopilot._tool_duration_seconds(state, None),
                )
                state_time = (
                    state.get("time")
                    if isinstance(state.get("time"), Mapping)
                    else {}
                )
                append(
                    "agent_event",
                    cls._timestamp_seconds(state_time.get("start"))
                    or fallback_timestamp,
                    dataclasses.asdict(event),
                )

            answer = "\n\n".join(final_text).strip()
            if answer:
                final_time = (
                    final_info.get("time")
                    if isinstance(final_info.get("time"), Mapping)
                    else {}
                )
                assistant_payload: dict[str, Any] = {
                    "text": answer,
                    "thinking": str(final_info.get("variant") or "—"),
                    "elapsed_seconds": (
                        (completed_ms - started_ms) / 1000.0
                        if started_ms is not None
                        and completed_ms is not None
                        and completed_ms >= started_ms
                        else opencode_message_duration(final_info)
                    ),
                    "tokens_used": tokens_used,
                }
                if len(message_drafts) == 1:
                    assistant_payload.update({
                        "intent": "single_form",
                        "selected_form_id": message_drafts[0]["form_id"],
                        "draft_id": message_drafts[0]["draft_id"],
                    })
                elif message_drafts:
                    assistant_payload.update({
                        "intent": "execution_plan",
                        "drafts": message_drafts,
                    })
                elif message_candidates:
                    assistant_payload.update({"intent": "clarification", "form_candidates": message_candidates})
                append(
                    "assistant",
                    completed_at
                    or cls._timestamp_seconds(final_time.get("completed"))
                    or cls._timestamp_seconds(final_time.get("created"))
                    or time.time(),
                    assistant_payload,
                )
            assistant_messages = []

        for message in messages:
            info = (
                message.get("info")
                if isinstance(message.get("info"), Mapping)
                else {}
            )
            parts = (
                message.get("parts")
                if isinstance(message.get("parts"), (list, tuple))
                else ()
            )
            role = str(info.get("role") or "")
            timestamp = cls._timestamp_seconds(
                (info.get("time") if isinstance(info.get("time"), Mapping) else {}).get("created")
            ) or time.time()
            if role == "user":
                raw_text = "\n".join(
                    str(part.get("text") or "")
                    for part in parts
                    if isinstance(part, Mapping) and part.get("type") == "text"
                )
                match = re.search(
                    r"BEGIN_OPERATOR_REQUEST\s*(.*?)\s*END_OPERATOR_REQUEST",
                    raw_text,
                    re.DOTALL,
                )
                if not match:
                    continue
                flush_assistant_turn()
                operator_text = match.group(1).strip()
                try:
                    parsed = json.loads(operator_text)
                    operator_text = str(parsed)
                except Exception:
                    pass
                append(
                    "user",
                    timestamp,
                    {
                        "text": operator_text,
                        "thinking": str(info.get("variant") or "—"),
                    },
                )
                continue
            if role == "assistant":
                assistant_messages.append((
                    info,
                    tuple(part for part in parts if isinstance(part, Mapping)),
                ))
        flush_assistant_turn()
        if events:
            events.insert(0, WebEvent(0, "system", events[0].timestamp, {
                "title": "Сессия восстановлена из OpenCode",
                "detail": "История загружена с локального OpenCode Server.",
            }))
        return events[-1000:]

    @staticmethod
    def _timestamp_seconds(value: Any) -> Optional[float]:
        if not isinstance(value, (int, float)) or value <= 0:
            return None
        return float(value) / 1000.0 if value > 10_000_000_000 else float(value)

    def snapshot(self, session_id: str, *, include_events: bool = True) -> dict[str, Any]:
        session = self._session(session_id)
        return {
            **self._queue_state(session),
            "id": session.id,
            "title": session.title,
            "busy": session.busy,
            "job_id": session.job_id or None,
            "provider_id": session.provider_id,
            "model_id": session.model_id,
            "default_variant": session.default_variant,
            "variants": list(session.variants),
            "tokens_used": session.tokens_used,
            "context_limit": session.context_limit,
            "generation_started_at": (
                session.generation_started_at or None
            ),
            "opencode_session_id": session.copilot.session_id,
            "form_search_session_id": session.form_search.session_id,
            "form_search_url": (
                self.container.opencode_manager.client.session_web_url(
                    session.form_search.session_id
                )
                if self.container.opencode_manager.client
                and session.form_search.session_id
                else None
            ),
            "opencode_url": (
                self.container.opencode_manager.client.session_web_url(session.copilot.session_id)
                if self.container.opencode_manager.client and session.copilot.session_id
                else None
            ),
            "events": [dataclasses.asdict(item) for item in session.events] if include_events else [],
        }

    def start_message(
        self,
        session_id: str,
        *,
        message: str,
        environment: str,
        ticket_id: Optional[str],
        provider_id: str,
        model_id: str,
        thinking: str,
        mentions: Sequence[Mapping[str, Any]] = (),
        draft_context: Any = None,
        refining_draft_id: str = "",
        ticket_context_provided: bool = False,
        _resume_queue: bool = False,
        _resume_message_id: str | None = None,
        delivery: str = "queue",
    ) -> dict[str, Any]:
        message = str(message).strip()
        if not message or len(message) > 20_000:
            raise ValueError("Сообщение должно содержать от 1 до 20000 символов")
        if environment not in ENVIRONMENT_MAP:
            raise ValueError("Неизвестное окружение")
        resolved_mentions = self._reference_mentions.resolve(environment, mentions)
        if delivery not in {"queue", "steer"}:
            raise ValueError("Некорректный режим отправки")
        session = self._draft_session(session_id) if refining_draft_id else self._session(session_id)
        with session.condition:
            if session.busy:
                if refining_draft_id or draft_context is not None or _resume_queue:
                    raise RuntimeError("Предыдущий запрос ещё выполняется")
                return self._enqueue_message(
                    session, message=message, environment=environment, ticket_id=ticket_id,
                    provider_id=provider_id, model_id=model_id, thinking=thinking,
                    resolved_mentions=resolved_mentions,
                    delivery=delivery,
                )
            if session.queue_supported and not _resume_queue and session.copilot.queued_messages():
                raise RuntimeError("Сначала продолжите или очистите очередь OpenCode")
            selected_provider = provider_id.strip() or session.provider_id
            selected_model = model_id.strip() or session.model_id
            variants, context_limit = self._model_details(
                selected_provider, selected_model
            )
            actual_thinking, thinking_reason = self._resolve_copilot_thinking(
                thinking,
                variants,
                bool(
                    ticket_context_provided
                    or ticket_id
                    or detect_ticket_reference(message)
                ),
            )
            session.provider_id = selected_provider
            session.model_id = selected_model
            session.variants = variants
            session.context_limit = context_limit
            session.busy = True
            session.queue_ready = False
            session.active_thinking = actual_thinking
            session.generation_started_at = time.time()
            session.job_id = secrets.token_urlsafe(16)
            session.cancel_event = threading.Event()
            session.last_progress = ""
            session.turn_candidates = []
            session.turn_candidates_job_id = ""
            session.turn_draft_id = ""
            session.turn_draft_ids = []
            session.turn_draft_job_id = ""
            session.refining_draft_id = refining_draft_id
            session.active_environment = environment
            if session.title == "Новый диалог" and not session.title_custom:
                session.title = self._short_title(message)
            job_id = session.job_id
            generation_started_at = session.generation_started_at
        if not _resume_queue:
            session.emit("user", {
                "text": message,
                "ticket_id": str(ticket_id or "").strip() or None,
                "mentions": [
                    {
                        "catalog": item["catalog"],
                        "resource": item["resource"],
                        "identifier": item["identifier"],
                        "label": item["label"],
                    }
                    for item in resolved_mentions
                ],
                "thinking": actual_thinking,
                "provider_id": selected_provider,
                "model_id": selected_model,
                "context_limit": context_limit,
                "session_title": session.title,
            })
        clean_message = redact_text(message.strip())[:20_000]
        if not session.copilot.mcp_native:
            session.operator_messages.append(clean_message)
            # Legacy extractor handoff only. OpenCode already owns Copilot history.
            while len(session.operator_messages) > 30 or sum(
                len(item) for item in session.operator_messages
            ) > 60_000:
                session.operator_messages.pop(0)
        session.emit("progress", {
            "text": "OpenCode начинает обработку",
            "thinking": actual_thinking,
            "thinking_reason": thinking_reason,
            "generation_started_at": generation_started_at,
        })

        def worker() -> None:
            started = time.monotonic()

            def progress(text: str) -> None:
                clean = str(text).strip()
                if not clean or clean == session.last_progress:
                    return
                session.last_progress = clean
                session.emit("progress", {
                    "text": clean,
                    "generation_started_at": generation_started_at,
                })

            def conversation(event: ConversationEvent) -> None:
                if event.kind == "assistant_text":
                    session.emit("assistant_note", {
                        "text": event.detail,
                        "part_id": event.call_id,
                        "thinking": actual_thinking,
                    })
                    return
                session.emit("agent_event", dataclasses.asdict(event))

            def queue_event(event: Mapping[str, Any]) -> None:
                kind = event.get("type")
                data = event.get("properties") or {}
                if kind == "client.queue.updated":
                    session.queue_ready = not session.refining_draft_id and not bool(
                        session.cancel_event and session.cancel_event.is_set()
                    )
                    session.emit("queue", self._queue_state(session, rows=data.get("items", [])))
                elif kind == "client.queue.user":
                    metadata = (data.get("payload") or data).get("metadata") or {}
                    public = self._queued_public(data)
                    session.generation_started_at = time.time()
                    session.emit("user", {
                        "text": public["message"], "thinking": actual_thinking,
                        "ticket_id": public["ticket_id"], "mentions": metadata.get("mentions", []),
                    })
                    session.emit("progress", {"text": "OpenCode выполняет следующее сообщение",
                                              "generation_started_at": session.generation_started_at})
                elif kind == "client.queue.reply":
                    for restored in self._history_from_opencode(data.get("messages") or []):
                        if restored.kind == "assistant":
                            session.tokens_used = int(restored.payload.get("tokens_used") or 0)
                            session.emit("assistant", {**restored.payload, "thinking": actual_thinking})

            try:
                outcome = session.copilot.resume_queued_messages(
                    cancel_event=session.cancel_event, on_event=conversation, on_queue_event=queue_event,
                    message_id=_resume_message_id,
                ) if _resume_queue else session.copilot.ask(
                    message,
                    environment=environment,
                    ticket_id=ticket_id,
                    provider_id=selected_provider,
                    model_id=selected_model,
                    variant=actual_thinking,
                    cancel_event=session.cancel_event,
                    on_progress=progress,
                    on_event=conversation,
                    draft_context=draft_context,
                    operator_references=resolved_mentions,
                    detect_ticket_references=not ticket_context_provided,
                    on_queue_event=queue_event,
                )
                session.tokens_used = max(0, int(outcome.tokens_used))
                self._sync_session_title(session)
                payload = self._outcome_payload(session, outcome)
                payload["thinking"] = actual_thinking
                if payload.get("elapsed_seconds") is None:
                    payload["elapsed_seconds"] = outcome.elapsed_seconds or (time.monotonic() - started)
                payload["tokens_used"] = session.tokens_used
                payload["context_limit"] = session.context_limit
                payload["session_title"] = session.title
                session.emit("assistant", payload)
                if (
                    refining_draft_id
                    and refining_draft_id not in session.turn_draft_ids
                ):
                    self._drafts.fail(
                        refining_draft_id,
                        "Copilot не обновил черновик. "
                        + (outcome.answer.strip()[:1500] or "Требуется уточнение."),
                    )
            except Exception as exc:
                cancelled = bool(session.cancel_event and session.cancel_event.is_set())
                _log.warning(
                    "web copilot request failed session=%s error_type=%s",
                    session_id,
                    type(exc).__name__,
                    exc_info=True,
                )
                session.emit("cancelled" if cancelled else "error", {
                    "message": "Запрос отменён" if cancelled else str(exc),
                    "error_type": type(exc).__name__,
                    "elapsed_seconds": time.monotonic() - started,
                })
                if refining_draft_id:
                    self._drafts.fail(
                        refining_draft_id,
                        "Запрос отменён" if cancelled else str(exc),
                    )
            finally:
                with session.condition:
                    if session.job_id == job_id:
                        session.busy = False
                        session.queue_ready = False
                        session.job_id = ""
                        session.cancel_event = None
                        session.refining_draft_id = ""
                        session.active_environment = ""
                        session.generation_started_at = 0.0
                        session.emit("idle", {
                            "tokens_used": session.tokens_used,
                            "context_limit": session.context_limit,
                            "session_title": session.title,
                        })
                if session.queue_supported:
                    try:
                        session.emit("queue", self._queue_state(session))
                    except Exception:
                        _log.warning("Could not refresh native queue session=%s", session.id)

        threading.Thread(
            target=worker,
            name=f"web-copilot-{job_id}",
            daemon=True,
        ).start()
        return {
            "queued": False,
            "job_id": job_id,
            "thinking": actual_thinking,
            "generation_started_at": generation_started_at,
        }

    def _queue_enabled(self, session: WebCopilotSession) -> bool:
        return session.queue_supported and setting_enabled(
            self.container.env_manager.load().get(OPENCODE_MESSAGE_QUEUE_KEY, "true")
        )

    @staticmethod
    def _queued_public(row: Mapping[str, Any]) -> dict[str, Any]:
        payload = row.get("payload") or row
        metadata = payload.get("metadata") or {}
        trusted_shape = isinstance(metadata, Mapping) and metadata.get("source") == "autodeploy-queue"
        def value(key, default=""):
            return redact_text(str(metadata.get(key) or default)) if trusted_shape else default
        return {
            "id": str(row["id"]), "message": value("message", "Сообщение из OpenCode")[:20_000],
            "environment": value("environment")[:80], "ticket_id": value("ticket_id")[:200] or None,
            "model_id": value("model_id")[:200], "thinking": value("thinking")[:80],
        }

    def _queue_state(self, session: WebCopilotSession, *, rows=None) -> dict[str, Any]:
        if rows is None:
            rows = session.copilot.queued_messages() if session.queue_supported else []
        return {
            "queue_supported": session.queue_supported,
            "queue_enabled": self._queue_enabled(session),
            "queue_ready": session.queue_ready,
            "queue_paused": bool(rows) and not session.busy,
            "queue_limit": 10,
            "queue": [self._queued_public(row) for row in rows],
            "active_environment": session.active_environment,
        }

    def message_queue(self, session_id: str) -> dict[str, Any]:
        return self._queue_state(self._session(session_id))

    def _enqueue_message(self, session, *, message, environment, ticket_id,
                         provider_id, model_id, thinking, resolved_mentions, delivery="queue"):
        if not session.queue_supported or (delivery == "queue" and not self._queue_enabled(session)):
            raise RuntimeError("Очередь сообщений доступна только при включённой настройке в OpenCode v2")
        if session.refining_draft_id:
            raise RuntimeError("Дождитесь завершения работы с черновиком")
        if not session.queue_ready or (session.cancel_event and session.cancel_event.is_set()):
            raise RuntimeError("Дождитесь начала ответа Copilot")
        # V2 model, variant and environment context are session-scoped. Never
        # mutate them while the runner is executing already-admitted prompts.
        if (environment != session.active_environment
                or (provider_id.strip() or session.provider_id) != session.provider_id
                or (model_id.strip() or session.model_id) != session.model_id
                or thinking not in {"auto", session.active_thinking}):
            raise ValueError("Для очереди сохраните текущее окружение, модель и thinking")
        if delivery == "queue" and len(session.copilot.queued_messages()) >= 10:
            raise RuntimeError("Очередь заполнена: не более 10 сообщений")
        metadata = {
            "source": "autodeploy-queue", "message": redact_text(message),
            "environment": environment, "ticket_id": ticket_id,
            "provider_id": session.provider_id, "model_id": session.model_id,
            "thinking": session.active_thinking,
            "mentions": [{key: item[key] for key in ("catalog", "resource", "identifier", "label")}
                         for item in resolved_mentions],
        }
        admitted = session.copilot.enqueue_message(
            message, environment=environment, ticket_id=ticket_id,
            operator_references=resolved_mentions, metadata=metadata,
            delivery=delivery,
        )
        try:
            session.emit("queue", self._queue_state(session))
        except Exception:
            # Admission already succeeded. A read failure must not tell the
            # browser to resubmit a duplicate native prompt.
            _log.warning("Could not refresh queue after admission session=%s", session.id)
        return {"queued": True, "queue_id": admitted["id"]}

    def remove_queued_message(self, session_id: str, message_id: str):
        session = self._session(session_id)
        if not session.queue_supported:
            raise RuntimeError("Очередь требует OpenCode v2")
        session.copilot.remove_queued_message(message_id)
        state = self._queue_state(session)
        session.emit("queue", state)
        return state

    def reorder_queue(self, session_id: str, message_ids: list[str]):
        session = self._session(session_id)
        with session.condition:
            if not session.queue_supported:
                raise RuntimeError("Очередь требует OpenCode v2")
            session.copilot.reorder_queued_messages(message_ids)
            state = self._queue_state(session)
            session.emit("queue", state)
            return state

    def send_queued_message(self, session_id: str, message_id: str):
        session = self._session(session_id)
        with session.condition:
            if not session.queue_supported:
                raise RuntimeError("Очередь требует OpenCode v2")
            if not session.busy:
                return self.resume_queue(session_id, message_id=message_id)
            if not session.queue_ready or (session.cancel_event and session.cancel_event.is_set()):
                raise RuntimeError("Дождитесь начала ответа Copilot")
            session.copilot.steer_queued_message(message_id)
            state = self._queue_state(session)
            session.emit("queue", state)
            return state

    def resume_queue(self, session_id: str, *, message_id: str | None = None):
        session = self._session(session_id)
        with session.condition:
            if not session.queue_supported or session.busy:
                raise RuntimeError("Дождитесь остановки текущего запроса")
            rows = session.copilot.queued_messages()
            if not rows:
                raise RuntimeError("Очередь OpenCode пуста")
            first = next((row for row in rows if row["id"] == message_id), None) if message_id else rows[0]
            if first is None:
                raise RuntimeError("Сообщение уже отправлено или удалено")
            metadata = first.get("payload", {}).get("metadata", {})
            if metadata.get("source") != "autodeploy-queue":
                raise RuntimeError("Продолжите эту очередь в OpenCode")
            return self.start_message(
                session_id, message="Продолжить очередь", environment=metadata["environment"],
                ticket_id=None, provider_id=metadata["provider_id"], model_id=metadata["model_id"],
                thinking=metadata["thinking"], _resume_queue=True,
                _resume_message_id=message_id,
            )

    def search_reference_mentions(
        self,
        *,
        environment: str,
        query: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        return self._reference_mentions.search(environment, query, limit)

    def cancel(self, session_id: str) -> None:
        session = self._draft_session(session_id)
        with session.condition:
            session.queue_ready = False
            if session.cancel_event:
                session.cancel_event.set()
        session.copilot.cancel()
        session.form_search.cancel()
        if session.active_researcher:
            session.active_researcher.cancel()

    def permission(self, session_id: str, permission_id: str, allow: bool, *, always: bool = False) -> dict[str, Any]:
        session = self._session(session_id)
        accepted = session.copilot.approve_permission(permission_id, allow=allow, always=always)
        decision = ("always" if always else "once" if allow else "reject") if accepted else "expired"
        session.emit("agent_event", dataclasses.asdict(ConversationEvent(
            "permission_resolved", "Запрос разрешения обработан", decision,
            permission_id=permission_id,
        )))
        return {"accepted": accepted, "decision": decision}

    def delete(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session:
            if session.busy:
                session.copilot.cancel()
            session.copilot.close()
            session.form_search.close()
            if session.active_researcher:
                session.active_researcher.cancel()
                session.active_researcher.close()
            self._drafts.delete_workflow(session.id)

    def rename(self, session_id: str, title: str) -> dict[str, Any]:
        session = self._session(session_id)
        clean = " ".join(str(title).split()).strip()
        if not clean:
            raise ValueError("Название чата не может быть пустым")
        if len(clean) > 80:
            raise ValueError("Название чата не должно превышать 80 символов")
        if any(ord(character) < 32 for character in clean):
            raise ValueError("Название чата содержит недопустимые символы")
        remote_id = session.copilot.session_id
        client = self.container.opencode_manager.client
        if remote_id and client is not None:
            client.update_session_title(remote_id, clean)
        with session.condition:
            session.title = clean
            session.title_custom = True
        return self.snapshot(session_id, include_events=True)

    def semantic_search_forms(
        self,
        workflow_id: str,
        *,
        query: str,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Run one query in the lazy search session owned by this chat."""
        session, job_id = self._active_workflow(workflow_id)
        none_variant = self._exact_variant(session.variants, "none")
        if not none_variant:
            raise RuntimeError(
                "Для семантического поиска у выбранной модели должен быть "
                "thinking variant 'none' в opencode.json"
            )
        result = session.form_search.search(
            query,
            provider_id=session.provider_id,
            model_id=session.model_id,
            none_variant=none_variant,
            limit=limit,
            cancel_event=session.cancel_event,
        )
        items = [
            {
                **copy_json(candidate.description),
                "score": candidate.score,
                "reason": candidate.reason,
            }
            for candidate in result.candidates
        ]
        with session.condition:
            if session.job_id != job_id:
                raise RuntimeError("Запрос семантического поиска уже не активен")
            session.turn_candidates = items
            session.turn_candidates_job_id = job_id
        return {
            "items": items,
            "total": len(items),
            "search_session_id": result.session_id,
            "thinking": none_variant,
        }

    def prepare_form_draft(
        self,
        workflow_id: str,
        *,
        form_id: str,
        environment: str,
        form_version: str,
        proposals: Sequence[Mapping[str, Any]],
        draft_id: str = "",
    ) -> dict[str, Any]:
        """Validate an MCP proposal and correlate its local draft to the turn."""
        session, job_id = self._active_workflow(workflow_id)
        if environment not in ENVIRONMENT_MAP:
            raise ValueError("Неизвестное целевое окружение")
        if session.refining_draft_id and draft_id != session.refining_draft_id:
            raise ValueError(
                "Уточнение должно обновить переданный draft_id, а не создать новый"
            )
        draft = self._drafts.prepare(
            workflow_id=workflow_id,
            form_id=str(form_id),
            environment=str(environment),
            version=str(form_version),
            proposals=proposals,
            draft_id=str(draft_id),
            cancel_event=session.cancel_event,
        )
        with session.condition:
            if session.job_id != job_id:
                if not draft_id:
                    self._drafts.delete(draft.id, workflow_id=workflow_id)
                raise RuntimeError("Запрос подготовки черновика уже не активен")
            session.turn_draft_id = draft.id
            if draft.id not in session.turn_draft_ids:
                session.turn_draft_ids.append(draft.id)
            session.turn_draft_job_id = job_id
        snapshot = draft.snapshot()
        result = snapshot.get("result") or {}
        return {
            "draft_id": draft.id,
            "form_id": draft.form_id,
            "environment": draft.environment,
            "form_version": draft.form_version,
            "revision": draft.revision,
            "status": draft.status,
            "valid": bool(result.get("valid")),
            "proposal_count": len(result.get("fields") or []),
            "validation_errors": copy_json(result.get("errors") or [])[:30],
            "warnings": list(result.get("warnings") or [])[:30],
            "review_url": f"/forms/{draft.form_id}",
            "submitted": False,
        }

    def research_repository(
        self,
        workflow_id: str,
        *,
        question: str,
        environment: str,
        required_facts: Sequence[str] = (),
        depth: str = "focused",
    ) -> dict[str, Any]:
        """Delegate one bounded complex lookup without polluting chat memory."""
        session, job_id = self._active_workflow(workflow_id)
        if not str(environment).strip():
            raise ValueError("Укажите контекст окружения или scope для исследования")
        repository_mcp = session.copilot.repository_mcp
        if not repository_mcp:
            raise RuntimeError("JSON Repository MCP не подключён к Copilot")
        clean_depth = str(depth).strip().casefold()
        if clean_depth not in {"focused", "deep"}:
            raise ValueError("depth должен быть focused или deep")
        desired = "xhigh" if clean_depth == "deep" else "low"
        variant = self._best_variant(session.variants, desired)
        client = self.container.opencode_manager.client
        if client is None:
            raise RuntimeError("OpenCode Server не подключён")
        researcher = RepositoryResearcher(client)
        part_states: dict[str, str] = {}
        part_started_at: dict[str, float] = {}

        def research_event(raw: dict[str, Any]) -> None:
            event_type = str(raw.get("type") or "")
            properties = raw.get("properties")
            values = properties if isinstance(properties, Mapping) else {}
            if event_type == "client.sse.disconnected":
                # The OpenCode client reconnects by itself; a transient SSE
                # disconnect is only useful in server logs, not in the chat.
                return
            if event_type != "message.part.updated":
                return
            part = values.get("part")
            if not isinstance(part, Mapping) or part.get("type") != "tool":
                return
            state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
            status = str(state.get("status") or "updated")
            part_id = str(part.get("id") or part.get("callID") or "")
            previous = part_states.get(part_id) if part_id else None
            if part_id:
                part_states[part_id] = status
            if status == "pending" or status == previous:
                return
            title = str(part.get("tool") or state.get("title") or "MCP tool")
            if part_id and status == "running":
                part_started_at.setdefault(part_id, time.monotonic())
            started_at = (
                part_started_at.pop(part_id, None)
                if part_id and status in {"completed", "error"}
                else part_started_at.get(part_id)
            )
            duration = UnifiedCopilot._tool_duration_seconds(state, started_at)
            input_detail = self._safe_detail(state.get("input", ""))
            output_detail = self._safe_detail(
                state.get("error", "") if status == "error" else state.get("output", "")
            )
            session.emit("agent_event", dataclasses.asdict(ConversationEvent(
                "error" if status == "error" else "tool",
                f"Researcher · {title}",
                output_detail if status == "error" else input_detail,
                call_id=f"researcher:{part_id}" if part_id else "",
                status=status,
                input_detail=input_detail,
                output_detail=output_detail,
                duration_seconds=duration,
            )))

        with session.condition:
            if session.job_id != job_id:
                raise RuntimeError("Запрос исследования уже не активен")
            session.active_researcher = researcher
        try:
            result = researcher.research(
                question=question,
                environment=environment,
                required_facts=required_facts,
                repository_mcp=repository_mcp,
                provider_id=session.provider_id,
                model_id=session.model_id,
                variant=variant,
                cancel_event=session.cancel_event,
                on_event=research_event,
            )
            return {
                "summary": result.summary,
                "thinking": result.thinking,
                "opencode_seconds": result.opencode_seconds,
                "generation_seconds": result.generation_seconds,
                "evidence_only": True,
            }
        finally:
            with session.condition:
                if session.active_researcher is researcher:
                    session.active_researcher = None

    def draft(self, draft_id: str) -> dict[str, Any]:
        return self._drafts.require(draft_id).snapshot()

    def list_drafts(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for draft in self._drafts.list_all():
            try:
                form = self.container.forms.get_form(
                    draft.form_id, draft.environment
                )
                title = form.title
                current_version = form_version(form)
            except Exception:
                title = draft.form_id
                current_version = ""
            items.append({
                "id": draft.id,
                "form_id": draft.form_id,
                "title": title,
                "environment": draft.environment,
                "form_version": draft.form_version,
                "revision": draft.revision,
                "source": draft.source,
                "created_at": draft.created_at,
                "updated_at": draft.updated_at,
                "valid": draft.valid,
                "stale": not current_version or current_version != draft.form_version,
                "review_count": len(draft.fields),
            })
        return {"items": items}

    def save_draft(
        self,
        *,
        form_id: str,
        environment: str,
        form_version: str,
        values: Mapping[str, Any],
        draft_id: str = "",
        clear_review: bool = False,
        pending_review_fields: Optional[Sequence[str]] = None,
    ) -> dict[str, Any]:
        return self._drafts.save_values(
            form_id=form_id,
            environment=environment,
            version=form_version,
            values=values,
            draft_id=draft_id,
            clear_review=clear_review,
            pending_review_fields=pending_review_fields,
        ).snapshot()

    def start_form_ticket_fill(
        self,
        *,
        form_id: str,
        environment: str,
        form_version: str,
        ticket_id: str,
        source_context: Mapping[str, Any],
        current_values: Mapping[str, Any],
        ticket_type: str = "",
        instruction: str = "",
    ) -> dict[str, Any]:
        """Start an exact-form Copilot fill from a corporate ITSM hook."""
        if not self.container.settings.mcp_enabled:
            raise RuntimeError(
                "AI-режим fetch_from_itsm требует включённый "
                "AutoDeploy MCP (AUTODEPLOY_MCP_ENABLED=true)"
            )
        session_snapshot = self.create_session()
        workflow_id = str(session_snapshot["id"])
        session = self._session(workflow_id)
        draft = None
        try:
            draft = self._drafts.begin_ai_fill(
                workflow_id=workflow_id,
                form_id=form_id,
                environment=environment,
                version=form_version,
                current_values=current_values,
            )
            configured_limit = self._integer(
                self.container.env_manager.load().get(
                    OPENCODE_MAX_CONTEXT_CHARS_KEY, DEFAULT_MAX_CONTEXT_CHARS
                ),
                DEFAULT_MAX_CONTEXT_CHARS,
            )
            context_limit = min(HARD_MAX_CONTEXT_CHARS, configured_limit)
            prompt_context = {
                "operation": "initial_ticket_fill",
                "draft_id": draft.id,
                "form_id": form_id,
                "environment": environment,
                "form_version": form_version,
                "ticket_id": str(ticket_id),
                "current_values": copy_json(fit_context_to_budget(
                    sanitize(dict(current_values)),
                    max(1_000, int(context_limit * 0.20)),
                )),
                "source_context": copy_json(fit_context_to_budget(
                    sanitize(dict(source_context)),
                    max(1_000, int(context_limit * 0.75)),
                )),
                "ticket_type": redact_text(str(ticket_type).strip())[:200],
                "ticket_ai_instructions": redact_text(
                    str(instruction).strip()
                )[:MAX_ITSM_AI_INSTRUCTIONS_CHARS],
            }
            started = self.start_message(
                workflow_id,
                message=(
                    "Заполни уже выбранную форму по прикреплённому "
                    "очищенному контексту заявки. Создай черновик "
                    "для проверки оператором."
                ),
                environment=environment,
                ticket_id=None,
                provider_id=session.provider_id,
                model_id=session.model_id,
                thinking="auto",
                draft_context=prompt_context,
                refining_draft_id=draft.id,
                ticket_context_provided=True,
            )
            _log.info(
                "ITSM Copilot fill started workflow=%s draft=%s form=%s environment=%s",
                workflow_id,
                draft.id,
                form_id,
                environment,
            )
        except Exception:
            try:
                if draft is not None:
                    self._drafts.delete(draft.id, workflow_id=workflow_id)
            finally:
                self.delete(workflow_id)
            raise
        return {
            "mode": "ai",
            "draft_id": draft.id,
            "workflow_id": workflow_id,
            "job_id": started["job_id"],
            # The worker can finish between start_message() and this return.
            # Keep the transport state running so the browser always performs
            # at least one authoritative draft GET and cannot miss that race.
            "status": "running",
            "progress": "Copilot анализирует данные заявки…",
        }

    def delete_draft(self, draft_id: str) -> None:
        self._drafts.delete(draft_id)

    def _draft_session(self, workflow_id: str) -> WebCopilotSession:
        with self._lock:
            native = self._native_sessions.get(workflow_id)
        return native or self._session(workflow_id)

    def refine_draft(
        self,
        draft_id: str,
        *,
        guidance: str,
        current_values: Mapping[str, Any],
        pending_fields: Sequence[str] = (),
    ) -> dict[str, Any]:
        draft = self._drafts.require(draft_id)
        session = self._draft_session(draft.workflow_id)
        with session.condition:
            if session.busy:
                raise RuntimeError("Copilot уже выполняет другой запрос")
            if draft.workflow_id in self._native_sessions:
                client = self.container.opencode_manager.client
                session.copilot.check_native_client(client)
                sid = session.copilot.session_id
                if client.native_running(sid):
                    raise RuntimeError("Дождитесь завершения ответа OpenCode")
                info = client.get_session(sid)
                if info.get("agent") != "autodeploy-copilot":
                    raise RuntimeError("Верните агента AutoDeploy в OpenCode")
                model = info.get("model") or {}
                session.provider_id = model.get("providerID") or session.provider_id
                session.model_id = model.get("id") or session.model_id
        draft = self._drafts.begin_refinement(
            draft_id,
            current_values=current_values,
            pending_fields=pending_fields,
        )
        snapshot = draft.snapshot()
        result = snapshot.get("result") or {}
        context = {
            "draft_id": draft.id,
            "form_id": draft.form_id,
            "environment": draft.environment,
            "form_version": draft.form_version,
            "current_values": copy_json(current_values),
            "previous_proposals": [
                copy_json(item)
                for item in result.get("fields") or []
                if not pending_fields or item.get("key") in pending_fields
            ],
        }
        try:
            started = self.start_message(
                draft.workflow_id,
                message=str(guidance),
                environment=draft.environment,
                ticket_id=None,
                provider_id=session.provider_id,
                model_id=session.model_id,
                thinking="auto",
                draft_context=context,
                refining_draft_id=draft.id,
            )
        except Exception as exc:
            self._drafts.fail(draft.id, str(exc))
            raise
        return {**draft.snapshot(), "job_id": started["job_id"]}

    def events_after(self, session_id: str, sequence: int, timeout: float = 15.0) -> list[WebEvent]:
        return self._session(session_id).after(sequence, timeout)

    def start_extraction(
        self,
        token: str,
        environment: str,
        current_values: Mapping[str, Any],
    ) -> dict[str, Any]:
        if environment not in ENVIRONMENT_MAP:
            raise ValueError("Неизвестное окружение")
        handoff = self._take_handoff(token)
        job_id = secrets.token_urlsafe(20)
        job = ExtractionJob(job_id, handoff, environment, dict(current_values))
        with self._lock:
            self._extractions[job_id] = job
        threading.Thread(
            target=self._extract_worker,
            args=(job,),
            name=f"web-extractor-{job_id}",
            daemon=True,
        ).start()
        return {"job_id": job_id, "status": job.status}

    def extraction(self, job_id: str) -> dict[str, Any]:
        job = self._extraction(job_id)
        with job.lock:
            return {
                "id": job.id,
                "status": job.status,
                "progress": job.progress,
                "result": job.result,
                "error": job.error,
                "draft_id": job.draft_id,
            }

    def refine_extraction(self, job_id: str, guidance: str) -> dict[str, Any]:
        job = self._extraction(job_id)
        with job.lock:
            if job.status == "running":
                raise RuntimeError("Extractor уже выполняет запрос")
            if job.agent is None or job.result is None:
                raise RuntimeError("Активная extractor session отсутствует")
            job.status = "running"
            job.progress = "Применяю уточнение…"
            job.error = ""

        def worker() -> None:
            try:
                assert job.agent is not None
                job.agent.send_guidance(guidance)
                result = job.agent.finalize()
                with job.lock:
                    job.result = self._validated_payload(result)
                    job.status = "complete"
                    job.progress = "Предложения обновлены"
            except Exception as exc:
                with job.lock:
                    job.status = "error"
                    job.error = str(exc)

        threading.Thread(target=worker, name=f"web-refine-{job.id}", daemon=True).start()
        return self.extraction(job_id)

    def close_extraction(self, job_id: str, *, cancel: bool = False) -> None:
        with self._lock:
            job = self._extractions.pop(job_id, None)
        if job is None:
            raise KeyError("Extractor job не найден")
        if cancel:
            job.cancel_event.set()
            if job.agent:
                job.agent.cancel()
        if job.agent:
            job.agent.close()
            job.agent = None

    def close(self) -> None:
        with self._lock:
            native = list(self._native_sessions.values())
            self._native_sessions.clear()
            session_ids = list(self._sessions)
            extraction_ids = list(self._extractions)
        for session in native:
            if session.cancel_event:
                session.cancel_event.set()
            session.copilot.detach()
            session.form_search.close()
            if session.active_researcher:
                session.active_researcher.cancel()
                session.active_researcher.close()
        for job_id in extraction_ids:
            try:
                self.close_extraction(job_id, cancel=True)
            except Exception:
                pass
        for session_id in session_ids:
            with self._lock:
                session = self._sessions.pop(session_id, None)
            if not session:
                continue
            if session.busy:
                session.copilot.cancel()
            session.copilot.detach()
            session.form_search.close()
            if session.active_researcher:
                session.active_researcher.cancel()
                session.active_researcher.close()
            self._drafts.delete_workflow(session.id)

    def _extract_worker(self, job: ExtractionJob) -> None:
        try:
            self._run_extraction(job)
        except Exception as exc:
            _log.warning(
                "web extractor setup failed job=%s error_type=%s",
                job.id,
                type(exc).__name__,
                exc_info=True,
            )
            with job.lock:
                job.status = "cancelled" if job.cancel_event.is_set() else "error"
                job.error = (
                    "Операция отменена" if job.cancel_event.is_set() else str(exc)
                )

    def _run_extraction(self, job: ExtractionJob) -> None:
        handoff = job.handoff
        directive = handoff.extraction
        values = self.container.env_manager.load()
        client = self.container.opencode_manager.client
        if client is None:
            with job.lock:
                job.status, job.error = "error", "OpenCode Server не подключён"
            return
        services = self.container.service_provider(
            self.container.env_manager, self.container.new_http_client()
        )
        agent = FormExtractorAgent(
            client,
            services.itsm,
            services.tfs,
            reference_resolver=self.container.new_reference_resolver(),
            max_context_chars=self._integer(values.get(OPENCODE_MAX_CONTEXT_CHARS_KEY), 120_000),
            inline_reference_max_items=self._integer(values.get(OPENCODE_REFERENCE_INLINE_MAX_ITEMS_KEY), 99),
            inline_reference_max_bytes=self._integer(values.get(OPENCODE_REFERENCE_INLINE_MAX_BYTES_KEY), 24_576),
            inline_reference_total_bytes=self._integer(values.get(OPENCODE_REFERENCE_INLINE_TOTAL_BYTES_KEY), 49_152),
            prompt_override=self.container.itsm_prompt_settings.prompt_for,
        )
        job.agent = agent
        with job.lock:
            job.status = "running"
            job.progress = "Extractor анализирует форму…"
        actual_variant = decide_extractor_thinking(
            directive.mode,
            missing_information=directive.missing_information,
            research_goal=directive.research_goal,
            available_variants=handoff.variants,
        ).variant

        def progress(text: str) -> None:
            with job.lock:
                job.progress = str(text)

        try:
            form = self.container.forms.get_form(
                handoff.form_id, job.environment
            )
            if directive.mode == "fill_only":
                result = agent.fill_only(
                    form=form,
                    ticket_id=getattr(handoff.context, "ticket_id", ""),
                    environment=job.environment,
                    current_values=job.current_values,
                    field_proposals=[dataclasses.asdict(item) for item in directive.field_proposals],
                    provider_id=handoff.provider_id,
                    model_id=handoff.model_id,
                    variant=actual_variant,
                    cancel_event=job.cancel_event,
                    prepared_context=handoff.context,
                    on_progress=progress,
                )
            else:
                agent.begin(
                    form=form,
                    ticket_id=getattr(handoff.context, "ticket_id", ""),
                    environment=job.environment,
                    current_values=job.current_values,
                    allowed_mcp=self._csv(values.get(OPENCODE_ALLOWED_MCP_KEY, "")),
                    repository_mcp=values.get(OPENCODE_REPOSITORY_MCP_KEY, ""),
                    allow_repository_git_pull=setting_enabled(
                        values.get(OPENCODE_REPOSITORY_GIT_PULL_KEY), default=True
                    ),
                    plan_guidance=directive.research_goal,
                    provider_id=handoff.provider_id,
                    model_id=handoff.model_id,
                    variant=actual_variant,
                    cancel_event=job.cancel_event,
                    prepared_context=handoff.context,
                    on_progress=progress,
                )
                result = agent.finalize()
            payload = self._validated_payload(result)
            persistent = self._drafts.save_ai_result(
                workflow_id=handoff.session_id,
                form_id=handoff.form_id,
                environment=job.environment,
                version=form_version(form),
                baseline=job.current_values,
                result=payload,
            )
            with job.lock:
                job.result = persistent.snapshot()["result"]
                job.draft_id = persistent.id
                job.status = "complete"
                job.progress = "Предложения готовы"
        except Exception as exc:
            _log.warning("web extractor failed job=%s error_type=%s", job.id, type(exc).__name__, exc_info=True)
            with job.lock:
                job.status = "cancelled" if job.cancel_event.is_set() else "error"
                job.error = "Операция отменена" if job.cancel_event.is_set() else str(exc)

    def _outcome_payload(self, session: WebCopilotSession, outcome: CopilotOutcome) -> dict[str, Any]:
        if getattr(outcome, "messages", ()):
            # Native queued turns can execute before Python sees their boundary.
            # Attribute drafts to the actual message's tool results, never to a
            # shared mutable "current turn" accumulator.
            for event in reversed(self._history_from_opencode(outcome.messages)):
                if event.kind == "assistant":
                    return event.payload
        if session.copilot.mcp_native:
            job_id = session.job_id
            candidates = (
                session.turn_candidates
                if session.turn_candidates_job_id == job_id
                else []
            )
            draft_ids = (
                list(session.turn_draft_ids)
                if session.turn_draft_job_id == job_id
                else []
            )
            drafts = [
                draft
                for draft_id in draft_ids
                if (draft := self._drafts.get(draft_id)) is not None
            ]
            draft_items = [
                {
                    "draft_id": draft.id,
                    "form_id": draft.form_id,
                    "environment": draft.environment,
                    "valid": draft.valid,
                    "revision": draft.revision,
                }
                for draft in drafts
            ]
            single_draft = drafts[0] if len(drafts) == 1 else None
            return {
                "text": outcome.answer,
                "question": None,
                "intent": (
                    "execution_plan"
                    if len(drafts) > 1
                    else "single_form"
                    if single_draft is not None
                    else "clarification" if candidates else "conversation"
                ),
                "selected_form_id": single_draft.form_id if single_draft else None,
                "draft_id": single_draft.id if single_draft else None,
                "drafts": draft_items,
                "handoff_token": None,
                "form_candidates": [
                    {
                        "form_id": item.get("form_id"),
                        "title": item.get("title"),
                        "score": item.get("score"),
                        "reason": item.get("reason"),
                    }
                    for item in candidates
                ],
                "repository_items": [],
                "diagnostics": None,
                "plan": [],
                "warnings": [],
                "opencode_seconds": outcome.opencode_seconds,
                "generation_seconds": outcome.generation_seconds,
            }

        handoff_token = None
        if outcome.selected_form_id and outcome.extraction and outcome.context is not None:
            context = self._context_with_operator_history(
                outcome.context, session.operator_messages
            )
            handoff_token = secrets.token_urlsafe(32)
            with self._lock:
                threshold = time.time() - 24 * 3600
                self._handoffs = {
                    key: value
                    for key, value in self._handoffs.items()
                    if value.created_at >= threshold
                }
                self._handoffs[handoff_token] = AIHandoff(
                    handoff_token,
                    session.id,
                    outcome.selected_form_id,
                    context,
                    outcome.extraction,
                    session.provider_id,
                    session.model_id,
                    session.variants,
                    time.time(),
                )
        return {
            "text": outcome.answer,
            "question": outcome.question,
            "intent": outcome.intent,
            "selected_form_id": outcome.selected_form_id,
            "handoff_token": handoff_token,
            "form_candidates": [dataclasses.asdict(item) for item in outcome.form_candidates],
            "repository_items": [dataclasses.asdict(item) for item in outcome.repository_items],
            "diagnostics": dataclasses.asdict(outcome.diagnostics) if outcome.diagnostics else None,
            "plan": [dataclasses.asdict(item) for item in outcome.plan],
            "warnings": list(outcome.warnings),
            "opencode_seconds": outcome.opencode_seconds,
            "generation_seconds": outcome.generation_seconds,
        }

    @staticmethod
    def _context_with_operator_history(
        context: BuiltContext,
        messages: list[str],
    ) -> BuiltContext:
        """Give the isolated extractor the relevant chat, without resending it
        on every copilot turn or relying on cross-session OpenCode memory.
        """
        if isinstance(context.itsm, Mapping):
            itsm = copy_json(context.itsm)
        elif context.itsm is None:
            itsm = {}
        else:
            itsm = {"ticket_data": copy_json(context.itsm)}
        itsm["operator_conversation"] = list(messages)
        return dataclasses.replace(context, itsm=itsm)

    @staticmethod
    def _validated_payload(result: Any) -> dict[str, Any]:
        return {
            "values": copy_json(result.form_data),
            "warnings": list(result.warnings),
            "fields": [
                {
                    "key": item.key,
                    "label": item.label,
                    "current_value": copy_json(item.current_value),
                    "proposed_value": copy_json(item.proposed_value),
                    "confidence": item.confidence,
                    "source": item.source,
                    "reason": item.reason,
                    "conflict": item.conflict,
                    "candidates": [list(value) for value in item.candidates],
                }
                for item in result.preview_fields
            ],
        }

    def _resolve_copilot_thinking(
        self, requested: str, variants: tuple[str, ...], has_ticket: bool
    ) -> tuple[str, str]:
        clean = requested.strip().casefold() or "auto"
        if clean == "auto":
            decision = decide_copilot_thinking(
                has_ticket=has_ticket,
                available_variants=variants,
            )
            return decision.variant, decision.reason
        mapping = {item.casefold(): item for item in variants}
        if clean not in mapping:
            raise ValueError(f"Thinking variant {requested!r} отсутствует в opencode.json")
        return mapping[clean], "уровень выбран пользователем"

    def _model_details(
        self, provider_id: str, model_id: str
    ) -> tuple[tuple[str, ...], int]:
        client = self.container.opencode_manager.client
        if client is None:
            raise RuntimeError("OpenCode Server не подключён")
        catalog = client.configured_model_catalog(agent_name="autodeploy-copilot")
        for item in catalog.models:
            if item.provider_id == provider_id and item.model_id == model_id:
                return tuple(item.variants), max(0, int(item.context_limit))
        raise ValueError("Выбранная модель отсутствует в opencode.json")

    @staticmethod
    def _short_title(value: Any) -> str:
        """Build a stable two-to-five word fallback without storing the full prompt."""
        clean = " ".join(redact_text(str(value or "")).split()).strip()
        if not clean:
            return "Новый диалог"
        tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9._/+-]*", clean)
        stop_words = {
            "а", "без", "бы", "в", "вы", "для", "давай", "же", "и", "или",
            "как", "ли", "мне", "можешь", "мы", "на", "надо", "не", "нужно",
            "о", "по", "пожалуйста", "про", "с", "так", "такое", "такой", "такую",
            "там", "то", "только", "ты", "у", "хочу", "чтобы", "это", "эту", "я",
            "a", "an", "and", "can", "could", "for", "from", "i", "in", "is",
            "it", "of", "on", "please", "that", "the", "this", "to", "with", "you",
        }
        meaningful = [
            token for token in tokens
            if token.casefold() not in stop_words and len(token) > 1
        ]
        selected = (meaningful or tokens)[:5]
        title = " ".join(selected).strip(" .,:;!?—-")[:60].strip()
        if not title:
            return "Новый диалог"
        return title[0].upper() + title[1:]

    @staticmethod
    def _usable_opencode_title(value: Any) -> str:
        title = " ".join(str(value or "").split()).strip()
        if not title:
            return ""
        lowered = title.casefold()
        if lowered == "gravitee autodeploy unified copilot":
            return ""
        if re.match(r"^(new|child) session(?:\s+-|$)", lowered):
            return ""
        return title

    def _sync_session_title(self, session: WebCopilotSession) -> None:
        """Mirror OpenCode's generated title, or persist our concise fallback."""
        remote_id = session.copilot.session_id
        client = self.container.opencode_manager.client
        if not remote_id or client is None:
            return
        try:
            if session.title_custom:
                client.update_session_title(remote_id, session.title)
                return
            remote = client.get_session(
                remote_id, timeout=min(5.0, max(0.5, client.timeout))
            )
            remote_title = self._usable_opencode_title(remote.get("title"))
            if remote_title:
                session.title = remote_title[:80]
            else:
                client.update_session_title(remote_id, session.title)
        except Exception:
            # A title is presentation metadata and must never turn a successful
            # model response into a failed chat turn.
            _log.debug(
                "opencode session title sync failed id=%s", remote_id, exc_info=True
            )

    def _active_workflow(self, workflow_id: str) -> tuple[WebCopilotSession, str]:
        # Native turns bypass start_message. Only the matching running OpenCode
        # session can activate its workflow, never a browser-provided busy flag.
        with self._lock:
            native = self._native_sessions.get(workflow_id)
        if native is not None:
            with native.condition:
                turn = native.copilot.native_turn_id(self.container.opencode_manager.client)
                if native.busy and native.refining_draft_id:
                    if not native.cancel_event or native.cancel_event.is_set():
                        raise RuntimeError("Уточнение отменено")
                    return native, native.job_id
                if turn != native.job_id:
                    if native.cancel_event:
                        native.cancel_event.set()
                    native.job_id = turn
                    native.cancel_event = threading.Event()
                    native.turn_draft_ids.clear()
                return native, turn
        session = self._session(str(workflow_id))
        with session.condition:
            if not session.copilot.mcp_native:
                raise RuntimeError("Эта AI-сессия не поддерживает MCP workflow")
            if not session.busy or not session.job_id or session.cancel_event is None:
                raise RuntimeError("Для workflow сейчас нет активного Copilot-запроса")
            if session.cancel_event.is_set():
                raise RuntimeError("Copilot-запрос отменён")
            return session, session.job_id

    @staticmethod
    def _exact_variant(variants: Sequence[str], desired: str) -> str:
        mapping = {
            str(item).strip().casefold(): str(item).strip()
            for item in variants
            if str(item).strip()
        }
        return mapping.get(str(desired).casefold(), "")

    @classmethod
    def _best_variant(cls, variants: Sequence[str], desired: str) -> str:
        orders = {
            "xhigh": ("xhigh", "medium", "low", "none"),
            "medium": ("medium", "low", "none", "xhigh"),
            "low": ("low", "none", "medium", "xhigh"),
            "none": ("none", "low", "medium", "xhigh"),
        }
        for candidate in orders.get(desired, (desired, "low", "none")):
            value = cls._exact_variant(variants, candidate)
            if value:
                return value
        raise RuntimeError("У выбранной модели нет подходящего thinking variant")

    @staticmethod
    def _safe_detail(value: Any) -> str:
        try:
            rendered = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            rendered = str(value)
        return redact_text(rendered)[:12000]

    def _session(self, session_id: str) -> WebCopilotSession:
        with self._lock:
            value = self._sessions.get(session_id)
        if value is None:
            self._restore_sessions_from_opencode()
            with self._lock:
                value = self._sessions.get(session_id)
        if value is None:
            raise KeyError("AI session не найдена")
        return value

    def _take_handoff(self, token: str) -> AIHandoff:
        with self._lock:
            value = self._handoffs.pop(token, None)
        if value is None or value.created_at < time.time() - 24 * 3600:
            raise KeyError("AI handoff не найден или истёк")
        return value

    def _extraction(self, job_id: str) -> ExtractionJob:
        with self._lock:
            value = self._extractions.get(job_id)
        if value is None:
            raise KeyError("Extractor job не найден")
        return value

    @staticmethod
    def _csv(value: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.strip() for item in str(value).split(",") if item.strip()))

    @staticmethod
    def _integer(value: Any, default: int) -> int:
        try:
            result = int(value)
            return result if result > 0 else default
        except (TypeError, ValueError):
            return default


def copy_json(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))
