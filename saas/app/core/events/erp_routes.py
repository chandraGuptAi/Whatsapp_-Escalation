"""Ticket-authenticated ERP SSE. This module never opens a business database connection."""
from __future__ import annotations

import anyio
from contextlib import suppress
import hashlib
import json
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from .identity import verify_identity
from app.core.erp.users import events_scope

from .tenant_bus import TenantEventBus, CURSOR, HISTORY_LIMIT, cursor_key, summarize, user_key
from .manual_access import (ACTIVATE, AUTO_GRANT, credential_key, fingerprint, grants_key, invitation_key,
                            sign_token, validate_grant)

router = APIRouter(tags=["Escalation realtime"])
TICKET_SECONDS = 60
HEARTBEAT_SECONDS = 20
LEASE_SECONDS = 60
MAX_CONNECTIONS = 4

ACQUIRE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4])
redis.call('EXPIRE', KEYS[1], 120)
return 1
"""
RENEW = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if not redis.call('ZSCORE', KEYS[1], ARGV[3]) and redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[4]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
redis.call('EXPIRE', KEYS[1], 120)
return 1
"""


class TicketRequest(BaseModel):
    last_event_id: str | None = Field(default=None, pattern=r"^\d{1,20}-\d{1,20}$")


class AccessRequest(BaseModel):
    access_code: str | None = Field(default=None, min_length=20, max_length=128)


async def auto_grant(client, settings, digest, user_id, user_name):
    """TEMPORARY: grant live updates to the ERP header user without a one-time code."""
    from redis.exceptions import ResponseError
    user_id = (user_id or '').strip()
    if not user_id or len(user_id) > 100:
        return None
    try:
        raw = await client.eval(AUTO_GRANT, 2, grants_key(settings.events_tenant_id),
                                credential_key(settings.events_tenant_id, digest),
                                user_id, (user_name or '').strip()[:100] or user_id, digest,
                                credential_key(settings.events_tenant_id, ''), secrets.token_hex(16),
                                int(time.time()))
    except ResponseError:
        return None
    return json.loads(raw)


@router.post('/events/access/token')
async def access_token(body: AccessRequest, request: Request, authorization: str = Header(default=''),
                       x_user_id: str | None = Header(default=None),
                       x_user_name: str | None = Header(default=None)):
    settings = request.app.state.settings
    if not settings.events_manual_enabled:
        raise HTTPException(404, 'Temporary access is not enabled')
    scheme, _, credential = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not credential or len(credential) > 8192:
        raise HTTPException(401, 'Your ERP session token is required')
    client = await redis_client(request)
    digest = fingerprint(credential)
    try:
        if body.access_code:
            from redis.exceptions import ResponseError
            try:
                raw = await client.eval(ACTIVATE, 3, invitation_key(body.access_code),
                                        grants_key(settings.events_tenant_id),
                                        credential_key(settings.events_tenant_id, digest),
                                        settings.events_tenant_id, digest,
                                        credential_key(settings.events_tenant_id, ''))
            except ResponseError:
                raise HTTPException(403, 'Access code is invalid, expired, or revoked') from None
            grant = json.loads(raw)
        else:
            user_id = await client.get(credential_key(settings.events_tenant_id, digest))
            raw = await client.hget(grants_key(settings.events_tenant_id), user_id) if user_id else None
            grant = json.loads(raw) if raw else None
            if not grant or not grant.get('active') or grant.get('credential_hash') != digest:
                grant = None
                if settings.events_auto_grant and settings.identity_mode == 'header':
                    grant = await auto_grant(client, settings, digest, x_user_id, x_user_name)
                if not grant:
                    raise HTTPException(403, 'Live updates need a backend-issued access code')
        return JSONResponse(sign_token(settings, grant), headers={'Cache-Control': 'no-store'})
    finally:
        await client.aclose()


def event_identity(request: Request, authorization: str = Header(default="")):
    return verify_identity(request.app.state.settings, authorization)


def ticket_key(ticket):
    return 'escalation:events:ticket:' + hashlib.sha256(ticket.encode()).hexdigest()


async def redis_client(request):
    url = request.app.state.settings.events_redis_url
    if not url:
        raise HTTPException(503, "Realtime Redis is not configured")
    from redis.asyncio import Redis
    return Redis.from_url(url, decode_responses=True, socket_connect_timeout=2)


@router.post('/events/ticket')
async def create_ticket(body: TicketRequest, request: Request, identity=Depends(event_identity)):
    client = await redis_client(request)
    try:
        ticket = secrets.token_urlsafe(32)
        await client.set(ticket_key(ticket), json.dumps({**identity, 'cursor': body.last_event_id}),
                         ex=TICKET_SECONDS, nx=True)
        return {"ticket": ticket, "expires_in": TICKET_SECONDS}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Realtime Redis is unavailable") from None
    finally:
        await client.aclose()


def frame(event_id, payload):
    return f"id: {event_id}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def replay(client, bus, cursor):
    tail = await client.xrevrange(bus.history, count=1)
    latest = tail[0][0] if tail else '0-0'
    first = await client.xrange(bus.history, count=1)
    reset = bool(cursor and (cursor_key(cursor) > cursor_key(latest) or
                            (first and cursor_key(cursor) < cursor_key(first[0][0]))))
    if cursor and not reset:
        rows = await client.xrange(bus.history, min='(' + cursor, max=latest, count=HISTORY_LIMIT)
        events = summarize([json.loads(fields['data']) for _, fields in rows])
    else:
        events = [json.loads(value) for value in (await client.hgetall(bus.snapshot)).values()]
    return latest, {"type": "summary", "events": events, "reset": reset, "connected": True}


