"""The llm_request middleware that maps Hermes' reasoning setting onto a local
brain's chat-template thinking switch."""
import copy

import pytest

from keryx_stream.thinking import make_llm_request_middleware, map_request


def _req(effort, **extra):
    base = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    if effort is not None:
        base["reasoning_effort"] = effort
    base.update(extra)
    return base


def test_no_reasoning_field_means_no_rewrite():
    assert map_request(_req(None), "qwen3.8-flash-next") is None


def test_generic_local_brain_gets_enable_thinking():
    out = map_request(_req("medium"), "qwen3.8-flash-next")
    assert out["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}
    assert out["reasoning_effort"] == "medium"  # Hermes' own field left alone
    off = map_request(_req("none"), "qwen3.8-flash-next")
    assert off["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_existing_extra_body_and_template_kwargs_are_preserved():
    req = _req("low", extra_body={"top_k": 20, "chat_template_kwargs": {"foo": 1}})
    before = copy.deepcopy(req)
    out = map_request(req, "qwen3.8-flash-next")
    assert out["extra_body"] == {"top_k": 20, "chat_template_kwargs": {"foo": 1, "enable_thinking": True}}
    assert req == before  # pure: the input request is untouched


@pytest.mark.parametrize("effort, rung", [
    ("low", "low"), ("medium", "low"), ("high", "high"), ("xhigh", "xhigh"), ("max", "max"),
])
def test_dsv41_is_clamped_onto_its_template_ladder(effort, rung):
    out = map_request(_req(effort), "deepseek-v4.1-flash")
    ctk = out["extra_body"]["chat_template_kwargs"]
    assert ctk == {"enable_thinking": True, "reasoning_effort": rung}
    assert out["reasoning_effort"] == rung  # never a rung the template 400s on


@pytest.mark.parametrize("effort, rung", [("low", "low"), ("medium", "low"), ("high", "high"), ("xhigh", "max")])
def test_glm53_ladder(effort, rung):
    out = map_request(_req(effort), "GLM-5.3-Flash")
    assert out["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == rung


def test_graded_family_thinking_off_sends_no_rung():
    out = map_request(_req("none"), "deepseek-v4.1")
    assert out["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert out["reasoning_effort"] == "none"


def test_mistral_native_never_gets_template_kwargs():
    req = _req("medium", extra_body={"chat_template_kwargs": {"enable_thinking": True}})
    out = map_request(req, "mistralai/Magistral-Small")
    assert "extra_body" not in out
    assert out["reasoning_effort"] == "high"
    assert map_request(_req("none"), "mistral-small")["reasoning_effort"] == "none"


@pytest.mark.parametrize("effort, rung", [
    ("minimal", "low"), ("low", "low"), ("medium", "high"), ("high", "high"), ("xhigh", "max"), ("max", "max"), ("none", "none"),
])
@pytest.mark.parametrize("model", ["Mistral-5-Flash-1217-Uncensored", "Mistral-5-Nano", "nemochonk-nano"])
def test_mistral5_is_graded_on_the_top_level_field_alone(model, effort, rung):
    out = map_request(_req(effort, extra_body={"chat_template_kwargs": {"enable_thinking": True}}), model)
    assert out["reasoning_effort"] == rung
    assert "extra_body" not in out


@pytest.mark.parametrize("model, mode, levels, current", [
    ("Mistral-5-Flash-1217-Uncensored", "effort", ["none", "low", "high", "max"], "max"),
    ("mistral-small", "binary", ["none", "high"], "high"),
])
def test_the_app_is_offered_the_levels_the_model_has(monkeypatch, tmp_path, model, mode, levels, current):
    from keryx_stream import panels

    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"model:\n  default: {model}\n  provider: custom\n  reasoning_effort: xhigh\n")
    monkeypatch.setattr(panels, "_config_file", lambda: cfg)
    got = panels._reasoning_capabilities()["reasoning"]
    assert (got["mode"], got["levels"], got["current"]) == (mode, levels, current)


def test_middleware_only_touches_local_providers():
    mw = make_llm_request_middleware()
    assert mw(request=_req("high"), provider="openrouter", model="x") is None
    out = mw(request=_req("high"), provider="custom", model="qwen3.8-flash-next")
    assert out["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"] is True
    assert out["source"] == "keryx-stream"
    assert mw(request=_req("high"), provider="custom:home-brain", model="q")["request"]


def test_kill_switches(monkeypatch):
    assert make_llm_request_middleware(False)(request=_req("high"), provider="custom", model="q") is None
    monkeypatch.setenv("KERYX_THINKING_KWARGS", "off")
    assert make_llm_request_middleware()(request=_req("high"), provider="custom", model="q") is None


def test_middleware_through_hermes_request_chain(monkeypatch):
    """Run the callback through Hermes' own request-middleware chain
    (hermes_cli/middleware.py apply_llm_request_middleware), with only the
    registry lookups stubbed so no plugin discovery runs in the test."""
    mw_mod = pytest.importorskip("hermes_cli.middleware")
    plugins = pytest.importorskip("hermes_cli.plugins")
    cb = make_llm_request_middleware()
    monkeypatch.setattr(plugins, "has_middleware", lambda kind: kind == "llm_request")
    monkeypatch.setattr(plugins, "invoke_middleware",
                        lambda kind, **kw: [r for r in [cb(**kw)] if r is not None])
    result = mw_mod.apply_llm_request_middleware(
        _req("medium"), provider="custom", model="deepseek-v4.1", session_id="s",
    )
    assert result.changed
    assert result.payload["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == "low"
    assert result.payload["reasoning_effort"] == "low"
    assert result.trace == [{"source": "keryx-stream", "reason": "thinking chat_template_kwargs"}]


# --- hy4 (2026-11-22): the vLLM hy_v4 template takes no_think / high / max, nothing else.
def test_hy4_effort_words_map_to_its_rungs():
    from keryx_stream.thinking import map_request
    for asked, wire in (("low", "high"), ("medium", "high"), ("high", "high"), ("xhigh", "max"), ("max", "max")):
        out = map_request({"model": "hy4-flash", "reasoning_effort": asked}, "hy4-flash")
        assert out["reasoning_effort"] == wire, asked
        assert out["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == wire


def test_hy4_off_is_no_think_in_template_kwargs_only():
    from keryx_stream.thinking import map_request
    out = map_request({"model": "hy4-flash", "reasoning_effort": "none"}, "hy4-flash")
    assert "reasoning_effort" not in out
    assert out["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == "no_think"


def test_hy4_ladder_is_off_high_max():
    from keryx_stream.thinking import LOCAL_TEMPLATE_EFFORTS, local_template_family
    assert local_template_family("hy4-flash") == "hy4"
    assert ["none", *LOCAL_TEMPLATE_EFFORTS["hy4"]] == ["none", "high", "max"]


def test_dsv41_unchanged_by_hy4_family():
    from keryx_stream.thinking import map_request
    out = map_request({"model": "DeepSeek-V4.1-Flash-1017-TF", "reasoning_effort": "xhigh"}, "DeepSeek-V4.1-Flash-1017-TF")
    assert out["reasoning_effort"] == "xhigh"
