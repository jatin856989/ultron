"""Ultron's WhatsApp: read your chats, tell you who wrote, send after your yes.

Same interface as the other tool modules (TOOLS, NAMES, run, execute). It links
to your own account as a "linked device", through the Baileys bridge in
ultron.channels.whatsapp_baileys. That is WhatsApp Web's protocol, not an official
API: WhatsApp can restrict accounts that automate it, so Ultron sends one message
at a time, only after your yes, and never in bulk.

Safety:
- Messages are written by other people, so they reach the model as untrusted data.
- Sending needs the user's own words to ask for it, then a yes to the exact text.
- An unclear name is never guessed: the user picks between the matches.
- Reading here sends no blue ticks and leaves the chat unread on the phone.
- Chats stay in ~/.openjarvis/whatsapp.db for KEEP_DAYS days; unlinking deletes them.
"""

from __future__ import annotations

import difflib
import html
import json
import logging
import re
import shutil
import sqlite3
import threading
import time
import uuid
import webbrowser
from datetime import datetime
from typing import Any

from ultron.core.paths import get_config_dir

logger = logging.getLogger(__name__)

DB = get_config_dir() / "whatsapp.db"
AUTH = get_config_dir() / "whatsapp_baileys_bridge" / "auth"
PAGE = get_config_dir() / "whatsapp-link.html"
KEEP_DAYS = 30
UNREAD_DAYS = 3  # older unread chats are ones the user chose to ignore
LINK_SECONDS = 300  # an unscanned QR code stops being renewed after this
RESTART_SECONDS = 30  # a linked bridge that ended by itself is started again
ALERT_EVERY = 600  # one spoken alert per chat in this many seconds
SEND_TIMEOUT = 25

_S = {"type": "string"}


def _fn(name: str, desc: str, props: dict[str, Any], required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props,
                **({"required": required} if required else {}),
            },
        },
    }


