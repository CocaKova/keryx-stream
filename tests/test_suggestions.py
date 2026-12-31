"""Starter suggestions: what feeds the model, what comes back, and how often it runs."""
import json
import sqlite3
import time

from keryx_stream import suggestions as sg


def _home(tmp_path, rows=(), notes=None):
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "state.db")
    conn.execute(
        "CREATE TABLE sessions (id TEXT, title TEXT, source TEXT, hidden INT, archived INT,"
        " last_activity_at REAL, started_at REAL)"
    )
    for i, (title, source, hidden, archived) in enumerate(rows):
        conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)", (str(i), title, source, hidden, archived, i, i))
    conn.commit()
    conn.close()
    if notes is not None:
        (home / "memories").mkdir()
        (home / "memories" / "USER.md").write_text(notes)
    return home


def test_titles_are_the_users_conversations_newest_first(tmp_path):
    home = _home(tmp_path, [
        ("Garden plan", "tui", 0, 0),
        ("Nightly digest", "cron", 0, 0),
        ("Bot Chat", "tui", 1, 0),
        ("Old idea", "tui", 0, 1),
        ("Garden plan #2", "tui", 0, 0),
        ("Fix the router", "telegram", 0, 0),
    ])
    assert sg.recent_titles(home) == ["Fix the router", "Garden plan"]


def test_prompts_parse_from_json_or_lines_and_are_capped():
    assert sg.parse_prompts('```json\n{"prompts": ["A", "B", "A", "C", "D", "E"]}\n```') == ["A", "B", "C", "D"]
    assert sg.parse_prompts("1. Check the garden\n- Plan the week") == ["Check the garden", "Plan the week"]
    assert sg.parse_prompts('{"prompts": ["' + "x" * 200 + '", "ok"]}') == ["ok"]


def test_nothing_known_means_no_model_call(tmp_path):
    home = _home(tmp_path)
    called = []
    assert sg.generate(home, call=lambda m: called.append(m) or "") == []
    assert called == []


def test_the_model_sees_titles_and_notes(tmp_path):
    home = _home(tmp_path, [("Garden plan", "tui", 0, 0)], notes="Likes tomatoes.")
    seen = {}

    def call(messages):
        seen["user"] = messages[-1]["content"]
        return '{"prompts": ["How are the tomatoes?"]}'

    assert sg.generate(home, call=call) == ["How are the tomatoes?"]
    assert "Garden plan" in seen["user"] and "Likes tomatoes." in seen["user"]


def test_cache_serves_fresh_answers_without_regenerating(tmp_path):
    home = _home(tmp_path)
    (home / "cache").mkdir()
    (home / "cache" / sg.CACHE_FILE).write_text(json.dumps({"prompts": ["Hi"], "generated_at": time.time()}))
    calls = []
    cache = sg.SuggestionCache(generator=lambda h: calls.append(h) or ["new"])
    assert cache.get(home) == {"prompts": ["Hi"], "generated_at": json.loads(
        (home / "cache" / sg.CACHE_FILE).read_text())["generated_at"], "pending": False}
    assert calls == []


def test_a_cold_profile_is_pending_then_answered(tmp_path):
    home = _home(tmp_path)
    cache = sg.SuggestionCache(generator=lambda h: ["Plan my day"])
    first = cache.get(home)
    assert first["prompts"] == [] and first["pending"] is True
    for _ in range(100):
        if cache.get(home)["prompts"]:
            break
        time.sleep(0.02)
    assert cache.get(home)["prompts"] == ["Plan my day"]


def test_a_failed_generation_is_not_retried_at_once(tmp_path):
    home = _home(tmp_path)
    calls = []

    def boom(h):
        calls.append(h)
        raise RuntimeError("model down")

    cache = sg.SuggestionCache(generator=boom)
    cache.get(home)
    for _ in range(100):
        if not cache._running:
            break
        time.sleep(0.02)
    assert cache.get(home)["pending"] is False
    assert len(calls) == 1


# --- Hermes 1.0+: ctx.side_question on the turn's warm cache --------------------

def _seed(cache, home, age):
    cache._write(home, ["old"])
    data = json.loads(cache._path(home).read_text())
    data["generated_at"] -= age
    cache._path(home).write_text(json.dumps(data))


def _wait_idle(cache, home):
    import time as _t

    for _ in range(200):
        with cache._lock:
            if str(home) not in cache._running:
                return
        _t.sleep(0.01)


def test_side_prompt_fits_the_cap():
    titles = [f"Topic number {i} " + "x" * 80 for i in range(40)]
    text = sg.side_prompt(titles, "n" * 1500)
    assert len(text) <= sg.SIDE_PROMPT_MAX_CHARS
    assert "Topic number 0" in text and "JSON" in text


def test_side_refresh_only_when_the_app_asked_and_it_is_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(sg, "recent_titles", lambda home: ["Garden plans"])
    monkeypatch.setattr(sg, "user_notes", lambda home: "")
    asked = []
    cache = sg.SuggestionCache()
    ask = lambda prompt: asked.append(prompt) or '{"prompts": ["Water the beds"]}'  # noqa: E731
    assert cache.refresh_via(tmp_path, ask) is False  # never asked: no cache, no spend
    _seed(cache, tmp_path, 0)
    assert cache.refresh_via(tmp_path, ask) is False  # fresh: token left for others
    _seed(cache, tmp_path, sg.CACHE_TTL_S + 1)
    assert cache.refresh_via(tmp_path, ask) is True
    _wait_idle(cache, tmp_path)
    assert len(asked) == 1 and "Garden plans" in asked[0]
    assert cache._read(tmp_path)["prompts"] == ["Water the beds"]


def test_side_refresh_without_an_answer_keeps_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(sg, "recent_titles", lambda home: ["Garden plans"])
    monkeypatch.setattr(sg, "user_notes", lambda home: "")
    cache = sg.SuggestionCache()
    _seed(cache, tmp_path, sg.CACHE_TTL_S + 1)
    assert cache.refresh_via(tmp_path, lambda prompt: None) is True
    _wait_idle(cache, tmp_path)
    assert cache._read(tmp_path)["prompts"] == ["old"]
    assert str(tmp_path) not in cache._failed_at  # the cold path stays available


def test_after_turn_passes_the_token_and_ignores_none():
    assert sg.after_turn(lambda *a, **k: "x", "") is False
    assert sg.after_turn(None, "tok") is False
