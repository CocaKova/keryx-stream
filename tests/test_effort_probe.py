"""effort_probe: the server, not a table, says which reasoning words a local brain accepts."""
from keryx_stream import effort_probe, thinking


def _server(accepts):
    def post(base_url, key, model, word, timeout):
        return 200 if word in accepts else 400
    return post


def test_probe_reads_hy4_ladder():
    got = effort_probe.probe("u", "k", "m", post=_server({"no_think", "high", "max"}))
    assert got == {"rungs": ("high", "max"), "off": "no_think"}


def test_probe_reads_dsv41_ladder():
    got = effort_probe.probe("u", "k", "m", post=_server({"low", "high", "xhigh", "max"}))
    assert got == {"rungs": ("low", "high", "xhigh", "max"), "off": None}


def test_server_that_accepts_everything_is_not_validating():
    every = set(effort_probe.GRADED + effort_probe.OFF_WORDS)
    assert effort_probe.probe("u", "k", "m", post=_server(every)) is None


def test_outage_or_auth_failure_teaches_nothing():
    assert effort_probe.probe("u", "k", "m", post=lambda *a: 401) is None
    assert effort_probe.probe("u", "k", "m", post=lambda *a: 503) is None


def test_server_answer_beats_the_table_and_follows_a_swap():
    effort_probe.reset()
    try:
        # A DeepSeek NAME served by Hy4 (alias during a swap): the table would say xhigh.
        name = "DeepSeek-V4.1-Flash-1017-TF"
        effort_probe._by_model[name] = {"rungs": ("high", "max"), "off": "no_think"}
        out = thinking.map_request({"model": name, "reasoning_effort": "xhigh"}, name)
        assert out["reasoning_effort"] == "high"  # nearest weaker accepted rung
        out = thinking.map_request({"model": name, "reasoning_effort": "max"}, name)
        assert out["reasoning_effort"] == "max"
        out = thinking.map_request({"model": name, "reasoning_effort": "low"}, name)
        assert out["reasoning_effort"] == "high"  # nothing weaker: the lowest it takes
        out = thinking.map_request({"model": name, "reasoning_effort": "none"}, name)
        assert "reasoning_effort" not in out
        assert out["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == "no_think"
        assert thinking.local_ladder(name)["source"] == "server"
    finally:
        effort_probe.reset()


def test_unknown_model_without_probe_has_no_ladder():
    effort_probe.reset()
    assert thinking.local_ladder("some-new-model") is None
