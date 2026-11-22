"""follow.py: a read-only viewer on the gateway socket, translated into the hub's frames.

The gateway here is a fake aiohttp WebSocket that speaks the slice of Hermes' canonical protocol
the follower uses (gateway/session_controls.py: session.active_list / session.resume /
session.events.since / session.detach) and records every method it was asked for.
"""
import asyncio
import json
import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from keryx_stream import follow as follow_mod
from keryx_stream.follow import (
    READ_ONLY_METHODS,
    EventTranslator,
    FollowManager,
    _GatewayConn,
    usage_frame,
)
from keryx_stream.hub import KeryxStreamHub
from keryx_stream.ratelog import RateLimitedLog

SID = "local-0123456789abcdef0123"


def _ev(seq, type_, payload=None, sid=SID, epoch="e1"):
    return {"type": type_, "session_id": sid, "payload": payload or {}, "seq": seq, "replay_epoch": epoch}


class FakeGateway:
    """``status`` is what active_list reports; ``replay`` the ring; ``live`` frames pushed after resume."""

    def __init__(self, *, status="working", replay=(), live=(), last_sequence=None, running=True):
        self.status, self.replay, self.live = status, list(replay), list(live)
        self.last_sequence = last_sequence if last_sequence is not None else (
            max((f["seq"] for f in self.replay), default=0))
        self.running = running
        self.calls: list[tuple[str, dict]] = []
        self.protocols_seen: list[str] = []
        self.connections = 0

    async def handler(self, request):
        self.protocols_seen.append(request.headers.get("Sec-WebSocket-Protocol", ""))
        ws = web.WebSocketResponse(protocols=("hermes-gateway-v1",))
        await ws.prepare(request)
        self.connections += 1
        await ws.send_str(json.dumps({"jsonrpc": "2.0", "method": "event",
                                      "params": {"type": "gateway.ready", "payload": {}}}))
        async for msg in ws:
            frame = json.loads(msg.data)
            method, params, rid = frame["method"], frame.get("params") or {}, frame["id"]
            self.calls.append((method, params))
            if method == "session.active_list":
                rows = [{"id": SID, "session_key": SID, "status": self.status, "source": "local"}]
                await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessions": rows}}))
            elif method == "session.resume":
                # A server->client request the follower must leave unanswered.
                await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": "srv-1", "method": "approval.request",
                                              "params": {"session_id": SID}}))
                await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                    "session_id": SID, "subscription_id": "sub-1", "running": self.running,
                    "replay_epoch": "e1", "last_sequence": self.last_sequence}}))
                for f in self.live:
                    await asyncio.sleep(0)
                    await ws.send_str(json.dumps({"jsonrpc": "2.0", "method": "event", "params": f}))
                self.status = "idle"
            elif method == "session.events.since":
                await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                    "events": self.replay, "replay_epoch": "e1", "truncated": False,
                    "snapshot_required": False, "count": len(self.replay)}}))
            elif method == "session.detach":
                await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                    "session_id": params["session_id"], "subscription_id": params["subscription_id"],
                    "detached": True}}))
            else:
                await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601}}))
        return ws


async def _serve(gateway):
    app = web.Application()
    app.router.add_get("/api/ws", gateway.handler)
    server = TestServer(app)
    await server.start_server()
    url = str(server.make_url("/api/ws")).replace("http:", "ws:")

    async def dial(profile):
        return url, ["hermes-gateway-v1", "hermes-gateway-ticket.TICKET"]
    return server, dial


async def _collect(manager_or_follower_until, frames, *, stop_on="stop", timeout=5.0):
    async def wait():
        while not any(e == stop_on for _, _, e, _ in frames):
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


TURN_REPLAY = [
    _ev(1, "message.start", {"turn_id": "t1"}),
    _ev(2, "reasoning.delta", {"text": "think "}),
    _ev(3, "message.delta", {"text": "Hel"}),
]
TURN_LIVE = [
    _ev(3, "message.delta", {"text": "Hel"}),          # duplicate of the replay: dropped
    _ev(4, "message.delta", {"text": "lo"}),
    _ev(5, "message.delta", {"text": None}),           # segment boundary before the tool
    _ev(6, "tool.start", {"tool_id": "c1", "name": "terminal", "context": "ls", "args": {"command": "ls"}}),
    _ev(7, "thinking.delta", {"text": "(spinner)"}),   # never reasoning
    _ev(8, "tool.complete", {"tool_id": "c1", "name": "terminal", "is_error": False,
                             "duration_s": 0.25, "result": {"output": "a b"}}),
    _ev(9, "session.usage", {"usage": {"model": "m", "context_used": 1200, "context_max": 32000}}),
    _ev(10, "message.delta", {"text": "Done."}),
    _ev(11, "message.complete", {"text": "Hello\n\nDone.", "status": "complete"}),
]


