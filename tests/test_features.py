from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.core import office_hours
from app.core.config import Settings
from app.db.models import AgentStatus, Conversation, ConversationEvent
from app.modules.ai import safety
from app.modules.conversations.jobs import auto_close, requeue_away_agents
from tests.conftest import AGENT_1, PATIENT_A, auth, cid, messages, send, start_chat, wait_for

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _rt(client):
    return client.app.state.rt


def _exec(client, statement):
    async def run():
        async with _rt(client).sessionmaker() as session:
            await session.execute(statement)
            await session.commit()

    client.portal.call(run)


def _events(client, type_):
    async def run():
        async with _rt(client).sessionmaker() as session:
            return list((await session.scalars(select(ConversationEvent).where(ConversationEvent.type == type_))).all())

    return client.portal.call(run)


def test_upload_checks_type_from_bytes_and_size(client, tokens):
    chat = start_chat(client, tokens["a"], "photo of the label")
    url = f"/v1/conversations/{chat['id']}/attachments"
    bad = client.post(url, files={"file": ("label.png", b"MZ\x90\x00 not an image", "image/png")}, headers=auth(tokens["a"]))
    assert bad.status_code == 415
    _rt(client).settings.max_upload_bytes = 32
    big = client.post(url, files={"file": ("x.png", PNG, "image/png")}, headers=auth(tokens["a"]))
    assert big.status_code == 413
    _rt(client).settings.max_upload_bytes = 10_000
    ok = client.post(url, files={"file": ("../../etc/label.png", PNG, "application/octet-stream")}, headers=auth(tokens["a"]))
    assert ok.status_code == 201, ok.text
    att = ok.json()
    assert att["mime_type"] == "image/png" and att["filename"] == "label.png"
    # Another user cannot see it.
    assert client.get(f"/v1/attachments/{att['id']}", headers=auth(tokens["b"])).status_code == 404
    # Once scanned, the owner gets a short-lived link that works.
    link = wait_for(lambda: client.get(f"/v1/attachments/{att['id']}", headers=auth(tokens["a"])).json()["url"])
    path = link.split("http://testserver")[-1] if link.startswith("http") else link
    assert client.get(path).content == PNG
    assert client.get(path.replace("sig=", "sig=0")).status_code == 404
    # Attach it to a message.
    r = client.post(
        f"/v1/conversations/{chat['id']}/messages",
        json={"body": "", "client_message_id": cid(), "attachment_ids": [att["id"]]},
        headers=auth(tokens["a"]),
    )
    assert r.status_code == 201 and r.json()["message"]["attachments"][0]["id"] == att["id"]


def test_offline_customer_gets_alert_without_message_text(client, tokens, fake_laravel):
    chat = start_chat(client, tokens["a"], "hello")
    client.post(
        f"/v1/inbox/conversations/{chat['id']}/messages",
        json={"body": "Your PHI-laden reply", "client_message_id": cid()},
        headers=auth(tokens["agent1"]),
    )
    note = wait_for(lambda: fake_laravel.notifications)[0]
    assert note["user_id"] == PATIENT_A and note["template"] == "careline_new_reply"
    assert "PHI" not in str(note)


def test_no_alert_when_customer_already_read(client, tokens, fake_laravel):
    _rt(client).settings.offline_alert_delay_seconds = 0.5
    chat = start_chat(client, tokens["a"], "hello")
    r = client.post(
        f"/v1/inbox/conversations/{chat['id']}/messages", json={"body": "reply", "client_message_id": cid()}, headers=auth(tokens["agent1"])
    )
    client.post(f"/v1/conversations/{chat['id']}/read", json={"seq": r.json()["message"]["seq"]}, headers=auth(tokens["a"]))
    import time

    time.sleep(1.0)
    assert fake_laravel.notifications == []


