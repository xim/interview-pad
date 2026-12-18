import asyncio
import base64
import contextlib
import logging
import mimetypes
import os
import re
import secrets
import stat
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path

from pycrdt import (
    Awareness,
    Doc,
    Map,
    Text,
    YMessageType,
    create_awareness_message,
    create_sync_message,
    create_update_message,
    handle_sync_message,
    read_message,
)
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket

log = logging.getLogger("uvicorn.error")

COOKIE = "session"
# Code run by a participant's browser (in a worker) sends their cookies too, but can't read this token's cookie (workers
# have no document.cookie): its header is required for acting on someone's behalf (admit, end, logout, list requests).
TOKEN_COOKIE = "token"
TOKEN_HEADER = "x-pad-token"
MAX_NAME = 40
MAX_PENDING = 10  # per room: anyone with its link can ask to join
IDLE_CLEAR_S = 900  # a room and its sessions are dropped after this long with nobody connected
ROOM_IDLE_S = 3 * 3600  # a room is closed after this long with no edits or cursor moves
LONG_POLL_S = 25  # under common proxy timeouts (Google Cloud's load balancer: 30 s; nginx, Apache, AWS: 60 s)
STATIC_DIR = os.environ.get("STATIC_DIR", Path(__file__).parent.parent / "web" / "dist")
ROOM_CLOSED = 4404  # websocket close code: the interviewer left or it went idle, so the room is gone (4400-4499: final)
ROOM_ID = re.compile(r"[A-Za-z0-9_-]{22}")  # secrets.token_urlsafe(16); the page is served at /<id>

TEMPLATES = {
    "c": """#include <stdio.h>

int main(int, char *[]) {
    printf("Hello from %s\\n", "C");
}
""",
    "cpp": """#include <iostream>
#include <string>

std::string greet(std::string const & name) {
    return "Hello from " + name;
}

int main(int, char *[]) {
    std::cout << greet("C++") << '\\n';
}
""",
    "python": """def greet(name: str) -> str:
    return f"Hello from {name}"


print(greet("Python"))
""",
    "ts": """function greet(name: string): string {
    return `Hello from ${name}`;
}

console.log(greet("TypeScript"));
""",
}


# Cross-origin isolation enables SharedArrayBuffer, which the threaded clangd build needs.
ISOLATION_HEADERS = [(b"cross-origin-opener-policy", b"same-origin"), (b"cross-origin-embedder-policy", b"require-corp")]


class CrossOriginIsolation:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_isolated(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *ISOLATION_HEADERS]}
            await send(message)

        await self.app(scope, receive, send_isolated)


class Static(StaticFiles):
    """Serves the build's precompressed siblings (.br/.gz, from web/scripts/precompress.mjs) when accepted, and sets
    caching: content-hashed assets/ forever, everything else revalidated, so a rebuild never mixes old and new."""

    ENCODINGS = (("br", ".br"), ("gzip", ".gz"))

    async def get_response(self, path: str, scope) -> Response:
        if ROOM_ID.fullmatch(path):
            path = "index.html"
        accepted = Headers(scope=scope).get("accept-encoding", "")
        response = None
        for encoding, suffix in self.ENCODINGS:
            if encoding not in accepted:
                continue
            full_path, stat_result = await run_in_threadpool(self.lookup_path, path + suffix)
            if stat_result and stat.S_ISREG(stat_result.st_mode):
                response = self.file_response(full_path, stat_result, scope)
                media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
                response.headers["content-type"] = media_type + ("; charset=utf-8" if media_type.startswith("text/") else "")
                response.headers["content-encoding"] = encoding
                break
        response = response or await super().get_response(path, scope)
        response.headers["vary"] = "Accept-Encoding"
        response.headers["cache-control"] = "public, max-age=31536000, immutable" if path.startswith("assets/") else "no-cache"
        return response