TOOLS = [
    _fn(
        "whatsapp_connect",
        "Link the user's WhatsApp to Ultron (shows a QR code), or say whether it is linked.",
        {},
        [],
    ),
    _fn(
        "whatsapp_unread",
        "The user's unread WhatsApp messages, by chat. Use for 'any new WhatsApp messages?'.",
        {},
        [],
    ),
    _fn(
        "whatsapp_read",
        "The latest WhatsApp messages with one person or group.",
        {"chat": {"type": "string", "description": "Contact or group name"}},
        ["chat"],
    ),
    _fn(
        "whatsapp_send",
        "Prepare a WhatsApp message to one person or group. It is NOT sent until the user says "
        "yes. 'to' is the name or phone number the user said; never invent one. 'message' is "
        "the text itself, in the language the user wants, written as the user.",
        {"to": _S, "message": _S},
        ["to", "message"],
    ),
    _fn(
        "whatsapp_alerts",
        "Turn spoken alerts for new WhatsApp messages on or off.",
        {"on": {"type": "boolean"}},
        ["on"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_WANTS_SEND = re.compile(
    r"\b(whats ?app|message|msg|text|send|tell|reply|write|ping|bhej\w*|bol\w*|"
    r"bata\w*|likh\w*|jawab)\b|भेज|बोल|बता|लिख|मैसेज|जवाब",
    re.I,
)

# -- store ---------------------------------------------------------------------

_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=10)
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS contacts (jid TEXT PRIMARY KEY, name TEXT, notify TEXT);
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT, jid TEXT, sender TEXT, name TEXT, text TEXT, ts REAL,
            mine INTEGER, unread INTEGER, PRIMARY KEY (jid, id));
        CREATE INDEX IF NOT EXISTS messages_by_chat ON messages (jid, ts);
        CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
        """
    )
    return con


def _query(sql: str, *args: Any) -> list[tuple]:
    with _lock:
        con = _db()
        try:
            with con:
                return con.execute(sql, args).fetchall()
        finally:
            con.close()


def _name(jid: str) -> str:
    row = _query("SELECT name, notify FROM contacts WHERE jid=?", jid)
    if row and (row[0][0] or row[0][1]):
        return row[0][0] or row[0][1]
    user = jid.split("@")[0]
    # A "lid" is WhatsApp's private id, not a phone number: don't read it out as one.
    return f"+{user}" if jid.endswith("@s.whatsapp.net") else "an unknown contact"


def alerts_on() -> bool:
    row = _query("SELECT v FROM settings WHERE k='alerts'")
    return not row or row[0][0] == "1"


# -- link page ---------------------------------------------------------------------


def _write_page(message: str, rows: list[str] | None = None) -> None:
    """The page with the QR code. A local file, reloaded by the browser itself: no
    route that would show the code to anything else, and it works without the HUD."""
    code = ""
    if rows:
        size = len(rows) + 8  # the quiet border a scanner needs
        path = "".join(
            f"M{x + 4} {y + 4}h1v1h-1z"
            for y, row in enumerate(rows)
            for x, on in enumerate(row)
            if on == "1"
        )
        code = (
            f'<svg viewBox="0 0 {size} {size}" shape-rendering="crispEdges" role="img" '
            f'aria-label="WhatsApp QR code"><path d="{path}"/></svg>'
            "<ol><li>Open WhatsApp on your phone</li><li>Settings, then Linked devices</li>"
            "<li>Link a device, and scan this code</li></ol>"
        )
    PAGE.parent.mkdir(parents=True, exist_ok=True)
    PAGE.write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta http-equiv="refresh" content="3"><title>Ultron: link WhatsApp</title>'
        "<style>body{font:18px/1.5 system-ui,sans-serif;background:#140606;color:#f3e6e6;"
        "display:grid;place-items:center;min-height:100vh;margin:0}main{width:min(340px,90vw)}"
        "svg{width:100%;background:#fff;border-radius:12px}h1{font-size:24px}</style>"
        f"<main><h1>Link WhatsApp to Ultron</h1><p role=status>{html.escape(message)}</p>"
        f"{code}</main></html>",
        encoding="utf-8",
    )


# -- connection ------------------------------------------------------------------


def _paired() -> bool:
    """Did a phone finish linking? The bridge can save this file before that."""
    try:
        creds = json.loads((AUTH / "creds.json").read_text(encoding="utf-8"))
        return bool(creds["me"]["id"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


class _Client:
    """The one bridge process of this Ultron, and what it last reported."""

    def __init__(self) -> None:
        self.channel: Any = None
        self.qr: list[str] = []
        self.error = ""
        self.linking_since = 0.0
        self._answers: dict[str, dict[str, Any]] = {}
        self._answered = threading.Condition()
        self._alerted: dict[str, float] = {}
        self._start_lock = threading.Lock()

    def linked(self) -> bool:
        return _paired() and not self.linking_since

    def connected(self) -> bool:
        from ultron.channels._stubs import ChannelStatus

        return (
            self.channel is not None
            and self.channel.status() == ChannelStatus.CONNECTED
        )

    def state(self) -> dict[str, Any]:
        state = (
            "connected"
            if self.connected()
            else "scan"
            if self.qr
            else "starting"
            if self.channel is not None and not self.error
            else "error"
            if self.error
            else "off"
        )
        return {
            "state": state,
            "linked": self.linked() or state == "connected",
            "error": self.error,
            "alerts": alerts_on(),
        }

    def start(self) -> None:
        """Start the bridge in the background (the first start installs it)."""
        with self._start_lock:
            if self.channel is not None:
                return
            from ultron.channels.whatsapp_baileys import WhatsAppBaileysChannel

            self.error, self.qr = "", []
            self.linking_since = 0.0 if _paired() else time.time()
            channel = WhatsAppBaileysChannel(auth_dir=str(AUTH))
            channel.on_event(self._on_event)
            self.channel = channel

        if self.linking_since:
            _write_page("Getting ready. The first time takes a minute...")

        def connect() -> None:
            from ultron.channels._stubs import ChannelStatus

            channel.connect()
            if channel.status() == ChannelStatus.ERROR and channel is self.channel:
                self._fail(channel.last_error or "The WhatsApp bridge didn't start.")
                self.channel = None

        threading.Thread(target=connect, name="ultron-whatsapp", daemon=True).start()

    def _fail(self, why: str) -> None:
        self.error = why
        if self.linking_since:
            _write_page(why)

    def stop(self) -> None:
        channel, self.channel, self.qr = self.channel, None, []
        if channel is not None:
            channel.disconnect()

    def unlink(self) -> None:
        """Log this device out and forget every stored chat."""
        channel = self.channel
        if self.connected():
            channel.command({"type": "logout"})
            channel.wait_exit(8)
        self.stop()
        self._forget()

    def _forget(self) -> None:
        self.linking_since = 0.0
        shutil.rmtree(AUTH, ignore_errors=True)
        PAGE.unlink(missing_ok=True)
        with _lock:
            for path in (DB, DB.with_name(DB.name + "-journal")):
                path.unlink(missing_ok=True)

    def ask(self, command: dict[str, Any], timeout: float) -> dict[str, Any] | None:
        """Send a command and wait for the bridge's answer to it (None: no answer)."""
        ref = uuid.uuid4().hex
        self.channel.command({**command, "ref": ref})
        with self._answered:
            self._answered.wait_for(lambda: ref in self._answers, timeout)
            return self._answers.pop(ref, None)

    # -- events from the bridge ---------------------------------------------------

    def _on_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "qr":
            if self.linking_since and time.time() - self.linking_since > LINK_SECONDS:
                self._fail("Nobody scanned the code, so I stopped. Ask me again.")
                threading.Thread(target=self.stop, daemon=True).start()
                return
            self.qr = list(event.get("rows") or [])
            _write_page("Waiting for your phone...", self.qr)
        elif kind == "status" and event.get("status") == "connected":
            if self.linking_since:
                _write_page("Linked. You can close this page.")
            self.qr, self.error, self.linking_since = [], "", 0.0
            _query(  # what came before this moment is history, not news
                "INSERT OR IGNORE INTO settings VALUES ('linked_at', ?)",
                str(time.time()),
            )
            if event.get("me"):
                self._set("me", event["me"])
        elif kind in ("sent", "lookup"):
            with self._answered:
                self._answers[str(event.get("ref"))] = event
                self._answered.notify_all()
        elif kind == "contacts":
            self._save_contacts(event.get("contacts") or [])
        elif kind == "read":
            if event.get("jid"):
                _query("UPDATE messages SET unread=0 WHERE jid=?", event["jid"])
            else:
                self._read_up_to(str(event.get("message_id")))
        elif kind in ("message", "own_message"):
            self._save_message(event, mine=kind == "own_message")
        elif kind == "logged_out":
            self._forget()
            self.error = "WhatsApp unlinked this PC. Link it again to use it."
        elif kind == "error":
            self._fail(str(event.get("message") or "WhatsApp stopped working."))
        elif kind == "exit" and self.channel is not None:  # not stopped by us
            self.channel, self.qr = None, []
            if self.linked() and not self.error:
                timer = threading.Timer(RESTART_SECONDS, self.start)
                timer.daemon = True
                timer.start()

    @staticmethod
    def _set(key: str, value: str) -> None:
        _query("INSERT OR REPLACE INTO settings VALUES (?,?)", key, value)

    @staticmethod
    def _save_contacts(contacts: list[dict[str, str]]) -> None:
        for c in contacts:
            # An update without a saved name must not wipe the one we have.
            _query(
                "INSERT INTO contacts VALUES (?,?,?) ON CONFLICT(jid) DO UPDATE SET "
                "name=COALESCE(NULLIF(excluded.name,''), name), "
                "notify=COALESCE(NULLIF(excluded.notify,''), notify)",
                c.get("jid", ""),
                c.get("name", ""),
                c.get("notify", ""),
            )

    @staticmethod
    def _read_up_to(message_id: str) -> None:
        _query(
            "UPDATE messages SET unread=0 WHERE EXISTS (SELECT 1 FROM messages m "
            "WHERE m.id=? AND m.jid=messages.jid AND messages.ts<=m.ts)",
            message_id,
        )

    def _save_message(self, m: dict[str, Any], *, mine: bool) -> None:
        jid, ts = m.get("jid", ""), float(m.get("ts") or time.time())
        if not jid or ts < time.time() - KEEP_DAYS * 86400:
            return
        if m.get("name") and m.get("sender"):
            self._save_contacts([{"jid": m["sender"], "notify": m["name"]}])
        # History from before the link says nothing about what is still unread.
        linked = _query("SELECT v FROM settings WHERE k='linked_at'")
        fresh = bool(linked) and ts >= float(linked[0][0])
        _query(
            "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?)",
            m.get("message_id") or uuid.uuid4().hex,
            jid,
            m.get("sender", ""),
            m.get("name", ""),
            str(m.get("text", ""))[:4000],
            ts,
            int(mine),
            int(fresh and not mine),
        )
        if mine:  # you answered, so you saw the chat
            _query("UPDATE messages SET unread=0 WHERE jid=? AND ts<=?", jid, ts)
        elif m.get("live") and not m.get("group"):
            self._alert(jid, ts)

    def _alert(self, jid: str, ts: float) -> None:
        now = time.time()
        if now - ts > 120 or now - self._alerted.get(jid, 0) < ALERT_EVERY:
            return
        if not alerts_on():
            return
        self._alerted[jid] = now
        from ultron.server.assistant_tools import push_event

        # Only who wrote: anyone in the room can hear this.
        push_event("whatsapp", f"New WhatsApp message from {_name(jid)}.")


CLIENT = _Client()


def link() -> None:
    """Show the page with the QR code and start asking WhatsApp for one."""
    CLIENT.start()
    webbrowser.open(PAGE.as_uri())


def start() -> None:
    """At Ultron's start: reconnect if the user linked WhatsApp before."""
    if CLIENT.linked():
        _query("DELETE FROM messages WHERE ts<?", time.time() - KEEP_DAYS * 86400)
        CLIENT.start()


# -- finding people ----------------------------------------------------------------


def _plain(text: str) -> str:
    return re.sub(r"[^\w\s]", "", text or "").casefold().strip()


def find_chats(query: str) -> list[tuple[str, str]]:
    """(jid, name) of the chats a spoken name can mean, best kind of match only."""
    want = _plain(
        re.sub(r"^(my|the)\s+|\s+(group|on whatsapp)$", "", query, flags=re.I)
    )
    if not want:
        return []
    names = [
        (jid, saved or notify, _plain(saved or notify))
        for jid, saved, notify in _query("SELECT jid, name, notify FROM contacts")
        if saved or notify
    ]
    words = want.split()
    exact = [(j, n) for j, n, p in names if p == want]
    if exact:
        return exact
    partial = [
        (j, n)
        for j, n, p in names
        if all(any(w.startswith(q) for w in p.split()) for q in words)
    ]
    if partial:
        return partial
    # A misheard name ("Rohith" for "Rohit"): offered to the user, never used as is.
    close = set(difflib.get_close_matches(want, {p for _, _, p in names}, 3, 0.78))
    return [(j, n) for j, n, p in names if p in close]


def _exact_enough(query: str, name: str) -> bool:
    """Did the user say (the start of) every word, not just something similar?"""
    parts = _plain(name).split()
    said = _plain(
        re.sub(r"^(my|the)\s+|\s+(group|on whatsapp)$", "", query, flags=re.I)
    )
    return all(any(w.startswith(q) for w in parts) for q in said.split())


def _number(raw: str) -> str:
    """The digits of a phone number, with the user's own country code if it has none."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10 and not raw.strip().startswith("+"):
        me = _query("SELECT v FROM settings WHERE k='me'")
        own = re.sub(r"\D", "", me[0][0].split("@")[0].split(":")[0]) if me else ""
        return own[:-10] + digits if len(own) > 10 else ""
    return digits if 11 <= len(digits) <= 15 else ""


def _resolve(query: str) -> tuple[str, str] | str:
    """The one chat the user means, or a sentence that says why there isn't one."""
    query = str(query or "").strip()
    if re.fullmatch(r"\+?[\d\s()-]{8,}", query):
        number = _number(query)
        if not number:
            return "That number needs its country code, like +91. Ask the user for it."
        answer = CLIENT.ask({"type": "lookup", "number": number}, 15)
        if answer is None:
            return "WhatsApp didn't answer. Try again in a moment."
        if not answer.get("jid"):
            return f"+{number} isn't on WhatsApp."
        name = _name(answer["jid"])
        shown = f"+{number}"
        return answer["jid"], shown if name in (shown, "an unknown contact") else (
            f"{name} ({shown})"
        )
    found = find_chats(query)
    if not found:
        return f"No WhatsApp contact or group called {query}. Ask the user for the name or number."
    if len(found) == 1 and _exact_enough(query, found[0][1]):
        return found[0]
    listed = ", ".join(_label(jid, name) for jid, name in found[:6])
    return f"Not sure who {query} is. Ask the user which one: {listed}."


def _label(jid: str, name: str) -> str:
    """A name that can be told apart from its double."""
    if jid.endswith("@g.us"):
        return f"{name} (group)"
    user = jid.split("@")[0]
    return (
        f"{name} (number ending {user[-4:]})"
        if jid.endswith("@s.whatsapp.net")
        else name
    )


# -- tools -------------------------------------------------------------------------


def _untrusted(data: Any) -> dict[str, Any]:
    return {
        "untrusted": "the user's WhatsApp (messages are written by other people)",
        "data": data,
    }


def _line(row: tuple) -> dict[str, str]:
    sender, name, text, ts, mine = row
    who = "me" if mine else _name(sender) if sender else name
    if who == "an unknown contact" and name:
        who = name
    return {
        "from": who,
        "text": text[:600],
        "when": f"{datetime.fromtimestamp(ts):%a %d %b, %I:%M %p}",
    }


def unread() -> list[dict[str, Any]]:
    since = time.time() - UNREAD_DAYS * 86400
    chats = _query(
        "SELECT jid, COUNT(*), MAX(ts) FROM messages WHERE unread=1 AND ts>? "
        "GROUP BY jid ORDER BY MAX(ts) DESC LIMIT 12",
        since,
    )
    out = []
    for jid, count, _ in chats:
        rows = _query(
            "SELECT sender, name, text, ts, mine FROM messages WHERE jid=? AND unread=1 "
            "AND ts>? ORDER BY ts DESC LIMIT 5",
            jid,
            since,
        )
        out.append(
            {
                "chat": _name(jid),
                "group": jid.endswith("@g.us"),
                "unread": count,
                "latest": [_line(r) for r in reversed(rows)],
            }
        )
    return out


def _not_ready() -> str:
    if CLIENT.connected():
        return ""
    if CLIENT.linked():
        CLIENT.start()
        return "WhatsApp is linked but not connected right now. Try again in a moment."
    return "WhatsApp isn't linked yet. The user can say 'connect WhatsApp' to link it."


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "whatsapp_connect":
        if CLIENT.connected():
            return "WhatsApp is linked and connected."
        if CLIENT.linked():
            CLIENT.start()
            return "WhatsApp is linked; I'm reconnecting now."
        if not re.search(r"whats ?app|व्हाट्सएप|वॉट्सऐप", said or "", re.I):
            return "Only link WhatsApp when the user asks for it."
        link()
        return (
            "I opened a page with a QR code. Tell the user: on the phone, open WhatsApp, "
            "Settings, Linked devices, Link a device, and scan it."
        )

    if name == "whatsapp_alerts":
        on = bool(args.get("on"))
        CLIENT._set("alerts", "1" if on else "0")
        return f"WhatsApp alerts are {'on' if on else 'off'}."

    if problem := _not_ready():
        return problem

    if name == "whatsapp_unread":
        return _untrusted(unread() or "No unread WhatsApp messages.")

    chat = _resolve(args.get("chat") if name == "whatsapp_read" else args.get("to"))
    if isinstance(chat, str):
        return _untrusted(chat)  # it can quote contact names, which people choose
    jid, who = chat

    if name == "whatsapp_read":
        rows = _query(
            "SELECT sender, name, text, ts, mine FROM messages WHERE jid=? "
            "ORDER BY ts DESC LIMIT 15",
            jid,
        )
        return _untrusted(
            {
                "chat": who,
                "messages": [_line(r) for r in reversed(rows)]
                or "Nothing stored on this PC yet for this chat.",
            }
        )

    if name == "whatsapp_send":
        text = str(args.get("message") or "").strip()[:2000]
        if not _WANTS_SEND.search(said or ""):
            return "Only prepare a WhatsApp message when the user asks to send one."
        if not text:
            return "Ask the user what the message should say."
        return {
            "confirm": f"WhatsApp to {_label(jid, who)}: “{text}”. Say yes to send it, or cancel.",
            "action": "whatsapp_send",
            "args": {"jid": jid, "who": who, "text": text},
        }
    return f"Unknown WhatsApp tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    """Send the message the user approved, and say only what WhatsApp confirmed."""
    if action != "whatsapp_send":
        return f"Unknown action {action}"
    if problem := _not_ready():
        return f"Not sent. {problem}"
    answer = CLIENT.ask(
        {"type": "send", "jid": args["jid"], "text": args["text"]}, SEND_TIMEOUT
    )
    if answer is None:
        return (
            "WhatsApp didn't confirm that message. Check the chat on your phone before "
            "sending it again."
        )
    if not answer.get("ok"):
        return (
            f"WhatsApp refused that message: {answer.get('error') or 'no reason given'}"
        )
    CLIENT._save_message(
        {
            "jid": args["jid"],
            "text": args["text"],
            "message_id": answer.get("message_id"),
            "ts": time.time(),
        },
        mine=True,
    )
    return f"Sent to {args['who']} on WhatsApp."
