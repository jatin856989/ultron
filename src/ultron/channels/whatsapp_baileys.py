"""WhatsAppBaileysChannel -- bidirectional WhatsApp messaging via Baileys protocol.

Spawns a Node.js subprocess that runs the Baileys bridge (JSON-line protocol
on stdio).  The bridge handles QR-code authentication, message sending, and
incoming-message forwarding.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ultron.channels._stubs import (
    BaseChannel,
    ChannelHandler,
    ChannelMessage,
    ChannelStatus,
)
from ultron.core.events import EventBus, EventType
from ultron.core.paths import get_config_dir
from ultron.core.registry import ChannelRegistry

logger = logging.getLogger(__name__)

# Path to the bundled bridge shipped inside the package.
# In editable installs this lives next to this file; in wheel installs
# it is placed under _node_modules/ to avoid namespace package conflicts.
_BRIDGE_SRC = Path(__file__).resolve().parent / "whatsapp_baileys_bridge"
if not _BRIDGE_SRC.exists():
    _BRIDGE_SRC = (
        Path(__file__).resolve().parents[2]
        / "_node_modules"
        / "whatsapp_baileys_bridge"
    )

# Default runtime directory (npm install + auth state).
_DEFAULT_RUNTIME_DIR = get_config_dir() / "whatsapp_baileys_bridge"

# What the bridge is built from. The compiled dist/ is not in the repo.
_BUILD_FILES = ("package.json", "package-lock.json", "tsconfig.json", "src/bridge.ts")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@ChannelRegistry.register("whatsapp_baileys")
class WhatsAppBaileysChannel(BaseChannel):
    """Bidirectional WhatsApp channel using the Baileys protocol.

    Communicates with a Node.js bridge subprocess over JSON-line stdio.

    Parameters
    ----------
    auth_dir:
        Directory for Baileys auth state persistence.  Defaults to
        ``~/.openjarvis/whatsapp_baileys_bridge/auth``.
    assistant_name:
        Display name used by the assistant in conversations.
    assistant_has_own_number:
        If ``True`` the assistant has a dedicated WhatsApp number and will
        not filter out its own messages.
    bus:
        Optional event bus for publishing channel events.
    """

    channel_id = "whatsapp_baileys"

    def __init__(
        self,
        *,
        auth_dir: str = "",
        assistant_name: str = "Ultron",
        assistant_has_own_number: bool = False,
        bus: Optional[EventBus] = None,
    ) -> None:
        self._auth_dir = auth_dir
        self._assistant_name = assistant_name
        self._assistant_has_own_number = assistant_has_own_number
        self._bus = bus
        self._handlers: List[ChannelHandler] = []
        self._status = ChannelStatus.DISCONNECTED
        self._process: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._runtime_dir = _DEFAULT_RUNTIME_DIR
        self._last_qr: str = ""
        self._event_handlers: List[Callable[[Dict[str, Any]], None]] = []
        self._write_lock = threading.Lock()
        self.last_error: str = ""

    # -- bridge lifecycle -------------------------------------------------------

    def _ensure_bridge(self) -> Path:
        """Install and compile the bundled bridge in the runtime dir if needed.

        Returns the path to ``dist/bridge.js``.

        Raises
        ------
        RuntimeError
            If ``node`` is not found on ``PATH``, or npm fails.
        """
        if shutil.which("node") is None:
            raise RuntimeError(
                "Node.js is required for WhatsAppBaileysChannel but 'node' "
                "was not found on PATH.  Install Node.js 22+ and try again."
            )

        runtime = self._runtime_dir
        runtime.mkdir(parents=True, exist_ok=True)
        bridge_js = runtime / "dist" / "bridge.js"

        # Rebuild whenever the bundled source changed (an update), or the last
        # build didn't finish: the stamp is written after it.
        sources = {
            name: (_BRIDGE_SRC / name).read_bytes()
            for name in _BUILD_FILES
            if (_BRIDGE_SRC / name).exists()
        }
        digest = hashlib.sha256()
        for name, data in sources.items():
            digest.update(name.encode() + b"\0" + data + b"\0")
        stamp = runtime / "build.stamp"
        built = stamp.exists() and stamp.read_text().strip() == digest.hexdigest()

        if not built or not bridge_js.exists():
            for name, data in sources.items():
                target = runtime / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            self._npm("ci", "--include=dev", "--no-audit", "--no-fund")
            self._npm("run", "build")
            if not bridge_js.exists():
                raise RuntimeError(
                    f"Bridge entry point not found at {bridge_js}.  "
                    "Ensure the bridge TypeScript has been compiled."
                )
            stamp.write_text(digest.hexdigest())
        return bridge_js

    def _npm(self, *args: str) -> None:
        """Run npm in the runtime dir; its own words are the error message."""
        # On Windows "npm" is npm.cmd; CreateProcess can't find or run the
        # extensionless script (same as gui_cmd).
        npm = (os.name == "nt" and shutil.which("npm.cmd")) or "npm"
        logger.info("Running npm %s in %s", args[0], self._runtime_dir)
        try:
            subprocess.run(
                [npm, *args],
                cwd=str(self._runtime_dir),
                check=True,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
                creationflags=_NO_WINDOW,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()[-300:]
            raise RuntimeError(f"npm {args[0]} failed: {detail}") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"npm {args[0]} failed: {exc}") from exc

    # -- BaseChannel interface ---------------------------------------------------

    def connect(self) -> None:
        """Spawn the Node.js bridge subprocess and start the reader thread."""
        if self._status == ChannelStatus.CONNECTED:
            return

        self._status = ChannelStatus.CONNECTING
        self._stop_event.clear()

        try:
            bridge_js = self._ensure_bridge()
        except RuntimeError as exc:
            logger.error("Bridge setup failed: %s", exc)
            self.last_error = str(exc)
            self._status = ChannelStatus.ERROR
            return
        if self._stop_event.is_set():  # disconnected while it was being built
            self._status = ChannelStatus.DISCONNECTED
            return

        auth = self._auth_dir or str(self._runtime_dir / "auth")

        try:
            self._process = subprocess.Popen(
                ["node", str(bridge_js), "--auth-dir", auth],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                # Nobody reads it, and a full pipe would block the bridge.
                stderr=subprocess.DEVNULL,
                # Not the Windows code page, which can't hold Hindi or an emoji.
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=_NO_WINDOW,
            )
            self._reader_thread = threading.Thread(
                target=self._read_until_exit,
                daemon=True,
            )
            self._reader_thread.start()
            logger.info(
                "WhatsApp Baileys bridge started (pid=%s)",
                self._process.pid,
            )
        except Exception as exc:
            logger.exception("Failed to start bridge subprocess")
            self.last_error = str(exc)
            self._status = ChannelStatus.ERROR

    def disconnect(self) -> None:
        """Send disconnect command to the bridge and terminate the subprocess."""
        self._stop_event.set()

        if self._process is not None and self._process.stdin is not None:
            try:
                self._write_command({"type": "disconnect"})
            except Exception:
                logger.debug("Could not send disconnect command", exc_info=True)

        if self._process is not None:
            try:
                self._process.terminate()
                self._process.wait(timeout=5.0)
            except Exception:
                logger.debug("Bridge process termination error", exc_info=True)
            self._process = None

        if self._reader_thread is not None:
            if self._reader_thread is not threading.current_thread():
                self._reader_thread.join(timeout=5.0)
            self._reader_thread = None

        self._status = ChannelStatus.DISCONNECTED

    def send(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> bool:
        """Send a message to a WhatsApp JID via the bridge subprocess."""
        if self._process is None or self._status != ChannelStatus.CONNECTED:
            logger.warning("Cannot send: bridge not connected")
            return False

        try:
            self._write_command(
                {
                    "type": "send",
                    "jid": channel,
                    "text": content,
                }
            )
            self._publish_sent(channel, content, conversation_id)
            return True
        except Exception:
            logger.debug("WhatsApp Baileys send failed", exc_info=True)
            return False

    def status(self) -> ChannelStatus:
        """Return the current connection status."""
        return self._status

    def list_channels(self) -> List[str]:
        """Return available channel identifiers."""
        return ["whatsapp_baileys"]

    def on_message(self, handler: ChannelHandler) -> None:
        """Register a callback for incoming messages."""
        self._handlers.append(handler)

    def on_event(self, handler: Callable[[Dict[str, Any]], None]) -> None:
        """Register a callback for every raw bridge event (see bridge.ts).

        One more event comes from here: ``{"type": "exit"}``, when the bridge
        process ends.
        """
        self._event_handlers.append(handler)

    def command(self, cmd: Dict[str, Any]) -> None:
        """Send a raw command to the bridge (see bridge.ts)."""
        self._write_command(cmd)

    def wait_exit(self, timeout: float) -> None:
        """Give the bridge up to *timeout* seconds to end by itself."""
        if self._process is not None:
            try:
                self._process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass

    # -- internal helpers -------------------------------------------------------

    def _write_command(self, cmd: Dict[str, Any]) -> None:
        """Write a JSON-line command to the bridge's stdin."""
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("Bridge process not running")
        line = json.dumps(cmd, separators=(",", ":")) + "\n"
        with self._write_lock:
            self._process.stdin.write(line)
            self._process.stdin.flush()

    def _read_until_exit(self) -> None:
        """Reader thread: handle events until the bridge process ends."""
        self._reader_loop()
        if self._status != ChannelStatus.ERROR:
            self._status = ChannelStatus.DISCONNECTED
        self._handle_bridge_event({"type": "exit"})

    def _reader_loop(self) -> None:
        """Background thread: read JSON lines from bridge stdout."""
        proc = self._process
        if proc is None or proc.stdout is None:
            return

        try:
            for raw_line in proc.stdout:
                if self._stop_event.is_set():
                    break

                line = raw_line.strip()
                if not line:
                    continue

                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("Non-JSON line from bridge: %s", line)
                    continue

                self._handle_bridge_event(event)
        except Exception:
            if not self._stop_event.is_set():
                logger.debug("Reader loop error", exc_info=True)
                self._status = ChannelStatus.ERROR

    def _handle_bridge_event(self, event: Dict[str, Any]) -> None:
        """Dispatch a single JSON event from the bridge."""
        event_type = event.get("type", "")

        if event_type == "status":
            new_status = event.get("status", "")
            if new_status == "connected":
                self._status = ChannelStatus.CONNECTED
                logger.info("WhatsApp Baileys bridge connected")
            elif new_status == "disconnected":
                self._status = ChannelStatus.DISCONNECTED

        elif event_type == "qr":
            self._last_qr = event.get("data", "")
            logger.info("WhatsApp QR code received -- scan to authenticate")

        elif event_type == "message":
            cm = ChannelMessage(
                channel="whatsapp_baileys",
                sender=event.get("sender", ""),
                content=event.get("text", ""),
                message_id=event.get("message_id", ""),
                conversation_id=event.get("jid", ""),
            )
            for handler in self._handlers:
                try:
                    handler(cm)
                except Exception:
                    logger.exception("WhatsApp Baileys handler error")
            if self._bus is not None:
                self._bus.publish(
                    EventType.CHANNEL_MESSAGE_RECEIVED,
                    {
                        "channel": cm.channel,
                        "sender": cm.sender,
                        "content": cm.content,
                        "message_id": cm.message_id,
                    },
                )

        elif event_type == "error":
            logger.error("Bridge error: %s", event.get("message", "unknown"))
            self.last_error = str(event.get("message", "unknown"))
            self._status = ChannelStatus.ERROR

        elif event_type == "warning":
            logger.warning("Bridge warning: %s", event.get("message", "unknown"))

        for handler in self._event_handlers:
            try:
                handler(event)
            except Exception:
                logger.exception("WhatsApp Baileys event handler error")

    def _publish_sent(self, channel: str, content: str, conversation_id: str) -> None:
        """Publish a CHANNEL_MESSAGE_SENT event on the bus."""
        if self._bus is not None:
            self._bus.publish(
                EventType.CHANNEL_MESSAGE_SENT,
                {
                    "channel": channel,
                    "content": content,
                    "conversation_id": conversation_id,
                },
            )


__all__ = ["WhatsAppBaileysChannel"]