async def test_follower_replays_streams_and_detaches():
    gateway = FakeGateway(replay=TURN_REPLAY, live=TURN_LIVE)
    server, dial = await _serve(gateway)
    frames = []
    manager = FollowManager(publish=lambda *a: frames.append(a), dial=dial, linger_s=0.05,
                            follower_kwargs={"poll_s": 0.05})
    try:
        key = manager.attach(SID, "")
        await _collect(manager, frames)
        events = [(e, t) for _, _, e, t in frames]
        assert events[0] == ("start", "follow")
        assert ("reasoning", "think ") in events
        text = "".join(t for e, t in events if e == "delta")
        assert text == "HelloDone."                     # replay + live, the duplicate dropped once
        assert ("segment", None) in events
        tools = [json.loads(t) for e, t in events if e == "tool"]
        assert tools[0] == {"phase": "start", "name": "terminal", "preview": "ls"}
        assert tools[1]["phase"] == "end" and tools[1]["ok"] is True and tools[1]["ms"] == 250
        assert json.loads(dict(events)["usage"]) == {"used": 1200, "max": 32000, "model": "m"}
        assert events[-1] == ("stop", "Hello\n\nDone.")
        assert [e for e, _ in events].index("usage") < [e for e, _ in events].index("stop")
        assert all(p == "local" and c == SID for p, c, _, _ in frames)
        assert not any(t == "(spinner)" for _, t in events)
        # leaves as a viewer, never closing the conversation
        await asyncio.sleep(0.1)
        detach = [p for m, p in gateway.calls if m == "session.detach"]
        assert detach == [{"session_id": SID, "subscription_id": "sub-1"}]
        resume = [p for m, p in gateway.calls if m == "session.resume"]
        assert resume[0] == {"session_id": SID, "omit_messages": True}
        assert {m for m, _ in gateway.calls} <= READ_ONLY_METHODS
        assert "hermes-gateway-ticket.TICKET" in gateway.protocols_seen[0]
        manager.detach(key)
        await asyncio.sleep(0.2)
        assert manager.active() == []
    finally:
        await manager.close()
        await server.close()


async def test_idle_session_is_never_resumed():
    gateway = FakeGateway(status="idle")
    server, dial = await _serve(gateway)
    manager = FollowManager(publish=lambda *a: None, dial=dial, linger_s=0.05,
                            follower_kwargs={"poll_s": 0.02})
    try:
        key = manager.attach(SID)
        await asyncio.sleep(0.2)
        methods = {m for m, _ in gateway.calls}
        assert methods == {"session.active_list"}
        manager.detach(key)
    finally:
        await manager.close()
        await server.close()


async def test_one_follower_per_session_and_linger():
    gateway = FakeGateway(status="idle")
    server, dial = await _serve(gateway)
    manager = FollowManager(publish=lambda *a: None, dial=dial, linger_s=0.1,
                            follower_kwargs={"poll_s": 0.02})
    try:
        a = manager.attach(SID)
        b = manager.attach(SID)
        assert manager.active() == [("", SID)]
        manager.detach(a)
        await asyncio.sleep(0.15)
        assert manager.active() == [("", SID)]          # one subscriber still there
        manager.detach(b)
        c = manager.attach(SID)                          # back within the linger: same follower
        await asyncio.sleep(0.15)
        assert manager.active() == [("", SID)]
        assert gateway.connections == 1
        manager.detach(c)
        await asyncio.sleep(0.2)
        assert manager.active() == []
    finally:
        await manager.close()
        await server.close()