def test_guest_resume_link_is_single_use(client, tokens, fake_laravel):
    guest = client.post("/v1/guests", json={"name": "Pat", "email": "pat@example.com"}).json()
    chat = start_chat(client, guest["token"], "question")
    client.post(
        f"/v1/inbox/conversations/{chat['id']}/messages",
        json={"body": "answer", "client_message_id": cid()},
        headers=auth(tokens["agent1"]),
    )
    note = wait_for(lambda: fake_laravel.notifications)[0]
    assert note["email"] == "pat@example.com" and "resume=" in note["link"]
    code = note["link"].split("resume=")[1]
    first = client.post("/v1/guests/resume", json={"code": code})
    assert first.status_code == 200
    assert client.post("/v1/guests/resume", json={"code": code}).status_code == 404
    new_token = first.json()["token"]
    assert [m["body"] for m in messages(client, new_token, chat["id"])] == ["question", "answer"]
    assert client.get("/v1/conversations", headers=auth(guest["token"])).status_code == 401  # old token replaced


def test_guest_honeypot_and_validation(client):
    assert client.post("/v1/guests", json={"name": "Bot", "email": "b@example.com", "website": "spam"}).status_code == 422
    assert client.post("/v1/guests", json={"name": "", "email": "not-an-email"}).status_code == 422


def test_auto_close_idle_pending_chat(client, tokens):
    chat = start_chat(client, tokens["a"], "hello")
    client.post(
        f"/v1/inbox/conversations/{chat['id']}/messages",
        json={"body": "Did that help?", "client_message_id": cid()},
        headers=auth(tokens["agent1"]),
    )
    assert client.post(f"/v1/inbox/conversations/{chat['id']}/pending", headers=auth(tokens["agent1"])).json()["mode"] == "pending"
    _exec(client, update(Conversation).values(last_message_at=datetime.utcnow() - timedelta(hours=72)))
    assert client.portal.call(auto_close, _rt(client)) == 1
    detail = client.get(f"/v1/conversations/{chat['id']}", headers=auth(tokens["a"])).json()
    assert detail["mode"] == "resolved"
    # Writing again reopens it for the team.
    send(client, tokens["a"], chat["id"], "actually no")
    assert client.get(f"/v1/conversations/{chat['id']}", headers=auth(tokens["a"])).json()["mode"] == "waiting"


def test_chats_go_back_to_queue_when_agent_disappears(client, tokens):
    chat = start_chat(client, tokens["a"], "hello")
    assert client.post(f"/v1/inbox/conversations/{chat['id']}/take-over", headers=auth(tokens["agent1"])).status_code == 200
    client.put("/v1/inbox/agents/me/status", json={"status": "online"}, headers=auth(tokens["agent1"]))
    assert client.portal.call(requeue_away_agents, _rt(client)) == 0  # still here
    _exec(client, update(AgentStatus).where(AgentStatus.user_id == AGENT_1).values(last_seen_at=datetime.utcnow() - timedelta(minutes=10)))
    assert client.portal.call(requeue_away_agents, _rt(client)) == 1
    detail = client.get(f"/v1/inbox/conversations/{chat['id']}", headers=auth(tokens["agent2"])).json()
    assert detail["mode"] == "waiting" and detail["assigned_to"] is None


def test_transfer_and_resolve_rules(client, tokens):
    chat = start_chat(client, tokens["a"], "hello")
    client.get("/v1/inbox/agents/me", headers=auth(tokens["agent2"]))  # agent 2 exists
    client.post(f"/v1/inbox/conversations/{chat['id']}/take-over", headers=auth(tokens["agent1"]))
    # Someone who does not own it cannot transfer or resolve it.
    assert (
        client.post(
            f"/v1/inbox/conversations/{chat['id']}/transfer", json={"to_agent_id": None}, headers=auth(tokens["agent2"])
        ).status_code
        == 409
    )
    assert client.post(f"/v1/inbox/conversations/{chat['id']}/resolve", headers=auth(tokens["agent2"])).status_code == 409
    r = client.post(f"/v1/inbox/conversations/{chat['id']}/transfer", json={"to_agent_id": 9002}, headers=auth(tokens["agent1"]))
    assert r.json()["assigned_to"] == 9002
    assert client.post(f"/v1/inbox/conversations/{chat['id']}/resolve", headers=auth(tokens["agent2"])).json()["mode"] == "resolved"
    types = [e.type for e in _events(client, "transferred")] + [e.type for e in _events(client, "resolved")]
    assert types == ["transferred", "resolved"]


