"""Exercise the local HTTP and WebSocket boundaries with isolated application state."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from foxoe.server import ORIGIN, create_app


@pytest.fixture
def api(tmp_path):
    """Yield a loopback-origin client and app backed by temporary data without USB."""
    app = create_app(tmp_path, hardware=False)
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, app


def test_cross_origin_and_rebinding_denied(api):
    """Reject foreign browser origins and hosts that could bypass the loopback boundary."""
    client, app = api
    assert client.get("/api/state", headers={"host": "attacker.example"}).status_code == 400
    assert client.post("/api/pair", headers={"origin": "https://attacker.example"}).status_code == 403
    assert client.post("/api/pair").status_code == 403
    assert client.get("/api/state", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.post("/api/pair", headers={"origin": ORIGIN}).json()["token"] == app.state.store.token


def test_health_identifies_the_running_release_and_keeps_local_boundary(api):
    """Check health identity while retaining host and origin restrictions."""
    import os
    from foxoe.server import ROOT
    client, _ = api
    assert client.get('/api/health').json() == {'pid': os.getpid(), 'release': str(ROOT)}
    assert client.get('/api/health', headers={'origin': 'https://example.test'}).status_code == 403
    assert client.get('/api/health', headers={'host': 'example.test'}).status_code == 400


def test_invalid_save_conflict_and_recovery(api):
    """Keep configuration intact after validation failures and stale-revision saves."""
    client, _ = api
    original = client.get("/api/config").json()
    headers = {"origin": ORIGIN}
    assert client.put("/api/config", json={**original, "brightness": -1}, headers=headers).status_code == 422
    assert client.get("/api/config").json() == original
    saved = client.put("/api/config", json={**original, "title": "Station"}, headers=headers).json()
    assert saved["revision"] == 1
    assert client.put("/api/config", json=original, headers=headers).status_code == 409
    assert client.put("/api/config", json={**saved, "title": "Recovered"}, headers=headers).status_code == 200


def test_bridge_authentication_and_disconnect_cleanup(api):
    """Require the pairing credential and release browser ownership after disconnect."""
    client, app = api
    headers = {"origin": "chrome-extension://test-extension"}
    with client.websocket_connect("ws://127.0.0.1:8765/bridge", headers=headers) as socket:
        socket.send_json({"token": "wrong"})
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    with client.websocket_connect("ws://127.0.0.1:8765/bridge", headers=headers) as socket:
        socket.send_json({"token": app.state.store.token})
        assert socket.receive_json()["type"] == "configuration"
        socket.send_json({"type": "context", "document": "doc", "url": ORIGIN + "/"})
        assert socket.receive_json()["type"] == "ack"
        assert client.get("/api/state").json()["connected"]
    assert not client.get("/api/state").json()["connected"]
    with client.websocket_connect("ws://127.0.0.1:8765/bridge", headers=headers) as socket:
        socket.send_json({"token": app.state.store.token})
        assert socket.receive_json()["type"] == "configuration"


def test_malformed_bridge_message_then_valid_ping(api):
    """Return an error for bad JSON while allowing a later valid bridge request."""
    client, app = api
    with client.websocket_connect("ws://127.0.0.1:8765/bridge", headers={"origin": "chrome-extension://test"}) as socket:
        socket.send_json({"token": app.state.store.token})
        socket.receive_json()
        socket.send_text("not-json")
        assert socket.receive_json()["type"] == "error"
        socket.send_json({"type": "ping"})
        assert socket.receive_json()["type"] == "pong"
        assert socket.receive_json()["type"] == "ack"


def test_regular_page_cannot_open_bridge(api):
    """Reject browser pages that attempt to impersonate the extension WebSocket client."""
    client, _ = api
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("ws://127.0.0.1:8765/bridge", headers={"origin": ORIGIN}):
            pass


def test_dashboard_saves_text_only_launchers_and_rejects_bad_sizes(api):
    """Persist null icons and valid text sizes while rejecting invalid renderer inputs."""
    client, _ = api
    config = client.get('/api/config').json()
    config['apps'][0].update(icon=None, textSize=32)
    saved = client.put('/api/config', json=config, headers={'origin': ORIGIN})
    assert saved.status_code == 200
    current = client.get('/api/config').json()
    assert current['apps'][0]['icon'] is None
    assert current['apps'][0]['textSize'] == 32
    config = saved.json()
    config['apps'][0]['textSize'] = 0
    assert client.put('/api/config', json=config, headers={'origin': ORIGIN}).status_code == 422
    assert client.get('/api/config').json() == current


def test_generated_sprite_served_as_svg_without_path_traversal(api):
    """Serve the icon sprite with the correct media type and reject filesystem traversal."""
    client, _ = api
    response = client.get('/heroicons.svg')
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('image/svg+xml')
    assert '<symbol id="user"' in response.text
    assert client.get('/icon_catalog.json').status_code == 404
