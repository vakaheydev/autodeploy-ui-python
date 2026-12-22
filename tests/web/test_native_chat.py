from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from webapp.ai_api import router
from webapp.ai_service import WebAIService, WebCopilotSession


def test_native_pairing_only_from_same_origin_and_never_cached():
    app = FastAPI()
    app.include_router(router)
    ai = Mock()
    app.state.container = SimpleNamespace(ai=ai)
    ai.open_native_chat.return_value = {"pair": "once"}
    headers = {"origin": "http://testserver", "sec-fetch-site": "same-origin", "x-autodeploy-native": "1"}
    with TestClient(app) as browser:
        for key in headers:
            response = browser.post("/api/v1/ai/native", headers={**headers, key: "invalid"}, json={})
            assert response.status_code == 403
        ai.open_native_chat.assert_not_called()
        response = browser.post("/api/v1/ai/native", headers=headers, json={"ticket_id": "INC1"})
        assert response.status_code == 201
        assert response.headers["cache-control"] == "no-store"
        ai.open_native_chat.assert_called_once_with("test_int", "INC1")


@pytest.mark.parametrize("ownership", ["owned", "external"])
def test_native_session_has_its_own_turn_and_permissions(ownership):
    client = Mock(base_url="http://127.0.0.1:4096")
    client.native_pair_code.return_value = "single-use"
    status = SimpleNamespace(state="ready", version="2.6.6", address=client.base_url, ownership=ownership)
    manager = SimpleNamespace(client=client, status=status)
    ai = WebAIService(SimpleNamespace(opencode_manager=manager, settings=SimpleNamespace(mcp_enabled=True)))
    chat = Mock()
    chat.prepare_native_chat.return_value = "ses_test"
    ai._new_session = Mock(return_value=WebCopilotSession(
        "workflow", chat, "local", "test", "", ("none",), Mock(),
    ))
    result = ai.open_native_chat("test_int")
    assert result["session_id"] == "ses_test"
    assert not ai._sessions
    if ownership == "owned":
        assert result["pair"] == "single-use"
    else:
        assert result["pair"] is None
        client.native_pair_code.assert_not_called()
    chat.native_turn_id.side_effect = [RuntimeError("idle"), "first", "second"]
    with pytest.raises(RuntimeError, match="idle"):
        ai._active_workflow("workflow")
    session, job = ai._active_workflow("workflow")
    assert job == "first"
    previous = session.cancel_event
    assert ai._active_workflow("workflow")[1] == "second"
    assert previous.is_set()
    ai.close()
    chat.detach.assert_called_once()
