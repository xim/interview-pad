import base64
import gc
import gzip
import time

import anyio
import httpx2
import pytest
from starlette.testclient import TestClient

from pycrdt import (
    Awareness,
    Doc,
    Map,
    Text,
    YMessageType,
    YSyncMessageType,
    create_awareness_message,
    create_sync_message,
    create_update_message,
    handle_sync_message,
    read_message,
)
from starlette.websockets import WebSocketDisconnect

from app import ROOM_CLOSED, ROOM_ID, TEMPLATES, Room, TOKEN_COOKIE, TOKEN_HEADER, create_app


@pytest.fixture
def app():
    return create_app(password="pw", secure_cookies=False)


@pytest.fixture
def interviewer(app):
    c = TestClient(app)
    r = c.post("/api/login", json={"password": "pw"})
    assert r.status_code == 200
    c.headers[TOKEN_HEADER] = r.cookies[TOKEN_COOKIE]
    c.room = r.json()["room"]
    return c


def ws(room: str) -> str:
    return f"/ws/{room}"


def join(app, room: str, name: str = "Ada", admit_by: TestClient | None = None) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/join", json={"name": name, "room": room})
    assert r.status_code == 200
    c.headers[TOKEN_HEADER] = r.cookies[TOKEN_COOKIE]
    if admit_by:
        pid = next(p["id"] for p in admit_by.get("/api/pending").json() if p["name"] == name)
        admit_by.post(f"/api/admit/{pid}", json={"admit": True})
    return c


def test_login(app):
    c = TestClient(app)
    assert c.post("/api/login", json={"password": "nope"}).status_code == 401
    assert c.get("/api/me").status_code == 401
    room = c.post("/api/login", json={"password": "pw"}).json()["room"]
    assert ROOM_ID.fullmatch(room)
    me = {"name": "Interviewer", "role": "interviewer", "status": "admitted", "room": room}
    me |= {"time_limit": 10, "invite_url": ""}
    assert c.get("/api/me").json() == me


def test_time_limit_from_env(monkeypatch):
    monkeypatch.setenv("RUN_TIME_LIMIT", "2.5")
    assert TestClient(create_app(password="pw")).post("/api/login", json={"password": "pw"}).json()["time_limit"] == 2.5


def test_invite_url_from_env(monkeypatch):
    monkeypatch.setenv("INVITE_URL", "https://example.com/pad")
    r = TestClient(create_app(password="pw")).post("/api/login", json={"password": "pw"})
    assert r.json()["invite_url"] == "https://example.com/pad"


@pytest.mark.parametrize("name, expected", [(" Grace ", "Grace"), ("", "Interviewer"), (None, "Interviewer")])
def test_login_name(app, name, expected):
    r = TestClient(app).post("/api/login", json={"password": "pw", "name": name})
    assert r.json()["name"] == expected


def test_login_name_too_long(app):
    assert TestClient(app).post("/api/login", json={"password": "pw", "name": "x" * 41}).status_code == 400


@pytest.mark.parametrize("body", [{}, {"password": 1}, [], "x"])
def test_login_bad_body(app, body):
    assert TestClient(app).post("/api/login", json=body).status_code in (400, 401)


def test_login_invalid_json(app):
    assert TestClient(app).post("/api/login", content=b"{").status_code == 400


def test_cross_origin_isolation_headers(app):
    r = TestClient(app).get("/api/me")
    assert r.headers["cross-origin-opener-policy"] == "same-origin"
    assert r.headers["cross-origin-embedder-policy"] == "require-corp"


@pytest.fixture
def static(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "a-123.js").write_text("plain")
    (tmp_path / "assets" / "a-123.js.br").write_bytes(b"brotli")
    (tmp_path / "assets" / "a-123.js.gz").write_bytes(gzip.compress(b"from gz"))
    (tmp_path / "index.html").write_text("<html>")
    return TestClient(create_app(password="pw", secure_cookies=False, static_dir=tmp_path))


# httpx decodes gzip itself; without the brotli package it passes br through as-is
@pytest.mark.parametrize("accept, body, encoding", [("br, gzip", b"brotli", "br"), ("gzip", b"from gz", "gzip"), ("identity", b"plain", None)])
def test_static_precompressed(static, accept, body, encoding):
    r = static.get("/assets/a-123.js", headers={"accept-encoding": accept})
    assert r.headers.get("content-encoding") == encoding
    assert r.headers["content-type"].startswith("text/javascript")
    assert r.content == body


def test_static_caching(static):
    assert static.get("/assets/a-123.js").headers["cache-control"] == "public, max-age=31536000, immutable"
    assert static.get("/").headers["cache-control"] == "no-cache"
    assert static.get("/index.html").headers["cache-control"] == "no-cache"


