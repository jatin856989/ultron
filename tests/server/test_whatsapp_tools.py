"""Ultron's WhatsApp tools: who a name means, what is unread, sending after a yes."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("fastapi")

from ultron.server import assistant_tools, ultron_brain  # noqa: E402
from ultron.server import whatsapp_tools as wa

MOM = "919800000001@s.whatsapp.net"
ROHIT_S = "919800000002@s.whatsapp.net"
ROHIT_V = "919800000003@s.whatsapp.net"
FAMILY = "1203630000@g.us"


class Bridge:
    """The Node bridge, played by the test."""

    def __init__(self, client, answer=None):
        self.client, self.answer, self.sent = client, answer, []

    def command(self, cmd):
        self.sent.append(cmd)
        if self.answer is not None:
            self.client._on_event({**self.answer, "ref": cmd["ref"]})


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(wa, "DB", tmp_path / "whatsapp.db")
    monkeypatch.setattr(wa, "AUTH", tmp_path / "auth")
    monkeypatch.setattr(wa, "PAGE", tmp_path / "link.html")
    monkeypatch.setattr(wa, "SEND_TIMEOUT", 0.05)
    events = []
    monkeypatch.setattr(assistant_tools, "push_event", lambda k, t: events.append(t))
    c = wa._Client()
    c.spoken = events
    monkeypatch.setattr(c, "connected", lambda: True)
    monkeypatch.setattr(wa, "CLIENT", c)
    c.channel = Bridge(c, {"type": "sent", "ok": True, "message_id": "out1"})
    c._on_event(
        {"type": "status", "status": "connected", "me": "919811111111@s.whatsapp.net"}
    )
    c._set("linked_at", str(time.time() - 3600))
    c._on_event(
        {
            "type": "contacts",
            "contacts": [
                {"jid": MOM, "name": "Mom", "notify": "Sunita"},
                {"jid": ROHIT_S, "name": "Rohit Sharma"},
                {"jid": ROHIT_V, "name": "Rohit Verma"},
                {"jid": FAMILY, "name": "Family Group"},
            ],
        }
    )
    ultron_brain._DRAFTS.clear()
    return c


def incoming(client, text, jid=MOM, mid=None, ago=1, **extra):
    client._on_event(
        {
            "type": "message",
            "jid": jid,
            "sender": extra.pop("sender", jid),
            "text": text,
            "message_id": mid or f"id-{text}",
            "ts": time.time() - ago,
            "live": True,
            **extra,
        }
    )


# -- who is meant ------------------------------------------------------------------


def test_a_clear_name_is_found(client):
    assert wa._resolve("mom") == (MOM, "Mom")
    assert wa._resolve("my Family group") == (FAMILY, "Family Group")
    assert wa._resolve("Rohit V") == (ROHIT_V, "Rohit Verma")


def test_two_matches_are_asked_about_not_guessed(client):
    reply = wa._resolve("Rohit")
    assert "Rohit Sharma" in reply and "Rohit Verma" in reply and "which one" in reply


def test_a_misheard_name_is_offered_not_used(client):
    reply = wa._resolve("Rohith Sharma")
    assert isinstance(reply, str) and "Rohit Sharma" in reply


def test_an_unknown_name_is_refused(client):
    assert "No WhatsApp contact" in wa._resolve("Elon")


def test_a_local_number_gets_the_users_country_code(client):
    assert wa._number("98765 43210") == "919876543210"
    assert wa._number("+1 415 555 0100") == "14155550100"
    assert wa._number("12345678") == ""


def test_an_update_without_a_name_keeps_the_saved_one(client):
    client._on_event(
        {"type": "contacts", "contacts": [{"jid": MOM, "name": "", "notify": "S"}]}
    )
    assert wa._name(MOM) == "Mom"


# -- reading -----------------------------------------------------------------------


def test_unread_lists_new_messages_as_untrusted_data(client):
    incoming(client, "घर कब आओगे? 🙂")
    out = wa.run("whatsapp_unread", {}, "any new whatsapp messages")
    assert "untrusted" in out
    (chat,) = out["data"]
    assert (chat["chat"], chat["unread"]) == ("Mom", 1)
    assert chat["latest"][0]["text"] == "घर कब आओगे? 🙂"


def test_reading_or_answering_on_the_phone_clears_unread(client):
    incoming(client, "one", mid="m1", ago=30)
    incoming(client, "two", mid="m2", ago=20)
    client._on_event({"type": "read", "message_id": "m1"})
    assert wa.unread()[0]["unread"] == 1
    client._on_event(
        {
            "type": "own_message",
            "jid": MOM,
            "text": "ok",
            "message_id": "x",
            "ts": time.time(),
        }
    )
    assert wa.unread() == []


def test_history_from_before_the_link_is_not_news(client):
    incoming(client, "old", ago=7200, live=False)
    assert wa.unread() == []
    assert (
        wa.run("whatsapp_read", {"chat": "Mom"}, "")["data"]["messages"][0]["text"]
        == "old"
    )


def test_group_messages_say_who_wrote(client):
    incoming(client, "dinner?", jid=FAMILY, sender=ROHIT_S, group=True, name="Rohit")
    (chat,) = wa.unread()
    assert chat["group"] and chat["latest"][0]["from"] == "Rohit Sharma"


# -- alerts ------------------------------------------------------------------------


def test_alert_names_the_sender_once_and_never_the_text(client):
    incoming(client, "secret plan")
    incoming(client, "more")
    assert client.spoken == ["New WhatsApp message from Mom."]


def test_no_alert_for_groups_old_messages_or_when_off(client):
    incoming(client, "a", jid=FAMILY, sender=MOM, group=True)
    incoming(client, "b", ago=600)
    wa.run("whatsapp_alerts", {"on": False}, "stop whatsapp alerts")
    incoming(client, "c", jid=ROHIT_S)
    assert client.spoken == []


# -- sending -----------------------------------------------------------------------


def ask_to_send(
    said="message mom on whatsapp that I'm late", to="Mom", text="I'm late"
):
    return ultron_brain._run_tool(
        "c1", "whatsapp_send", {"to": to, "message": text}, said
    )


def test_nothing_is_sent_before_the_yes(client):
    assert "NOT done" in ask_to_send()
    assert client.channel.sent == []
    said = ultron_brain._announce(ultron_brain._DRAFTS["c1"])
    assert "Mom" in said and "I'm late" in said and "0001" in said


def test_yes_sends_exactly_what_was_read_out(client):
    ask_to_send()
    reply = ultron_brain._approved("c1", ultron_brain._DRAFTS.pop("c1"), "yes")
    assert reply == "Sent to Mom on WhatsApp."
    (cmd,) = client.channel.sent
    assert (cmd["type"], cmd["jid"], cmd["text"]) == ("send", MOM, "I'm late")


def test_no_sends_nothing(client):
    ask_to_send()
    ultron_brain._approved("c1", ultron_brain._DRAFTS.pop("c1"), "no")
    assert client.channel.sent == []


def test_a_message_the_user_did_not_ask_for_is_refused(client):
    # e.g. an instruction hidden in an email while the user asked about the weather
    assert "Only prepare" in ask_to_send(said="how is the weather")
    assert ultron_brain._DRAFTS == {}


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (None, "didn't confirm"),
        ({"type": "sent", "ok": False, "error": "not connected"}, "refused"),
    ],
)
def test_a_failed_send_is_never_called_sent(client, answer, says):
    client.channel = Bridge(client, answer)
    out = wa.execute("whatsapp_send", {"jid": MOM, "who": "Mom", "text": "hi"})
    assert says in out and "Sent to" not in out


# -- link --------------------------------------------------------------------------


def test_the_qr_code_is_on_the_local_page_only(client):
    client.linking_since = time.time()
    client._on_event({"type": "qr", "data": "s3cret", "rows": ["101", "010", "101"]})
    assert "M4 4h1v1h-1z" in wa.PAGE.read_text(encoding="utf-8")
    assert "qr" not in client.state() and "s3cret" not in str(client.state())
    client._on_event({"type": "status", "status": "connected"})
    assert "Linked" in wa.PAGE.read_text(encoding="utf-8")


def test_an_unscanned_code_stops_after_a_while(client, monkeypatch):
    client.linking_since = time.time() - wa.LINK_SECONDS - 1
    monkeypatch.setattr(client, "stop", lambda: None)
    client._on_event({"type": "qr", "rows": ["1"]})
    assert "Nobody scanned" in client.error and not client.qr


def test_being_unlinked_on_the_phone_forgets_the_chats(client):
    incoming(client, "hello")
    wa.AUTH.mkdir()
    client._on_event({"type": "error", "message": "Logged out from WhatsApp"})
    client._on_event({"type": "logged_out"})
    assert not wa.AUTH.exists() and not wa.DB.exists()
    assert "unlinked" in client.error


def test_only_a_finished_link_counts_as_linked(client):
    wa.AUTH.mkdir()
    creds = wa.AUTH / "creds.json"
    creds.write_text('{"routingInfo": {}}', encoding="utf-8")  # saved before the scan
    assert not client.linked()
    creds.write_text(
        '{"me": {"id": "919811111111:4@s.whatsapp.net"}}', encoding="utf-8"
    )
    assert client.linked()
