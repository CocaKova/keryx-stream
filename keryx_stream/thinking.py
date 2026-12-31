"""Thinking dial for local OpenAI-compatible brains, as ``llm_request`` middleware.

Local brains (provider ``custom`` / ``custom:*`` — vLLM, SGLang, llama.cpp)
switch thinking with a chat-template kwarg, not the OpenRouter-style
``reasoning`` field. This maps Hermes' reasoning setting onto
``extra_body.chat_template_kwargs`` so ``/reasoning none`` ⇄ any effort level is
a real on/off, and graded templates (GLM-5.3, DeepSeek-V4.1) get the rung they
accept.

Where the reasoning setting comes from: the ``llm_request`` middleware context
(agent/turn_api_request.py ``apply_llm_request_middleware(...)``) carries
session/model/provider but NOT ``reasoning_config``. What it does carry is the
provider request itself, and Hermes' custom-provider profile already encodes the
effective reasoning config there as top-level ``reasoning_effort`` — ``"none"``
when thinking is off, the clamped effort word otherwise, absent when the route
has no reasoning field (plugins/model-providers/custom/__init__.py
``CustomProfile.build_api_kwargs_extras``). That value already folds in the
session's ``/reasoning`` override, the profile default and the global config, so
it is read back from the request instead of re-deriving it from config.yaml.
The plugin's own ``PUT /keryx/reasoning`` writes ``agent.reasoning_effort``,
which reaches the request by the same route on the next session.

Mistral-native exception: vLLM's ``--tokenizer-mode mistral`` rejects any
request carrying ``chat_template_kwargs`` (HTTP 400); its dial is the top-level
``reasoning_effort`` alone. Before Mistral 5 that took only ``none``/``high``; Mistral 5's
own encoder grades it low / high / max (``mistral5`` below).

Kill switch: ``KERYX_THINKING_KWARGS=off`` in the environment, or
``keryx_stream.thinking_kwargs: false`` in config.yaml.
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger("keryx_stream.thinking")


def is_mistral_native(model: str) -> bool:
    """Models served via vLLM's ``--tokenizer-mode mistral`` (name heuristic)."""
    normalized = (model or "").strip().lower()
    return normalized.startswith("mistral") or "/mistral" in normalized


def is_mistral5(model: str) -> bool:
    """Mistral 5 (Flash, Nano, its preview's name): a graded dial, still on the top-level field only."""
    m = (model or "").strip().lower()
    return any(t in m for t in ("mistral-5", "mistral5", "nemochonk"))


def is_glm53(model: str) -> bool:
    m = (model or "").strip().lower()
    return any(t in m for t in ("glm-5.3", "glm-5-3", "glm-5p3", "glm53"))


def is_dsv41(model: str) -> bool:
    m = (model or "").strip().lower()
    return any(t in m for t in ("deepseek-v4.1", "deepseek-v41", "deepseek_v4.1", "deepseek_v41",
                                "deepseek-v4-1", "dsv41"))


# Local templates with a GRADED ``reasoning_effort`` kwarg, keyed by family. Each
# ladder is what the served template accepts, measured — not the model card:
#   glm53  low / high; anything else is served as max (2026-09-11).
#   dsv41  low / high / xhigh / max; ``medium`` is HTTP 400 (2026-09-13), so the
#          generic medium MUST be clamped (nearest weaker → low), never sent.
# ``enable_thinking: false`` is the real off switch on both. Adding a family here
# teaches both the wire and the app's ladder (panels reads the same table).
GLM53_LOCAL_EFFORTS = ("low", "high", "max")
GLM53_LOCAL_OVERRIDES = {"xhigh": "max", "ultra": "max"}
LOCAL_TEMPLATE_EFFORTS: dict[str, tuple] = {
    "glm53": GLM53_LOCAL_EFFORTS,
    "dsv41": ("low", "high", "xhigh", "max"),
    # hy4  high / max; anything else is HTTP 400 "should be no_think/high/max" (vLLM hy_v4
    #      template, 2026-11-22). Off is the template word ``no_think`` (enable_thinking is ignored).
    "hy4": ("high", "max"),
    # mistral5  low / high / max, the encoder's own settings (tekken.json model_settings_builder);
    #           every other word lands on one of the three. Measured on Flash 1217, 2026-12-27.
    "mistral5": ("low", "high", "max"),
}
LOCAL_TEMPLATE_OVERRIDES: dict[str, dict[str, str]] = {
    "glm53": GLM53_LOCAL_OVERRIDES,
    "dsv41": {"ultra": "max"},
    "hy4": {"minimal": "high", "low": "high", "medium": "high", "xhigh": "max", "ultra": "max"},
    "mistral5": {"minimal": "low", "medium": "high", "xhigh": "max", "ultra": "max"},
}
# A family whose template has its own word for thinking-off (sent on both fields).
LOCAL_TEMPLATE_OFF: dict[str, str] = {"hy4": "no_think"}


def is_hy4(model: str) -> bool:
    m = (model or "").strip().lower()
    return any(t in m for t in ("hy4", "hunyuan-v4", "hunyuan4"))


def local_template_family(model: str) -> str | None:
    if is_hy4(model):
        return "hy4"
    if is_glm53(model):
        return "glm53"
    if is_dsv41(model):
        return "dsv41"
    if is_mistral5(model):
        return "mistral5"
    return None


