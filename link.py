"""Server side of the Cogito link v1.

Cogito, the AI-player mod for Minecraft, dials out to this WebSocket server and keeps the
connection open. The protocol is docs/link-protocol.md in the Cogito repository; the § numbers in
this file point there. This module speaks the wire protocol and keeps the state that must survive
a restart in SQLite. What an event means for AstrBot is decided by main.py, through the
``dispatch`` callback.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import sqlite3
import ssl
import time
from collections.abc import Callable
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

SUBPROTOCOL = "cogito.v1"
MCP_VERSION = "2025-06-18"
MAX_MESSAGE = 8 * 1024 * 1024  # our receive limit, declared to the mod as max_frame_bytes (§2.3)
INSTANCE_ID = re.compile(r"ci-[a-z0-9]{10}")  # §2.2
INIT_TIMEOUT = 40  # s; the initialize result waits on the game thread, which can be busy (§3)
OUTCOMES_KEPT = 4096  # goal ids whose outcome was handled, per instance (§5.5)

SCHEMA = """
CREATE TABLE IF NOT EXISTS instances (
    iid TEXT PRIMARY KEY, name TEXT, minecraft TEXT, mod_version TEXT, ack_seq INTEGER, seen_at REAL);
CREATE TABLE IF NOT EXISTS outcomes (iid TEXT, goal_id TEXT, at REAL, PRIMARY KEY (iid, goal_id));
CREATE TABLE IF NOT EXISTS goals (
    iid TEXT, ref TEXT, umo TEXT, text TEXT, via TEXT, goal_id TEXT, at REAL, ended INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (iid, ref));
CREATE TABLE IF NOT EXISTS bindings (umo TEXT PRIMARY KEY, iid TEXT NOT NULL, at REAL);
CREATE TABLE IF NOT EXISTS wakes (id INTEGER PRIMARY KEY AUTOINCREMENT, umo TEXT, iid TEXT, at REAL, text TEXT);
CREATE TABLE IF NOT EXISTS focus (
    umo TEXT PRIMARY KEY, iid TEXT, objective TEXT, note TEXT, paused TEXT, started REAL, run_since REAL,
    turns INTEGER NOT NULL DEFAULT 0, run_turns INTEGER NOT NULL DEFAULT 0, spent REAL NOT NULL DEFAULT 0,
    run_spent REAL NOT NULL DEFAULT 0, fails INTEGER NOT NULL DEFAULT 0, nudged INTEGER NOT NULL DEFAULT 0);
