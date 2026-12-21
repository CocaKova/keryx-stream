"""RCS without gaps: the user's Google Messages, read on the server through a mautrix-gmessages bridge.

The phone-side Texts feature (phone.py) sees SMS in full but RCS only through the notifications
Google Messages posts, so it misses what the user sent, chats read elsewhere and anything older
than the listener. A bridge paired the way "Messages for web" is sees every conversation, both
directions. This module is the server half:

* Pairing, driven from Keryx (Settings → Texts → Connect RCS). The bridge's provisioning API
  says which page to sign in on and which cookies it needs; the phone signs in inside its own
  WebView, hands the cookies straight to these routes, and shows the emoji to tap in Google
  Messages. The cookies pass through memory once and are never logged or stored here: the bridge
  keeps the session.
* Reading: keryx_read_texts answers from the bridge's Matrix rooms when the bridge is connected
  and the phone has Texts reading on (it says so on PUT /keryx/rcs/reads, kept in a small state
  file). The phone stays the answer when the bridge is not set up, down, or turned off.

Configuration (environment or the Hermes .env, never committed):
  KERYX_RCS_MATRIX_URL     the homeserver the bridge's account lives on, e.g. http://host:8008
  KERYX_RCS_MATRIX_TOKEN   that account's access token (HERMES_TEXTS is read too)
  KERYX_RCS_PROVISION_URL  optional; default <matrix url>/_matrix/provision/v3
  KERYX_RCS_STALE_HOURS    optional; default 24. "Connected" only means the Google login holds:
                           a bridge can stay logged in and still drop every new text (12-01→12-21:
                           a Google Messages ID-format change made it file every message as an
                           edit of one old one). When the newest bridged text is older than this,
                           status says stale, reads ask the phone first and carry a warning.
Unset → the feature reports itself unavailable and nothing changes.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("keryx_stream.rcs")

CODE_WORDS = re.compile(
    r"\b(code|otp|passcode|password|pin|verif\w*|2fa|one[- ]time|security|login|sign[- ]in|authenticat\w*)\b", re.I)
CODE_DIGITS = re.compile(r"(?<![\d.,])(\d{4,8}|\d{3}[- ]\d{3})(?![\d.,])")
STEP_WAIT_S = 50          # one long poll on the emoji step; the phone repeats
ROOM_CACHE_S = 300
SEND_CONFIRM_S = 40       # how long a send waits for Google Messages to say it went
ROOM_PAGE = 100
MAX_ROOMS = 200
LATEST_CACHE_S = 300
STALE_HOURS = 24.0
INVITE_DRAIN_PAUSE_S = 3.0
INVITE_DRAIN_ROUNDS = 40


def _stale_hours() -> float:
    from .auth import _resolve
    try:
        h = float(_resolve(("KERYX_RCS_STALE_HOURS",))[0] or STALE_HOURS)
    except ValueError:
        return STALE_HOURS
    return h if h > 0 else STALE_HOURS


def looks_like_code(body: str) -> bool:
    return bool(CODE_WORDS.search(body) and CODE_DIGITS.search(body))


def _digits(s: str) -> str:
    return "".join(ch for ch in s if ch.isdigit())


class BridgeError(Exception):
    pass


def _config() -> tuple[str, str, str]:
    from .auth import _resolve
    url = _resolve(("KERYX_RCS_MATRIX_URL",))[0].rstrip("/")
    token = _resolve(("KERYX_RCS_MATRIX_TOKEN", "HERMES_TEXTS"))[0]
    prov = _resolve(("KERYX_RCS_PROVISION_URL",))[0].rstrip("/") or (url + "/_matrix/provision/v3" if url else "")
    return url, token, prov


def _state_path() -> Path:
    from .auth import _process_home
    home = _process_home()
    return Path(str(home)) / "keryx_stream_rcs.json"


class RcsBridge:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rooms: dict[str, dict] = {}
        self._rooms_at = 0.0
        self._latest: tuple[float, int] = (0.0, 0)   # (checked at, newest message ms)
        self._draining = False

    # ---- plumbing ----------------------------------------------------------------------------

    def configured(self) -> bool:
        url, token, _ = _config()
        return bool(url and token)

    def _call(self, method: str, url: str, body: dict | None = None, timeout: float = 20) -> dict:
        _, token, _ = _config()
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured homeserver
                raw = resp.read().decode("utf-8") or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8") or "{}")
            except ValueError:
                err = {}
            raise BridgeError(str(err.get("error") or err.get("message") or f"HTTP {e.code}")) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise BridgeError(f"bridge unreachable ({type(e).__name__})") from None

    def _prov(self, method: str, path: str, body: dict | None = None, timeout: float = 20) -> dict:
        _, _, prov = _config()
        # The bridge checks the token against the account it is told the call is for.
        me = self._whoami()
        sep = "&" if "?" in path else "?"
        return self._call(method, prov + path + sep + urllib.parse.urlencode({"user_id": me}), body, timeout)

    def _whoami(self) -> str:
        if not getattr(self, "_me", ""):
            self._me = str(self._mx("/account/whoami", timeout=10).get("user_id") or "")
        if not self._me:
            raise BridgeError("the bridge account's token was not accepted")
        return self._me

    def _mx(self, path: str, timeout: float = 20) -> dict:
        url, _, _ = _config()
        return self._call("GET", url + "/_matrix/client/v3" + path, None, timeout)

    # ---- reads switch (mirrors the phone's "let the agent read texts") ------------------------

    def reads_on(self) -> bool:
        try:
            return bool(json.loads(_state_path().read_text()).get("reads"))
        except (OSError, ValueError):
            return False

    def set_reads(self, on: bool) -> None:
        p = _state_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"reads": bool(on), "at": int(time.time())}))
        os.replace(tmp, p)

    # ---- status and pairing -------------------------------------------------------------------

    def status(self) -> dict:
        if not self.configured():
            return {"available": False, "connected": False, "reads": self.reads_on()}
        try:
            who = self._prov("GET", "/whoami", timeout=10)
        except BridgeError as e:
            return {"available": False, "connected": False, "reads": self.reads_on(), "error": str(e)}
        logins = who.get("logins") or []
        live = [lg for lg in logins if str((lg.get("state") or {}).get("state_event") or "").upper() == "CONNECTED"]
        pick = (live or logins or [None])[0]
        out = {"available": True, "connected": bool(live), "reads": self.reads_on()}
        if pick:
            out["login_id"] = pick.get("id")
            out["name"] = pick.get("name") or None
            out["state"] = (pick.get("state") or {}).get("state_event")
        if live:
            out.update(self.freshness())
        return out

    # ---- freshness: is anything still coming through? -----------------------------------------

    def latest_ms(self) -> int:
        """The newest message the bridge has put in any room, in ms (0 = none or unknown).
        One /sync with the last 10 messages per room (a bridge restart re-uploads media as edits, which
        crowd a shorter window); the bridge bot's notices and edits don't count."""
        with self._lock:
            at, ms = self._latest
            if at and time.monotonic() - at < LATEST_CACHE_S:
                return ms
        flt = json.dumps({"presence": {"types": []}, "account_data": {"types": []},
                          "room": {"timeline": {"limit": 10, "types": ["m.room.message"]}, "state": {"types": []},
                                   "ephemeral": {"types": []}, "account_data": {"types": []}}})
        joined = ((self._mx("/sync?timeout=0&filter=" + urllib.parse.quote(flt), timeout=30)
                   .get("rooms") or {}).get("join") or {})
        bot = self._bot()
        newest = 0
        for room in joined.values():
            for ev in (room.get("timeline") or {}).get("events") or []:
                rel = (ev.get("content") or {}).get("m.relates_to") or {}
                if ev.get("sender") == bot or rel.get("rel_type") == "m.replace":
                    continue
                newest = max(newest, int(ev.get("origin_server_ts") or 0))
        with self._lock:
            self._latest = (time.monotonic(), newest)
        return newest

    def freshness(self) -> dict:
        """{"last_message_at", "stale"} for status and reads; {} when it can't be told."""
        try:
            ms = self.latest_ms()
        except BridgeError:
            return {}
        if not ms:
            return {}
        age_h = (time.time() * 1000 - ms) / 3_600_000
        out = {"last_message_at": datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M"),
               "stale": age_h > _stale_hours()}
        if out["stale"]:
            logger.warning("keryx-stream: RCS bridge looks stuck: newest bridged text is %.0f h old", age_h)
        return out

    def stale_note(self) -> str:
        """A warning for a read when the bridge looks stuck, else ""."""
        f = self.freshness()
        if not f.get("stale"):
            return ""
        return (f"The Google Messages bridge's newest text is from {f['last_message_at']}, so it may have "
                "stopped bringing new texts in while still showing connected. Anything newer may be missing: "
                "tell the user to check Keryx Settings → Texts.")

    @staticmethod
    def _step(resp: dict) -> dict:
        """The bridge's login step in the shape the phone draws."""
        kind = resp.get("type")
        base = {"login_id": resp.get("login_id"), "step_id": resp.get("step_id"),
                "instructions": resp.get("instructions") or ""}
        if kind == "cookies":
            c = resp.get("cookies") or {}
            fields = []
            for f in c.get("fields") or []:
                for s in f.get("sources") or []:
                    if s.get("type") == "cookie":
                        fields.append({"name": s.get("name"), "domain": s.get("cookie_domain"),
                                       "required": bool(f.get("required")), "field": f.get("id")})
                        break
            return {**base, "type": "cookies", "url": c.get("url"), "cookies": fields}
        if kind == "display_and_wait":
            d = resp.get("display_and_wait") or {}
            return {**base, "type": "emoji" if d.get("type") == "emoji" else str(d.get("type") or "wait"),
                    "emoji": d.get("data"), "image_url": d.get("image_url")}
        if kind == "complete":
            c = resp.get("complete") or {}
            return {**base, "type": "done", "user_login_id": c.get("user_login_id")}
        return {**base, "type": str(kind or "error")}

    def start(self) -> dict:
        # One pairing at a time: an older half-finished login is simply abandoned by the bridge.
        return self._step(self._prov("POST", "/login/start/google", {}))

    def submit_cookies(self, login_id: str, step_id: str, cookies: dict[str, str]) -> dict:
        path = f"/login/step/{urllib.parse.quote(login_id)}/{urllib.parse.quote(step_id)}/cookies"
        return self._step(self._prov("POST", path, cookies, timeout=60))

    def wait(self, login_id: str, step_id: str) -> dict:
        path = f"/login/step/{urllib.parse.quote(login_id)}/{urllib.parse.quote(step_id)}/display_and_wait"
        try:
            return self._step(self._prov("POST", path, {}, timeout=STEP_WAIT_S + 10))
        except BridgeError as e:
            if "timed out" in str(e).lower() or "TimeoutError" in str(e):
                return {"login_id": login_id, "step_id": step_id, "type": "waiting"}
            raise

    def disconnect(self) -> dict:
        st = self.status()
        lid = st.get("login_id")
        if lid:
            self._prov("POST", f"/logout/{urllib.parse.quote(str(lid))}", {})
        with self._lock:
            self._rooms, self._rooms_at = {}, 0.0
        return {"ok": True}

    # ---- reading ------------------------------------------------------------------------------

    def _room_info(self, room_id: str) -> dict | None:
        q = urllib.parse.quote(room_id)
        try:
            members = self._mx(f"/rooms/{q}/joined_members").get("joined") or {}
        except BridgeError:
            return None
        ghosts = {uid: (m or {}).get("display_name") or "" for uid, m in members.items() if "_" in uid.split(":")[0]}
        if not ghosts:
            return None  # the management room: only the bridge bot and our account
        name = ""
        try:
            name = self._mx(f"/rooms/{q}/state/m.room.name/").get("name") or ""
        except BridgeError:
            pass
        topic = ""
        try:
            topic = self._mx(f"/rooms/{q}/state/m.room.topic/").get("topic") or ""
        except BridgeError:
            pass
        return {"name": name or ", ".join(v for v in ghosts.values() if v), "topic": topic,
                "ghosts": ghosts, "members": set(members)}

    def _rooms_now(self) -> dict[str, dict]:
        with self._lock:
            if self._rooms and time.monotonic() - self._rooms_at < ROOM_CACHE_S:
                return self._rooms
        self._accept_invites()
        ids = (self._mx("/joined_rooms").get("joined_rooms") or [])[:MAX_ROOMS]
        with ThreadPoolExecutor(max_workers=8) as pool:
            infos = dict(zip(ids, pool.map(self._room_info, ids), strict=True))
        rooms = {rid: info for rid, info in infos.items() if info}
        with self._lock:
            self._rooms, self._rooms_at = rooms, time.monotonic()
        return rooms

    def _accept_invites(self, cap: int = 8) -> int:
        return self._accept_invites_once(cap, drain=True)

    def _accept_invites_once(self, cap: int = 8, drain: bool = False) -> int:
        """The bridge opens a room per conversation and invites our account; nobody accepts
        those, so a new conversation would stay unreadable. Join the ones the bridge sent
        (its bot or one of its ghosts), a few per refresh to stay under Synapse's rate limit."""
        flt = json.dumps({"presence": {"types": []}, "account_data": {"types": []},
                          "room": {"timeline": {"limit": 0}, "state": {"types": []},
                                   "ephemeral": {"types": []}, "account_data": {"types": []}}})
        try:
            me = self._whoami()
            invites = ((self._mx("/sync?timeout=0&filter=" + urllib.parse.quote(flt), timeout=30)
                        .get("rooms") or {}).get("invite") or {})
        except BridgeError:
            return 0
        bot, url = self._bot(), _config()[0]
        joined = 0
        for rid, room in invites.items():
            if joined >= cap:
                break
            inviter = ""
            for ev in (room.get("invite_state") or {}).get("events") or []:
                if ev.get("type") == "m.room.member" and ev.get("state_key") == me:
                    inviter = ev.get("sender") or ""
            if not inviter or not (inviter == bot or inviter.lstrip("@").startswith("gmessages_")):
                continue
            try:
                self._call("POST", url + "/_matrix/client/v3/rooms/" + urllib.parse.quote(rid) + "/join", {}, 20)
                joined += 1
            except BridgeError:
                logger.debug("keryx-stream: RCS invite join failed", exc_info=True)
        if drain and joined >= cap:
            self._drain_invites_later(cap)
        return joined

    def _drain_invites_later(self, cap: int) -> None:
        """A resync can invite our account to dozens of rooms at once; a few per refresh would leave
        some conversations unreadable for an hour. Keep joining in the background, paced, one drainer."""
        with self._lock:
            if self._draining:
                return
            self._draining = True

        def run():
            try:
                for _ in range(INVITE_DRAIN_ROUNDS):
                    time.sleep(INVITE_DRAIN_PAUSE_S)
                    if self._accept_invites_once(cap) < cap:
                        break
                with self._lock:
                    self._rooms_at = 0.0   # the next read sees the new rooms
            finally:
                with self._lock:
                    self._draining = False

        threading.Thread(target=run, name="keryx-rcs-invites", daemon=True).start()

    def _self_ids(self) -> set[str]:
        """Our own account and the bridge bot. Messages the user sent from the phone arrive from
        the bridge's ghost for the user's own number; those carry fi.mau.gmessages's own-message
        mark, read per event below."""
        try:
            return {self._whoami()}
        except BridgeError:
            return set()

    @staticmethod
    def _matches(info: dict, contact: str) -> bool:
        c = contact.strip().lower()
        if not c:
            return True
        hay = [info.get("name") or "", info.get("topic") or ""] + list(info["ghosts"].values())
        if any(c in h.lower() for h in hay):
            return True
        d = _digits(c)
        return len(d) >= 7 and any(d[-10:] in _digits(h) for h in hay + list(info["ghosts"]))

    def _own_ghost(self, rooms: dict[str, dict]) -> str:
        """The ghost for the user's own number: the default-named ghost (its display name is its
        own localpart) that turns up in the most rooms. Contact ghosts get a real name set."""
        seen: dict[str, int] = {}
        for info in rooms.values():
            for gxid, name in info["ghosts"].items():
                local = gxid.split(":")[0].lstrip("@")
                if not name or name == local:
                    seen[gxid] = seen.get(gxid, 0) + 1
        return max(seen, key=seen.get) if seen else ""

    def _bot(self) -> str:
        """The bridge bot's mxid: its notices (failed attachments) are not messages."""
        if not getattr(self, "_bot_mxid", ""):
            try:
                self._bot_mxid = str(self._prov("GET", "/whoami", timeout=10).get("bridge_bot") or "")
            except BridgeError:
                self._bot_mxid = ""
        return self._bot_mxid

    def read(self, args: dict) -> dict:
        days = int(args.get("days") or 7)
        limit = int(args.get("limit") or 20)
        contact = str(args.get("contact") or "")
        query = str(args.get("query") or "").lower()
        codes = bool(args.get("include_codes"))
        cutoff_ms = (time.time() - days * 86400) * 1000
        rooms = {rid: i for rid, i in self._rooms_now().items() if self._matches(i, contact)}
        selves = self._self_ids()
        own = self._own_ghost(rooms)
        bot = self._bot()

        def one(item):
            rid, info = item
            out = []
            token = ""
            for _ in range(5):
                q = {"dir": "b", "limit": str(ROOM_PAGE), "filter": json.dumps({"types": ["m.room.message"]})}
                if token:
                    q["from"] = token
                try:
                    page = self._mx(f"/rooms/{urllib.parse.quote(rid)}/messages?" + urllib.parse.urlencode(q))
                except BridgeError:
                    break
                chunk = page.get("chunk") or []
                old = False
                for ev in chunk:
                    # An edit (the bridge re-uploading old media after pairing) is not a
                    # new message; the original is further back with its real time.
                    rel = (ev.get("content") or {}).get("m.relates_to") or {}
                    if rel.get("rel_type") == "m.replace":
                        continue
                    ts = ev.get("origin_server_ts") or 0
                    if ts < cutoff_ms:
                        old = True
                        break
                    out.append((rid, info, ev))
                token = page.get("end") or ""
                if old or not chunk or not token or len(out) >= limit * 3:
                    break
            return out

        with ThreadPoolExecutor(max_workers=8) as pool:
            events = [e for batch in pool.map(one, rooms.items()) for e in batch]
        events.sort(key=lambda t: t[2].get("origin_server_ts") or 0, reverse=True)

        msgs, hidden = [], 0
        for _rid, info, ev in events:
            c = ev.get("content") or {}
            body = str(c.get("body") or "")
            mtype = c.get("msgtype") or ""
            if mtype in ("m.image", "m.video", "m.file", "m.audio"):
                body = f"[{mtype.split('.')[-1]}] " + (body if mtype != "m.image" else "")
            if query and query not in body.lower():
                continue
            if not codes and looks_like_code(body):
                hidden += 1
                continue
            sender = ev.get("sender") or ""
            if sender == bot:
                continue
            mine = sender in selves or sender == own or info["ghosts"].get(sender, None) is None
            group = len(info["ghosts"]) > 2
            row: dict = {}
            if mine:
                row["to"] = info["name"]
            else:
                row["from"] = info["ghosts"].get(sender) or info["name"]
            if group:
                row["group"] = info["name"]
            row["direction"] = "sent" if mine else "received"
            row["time"] = datetime.fromtimestamp((ev.get("origin_server_ts") or 0) / 1000).strftime("%Y-%m-%d %H:%M")
            row["body"] = body.strip()
            row["chat"] = "google_messages"
            msgs.append(row)
            if len(msgs) >= limit:
                break
        out: dict = {"messages": msgs}
        if hidden:
            out["hidden_codes"] = hidden
        out["note"] = "Read from the Google Messages bridge on the server: SMS and RCS, both directions."
        stale = self.stale_note()
        if stale:
            out["bridge_stale"] = stale
        return out


    # ---- sending ------------------------------------------------------------------------------

    @staticmethod
    def e164(number: str) -> str:
        d = _digits(number)
        if len(d) == 10:
            d = "1" + d
        if len(d) < 8 or len(d) > 15:
            raise ValueError("not a phone number")
        return "+" + d

    def _status_for(self, room_id: str, event_id: str) -> dict | None:
        """The bridge's com.beeper.message_send_status for [event_id], newest first."""
        q = {"dir": "b", "limit": "40", "filter": json.dumps({"types": ["com.beeper.message_send_status"]})}
        page = self._mx(f"/rooms/{urllib.parse.quote(room_id)}/messages?" + urllib.parse.urlencode(q), timeout=15)
        for ev in page.get("chunk") or []:
            c = ev.get("content") or {}
            if ((c.get("m.relates_to") or {}).get("event_id")) == event_id:
                return c
        return None

    def send(self, number: str, body: str) -> dict:
        """Text [number] through Google Messages, which picks RCS or SMS as it would by hand.

        {"status": "sent"} once the bridge confirms the phone sent it; {"status": "failed",
        "sent": False} when nothing went (safe to fall back to SMS); {"status": "unconfirmed"}
        when it was handed over but no word came back (do NOT resend: it may well have gone)."""
        to = self.e164(number)
        st = self.status()
        if not st.get("connected") or not st.get("login_id"):
            return {"status": "failed", "sent": False, "error": "Google Messages isn't connected on the server"}
        lid = urllib.parse.quote(str(st["login_id"]))
        try:
            dm = self._prov("POST", f"/create_dm/{urllib.parse.quote(to)}?login_id={lid}", {}, timeout=40)
            room = str(dm.get("dm_room_mxid") or "")
            if not room:
                return {"status": "failed", "sent": False, "error": "Google Messages had no chat for that number"}
            url = _config()[0]
            try:
                self._call("POST", url + "/_matrix/client/v3/rooms/" + urllib.parse.quote(room) + "/join", {}, 20)
            except BridgeError:
                pass  # already in it, or the send below says why
            txn = f"keryx-{int(time.time() * 1000)}-{os.getpid()}"
            sent = self._call("PUT", url + "/_matrix/client/v3/rooms/" + urllib.parse.quote(room)
                              + "/send/m.room.message/" + txn, {"msgtype": "m.text", "body": body}, 30)
        except BridgeError as e:
            return {"status": "failed", "sent": False, "error": str(e)}
        event_id = str(sent.get("event_id") or "")
        if not event_id:
            return {"status": "failed", "sent": False, "error": "the bridge didn't take the message"}
        deadline = time.monotonic() + SEND_CONFIRM_S
        while time.monotonic() < deadline:
            time.sleep(1.5)
            try:
                c = self._status_for(room, event_id)
            except BridgeError:
                continue
            state = str((c or {}).get("status") or "").upper()
            if state == "SUCCESS":
                return {"status": "sent", "number": to}
            if state.startswith("FAIL"):
                why = str(c.get("message") or c.get("reason") or "Google Messages couldn't send it")
                return {"status": "failed", "sent": False, "number": to, "error": why}
        return {"status": "unconfirmed", "number": to,
                "note": "Handed to Google Messages; no confirmation came back in time."}


