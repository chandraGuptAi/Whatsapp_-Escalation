"""Private storage, signed identities and lifecycle isolation across ERP users."""
import asyncio
from dataclasses import replace
from pathlib import Path
import time
from unittest.mock import Mock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

from app.erp.application import create_app
from app.core.erp.settings import Settings
from app.core.erp.users import for_user, user_hash, events_scope, drop_storage
from app.core.events.tenant_bus import TenantEventBus
from app.core.events import erp_routes as routes
from .test_realtime import redis_case, fake_request
from .escalation_analyst.test_core import message


@pytest.fixture
def settings(tmp_path):
    return replace(Settings(), database_url='', sqlite_path=str(tmp_path/'private.sqlite3'),
                   whatsapp_session_path=str(tmp_path/'session.sqlite3'), whatsapp_autostart=False,
                   scheduler_enabled=False, events_redis_url='', events_tenant_id='test',
                   events_manual_enabled=False, identity_mode='header', legacy_owner_id='legacy',
                   ingest_secret='internal-secret')


def capture(api, owner='A'):
    return api.post('/internal/whatsapp/messages', json=message(),
                    headers={'X-Ingest-Secret': 'internal-secret', 'X-User-Id': owner})


def test_private_locations_and_legacy_opt_in(settings):
    a, b = for_user(settings, 'A'), for_user(settings, 'B')
    assert a.db_schema == 'esc_u_' + user_hash('A')
    assert a.db_schema != b.db_schema
    assert a.sqlite_path != b.sqlite_path != settings.sqlite_path
    assert a.whatsapp_session_path != b.whatsapp_session_path
    assert a.events_scope == events_scope('test', 'A') != b.events_scope
    legacy = for_user(settings, 'legacy')
    assert legacy.db_schema == settings.db_schema
    assert legacy.sqlite_path == settings.sqlite_path
    assert legacy.whatsapp_session_path == settings.whatsapp_session_path
    assert legacy.events_scope != settings.events_tenant_id
    assert for_user(replace(settings, legacy_owner_id=''), 'legacy').db_schema.startswith('esc_u_')
    with pytest.raises(Exception):
        drop_storage(legacy)


def test_messages_clusters_presets_reports_exports_and_cache_are_private(settings):
    app = create_app(settings)
    with TestClient(app) as api:
        assert capture(api).json()['inserted']
        a, b = {'X-User-Id': 'A'}, {'X-User-Id': 'B'}
        assert len(api.get('/groups', headers=a).json()['groups']) == 1
        assert api.get('/groups', headers=b).json() == {'groups': []}
        assert api.get('/groups/test@g.us/messages', headers=b).status_code == 404
        assert api.get('/groups/test@g.us/messages', headers=a).json()['summary']['total'] == 1
        assert api.post('/clusters', json={'id': 'only-a', 'name': 'Only A'}, headers=a).status_code == 200
        assert 'only-a' not in [c['id'] for c in api.get('/clusters', headers=b).json()['clusters']]
        assert api.post('/report-presets', json={'name': 'Only A', 'config': {}}, headers=a).status_code == 201
        assert api.get('/report-presets', headers=b).json()['presets'] == []
        ra, rb = app.state.runtimes.get('A'), app.state.runtimes.get('B')
        report = ra.reports.save(dict(group_id='test@g.us', report='private A', scope='group'))
        assert rb.reports.history() == []
        assert api.get(f'/reports/{report}', headers=b).status_code == 404
        assert api.get(f'/reports/{report}/download?format=xlsx', headers=b).status_code == 404
        assert api.get(f'/reports/{report}/download?format=md', headers=a).status_code == 200
        assert api.get('/master/directory', headers=a).status_code == 200
        directory = {'employees': [{'id': 'emp-A', 'name': 'Only A'}]}
        assert api.put('/master/directory', json=directory, headers=a).status_code == 200
        assert api.get('/master/directory', headers=b).json()['employees'] == []
        ra.analysis_cache.save('same', 'test@g.us', 'hash', 'cfg', {'private': True}, report)
        assert rb.analysis_cache.get('same') is None
        assert ra.provider.slots is rb.provider.slots
        assert set(app.state.runtimes.registry.users()) >= {'A', 'B', 'legacy'}


