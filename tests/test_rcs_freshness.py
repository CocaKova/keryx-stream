"""The Google Messages bridge can stay logged in and still drop every new text. Reads must notice."""
import json
import time

import pytest

from keryx_stream import phone, rcs, tour


@pytest.fixture(autouse=True)
def _fresh_answers(monkeypatch):
    monkeypatch.setattr(tour, "answers", tour.Answers())


def _ev(ts_ms, sender="@gmessages_1.6:x", edit=False):
    content = {"body": "hi"}
    if edit:
        content["m.relates_to"] = {"rel_type": "m.replace", "event_id": "$a"}
    return {"type": "m.room.message", "sender": sender, "origin_server_ts": ts_ms, "content": content}


def _bridge(monkeypatch, timelines):
    b = rcs.RcsBridge()
    monkeypatch.setattr(b, "_bot", lambda: "@gmessagesbot:x")
    monkeypatch.setattr(b, "_mx", lambda path, timeout=20: {
        "rooms": {"join": {f"!r{i}": {"timeline": {"events": evs}} for i, evs in enumerate(timelines)}}})
    return b


def _ms(hours_ago):
    return int((time.time() - hours_ago * 3600) * 1000)


def test_latest_skips_the_bots_notices_and_edits(monkeypatch):
    newest_real = _ms(30)
    b = _bridge(monkeypatch, [
        [_ev(_ms(40)), _ev(newest_real)],
        [_ev(_ms(1), sender="@gmessagesbot:x")],      # "your message may not have been bridged"
        [_ev(_ms(2), edit=True)],                      # what the stuck bridge was turning texts into
    ])
    assert b.latest_ms() == newest_real


def test_stale_after_the_threshold_and_the_threshold_is_a_setting(monkeypatch):
    b = _bridge(monkeypatch, [[_ev(_ms(30))]])
    f = b.freshness()
    assert f["stale"] is True and f["last_message_at"]
    assert "may have stopped" in b.stale_note()
    monkeypatch.setenv("KERYX_RCS_STALE_HOURS", "48")
    assert b.freshness()["stale"] is False and b.stale_note() == ""


def test_fresh_or_empty_is_not_stale(monkeypatch):
    assert _bridge(monkeypatch, [[_ev(_ms(1))]]).freshness()["stale"] is False
    assert _bridge(monkeypatch, []).freshness() == {}


def test_a_bridge_error_never_breaks_status(monkeypatch):
    b = rcs.RcsBridge()

    def boom(*a, **k):
        raise rcs.BridgeError("bridge unreachable")
    monkeypatch.setattr(b, "_mx", boom)
    assert b.freshness() == {}


# ---- the read tool ------------------------------------------------------------------------------

class FakePhone:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def wait(self, session_id, call_id, total_s):
        self.asked += 1
        return self.answer


def _read(monkeypatch, bridge_answer, phone_answer, session_id="s1"):
    monkeypatch.setattr(phone, "_bridge_read", lambda args: bridge_answer)
    p = FakePhone(phone_answer)
    phone.note_call(phone.READ_TOOL, "r1")
    out = phone.make_read_handler(p)({"contact": "Mom"}, session_id=session_id)
    return json.loads(out), p.asked


BRIDGE_OK = {"messages": [{"from": "Mom", "body": "from the bridge"}], "note": "bridge"}
BRIDGE_STALE = {**BRIDGE_OK, "bridge_stale": "The bridge's newest text is old."}
PHONE = {"messages": [{"from": "Mom", "body": "from the phone"}]}


def test_a_fresh_bridge_answers_without_waiting_for_the_phone(monkeypatch):
    out, asked = _read(monkeypatch, BRIDGE_OK, PHONE)
    assert out["messages"][0]["body"] == "from the bridge" and asked == 0 and "bridge_stale" not in out


def test_a_stale_bridge_asks_the_phone_first_and_says_why(monkeypatch):
    out, asked = _read(monkeypatch, BRIDGE_STALE, PHONE)
    assert asked == 1 and out["messages"][0]["body"] == "from the phone"
    assert "old" in out["bridge_stale"] and "from the phone instead" in out["bridge_stale"]


def test_a_stale_bridge_with_no_phone_still_answers_with_the_warning(monkeypatch):
    out, asked = _read(monkeypatch, BRIDGE_STALE, None)
    assert asked == 1 and out["messages"][0]["body"] == "from the bridge" and out["bridge_stale"]
    out, asked = _read(monkeypatch, BRIDGE_STALE, PHONE, session_id="")
    assert asked == 0 and out["bridge_stale"]


def test_no_bridge_is_the_phone_as_before(monkeypatch):
    out, asked = _read(monkeypatch, None, PHONE)
    assert asked == 1 and out["messages"][0]["body"] == "from the phone" and "bridge_stale" not in out


# ---- invites after a resync ---------------------------------------------------------------------

def test_a_full_batch_of_invites_keeps_joining_in_the_background(monkeypatch):
    b = rcs.RcsBridge()
    monkeypatch.setattr(rcs, "INVITE_DRAIN_PAUSE_S", 0.01)
    pending = {"n": 20}
    calls = []

    def once(cap=8, drain=False):
        n = min(cap, pending["n"])
        pending["n"] -= n
        calls.append(drain)
        if drain and n >= cap:
            b._drain_invites_later(cap)
        return n
    monkeypatch.setattr(b, "_accept_invites_once", once)
    b._rooms_at = 123.0
    assert b._accept_invites(cap=8) == 8
    deadline = time.monotonic() + 2
    while (b._draining or pending["n"]) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pending["n"] == 0 and calls[0] is True and not any(calls[1:])
    assert b._rooms_at == 0.0 and not b._draining
