from tests.conftest import auth, messages, start_chat


def test_smoke(client, tokens):
    assert client.get("/healthz").json() == {"ok": True}
    chat = start_chat(client, tokens["a"], "hello")
    assert chat["mode"] == "waiting"
    msgs = messages(client, tokens["a"], chat["id"])
    assert [m["body"] for m in msgs] == ["hello"]
    r = client.get("/v1/inbox/conversations", headers=auth(tokens["agent1"]))
    assert r.status_code == 200, r.text
    assert r.json()[0]["display_name"] == "User 101"
