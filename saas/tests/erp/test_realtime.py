"""Opt-in real Redis tests, plus database/delta regressions that always run.

ESCALATION_SSE_TEST_REDIS_URL must point to disposable Redis (tests use isolated tenant keys).
"""
import asyncio
from dataclasses import replace
import json
import os
import time
import subprocess
import sys
import socket
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import build_app
from app.core.erp.settings import Settings
from app.core.events.tenant_bus import TenantEventBus, summarize, user_key
from app.core.events import erp_routes as routes
from app.core.events import tenant_bus
from app.core.erp.users import events_scope
from .escalation_analyst.test_core import client, ingest, message

REDIS_URL = os.getenv('ESCALATION_SSE_TEST_REDIS_URL')
real_redis = pytest.mark.skipif(not REDIS_URL, reason='needs disposable ESCALATION_SSE_TEST_REDIS_URL')


def test_delta_pages_every_new_id_including_out_of_order_history(client):
    for index in range(7):
        ingest(client, {**message(), 'wa_id': f'key-{index}', 'timestamp': int(time.time()) - index * 1000})
    before = client.get('/groups/test@g.us/messages', params={'limit': 2}).json()
    assert before['summary']['total'] == 7
    assert before['messages'][0]['wa_id'] == 'key-0'  # original newest-first ordering unchanged
    cursor, seen = 0, []
    while True:
        page = client.get('/groups/test@g.us/messages', params={'after': cursor, 'limit': 2}).json()
        seen.extend(row['id'] for row in page['messages'])
        cursor = page['next_after']
        if not page['hasMore']:
            break
    assert len(seen) == len(set(seen)) == 7
    assert seen == sorted(seen)
    assert client.get('/groups/test@g.us/messages', params={'after': cursor}).json()['messages'] == []
    ingest(client, {**message(), 'wa_id': 'late-history', 'timestamp': 1})
    later = client.get('/groups/test@g.us/messages', params={'after': cursor}).json()
    assert [row['wa_id'] for row in later['messages']] == ['late-history']
    assert client.get('/groups/missing/messages', params={'after': 0}).status_code == 404


def test_duplicate_or_paused_messages_do_not_emit_and_commit_precedes_publish(client):
    runtime = client.app.state.runtime
    emitted = []
    def notify(group, row_id, timestamp):
        assert runtime.db.read('SELECT id FROM messages WHERE id=?', (row_id,))
        emitted.append((group, row_id))
    runtime.db.events.message = notify
    assert ingest(client).json()['inserted']
    assert not ingest(client).json()['inserted']
    runtime.groups.status('test@g.us', False)
    assert not ingest(client, {**message(), 'wa_id': 'paused'}).json()['inserted']
    assert len(emitted) == 1


def test_burst_summary_preserves_each_groups_count_and_highest_cursor():
    result = summarize([{'type': 'message', 'group_id': 'g', 'last_message_id': n, 'count': 1} for n in (1, 2, 3)])
    assert len(result) == 1
    assert result[0]['count'] == 3 and result[0]['last_message_id'] == 3


@pytest.fixture
def redis_case(tmp_path):
    if not REDIS_URL:
        pytest.skip('needs disposable ESCALATION_SSE_TEST_REDIS_URL')
    from redis import Redis
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key().public_bytes(serialization.Encoding.PEM,
                                             serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    tenant = 'test-' + uuid4().hex
    settings = replace(Settings(), database_url='', sqlite_path=str(tmp_path/'test.db'),
                       whatsapp_autostart=False, scheduler_enabled=False, events_redis_url=REDIS_URL,
                       events_tenant_id=tenant, events_public_key=public, events_issuer='test-erp')
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    bus = TenantEventBus(REDIS_URL, events_scope(tenant, "user-1"))
    def token(other_tenant=None):
        return jwt.encode({'iss': 'test-erp', 'aud': settings.events_audience, 'sub': 'user-1',
                           'tenant_id': other_tenant or tenant, 'iat': int(time.time()),
                           'exp': int(time.time()) + 600}, private, algorithm='RS256')
    yield settings, client, bus, token
    keys = list(client.scan_iter(match=f'tenant:{tenant}*'))
    if keys:
        client.delete(*keys)
    bus.close()
    client.close()


def fake_request(settings):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)),
                           is_disconnected=AsyncMock(return_value=False))