def local_wire_effort(effort: str, family: str) -> str | None:
    """The template rung for a Hermes effort word on ``family``; None = send nothing."""
    e = (effort or "").strip().lower()
    if not e:
        return None
    supported = LOCAL_TEMPLATE_EFFORTS.get(family) or ()
    overrides = LOCAL_TEMPLATE_OVERRIDES.get(family) or {}
    try:
        from agent.reasoning_effort import clamp_effort

        return clamp_effort(e, supported, overrides)
    except Exception:
        return overrides.get(e, e if e in supported else "low")


def _nearest(effort: str, rungs: tuple) -> str:
    """A probed ladder has no hand overrides: nearest accepted rung, weaker first, else stronger."""
    from .effort_probe import GRADED

    if effort in rungs:
        return effort
    order = list(GRADED)
    if effort not in order:  # "ultra" and friends: the strongest the server takes
        return rungs[-1]
    i = order.index(effort)
    weaker = [r for r in rungs if order.index(r) < i]
    return weaker[-1] if weaker else rungs[0]


def local_ladder(model: str) -> dict[str, Any] | None:
    """The reasoning ladder for a local model: what the SERVER said it accepts (effort_probe),
    else the measured family table, else None (no graded ladder known).
    {"rungs": (...), "off": word|None, "source": "server"|"table", "family": str|None}"""
    try:
        from .effort_probe import cached_for_model

        got = cached_for_model(model)
    except Exception:
        got = None
    if got:
        return {"rungs": tuple(got["rungs"]), "off": got.get("off"), "source": "server", "family": None}
    family = local_template_family(model)
    if family:
        return {"rungs": LOCAL_TEMPLATE_EFFORTS[family], "off": LOCAL_TEMPLATE_OFF.get(family),
                "source": "table", "family": family}
    return None


def wire_effort(effort: str, model: str) -> str | None:
    """The rung to send for a Hermes effort word on ``model``; None = send nothing."""
    ladder = local_ladder(model)
    if not ladder:
        return None
    if ladder["family"]:
        return local_wire_effort(effort, ladder["family"])
    e = (effort or "").strip().lower()
    return _nearest(e, ladder["rungs"]) if e else None


def is_local_provider(provider: str) -> bool:
    p = (provider or "").strip().lower()
    return p == "custom" or p.startswith("custom:")


def map_request(request: dict[str, Any], model: str) -> dict[str, Any] | None:
    """The rewritten provider kwargs, or None to leave the request untouched.

    Pure: never mutates ``request``. Acts only when the request carries Hermes'
    own ``reasoning_effort`` (i.e. reasoning is configured for this route) —
    a stock request with no reasoning field is passed through unchanged.
    """
    if not isinstance(request, dict):
        return None
    raw = request.get("reasoning_effort")
    if raw is None:
        return None
    effort = str(raw).strip().lower()
    enabled = effort not in ("none", "")
    out = dict(request)
    extra = dict(out.get("extra_body") or {})
    if is_mistral_native(model) or is_mistral5(model):
        extra.pop("chat_template_kwargs", None)  # a Mistral tokenizer 400s on it
        if extra:
            out["extra_body"] = extra
        else:
            out.pop("extra_body", None)
        if not enabled:
            out["reasoning_effort"] = "none"
        else:
            # Collapsing every level to "high" here silently ignored the dial on Mistral 5.
            out["reasoning_effort"] = (wire_effort(effort, model) if is_mistral5(model) else None) or "high"
        return out
    ctk = dict(extra.get("chat_template_kwargs") or {})
    ctk["enable_thinking"] = enabled
    ladder = local_ladder(model)
    if ladder:
        wire = wire_effort(effort, model) if enabled else None
        if wire:
            ctk["reasoning_effort"] = wire
            # Keep the top-level field on the same rung: a template that also reads
            # the request-level effort must never see a word it rejects (dsv41 medium).
            out["reasoning_effort"] = wire
        elif not enabled and ladder.get("off"):
            # Template word, kwargs only: the top-level field is schema-checked (no_think = 400)
            # and the template rejects "none" (Hy4: "should be no_think/high/max").
            ctk["reasoning_effort"] = ladder["off"]
            out.pop("reasoning_effort", None)
        else:
            ctk.pop("reasoning_effort", None)
    extra["chat_template_kwargs"] = ctk
    out["extra_body"] = extra
    return out


def _start_probe(model: str) -> None:
    """Ask the brain for its ladder the first time ``model`` is seen (background, cached)."""
    try:
        from . import effort_probe

        base, key = effort_probe.local_endpoint()
        effort_probe.ensure(base, key, model)
    except Exception:
        logger.debug("keryx-stream: could not start the effort probe", exc_info=True)


def killed(config_value: Any = None) -> bool:
    if os.environ.get("KERYX_THINKING_KWARGS", "").strip().lower() in {"0", "off", "false", "no"}:
        return True
    return config_value is False or str(config_value).strip().lower() in {"off", "false", "no", "0"}


def make_llm_request_middleware(config_value: Any = None):
    """The ``llm_request`` middleware callback (hermes_cli/middleware.py:
    returning ``{"request": {...}}`` replaces the provider kwargs for this attempt)."""

    def keryx_thinking_kwargs(*, request=None, provider="", model="", **_):
        try:
            if killed(config_value) or not is_local_provider(str(provider or "")):
                return None
            name = str(model or (request or {}).get("model") or "")
            _start_probe(name)
            mapped = map_request(request, name)
            if mapped is None or mapped == request:
                return None
            return {"request": mapped, "source": "keryx-stream", "reason": "thinking chat_template_kwargs"}
        except Exception:
            logger.debug("keryx-stream: thinking middleware failed", exc_info=True)
            return None

    return keryx_thinking_kwargs
