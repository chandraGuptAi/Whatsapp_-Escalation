"""Python worker lifecycle and private queues; no Node service or HTTP bridge."""
from multiprocessing import get_context
from queue import Empty
import threading
import time
from uuid import uuid4
from pathlib import Path
from app.core.errors import EscalationError
from app.core.erp.whatsapp.worker import run_native

# WhatsApp ends a pairing attempt after ~6 QR codes (~160 s). While someone is pairing, start a
# fresh attempt automatically so the screen keeps showing a scannable code instead of "expired".
PAIRING_WINDOW_SECONDS = 600
RENEW_CHECK_SECONDS = 1


class WhatsAppClient:
    def __init__(self, runtime):
        self.settings = runtime.settings
        self.events = runtime.db.events
        self.process = None
        self._lifecycle = threading.RLock()
        self._rpc = threading.RLock()
        self._queues = []
        self._status = dict(state="disconnected", transport="python", qrImage=None, expiresAt=None,
                            hasSession=Path(self.settings.whatsapp_session_path).exists(),
                            message="Connect WhatsApp to pair this Python service.", revision=0)
        self._pairing_until = 0.0

    def status(self) -> dict:
        with self._lifecycle:
            if self._queues:
                while True:
                    try:
                        self._status.update(self.states.get_nowait())
                    except Empty:
                        break
            result = dict(self._status)
            if self.process and not self.process.is_alive() and result["state"] != "error":
                result.update(state="disconnected", qrImage=None, expiresAt=None,
                              message="Python WhatsApp worker stopped. Reconnect to continue.")
            if result["expiresAt"] and result["expiresAt"] <= time.time() * 1000:
                result.update(qrImage=None, message="This QR expired. Retry to request a fresh code.")
            return result

    def reconnect(self) -> dict:
        with self._lifecycle:
            self._pairing_until = time.monotonic() + PAIRING_WINDOW_SECONDS
            state = self.status()
            if self.process and self.process.is_alive() and (
                state["state"] in ("ready", "initializing") or state["qrImage"]
            ):
                return {"ok": True, "state": state["state"]}
            return self._start("Starting the Python WhatsApp client...")

    def _start(self, message: str) -> dict:
        with self._lifecycle:
            self._stop()
            context = get_context("spawn")
            self.states, self.commands, self.replies = [context.Queue() for _ in range(3)]
            self._queues = [self.states, self.commands, self.replies]
            self.stop_event = context.Event()
            self._status.update(state="initializing", qrImage=None, expiresAt=None, message=message)
            self.events.emit({"type": "connection", "status": dict(self._status)})
            self.process = context.Process(target=run_native,
                args=(self.settings, self.states, self.commands, self.replies, self.stop_event),
                name="python-whatsapp", daemon=True)
            self.process.start()
            process = self.process

            def exited():
                try:
                    process.join()  # OS wait, not a database/status polling loop
                except ValueError:  # lifecycle owner already closed this process
                    return
                with self._lifecycle:
                    if self.process is process:
                        self._status.update(state='disconnected', qrImage=None, expiresAt=None,
                                            message='Python WhatsApp worker stopped. Reconnect to continue.')
                        self.events.emit({"type": "connection", "status": dict(self._status)})

            if self.events.enabled:
                threading.Thread(target=exited, name='whatsapp-exit-events', daemon=True).start()
            stop_event = self.stop_event

            def renew():
                # Watches only in-memory worker state; never touches the database.
                while not stop_event.wait(RENEW_CHECK_SECONDS):
                    with self._lifecycle:
                        if self.process is not process:
                            return
                        state = self.status()
                        if state["state"] == "ready":
                            return
                        if state["state"] != "qr_required" or state["qrImage"]:
                            continue
                        if time.monotonic() >= self._pairing_until:
                            self._status.update(message="QR codes paused after 10 minutes. Retry to request a fresh code.")
                            self.events.emit({"type": "connection", "status": self.status()})
                            return
                        try:
                            self._start("Generating a fresh QR code...")
                        except EscalationError:
                            continue  # old worker still closing; try again on the next tick
                        return

            threading.Thread(target=renew, name='whatsapp-qr-renew', daemon=True).start()
            return {"ok": True, "state": "initializing"}

    def _stop(self):
        if self.process:
            self.stop_event.set()
            self.process.join(timeout=0.5)
            if self.process.is_alive():
                # The native SDK can remain blocked after a QR timeout. Terminate
                # only its Python worker; SQLite and OS session locks recover safely.
                self.process.terminate()
                self.process.join(timeout=3)
            if self.process.is_alive():
                raise EscalationError(503, "Previous WhatsApp worker is still closing. Retry shortly.")
            self.process.close()
            self.process = None
        for queue in self._queues:
            queue.cancel_join_thread()
            queue.close()
        self._queues = []

    def close(self):
        with self._lifecycle:
            self._stop()
            self._status.update(state="disconnected", qrImage=None, expiresAt=None,
                                message="Python WhatsApp service stopped.")
            self.events.emit({"type": "connection", "status": dict(self._status)})

    def unlink(self):
        with self._rpc, self._lifecycle:
            if self.status()["state"] == "ready":
                try:
                    self._command("logout", {})
                except Exception:
                    pass
            self._stop()
            self._status.update(state="disconnected", qrImage=None, expiresAt=None,
                                hasSession=False,
                                message="Link your WhatsApp to capture messages.")
            self.events.emit({"type": "connection", "status": dict(self._status)})

    def _command(self, method: str, body: dict) -> dict:
        with self._rpc, self._lifecycle:
            if self.status()["state"] != "ready":
                raise EscalationError(503, "WhatsApp is not connected")
            request_id = uuid4().hex
            self.commands.put({"id": request_id, "method": method, "body": body})
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    reply = self.replies.get(timeout=min(0.5, max(0.01, deadline - time.monotonic())))
                except Empty:
                    continue
                if reply["id"] == request_id:
                    if reply.get("error"):
                        raise EscalationError(503, reply["error"])
                    return reply["value"]
            raise EscalationError(503, "WhatsApp request timed out. Retry shortly.")

    def refresh_names(self) -> dict:
        return self._command("refresh", {})

    def send(self, recipient: str, text: str) -> dict:
        return self._command("send", {"recipient": recipient, "text": text})
