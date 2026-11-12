"""Temporary operator-approved access. Identity comes from server grants, never browser profiles."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import time

import jwt
from fastapi import HTTPException


def access_dir():
    return Path(os.getenv('ESCALATION_EVENTS_ACCESS_DIR') or Path(__file__).resolve().parents[3] / '.events-access')


def local_config():
    path = access_dir() / 'config.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


def config_value(key, default=''):
    return local_config().get(key, default)


def fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def grants_key(tenant):
    return f'tenant:{tenant}:events:access:users'


def credential_key(tenant, digest):
    return f'tenant:{tenant}:events:access:credential:{digest}'


def invitation_key(code):
    return 'escalation:events:invitation:' + fingerprint(code)


def manual_grant(client, tenant, user):
    raw = client.hget(grants_key(tenant), user)
    return json.loads(raw) if raw else None


def validate_grant(grant, version):
    if not grant or not grant.get('active') or grant.get('version') != version:
        raise HTTPException(403, 'Live-update access has been revoked')


def sign_token(settings, grant):
    private = Path(settings.events_access_dir) / 'private.pem'
    if not settings.events_manual_enabled or not private.is_file():
        raise HTTPException(503, 'Temporary access is not enabled')
    now = int(time.time())
    token = jwt.encode({'iss': settings.events_issuer, 'aud': settings.events_audience,
                        'sub': grant['user_id'], 'name': grant['name'], 'tenant_id': settings.events_tenant_id,
                        'iat': now, 'exp': now + 900, 'auth_mode': 'manual',
                        'grant_version': grant['version'], 'scope': 'events:read'},
                       private.read_text(encoding='utf-8'), algorithm='RS256')
    return {'access_token': token, 'expires_in': 900, 'user': {'id': grant['user_id'], 'name': grant['name']}}


# Code redemption, grant/version check, and opaque ERP credential binding are one Redis transaction.
ACTIVATE = """
local raw = redis.call('GET', KEYS[1])
if not raw then return {err='Invalid or expired access code'} end
local invite = cjson.decode(raw)
if invite.tenant_id ~= ARGV[1] then return {err='Access code belongs to another tenant'} end
local grant_raw = redis.call('HGET', KEYS[2], invite.user_id)
if not grant_raw then return {err='Access is not granted'} end
local grant = cjson.decode(grant_raw)
if not grant.active or grant.version ~= invite.version then return {err='Access is revoked'} end
local owner = redis.call('GET', KEYS[3])
if owner and owner ~= invite.user_id then return {err='Credential belongs to another user'} end
redis.call('DEL', KEYS[1])
if grant.credential_hash then redis.call('DEL', ARGV[3] .. grant.credential_hash) end
grant.credential_hash = ARGV[2]
redis.call('HSET', KEYS[2], invite.user_id, cjson.encode(grant))
redis.call('SET', KEYS[3], invite.user_id)
return cjson.encode(grant)
"""


# TEMPORARY auto access (no code): create or reuse the user's grant and bind the ERP credential.
# A revoked grant is never reactivated; a credential already bound to another user is refused.
AUTO_GRANT = """
local owner = redis.call('GET', KEYS[2])
if owner and owner ~= ARGV[1] then return {err='Credential belongs to another user'} end
local grant
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if raw then
  grant = cjson.decode(raw)
  if not grant.active then return {err='Access is revoked'} end
else
  grant = {user_id=ARGV[1], name=ARGV[2], active=true, version=ARGV[5], granted_at=tonumber(ARGV[6]), auto=true}
end
if grant.credential_hash and grant.credential_hash ~= ARGV[3] then redis.call('DEL', ARGV[4] .. grant.credential_hash) end
grant.credential_hash = ARGV[3]
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(grant))
redis.call('SET', KEYS[2], ARGV[1])
return cjson.encode(grant)
"""


def grant_user(client, tenant, user, name):
    previous = manual_grant(client, tenant, user) or {}
    grant = {'user_id': user, 'name': name, 'active': True, 'version': secrets.token_hex(16),
             'granted_at': int(time.time())}
    code = secrets.token_urlsafe(24)
    with client.pipeline(transaction=True) as pipe:
        if previous.get('credential_hash'):
            pipe.delete(credential_key(tenant, previous['credential_hash']))
        pipe.hset(grants_key(tenant), user, json.dumps(grant))
        pipe.set(invitation_key(code), json.dumps({'tenant_id': tenant, 'user_id': user,
                                                  'version': grant['version']}), ex=1800)
        pipe.execute()
    return code, grant


def revoke_user(client, tenant, user):
    grant = manual_grant(client, tenant, user)
    if grant is None:
        raise ValueError('User does not have a grant')
    grant.update(active=False, version=secrets.token_hex(16), revoked_at=int(time.time()))
    with client.pipeline(transaction=True) as pipe:
        if grant.get('credential_hash'):
            pipe.delete(credential_key(tenant, grant['credential_hash']))
        pipe.hset(grants_key(tenant), user, json.dumps(grant))
        pipe.execute()
    from .tenant_bus import TenantEventBus
    channel = TenantEventBus('', tenant).channel
    # Wake existing streams immediately; normal heartbeat checks are an additional safeguard.
    client.publish(channel, json.dumps({'type': 'access_revoked', 'user_id': user}))