class Room:
    """The shared Y.Doc, served with the y-websocket protocol: sync steps and updates for the document, awareness
    (cursors, names) relayed between clients and dropped when a client's socket closes."""

    def __init__(self, doc: Doc):
        self.doc = doc
        self.awareness = Awareness(doc)
        self.awareness.set_local_state(None)  # the server isn't a participant
        self.clients: dict[WebSocket, tuple[asyncio.Queue, set[int]]] = {}  # socket -> (send queue, awareness ids)
        self.idle_timer: asyncio.TimerHandle | None = None
        self.active_at = time.monotonic()
        # the doc holds its observers on the Rust side, out of the cycle collector's sight: a strong ref leaks the room
        room = weakref.ref(self)
        doc.observe(lambda event: room()._updated(event.update))
        self.awareness.observe(self._track)

    def _updated(self, update: bytes) -> None:
        self.active_at = time.monotonic()
        self.broadcast(create_update_message(update))

    def _track(self, topic: str, event) -> None:
        changes, origin = event
        if topic == "update" and origin in self.clients:
            self.clients[origin][1].update(changes["added"], changes["updated"])
        # "update" includes heartbeats. Joins don't count: clients reconnect hourly behind Cloud Run.
        if topic == "change" and origin in self.clients and changes["updated"]:
            self.active_at = time.monotonic()

    def broadcast(self, message: bytes, exclude: WebSocket | None = None) -> None:
        for ws, (queue, _) in self.clients.items():
            if ws is not exclude:
                queue.put_nowait(message)

    async def serve(self, ws: WebSocket) -> None:
        queue: asyncio.Queue = asyncio.Queue()  # per client, so a slow one doesn't hold up the rest
        self.clients[ws] = (queue, set())

        async def send():
            while True:
                await ws.send_bytes(await queue.get())

        sender = asyncio.create_task(send())
        try:
            queue.put_nowait(create_sync_message(self.doc))
            if self.awareness.states:
                queue.put_nowait(create_awareness_message(self.awareness.encode_awareness_update(list(self.awareness.states))))
            async for message in ws.iter_bytes():
                if message[0] == YMessageType.SYNC:
                    if reply := handle_sync_message(message[1:], self.doc):  # updates are broadcast via doc.observe
                        queue.put_nowait(reply)
                elif message[0] == YMessageType.AWARENESS:
                    self.awareness.apply_awareness_update(read_message(message[1:]), ws)
                    self.broadcast(message, exclude=ws)
        finally:
            sender.cancel()
            ids = list(self.clients.pop(ws)[1])
            # a client can't announce leaving when it's kicked or its connection drops
            self.awareness.remove_awareness_states(ids, None)
            if ids:
                self.broadcast(create_awareness_message(self.awareness.encode_awareness_update(ids)))
            for id in ids:  # kept to order late updates, but the socket that sent them is gone
                self.awareness.meta.pop(id, None)


@dataclass
class Session:
    name: str
    role: str  # "interviewer" | "candidate"
    status: str  # "pending" | "admitted" | "denied" | "ended"
    room: str
    id: str = field(default_factory=lambda: secrets.token_urlsafe(8))
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32))