def test_every_staff_view_is_recorded(client, tokens):
    chat = start_chat(client, tokens["a"], "hello")
    client.get(f"/v1/inbox/conversations/{chat['id']}", headers=auth(tokens["agent1"]))
    client.get(f"/v1/inbox/conversations/{chat['id']}/customer", headers=auth(tokens["agent1"]))
    assert len(_events(client, "viewed")) == 1
    assert len(_events(client, "customer_viewed")) == 1


def test_inbox_search_and_tags(client, tokens):
    chat = start_chat(client, tokens["a"], "my parcel never arrived")
    start_chat(client, tokens["b"], "password reset")
    found = client.get("/v1/inbox/search", params={"q": "parcel"}, headers=auth(tokens["agent1"])).json()
    assert [c["id"] for c in found] == [chat["id"]]
    client.put(f"/v1/inbox/conversations/{chat['id']}/tags", json={"tags": ["Shipping", "shipping"]}, headers=auth(tokens["agent1"]))
    tagged = client.get("/v1/inbox/conversations", params={"filter": "all", "tag": "shipping"}, headers=auth(tokens["agent1"])).json()
    assert [c["id"] for c in tagged] == [chat["id"]]


def test_status_endpoint(client):
    data = client.get("/v1/status").json()
    assert set(data) >= {"office_open", "next_open_at", "office_hours_text", "agents_online", "ai_enabled"}
    assert data["ai_enabled"] is False  # off by default until the BAA is confirmed


def test_office_hours_handles_time_zone():
    s = Settings(office_timezone="America/New_York", office_days=[0, 1, 2, 3, 4], office_open="09:00", office_close="17:00")
    monday_10am_ny = datetime(2026, 7, 6, 14, 0, tzinfo=timezone.utc)  # EDT = UTC-4
    assert office_hours.is_open(s, monday_10am_ny)
    saturday = datetime(2026, 7, 4, 14, 0, tzinfo=timezone.utc)
    assert not office_hours.is_open(s, saturday)
    assert office_hours.next_open(s, saturday) == datetime(2026, 7, 6, 13, 0, tzinfo=timezone.utc)
    winter = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)  # EST = UTC-5 -> 09:30
    assert office_hours.is_open(s, winter)


def test_safety_rules():
    assert safety.classify("I took too many pills").kind == "emergency"
    assert safety.classify("I want to die").kind == "crisis"
    assert safety.classify("what dose should I take").kind == "clinical"
    assert safety.classify("can I talk to a real person").kind == "human"
    assert safety.classify("I want a refund").kind == "sensitive"
    assert safety.classify("where is my order") is None
    assert "988" in safety.CRISIS_REPLY and "911" in safety.EMERGENCY_REPLY


def test_emergency_hands_over_and_alerts(client, tokens):
    from tests.conftest import enable_ai

    enable_ai(client, tokens["lead"])
    chat = start_chat(client, tokens["a"], "I have chest pain and can't breathe")
    ai = wait_for(lambda: [m for m in messages(client, tokens["a"], chat["id"]) if m["sender_type"] == "ai"])
    assert "911" in ai[0]["body"]
    detail = wait_for(
        lambda: (d := client.get(f"/v1/inbox/conversations/{chat['id']}", headers=auth(tokens["agent1"])).json())["mode"] == "waiting" and d
    )
    assert "urgent" in detail["tags"]


