"""Cross-process tenant events. Redis Streams provides replay; pub/sub provides wakeups.

No message body is stored here, and there is no database reader or in-memory event bus.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import threading

logger = logging.getLogger(__name__)
CURSOR = re.compile(r"^\d{1,20}-\d{1,20}$")
HISTORY_LIMIT = 2000
MESSAGE_DEBOUNCE_SECONDS = 1.2

# Append, maintain last-known states and publish atomically. Identical state changes are suppressed
# across ALL API/native worker processes, not merely within one process.
PUBLISH = """
if ARGV[2] ~= '' and redis.call('HGET', KEYS[3], ARGV[2]) == ARGV[1] then return false end
local id = redis.call('XADD', KEYS[2], 'MAXLEN', '=', ARGV[3], '*', 'data', ARGV[1])
if ARGV[2] ~= '' then redis.call('HSET', KEYS[3], ARGV[2], ARGV[1]) end
local event = cjson.decode(ARGV[1])
if event.type == 'message' then
    redis.call('HINCRBY', KEYS[4], 'count', event.count)
    redis.call('HINCRBY', KEYS[4], 'today_count', event.today_count or 0)
    local previous = tonumber(redis.call('HGET', KEYS[4], 'max_id') or '0')
    local stamp = tonumber(redis.call('HGET', KEYS[4], 'stamp') or '0')
    redis.call('HSET', KEYS[4], 'group', event.group_id, 'id', id,
               'max_id', math.max(previous, event.last_message_id),
               'stamp', math.max(stamp, event.last_message_ts or 0))
    redis.call('EXPIRE', KEYS[4], 3600)
    local leader = redis.call('SET', KEYS[5], '1', 'NX', 'PX', ARGV[4])
    return {id, leader and 1 or 0}
end
redis.call('PUBLISH', KEYS[1], cjson.encode({id=id, data=cjson.decode(ARGV[1])}))
return {id, 0}
"""

FLUSH = """
local id = redis.call('HGET', KEYS[2], 'id')
if not id then return 0 end
local event = {type='message', group_id=redis.call('HGET', KEYS[2], 'group'),
               last_message_id=tonumber(redis.call('HGET', KEYS[2], 'max_id')),
               count=tonumber(redis.call('HGET', KEYS[2], 'count')),
               today_count=tonumber(redis.call('HGET', KEYS[2], 'today_count')),
               last_message_ts=tonumber(redis.call('HGET', KEYS[2], 'stamp'))}
redis.call('DEL', KEYS[2], KEYS[3])
redis.call('PUBLISH', KEYS[1], cjson.encode({id=id, data=event}))
return 1
"""


def cursor_key(value):
    if not value or not CURSOR.fullmatch(value):
        return (0, 0)
    return tuple(map(int, value.split('-')))


def summarize(events):
    """Coalesce a short burst. One frame acknowledges the whole batch, so reconnect is atomic."""
    messages, states = {}, {}
    for event in events:
        kind = event.get("type")
        if kind == "message":
            group = event["group_id"]
            previous = messages.setdefault(group, {"type": "message", "group_id": group,
                                                   "last_message_id": 0, "count": 0})
            previous["last_message_id"] = max(previous["last_message_id"], event["last_message_id"])
            previous["count"] += event["count"]
            previous["today_count"] = previous.get('today_count', 0) + event.get('today_count', 0)
            previous["last_message_ts"] = max(previous.get('last_message_ts', 0), event.get('last_message_ts', 0))
        else:
            states[(kind, event.get("group_id", ""), event.get("message_id", ""))] = event
    return [*messages.values(), *states.values()]


class TenantEventBus:
    def __init__(self, url: str, tenant_id: str, *, client=None):
        self.url, self.tenant_id = url, tenant_id
        self.enabled = bool(url and tenant_id) or client is not None
        self.client = client
        self._last_warning = 0.0
        self._timers = {}
        self._timer_lock = threading.Lock()

    @property
    def channel(self):
        return f"tenant:{self.tenant_id}:events"

    @property
    def history(self):
        return self.channel + ":history"

    @property
    def snapshot(self):
        return self.channel + ":states"

    def redis(self):
        if self.client is None:
            from redis import Redis
            self.client = Redis.from_url(self.url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
        return self.client

    def emit(self, event: dict):
        if not self.enabled:
            return None
        kind = event["type"]
        state_key = (kind + ':' + str(event.get("group_id", ""))) if kind in {"connection", "analysis"} else ''
        payload = json.dumps(event, sort_keys=True, separators=(',', ':'))
        group_key = hashlib.sha256(str(event.get('group_id', '')).encode()).hexdigest()
        pending = self.channel + ':pending:' + group_key
        gate = pending + ':gate'
        try:
            result = self.redis().eval(PUBLISH, 5, self.channel, self.history, self.snapshot, pending, gate,
                                      payload, state_key, HISTORY_LIMIT, int((MESSAGE_DEBOUNCE_SECONDS + 1) * 1000))
            if not result:
                return None
            event_id, leader = result
            if leader:
                # Only timer handles live in process memory. Payloads, counters and cross-process
                # ownership stay in Redis, and each raw change is already durable for replay.
                timer = threading.Timer(MESSAGE_DEBOUNCE_SECONDS, self._flush, args=(pending, gate))
                timer.daemon = True
                with self._timer_lock:
                    self._timers[pending] = (timer, gate)
                timer.start()
            return event_id
        except Exception:
            # A Redis outage must never undo a committed business write. Clients reconnect and
            # reconcile via delta paging; logging is rate limited during a prolonged outage.
            if time.monotonic() - self._last_warning > 30:
                logger.exception("Realtime event publish failed for tenant %s", self.tenant_id)
                self._last_warning = time.monotonic()
            return None

    def _flush(self, pending, gate):
        with self._timer_lock:
            try:
                self.redis().eval(FLUSH, 3, self.channel, pending, gate)
            except Exception:
                logger.exception('Realtime batch publish failed for tenant %s', self.tenant_id)
            finally:
                self._timers.pop(pending, None)

    def message(self, group_id: str, message_id: int, timestamp: int | None = None):
        from app.shared.ist import day, midnight
        return self.emit({"type": "message", "group_id": group_id, "last_message_id": message_id, "count": 1,
                          "last_message_ts": timestamp or 0,
                          "today_count": int(timestamp is not None and timestamp >= midnight(day(time.time())))})

    def changed(self):
        return self.emit({"type": "groups_changed"})

    def close(self):
        with self._timer_lock:
            timers = list(self._timers.items())
        for pending, (timer, gate) in timers:
            timer.cancel()
            self._flush(pending, gate)
        if self.client is not None:
            self.client.close()


def user_key(tenant_id, user_id):
    identity = hashlib.sha256(str(user_id).encode()).hexdigest()
    return f"tenant:{tenant_id}:events:user:{identity}:connections"