def test_signed_subject_is_authoritative(settings):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    app = create_app(replace(settings, identity_mode='signed', events_public_key=public, events_issuer='test-erp'))
    def token(user):
        now = int(time.time())
        return jwt.encode(dict(sub=user, tenant_id='test', iss='test-erp', aud=settings.events_audience,
                               iat=now, exp=now+600), key, algorithm='RS256')
    with TestClient(app) as api:
        assert capture(api).status_code == 200
        assert api.get('/groups', headers={'X-User-Id': 'A'}).status_code == 401
        assert len(api.get('/groups', headers={'Authorization': 'Bearer '+token('A'), 'X-User-Id': 'B'}).json()['groups']) == 1
        assert api.get('/groups', headers={'Authorization': 'Bearer '+token('B'), 'X-User-Id': 'A'}).json()['groups'] == []
        assert api.get('/groups', headers={'Authorization': 'Bearer invalid', 'X-User-Id': 'A'}).status_code == 401


def test_unlink_keeps_history_delete_removes_only_self_and_protects_legacy(settings):
    app = create_app(settings)
    with TestClient(app) as api:
        capture(api)
        capture(api, 'B')
        runtime = app.state.runtimes.get('A')
        path = Path(runtime.settings.whatsapp_session_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('fake session')
        Path(str(path)+'.lock').touch()
        runtime.whatsapp.unlink = Mock()
        a = {'X-User-Id': 'A'}
        assert api.post('/whatsapp/unlink', headers=a).status_code == 200
        runtime.whatsapp.unlink.assert_called_once()
        assert not path.exists() and not Path(str(path)+'.lock').exists()
        assert len(api.get('/groups', headers=a).json()['groups']) == 1
        assert api.request('DELETE', '/me/data', json={}, headers=a).status_code == 400
        db_path = Path(runtime.settings.sqlite_path)
        assert db_path.exists()
        assert api.request('DELETE', '/me/data', json={'confirm': 'DELETE'}, headers=a).status_code == 200
        assert not db_path.exists()
        # A concurrent request holding an old runtime must not recreate the deleted DB.
        with pytest.raises(Exception):
            runtime.groups.list()
        assert not db_path.exists()
        assert 'A' not in app.state.runtimes.registry.users()
        assert len(api.get('/groups', headers={'X-User-Id': 'B'}).json()['groups']) == 1
        assert api.get('/groups', headers=a).json()['groups'] == []
        assert api.request('DELETE', '/me/data', json={'confirm': 'DELETE'}, headers={'X-User-Id': 'legacy'}).status_code == 409


def test_ingestion_requires_secret_and_explicit_owner_without_legacy(settings):
    with TestClient(create_app(replace(settings, legacy_owner_id=''))) as api:
        assert api.post('/internal/whatsapp/messages', json=message(), headers={'X-Ingest-Secret': 'internal-secret'}).status_code == 400
        assert api.post('/internal/whatsapp/messages', json=message(), headers={'X-User-Id': 'A'}).status_code == 401


def test_first_time_user_does_not_start_qr_and_registry_reconnects_sessions(settings, monkeypatch):
    from app.core.erp.whatsapp.client import WhatsAppClient
    from app.core.erp.runtimes import Runtimes
    reconnect = Mock()
    monkeypatch.setattr(WhatsAppClient, 'reconnect', reconnect)
    settings = replace(settings, whatsapp_autostart=True, legacy_owner_id='')
    runtimes = Runtimes(settings)
    a = runtimes.get('A')
    assert not reconnect.called
    path = Path(a.settings.whatsapp_session_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    runtimes.close()
    restarted = Runtimes(settings)
    restarted.start()
    assert reconnect.call_count == 1
    assert restarted.get('A').settings.owner_user_id == 'A'
    restarted.close()


def test_user_streams_ignore_other_users_and_tenant_business_events(redis_case, monkeypatch):
    settings, redis, _, _ = redis_case
    monkeypatch.setattr(routes, 'HEARTBEAT_SECONDS', .05)
    a = TenantEventBus(settings.events_redis_url, events_scope(settings.events_tenant_id, 'A'))
    b = TenantEventBus(settings.events_redis_url, events_scope(settings.events_tenant_id, 'B'))
    tenant = TenantEventBus(settings.events_redis_url, settings.events_tenant_id)
    async def run():
        async def stream(user):
            ticket = await routes.create_ticket(routes.TicketRequest(), fake_request(settings),
                {'tenant_id': settings.events_tenant_id, 'user_id': user, 'exp': int(time.time())+600})
            return await routes.events(fake_request(settings), ticket['ticket'], None)
        sa, sb = await stream('A'), await stream('B')
        await anext(sa.body_iterator)
        await anext(sb.body_iterator)
        a.emit({'type': 'message', 'group_id': 'private-A', 'last_message_id': 1, 'count': 1})
        # A non-debounced state wakes A; its committed message is included from user history.
        a.emit({'type': 'connection', 'status': {'state': 'ready', 'qrImage': 'A-qr'}})
        tenant.emit({'type': 'connection', 'status': {'state': 'ready', 'qrImage': 'SECRET-tenant'}})
        event = await asyncio.wait_for(anext(sa.body_iterator), 2)
        assert 'private-A' in event and 'A-qr' in event and 'SECRET-tenant' not in event
        assert await asyncio.wait_for(anext(sb.body_iterator), 2) == ': ping\n\n'
        await sa.body_iterator.aclose()
        await sb.body_iterator.aclose()
    try:
        asyncio.run(run())
        assert a.channel != b.channel and redis.xlen(b.history) == 0
    finally:
        a.close()
        b.close()
        tenant.close()


def test_two_users_receive_different_qrs_without_starting_real_phones(settings):
    from app.core.erp.whatsapp.native import NativeWhatsApp
    app = create_app(settings)
    with TestClient(app) as api:
        a, b = app.state.runtimes.get('A'), app.state.runtimes.get('B')
        a.whatsapp.close()
        b.whatsapp.close()
        a.whatsapp, b.whatsapp = NativeWhatsApp(a), NativeWhatsApp(b)
        a.whatsapp.qr(None, b'user-A-private-pairing')
        b.whatsapp.qr(None, b'user-B-private-pairing')
        qa = api.get('/whatsapp/status', headers={'X-User-Id': 'A'}).json()['qrImage']
        qb = api.get('/whatsapp/status', headers={'X-User-Id': 'B'}).json()['qrImage']
        assert qa and qb and qa != qb
        assert a.whatsapp.path != b.whatsapp.path


def test_native_worker_receives_private_settings_and_logs_out(settings, monkeypatch):
    from app.core.erp import runtime as module
    from app.core.erp.whatsapp import native, worker
    from queue import Queue
    import threading
    from types import SimpleNamespace
    scoped = for_user(settings, 'A')
    stop = threading.Event()
    logout = Mock()
    created = []
    r = SimpleNamespace(settings=scoped, close=Mock())
    def make_runtime(value):
        assert value == scoped
        return r
    class Transport:
        def __init__(self, runtime, publish):
            assert runtime.settings.db_schema == scoped.db_schema
            assert runtime.settings.events_scope == events_scope('test', 'A')
            assert runtime.settings.whatsapp_session_path == scoped.whatsapp_session_path
            self.client = SimpleNamespace(logout=logout)
            created.append(self)
        def _run(self):
            assert stop.wait(2)
        def close(self):
            stop.set()
    monkeypatch.setattr(module, 'Runtime', make_runtime)
    monkeypatch.setattr(native, 'NativeWhatsApp', Transport)
    commands, replies = Queue(), Queue()
    commands.put({'id': 'logout-A', 'method': 'logout', 'body': {}})
    worker.run_native(scoped, Queue(), commands, replies, stop)
    assert replies.get(timeout=2) == {'id': 'logout-A', 'value': {'ok': True}}
    logout.assert_called_once()
    r.close.assert_called_once()