def test_static_room_page(static):
    assert static.get("/" + "a" * 22).text == "<html>"
    assert static.get("/" + "a" * 21).status_code == 404


def test_cookie_secure_by_default():
    r = TestClient(create_app(password="pw")).post("/api/login", json={"password": "pw"})
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie


@pytest.mark.parametrize("name", ["", "   ", "x" * 41, None, 5])
def test_join_bad_name(app, name):
    assert TestClient(app).post("/api/join", json={"name": name}).status_code == 400


@pytest.mark.parametrize("admit, status", [(True, "admitted"), (False, "denied")])
def test_admit_flow(app, interviewer, admit, status):
    cand = TestClient(app)
    r = cand.post("/api/join", json={"name": " Ada ", "room": interviewer.room})
    assert r.json().items() >= {"name": "Ada", "role": "candidate", "status": "pending", "room": interviewer.room}.items()
    pending = interviewer.get("/api/pending").json()
    assert [p["name"] for p in pending] == ["Ada"]
    assert interviewer.post(f"/api/admit/{pending[0]['id']}", json={"admit": admit}).status_code == 200
    assert cand.get("/api/me").json()["status"] == status
    assert interviewer.get("/api/pending").json() == []
    # decided sessions can't be re-decided
    assert interviewer.post(f"/api/admit/{pending[0]['id']}", json={"admit": True}).status_code == 404


@pytest.mark.parametrize("room", [None, 5, "a" * 22])
def test_join_unknown_room(app, room):
    r = TestClient(app).post("/api/join", json={"name": "Ada", "room": room})
    assert r.status_code == 404 and "expired" in r.text


def test_rooms_are_separate(app, interviewer):
    other = TestClient(app)
    other.headers[TOKEN_HEADER] = other.post("/api/login", json={"password": "pw"}).cookies[TOKEN_COOKIE]
    assert other.get("/api/me").json()["room"] != interviewer.room
    cand = join(app, interviewer.room)
    assert other.get("/api/pending").json() == []
    pid = interviewer.get("/api/pending").json()[0]["id"]
    assert other.post(f"/api/admit/{pid}", json={"admit": True}).status_code == 404
    other.post("/api/end")
    assert cand.get("/api/me").json()["status"] == "pending"
    interviewer.post(f"/api/admit/{pid}", json={"admit": True})
    with cand:
        with pytest.raises(WebSocketDisconnect):
            cand.websocket_connect(ws(other.get("/api/me").json()["room"])).__enter__()
        with cand.websocket_connect(ws(interviewer.room)) as w:
            sync_doc(w)


@pytest.mark.anyio
async def test_pending_long_poll():
    app = create_app(password="pw", secure_cookies=False, long_poll=5)
    client = lambda: httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")
    async with client() as iv, client() as cand:
        r = await iv.post("/api/login", json={"password": "pw"})
        login = r.json()
        iv.headers[TOKEN_HEADER] = r.cookies[TOKEN_COOKIE]

        async def join_later():
            await anyio.sleep(0.3)
            await cand.post("/api/join", json={"name": "Ada", "room": login["room"]})

        async with anyio.create_task_group() as tg:
            tg.start_soon(join_later)
            start = time.monotonic()
            pending = (await iv.get("/api/pending", params={"known": ""})).json()
        assert [p["name"] for p in pending] == ["Ada"]
        assert 0.3 <= time.monotonic() - start < 2  # answered on the join, not the timeout
        assert (await iv.get("/api/pending", params={"known": "stale"})).json() == pending  # differs: at once


def test_pending_long_poll_times_out():
    app = create_app(password="pw", secure_cookies=False, long_poll=0.3)
    iv = TestClient(app)
    iv.headers[TOKEN_HEADER] = iv.post("/api/login", json={"password": "pw"}).cookies[TOKEN_COOKIE]
    start = time.monotonic()
    assert iv.get("/api/pending", params={"known": ""}).json() == []
    assert time.monotonic() - start >= 0.3


def test_pending_limit(app, interviewer):
    from app import MAX_PENDING

    for i in range(MAX_PENDING):
        join(app, interviewer.room, f"c{i}")
    assert TestClient(app).post("/api/join", json={"name": "late", "room": interviewer.room}).status_code == 429
    other = TestClient(app).post("/api/login", json={"password": "pw"}).json()["room"]
    join(app, other, "elsewhere")  # the limit is per room


def test_candidate_cannot_admit(app, interviewer):
    cand = join(app, interviewer.room)
    assert cand.get("/api/pending").status_code == 403
    pid = interviewer.get("/api/pending").json()[0]["id"]
    assert cand.post(f"/api/admit/{pid}", json={"admit": True}).status_code == 403
    assert TestClient(app).get("/api/pending").status_code == 403