async def test_native_frames_win():
    gateway = FakeGateway(replay=TURN_REPLAY, live=TURN_LIVE)
    server, dial = await _serve(gateway)
    frames = []
    manager = FollowManager(publish=lambda *a: frames.append(a), dial=dial, linger_s=0.05,
                            native_recent=lambda platform, chat_id: True, follower_kwargs={"poll_s": 0.02})
    try:
        manager.attach(SID)
        await asyncio.sleep(0.3)
        assert any(m == "session.detach" for m, _ in gateway.calls)   # it did follow the turn...
        assert frames == []                                            # ...and published nothing
    finally:
        await manager.close()
        await server.close()


async def test_no_gateway_is_quiet_and_safe():
    async def dial(profile):
        return None
    manager = FollowManager(publish=lambda *a: None, dial=dial, follower_kwargs={"poll_s": 0.01})
    key = manager.attach(SID)
    await asyncio.sleep(0.05)
    manager.detach(key)
    await manager.close()


async def test_rpc_refuses_anything_but_reads():
    gateway = FakeGateway(status="idle")
    server, dial = await _serve(gateway)
    url, protocols = await dial("")
    conn = await _GatewayConn.open(url, protocols)
    try:
        for method in ("prompt.submit", "session.interrupt", "session.steer", "approval.respond",
                       "clarify.respond", "session.mutate", "session.create"):
            with pytest.raises(PermissionError):
                await conn.rpc(method, {"session_id": SID})
        assert (await conn.rpc("session.active_list", {}))["sessions"][0]["id"] == SID
        assert [m for m, _ in gateway.calls] == ["session.active_list"]
    finally:
        await conn.close()
        await server.close()


async def test_replay_skips_a_finished_turn():
    gateway = FakeGateway(replay=[_ev(1, "message.start"), _ev(2, "message.delta", {"text": "old"}),
                                  _ev(3, "message.complete", {"text": "old"})],
                          live=[_ev(4, "message.start"), _ev(5, "message.delta", {"text": "new"}),
                                _ev(6, "message.complete", {"text": "new"})])
    server, dial = await _serve(gateway)
    frames = []
    manager = FollowManager(publish=lambda *a: frames.append(a), dial=dial, follower_kwargs={"poll_s": 0.02})
    try:
        manager.attach(SID)
        await _collect(manager, frames)
        assert [(e, t) for _, _, e, t in frames] == [("start", "follow"), ("delta", "new"), ("stop", "new")]
    finally:
        await manager.close()
        await server.close()


# --- the translator alone ----------------------------------------------------------------

def test_translator_joins_mid_turn_with_a_start():
    t = EventTranslator()
    assert t.feed("message.delta", {"text": "x"}) == [("start", "follow"), ("delta", "x")]


def test_translator_interim_dedupes_streamed_text():
    t = EventTranslator()
    t.feed("message.start", {})
    t.feed("message.delta", {"text": "Looking at the   files"})
    assert t.feed("message.interim", {"text": "Looking at the files", "already_streamed": False}) == []
    assert t.feed("message.interim", {"text": "Other", "already_streamed": True}) == []
    t2 = EventTranslator()
    t2.feed("message.start", {})
    assert t2.feed("message.interim", {"text": "Checking", "already_streamed": False}) == [("interim", "Checking")]


def test_translator_reasoning_available_only_without_deltas():
    t = EventTranslator()
    t.feed("message.start", {})
    assert t.feed("reasoning.available", {"text": "block"}) == [("reasoning", "block")]
    t2 = EventTranslator()
    t2.feed("message.start", {})
    t2.feed("reasoning.delta", {"text": "a"})
    assert t2.feed("reasoning.available", {"text": "a"}) == []


def test_translator_complete_carries_reasoning_when_none_streamed():
    t = EventTranslator()
    t.feed("message.start", {})
    out = t.feed("message.complete", {"text": "ok", "reasoning": "because",
                                      "usage": {"context_used": 5, "context_max": 10, "model": "m"}})
    assert [e for e, _ in out] == ["reasoning", "usage", "stop"]
    assert t.done and t.feed("message.delta", {"text": "late"}) == []


def test_translator_tool_error_and_diff():
    t = EventTranslator()
    t.feed("message.start", {})
    out = t.feed("tool.complete", {"name": "patch", "is_error": True, "result": "boom",
                                   "inline_diff": "--- a\n+++ b\n+new\n-old\n+more"})
    end, diff = (json.loads(x) for _, x in out)
    assert end["phase"] == "end" and end["ok"] is False and end["error"] == "boom"
    assert diff["phase"] == "diff" and (diff["added"], diff["removed"]) == (2, 1)