async def release(client, pubsub, channel, key, slot):
    # StreamingResponse cancels its task group on disconnect. Shield this cleanup from
    # level cancellation, otherwise the first await could leave both the lease and socket open.
    with anyio.CancelScope(shield=True):
        if pubsub is not None:
            with suppress(Exception):
                await pubsub.unsubscribe()
            with suppress(Exception):
                await pubsub.aclose()
        if key:
            with suppress(Exception):
                await client.zrem(key, slot)
        with suppress(Exception):
            await client.aclose()


@router.get('/events')
async def events(request: Request, ticket: str = Query(min_length=20, max_length=200),
                 last_event_id: str | None = Header(default=None, alias='Last-Event-ID')):
    client = await redis_client(request)
    slot = secrets.token_hex(16)
    key = None
    pubsub = None
    bus = None
    try:
        raw = await client.getdel(ticket_key(ticket))  # atomic single use, even across API processes
        if raw is None:
            raise HTTPException(401, "Realtime ticket is expired or already used")
        identity = json.loads(raw)
        if identity['tenant_id'] != request.app.state.settings.events_tenant_id:
            raise HTTPException(403, "Ticket does not belong to this deployment")
        if identity['exp'] <= time.time():
            raise HTTPException(401, "Realtime session expired")
        if identity.get('manual'):
            grant = await client.hget(grants_key(identity['tenant_id']), identity['user_id'])
            validate_grant(json.loads(grant) if grant else None, identity['version'])
        key = user_key(identity['tenant_id'], identity['user_id'])
        now = time.time()
        if not await client.eval(ACQUIRE, 1, key, now, now + LEASE_SECONDS, MAX_CONNECTIONS, slot):
            raise HTTPException(429, "Maximum realtime connections reached")
        cursor = last_event_id or identity.get('cursor')
        if cursor and not CURSOR.fullmatch(cursor):
            raise HTTPException(400, "Invalid event cursor")
        bus = TenantEventBus('', events_scope(identity['tenant_id'], identity['user_id']))
        pubsub = client.pubsub()
        # Subscribe BEFORE reading history so writes concurrent with replay are not lost.
        await pubsub.subscribe(bus.channel, TenantEventBus('', identity['tenant_id']).channel)
        current, summary = await replay(client, bus, cursor)
    except BaseException:
        await release(client, pubsub, bus.channel if bus else None, key, slot)
        raise

    async def stream():
        nonlocal current
        read_cursor = current
        next_ping = time.monotonic() + HEARTBEAT_SECONDS
        pending, pending_id, deadline = [], None, None
        try:
            yield frame(current, summary)
            while True:
                if identity['exp'] <= time.time():
                    yield 'event: auth_expired\ndata: {}\n\n'
                    return
                if await request.is_disconnected():
                    return
                now = time.monotonic()
                timeout = max(0.01, min(next_ping, deadline or next_ping) - now)
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout)
                if message is not None:
                    envelope = json.loads(message['data'])
                    if envelope.get('type') == 'access_revoked':
                        if identity.get('manual') and envelope.get('user_id') == identity['user_id']:
                            yield 'event: access_revoked\ndata: {}\n\n'
                            return
                        continue
                    if message['channel'] != bus.channel:
                        continue
                    if cursor_key(envelope['id']) > cursor_key(read_cursor):
                        first = await client.xrange(bus.history, count=1)
                        if first and read_cursor != '0-0' and cursor_key(read_cursor) < cursor_key(first[0][0]):
                            current, reset = await replay(client, bus, read_cursor)
                            reset['connected'] = False
                            yield frame(current, reset)
                            read_cursor = current
                            pending, pending_id, deadline = [], None, None
                            continue
                        # A state event may overtake a delayed message batch. Read committed Redis
                        # history on this notification, so advancing a cursor never skips that batch.
                        rows = await client.xrange(bus.history, min='(' + read_cursor, max=envelope['id'], count=HISTORY_LIMIT)
                        pending.extend(json.loads(fields['data']) for _, fields in rows)
                        read_cursor = envelope['id']
                        pending_id = read_cursor
                        if deadline is None:
                            # Message producers already debounce in Redis; a small connection-local
                            # window combines simultaneous group batches under one replay cursor.
                            deadline = time.monotonic() + (0.01 if envelope['data']['type'] == 'message' else 0)
                now = time.monotonic()
                if pending and (now >= deadline or len(pending) >= 512):
                    merged = summarize(pending)
                    current = pending_id
                    yield frame(current, merged[0] if len(merged) == 1 else {"type": "summary", "events": merged})
                    pending, pending_id, deadline = [], None, None
                if now >= next_ping:
                    if identity.get('manual'):
                        raw = await client.hget(grants_key(identity['tenant_id']), identity['user_id'])
                        try:
                            validate_grant(json.loads(raw) if raw else None, identity['version'])
                        except HTTPException:
                            yield 'event: access_revoked\ndata: {}\n\n'
                            return
                    wall_time = time.time()
                    if not await client.eval(RENEW, 1, key, wall_time, wall_time + LEASE_SECONDS, slot, MAX_CONNECTIONS):
                        return
                    yield ': ping\n\n'
                    next_ping = now + HEARTBEAT_SECONDS
        finally:
            await release(client, pubsub, bus.channel, key, slot)

    return StreamingResponse(stream(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