"""
FOCUS_FIELDS = {"objective", "note", "paused", "run_since", "turns", "run_turns", "spent", "run_spent", "fails", "nudged"}

# A binding to this pseudo instance waits for the next instance that connects.
ANY_INSTANCE = "*"


class CallFailed(Exception):
    """A tool call that did not produce a result.

    ``kind`` is Cogito's error.data.kind (§4.2) when the mod sent one, or one of ours:
    ``offline`` (no ready connection), ``disconnected`` (it closed before the reply) and
    ``timeout`` (no reply in time). After ``disconnected``, ``timeout`` or code -32603, a call
    that changes goals may still have taken effect.
    """

    def __init__(self, message: str, code: int | None = None, kind: str | None = None):
        super().__init__(message)
        self.code, self.kind = code, kind


def dig(value: Any, *keys: str) -> Any:
    """Nested dict lookup that yields None instead of raising."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def payload(result: dict) -> Any:
    """A CallToolResult's structuredContent, else the JSON (or text) of its text blocks (§4.1).

    isError results carry {"error", "message", "hint"?} in a text block.
    """
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    texts = [
        b["text"]
        for b in result.get("content") or []
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text


class Store:
    """SQLite state: acks, handled outcomes, goal owners, session bindings and pending wakes.

    Every method runs on the event loop thread. Writes are small, so sqlite3 is used directly.
    """

    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None)  # autocommit, plus tx() below
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.depth = 0

    def close(self) -> None:
        self.db.close()

    @contextlib.contextmanager
    def tx(self):
        """One transaction; nested uses join the outer one."""
        if self.depth:
            self.depth += 1
            try:
                yield
            finally:
                self.depth -= 1
            return
        self.db.execute("BEGIN")
        self.depth = 1
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")
        finally:
            self.depth = 0

    def _one(self, sql: str, *args: Any) -> sqlite3.Row | None:
        return self.db.execute(sql, args).fetchone()

    def _all(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    # Instances and acks.
    def instance(self, iid: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM instances WHERE iid = ?", iid)

    def instances(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM instances ORDER BY seen_at DESC")

    def save_instance(self, iid: str, name: str | None, minecraft: str | None, mod_version: str | None) -> None:
        self.db.execute(
            "INSERT INTO instances (iid, name, minecraft, mod_version, seen_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (iid) DO UPDATE SET name = excluded.name, minecraft = excluded.minecraft, "
            "mod_version = excluded.mod_version, seen_at = excluded.seen_at",
            (iid, name, minecraft, mod_version, time.time()),
        )

    def ack_seq(self, iid: str) -> int | None:
        row = self.instance(iid)
        return row["ack_seq"] if row is not None else None

    def set_ack(self, iid: str, seq: int) -> None:
        self.db.execute(
            "INSERT INTO instances (iid, ack_seq, seen_at) VALUES (?, ?, ?) ON CONFLICT (iid) DO UPDATE "
            "SET ack_seq = MAX(COALESCE(ack_seq, 0), excluded.ack_seq), seen_at = excluded.seen_at",
            (iid, seq, time.time()),
        )

    # Outcomes: each goal's outcome is handled once, by goal_id (§5.5).
    def claim_outcome(self, iid: str, goal_id: str) -> bool:
        """True if this outcome is new, and records it."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO outcomes (iid, goal_id, at) VALUES (?, ?, ?)", (iid, goal_id, time.time())
        )
        if cur.rowcount == 1:
            self.db.execute(
                "DELETE FROM outcomes WHERE iid = ? AND goal_id NOT IN "
                "(SELECT goal_id FROM outcomes WHERE iid = ? ORDER BY at DESC LIMIT ?)",
                (iid, iid, OUTCOMES_KEPT),
            )
            return True
        return False

    # Goals set through this plugin, with the session that set them.
    def remember_goal(self, iid: str, ref: str, umo: str, text: str, via: str) -> None:
        """``via`` is how the session set it: "tool" (its AI) or "command" (/mc goal)."""
        self.db.execute(
            "INSERT OR IGNORE INTO goals (iid, ref, umo, text, via, at) VALUES (?, ?, ?, ?, ?, ?)",
            (iid, ref, umo, text, via, time.time()),
        )

    def forget_goal(self, iid: str, ref: str) -> None:
        """set_goal ran and was refused (isError): no goal exists under this ref."""
        self.db.execute("DELETE FROM goals WHERE iid = ? AND ref = ? AND goal_id IS NULL", (iid, ref))

    def set_goal_id(self, iid: str, ref: str, goal_id: str) -> None:
        self.db.execute("UPDATE goals SET goal_id = ? WHERE iid = ? AND ref = ?", (goal_id, iid, ref))

    def goal_by_ref(self, iid: str, ref: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM goals WHERE iid = ? AND ref = ?", iid, ref)

    def open_goals(self, iid: str, before: float) -> list[sqlite3.Row]:
        """Goals of ours whose outcome has not arrived, remembered before ``before``."""
        return self._all("SELECT * FROM goals WHERE iid = ? AND ended = 0 AND at < ? ORDER BY at", iid, before)

    def end_goal(self, iid: str, ref: str) -> None:
        self.db.execute("UPDATE goals SET ended = 1 WHERE iid = ? AND ref = ?", (iid, ref))
        # Ended goals are kept a week, as long as Cogito keeps their records (§4.3).
        self.db.execute("DELETE FROM goals WHERE ended = 1 AND at < ?", (time.time() - 7 * 86400,))

    # Bindings: which session an instance's events go to.
    def binding(self, umo: str) -> str | None:
        row = self._one("SELECT iid FROM bindings WHERE umo = ?", umo)
        return row["iid"] if row is not None else None

    def bound_session(self, iid: str) -> str | None:
        row = self._one("SELECT umo FROM bindings WHERE iid = ?", iid)
        return row["umo"] if row is not None else None

    def waiting_sessions(self) -> list[str]:
        return [r["umo"] for r in self._all("SELECT umo FROM bindings WHERE iid = ? ORDER BY at DESC", ANY_INSTANCE)]

    def bind(self, umo: str, iid: str) -> None:
        with self.tx():
            if iid != ANY_INSTANCE:
                self.db.execute("DELETE FROM bindings WHERE iid = ?", (iid,))
            self.db.execute(
                "INSERT INTO bindings (umo, iid, at) VALUES (?, ?, ?) "
                "ON CONFLICT (umo) DO UPDATE SET iid = excluded.iid, at = excluded.at",
                (umo, iid, time.time()),
            )

    def unbind(self, umo: str) -> str | None:
        iid = self.binding(umo)
        self.db.execute("DELETE FROM bindings WHERE umo = ?", (umo,))
        return iid

    # Wakes not yet handed to AstrBot.
    def add_wake(self, umo: str, iid: str, text: str) -> None:
        self.db.execute("INSERT INTO wakes (umo, iid, at, text) VALUES (?, ?, ?, ?)", (umo, iid, time.time(), text))

    def wakes(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM wakes ORDER BY id")

    def drop_wakes(self, ids: list[int]) -> None:
        self.db.executemany("DELETE FROM wakes WHERE id = ?", [(i,) for i in ids])

    # Focus mode: a session whose AI keeps playing on its own, one row per session.
    def focus(self, umo: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM focus WHERE umo = ?", umo)

    def start_focus(self, umo: str, iid: str, objective: str) -> None:
        """A new focus run; a session already in focus mode keeps its totals and gets the new objective."""
        now = time.time()
        self.db.execute(
            "INSERT INTO focus (umo, iid, objective, started, run_since) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (umo) DO UPDATE SET iid = excluded.iid, objective = excluded.objective, paused = NULL, "
            "run_since = excluded.run_since, run_turns = 0, run_spent = 0, fails = 0, nudged = 0",
            (umo, iid, objective, now, now),
        )

    def update_focus(self, umo: str, **fields: Any) -> None:
        bad = set(fields) - FOCUS_FIELDS
        if bad:
            raise ValueError(f"unknown focus fields: {bad}")
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.db.execute(f"UPDATE focus SET {sets} WHERE umo = ?", (*fields.values(), umo))

    def end_focus(self, umo: str) -> sqlite3.Row | None:
        row = self.focus(umo)
        self.db.execute("DELETE FROM focus WHERE umo = ?", (umo,))
        return row


class Conn:
    """One WebSocket connection from one Cogito instance."""

    def __init__(self, hub: Hub, ws: ServerConnection, iid: str):
        self.hub, self.ws, self.iid = hub, ws, iid
        self.next_id = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.closed = self.ready = False
        self.info: dict = {}  # capabilities.experimental["cogito.link"] of the initialize result
        self.tools: set[str] = set()
        self.acked = hub.store.ack_seq(iid)
        self.started = time.time()
        self.checking: asyncio.Task | None = None
        self.closing: asyncio.Task | None = None

    @property
    def name(self) -> str:
        return self.info.get("name") or self.iid

    async def send(self, message: dict) -> None:
        with contextlib.suppress(ConnectionClosed):
            await self.ws.send(json.dumps(message, ensure_ascii=False))

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def request(self, method: str, params: dict, timeout: float) -> Any:
        """Return the result; raise CallFailed."""
        if self.closed:
            raise CallFailed(f"{self.iid} is disconnected", kind="disconnected")
        self.next_id += 1
        rid, reply = self.next_id, asyncio.get_running_loop().create_future()
        self.pending[rid] = reply  # registered before writing: the reply may beat send() back
        try:
            await self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return await asyncio.wait_for(reply, timeout)
        except TimeoutError:
            if method != "initialize":  # as in MCP, ask the mod to drop it (§4.1)
                await self.notify("notifications/cancelled", {"requestId": rid, "reason": "timeout"})
            raise CallFailed(f"no reply to {method} within {timeout:g} s", kind="timeout") from None
        finally:
            self.pending.pop(rid, None)

    async def read_loop(self) -> None:
        acker = asyncio.create_task(self.ack_loop())
        try:
            async for frame in self.ws:  # one frame at a time and in order; nothing slow in here (§9)
                try:
                    await self.on_frame(frame)
                except Exception:
                    self.hub.log.exception("cogito: %s: failed to handle a frame", self.iid)
        except ConnectionClosed:
            pass
        finally:
            self.closed = True
            acker.cancel()
            for reply in self.pending.values():
                if not reply.done():
                    reply.set_exception(CallFailed(f"{self.iid} disconnected", kind="disconnected"))

    async def on_frame(self, frame: str | bytes) -> None:
        try:
            msg = json.loads(frame)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            return
        method, rid = msg.get("method"), msg.get("id")
        if isinstance(method, str) and "id" in msg:  # Cogito never sends requests (§1)
            answer = {"result": {}} if method == "ping" else {"error": {"code": -32601, "message": "Method not found"}}
            await self.send({"jsonrpc": "2.0", "id": rid, **answer})
        elif method == "cogito/event" and isinstance(msg.get("params"), dict):
            await self.on_event(msg["params"])
        elif method is None and type(rid) is int and rid in self.pending and ("result" in msg or "error" in msg):
            reply = self.pending.pop(rid)
            if reply.done():
                return
            if "error" in msg:
                error = msg["error"]
                code, kind = dig(error, "code"), dig(error, "data", "kind")
                reply.set_exception(CallFailed(f"error {code}: {dig(error, 'message')}", code, kind))
            else:
                reply.set_result(msg["result"])

    async def on_event(self, event: dict) -> None:
        seq, kind = event.get("seq"), event.get("kind")
        if type(seq) is not int or not isinstance(kind, str):
            return
        store = self.hub.store
        known = store.ack_seq(self.iid)
        # Our ack_seq is saved with each event processed and sent at every handshake, so the mod
        # resends nothing at or below it; renumbered events start above it (§5.4). A seq at or
        # below it is therefore a repeat.
        if known is None or seq > known:
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            with store.tx():
                try:
                    if kind == "goal_end":
                        self.hub.outcome(self.iid, data, event)
                    else:
                        self.hub.dispatch(self.iid, kind, data, event)
                except Exception:  # a bad event must not stall the stream
                    self.hub.log.exception("cogito: %s: failed to process event %s (%s)", self.iid, seq, kind)
                store.set_ack(self.iid, seq)
            if kind == "gap" and (dig(data, "kinds") is None or "goal_end" in (dig(data, "kinds") or {})):
                self.check_later(time.time())  # outcomes may be among the lost events (§5.3)
        if event.get("durable") is True:  # durable events are acked at once, the rest once a second
            await self.send_ack()

    async def ack_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            await self.send_ack()

    async def send_ack(self) -> None:
        """cogito/ack is cumulative (§5.3)."""
        seq = self.hub.store.ack_seq(self.iid)
        if seq is not None and seq != self.acked:
            self.acked = seq
            await self.notify("cogito/ack", {"seq": seq})

    async def handshake(self) -> bool:
        caps = {"v": 1, "ack_seq": self.acked, "max_frame_bytes": MAX_MESSAGE}
        try:
            result = await self.request(
                "initialize",
                {
                    "protocolVersion": MCP_VERSION,
                    "capabilities": {"experimental": {"cogito.link": caps}},
                    "clientInfo": {"name": "astrbot_plugin_cogito", "version": self.hub.version},
                },
                INIT_TIMEOUT,
            )
        except CallFailed as exc:
            self.hub.log.warning("cogito: %s: initialize failed: %s", self.iid, exc)
            await self.ws.close(1011, "initialize failed")
            return False
        info = dig(result, "capabilities", "experimental", "cogito.link")
        if not isinstance(info, dict) or info.get("v") != 1:
            self.hub.log.warning("cogito: %s: no cogito.link v1 in the initialize result", self.iid)
            await self.ws.close(4010, "link protocol v1 required")
            return False
        self.info = info
        store = self.hub.store
        store.save_instance(self.iid, info.get("name"), info.get("minecraft"), info.get("mod_version"))
        unclear = self.reconcile(info.get("summary") if isinstance(info.get("summary"), dict) else {})
        await self.notify("notifications/initialized")
        try:
            listed = await self.request("tools/list", {}, 15)
            self.tools = {t["name"] for t in dig(listed, "tools") or [] if isinstance(dig(t, "name"), str)}
        except CallFailed as exc:
            self.hub.log.warning("cogito: %s: tools/list failed: %s", self.iid, exc)
        self.ready = True
        self.hub.log.info(
            "cogito: %s (%s) ready: Cogito %s, Minecraft %s, scopes %s",
            self.iid,
            info.get("name") or "no name",
            info.get("mod_version"),
            info.get("minecraft"),
            info.get("scopes"),
        )
        if unclear:
            self.check_later(self.started, unclear)
        return True

    def reconcile(self, summary: dict) -> list[str] | None:
        """§5.5 at the handshake. Returns the refs to ask get_goal about, or None for all of them."""
        if summary.get("unavailable") is True:
            return None
        store, settled = self.hub.store, set()
        with store.tx():
            for row in summary.get("ended") or []:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    settled.add(row.get("ref"))
                    self.hub.outcome(self.iid, {**row, "goal_id": row["id"]}, {"synthetic": "summary"})
        for row in summary.get("goals") or []:
            if isinstance(row, dict):
                settled.add(row.get("ref"))
        return [g["ref"] for g in store.open_goals(self.iid, self.started) if g["ref"] not in settled]

    def check_later(self, before: float, refs: list[str] | None = None) -> None:
        """Ask get_goal about goals of ours still waiting for an outcome, off the read loop."""
        if self.checking is None or self.checking.done():
            self.checking = asyncio.create_task(self.check(before, refs))

    async def check(self, before: float, refs: list[str] | None) -> None:
        store = self.hub.store
        rows = [g for g in store.open_goals(self.iid, before) if refs is None or g["ref"] in refs]
        for goal in rows:
            try:
                result = await self.hub.call(self.iid, "get_goal", {"ref": goal["ref"]}, deadline_ms=15000)
            except CallFailed:
                return  # offline again: the next handshake checks once more
            record = payload(result)
            error = dig(record, "error") if result.get("isError") is True else None
            with store.tx():
                if error == "not_found":
                    store.end_goal(self.iid, goal["ref"])
                    self.hub.dispatch(self.iid, "goal_lost", {"ref": goal["ref"], "text": goal["text"]}, {})
                elif isinstance(record, dict) and record.get("state") == "ended" and isinstance(record.get("id"), str):
                    self.hub.outcome(self.iid, {**record, "goal_id": record["id"]}, {"synthetic": "get_goal"})


class Hub:
    """The WebSocket server and every connection."""

    def __init__(
        self,
        store: Store,
        *,
        token: str,
        host: str,
        port: int,
        path: str,
        tls: ssl.SSLContext | None,
        allow: set[str] | None,
        dispatch: Callable[[str, str, dict, dict], None],
        on_ready: Callable[[Conn], None],
        on_closed: Callable[[Conn], None],
        version: str = "0",
        log: logging.Logger | None = None,
    ):
        self.store, self.token = store, token.encode()
        self.host, self.port, self.path, self.tls, self.allow = host, port, path, tls, allow
        self.dispatch, self.on_ready, self.on_closed = dispatch, on_ready, on_closed
        self.version = version
        self.log = log or logging.getLogger(__name__)
        self.conns: dict[str, Conn] = {}
        self.server: Server | None = None

    async def start(self) -> None:
        # compression=None: the mod's JDK client does not negotiate permessage-deflate (§2.2).
        # ping_timeout 60 s: a large screenshot on a slow uplink can delay the pong (§9).
        self.server = await serve(
            self.handler,
            self.host,
            self.port,
            process_request=self.process_request,
            subprotocols=[SUBPROTOCOL],
            max_size=MAX_MESSAGE,
            compression=None,
            ssl=self.tls,
            ping_interval=20,
            ping_timeout=60,
        )

    async def stop(self) -> None:
        """Close every link with 1012, so that Cogito comes back within seconds (§7)."""
        closing = [asyncio.create_task(c.ws.close(1012, "server restarting")) for c in list(self.conns.values())]
        if closing:
            await asyncio.wait(closing, timeout=3)
        if self.server is not None:
            self.server.close()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.server.wait_closed(), 5)

    def ready(self, iid: str) -> Conn | None:
        conn = self.conns.get(iid)
        return conn if conn is not None and conn.ready and not conn.closed else None

    async def call(self, iid: str, name: str, arguments: dict, deadline_ms: int = 20000) -> dict:
        """tools/call; the result is a CallToolResult dict. Raises CallFailed."""
        conn = self.ready(iid)
        if conn is None:
            raise CallFailed(f"{iid} is not connected", kind="offline")
        params = {"name": name, "arguments": arguments, "_meta": {"deadline_ms": deadline_ms}}
        result = await conn.request("tools/call", params, deadline_ms / 1000 + 5)
        return result if isinstance(result, dict) else {}

    async def notify(self, iid: str, text: str) -> None:
        conn = self.ready(iid)
        if conn is None:
            raise CallFailed(f"{iid} is not connected", kind="offline")
        await conn.notify("cogito/notify", {"text": text})

    def outcome(self, iid: str, goal: dict, event: dict) -> None:
        """A goal's outcome, from goal_end, summary.ended or get_goal: handled once, by goal_id."""
        gid = goal.get("goal_id")
        if isinstance(gid, str) and not self.store.claim_outcome(iid, gid):
            return
        if isinstance(goal.get("ref"), str):
            self.store.end_goal(iid, goal["ref"])
        self.dispatch(iid, "goal_end", goal, event)

    def process_request(self, conn: ServerConnection, request):
        """Authenticate before the 101 (§2.2); returning a response rejects the upgrade."""

        def header(name: str) -> str:
            values = request.headers.get_all(name)
            return values[0] if len(values) == 1 else ""

        scheme, _, token = header("Authorization").partition(" ")
        iid = header("X-Cogito-Instance")
        if request.path.split("?", 1)[0] != self.path:
            status, why = 404, "no such path"
        elif scheme.lower() != "bearer" or not hmac.compare_digest(
            token.strip().encode("utf-8", "surrogateescape"), self.token
        ):
            status, why = 401, "wrong or missing token"
        elif not INSTANCE_ID.fullmatch(iid):
            status, why = 400, "missing or malformed X-Cogito-Instance"
        elif self.allow and iid not in self.allow:
            status, why = 403, f"instance {iid} is not allowed"
        else:
            return None
        self.log.warning("cogito: rejected a connection from %s: %s %s", conn.remote_address[0], status, why)
        response = conn.respond(status, why + "\n")
        if status == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response

    async def handler(self, ws: ServerConnection) -> None:
        iid = ws.request.headers["X-Cogito-Instance"]  # validated by process_request
        conn, old = Conn(self, ws, iid), self.conns.get(iid)
        self.conns[iid] = conn
        if old is not None:  # one link per instance: the newcomer wins, the old one gets 4003 (§9)
            old.closing = asyncio.create_task(old.ws.close(4003, "replaced by a newer connection"))
        reader = asyncio.create_task(conn.read_loop())
        try:
            if await conn.handshake():
                self.on_ready(conn)
                await reader
        finally:
            reader.cancel()
            conn.closed = True
            if conn.checking is not None:
                conn.checking.cancel()
            if self.conns.get(iid) is conn:  # unless a newer connection took the slot
                del self.conns[iid]
            self.log.info("cogito: %s disconnected (%s %s)", iid, ws.close_code, ws.close_reason or "")
            if conn.ready:
                self.on_closed(conn)
