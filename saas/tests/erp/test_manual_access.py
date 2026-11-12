"""Temporary access never trusts a browser-supplied user id or role."""
import asyncio
from dataclasses import replace
import json
import time

import jwt
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import build_app
from app.core.events import erp_routes as routes
from app.core.events.manual_access import grant_user, revoke_user, manual_grant, credential_key, fingerprint
from .test_realtime import redis_case, fake_request


def setup_manual(settings, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    (tmp_path / 'private.pem').write_bytes(private)
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return replace(settings, events_public_key=public, events_manual_enabled=True,
                   events_access_dir=str(tmp_path))


def test_approved_code_binds_opaque_token_and_ignores_spoofed_profile(redis_case, tmp_path):
    settings, redis, bus, _ = redis_case
    settings = setup_manual(settings, tmp_path)
    code, _ = grant_user(redis, settings.events_tenant_id, '1', 'ANKIT JAIN')
    app = build_app(settings, service_token='private')
    with TestClient(app) as api:
        headers = {'X-Escalation-Service-Token': 'private', 'Authorization': 'Bearer opaque-erp-session',
                   'X-User-Id': '999', 'X-User-Name': 'Forged', 'X-Tenant-Id': 'forged'}
        assert api.post('/api/escalation/events/access/token', json={}, headers=headers).status_code == 403
        response = api.post('/api/escalation/events/access/token', json={'access_code': code,
                             'user_id': '999', 'role': 'owner', 'tenant_id': 'wrong'}, headers=headers)
        assert response.status_code == 200
        token = response.json()['access_token']
        claims = jwt.decode(token, settings.events_public_key, algorithms=['RS256'],
                            issuer=settings.events_issuer, audience=settings.events_audience)
        assert claims['sub'] == '1' and claims['name'] == 'ANKIT JAIN'
        assert claims['tenant_id'] == settings.events_tenant_id and claims['scope'] == 'events:read'
        assert claims['exp'] - claims['iat'] == 900
        assert 'opaque-erp-session' not in json.dumps(manual_grant(redis, settings.events_tenant_id, '1'))
        assert api.post('/api/escalation/events/access/token', json={'access_code': code}, headers=headers).status_code == 403
        renewed = api.post('/api/escalation/events/access/token', json={}, headers=headers)
        assert renewed.status_code == 200
        other = {**headers, 'Authorization': 'Bearer another-session'}
        assert api.post('/api/escalation/events/access/token', json={}, headers=other).status_code == 403
        signed = {**headers, 'Authorization': 'Bearer ' + token}
        assert api.post('/api/escalation/events/ticket', json={}, headers=signed).status_code == 200
        revoke_user(redis, settings.events_tenant_id, '1')
        assert api.post('/api/escalation/events/ticket', json={}, headers=signed).status_code == 403
        assert api.post('/api/escalation/events/access/token', json={}, headers=headers).status_code == 403


def test_revocation_ends_existing_manual_stream(redis_case, tmp_path):
    settings, redis, bus, _ = redis_case
    settings = setup_manual(settings, tmp_path)
    _, grant = grant_user(redis, settings.events_tenant_id, '1', 'ANKIT JAIN')
    async def run():
        identity = {'tenant_id': settings.events_tenant_id, 'user_id': '1', 'exp': int(time.time()) + 900,
                    'manual': True, 'version': grant['version']}
        ticket = await routes.create_ticket(routes.TicketRequest(), fake_request(settings), identity)
        stream = await routes.events(fake_request(settings), ticket['ticket'], None)
        await anext(stream.body_iterator)
        revoke_user(redis, settings.events_tenant_id, '1')
        event = await asyncio.wait_for(anext(stream.body_iterator), 2)
        assert 'event: access_revoked' in event
        await stream.body_iterator.aclose()
    asyncio.run(run())


def test_regrant_invalidates_old_code_and_other_tenant_cannot_redeem(redis_case, tmp_path):
    settings, redis, bus, _ = redis_case
    settings = setup_manual(settings, tmp_path)
    old, _ = grant_user(redis, settings.events_tenant_id, '1', 'Name')
    newer, _ = grant_user(redis, settings.events_tenant_id, '1', 'Name')
    with TestClient(build_app(settings, service_token='private')) as api:
        headers = {'X-Escalation-Service-Token': 'private', 'Authorization': 'Bearer session'}
        assert api.post('/api/escalation/events/access/token', json={'access_code': old}, headers=headers).status_code == 403
    other = replace(settings, events_tenant_id=settings.events_tenant_id + '-other')
    with TestClient(build_app(other, service_token='private')) as api:
        assert api.post('/api/escalation/events/access/token', json={'access_code': newer}, headers=headers).status_code == 403
    assert not redis.get(credential_key(settings.events_tenant_id, fingerprint('session')))


def test_auto_grant_issues_access_without_code_for_header_user(redis_case, tmp_path):
    settings, redis, bus, _ = redis_case
    settings = replace(setup_manual(settings, tmp_path), events_auto_grant=True, identity_mode='header')
    url = '/api/escalation/events/access/token'
    base = {'X-Escalation-Service-Token': 'private', 'Authorization': 'Bearer erp-session-a'}
    with TestClient(build_app(settings, service_token='private')) as api:
        # No ERP user header: still needs a code.
        assert api.post(url, json={}, headers=base).status_code == 403
        user1 = {**base, 'X-User-Id': '1', 'X-User-Name': 'ANKIT JAIN'}
        response = api.post(url, json={}, headers=user1)
        assert response.status_code == 200, response.text
        claims = jwt.decode(response.json()['access_token'], settings.events_public_key, algorithms=['RS256'],
                            issuer=settings.events_issuer, audience=settings.events_audience)
        assert claims['sub'] == '1' and claims['name'] == 'ANKIT JAIN' and claims['auth_mode'] == 'manual'
        signed = {**base, 'Authorization': 'Bearer ' + response.json()['access_token']}
        assert api.post('/api/escalation/events/ticket', json={}, headers=signed).status_code == 200
        version = manual_grant(redis, settings.events_tenant_id, '1')['version']
        # Repeat exchanges and a new ERP session reuse the same grant version (existing JWTs stay valid).
        assert api.post(url, json={}, headers=user1).status_code == 200
        user1_new_session = {**user1, 'Authorization': 'Bearer erp-session-b'}
        assert api.post(url, json={}, headers=user1_new_session).status_code == 200
        assert manual_grant(redis, settings.events_tenant_id, '1')['version'] == version
        assert not redis.get(credential_key(settings.events_tenant_id, fingerprint('erp-session-a')))
        # A session bound to user 1 stays user 1, whatever X-User-Id is sent later.
        forged = api.post(url, json={}, headers={**user1_new_session, 'X-User-Id': '2'})
        assert jwt.decode(forged.json()['access_token'], options={'verify_signature': False})['sub'] == '1'
        assert manual_grant(redis, settings.events_tenant_id, '2') is None
        # Revocation still wins over auto access.
        revoke_user(redis, settings.events_tenant_id, '1')
        assert api.post(url, json={}, headers=user1_new_session).status_code == 403
        assert api.post('/api/escalation/events/ticket', json={}, headers=signed).status_code == 403


def test_auto_grant_is_off_by_default_and_in_signed_mode(redis_case, tmp_path):
    settings, redis, bus, _ = redis_case
    settings = setup_manual(settings, tmp_path)
    headers = {'X-Escalation-Service-Token': 'private', 'Authorization': 'Bearer erp', 'X-User-Id': '1'}
    for case in (settings, replace(settings, events_auto_grant=True, identity_mode='signed')):
        with TestClient(build_app(case, service_token='private')) as api:
            assert api.post('/api/escalation/events/access/token', json={}, headers=headers).status_code == 403
    assert manual_grant(redis, settings.events_tenant_id, '1') is None
