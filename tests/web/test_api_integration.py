from __future__ import annotations

import json
import http.client
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest


def free_port() -> int:
    with socket.socket() as value:
        value.bind(("127.0.0.1", 0))
        return int(value.getsockname()[1])


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    runtime = tmp_path_factory.mktemp("server")
    port = free_port()
    environment = os.environ.copy()
    environment.update({
        "AUTODEPLOY_HOST": "127.0.0.1",
        "AUTODEPLOY_PORT": str(port),
        "AUTODEPLOY_OPEN_BROWSER": "false",
        "AUTODEPLOY_OPENCODE_AUTO_CONNECT": "false",
        "AUTODEPLOY_MCP_ENABLED": "true",
        "AUTODEPLOY_DATA_DIR": str(runtime / "data"),
        "AUTODEPLOY_ENV_FILE": str(runtime / ".env"),
        "AUTODEPLOY_LOG_DIR": str(runtime / "logs"),
    })
    process = subprocess.Popen(
        [sys.executable, "-m", "webapp"],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Server failed:\n" + (process.stdout.read() if process.stdout else ""))
        try:
            with urllib.request.urlopen(base + "/api/v1/health", timeout=0.5) as response:
                if response.status == 200:
                    break
        except OSError:
            time.sleep(0.1)
    else:
        process.terminate()
        raise TimeoutError("Server did not start")
    yield base
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def request(base: str, path: str, *, method: str = "GET", body=None, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        request_headers["Content-Type"] = "application/json"
    value = urllib.request.Request(base + path, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(value, timeout=10) as response:
            content = response.read()
            return response.status, response.headers, content
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


@pytest.mark.integration
def test_server_only_emits_service_messages_on_unhandled_error(tmp_path: Path):
    port = free_port()
    (tmp_path / ".env").write_text("AUTODEPLOY_SERVICE_PROVIDER=private_adapter:factory\n")
    environment = {
        **os.environ,
        "AUTODEPLOY_HOST": "127.0.0.1",
        "AUTODEPLOY_PORT": str(port),
        "AUTODEPLOY_OPEN_BROWSER": "false",
        "AUTODEPLOY_OPENCODE_AUTO_CONNECT": "false",
        "AUTODEPLOY_OPENCODE_LOG_LEVEL": "DEBUG",
        "AUTODEPLOY_DATA_DIR": str(tmp_path),
        "AUTODEPLOY_ENV_FILE": str(tmp_path / ".env"),
        "AUTODEPLOY_LOG_DIR": str(tmp_path),
        "PYTHONPATH": os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]),
    }
    (tmp_path / "private_adapter.py").write_text(
        "from webapp.extensions import default_services as factory\n"
    )
    script = """
import logging
from webapp.api import router
from webapp.__main__ import main

@router.post("/test-service")
def operation():
    logging.getLogger("web.forms").error("UI operation")
    logging.getLogger("opencode.manager").debug("diagnostic")
    logging.getLogger("services.orders").info("processing order")
    try:
        raise RuntimeError("private response body")
    except RuntimeError:
        logging.getLogger("private_adapter").exception("invalid order token=hidden123", stack_info=True)
        raise

main()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2],
        env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            try:
                if request(base, "/api/v1/health")[0] == 200:
                    break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("Server failed to start")
        status, _, body = request(base, "/api/v1/test-service", method="POST")
        assert status == 500
        assert b"private response" not in body
        assert request(base, "/api/v1/health")[0] == 200
    finally:
        process.terminate()
        console, _ = process.communicate(timeout=10)
    for output in (console, (tmp_path / "autodeploy.log").read_text(encoding="utf-8")):
        assert len(output.splitlines()) == 2, output
        assert output.count("services.orders: processing order") == 1
        assert output.count("private_adapter: invalid order token=[REDACTED]") == 1
        assert "hidden123" not in output
        assert "private response" not in output
        assert "Traceback" not in output
    assert "diagnostic" in (tmp_path / "opencode.log").read_text(encoding="utf-8")


@pytest.mark.integration
@pytest.mark.parametrize("body", [
    {"password": "invalid-secret", "unexpected": "also-secret"},
    {"password": {"secret": "invalid-secret"}},
    {"password": ""},
])
def test_opencode_password_validation_never_echoes_input(server: str, body) -> None:
    status, _, content = request(
        server, "/api/v1/opencode/authenticate", method="POST", body=body,
    )
    assert status == 422
    assert b"invalid-secret" not in content
    assert b"also-secret" not in content


@pytest.mark.integration
def test_health_catalog_openapi_and_spa(server: str) -> None:
    status, headers, content = request(server, "/api/v1/health")
    assert status == 200
    assert json.loads(content)["service"] == "gravitee-autodeploy-web"
    assert headers["x-content-type-options"] == "nosniff"

    status, _, content = request(server, "/api/v1/catalog")
    catalog = json.loads(content)
    assert status == 200
    assert any(form["id"] == "api.create" for category in catalog["categories"] for form in category["forms"])
    status, _, content = request(server, "/api/openapi.json")
    assert status == 200
    openapi_paths = json.loads(content)["paths"]
    assert {
        "/api/v1/forms/{form_id}/actions/{action_id}/dialog",
        "/api/v1/forms/{form_id}/actions/{action_id}/dialog/state",
        "/api/v1/forms/{form_id}/actions/{action_id}/dialog/fields/{field_path}/options",
        "/api/v1/forms/{form_id}/actions/{action_id}/dialog/actions/{dialog_action_id}",
        "/api/v1/tickets/configuration",
        "/api/v1/tickets/query",
        "/api/v1/tickets/card",
        "/api/v1/tickets/actions/{action_id}",
    } <= set(openapi_paths)
    status, headers, content = request(server, "/forms/api.create")
    assert status == 200
    assert "text/html" in headers["content-type"]
    assert b'<div id="root"></div>' in content

    status, _, content = request(server, "/api/v1/plugins")
    assert status == 200
    assert json.loads(content) == {"items": []}

    status, _, content = request(server, "/api/v1/plugins/ai-policy")
    assert status == 200
    assert json.loads(content) == {
        "ai_visible": False,
        "plugins": [],
        "requires_new_session": True,
    }

    status, _, content = request(
        server, "/api/v1/tickets/configuration?environment=test_int"
    )
    assert status == 200
    assert json.loads(content)["enabled"] is False

    status, _, content = request(
        server,
        "/api/v1/tickets/query",
        method="POST",
        body={
            "environment": "test_int",
            "query": "",
            "filters": {},
            "sort_key": "",
            "sort_direction": "desc",
            "offset": 0,
            "limit": 25,
        },
    )
    assert status == 503
    assert "не подключён" in json.loads(content)["detail"]


@pytest.mark.integration
def test_environment_activation_contract(server: str) -> None:
    status, _, content = request(
        server,
        "/api/v1/environments/activate",
        method="POST",
        body={"previous_environment": "test_int", "environment": "prod_int"},
    )
    assert status == 200
    assert json.loads(content) == {
        "previous_environment": "test_int",
        "environment": "prod_int",
        "changed": True,
        "hook_configured": False,
    }

    status, _, content = request(
        server,
        "/api/v1/environments/activate",
        method="POST",
        body={"previous_environment": "test_int", "environment": "unknown"},
    )
    assert status == 422
    assert "Неизвестное окружение" in json.loads(content)["detail"]["message"]


@pytest.mark.integration
def test_chat_reference_search_is_explicitly_cache_only(server: str) -> None:
    status, _, content = request(
        server,
        "/api/v1/ai/reference-mentions/search",
        method="POST",
        body={"environment": "test_int", "query": "payments", "limit": 20},
    )
    payload = json.loads(content)
    assert status == 200
    assert payload["cache_only"] is True
    assert payload["environment"] == "test_int"

    status, _, _ = request(
        server,
        "/api/v1/ai/reference-mentions/search",
        method="POST",
        body={
            "environment": "test_int",
            "query": "payments",
            "refresh": True,
        },
    )
    assert status == 422, "the mention API must not expose a refresh switch"


@pytest.mark.integration
def test_form_validation_contract(server: str) -> None:
    status, _, content = request(server, "/api/v1/forms/api.create?environment=test_int")
    document = json.loads(content)
    assert status == 200
    status, _, content = request(
        server,
        "/api/v1/forms/api.create/validate",
        method="POST",
        body={
            "environment": "test_int",
            "form_version": document["version"],
            "values": {
                "name": "Orders",
                "owner": "Team",
                "category": "internal",
                "context_path": "/orders",
                "endpoint_type": "rest",
            },
        },
    )
    validation = json.loads(content)
    assert status == 200
    assert validation["valid"] is True


@pytest.mark.integration
def test_persistent_draft_api_lifecycle(server: str) -> None:
    status, _, content = request(server, "/api/v1/forms/api.create?environment=test_int")
    document = json.loads(content)
    status, _, content = request(
        server,
        "/api/v1/drafts/api.create",
        method="PUT",
        body={
            "environment": "test_int",
            "form_version": document["version"],
            "values": {"name": "Черновик API"},
            "draft_id": "",
            "clear_review": False,
        },
    )
    saved = json.loads(content)
    assert status == 200
    assert saved["source"] == "manual"
    assert saved["result"]["values"]["name"] == "Черновик API"

    status, _, content = request(server, "/api/v1/drafts")
    items = json.loads(content)["items"]
    assert status == 200
    assert any(item["id"] == saved["id"] for item in items)

    assert request(server, f"/api/v1/drafts/{saved['id']}", method="DELETE")[0] == 204
    assert request(server, f"/api/v1/ai/drafts/{saved['id']}")[0] == 404
    status, _, _ = request(
        server,
        "/api/v1/drafts/api.create",
        method="PUT",
        body={
            "environment": "test_int",
            "form_version": document["version"],
            "values": {"name": "Запоздалое сохранение"},
            "draft_id": saved["id"],
            "clear_review": False,
        },
    )
    assert status == 404

    status, _, content = request(server, "/api/v1/drafts")
    assert status == 200
    assert all(
        item["id"] != saved["id"] for item in json.loads(content)["items"]
    )


@pytest.mark.integration
def test_browser_origin_and_request_limits(server: str) -> None:
    status, _, content = request(
        server, "/api/v1/health", headers={"Origin": "https://malicious.example"}
    )
    assert status == 403
    assert json.loads(content)["error"]["code"] == "origin_rejected"
    status, _, content = request(
        server,
        "/api/v1/forms/api.create/state",
        method="POST",
        body={},
        headers={"Content-Length": str(3 * 1024 * 1024)},
    )
    assert status == 413
    assert json.loads(content)["error"]["code"] == "request_too_large"

    # A client can omit Content-Length and stream chunked data.  The server
    # still stops reading at the configured hard limit instead of buffering it.
    parsed_port = int(server.rsplit(":", 1)[1])
    connection = http.client.HTTPConnection("127.0.0.1", parsed_port, timeout=10)
    try:
        connection.request(
            "POST",
            "/api/v1/forms/api.create/state",
            body=iter((b"x" * (1024 * 1024), b"y" * (1024 * 1024 + 1))),
            headers={"Content-Type": "application/json"},
            encode_chunked=True,
        )
        response = connection.getresponse()
        payload = json.loads(response.read())
        assert response.status == 413
        assert response.getheader("x-content-type-options") == "nosniff"
        assert payload["error"]["code"] == "request_too_large"
    finally:
        connection.close()


@pytest.mark.integration
def test_settings_keep_secrets_write_only(server: str) -> None:
    status, _, content = request(server, "/api/v1/settings")
    assert status == 200
    fields = [field for group in json.loads(content)["groups"] for field in group["fields"]]
    token = next(field for field in fields if field["key"] == "TFS_TOKEN")
    assert token["value"] is None

    status, _, content = request(
        server, "/api/v1/settings", method="PUT",
        body={"values": {"TFS_TOKEN": "integration-sensitive-token"}, "clear": []},
    )
    assert status == 200
    assert b"integration-sensitive-token" not in content
    updated = [field for group in json.loads(content)["groups"] for field in group["fields"]]
    assert next(field for field in updated if field["key"] == "TFS_TOKEN")["configured"] is True

    status, _, content = request(
        server, "/api/v1/settings", method="PUT",
        body={"values": {"AUTODEPLOY_PORT": "0"}, "clear": []},
    )
    error = json.loads(content)["detail"]
    assert status == 422
    assert error["fields"] == ["AUTODEPLOY_PORT"]
    assert "минимум 1" in error["message"]


@pytest.mark.integration
def test_ticket_type_prompts_can_be_managed_through_settings_api(server: str) -> None:
    status, _, content = request(
        server,
        "/api/v1/settings/itsm-ai-prompts",
        method="PUT",
        body={"rules": [{
            "ticket_type": "create_api_v2",
            "prompt": "Use requested_api.contextPath for context_path.",
        }]},
    )
    assert status == 200
    document = json.loads(content)
    assert document["rules"] == [{
        "ticket_type": "create_api_v2",
        "prompt": "Use requested_api.contextPath for context_path.",
    }]

    status, _, content = request(server, "/api/v1/settings/itsm-ai-prompts")
    assert status == 200
    assert json.loads(content)["rules"] == document["rules"]


@pytest.mark.integration
def test_streamable_http_mcp_lists_and_calls_documented_tools(server: str) -> None:
    status, _, content = request(
        server, "/api/mcp", method="POST",
        body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
    )
    assert status == 200
    assert json.loads(content)["result"]["serverInfo"]["name"] == "gravitee-autodeploy"

    status, _, content = request(
        server, "/api/mcp", method="POST",
        body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    tools = json.loads(content)["result"]["tools"]
    assert {tool["name"] for tool in tools} >= {
        "search_forms",
        "semantic_search_forms",
        "get_form_schema",
        "prepare_form_draft",
        "research_repository",
        "preview_form_submission",
    }
    assert all(tool["annotations"]["destructiveHint"] is False for tool in tools)
    assert next(
        tool for tool in tools if tool["name"] == "prepare_form_draft"
    )["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    draft_tool = next(
        tool for tool in tools if tool["name"] == "prepare_form_draft"
    )
    assert "array of objects" in draft_tool["description"]
    assert "plan_2.name" in draft_tool["description"]

    status, _, content = request(
        server, "/api/mcp", method="POST",
        body={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_forms", "arguments": {"query": "создание api"}}},
    )
    result = json.loads(content)["result"]
    assert result["isError"] is False
    assert any(item["id"] == "api.create" for item in result["structuredContent"]["items"])