bridge = RcsBridge()


def register_routes(router, check_auth) -> None:
    import asyncio

    from aiohttp import web

    no_store = {"Cache-Control": "no-store"}

    def fail(msg: str, status: int = 502):
        return web.json_response({"error": {"message": msg}}, status=status, headers=no_store)

    async def body_of(request) -> dict | None:
        try:
            b = await request.json()
        except Exception:
            return None
        return b if isinstance(b, dict) else None

    async def status(request):
        if (e := check_auth(request)) is not None:
            return e
        return web.json_response(await asyncio.to_thread(bridge.status), headers=no_store)

    async def start(request):
        if (e := check_auth(request)) is not None:
            return e
        try:
            return web.json_response(await asyncio.to_thread(bridge.start), headers=no_store)
        except BridgeError as x:
            return fail(str(x))

    async def cookies(request):
        if (e := check_auth(request)) is not None:
            return e
        b = await body_of(request)
        jar = (b or {}).get("cookies")
        if not b or not b.get("login_id") or not b.get("step_id") or not isinstance(jar, dict):
            return fail("login_id, step_id and a cookies object are required", 400)
        jar = {str(k): str(v) for k, v in jar.items() if isinstance(v, str) and v}
        try:
            step = await asyncio.to_thread(bridge.submit_cookies, str(b["login_id"]), str(b["step_id"]), jar)
        except BridgeError as x:
            return fail(str(x))
        finally:
            jar.clear()
        return web.json_response(step, headers=no_store)

    async def wait(request):
        if (e := check_auth(request)) is not None:
            return e
        b = await body_of(request)
        if not b or not b.get("login_id") or not b.get("step_id"):
            return fail("login_id and step_id are required", 400)
        try:
            step = await asyncio.to_thread(bridge.wait, str(b["login_id"]), str(b["step_id"]))
        except BridgeError as x:
            return fail(str(x))
        return web.json_response(step, headers=no_store)

    async def disconnect(request):
        if (e := check_auth(request)) is not None:
            return e
        try:
            return web.json_response(await asyncio.to_thread(bridge.disconnect), headers=no_store)
        except BridgeError as x:
            return fail(str(x))

    async def reads(request):
        if (e := check_auth(request)) is not None:
            return e
        b = await body_of(request)
        if not b or not isinstance(b.get("on"), bool):
            return fail("on (true/false) is required", 400)
        await asyncio.to_thread(bridge.set_reads, b["on"])
        return web.json_response({"reads": b["on"]}, headers=no_store)

    async def send(request):
        # Only for a keryx_send_text card the user is answering right now (phone.py holds those),
        # and only once per card: the phone calls this after the user taps Send.
        if (e := check_auth(request)) is not None:
            return e
        from . import phone
        b = await body_of(request)
        sid = str((b or {}).get("session_id") or "")
        cid = str((b or {}).get("call_id") or "")
        to = str((b or {}).get("to") or "")
        text = str((b or {}).get("body") or "").strip()
        if not sid or not to or not text or len(text) > phone.BODY_MAX:
            return fail(f"session_id, to and a body (at most {phone.BODY_MAX} characters) are required", 400)
        done = phone.earlier_send(sid, cid)
        if done is not None:
            # A retry of a card already handed over: never send twice. Still going → unconfirmed.
            if done.get("status") == "claimed":
                done = {"status": "unconfirmed", "note": "This card's send is still in progress."}
            return web.json_response(done, headers=no_store)
        if phone.claim_send(sid, cid) is None:
            return web.json_response({"status": "failed", "sent": False,
                                      "error": "no send is waiting for that card"}, status=409, headers=no_store)
        try:
            result = await asyncio.to_thread(bridge.send, to, text)
        except ValueError as x:
            result = {"status": "failed", "sent": False, "error": str(x)}
        phone.remember_send(sid, cid, result)
        return web.json_response(result, headers=no_store)

    router.add_get("/keryx/rcs/status", status)
    router.add_post("/keryx/rcs/send", send)
    router.add_post("/keryx/rcs/connect/start", start)
    router.add_post("/keryx/rcs/connect/cookies", cookies)
    router.add_post("/keryx/rcs/connect/wait", wait)
    router.add_post("/keryx/rcs/disconnect", disconnect)
    router.add_put("/keryx/rcs/reads", reads)
