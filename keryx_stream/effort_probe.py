"""Ask the local brain which ``reasoning_effort`` words it accepts, instead of trusting a table.

Why (2026-11-22): the brain is hot-swappable. When Hy4 replaced DeepSeek behind the same
endpoint, the hand-measured family table (thinking.LOCAL_TEMPLATE_EFFORTS) kept offering
DeepSeek's ``xhigh`` and Keryx kept drawing a Qwen ladder, and the server answered
``HTTP 400 should be no_think/high/max``. The server already knows its own ladder, so ask it.

How: for a model name not seen before, send each candidate word once on a 1-token request
(``max_tokens: 1``, a few ms each). HTTP 200 = accepted, 400 = rejected. The result is cached
per (endpoint, model). The probe runs in a background thread, so the first request after a
swap uses the table fallback and every later one uses what the server said.

A server that accepts EVERY word is not validating at all (stock vLLM passes an unknown word
straight through), so that result means "unknown" and the table stays in charge.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger("keryx_stream.effort_probe")

# Graded rungs in ladder order, then the template-specific off words.
GRADED = ("minimal", "low", "medium", "high", "xhigh", "max")
OFF_WORDS = ("no_think",)
RETRY_AFTER_S = 600  # a probe that could not reach the server is retried after this long

_lock = threading.Lock()
_results: dict[tuple[str, str], dict[str, Any]] = {}
_inflight: set[tuple[str, str]] = set()
_failed_at: dict[tuple[str, str], float] = {}
_by_model: dict[str, dict[str, Any]] = {}


def _post(base_url: str, key: str, model: str, word: str, timeout: float) -> int:
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1,
            "temperature": 0, "chat_template_kwargs": {"reasoning_effort": word}}
    if word not in OFF_WORDS:
        # An off word is a TEMPLATE word: the OpenAI-schema top-level field rejects it
        # (vLLM literal none/minimal/low/medium/high/xhigh/max), so it travels in kwargs only.
        body["reasoning_effort"] = word
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def probe(base_url: str, key: str, model: str, timeout: float = 60.0, post=_post) -> dict[str, Any] | None:
    """{"rungs": (...accepted graded words...), "off": word|None}, or None when unknown."""
    accepted: list[str] = []
    for word in GRADED + OFF_WORDS:
        code = post(base_url, key, model, word, timeout)
        if code == 200:
            accepted.append(word)
        elif code not in (400, 422):
            return None  # auth, outage, wrong model: we learned nothing about the ladder
    rungs = tuple(w for w in GRADED if w in accepted)
    if not rungs or len(accepted) == len(GRADED + OFF_WORDS):
        return None  # accepts nothing graded, or accepts everything = not validating
    off = next((w for w in OFF_WORDS if w in accepted), None)
    return {"rungs": rungs, "off": off}


def cached(base_url: str, model: str) -> dict[str, Any] | None:
    with _lock:
        return _results.get((base_url, model))


def cached_for_model(model: str) -> dict[str, Any] | None:
    """The newest answer for ``model`` on any endpoint (there is one local brain)."""
    with _lock:
        return _by_model.get(model)


def _run(base_url: str, key: str, model: str) -> None:
    k = (base_url, model)
    try:
        got = probe(base_url, key, model)
    except Exception:
        logger.debug("keryx-stream: effort probe failed for %s", model, exc_info=True)
        got = None
    with _lock:
        _inflight.discard(k)
        if got is not None:
            _results[k] = got
            _by_model[model] = got
            logger.info("keryx-stream: %s accepts reasoning_effort %s (off=%s)", model, "/".join(got["rungs"]), got["off"])
        else:
            _failed_at[k] = time.monotonic()


def ensure(base_url: str, key: str, model: str) -> dict[str, Any] | None:
    """The cached answer for (base_url, model); starts a background probe if there is none yet."""
    if not base_url or not model or os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    k = (base_url, model)
    with _lock:
        if k in _results:
            return _results[k]
        if k in _inflight or time.monotonic() - _failed_at.get(k, -1e9) < RETRY_AFTER_S:
            return None
        _inflight.add(k)
    threading.Thread(target=_run, args=(base_url, key, model), daemon=True,
                     name="keryx-effort-probe").start()
    return None


def local_endpoint() -> tuple[str, str]:
    """(base_url, api_key) of the local brain from the running Hermes config."""
    try:
        from hermes_cli.config import load_config  # type: ignore

        cfg = load_config() or {}
    except Exception:
        try:
            import yaml

            with open(os.path.expanduser("~/.hermes/config.yaml")) as fh:
                cfg = yaml.safe_load(fh) or {}
        except Exception:
            return "", ""
    model = cfg.get("model") or {}
    custom = (cfg.get("providers") or {}).get("custom") or {}
    base = str(model.get("base_url") or custom.get("base_url") or "")
    key = os.path.expandvars(str(custom.get("api_key") or model.get("api_key") or ""))
    if key.startswith("${"):
        key = ""
    return base, key


def reset() -> None:
    """Tests only."""
    with _lock:
        _results.clear()
        _inflight.clear()
        _failed_at.clear()
        _by_model.clear()