def test_translator_tool_start_falls_back_to_args():
    t = EventTranslator()
    t.feed("message.start", {})
    (_, frame), = t.feed("tool.start", {"name": "read_file", "args": {"path": "a.txt"}})
    assert json.loads(frame)["preview"] == "{'path': 'a.txt'}"


def test_translator_status_kinds():
    t = EventTranslator()
    t.feed("message.start", {})
    assert t.feed("status.update", {"kind": "heartbeat", "text": "x"}) == []
    (event, text), = t.feed("status.update", {"kind": "compacting", "text": "~1,000 tokens"})
    assert event == "status" and json.loads(text)["tokens"] == 1000


def test_usage_frame_needs_both_numbers():
    assert usage_frame({"context_used": 0, "context_max": 10}) is None
    assert usage_frame(None) is None


def test_supported_is_false_without_hermes(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name.startswith("hermes_cli"):
            raise ImportError(name)
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    assert follow_mod.supported() is False


# --- hub + server wiring ---------------------------------------------------------------------

async def test_hub_native_recent_ignores_follow_frames():
    hub = KeryxStreamHub()
    sub = hub.subscribe("local", SID)
    hub.publish_threadsafe("local", SID, "delta", "x", origin="follow")
    assert not hub.native_recent("local", SID)
    hub.publish_threadsafe("local", SID, "delta", "y")
    assert hub.native_recent("local", SID)
    hub.unsubscribe("local", SID, sub)


async def test_stream_route_starts_and_stops_a_follower(monkeypatch):
    from keryx_stream import PluginConfig
    from keryx_stream.server import build_app

    seen = []

    class Recorder:
        def __init__(self, **kwargs):
            pass

        def attach(self, chat_id, profile=""):
            seen.append(("attach", chat_id, profile))
            return (profile, chat_id)

        def detach(self, key):
            seen.append(("detach", key))

        async def close(self):
            pass

    monkeypatch.setattr(follow_mod, "FollowManager", Recorder)
    monkeypatch.setattr(follow_mod, "supported", lambda: True)
    app = build_app(PluginConfig(token="t", panels=False, upstream_url=""))
    async with TestClient(TestServer(app)) as client:
        health = await (await client.get("/keryx/health")).json()
        assert "stream.follow" in health["features"]
        from keryx_stream.hub import hub

        async def stop_soon():
            await asyncio.sleep(0.1)
            hub.publish_threadsafe("local", SID, "stop", None)
        task = asyncio.ensure_future(stop_soon())
        resp = await client.get(f"/keryx/stream?platform=local&chat_id={SID}&profile=coder",
                                headers={"Authorization": "Bearer t"})
        body = await resp.text()
        await task
        assert "event: stop" in body
        assert seen == [("attach", SID, "coder"), ("detach", ("coder", SID))]
        seen.clear()
        task = asyncio.ensure_future(stop_soon())
        resp = await client.get("/keryx/stream?platform=matrix&chat_id=!room",
                                headers={"Authorization": "Bearer t"})
        hub.publish_threadsafe("matrix", "!room", "stop", None)
        await resp.text()
        await task
        assert seen == []                                # only platform=local is followed


async def test_follow_off_switch(monkeypatch):
    from keryx_stream import PluginConfig
    from keryx_stream.server import build_app

    monkeypatch.setattr(follow_mod, "supported", lambda: True)
    app = build_app(PluginConfig(token="t", panels=False, upstream_url="", follow=False))
    async with TestClient(TestServer(app)) as client:
        health = await (await client.get("/keryx/health")).json()
        assert "stream.follow" not in health["features"]


# --- rate-limited warnings ---------------------------------------------------------------------

def test_ratelog_folds_repeats(caplog):
    now = [0.0]
    log = RateLimitedLog(logging.getLogger("t.ratelog"), interval_s=60.0, clock=lambda: now[0])
    with caplog.at_level(logging.WARNING, logger="t.ratelog"):
        assert log.warning("k", "failed %s", 1)
        assert not log.warning("k", "failed %s", 2)
        assert not log.warning("k", "failed %s", 3)
        assert log.warning("other", "else")
        now[0] = 61.0
        assert log.warning("k", "failed %s", 4)
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["failed 1", "else", "failed 4 (2 more like this in the last 60s)"]
