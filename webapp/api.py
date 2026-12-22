"""Versioned REST API.  All domain decisions remain in Python."""
from __future__ import annotations

import dataclasses
import logging
import os
import string
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from config.categories import CATEGORIES, CATEGORY_ORDER
from config.environments import ENVIRONMENTS, OPENCODE_SERVER_PASSWORD_KEY
from opencode_integration.manager import OpenCodeManagerError
from opencode_integration.client_v2 import supports_native_chat
from forms.registry import FormRegistry
from tickets import TicketNotFound, TicketUserError
from webapp.configuration import SettingsValidationError, settings_snapshot, update_settings
from webapp.extensions import EnvironmentChangeRejected
from webapp.form_runtime import (
    FormAIUnavailableError,
    FormNotFoundError,
    FormVersionConflict,
    form_version,
)
from webapp.models import (
    ActionDialogExecuteRequest,
    ActionDialogOpenRequest,
    ActionDialogReferenceRequest,
    ActionDialogStateRequest,
    ActionRequest,
    OpenCodeAuthenticateRequest,
    MCPToolPolicyRequest,
    DraftSaveRequest,
    EnvironmentActivationRequest,
    ITSMPromptSettingsUpdateRequest,
    PluginActionRequest,
    PluginAIPolicyUpdateRequest,
    PluginValuesRequest,
    ReferenceRequest,
    SearchRequest,
    SearchStatusRequest,
    SettingsUpdateRequest,
    SubmitRequest,
    TicketActionExecuteRequest,
    TicketCardRequest,
    TicketListQueryRequest,
    TicketRequest,
    ValuesRequest,
)
from webapp.ticket_runtime import (
    TicketCardVersionConflict,
    TicketContractError,
    TicketsNotConfiguredError,
)


router = APIRouter(prefix="/api/v1")
_log = logging.getLogger("web.drafts")
_ticket_log = logging.getLogger("web.tickets")


def container(request: Request):
    return request.app.state.container