def test_admit_bad_body(app, interviewer):
    join(app, interviewer.room)
    pid = interviewer.get("/api/pending").json()[0]["id"]
    assert interviewer.post(f"/api/admit/{pid}", json={"admit": "yes"}).status_code == 400


def test_end_requires_interviewer(app, interviewer):
    assert join(app, interviewer.room).post("/api/end").status_code == 403


def test_end_kicks_candidates(app, interviewer):
    with join(app, interviewer.room, admit_by=interviewer) as cand:
        with cand.websocket_connect(ws(interviewer.room)) as w:
            sync_doc(w)
            assert interviewer.post("/api/end").status_code == 200
            with pytest.raises(WebSocketDisconnect):
                while True:
                    w.receive_bytes()
        assert cand.get("/api/me").json()["status"] == "ended"
        with pytest.raises(WebSocketDisconnect):
            cand.websocket_connect(ws(interviewer.room)).__enter__()
        assert interviewer.get("/api/me").json()["status"] == "admitted"


def test_interviewer_leaving_drops_room(app, interviewer):
    with join(app, interviewer.room, admit_by=interviewer) as cand:
        waiting = join(app, interviewer.room, "Bo")
        with cand.websocket_connect(ws(interviewer.room)) as w:
            sync_doc(w)
            assert interviewer.post("/api/logout").status_code == 200
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    w.receive_bytes()
            assert closed.value.code == ROOM_CLOSED
        for c in (interviewer, cand, waiting):
            assert c.get("/api/me").status_code == 401
        assert TestClient(app).post("/api/join", json={"name": "Cy", "room": interviewer.room}).status_code == 404


def test_candidate_leaving_keeps_room(app, interviewer):
    cand = join(app, interviewer.room, admit_by=interviewer)
    assert cand.post("/api/logout").status_code == 200
    assert interviewer.get("/api/me").status_code == 200
    join(app, interviewer.room, "Bo")


def test_idle_room_is_dropped():
    app = create_app(password="pw", secure_cookies=False, idle_clear=0.2)
    with TestClient(app) as iv:
        room = iv.post("/api/login", json={"password": "pw"}).json()["room"]
        cand = join(app, room)
        with iv.websocket_connect(ws(room)) as w:
            sync_doc(w)
            time.sleep(0.3)  # past the countdown from login, which connecting cancelled
        time.sleep(0.1)
        with iv.websocket_connect(ws(room)) as w:
            sync_doc(w)
            time.sleep(0.3)  # past the countdown from the first disconnect, which reconnecting cancelled
            assert iv.get("/api/me").status_code == 200
        time.sleep(0.4)
        assert iv.get("/api/me").status_code == 401
        assert cand.get("/api/me").status_code == 401
        assert TestClient(app).post("/api/join", json={"name": "Bo", "room": room}).status_code == 404


def test_unused_room_is_dropped():
    app = create_app(password="pw", secure_cookies=False, idle_clear=0.2)
    with TestClient(app) as iv:
        iv.post("/api/login", json={"password": "pw"})
        time.sleep(0.4)
        assert iv.get("/api/me").status_code == 401


def sync_doc(ws, doc: Doc | None = None) -> Doc:
    doc = doc or Doc()
    ws.send_bytes(create_sync_message(doc))
    while True:
        msg = ws.receive_bytes()
        if msg[0] == YMessageType.SYNC and msg[1] == YSyncMessageType.SYNC_STEP1:
            ws.send_bytes(handle_sync_message(msg[1:], doc))  # as y-websocket does: what the server lacks
        elif msg[0] == YMessageType.SYNC and msg[1] == YSyncMessageType.SYNC_STEP2:
            handle_sync_message(msg[1:], doc)
            return doc


def test_inactive_room_is_closed():
    app = create_app(password="pw", secure_cookies=False, room_idle=0.5)
    with TestClient(app) as iv:
        room = iv.post("/api/login", json={"password": "pw"}).json()["room"]
        mine = Awareness(Doc())

        def cursor(w, state):  # setting the same state again is a heartbeat
            mine.set_local_state(state)
            w.send_bytes(create_awareness_message(mine.encode_awareness_update([mine.client_id])))

        with iv.websocket_connect(ws(room)) as w:
            doc = sync_doc(w)
            cursor(w, {"cursor": 1})
            time.sleep(0.3)
            before = doc.get_state()
            doc.get("output", type=Text).insert(0, "x")
            w.send_bytes(create_update_message(doc.get_update(before)))
            time.sleep(0.3)  # past the countdown from login, which the edit restarted
            cursor(w, {"cursor": 2})
            time.sleep(0.3)  # past the edit's countdown, which the cursor move restarted
            assert iv.get("/api/me").status_code == 200
            cursor(w, {"cursor": 2})
            last_active = time.monotonic() - 0.3
        with iv.websocket_connect(ws(room)) as w:  # reconnecting, and re-sending its state, isn't activity
            sync_doc(w, doc)
            cursor(w, {"cursor": 2})
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    w.receive_bytes()
            assert closed.value.code == ROOM_CLOSED
            assert time.monotonic() - last_active < 0.7  # 0.5 after the cursor move, not after the heartbeat
        assert iv.get("/api/me").status_code == 401


