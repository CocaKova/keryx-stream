"""A plugin update swaps the code in a running gateway: unload must free the port and end the
threads, and the next load must own the side-channel again (not forward to a leftover)."""
import http.client
import json
import socket
import threading
import time

import keryx_stream
from keryx_stream import PluginConfig


class _Ctx:
    def __init__(self):
        self.unload, self.hooks = [], {}

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def on_unload(self, cb):
        self.unload.append(cb)


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _load(monkeypatch, port):
    cfg = PluginConfig(host="127.0.0.1", port=port, token="t", markers=False, tour=False, texts=False,
                       stop_quiet_ms=0)
    monkeypatch.setattr(keryx_stream, "load_config", lambda: cfg)
    monkeypatch.setattr(keryx_stream, "_server_thread", None)  # a fresh import, as Hermes does it
    ctx = _Ctx()
    keryx_stream.register(ctx)
    return ctx


def _get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path, headers={"Authorization": "Bearer t"})
    return c, c.getresponse()


def _names():
    return sorted(t.name for t in threading.enumerate() if t.name.startswith("keryx-stream"))


def _turn(ctx, text):
    h = ctx.hooks
    h["on_stream_start"](session_id="s", surface="cli", turn_id=text, iteration=1)
    h["on_stream_delta"](session_id="s", surface="cli", delta=text, turn_id=text, iteration=1)
    h["post_llm_call"](session_id="s", turn_id=text, assistant_response=text)


def _read_until(resp, needle, within=5.0):
    end, seen = time.monotonic() + within, b""
    while needle not in seen and time.monotonic() < end:
        line = resp.readline()
        if not line:
            break
        seen += line
    return seen


def test_unload_frees_the_port_and_the_next_load_serves(monkeypatch):
    port, before = _port(), _names()
    first = _load(monkeypatch, port)
    conn, stream = _get(port, "/keryx/stream?platform=cli&chat_id=s")
    assert stream.status == 200
    _turn(first, "one")
    assert b"one" in _read_until(stream, b"one")

    # Cut while a phone is connected and a reply is half written.
    conn, stream = _get(port, "/keryx/stream?platform=cli&chat_id=s")
    first.hooks["on_stream_start"](session_id="s", surface="cli", turn_id="half", iteration=1)
    first.hooks["on_stream_delta"](session_id="s", surface="cli", delta="hal", turn_id="half", iteration=1)
    began = time.monotonic()
    for cb in reversed(first.unload):
        cb()
    assert time.monotonic() - began < 3
    _read_until(stream, b"\0never", within=3)  # the phone's connection ends instead of hanging
    conn.close()
    assert _names() == before

    second = _load(monkeypatch, port)
    assert not [n for n in _names() if "forwarder" in n]  # owns the port, does not forward
    _, health = _get(port, "/keryx/health")
    assert json.loads(health.read())["ok"] is True
    conn, stream = _get(port, "/keryx/stream?platform=cli&chat_id=s")
    second.hooks["on_stream_delta"](session_id="s", surface="cli", delta="f done", turn_id="half", iteration=1)
    second.hooks["post_llm_call"](session_id="s", turn_id="half", assistant_response="half done")
    assert b"half done" in _read_until(stream, b"half done")  # the stop carries the whole reply
    conn.close()
    for cb in second.unload:
        cb()
    assert _names() == before


def test_a_forwarding_load_stops_its_worker(monkeypatch):
    port, before = _port(), _names()
    owner = _load(monkeypatch, port)
    child = _load(monkeypatch, port)
    assert any("forwarder" in n for n in _names())
    for ctx in (child, owner):
        for cb in ctx.unload:
            cb()
    assert _names() == before
