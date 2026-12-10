"""Own private user runtimes in this single-worker ERP service."""
from pathlib import Path
import threading

from app.core.erp.runtime import Runtime
from app.core.erp import users
from app.core.errors import EscalationError


class Runtimes:
    def __init__(self, settings):
        self.settings = settings
        self.registry = users.Registry(settings)
        self._lock = threading.RLock()
        self._runtimes = {}

    def get(self, user_id):
        with self._lock:
            if user_id not in self._runtimes:
                settings = users.for_user(self.settings, user_id)
                runtime = Runtime(settings)
                try:
                    self.registry.add(settings)
                    runtime.start_background()
                except Exception:
                    runtime.close()
                    raise
                self._runtimes[user_id] = runtime
            return self._runtimes[user_id]

    def loaded_status(self, user_id):
        """WhatsApp status of a runtime that is already running, without starting one."""
        with self._lock:
            runtime = self._runtimes.get(user_id)
        return runtime.whatsapp.status() if runtime else None

    def loaded(self, user_id):
        """The already-running runtime, or None; never starts one."""
        with self._lock:
            return self._runtimes.get(user_id)

    def start(self):
        if self.settings.whatsapp_autostart:
            for user_id in self.registry.users():
                if Path(users.for_user(self.settings, user_id).whatsapp_session_path).exists():
                    self.get(user_id)

    def close(self):
        with self._lock:
            for runtime in self._runtimes.values():
                runtime.close()
            self._runtimes.clear()

    def unlink(self, user_id):
        with self._lock:
            runtime = self.get(user_id)
            runtime.whatsapp.unlink()
            users.remove_session(runtime.settings)

    def delete_data(self, user_id):
        with self._lock:
            settings = users.for_user(self.settings, user_id)
            if settings.db_schema == "escalation_analyst" or user_id == self.settings.legacy_owner_id:
                raise EscalationError(409, "Legacy owner data cannot be deleted through this action")
            self.unlink(user_id)
            runtime = self._runtimes[user_id]
            runtime.stop.set()
            if runtime.scheduler:
                runtime.scheduler.join()
            for job in runtime.db.read("SELECT id FROM jobs WHERE status='running'"):
                runtime.jobs.request_stop(job['id'])
            # Closing waits for producers before dropping storage, so a worker cannot recreate it.
            runtime.close()
            del self._runtimes[user_id]
            users.drop_storage(settings)
            self.registry.remove(user_id)
            # Old QR/status snapshots and replay history also belong to this user.
            from app.core.events.tenant_bus import TenantEventBus
            bus = TenantEventBus(settings.events_redis_url, settings.events_scope)
            if bus.enabled:
                try:
                    client = bus.redis()
                    for key in client.scan_iter(match=bus.channel + ':*'):
                        client.delete(key)
                    bus.emit({"type": "data_deleted"})
                finally:
                    bus.close()