async def ticket_for(settings, tenant=None, cursor=None, user='user-1'):
    return await routes.create_ticket(routes.TicketRequest(last_event_id=cursor), fake_request(settings),
                                      {'tenant_id': tenant or settings.events_tenant_id,
                                       'user_id': user, 'exp': int(time.time()) + 600})


def test_ticket_auth_is_signed_tenant_scoped_single_use_and_expires(redis_case):
    settings, redis, bus, token = redis_case
    app = build_app(settings, service_token='private')
    with TestClient(app) as api:
        headers = {'X-Escalation-Service-Token': 'private', 'X-User-Id': 'forged'}
        assert api.post('/api/escalation/events/ticket', json={}, headers=headers).status_code == 401
        headers['Authorization'] = 'Bearer ' + token('another-tenant')
        assert api.post('/api/escalation/events/ticket', json={}, headers=headers).status_code == 403
        headers['Authorization'] = 'Bearer ' + token()
        response = api.post('/api/escalation/events/ticket', json={}, headers=headers)
        assert response.status_code == 200
        ticket = response.json()['ticket']
        assert 0 < redis.ttl(routes.ticket_key(ticket)) <= 60
        redis.expire(routes.ticket_key(ticket), 0)
        # GET relies on its single-use ticket, not spoofed identity/service headers.
        assert api.get('/api/escalation/events', params={'ticket': ticket}).status_code == 401

    async def run():
        issued = await ticket_for(settings)
        request = fake_request(settings)
        response = await routes.events(request, issued['ticket'], None)
        await anext(response.body_iterator)
        with pytest.raises(HTTPException) as reused:
            await routes.events(request, issued['ticket'], None)
        assert reused.value.status_code == 401
        await response.body_iterator.aclose()
    asyncio.run(run())


def test_stream_batches_tenant_messages_replays_disconnects_and_never_reads_db(redis_case, monkeypatch):
    settings, redis, bus, _ = redis_case
    monkeypatch.setattr(tenant_bus, 'MESSAGE_DEBOUNCE_SECONDS', 0.02)
    monkeypatch.setattr(routes, 'HEARTBEAT_SECONDS', 0.1)
    other = TenantEventBus(REDIS_URL, settings.events_tenant_id + '-other')
    async def run():
        request = fake_request(settings)  # deliberately NO database object available to the route
        issued = await ticket_for(settings)
        response = await routes.events(request, issued['ticket'], None)
        initial = await anext(response.body_iterator)
        assert 'connected' in initial
        other.emit({'type': 'message', 'group_id': 'private-other', 'last_message_id': 99, 'count': 1})
        for row_id in (1, 2, 3):
            bus.message('g', row_id)
        event = await asyncio.wait_for(anext(response.body_iterator), 2)
        assert 'private-other' not in event
        assert '"count":3' in event and '"last_message_id":3' in event
        cursor = event.splitlines()[0][4:]
        heartbeat = await asyncio.wait_for(anext(response.body_iterator), 2)
        assert heartbeat == ': ping\n\n'
        request.is_disconnected.return_value = True
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)
        assert redis.zcard(user_key(settings.events_tenant_id, 'user-1')) == 0
        assert redis.pubsub_numsub(bus.channel)[0][1] == 0
        bus.message('g', 4)
        bus.message('g', 5)
        replay_ticket = await ticket_for(settings, cursor=cursor)
        resumed = await routes.events(fake_request(settings), replay_ticket['ticket'], None)
        replay = await anext(resumed.body_iterator)
        assert '"last_message_id":5' in replay and '"count":2' in replay
        newer_cursor = replay.splitlines()[0][4:]
        await resumed.body_iterator.aclose()
        bus.message('g', 6)
        ticket = await ticket_for(settings, cursor=cursor)
        header_resume = await routes.events(fake_request(settings), ticket['ticket'], newer_cursor)
        header_replay = await anext(header_resume.body_iterator)
        assert '"last_message_id":6' in header_replay and '"count":1' in header_replay
        await header_resume.body_iterator.aclose()
    try:
        asyncio.run(run())
    finally:
        keys = list(redis.scan_iter(match=other.channel + '*'))
        if keys:
            redis.delete(*keys)
        other.close()