def _raise_runtime_error(exc: Exception) -> None:
    if isinstance(exc, FormNotFoundError):
        raise HTTPException(status_code=404, detail="Объект не найден") from exc
    if isinstance(exc, FormVersionConflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raise exc


def _raise_ticket_runtime_error(exc: Exception) -> None:
    if isinstance(exc, TicketNotFound):
        raise HTTPException(
            status_code=404, detail="Заявка или действие не найдено"
        ) from exc
    if isinstance(exc, TicketCardVersionConflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, TicketUserError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if isinstance(exc, TicketsNotConfiguredError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, TicketContractError):
        _ticket_log.error(
            "Corporate ticket provider returned an invalid document error_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail="Корпоративный сервис заявок вернул некорректные данные",
        ) from exc
    _ticket_log.error(
        "Corporate ticket provider failed error_type=%s",
        type(exc).__name__,
        exc_info=True,
    )
    raise HTTPException(
        status_code=502,
        detail="Не удалось выполнить запрос к корпоративному сервису заявок",
    ) from exc


@router.get("/health", tags=["system"])
def health(request: Request) -> dict[str, Any]:
    app_container = container(request)
    return {
        "healthy": True,
        "service": "gravitee-autodeploy-web",
        "version": request.app.version,
        "forms": len(FormRegistry().all_forms()),
        "plugins": len(app_container.plugin_registry.all_plugins()),
        "tickets": "enabled" if app_container.tickets.enabled else "disabled",
        "opencode": app_container.opencode_manager.status.state,
        "mcp": "enabled" if app_container.settings.mcp_enabled else "disabled",
    }


@router.get("/settings", tags=["settings"])
def settings(request: Request):
    return settings_snapshot(container(request).env_manager)


@router.put("/settings", tags=["settings"])
def save_settings(body: SettingsUpdateRequest, request: Request):
    app_container = container(request)
    try:
        return update_settings(
            app_container.env_manager,
            app_container.opencode_manager,
            body.values,
            body.clear,
        )
    except SettingsValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "fields": list(exc.fields)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/settings/itsm-ai-prompts", tags=["settings", "ai"])
def itsm_ai_prompt_settings(request: Request) -> dict[str, Any]:
    """Return non-secret operator overrides for known corporate ticket types."""

    return container(request).itsm_prompt_settings.snapshot()


@router.put("/settings/itsm-ai-prompts", tags=["settings", "ai"])
def save_itsm_ai_prompt_settings(
    body: ITSMPromptSettingsUpdateRequest, request: Request
) -> dict[str, Any]:
    try:
        return container(request).itsm_prompt_settings.update(
            [item.model_dump() for item in body.rules]
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/settings/filesystem", tags=["settings"])
def settings_filesystem(
    path: str = Query(default="", max_length=4096),
):
    """List local paths for the settings picker without reading file contents."""
    try:
        current = Path(path).expanduser() if path.strip() else Path.cwd()
        if not current.exists():
            current = Path.cwd()
        current = current.resolve(strict=True)
        if not current.is_dir():
            current = current.parent
        children = sorted(
            current.iterdir(),
            key=lambda item: (not item.is_dir(), item.name.casefold()),
        )[:2000]
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=f"Не удалось открыть папку: {exc}") from exc
    roots: list[str]
    if os.name == "nt":
        roots = [f"{letter}:\\" for letter in string.ascii_uppercase if Path(f"{letter}:\\").exists()]
    else:
        roots = ["/"]
    entries = []
    for item in children:
        try:
            is_dir = item.is_dir()
            is_file = item.is_file()
        except OSError:
            continue
        entries.append({
            "name": item.name,
            "path": str(item),
            "is_dir": is_dir,
            "is_file": is_file,
        })
    parent = str(current.parent) if current.parent != current else ""
    return {"current": str(current), "parent": parent, "roots": roots, "entries": entries}


@router.get("/catalog", tags=["forms"])
def catalog(request: Request) -> dict[str, Any]:
    app_container = container(request)
    categories = [
        {
            "id": key,
            "label": CATEGORIES.get(key, key),
            "forms": app_container.forms.list_forms(key),
        }
        for key in CATEGORY_ORDER
    ]
    return {
        "categories": categories,
        "environments": [dataclasses.asdict(value) for value in ENVIRONMENTS],
    }


@router.get("/tickets/configuration", tags=["tickets"])
def ticket_configuration(
    request: Request,
    environment: str = Query(default="test_int", max_length=80),
):
    try:
        return container(request).tickets.configuration(environment)
    except Exception as exc:
        _raise_ticket_runtime_error(exc)


@router.post("/tickets/query", tags=["tickets"])
def query_tickets(body: TicketListQueryRequest, request: Request):
    try:
        return container(request).tickets.query(
            environment=body.environment,
            query=body.query,
            filters=body.filters,
            sort_key=body.sort_key,
            sort_direction=body.sort_direction,
            offset=body.offset,
            limit=body.limit,
        )
    except Exception as exc:
        _raise_ticket_runtime_error(exc)


@router.post("/tickets/card", tags=["tickets"])
def ticket_card(body: TicketCardRequest, request: Request):
    try:
        return container(request).tickets.card(body.ticket_id, body.environment)
    except Exception as exc:
        _raise_ticket_runtime_error(exc)


@router.post("/tickets/actions/{action_id}", tags=["tickets"])
def run_ticket_action(
    action_id: str,
    body: TicketActionExecuteRequest,
    request: Request,
):
    try:
        return container(request).tickets.run_action(
            action_id=action_id,
            ticket_id=body.ticket_id,
            environment=body.environment,
            card_version=body.card_version,
            confirmation_token=body.confirmation_token,
        )
    except Exception as exc:
        _raise_ticket_runtime_error(exc)


@router.get("/plugins", tags=["plugins"])
def plugins(request: Request) -> dict[str, Any]:
    return {"items": container(request).plugins.list_plugins()}


@router.get("/plugins/ai-policy", tags=["plugins", "settings"])
def plugin_ai_policy(request: Request) -> dict[str, Any]:
    return container(request).plugin_ai_policy.snapshot()


@router.put("/plugins/ai-policy", tags=["plugins", "settings"])
def save_plugin_ai_policy(
    body: PluginAIPolicyUpdateRequest, request: Request
) -> dict[str, Any]:
    try:
        return container(request).plugin_ai_policy.update(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/plugins/{plugin_id}", tags=["plugins"])
def plugin_document(
    plugin_id: str,
    request: Request,
    environment: str = Query(default="test_int", max_length=80),
):
    try:
        return container(request).plugins.describe(plugin_id, environment)
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/plugins/{plugin_id}/state", tags=["plugins"])
def plugin_state(plugin_id: str, body: PluginValuesRequest, request: Request):
    try:
        return container(request).plugins.state(
            plugin_id,
            body.environment,
            body.values,
            body.plugin_version,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/plugins/{plugin_id}/validate", tags=["plugins"])
def validate_plugin(plugin_id: str, body: PluginValuesRequest, request: Request):
    try:
        return dataclasses.asdict(container(request).plugins.validate(
            plugin_id,
            body.environment,
            body.values,
            body.plugin_version,
        ))
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post(
    "/plugins/{plugin_id}/operations/{operation_id}", tags=["plugins"]
)
def run_plugin_operation(
    plugin_id: str,
    operation_id: str,
    body: PluginActionRequest,
    request: Request,
):
    try:
        return container(request).plugins.run_operation(
            plugin_id,
            operation_id,
            body.environment,
            body.values,
            body.plugin_version,
            body.confirmation_token,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post(
    "/plugins/{plugin_id}/fields/{field_path:path}/options",
    tags=["plugins", "references"],
)
def plugin_reference_options(
    plugin_id: str,
    field_path: str,
    body: ReferenceRequest,
    request: Request,
):
    try:
        return container(request).plugins.options(
            plugin_id,
            field_path,
            body.environment,
            body.values,
            body.query,
            body.offset,
            body.limit,
            body.refresh,
            body.cache_status_only,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/environments/activate", tags=["environments"])
def activate_environment(
    body: EnvironmentActivationRequest, request: Request
) -> dict[str, object]:
    """Run the private preparation hook before the client commits a switch."""
    try:
        return container(request).environments.activate(
            body.previous_environment, body.environment
        ).as_dict()
    except EnvironmentChangeRejected as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "environment": body.environment},
        ) from exc


@router.get("/forms", tags=["forms"])
def forms(request: Request, category: str = Query(default="", max_length=80)):
    return {"items": container(request).forms.list_forms(category)}


@router.get("/drafts", tags=["drafts"])
def drafts(request: Request):
    return container(request).ai.list_drafts()


@router.put("/drafts/{form_id}", tags=["drafts"])
def save_draft(form_id: str, body: DraftSaveRequest, request: Request):
    try:
        return container(request).ai.save_draft(
            form_id=form_id,
            environment=body.environment,
            form_version=body.form_version,
            values=body.values,
            draft_id=body.draft_id,
            clear_review=body.clear_review,
            pending_review_fields=body.pending_review_fields,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Черновик не найден") from exc
    except Exception as exc:
        _raise_runtime_error(exc)


@router.delete(
    "/drafts/{draft_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["drafts"],
)
def delete_draft(draft_id: str, request: Request) -> Response:
    try:
        container(request).ai.delete_draft(draft_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Черновик не найден") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/forms/{form_id}", tags=["forms"])
def form_document(
    form_id: str,
    request: Request,
    environment: str = Query(default="test_int", max_length=80),
):
    try:
        return container(request).forms.describe(form_id, environment)
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/forms/{form_id}/state", tags=["forms"])
def form_state(form_id: str, body: ValuesRequest, request: Request):
    try:
        return container(request).forms.state(
            form_id, body.environment, body.values, body.form_version
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/forms/{form_id}/validate", tags=["forms"])
def validate_form(form_id: str, body: ValuesRequest, request: Request):
    try:
        result = container(request).forms.validate(
            form_id, body.environment, body.values, body.form_version
        )
        return dataclasses.asdict(result)
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/forms/{form_id}/preview", tags=["forms"])
def preview_form(form_id: str, body: ValuesRequest, request: Request):
    try:
        return container(request).forms.preview(
            form_id, body.environment, body.values, body.form_version
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/forms/{form_id}/submit", tags=["forms"])
def submit_form(form_id: str, body: SubmitRequest, request: Request):
    app_container = container(request)
    if body.draft_id:
        try:
            draft = app_container.ai.draft(body.draft_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Черновик не найден") from exc
        if draft.get("form_id") != form_id or draft.get("environment") != body.environment:
            raise HTTPException(
                status_code=409,
                detail="Черновик относится к другой форме или окружению",
            )
    try:
        result = app_container.forms.submit(
            form_id,
            body.environment,
            body.values,
            body.form_version,
            body.confirmation_token,
        )
    except Exception as exc:
        _raise_runtime_error(exc)
    if not result.get("success"):
        code = result.get("code")
        status_code = 409 if code == "confirmation_required" else 422
        raise HTTPException(status_code=status_code, detail=result)
    if body.draft_id:
        try:
            app_container.ai.delete_draft(body.draft_id)
        except Exception as exc:
            # Submission has already succeeded; an idempotently absent draft
            # or a local cleanup failure must not turn the external operation
            # into a client-visible failure that invites a duplicate retry.
            _log.warning(
                "Submitted draft cleanup failed draft_id=%s error_type=%s",
                body.draft_id,
                type(exc).__name__,
            )
    return result


@router.post("/forms/{form_id}/actions/{action_id}", tags=["forms"])
def run_form_action(
    form_id: str, action_id: str, body: ActionRequest, request: Request
):
    try:
        return container(request).forms.run_action(
            form_id,
            action_id,
            body.environment,
            body.values,
            body.form_version,
            body.confirmation_token,
            owner_field_path=body.owner_field_path,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post(
    "/forms/{form_id}/actions/{action_id}/dialog",
    tags=["forms"],
)
def open_form_action_dialog(
    form_id: str,
    action_id: str,
    body: ActionDialogOpenRequest,
    request: Request,
):
    try:
        return container(request).forms.open_action_dialog(
            form_id,
            action_id,
            body.environment,
            body.form_values,
            body.form_version,
            owner_field_path=body.owner_field_path,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post(
    "/forms/{form_id}/actions/{action_id}/dialog/state",
    tags=["forms"],
)
def calculate_form_action_dialog_state(
    form_id: str,
    action_id: str,
    body: ActionDialogStateRequest,
    request: Request,
):
    try:
        return container(request).forms.action_dialog_state(
            form_id,
            action_id,
            body.environment,
            body.form_values,
            body.dialog_values,
            body.form_version,
            owner_field_path=body.owner_field_path,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post(
    "/forms/{form_id}/actions/{action_id}/dialog/fields/{field_path:path}/options",
    tags=["references"],
)
def form_action_dialog_reference_options(
    form_id: str,
    action_id: str,
    field_path: str,
    body: ActionDialogReferenceRequest,
    request: Request,
):
    try:
        return container(request).forms.action_dialog_options(
            form_id,
            action_id,
            field_path,
            body.environment,
            body.form_values,
            body.dialog_values,
            body.form_version,
            body.query,
            body.offset,
            body.limit,
            body.refresh,
            body.cache_status_only,
            owner_field_path=body.owner_field_path,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post(
    "/forms/{form_id}/actions/{action_id}/dialog/actions/{dialog_action_id}",
    tags=["forms"],
)
def run_form_action_dialog_button(
    form_id: str,
    action_id: str,
    dialog_action_id: str,
    body: ActionDialogExecuteRequest,
    request: Request,
):
    try:
        return container(request).forms.run_action_dialog_button(
            form_id,
            action_id,
            dialog_action_id,
            body.environment,
            body.form_values,
            body.dialog_values,
            body.form_version,
            body.confirmation_token,
            owner_field_path=body.owner_field_path,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/forms/{form_id}/fields/{field_path:path}/options", tags=["references"])
def reference_options(
    form_id: str, field_path: str, body: ReferenceRequest, request: Request
):
    try:
        return container(request).forms.options(
            form_id,
            field_path,
            body.environment,
            body.values,
            body.query,
            body.offset,
            body.limit,
            body.refresh,
            body.cache_status_only,
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/forms/{form_id}/ticket", tags=["forms"])
def fetch_ticket(form_id: str, body: TicketRequest, request: Request):
    try:
        return container(request).forms.fetch_ticket(
            form_id,
            body.environment,
            body.ticket_id,
            body.values,
            body.form_version,
        )
    except FormAIUnavailableError as exc:
        # Connection/configuration failures are an actionable operation conflict,
        # not an opaque internal-server error.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        _raise_runtime_error(exc)


@router.get("/runs", tags=["runs"])
def runs(request: Request):
    result = []
    for record in container(request).run_storage.load_all():
        current = None
        try:
            form = FormRegistry().get(record.form_id)
            current = {field.key: field.field_type.value for field in form.fields}
        except KeyError:
            pass
        item = dataclasses.asdict(record)
        item["stale"] = current is None or current != record.fields_snapshot
        result.append(item)
    return {"items": result}


@router.delete("/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["runs"])
def delete_run(run_id: str, request: Request) -> Response:
    container(request).run_storage.delete(run_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/search", tags=["search"])
def search(body: SearchRequest, request: Request):
    try:
        return container(request).forms.search(
            body.kind, body.environments, body.query, body.limit, body.refresh
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/search/cache-status", tags=["search"])
def search_cache_status(body: SearchStatusRequest, request: Request):
    """Return per-environment cache timestamps before an explicit refresh."""
    try:
        return container(request).forms.search_cache_status(
            body.kind, body.environments
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/search/refresh", tags=["search"])
def refresh_search_catalog(body: SearchStatusRequest, request: Request):
    """Explicitly reload the selected search catalogs after UI confirmation."""
    try:
        return container(request).forms.refresh_search_catalog(
            body.kind, body.environments
        )
    except Exception as exc:
        _raise_runtime_error(exc)


@router.post("/submissions/{submission_id}/poll", tags=["submissions"])
def poll_submission(submission_id: str, request: Request):
    try:
        return container(request).forms.poll(submission_id)
    except Exception as exc:
        _raise_runtime_error(exc)


@router.get("/opencode/status", tags=["opencode"])
def opencode_status(request: Request):
    status = container(request).opencode_manager.status
    return {**dataclasses.asdict(status), "native_chat": supports_native_chat(status.version)}


@router.post("/opencode/authenticate", tags=["opencode"])
def opencode_authenticate(body: OpenCodeAuthenticateRequest, request: Request):
    """Save a write-only password and return the resulting connection status."""
    app_container = container(request)
    manager = app_container.opencode_manager
    try:
        update_settings(
            app_container.env_manager, manager,
            {OPENCODE_SERVER_PASSWORD_KEY: body.password.get_secret_value()}, [],
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        # Preserve the active address and ownership, including a managed server's
        # dynamically allocated port. Login must not stop/restart that process.
        manager.check_status(refresh_credentials=True)
    except OpenCodeManagerError:
        pass  # The status carries the typed auth failure or another check error.
    return dataclasses.asdict(manager.status)


@router.post("/opencode/{action}", tags=["opencode"])
def opencode_action(action: str, request: Request):
    manager = container(request).opencode_manager
    try:
        if action == "connect":
            manager.connect()
        elif action == "create":
            manager.create()
        elif action == "check":
            manager.check_status()
        elif action == "restart":
            manager.restart()
        elif action in {"stop", "disconnect"}:
            manager.disconnect()
        else:
            raise HTTPException(status_code=404, detail="Неизвестное действие")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return dataclasses.asdict(manager.status)


@router.get("/opencode/models", tags=["opencode"])
def opencode_models(request: Request):
    client = container(request).opencode_manager.client
    if client is None:
        raise HTTPException(status_code=503, detail="OpenCode не подключён")
    try:
        catalog = client.configured_model_catalog(agent_name="autodeploy-copilot")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "items": [dataclasses.asdict(item) for item in catalog.models],
        "default": dataclasses.asdict(catalog.default) if catalog.default else None,
    }


@router.get("/opencode/mcp", tags=["opencode"])
def opencode_mcp(request: Request):
    client = container(request).opencode_manager.client
    if client is None:
        return {"connected": False, "items": []}
    try:
        servers = client.list_mcp_servers()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "connected": True,
        "items": [
            {
                "name": name,
                "status": str(value.get("status") or "unknown"),
                "error": str(value.get("error") or ""),
            }
            for name, value in sorted(servers.items())
        ],
    }


@router.get("/opencode/mcp/{name}/tools", tags=["opencode"])
def opencode_mcp_tools(name: str, request: Request, refresh: bool = False):
    try:
        return container(request).mcp_management.catalog(name, refresh=refresh)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/opencode/mcp/{name}/restart", tags=["opencode"])
def opencode_mcp_restart(name: str, request: Request):
    try:
        return container(request).mcp_management.restart(name)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/opencode/mcp/{name}/tools/{tool}/policy", tags=["opencode"])
def opencode_mcp_tool_policy(name: str, tool: str, body: MCPToolPolicyRequest, request: Request):
    try:
        return container(request).mcp_management.update(name, tool, body.policy)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