def create_app(
    password: str | None = None,
    secure_cookies: bool = True,
    static_dir=STATIC_DIR,
    idle_clear: float = IDLE_CLEAR_S,
    room_idle: float = ROOM_IDLE_S,
    long_poll: float = LONG_POLL_S,
) -> Starlette:
    if password is None:
        password = os.environ.get("INTERVIEWER_PASSWORD")
    if not password:
        password = secrets.token_urlsafe(12)
        log.warning("INTERVIEWER_PASSWORD not set, generated: %s", password)
    time_limit = float(os.environ.get("RUN_TIME_LIMIT", 10))  # seconds of execution per run, enforced by the runner
    invite_url = os.environ.get("INVITE_URL", "")  # e.g. a short link that redirects here; the room goes in #<id>

    sessions: dict[str, Session] = {}
    sockets: dict[str, set[WebSocket]] = {}  # session token -> open sync websockets
    def new_doc() -> Doc:
        doc = Doc()
        for lang, code in TEMPLATES.items():
            doc[f"code:{lang}"] = Text(code)
        doc["state"] = Map({"lang": "cpp"})
        doc["output"] = Text()
        return doc

    rooms: dict[str, Room] = {}  # room id -> room
    closing: set[asyncio.Task] = set()  # the loop holds tasks weakly
    pending_changed = asyncio.Event()

    def notify_pending() -> None:
        nonlocal pending_changed
        pending_changed.set()
        pending_changed = asyncio.Event()

    def open_room() -> str:
        rid = secrets.token_urlsafe(16)
        rooms[rid] = Room(new_doc())
        drop_when_idle(rid)
        close_when_idle(rid)
        return rid

    def drop_when_idle(rid: str) -> None:
        if timer := rooms[rid].idle_timer:
            timer.cancel()
        rooms[rid].idle_timer = asyncio.get_running_loop().call_later(idle_clear, drop_room, rid)

    def close_when_idle(rid: str) -> None:
        if (r := rooms.get(rid)) is None:
            return
        if (left := r.active_at + room_idle - time.monotonic()) > 0:
            asyncio.get_running_loop().call_later(left, close_when_idle, rid)
        else:
            task = asyncio.create_task(close_room(rid))
            closing.add(task)
            task.add_done_callback(closing.discard)

    async def close_room(rid: str) -> Room | None:
        if r := drop_room(rid):
            for websocket in list(r.clients):
                await websocket.close(ROOM_CLOSED)
        return r

    def drop_room(rid: str) -> Room | None:
        for token in [t for t, s in sessions.items() if s.room == rid]:
            del sessions[token]
        notify_pending()
        return rooms.pop(rid, None)

    def current(conn: HTTPConnection) -> Session | None:
        return sessions.get(conn.cookies.get(COOKIE, ""))

    async def ws(websocket: WebSocket):
        s = current(websocket)
        rid = websocket.path_params["room"]
        r = rooms.get(rid)
        if s is None or s.status != "admitted" or s.room != rid or r is None:
            await websocket.close(1008)
            return
        token = websocket.cookies[COOKIE]
        sockets.setdefault(token, set()).add(websocket)
        try:
            await websocket.accept()
            if r.idle_timer:
                r.idle_timer.cancel()
            await r.serve(websocket)
        finally:
            sockets[token].discard(websocket)
            if not sockets[token]:
                del sockets[token]
            if not r.clients and rid in rooms:
                drop_when_idle(rid)

    def has_token(request: Request, s: Session) -> bool:
        return secrets.compare_digest(request.headers.get(TOKEN_HEADER, "").encode(), s.csrf.encode())

    def require_interviewer(request: Request) -> Session:
        s = current(request)
        if s is None or s.role != "interviewer" or not has_token(request, s):
            raise HTTPException(403)
        return s

    def check_replace(request: Request) -> None:
        if (s := current(request)) and not has_token(request, s):
            raise HTTPException(403)

    async def json_body(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "expected object")
        return body

    def start_session(s: Session) -> Response:
        token = secrets.token_urlsafe(32)
        sessions[token] = s
        response = JSONResponse(me_json(s))
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=secure_cookies)
        response.set_cookie(TOKEN_COOKIE, s.csrf, samesite="strict", secure=secure_cookies)
        return response

    def me_json(s: Session) -> dict:
        return {
            "name": s.name,
            "role": s.role,
            "status": s.status,
            "room": s.room,
            "time_limit": time_limit,
            "invite_url": invite_url,
        }

    def parse_name(body: dict, default: str | None = None) -> str:
        name = body.get("name")
        name = (name.strip() if isinstance(name, str) else "") or default or ""
        if not 1 <= len(name) <= MAX_NAME:
            raise HTTPException(400, f"name must be 1-{MAX_NAME} characters")
        return name

    async def login(request: Request) -> Response:
        check_replace(request)
        body = await json_body(request)
        given = body.get("password")
        if not isinstance(given, str) or not secrets.compare_digest(given.encode(), password.encode()):
            raise HTTPException(401, "wrong password")
        return start_session(Session(parse_name(body, "Interviewer"), "interviewer", "admitted", open_room()))

    async def join(request: Request) -> Response:
        check_replace(request)
        body = await json_body(request)
        name = parse_name(body)
        rid = body.get("room")
        if not isinstance(rid, str) or rid not in rooms:
            raise HTTPException(404, "This interview link has expired or is invalid.")
        if sum(s.room == rid and s.status == "pending" for s in sessions.values()) >= MAX_PENDING:
            raise HTTPException(429, "Too many people are waiting to join. Try again later.")
        response = start_session(Session(name, "candidate", "pending", rid))
        notify_pending()
        return response

    async def logout(request: Request) -> Response:
        token = request.cookies.get(COOKIE, "")
        s = sessions.get(token)
        if s and not has_token(request, s):
            raise HTTPException(403)
        if s := sessions.pop(token, None):
            notify_pending()
            # an interviewer leaving takes the room, and everyone in it, along
            r = await close_room(s.room) if s.role != "candidate" else None
            if not r:
                for websocket in list(sockets.get(token, ())):
                    await websocket.close(1000)
        response = JSONResponse({})
        response.delete_cookie(COOKIE, httponly=True, samesite="strict", secure=secure_cookies)
        response.delete_cookie(TOKEN_COOKIE, samesite="strict", secure=secure_cookies)
        return response

    async def demo(request: Request) -> Response:
        """A solo pad runs in the browser alone: no session or room, just the seeded doc (base64 Yjs update)."""
        doc = base64.b64encode(new_doc().get_update()).decode()
        return JSONResponse({**me_json(Session("Demo", "demo", "admitted", "")), "doc": doc})

    async def me(request: Request) -> Response:
        s = current(request)
        if s is None:
            raise HTTPException(401)
        return JSONResponse(me_json(s))

    async def pending(request: Request) -> Response:
        """Answers once the ids differ from `known` (comma-separated), or after `long_poll` seconds."""
        rid = require_interviewer(request).room

        def listed() -> list[dict]:
            return [{"id": s.id, "name": s.name} for s in sessions.values() if s.room == rid and s.status == "pending"]

        if request.query_params.get("known") == ",".join(p["id"] for p in listed()):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(pending_changed.wait(), long_poll)
        return JSONResponse(listed())

    async def admit(request: Request) -> Response:
        rid = require_interviewer(request).room
        decision = (await json_body(request)).get("admit")
        if not isinstance(decision, bool):
            raise HTTPException(400, "admit must be a boolean")
        for s in sessions.values():
            if s.id == request.path_params["id"] and s.room == rid and s.status == "pending":
                s.status = "admitted" if decision else "denied"
                notify_pending()
                return JSONResponse(me_json(s))
        raise HTTPException(404)

    async def end(request: Request) -> Response:
        rid = require_interviewer(request).room
        for token, s in sessions.items():
            if s.room == rid and s.role == "candidate" and s.status in ("pending", "admitted"):
                s.status = "ended"
                notify_pending()
                for websocket in list(sockets.get(token, ())):
                    await websocket.close(1008)
        return JSONResponse({})

    return Starlette(
        routes=[
            Route("/api/login", login, methods=["POST"]),
            Route("/api/join", join, methods=["POST"]),
            Route("/api/me", me),
            Route("/api/pending", pending),
            Route("/api/admit/{id}", admit, methods=["POST"]),
            Route("/api/end", end, methods=["POST"]),
            Route("/api/demo", demo),
            Route("/api/logout", logout, methods=["POST"]),
            WebSocketRoute("/ws/{room}", ws),
            Mount("/", Static(directory=static_dir, html=True, check_dir=False)),
        ],
        middleware=[Middleware(CrossOriginIsolation)],
    )