def test_ws_requires_admitted(app, interviewer):
    with TestClient(app) as c:
        with pytest.raises(WebSocketDisconnect):
            c.websocket_connect(ws(interviewer.room)).__enter__()
        c.post("/api/join", json={"name": "Ada", "room": interviewer.room})
        with pytest.raises(WebSocketDisconnect):
            c.websocket_connect(ws(interviewer.room)).__enter__()


def test_ws_sync_seeded_doc(app):
    with TestClient(app) as c:
        room = c.post("/api/login", json={"password": "pw"}).json()["room"]
        with c.websocket_connect(ws(room)) as w:
            doc = sync_doc(w)
        assert str(doc.get("code:python", type=Text)) == TEMPLATES["python"]
        assert doc.get("state", type=Map)["lang"] == "cpp"


def test_demo_is_seeded_doc_without_session(app):
    c = TestClient(app)
    r = c.get("/api/demo")
    assert r.json().items() >= {"name": "Demo", "role": "demo", "status": "admitted", "room": ""}.items()
    assert not r.cookies
    doc = Doc()
    doc.apply_update(base64.b64decode(r.json()["doc"]))
    assert str(doc.get("code:python", type=Text)) == TEMPLATES["python"]
    assert doc.get("state", type=Map)["lang"] == "cpp"


def test_logout(app):
    c = TestClient(app)
    token = c.post("/api/login", json={"password": "pw"}).cookies[TOKEN_COOKIE]
    assert c.get("/api/me").status_code == 200
    assert c.post("/api/logout").status_code == 403  # the cookie alone isn't enough
    assert c.post("/api/logout", headers={TOKEN_HEADER: token}).status_code == 200
    assert c.get("/api/me").status_code == 401


def test_cookie_without_token_cannot_act(app, interviewer):
    """What code run in the interviewer's browser (in a worker: cookie, but no token) could try."""
    join(app, interviewer.room)
    pid = interviewer.get("/api/pending").json()[0]["id"]
    bare = TestClient(app, cookies=interviewer.cookies)
    assert bare.get("/api/me").status_code == 200
    assert bare.get("/api/pending").status_code == 403
    assert bare.post(f"/api/admit/{pid}", json={"admit": True}).status_code == 403
    assert bare.post("/api/end").status_code == 403
    assert bare.post("/api/logout").status_code == 403
    # nor replace the session (Set-Cookie would overwrite the interviewer's)
    assert bare.post("/api/login", json={"password": "pw"}).status_code == 403
    assert bare.post("/api/join", json={"name": "x", "room": interviewer.room}).status_code == 403
    # with the token, the page may still start a new session
    assert interviewer.post("/api/login", json={"password": "pw"}).status_code == 200


def receive_awareness(ws, into: Awareness) -> None:
    while True:
        msg = ws.receive_bytes()
        if msg[0] == YMessageType.AWARENESS:
            into.apply_awareness_update(read_message(msg[1:]), "test")
            return


def test_awareness_relayed_and_dropped_on_disconnect(app, interviewer):
    with join(app, interviewer.room, "A", admit_by=interviewer) as a, join(app, interviewer.room, "B", admit_by=interviewer) as b:
        with b.websocket_connect(ws(interviewer.room)) as wb:
            seen = Awareness(Doc())
            with a.websocket_connect(ws(interviewer.room)) as wa:
                mine = Awareness(Doc())
                mine.set_local_state({"user": {"name": "A"}})
                wa.send_bytes(create_awareness_message(mine.encode_awareness_update([mine.client_id])))
                receive_awareness(wb, seen)
                assert seen.states[mine.client_id] == {"user": {"name": "A"}}
            receive_awareness(wb, seen)  # A's socket closed: the server announces A left
            assert mine.client_id not in seen.states
            assert not any(mine.client_id in r.awareness.meta for r in live(Room))


def live(cls) -> list:
    gc.collect()
    return [o for o in gc.get_objects() if isinstance(o, cls)]


def test_dropped_room_is_freed(app, interviewer):
    rooms = len(live(Room))
    interviewer.post("/api/logout")
    assert len(live(Room)) == rooms - 1