def test_any_ai_failure_hands_the_chat_to_people(client, tokens, monkeypatch):
    from app.modules.knowledge import service as kb
    from tests.conftest import enable_ai

    async def broken_search(*args, **kwargs):
        raise RuntimeError("search index missing")

    monkeypatch.setattr(kb, "search", broken_search)
    enable_ai(client, tokens["lead"])
    chat = start_chat(client, tokens["a"], "how do I reset my password?")
    detail = wait_for(
        lambda: (d := client.get(f"/v1/inbox/conversations/{chat['id']}", headers=auth(tokens["agent1"])).json())["mode"] == "waiting" and d
    )
    assert detail["mode"] == "waiting"
    ai = [m for m in messages(client, tokens["a"], chat["id"]) if m["sender_type"] == "ai"]
    assert ai and "support team" in ai[0]["body"]


def test_only_a_lead_can_force_a_takeover(client, tokens):
    chat = start_chat(client, tokens["a"], "hello")
    client.post(f"/v1/inbox/conversations/{chat['id']}/take-over", headers=auth(tokens["agent1"]))
    url = f"/v1/inbox/conversations/{chat['id']}/take-over?force=true"
    assert client.post(url, headers=auth(tokens["agent2"])).status_code == 409
    r = client.post(url, headers=auth(tokens["lead"]))
    assert r.status_code == 200 and r.json()["assigned_to"] == 9100
    forced = [e for e in _events(client, "taken_over") if e.details.get("forced")]
    assert len(forced) == 1 and forced[0].details["from_agent"] == AGENT_1


def test_stage_a_ai_only_drafts_for_staff(client, tokens):
    from tests.conftest import add_article, enable_ai

    add_article(client, tokens["lead"], "Return policy", "For safety, medication cannot be returned after it leaves the pharmacy.")
    enable_ai(client, tokens["lead"], auto_reply=False)
    chat = start_chat(client, tokens["a"], "can I return my medication?")
    detail = wait_for(
        lambda: (d := client.get(f"/v1/inbox/conversations/{chat['id']}", headers=auth(tokens["agent1"])).json())["mode"] == "waiting" and d
    )
    assert detail["mode"] == "waiting"
    # The customer got nothing from the AI...
    assert not [m for m in messages(client, tokens["a"], chat["id"]) if m["sender_type"] == "ai"]
    # ...and staff have the draft as an internal note.
    notes = client.get(f"/v1/inbox/conversations/{chat['id']}/messages", headers=auth(tokens["agent1"])).json()["notes"]
    assert any("NOT sent" in n["body"] and "cannot be returned" in n["body"] for n in notes)


def test_inbox_events_say_who_sent_the_message(client, tokens):
    """The inbox alerts staff to new customer messages, so the event must say who sent it."""
    chat = start_chat(client, tokens["a"], "hello")
    ticket = client.post("/v1/realtime/ticket", headers=auth(tokens["agent1"])).json()["ticket"]
    with client.websocket_connect(f"/v1/realtime?ticket={ticket}") as ws:
        assert ws.receive_json()["type"] == "ready"

        def event_for(seq):
            # Events arrive through the outbox, so earlier messages' events may still come first.
            while True:
                event = ws.receive_json()
                if event.get("type") == "inbox.updated" and event.get("conversation_id") == chat["id"] and event.get("message_seq") == seq:
                    return event

        r = send(client, tokens["a"], chat["id"], "are you there?")
        assert r.status_code == 201
        assert event_for(r.json()["message"]["seq"])["sender_type"] == "customer"

        r = client.post(
            f"/v1/inbox/conversations/{chat['id']}/messages",
            json={"body": "yes, here", "client_message_id": cid()},
            headers=auth(tokens["agent1"]),
        )
        assert r.status_code == 201
        assert event_for(r.json()["message"]["seq"])["sender_type"] == "agent"