def test_connection_limit_and_trimmed_history_resync(redis_case):
    settings, redis, bus, _ = redis_case
    async def run():
        opened = []
        try:
            for _ in range(4):
                ticket = await ticket_for(settings)
                response = await routes.events(fake_request(settings), ticket['ticket'], None)
                await anext(response.body_iterator)
                opened.append(response)
            ticket = await ticket_for(settings)
            with pytest.raises(HTTPException) as limited:
                await routes.events(fake_request(settings), ticket['ticket'], None)
            assert limited.value.status_code == 429
        finally:
            for response in opened:
                await response.body_iterator.aclose()
        first = bus.message('g', 1)
        bus.message('g', 2)
        redis.xtrim(bus.history, maxlen=1, approximate=False)
        ticket = await ticket_for(settings, cursor=first)
        response = await routes.events(fake_request(settings), ticket['ticket'], None)
        assert '"reset":true' in await anext(response.body_iterator)
        await response.body_iterator.aclose()
    asyncio.run(run())


def test_separate_producers_debounce_one_tenant_group_in_redis(redis_case):
    settings, redis, bus, _ = redis_case
    subscriber = redis.pubsub()
    subscriber.subscribe(bus.channel)
    subscriber.get_message(timeout=1)  # subscription acknowledgement
    code = """
import sys
from app.core.events.tenant_bus import TenantEventBus
bus = TenantEventBus(sys.argv[1], sys.argv[2])
for index in range(1, 4):
    bus.message('shared-group', index)
bus.close()
"""
    try:
        subprocess.run([sys.executable, '-c', code, REDIS_URL, bus.tenant_id], check=True, timeout=10)
        event = subscriber.get_message(timeout=2)
        payload = json.loads(event['data'])['data']
        assert payload['group_id'] == 'shared-group' and payload['count'] == 3
        assert payload['last_message_id'] == 3
        assert subscriber.get_message(timeout=0.1) is None
        assert redis.xlen(bus.history) == 3  # raw history survives even though pub/sub was coalesced
    finally:
        subscriber.close()


def test_state_event_overtaking_debounced_message_does_not_skip_it(redis_case):
    settings, redis, bus, _ = redis_case
    async def run():
        ticket = await ticket_for(settings)
        response = await routes.events(fake_request(settings), ticket['ticket'], None)
        await anext(response.body_iterator)
        bus.message('g', 42)  # raw stream record exists, notification is deliberately delayed
        bus.emit({'type': 'connection', 'status': {'state': 'ready'}})
        event = await asyncio.wait_for(anext(response.body_iterator), 2)
        assert '"last_message_id":42' in event and '"connection"' in event
        await response.body_iterator.aclose()
    asyncio.run(run())


def test_state_deduplication_is_shared_across_producer_instances(redis_case):
    settings, redis, bus, _ = redis_case
    other = TenantEventBus(REDIS_URL, bus.tenant_id)
    try:
        event = {'type': 'connection', 'status': {'state': 'ready'}}
        assert bus.emit(event)
        count = redis.xlen(bus.history)
        assert not other.emit(event)
        assert redis.xlen(bus.history) == count
        assert other.emit({'type': 'connection', 'status': {'state': 'disconnected'}})
    finally:
        other.close()


def test_real_http_idle_stream_heartbeats_and_immediate_disconnect_cleanup(redis_case, monkeypatch):
    import httpx
    import uvicorn

    settings, redis, bus, token = redis_case
    monkeypatch.setattr(routes, 'HEARTBEAT_SECONDS', 0.05)
    app = build_app(settings, service_token='private')
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    sock.listen(16)
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    seen = []
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        with httpx.Client(base_url=f'http://127.0.0.1:{sock.getsockname()[1]}', trust_env=False,
                          event_hooks={'request': [lambda request: seen.append(request.url.path)]}) as api:
            ticket = api.post('/api/escalation/events/ticket', json={}, headers={
                'X-Escalation-Service-Token': 'private', 'Authorization': 'Bearer ' + token()}).json()['ticket']
            with api.stream('GET', '/api/escalation/events', params={'ticket': ticket}, timeout=2) as stream:
                assert stream.status_code == 200
                assert stream.headers['cache-control'] == 'no-cache'
                assert stream.headers['x-accel-buffering'] == 'no'
                heartbeats = 0
                lines = stream.iter_lines()
                for line in lines:
                    if line == ': ping':
                        heartbeats += 1
                    if heartbeats == 2:
                        break
                assert redis.zcard(user_key(settings.events_tenant_id, 'user-1')) == 1
            deadline = time.monotonic() + 2
            while redis.zcard(user_key(settings.events_tenant_id, 'user-1')) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert redis.zcard(user_key(settings.events_tenant_id, 'user-1')) == 0
            assert redis.pubsub_numsub(bus.channel)[0][1] == 0
            assert seen == ['/api/escalation/events/ticket', '/api/escalation/events']
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
