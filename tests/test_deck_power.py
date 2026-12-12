"""Verify temporary deck power and CLI control without direct USB or persistent writes."""
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from foxoe import deck_cli
from foxoe.__main__ import main
from foxoe.controller import Controller
from foxoe.models import Configuration
from foxoe.server import create_app
from foxoe.store import Store

ORIGIN='http://127.0.0.1:8765'


def test_power_is_temporary_rejects_bad_requests_and_recovers(tmp_path):
    """Reject invalid or cross-origin power changes and keep power out of saved configuration."""
    app=create_app(tmp_path,hardware=False)
    with TestClient(app,base_url=ORIGIN) as client:
        assert client.get('/api/deck/power').json()['enabled'] is True
        before=client.get('/api/config').json()
        for body in ({'enabled':'false'},{'enabled':0},{'enabled':None},{},{'enabled':False,'extra':True}):
            assert client.put('/api/deck/power',json=body,headers={'origin':ORIGIN}).status_code==422
        for headers in ({},{'origin':'https://evil.test'},{'origin':ORIGIN,'sec-fetch-site':'cross-site'}):
            assert client.put('/api/deck/power',json={'enabled':False},headers=headers).status_code==403
        assert app.state.controller.device_enabled is True
        assert client.put('/api/deck/power',json={'enabled':False},headers={'origin':ORIGIN}).json()['brightness']==0
        assert client.get('/api/config').json()==before
        assert create_app(tmp_path,hardware=False).state.controller.device_enabled is True
        assert client.put('/api/deck/power',json={'enabled':'true'},headers={'origin':ORIGIN}).status_code==422
        assert client.put('/api/deck/power',json={'enabled':True},headers={'origin':'https://evil.test'}).status_code==403
        assert app.state.controller.device_enabled is False
        assert client.put('/api/deck/power',json={'enabled':True},headers={'origin':ORIGIN}).json()['brightness']==before['brightness']


def test_restart_ignores_previously_saved_off_state(tmp_path):
    """Start enabled even when an obsolete database table records an earlier off state."""
    store=Store(tmp_path)
    with store.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS device_state (id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL)')
        db.execute('INSERT OR REPLACE INTO device_state VALUES (1, 0)')
    with TestClient(create_app(tmp_path,hardware=False),base_url=ORIGIN) as client:
        status=client.get('/api/deck/power').json()
        assert status['enabled'] is True
        assert status['brightness']==store.load().brightness


def test_power_disables_presses_preserves_layout_and_rejects_old_generations():
    """Suppress input while off and reject stale presses after power resumes."""
    controller=Controller(Configuration(),ORIGIN)
    queue=controller.connect('browser'); controller.context('browser','doc',ORIGIN)
    original=controller.buttons(); generation=controller.generation
    controller.set_device_enabled(False)
    controller.press(0,True,generation)
    controller.press(14,True,controller.generation)
    assert queue.empty() and not controller.held
    assert controller.buttons()==original
    controller.configure(controller.config.model_copy(update={'brightness':23}))
    assert controller.device_enabled is False
    controller.context('browser','next',ORIGIN)
    controller.set_device_enabled(True)
    while not queue.empty(): queue.get_nowait()
    controller.press(0,True,generation)
    assert queue.empty()
    controller.press(0,False,controller.generation)
    controller.press(0,True,controller.generation)
    assert queue.get_nowait()['type']=='launch'


def test_concurrent_power_commands_never_access_database(tmp_path,monkeypatch):
    """Race runtime power requests while making any database access fail immediately."""
    app=create_app(tmp_path,hardware=False)
    with TestClient(app,base_url=ORIGIN) as client:
        def unexpected_database_access():
            """Fail if a supposedly temporary power operation reaches persistent storage."""
            raise AssertionError('Power commands must not access persistent storage')
        with monkeypatch.context() as patch:
            patch.setattr(app.state.store,'connect',unexpected_database_access)
            def command(enabled):
                """Submit one power setting and check its immediate response."""
                response=client.put('/api/deck/power',json={'enabled':enabled},headers={'origin':ORIGIN})
                assert response.status_code==200
                assert response.json()['enabled'] is enabled
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(command,[True,False]*8))
            command(False)
            assert client.get('/api/deck/power').json()['enabled'] is False
        config=app.state.store.load(); app.state.store.save(config)
        assert app.state.controller.device_enabled is False
    assert create_app(tmp_path,hardware=False).state.controller.device_enabled is True


def test_cli_routes_through_service_with_safe_transport(monkeypatch,capsys):
    """Require loopback HTTP control with proxies and redirects disabled."""
    original_client=httpx.Client
    requests=[]
    def handler(request):
        """Validate each CLI request and return a synthetic connected-device response."""
        requests.append(request)
        assert request.url==deck_cli.URL
        if request.method=='PUT':
            assert request.headers['origin']==ORIGIN
            enabled=json.loads(request.content)['enabled']
        else: enabled=True
        return httpx.Response(200,json={'enabled':enabled,'device':'connected','brightness':65 if enabled else 0})
    def factory(**kwargs):
        """Check client safety options before attaching the isolated mock transport."""
        assert kwargs=={'timeout':5,'trust_env':False,'follow_redirects':False}
        return original_client(transport=httpx.MockTransport(handler),**kwargs)
    monkeypatch.setattr(deck_cli.httpx,'Client',factory)
    for action in ('off','on','status'): main(['deck',action])
    assert [r.method for r in requests]==['PUT','PUT','GET']
    assert 'Stream Deck off' in capsys.readouterr().out
    with pytest.raises(SystemExit) as error: main(['deck','invalid'])
    assert error.value.code==2 and len(requests)==3


@pytest.mark.parametrize('failure',['offline','http','redirect','invalid','wrong_shape'])
def test_cli_failure_is_nonzero_sanitized_and_can_retry(monkeypatch,capsys,failure):
    """Hide response diagnostics on failures and allow the next CLI invocation to succeed."""
    original_client=httpx.Client
    calls=0
    def handler(request):
        """Fail the first request in the selected way, then provide a valid status."""
        nonlocal calls
        calls+=1
        if calls>1: return httpx.Response(200,json={'enabled':True,'device':'connected'})
        if failure=='offline': raise httpx.ConnectError('sensitive diagnostic',request=request)
        if failure=='http': return httpx.Response(503,text='sensitive diagnostic')
        if failure=='redirect': return httpx.Response(302,headers={'location':'https://evil.test/'})
        if failure=='wrong_shape': return httpx.Response(200,json={'enabled':'yes','device':'connected'})
        return httpx.Response(200,text='sensitive diagnostic')
    monkeypatch.setattr(deck_cli.httpx,'Client',lambda **kwargs: original_client(transport=httpx.MockTransport(handler),**kwargs))
    with pytest.raises(SystemExit) as error: deck_cli.main(['off'])
    assert error.value.code==1
    assert 'sensitive diagnostic' not in capsys.readouterr().err
    deck_cli.main(['on'])
    assert calls==2
