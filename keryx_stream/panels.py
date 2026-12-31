"""The Keryx app's panel routes — everything under ``/keryx/*`` that is not
the token stream: the reasoning dial, slash-command catalog, config knobs and
raw config, brain picker, logs, kanban, skills and their trash, session prune,
pets, the update button and the Shipyard git review surface.

These are plain request/response handlers over the same ``hermes_cli`` /
``agent`` helpers core uses, mounted on the plugin's own server by
``register_panel_routes`` — no hermes-agent file is patched. Anything that can
change the host is operator-gated in config.yaml and inert until configured:
``keryx.git.enabled`` (Shipyard), ``keryx.brains`` (brain swap commands),
``keryx.update`` (update command). Commands never leave the gateway; the app
only ever sees names and labels.
"""
from __future__ import annotations

import asyncio
import functools
import importlib
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

logger = logging.getLogger("keryx_stream.panels")

# The local-brain thinking tables live with the middleware that sends them
# (thinking.py); the capabilities route reads the same table so the app's
# ladder and the wire can never disagree.
from .thinking import (  # noqa: E402
    GLM53_LOCAL_EFFORTS,  # noqa: F401 — re-exported for callers of the 0.3 names
    GLM53_LOCAL_OVERRIDES,  # noqa: F401
    LOCAL_TEMPLATE_OVERRIDES,  # noqa: F401
)
from .thinking import is_dsv41 as _is_dsv41  # noqa: E402,F401
from .thinking import is_glm53 as _is_glm53  # noqa: E402,F401
from .thinking import is_mistral5 as _is_mistral5  # noqa: E402
from .thinking import is_mistral_native as _is_mistral_native  # noqa: E402
from .thinking import local_ladder as _local_ladder  # noqa: E402
from .thinking import wire_effort as _wire_effort  # noqa: E402


def _local_ladder_started(model: str):
    """The model's ladder; also starts the server probe the first time a model is seen."""
    try:
        from . import effort_probe

        base, key = effort_probe.local_endpoint()
        effort_probe.ensure(base, key, model)
    except Exception:
        pass
    return _local_ladder(model)


def _hermes_home() -> Path:
    """The active Hermes home — ``HERMES_HOME`` / the routed profile — never a
    hard-coded ``~/.hermes`` (a profile or a second install lives elsewhere)."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        raw = os.environ.get("HERMES_HOME", "").strip()
        return Path(raw) if raw else Path.home() / ".hermes"


def _config_file() -> Path:
    return _hermes_home() / "config.yaml"


# The generic effort ladder — what an OpenAI-compatible cloud wire accepts when no
# narrower table applies. "none" is Hermes's own disable level (thinking off), so every
# ladder below is served with it up front regardless of the wire.
_GENERIC_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")


def _effort_levels_for(provider: str, model: str) -> list[str] | None:
    """The reasoning levels the wire behind (provider, model) accepts, in ladder order.

    Hermes's own tables (``agent/reasoning_effort.py``, the provider plugins, the
    OpenRouter catalog) are the source of truth — this only picks WHICH table a route reads
    from, the same way the transports do at send time. Returns None for a model with no
    reasoning dial at all (the app renders "no dial" rather than a ladder that 400s).
    Unknown provider → the generic ladder, which is what Hermes itself sends.
    """
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    levels: Any | None = None
    try:
        from agent import reasoning_effort as _re

        if p.startswith("xai") or p in ("x-ai", "grok"):
            from agent.model_metadata import (
                grok_supports_reasoning_effort,
                is_grok_46_family,
            )

            if not grok_supports_reasoning_effort(m):
                return None
            levels = _re.XAI_GROK46_EFFORTS if is_grok_46_family(m) else _re.XAI_LEGACY_EFFORTS
        elif p == "openrouter":
            caps = _moved("hermes_cli.models_reasoning_caps", "hermes_cli.models",
                          "openrouter_model_reasoning_capabilities")(m)
            if caps:
                if not caps.get("supports_reasoning"):
                    return None
                levels = caps.get("supported_efforts") or None
        elif p in ("openai-codex", "codex"):
            levels = _re.codex_supported_efforts(m)
        elif p in ("kimi-coding", "kimi", "moonshot"):
            levels = _re.kimi_supported_efforts(m)
        elif p == "copilot":
            # Gone in Hermes v0.23.3; looked up by name so the plugin still loads there.
            gh_efforts = getattr(importlib.import_module("hermes_cli.models"), "github_model_reasoning_efforts", None)
            levels = (gh_efforts(m) or None) if gh_efforts else None
        elif p == "zai":
            if any(t in m for t in ("glm-5.3", "glm-5-3", "glm-5p3")):
                levels = _re.GLM53_EFFORTS
            elif any(t in m for t in ("glm-5.2", "glm-5-2", "glm-5p2")):
                levels = _re.GLM52_EFFORTS
        elif p == "deepseek" and "v4" in m:
            levels = _re.DEEPSEEK_V4_EFFORTS
        elif p == "ollama-cloud":
            levels = _re.OLLAMA_CLOUD_EFFORTS
        elif p == "meta-ai":
            levels = _re.META_AI_EFFORTS
        elif p == "upstage":
            levels = _re.SOLAR_EFFORTS
        elif p == "actual":
            levels = _re.ACTUAL_RELAY_EFFORTS
    except Exception:
        logger.debug("effort table lookup failed for %s/%s", provider, model, exc_info=True)
        levels = None
    out: list[str] = ["none"]
    for lv in (levels or _GENERIC_EFFORTS):
        s = str(lv).strip().lower()
        if s and s not in out:
            out.append(s)
    return out


def _session_route(session_id: str) -> dict[str, Any]:
    """What state.db persisted for a stored session: its model, billing provider and the
    reasoning config the agent last ran with. {} when the row is unknown (a fresh direct-door
    session has no row until its first prompt) — callers fall back to the global config."""
    sid = str(session_id or "").strip()
    if not sid:
        return {}
    try:
        from . import storage

        row = storage.get_session_row(sid)
    except Exception:
        logger.debug("session route lookup failed for %s", sid, exc_info=True)
        return {}
    if not row:
        return {}
    out: dict[str, Any] = {
        "model": str(row.get("model") or "").strip(),
        "provider": str(row.get("billing_provider") or "").strip().lower(),
    }
    mc = row.get("model_config")
    if isinstance(mc, str):
        try:
            mc = json.loads(mc)
        except Exception:
            mc = None
    rc = (mc or {}).get("reasoning_config") if isinstance(mc, dict) else None
    if isinstance(rc, dict):
        out["effort"] = "none" if rc.get("enabled") is False else str(rc.get("effort") or "").strip().lower()
    return out


def _expand_secret_ref(raw: str) -> str:
    """Resolve a ``${VAR}`` api_key reference the way Hermes would: the process
    env, then the profile secret scope (a scrubbed/multiplexed process has the
    key only there). Unresolvable → ''."""
    value = os.path.expandvars(raw or "")
    if not value.startswith("${"):
        return value
    name = value[2:].split("}", 1)[0].strip()
    try:
        from agent.secret_scope import get_secret

        return str(get_secret(name, "") or "")
    except Exception:
        return ""


def _reasoning_capabilities(
    model: str | None = None,
    provider: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Describe a brain's reasoning dial for the Keryx client.

    Which brain: an explicit (model, provider) pair wins (the direct door knows its
    session's live route from ``model.options``); else the stored session's persisted route
    (state.db) when ``session_id`` is given; else the global config.yaml default — the
    pre-2.6.3 behaviour, and still what the Matrix door gets. Reads config.yaml fresh on
    every call so a /model or /reasoning --global change is reflected immediately.

    Levels come from Hermes's own per-provider effort tables (see ``_effort_levels_for``)
    — a Grok session gets Grok's ladder, not the local brain's. Local custom providers keep
    the on-device rules (older Mistral = binary switch; a local family's own ladder).
    """
    cfg_model = ""
    cfg_provider = ""
    effort = "medium"
    show = True
    room_profiles: dict[str, str] = {}
    local_slugs: set = set()
    try:
        safe_load, _ = _yaml()
        cfg = safe_load(_config_file().read_text()) or {}
        model_cfg = cfg.get("model") or {}
        cfg_provider = str(model_cfg.get("provider", "") or "").strip().lower()
        # ``model.default`` is the key current configs use; ``model``/``name`` are legacy spellings.
        cfg_model = str(
            model_cfg.get("default") or model_cfg.get("model") or model_cfg.get("name") or ""
        ).strip()
        base = str(model_cfg.get("base_url", "") or "").strip()
        providers_cfg = cfg.get("providers") or {}
        if isinstance(providers_cfg, dict):
            # User-configured endpoints (home-brain → localhost:8000) are local brains too:
            # a session billed to that slug must read the local ladder, not a cloud one.
            local_slugs = {
                str(k).strip().lower()
                for k, v in providers_cfg.items()
                if isinstance(v, dict) and str(v.get("base_url") or "").strip()
            }
        if (cfg_provider == "custom" or cfg_provider.startswith("custom:")) and base:
            # Brain hot-swaps (Spire systemd templates) change what's served without touching
            # config.yaml — ask the live endpoint what it actually is.
            try:
                import urllib.request as _rq

                # The endpoint may require the provider's key (brain lockdown): send the same
                # bearer Hermes sends, resolving a ``${VAR}`` reference from the environment.
                _probe_key = str((providers_cfg.get("custom") or {}).get("api_key") or "").strip() \
                    if isinstance(providers_cfg, dict) else ""
                _probe_key = _expand_secret_ref(_probe_key)
                _req = _rq.Request(base.rstrip("/") + "/models")
                if _probe_key:
                    _req.add_header("Authorization", "Bearer " + _probe_key)
                with _rq.urlopen(_req, timeout=2) as resp:
                    data = json.loads(resp.read().decode())
                served = [m.get("id", "") for m in data.get("data", []) if isinstance(m, dict)]
                if served and served[0]:
                    cfg_model = served[0]
            except Exception:
                pass
        if not cfg_model:
            for entry in providers_cfg.values() if isinstance(providers_cfg, dict) else ():
                if isinstance(entry, dict) and str(entry.get("base_url", "")).strip() == base:
                    cfg_model = str(entry.get("model") or entry.get("name") or "").strip()
                    if cfg_model:
                        break
        agent_cfg = cfg.get("agent") or {}
        # The global effort lives under model: in current configs (agent: is the legacy spot,
        # and the subagents block's '' must never win) — model wins, then agent, then medium.
        effort = str(
            model_cfg.get("reasoning_effort")
            or agent_cfg.get("reasoning_effort")
            or "medium"
        ).strip().lower()
        display = ((cfg.get("display") or {}).get("platforms") or {}).get("matrix") or {}
        show = bool(display.get("show_reasoning", True))
        # Which agent profile answers in which Matrix room (the routing-only multiplex map).
        # Keryx shows this as a profile chip next to the room name.
        rp = ((cfg.get("platforms") or {}).get("matrix") or {}).get("room_profile_map") or {}
        if isinstance(rp, dict):
            room_profiles = {str(k): str(v) for k, v in rp.items() if k and v}
    except Exception:
        logger.debug("capabilities config read failed", exc_info=True)

    # Resolve the target brain: explicit pair → stored session → global.
    scope = "global"
    model = str(model or "").strip()
    provider = str(provider or "").strip().lower()
    if model or provider:
        scope = "session"
        model = model or cfg_model
        provider = provider or cfg_provider
        # The pair names the brain; the row (when there is one) still knows the level the
        # session last ran with, which the global default does not.
        route = _session_route(session_id or "")
        if route.get("effort"):
            effort = route["effort"]
    else:
        route = _session_route(session_id or "")
        if route.get("model") or route.get("provider"):
            scope = "session"
            model = route.get("model") or cfg_model
            provider = route.get("provider") or cfg_provider
            if route.get("effort"):
                effort = route["effort"]
        else:
            model, provider = cfg_model, cfg_provider
    # A stored session that predates provider stamping ('' billing_provider) ran on the
    # global default — never mistake it for a cloud route.
    if not provider:
        provider = cfg_provider

    local = provider == "custom" or provider.startswith("custom:") or provider in local_slugs
    if local and _is_mistral_native(model) and not _is_mistral5(model):
        # Mistral-native tokenizers before Mistral 5 accept only none/high on reasoning_effort —
        # for them a binary switch is the honest declaration. Mistral 5 is graded (its ladder).
        reasoning: dict[str, Any] = {
            "mode": "binary",
            "levels": ["none", "high"],
            "labels": {"none": "Off", "high": "On"},
            "current": "none" if effort == "none" else "high",
        }
    elif local and _local_ladder_started(model):
        # The rungs the SERVER accepts (effort_probe), else the measured family table,
        # plus Hermes's thinking-off.
        ladder = _local_ladder(model) or {}
        reasoning = {
            "mode": "effort",
            "levels": ["none", *ladder["rungs"]],
            "labels": {"none": "Off"},
            "current": effort if effort == "none" else (_wire_effort(effort, model) or effort),
            "source": ladder["source"],
        }
    elif local:
        # The local serving stack (patched qwen-family templates) validates effort levels —
        # operator-confirmed on-device 2026-08-19: the accepted set is low/medium/xhigh (plus
        # none for thinking-off). Do NOT collapse this to a binary switch: the levels are real
        # on this stack, and the earlier binary declaration was the bug, not the ladder.
        reasoning = {
            "mode": "effort",
            "levels": ["none", "low", "medium", "xhigh"],
            "labels": {"none": "Off"},
            "current": effort,
        }
    else:
        levels = _effort_levels_for(provider, model)
        if levels is None:
            # No reasoning dial on this wire (grok-4 / grok-4-fast, a non-reasoning
            # OpenRouter route): Hermes sends no effort at all, so offer none.
            reasoning = {"mode": "none", "levels": [], "labels": {}, "current": ""}
        else:
            reasoning = {
                "mode": "effort",
                "levels": levels,
                "labels": {"none": "Off"},
                "current": effort,
            }
    return {
        "model": model,
        "provider": provider,
        # Whose dial this is: "session" when a session/model was resolved, "global" when
        # the answer is config.yaml's default (the Matrix door, or a session with no row yet).
        "scope": scope,
        "reasoning": reasoning,
        "show_reasoning": show,
        "room_profiles": room_profiles,
        # The Shipyard door (git review) — the app gates the drawer entry on this,
        # never on a 403 probe.
        "git": _shipyard_enabled(),
    }




def _gateway_commands() -> list[dict[str, Any]]:
    """The slash commands actually available on THIS gateway, from hermes' own
    command registry (single source of truth) plus any plugin-registered
    commands — so a client's "/" autocomplete reflects the installed system
    instead of a hardcoded guess."""
    out: list[dict[str, Any]] = []
    try:
        from hermes_cli.commands import COMMAND_REGISTRY

        for cmd in COMMAND_REGISTRY:
            if cmd.cli_only and not cmd.gateway_config_gate:
                continue
            if cmd.name == "start":  # platform start-ping ack, not a user command
                continue
            out.append({
                "cmd": f"/{cmd.name}",
                "description": cmd.description,
                "category": cmd.category,
                "args_hint": cmd.args_hint or "",
                "aliases": [f"/{a}" for a in cmd.aliases],
            })
    except Exception:
        logger.debug("keryx: command registry unavailable", exc_info=True)
    try:
        from hermes_cli.plugins import get_plugin_commands

        # name → {handler, description, plugin}
        for name, meta in (get_plugin_commands() or {}).items():
            slug = f"/{str(name).lstrip('/')}"
            if any(c["cmd"] == slug for c in out):
                continue
            desc = meta.get("description", "") if isinstance(meta, dict) else str(meta)
            out.append({
                "cmd": slug,
                "description": str(desc or "Plugin command"),
                "category": "Plugin",
                "args_hint": "",
                "aliases": [],
            })
    except Exception:
        logger.debug("keryx: plugin commands unavailable", exc_info=True)
    return out


def make_commands_handler(check_auth):
    """aiohttp handler for ``GET /keryx/commands`` (wired in api_server.py)."""
    from aiohttp import web

    async def handle_keryx_commands(request: web.Request) -> web.Response:
        auth_err = check_auth(request)
        if auth_err is not None:
            return auth_err
        cmds = await asyncio.to_thread(_gateway_commands)
        return web.json_response({"commands": cmds})

    return handle_keryx_commands


def make_capabilities_handler(check_auth):
    """aiohttp handler for ``GET /keryx/capabilities`` (wired in api_server.py)."""
    from aiohttp import web

    async def handle_keryx_capabilities(request: web.Request) -> web.Response:
        auth_err = check_auth(request)
        if auth_err is not None:
            return auth_err
        # ?model=&provider= (the direct door's live route) or ?session_id= (a stored
        # session's persisted route) scope the answer to one brain; bare = the global default.
        q = request.query
        model = str(q.get("model") or "").strip()[:200]
        provider = str(q.get("provider") or "").strip()[:64]
        session_id = str(q.get("session_id") or "").strip()[:200]
        # Config read + live-model probe + state.db lookup all block — keep them off the loop.
        caps = await asyncio.to_thread(_reasoning_capabilities, model, provider, session_id)
        return web.json_response(caps)

    return handle_keryx_capabilities




# ---------------------------------------------------------------------------
# Kanban board (Keryx 1.6 "Missions") — read/create/comment over the agent's
# task board. State TRANSITIONS (complete/block/claim) stay agent-side on
# purpose: the dispatcher owns those; the phone reads, creates, and comments.
# The exceptions are verdicts that are the owner's job by design: /reply may
# unblock a card waiting on its owner, /approve and /request-changes close or
# bounce a card awaiting review — through the same kanban_db calls the CLI uses.
#
# The pure helpers below take an open sqlite connection and return plain
# dicts, so they unit-test against a temp board without aiohttp or a gateway.
# All writes go through hermes_cli.kanban_db — the same code path the agent's
# kanban_* tools use (WAL, schema migrations, event log, validation).
# ---------------------------------------------------------------------------

# Comment/created_by identity for phone-originated writes. Fixed server-side
# (not caller-supplied) for the same reason kanban_comment derives its author
# from runtime identity: a forged author like "hermes-system" would read as a
# system directive in future worker context.
KANBAN_ACTOR = "keryx"
# Author of a /reply, /approve, /request-changes — the owner's verdict on a card.
# Fixed server-side (config, never the request): the app is the owner's own
# device, so its word reads to the next worker as the human's, never as a
# caller's claim. ``keryx_stream.kanban.owner`` in config.yaml names them.
KANBAN_OWNER_DEFAULT = "owner"


def _kanban_owner() -> str:
    try:
        from hermes_cli.config import load_config

        block = ((load_config() or {}).get("keryx_stream") or {}).get("kanban") or {}
        name = str(block.get("owner") or "").strip()
        if name and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            return name
    except Exception:
        logger.debug("keryx kanban owner unreadable", exc_info=True)
    return KANBAN_OWNER_DEFAULT


# Fields safe + useful for the app. Excludes claim locks, workspace paths,
# idempotency keys — dispatcher internals the phone has no business rendering.
_KANBAN_SUMMARY_FIELDS = (
    "id", "title", "assignee", "status", "priority", "created_by",
    "created_at", "started_at", "completed_at", "consecutive_failures",
    "block_kind",
)
_KANBAN_DETAIL_FIELDS = _KANBAN_SUMMARY_FIELDS + (
    "body", "result", "last_failure_error", "goal_mode", "max_runtime_seconds",
    "last_heartbeat_at", "workspace_kind", "project_id",
    # v0.20 per-task overrides — settable from the phone via /task/{id}/settings.
    "model_override", "provider_override", "reasoning_effort",
    "block_recurrences", "max_retries", "skills",
)

# Card excerpts: enough for two lines on a phone; the detail sheet has the rest.
_KANBAN_EXCERPT = 240
# Kinds a worker parks by itself and clears by itself — not the owner's job.
_KANBAN_SELF_CLEARING_BLOCKS = ("dependency", "transient")
# A crash/failure streak is history once a later run ended some other way.
_KANBAN_FAILURE_DIAGS = ("repeated_crashes", "repeated_failures")
_KANBAN_FAILED_OUTCOMES = ("crashed", "timed_out", "spawn_failed", "gave_up")


def _yaml():
    """``(safe_load, YAMLError)`` with Hermes' own YAML policy: ``hermes_yaml`` (ruamel, YAML 1.1,
    duplicate keys rejected) on current Hermes, which no longer ships PyYAML; PyYAML on releases
    from before ``hermes_yaml`` existed. Reading config the way the gateway reads it means the raw
    editor refuses exactly what the gateway would refuse."""
    try:
        import hermes_yaml

        return hermes_yaml.safe_load, hermes_yaml.YAMLError
    except ImportError:
        import yaml

        return yaml.safe_load, yaml.YAMLError


def _moved(new_module: str, old_module: str, name: str):
    """A helper Hermes relocated: take it from its current home, fall back to
    where older releases keep it. Hermes refuses to load a plugin that imports
    a retired path (`hermes plugins compat`), so the old home is only ever
    reached by name, on a release where the new module doesn't exist yet."""
    try:
        return getattr(importlib.import_module(new_module), name)
    except (ImportError, AttributeError):
        return getattr(importlib.import_module(old_module), name)


def _kanban_connect(board: str | None = None):
    """Same lazy import + board resolution chain as tools/kanban_tools.py."""
    from hermes_cli import kanban_db as kb

    connect = _moved("hermes_cli.kanban_db_connect", "hermes_cli.kanban_db", "connect")
    return kb, connect(board=board)


def _task_dict(task: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    d = {f: getattr(task, f, None) for f in fields}
    # 200-char excerpt is enough for a card; detail carries the full body.
    if "body" not in fields:
        body = getattr(task, "body", None) or ""
        d["body_excerpt"] = body[:200]
    return d


def _excerpt(text: str | None) -> str | None:
    if not text:
        return None
    text = text.strip()
    return text if len(text) <= _KANBAN_EXCERPT else text[: _KANBAN_EXCERPT - 1].rstrip() + "…"


def _placeholders(ids: list[str]) -> str:
    return ",".join("?" * len(ids))


def _latest_event_payloads(conn: Any, task_ids: list[str], kind: str) -> dict[str, dict[str, Any]]:
    """{task_id: payload of its newest [kind] event} in one query."""
    if not task_ids:
        return {}
    rows = conn.execute(
        f"SELECT task_id, payload FROM task_events WHERE kind = ? AND task_id IN ({_placeholders(task_ids)}) "
        "ORDER BY id ASC",
        (kind, *task_ids),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        payload = r["payload"]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {"reason": payload}
        out[r["task_id"]] = payload if isinstance(payload, dict) else {}
    return out


def _kanban_diagnostics(kb: Any, conn: Any, task_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """{task_id: [diagnostic]} — the same rules `hermes kanban diag` and the
    dashboard run (hermes_cli.kanban_diagnostics), three aggregate queries.
    Each diagnostic gains `stale`: a crash/failure streak that a later run has
    already outlived, so the phone can dim it instead of crying wolf. Never
    raises — a missing module or a broken rule costs the badge, not the board."""
    if not task_ids:
        return {}
    try:
        from hermes_cli import kanban_diagnostics as kd
        from hermes_cli.config import load_config

        cfg = kd.config_from_runtime_config(load_config())
        ph = _placeholders(task_ids)
        rows = conn.execute(f"SELECT * FROM tasks WHERE id IN ({ph})", tuple(task_ids)).fetchall()

        def by_task(table: str) -> dict[str, list]:
            grouped: dict[str, list] = {tid: [] for tid in task_ids}
            for row in conn.execute(
                f"SELECT * FROM {table} WHERE task_id IN ({ph}) ORDER BY id", tuple(task_ids)
            ).fetchall():
                grouped.setdefault(row["task_id"], []).append(row)
            return grouped

        events, runs = by_task("task_events"), by_task("task_runs")
        graphs = kb.task_graph_contexts(conn, task_ids) if hasattr(kb, "task_graph_contexts") else {}
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            tid = r["id"]
            diags = kd.compute_task_diagnostics(r, events[tid], runs[tid], config=cfg, graph=graphs.get(tid))
            if not diags:
                continue
            last_run = runs[tid][-1] if runs[tid] else None
            outlived = bool(
                last_run is not None
                and last_run["outcome"] is not None
                and last_run["outcome"] not in _KANBAN_FAILED_OUTCOMES
            )
            items = []
            for d in diags:
                item = d.to_dict()
                item["stale"] = outlived and item.get("kind") in _KANBAN_FAILURE_DIAGS
                items.append(item)
            out[tid] = items
        return out
    except Exception:
        logger.debug("keryx kanban diagnostics unavailable", exc_info=True)
        return {}


def _diag_badge(diags: list[dict[str, Any]]) -> dict[str, Any] | None:
    """{count, severity, stale} for a card — severity of the worst live one."""
    if not diags:
        return None
    order = ("warning", "error", "critical")
    live = [d for d in diags if not d.get("stale")]
    pool = live or diags
    worst = max(pool, key=lambda d: order.index(d["severity"]) if d.get("severity") in order else -1)
    return {"count": len(diags), "severity": worst.get("severity"), "stale": not live}


def _needs_you(status: str, block_kind: str | None) -> bool:
    """The card is waiting on its owner: a review, or a block no worker will
    clear by itself (needs_input / capability / an unkinded manual block)."""
    if status == "review":
        return True
    return status == "blocked" and block_kind not in _KANBAN_SELF_CLEARING_BLOCKS


def _review_digests(conn: Any, task_ids: list[str]) -> dict[str, str]:
    """{task_id: body of its newest "REVIEW DIGEST" comment} — the lane-autonomy digest a
    worker posts beside kanban_request_review, which says more than the handoff line."""
    if not task_ids:
        return {}
    rows = conn.execute(
        f"SELECT task_id, body FROM task_comments WHERE task_id IN ({_placeholders(task_ids)}) "
        "AND UPPER(SUBSTR(LTRIM(body), 1, 13)) = 'REVIEW DIGEST' ORDER BY id ASC",
        tuple(task_ids),
    ).fetchall()
    return {r["task_id"]: r["body"] for r in rows}


def _ask_of(
    status: str, blocked: dict[str, Any], review: dict[str, Any], summary: str | None,
    digest: str | None = None,
) -> str | None:
    """What the card is asking for, in the worker's own words."""
    if status == "blocked":
        return (blocked.get("reason") or "").strip() or None
    if status == "review":
        if digest:
            return digest.strip()
        asked = (review.get("summary") or "").strip()
        # A one-character handoff ('x') is a CLI slip; the run summary says more.
        return asked if len(asked) > 3 else (summary or asked or None)
    return None


def kanban_board_snapshot(kb: Any, conn: Any) -> dict[str, Any]:
    """Tasks grouped by raw status. Column layout is the client's decision —
    grouping by status here means a future status never breaks old apps."""
    tasks = kb.list_tasks(conn, include_archived=False, order_by="priority")
    ids = [t.id for t in tasks]
    summaries = kb.latest_summaries(conn, ids) if hasattr(kb, "latest_summaries") else {}
    waiting = [t.id for t in tasks if t.status in ("blocked", "review")]
    blocked = _latest_event_payloads(conn, waiting, "blocked")
    review = _latest_event_payloads(conn, waiting, "review_requested")
    digests = _review_digests(conn, [t.id for t in tasks if t.status == "review"])
    diags = _kanban_diagnostics(kb, conn, ids)
    by_status: dict[str, list] = {}
    for t in tasks:
        d = _task_dict(t, _KANBAN_SUMMARY_FIELDS)
        summary = summaries.get(t.id)
        d["latest_summary_excerpt"] = _excerpt(summary)
        d["ask_excerpt"] = _excerpt(
            _ask_of(t.status, blocked.get(t.id, {}), review.get(t.id, {}), summary, digests.get(t.id))
        )
        d["needs_you"] = _needs_you(t.status, getattr(t, "block_kind", None))
        d["diagnostics"] = _diag_badge(diags.get(t.id, []))
        by_status.setdefault(t.status, []).append(d)
    return {
        "board": kb.get_current_board(),
        "tasks": by_status,
        "counts": {s: len(v) for s, v in by_status.items()},
        "needs_you": sum(1 for v in by_status.values() for d in v if d["needs_you"]),
    }


def _run_dict(r: Any) -> dict[str, Any]:
    ended = getattr(r, "ended_at", None)
    return {
        "id": r.id, "profile": r.profile, "status": r.status, "outcome": r.outcome,
        "summary": r.summary, "error": r.error,
        "started_at": r.started_at, "ended_at": ended,
        "duration_seconds": (ended - r.started_at) if ended and r.started_at else None,
    }


# --- run → worker session ------------------------------------------------------
# Every dispatcher-spawned worker is its own Hermes session (source='kanban'),
# titled after the card (agent/title_generator.py ``_kanban_task_title``), but
# task_runs keeps no session id. The link is recovered by time + title: the
# worker's session starts a few seconds after its run is claimed, inside the
# run's window. Nothing here may fail the detail route — every miss is None.

_RUN_SESSION_SLACK_S = 5.0
# The worker log holds one ``Session: <id>`` line per run that exited cleanly.
_WORKER_LOG_SESSION = re.compile(r"^Session:\s+(\S+)\s*$", re.MULTILINE)
_WORKER_LOG_MAX_BYTES = 8 * 1024 * 1024  # a log this big is not worth a detail read


def _worker_session_title(title: str) -> str:
    """The session title a worker for this card gets: whitespace-collapsed and
    capped exactly as ``_kanban_task_title`` does (room kept for a `` #N`` suffix)."""
    title = " ".join((title or "").split())
    try:
        from . import storage

        cap = storage.max_title_length() - 4
    except Exception:
        cap = 96
    if len(title) > cap:
        title = title[: cap - 1].rstrip() + "…"
    return title


def _profile_state_db(profile: Any) -> Path | None:
    """state.db of the profile a run's worker ran under — workers write their
    session to THEIR profile's home, not the gateway's. None = unresolvable."""
    name = str(profile or "").strip() or "default"
    try:
        from hermes_cli.profiles import get_profile_dir

        return Path(get_profile_dir(name)) / "state.db"
    except Exception:
        # Older Hermes without profiles.get_profile_dir: only the home we run in.
        return _hermes_home() / "state.db" if name == "default" else None


# The dispatcher's worker prompt (kanban_db_dispatch ``work kanban task <id>``).
# Cards may share a title; a session whose prompt names ANOTHER task is not ours.
_WORKER_PROMPT_TASK = re.compile(r"^\s*work kanban task (\S+)")


def _kanban_sessions(db_path: Path, task_id: str, titles: list[str], prefixes: list[str],
                     lo: float, hi: float) -> list[tuple[str, float]]:
    """(id, started_at) of kanban-sourced sessions in [lo, hi] carrying one of
    the card's titles. A plain read-only connection rather than SessionDB():
    constructing SessionDB runs its guard/repair/migration path and it has no
    public "by source in a time window" read — this is one indexed SELECT that
    can never write to another profile's database."""
    import sqlite3

    if not db_path.is_file():
        return []
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
    try:
        clauses = ["s.title = ?"] * len(titles) + ["substr(s.title, 1, ?) = ?"] * len(prefixes)
        params: list[Any] = list(titles)
        for p in prefixes:
            params += [len(p), p]
        rows = conn.execute(
            "SELECT s.id, s.started_at, (SELECT substr(m.content, 1, 200) FROM messages m "
            "WHERE m.session_id = s.id AND m.role = 'user' ORDER BY m.id LIMIT 1) "
            "FROM sessions s WHERE s.source = 'kanban' "
            f"AND s.started_at BETWEEN ? AND ? AND ({' OR '.join(clauses)})",
            (lo, hi, *params),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for sid, started, prompt in rows:
        if not sid or started is None:
            continue
        named = _WORKER_PROMPT_TASK.match(prompt) if isinstance(prompt, str) else None
        if named and named.group(1) != task_id:
            continue
        out.append((str(sid), float(started)))
    return out


def _pair_run_sessions(windows: list[tuple[float, float]],
                       sessions: list[tuple[str, float]]) -> list[str | None]:
    """Give each run window the session that started closest to its start, one
    session per run: back-to-back runs (a review hand-off opens a new run in the
    same second) can both contain one worker's start, and it belongs to one."""
    pairs = sorted(
        (abs(started - start), i, j)
        for i, (start, end) in enumerate(windows)
        for j, (_sid, started) in enumerate(sessions)
        if start - _RUN_SESSION_SLACK_S <= started <= end + _RUN_SESSION_SLACK_S
    )
    out: list[str | None] = [None] * len(windows)
    taken: set[int] = set()
    for _dist, i, j in pairs:
        if out[i] is None and j not in taken:
            out[i] = sessions[j][0]
            taken.add(j)
    return out


def _log_session_ids(kb: Any, task_id: str) -> list[str]:
    """``Session:`` ids from the task's worker log, oldest first ([] on any miss)."""
    try:
        path = Path(kb.worker_log_path(task_id))
        if not path.is_file() or path.stat().st_size > _WORKER_LOG_MAX_BYTES:
            return []
        return _WORKER_LOG_SESSION.findall(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        logger.debug("keryx kanban worker log unreadable for %s", task_id, exc_info=True)
        return []


def _run_session_ids(kb: Any, task: Any, runs: list[Any]) -> list[str | None]:
    """The worker session of each run, aligned with ``runs``; None where unknown."""
    out: list[str | None] = [None] * len(runs)
    if not runs:
        return out
    try:
        import time

        now = time.time()
        title = _worker_session_title(getattr(task, "title", "") or "")
        fallback = f"Kanban task {task.id}"
        titles = [t for t in (title, fallback) if t]
        prefixes = [f"{t} #" for t in titles]
        by_profile: dict[str, list[int]] = {}
        for i, r in enumerate(runs):
            if getattr(r, "started_at", None) is not None:
                by_profile.setdefault(str(getattr(r, "profile", None) or "").strip() or "default", []).append(i)
        for profile, idx in by_profile.items():
            db_path = _profile_state_db(profile)
            if db_path is None:
                continue
            windows = [(float(runs[i].started_at),
                        float(runs[i].ended_at if runs[i].ended_at is not None else now)) for i in idx]
            try:
                sessions = _kanban_sessions(
                    db_path, task.id, titles, prefixes,
                    min(w[0] for w in windows) - _RUN_SESSION_SLACK_S,
                    max(w[1] for w in windows) + _RUN_SESSION_SLACK_S,
                )
            except Exception:
                logger.debug("keryx kanban sessions unreadable in %s", db_path, exc_info=True)
                continue
            for i, sid in zip(idx, _pair_run_sessions(windows, sessions), strict=True):
                out[i] = sid
        if None in out:
            # Pairing log lines by position is only sound when every run left one.
            logged = _log_session_ids(kb, task.id)
            if logged and len(logged) == len(runs):
                claimed = {s for s in out if s}
                out = [s or (logged[i] if logged[i] not in claimed else None) for i, s in enumerate(out)]
    except Exception:
        logger.debug("keryx kanban run sessions unavailable for %s", getattr(task, "id", "?"), exc_info=True)
        return [None] * len(runs)
    return out


def _link_rows(kb: Any, conn: Any, ids: list[str]) -> list[dict[str, Any]]:
    out = []
    for tid in ids:
        t = kb.get_task(conn, tid)
        out.append({"id": tid, "title": t.title if t else tid, "status": t.status if t else None})
    return out


def kanban_task_detail(kb: Any, conn: Any, task_id: str) -> dict[str, Any] | None:
    task = kb.get_task(conn, task_id)
    if task is None:
        return None
    detail = _task_dict(task, _KANBAN_DETAIL_FIELDS)
    summary = kb.latest_summary(conn, task_id) if hasattr(kb, "latest_summary") else None
    blocked = _latest_event_payloads(conn, [task_id], "blocked").get(task_id, {})
    review = _latest_event_payloads(conn, [task_id], "review_requested").get(task_id, {})
    detail["latest_summary"] = summary
    digest = _review_digests(conn, [task_id]).get(task_id) if task.status == "review" else None
    detail["ask"] = _ask_of(task.status, blocked, review, summary, digest)
    detail["block_reason"] = (blocked.get("reason") or None) if task.status == "blocked" else None
    detail["needs_you"] = _needs_you(task.status, getattr(task, "block_kind", None))
    runs = kb.list_runs(conn, task_id) if hasattr(kb, "list_runs") else []
    attachments = kb.list_attachments(conn, task_id) if hasattr(kb, "list_attachments") else []
    return {
        "task": detail,
        "comments": [
            {"id": c.id, "author": c.author, "body": c.body, "created_at": c.created_at}
            for c in kb.list_comments(conn, task_id)
        ],
        "events": [
            {"id": e.id, "kind": e.kind, "payload": e.payload, "created_at": e.created_at,
             "run_id": getattr(e, "run_id", None)}
            for e in kb.list_events(conn, task_id)[-50:]
        ],
        "runs": [
            {**_run_dict(r), "session_id": sid}
            for r, sid in zip(runs, _run_session_ids(kb, task, runs), strict=True)
        ],
        "diagnostics": _kanban_diagnostics(kb, conn, [task_id]).get(task_id, []),
        "parents": _link_rows(kb, conn, kb.parent_ids(conn, task_id)),
        "children": _link_rows(kb, conn, kb.child_ids(conn, task_id)),
        # stored_path stays server-side: the phone renders names, not host paths.
        "attachments": [
            {"id": a.id, "filename": a.filename, "content_type": a.content_type,
             "size": a.size, "uploaded_by": a.uploaded_by, "created_at": a.created_at}
            for a in attachments
        ],
    }


def kanban_create(kb: Any, conn: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Create a mission. Mirrors kanban_create tool semantics: assignee is
    required (the dispatcher only spawns assigned tasks); triage=True parks it
    spec-first instead of letting the dispatcher pick it up immediately."""
    title = str(payload.get("title") or "").strip()
    assignee = str(payload.get("assignee") or "").strip()
    if not title:
        raise ValueError("title is required")
    if not assignee:
        raise ValueError("assignee is required (which profile runs this mission)")
    task_id = kb.create_task(
        conn,
        title=title,
        body=payload.get("body"),
        assignee=assignee,
        priority=int(payload.get("priority") or 0),
        triage=bool(payload.get("triage", False)),
        goal_mode=bool(payload.get("goal_mode", False)),
        created_by=KANBAN_ACTOR,
    )
    task = kb.get_task(conn, task_id)
    return {"task_id": task_id, "status": task.status if task else None}


def kanban_comment(kb: Any, conn: Any, task_id: str, body: str) -> dict[str, Any]:
    cid = kb.add_comment(conn, task_id, author=KANBAN_ACTOR, body=body)
    return {"task_id": task_id, "comment_id": cid}


def kanban_reply(kb: Any, conn: Any, task_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The owner answers a card that asked for something: a comment in the
    owner's name, then — if asked — unblock, so the next run reads the answer.
    The one state transition the phone makes, and only blocked → its resume
    phase through kanban_db.unblock_task (the same call `hermes kanban
    unblock` makes). None = unknown task."""
    text = str(payload.get("body") or "").strip()
    if not text:
        raise ValueError("body is required")
    task = kb.get_task(conn, task_id)
    if task is None:
        return None
    cid = kb.add_comment(conn, task_id, author=_kanban_owner(), body=text)
    unblocked = False
    if payload.get("unblock") and task.status in ("blocked", "scheduled"):
        unblocked = bool(kb.unblock_task(conn, task_id))
    after = kb.get_task(conn, task_id)
    return {
        "task_id": task_id, "comment_id": cid, "unblocked": unblocked,
        "status": after.status if after else None,
    }


def kanban_approve(kb: Any, conn: Any, task_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The owner's review verdict, yes: a card awaiting review → done through
    kanban_db.complete_task (the call `hermes kanban complete` makes; `review` is
    the status it accepts "for human approval"). The note lands as the closing
    run's summary and, when given, as a comment in the owner's name. Only a
    card IN review: a reviewer run in flight is its reviewer's to close."""
    task = kb.get_task(conn, task_id)
    if task is None:
        return None
    if task.status != "review":
        raise ValueError(f"only a card awaiting review can be approved (this one is {task.status})")
    note = str(payload.get("note") or "").strip()
    if note:
        kb.add_comment(conn, task_id, author=_kanban_owner(), body=f"APPROVED: {note}")
    ok = bool(kb.complete_task(conn, task_id, summary=note or "Approved by the owner from Keryx"))
    if not ok:
        raise ValueError("could not complete: a parent card reopened, or the card moved on")
    after = kb.get_task(conn, task_id)
    return {"task_id": task_id, "completed": True, "status": after.status if after else None}


def kanban_request_changes(kb: Any, conn: Any, task_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The owner's review verdict, no: back to the implementer with a reason.
    Two review shapes, the same two paths the CLI has:
    - a reviewer run in flight (running, claimed from review) → kanban_db.request_changes,
      exactly `hermes kanban request-changes <id> <reason>`;
    - a card parked in `review` (nobody claimed it) → kanban_db.reopen_review_task plus a
      "CHANGES REQUESTED: …" comment, exactly `hermes kanban reopen-review <id> --reason`,
      because request_changes refuses a card with no active review run."""
    task = kb.get_task(conn, task_id)
    if task is None:
        return None
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        raise ValueError("reason is required (what has to change before re-review)")
    if task.status == "review":
        redact = getattr(kb, "redact_review_value", None)
        clean = str(redact(reason)).strip() if redact else reason
        if not kb.reopen_review_task(conn, task_id):
            raise ValueError("could not reopen: the card left review")
        kb.add_comment(conn, task_id, author=_kanban_owner(), body=f"CHANGES REQUESTED: {clean}")
        routed = None
    else:
        ok, detail = kb.request_changes(conn, task_id, reason=reason)
        if not ok:
            raise ValueError(f"cannot request changes: {detail or 'not in review'}")
        routed = detail
    after = kb.get_task(conn, task_id)
    return {
        "task_id": task_id, "status": after.status if after else None,
        "assignee": after.assignee if after else None, "routed_to": routed,
    }


# The owner's hands on a card (Keryx 2.14): the moves `hermes kanban` has that
# are not an answer to an ask. Each verb is the one kanban_db call its CLI verb
# makes; a note, when given, lands first as a "PREFIX: note" comment in the
# owner's name, the way the CLI's --reason does.
_KANBAN_ACTIONS: dict[str, str] = {
    "unblock": "UNBLOCK",      # blocked/scheduled → its resume phase
    "promote": "PROMOTE",      # triage → todo/ready; todo/blocked → ready (refused while a parent is open)
    "reclaim": "RECLAIM",      # running → ready: release a hung or wrong run
    "reassign": "REASSIGN",    # hand to another profile (reclaims first if running)
    "block": "BLOCKED",        # park it as needing you
    "complete": "DONE",        # mark done by hand
    "archive": "ARCHIVE",      # off the board
}


def _specify_triage(kb: Any) -> Any:
    """Hermes' triage → todo call, or None: in kanban_db through v1.1.2, in kanban_triage.promote
    after. The new one refuses a card Hermes parked for looping unless a person named it; here
    the owner did."""
    fn = getattr(kb, "specify_triage_task", None)
    if callable(fn):
        return fn
    try:
        fn = importlib.import_module("hermes_cli.kanban_triage.promote").specify_triage_task
    except (ImportError, AttributeError):
        return None
    return functools.partial(fn, allow_loop_parked=True)


def kanban_action(kb: Any, conn: Any, task_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """One owner move on a card. ``action`` is a key of _KANBAN_ACTIONS; ``note``
    is optional (required for ``block``, which needs a reason the worker reads);
    ``assignee`` is required for ``reassign``. A refused move is a ValueError
    naming why, so the phone can say it. None = unknown task."""
    action = str(payload.get("action") or "").strip().lower()
    if action not in _KANBAN_ACTIONS:
        raise ValueError(f"unknown action {action!r} (one of: {', '.join(_KANBAN_ACTIONS)})")
    task = kb.get_task(conn, task_id)
    if task is None:
        return None
    note = str(payload.get("note") or "").strip()
    if action == "block" and not note:
        raise ValueError("a reason is required to block (the next run reads it)")
    assignee = str(payload.get("assignee") or "").strip()
    if action == "reassign" and not assignee:
        raise ValueError("assignee is required to reassign")
    before = task.status
    if note:
        kb.add_comment(conn, task_id, author=_kanban_owner(), body=f"{_KANBAN_ACTIONS[action]}: {note}")

    if action == "unblock":
        if before not in ("blocked", "scheduled"):
            raise ValueError(f"only a blocked or scheduled card can be unblocked (this one is {before})")
        ok, why = bool(kb.unblock_task(conn, task_id)), "the card moved on"
    elif action == "promote" and before == "triage":
        # Out of triage the way `hermes kanban specify` lands it, minus the LLM rewrite: the
        # owner already wrote the brief. todo, then ready at once when no parent is open.
        ok = bool(_specify_triage(kb)(conn, task_id, author=_kanban_owner()))
        why = "the card left triage"
    elif action == "promote":
        ok, why = kb.promote_task(conn, task_id, actor=_kanban_owner(), reason=note or None)
    elif action == "reclaim":
        ok = bool(kb.reclaim_task(conn, task_id, reason=note or "reclaimed from Keryx"))
        why = f"nothing to reclaim (the card is {before}, not running)"
    elif action == "reassign":
        ok = bool(kb.reassign_task(conn, task_id, assignee, reclaim_first=before == "running",
                                   reason=note or None))
        why = f"could not hand it to {assignee}"
    elif action == "block":
        ok = bool(kb.block_task(conn, task_id, reason=note))
        why = f"a {before} card cannot be blocked"
    elif action == "complete":
        if before in ("done", "archived"):
            raise ValueError(f"the card is already {before}")
        ok = bool(kb.complete_task(conn, task_id, summary=note or "Marked done by the owner from Keryx"))
        why = "could not complete: a parent card is still open, or the card moved on"
    else:  # archive
        ok, why = bool(kb.archive_task(conn, task_id)), "the card is already archived"
    if not ok:
        raise ValueError(why or f"cannot {action} this card")
    after = kb.get_task(conn, task_id)
    return {
        "task_id": task_id, "action": action, "from": before,
        "status": after.status if after else None,
        "assignee": after.assignee if after else None,
    }


def kanban_task_settings(kb: Any, conn: Any, task_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Per-task model + thinking depth (the v0.20 kanban override fields), the
    phone's side of what the dashboard's PATCH does. Key-present semantics: a key
    in the body is applied (empty/null clears that override — kanban_db treats
    None as clear), an absent key is untouched. ``reasoning_effort: "none"`` is a
    real value (thinking OFF for this task), not a clear."""
    if kb.get_task(conn, task_id) is None:
        return None
    if "model" in payload:
        model = str(payload.get("model") or "").strip() or None
        provider = str(payload.get("provider") or "").strip() or None
        kb.set_model_override(conn, task_id, model=model, provider=provider)
    if "reasoning_effort" in payload:
        effort = str(payload.get("reasoning_effort") or "").strip() or None
        kb.set_reasoning_effort(conn, task_id, effort)
    task = kb.get_task(conn, task_id)
    return {
        "task_id": task_id,
        "model_override": getattr(task, "model_override", None),
        "provider_override": getattr(task, "provider_override", None),
        "reasoning_effort": getattr(task, "reasoning_effort", None),
    }


def kanban_events_since(conn: Any, since: int, limit: int = 200) -> dict[str, Any]:
    """Incremental poll for the app's mission watcher. Cursor = task_events.id
    (AUTOINCREMENT); pass the returned cursor back as ?since= next time."""
    rows = conn.execute(
        "SELECT id, task_id, kind, payload, created_at FROM task_events "
        "WHERE id > ? ORDER BY id ASC LIMIT ?",
        (int(since), int(limit)),
    ).fetchall()
    events = []
    cursor = int(since)
    for r in rows:
        payload = r["payload"]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {"raw": payload}
        events.append(
            {
                "id": r["id"], "task_id": r["task_id"], "kind": r["kind"],
                "payload": payload, "created_at": r["created_at"],
            }
        )
        cursor = int(r["id"])
    return {"events": events, "cursor": cursor}


# --- Notify subscriptions (Keryx 1.8 real-time mission alerts) -------------
# The gateway's kanban-notifier watcher tails task_events every ~5s and pushes
# terminal transitions (completed/blocked/...) as a NATIVE message to every
# (platform, chat_id, thread_id) row in kanban_notify_subs. These helpers just
# manage those rows — delivery is entirely the watcher's job, so a subscribed
# Matrix room gets a real push message and the app needs no new plumbing.
# The watcher deletes subs itself once a task is genuinely done/archived;
# clients must treat a vanished sub as "task ended", not an error.

# Columns the app renders. Pinned by name (schema-drift armor, 1.6 rule).
_SUB_FIELDS = ("task_id", "platform", "chat_id", "thread_id", "created_at")


def _kanban_notify():
    """Home of the notify-sub helpers: `hermes_cli.kanban_db_notify` on current
    Hermes, `hermes_cli.kanban_db` itself on releases that predate the split."""
    try:
        return importlib.import_module("hermes_cli.kanban_db_notify")
    except ImportError:
        return importlib.import_module("hermes_cli.kanban_db")


def kanban_subs_list(kb: Any, conn: Any) -> dict[str, Any]:
    return {
        "subs": [
            {f: row.get(f) for f in _SUB_FIELDS}
            for row in _kanban_notify().list_notify_subs(conn)
        ]
    }


def kanban_subscribe(
    kb: Any, conn: Any, task_id: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Subscribe a chat to a task's terminal events. None = unknown task."""
    chat_id = str(payload.get("chat_id") or "").strip()
    if not chat_id:
        raise ValueError("chat_id is required (which room receives the alert)")
    if kb.get_task(conn, task_id) is None:
        return None
    _kanban_notify().add_notify_sub(
        conn,
        task_id=task_id,
        platform=str(payload.get("platform") or "matrix").strip(),
        chat_id=chat_id,
        thread_id=str(payload.get("thread_id") or "") or None,
        user_id=KANBAN_ACTOR,
        # None on purpose: an unowned sub is adopted by whichever notifier
        # profile runs the watcher, so alerts keep flowing after profile swaps.
        notifier_profile=None,
    )
    return {"task_id": task_id, "subscribed": True}


def kanban_unsubscribe(
    kb: Any, conn: Any, task_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    chat_id = str(payload.get("chat_id") or "").strip()
    if not chat_id:
        raise ValueError("chat_id is required")
    removed = _kanban_notify().remove_notify_sub(
        conn,
        task_id=task_id,
        platform=str(payload.get("platform") or "matrix").strip(),
        chat_id=chat_id,
        thread_id=str(payload.get("thread_id") or "") or None,
    )
    return {"task_id": task_id, "subscribed": False, "removed": bool(removed)}


def _make_kanban_handler(check_auth, work):
    """Shared shell: auth → run [work] (sync sqlite) off the event loop →
    JSON. [work] gets (kb, conn, request-ish dict) and returns (status, body)."""
    from aiohttp import web

    async def handler(request: web.Request) -> web.Response:
        auth_err = check_auth(request)
        if auth_err is not None:
            return auth_err
        board = request.query.get("board") or None
        try:
            body = {}
            if request.method == "POST":
                try:
                    body = await request.json()
                except Exception:
                    return web.json_response(
                        {"error": {"message": "invalid JSON body"}}, status=400
                    )

            def _run():
                kb, conn = _kanban_connect(board=board)
                try:
                    return work(kb, conn, request, body)
                finally:
                    conn.close()

            status, payload = await asyncio.to_thread(_run)
            return web.json_response(payload, status=status)
        except ValueError as e:
            return web.json_response({"error": {"message": str(e)}}, status=400)
        except Exception:
            logger.exception("keryx kanban handler failed")
            return web.json_response(
                {"error": {"message": "kanban unavailable"}}, status=500
            )

    return handler


def _make_json_handler(check_auth, work):
    """Generic shell for non-kanban routes: auth → JSON body (POST/PUT) →
    run [work] (sync filesystem/sqlite) off the event loop → JSON response.
    [work] gets (request, body) and returns (status, payload)."""
    from aiohttp import web

    async def handler(request: web.Request) -> web.Response:
        auth_err = check_auth(request)
        if auth_err is not None:
            return auth_err
        try:
            body: dict[str, Any] = {}
            if request.method in ("POST", "PUT"):
                try:
                    body = await request.json()
                except Exception:
                    return web.json_response(
                        {"error": {"message": "invalid JSON body"}}, status=400
                    )
                if not isinstance(body, dict):
                    return web.json_response(
                        {"error": {"message": "JSON object body required"}}, status=400
                    )
            status, payload = await asyncio.to_thread(work, request, body)
            return web.json_response(payload, status=status)
        except ValueError as e:
            return web.json_response({"error": {"message": str(e)}}, status=400)
        except Exception:
            logger.exception("keryx handler failed: %s", request.path)
            return web.json_response({"error": {"message": "unavailable"}}, status=500)

    return handler


# ---------------------------------------------------------------------------
# Skill Forge (Keryx 1.8) — read/write SKILL.md over the gateway's own skill
# machinery. Writes go through tools.skill_manager_tool._edit_skill /
# _create_skill so the phone gets the same frontmatter validation, atomic
# write, and security-scan-with-rollback the agent's skill_manage tool has.
# Skills found outside ~/.hermes/skills (skills.external_dirs) are read-only:
# _edit_skill would happily write there, so the refusal lives HERE.
# ---------------------------------------------------------------------------

# Skill names are directory basenames; anything path-shaped is hostile.
_SKILL_NAME_BAD = re.compile(r"[/\\]|\.\.")

# One-deep undo written next to SKILL.md before every edit; hidden from the
# app's file listing. rglob("SKILL.md") in the loader can't match it.
_SKILL_BAK = "SKILL.md.bak"


def _skill_manager():
    from tools import skill_manager_tool as sm

    return sm


def _skills_root(sm) -> Path:
    """The skills directory. Older Hermes exposed it as skill_manager_tool.SKILLS_DIR;
    v0.23.x dropped that constant, so fall back to hermes_constants.get_skills_dir()."""
    root = getattr(sm, "SKILLS_DIR", None)
    if root is not None:
        return Path(root)
    from hermes_constants import get_skills_dir

    return get_skills_dir()


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _bust_skills_prompt_cache() -> None:
    """Drop the never-revalidating skills-prompt LRU so NEW sessions see the
    edit immediately. Running sessions keep their cached system prompt —
    that's per-session state, not ours to invalidate."""
    try:
        from agent.prompt_builder import clear_skills_system_prompt_cache

        clear_skills_system_prompt_cache()
    except Exception:
        logger.debug("skills prompt cache bust failed", exc_info=True)


_FRONTMATTER_NAME = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)


def _frontmatter_name(skill_md: Path) -> str | None:
    try:
        head = skill_md.read_text(encoding="utf-8", errors="replace")[:2048]
    except OSError:
        return None
    if not head.startswith("---"):
        return None
    m = _FRONTMATTER_NAME.search(head.split("\n---", 1)[0])
    return m.group(1).strip().strip("\"'").lower() if m else None


def _find_skill_dir(name: str) -> Path | None:
    """Directory-basename match first (canonical, what _edit_skill uses), then
    a frontmatter-name fallback: /v1/skills lists frontmatter display names,
    which may differ from the dir name (spaces, capitals). Callers get the
    canonical basename back via the response's "name" field."""
    sm = _skill_manager()
    found = sm._find_skill(name)
    if found:
        return found["path"]
    try:
        from agent.skill_utils import get_all_skills_dirs, is_excluded_skill_path
    except Exception:
        return None
    want = name.strip().lower()
    for skills_dir in get_all_skills_dirs():
        if not skills_dir.exists():
            continue
        for skill_md in skills_dir.rglob("SKILL.md"):
            if is_excluded_skill_path(skill_md):
                continue
            if _frontmatter_name(skill_md) == want:
                return skill_md.parent
    return None


def skill_read(name: str) -> dict[str, Any] | None:
    """Full SKILL.md + sidecar-file listing, or None when unknown."""
    sm = _skill_manager()
    skill_dir = _find_skill_dir(name)
    if skill_dir is None:
        return None
    try:
        content = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except OSError:
        return None
    category = None
    if _is_under(skill_dir, _skills_root(sm)):
        rel = skill_dir.resolve().relative_to(_skills_root(sm).resolve())
        if len(rel.parts) > 1:
            category = rel.parts[0]
        readonly = False
    else:
        readonly = True
    files = sorted(
        str(p.relative_to(skill_dir))
        for p in skill_dir.rglob("*")
        if p.is_file()
        and p.name not in ("SKILL.md", _SKILL_BAK)
        and not p.name.startswith(".")
    )
    return {
        # Canonical directory basename — PUT /keryx/skills/{name} wants THIS,
        # even when the caller looked the skill up by its display name.
        "name": skill_dir.name,
        "category": category,
        "content": content,
        "files": files,
        "readonly": readonly,
    }


_SKILL_FILE_MAX = 512 * 1024


def skill_read_file(name: str, rel: str) -> tuple[int, dict[str, Any]]:
    """One sidecar file of a skill (references/*.md, scripts, templates), read-only.

    Only paths skill_read itself lists are served: resolved inside the skill dir,
    no dotfiles, no SKILL.md (the detail already carries it), no .bak. Text only;
    a binary or oversized file comes back as a note, not bytes."""
    skill_dir = _find_skill_dir(name)
    if skill_dir is None:
        return 404, {"error": {"message": f"unknown skill '{name}'"}}
    rel = (rel or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or any(part in ("", ".", "..") or part.startswith(".") for part in rel.split("/")):
        return 400, {"error": {"message": "invalid file path"}}
    if rel in ("SKILL.md", _SKILL_BAK) or rel.endswith("/" + _SKILL_BAK):
        return 400, {"error": {"message": "invalid file path"}}
    target = skill_dir / rel
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        return 404, {"error": {"message": f"no file '{rel}' in skill '{skill_dir.name}'"}}
    if not _is_under(resolved, skill_dir) or not resolved.is_file():
        return 404, {"error": {"message": f"no file '{rel}' in skill '{skill_dir.name}'"}}
    size = resolved.stat().st_size
    out: dict[str, Any] = {"name": skill_dir.name, "path": rel, "bytes": size, "content": None, "note": None}
    if size > _SKILL_FILE_MAX:
        out["note"] = "too large to show"
        return 200, out
    raw = resolved.read_bytes()
    if b"\x00" in raw[:8192]:
        out["note"] = "binary file"
        return 200, out
    try:
        out["content"] = raw.decode("utf-8")
    except UnicodeDecodeError:
        out["note"] = "not UTF-8 text"
    return 200, out

def skill_write(name: str, content: str) -> tuple[int, dict[str, Any]]:
    sm = _skill_manager()
    found = sm._find_skill(name)
    if not found:
        return 404, {"error": {"message": f"unknown skill '{name}'"}}
    skill_dir: Path = found["path"]
    if not _is_under(skill_dir, _skills_root(sm)):
        return 403, {
            "error": {"message": "skill lives in a read-only external directory"}
        }
    skill_md = skill_dir / "SKILL.md"
    try:
        if skill_md.exists():
            shutil.copy2(skill_md, skill_dir / _SKILL_BAK)
    except OSError:
        logger.warning("skill backup failed for %s", name, exc_info=True)
    result = sm._edit_skill(name, content)
    if not result.get("success"):
        # Validation / security-scan message verbatim — the app renders it.
        return 400, {"error": {"message": str(result.get("error") or "edit failed")}}
    _bust_skills_prompt_cache()
    return 200, {
        "ok": True,
        "message": result.get("message"),
        "note": "skill index refreshes for new sessions",
    }


def skill_create(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    name = str(payload.get("name") or "").strip()
    content = payload.get("content")
    if not name:
        raise ValueError("name is required")
    if _SKILL_NAME_BAD.search(name):
        raise ValueError("invalid skill name")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("content is required")
    category = str(payload.get("category") or "").strip() or None
    if category and _SKILL_NAME_BAD.search(category):
        raise ValueError("invalid category")
    sm = _skill_manager()
    result = sm._create_skill(name, content, category)
    if not result.get("success"):
        return 400, {"error": {"message": str(result.get("error") or "create failed")}}
    _bust_skills_prompt_cache()
    return 200, {"ok": True, "path": result.get("path"), "message": result.get("message")}


# ---------------------------------------------------------------------------
# Skill trash (Keryx 1.25) — deleting a skill from the phone, recoverably.
#
# The trash root deliberately lives OUTSIDE every skills root. Hiding it in a
# dot-directory under ~/.hermes/skills would lean on the loader's exclusion set
# (agent.skill_utils.EXCLUDED_SKILL_DIRS) happening to cover our name — it
# covers .git/.archive/.hub and friends, NOT an arbitrary .trash — so a
# "deleted" skill would quietly go on being loaded into the agent's system
# prompt. Sitting outside the scanned roots makes that structurally impossible
# rather than conventionally unlikely, and _assert_trash_isolated re-checks it
# on every delete because skills.external_dirs is operator-configured and could
# one day grow to contain us.
# ---------------------------------------------------------------------------

_TRASH_ID_BAD = re.compile(r"[/\\]|\.\.")


def _skill_trash_root() -> Path:
    """Sibling of the local skills dir, never inside it. Derived from the same
    SKILLS_DIR the read/write paths already treat as authoritative, so the
    trash follows a relocated skills root instead of drifting away from it."""
    return _skill_manager().SKILLS_DIR.expanduser().resolve().parent / "keryx-skill-trash"


def _assert_trash_isolated(root: Path) -> None:
    """Refuse to trash anything while the trash root sits inside a scanned
    skills root: the moved skill would still be discovered, so "deleted" would
    be a lie. A failed delete is recoverable; a phantom skill is not obvious."""
    try:
        from agent.skill_utils import get_all_skills_dirs
    except Exception:
        return
    for skills_dir in get_all_skills_dirs():
        if _is_under(root, skills_dir):
            raise RuntimeError(
                f"skill trash {root} sits inside skills root {skills_dir} — "
                "refusing to delete (a trashed skill would stay live)"
            )


def _trash_entry_meta(entry: Path) -> dict[str, Any] | None:
    try:
        meta = json.loads((entry / "entry.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    meta["id"] = entry.name
    # A restore lands back on the original path, so a skill recreated under the
    # same name blocks it — tell the app up front instead of failing the tap.
    origin = str(meta.get("origin") or "")
    meta["restorable"] = bool(origin) and not Path(origin).exists()
    return meta


def skill_delete(name: str) -> tuple[int, dict[str, Any]]:
    """Move a skill out of the scanned tree and into the trash. Recoverable via
    skill_restore right up until it is purged."""
    sm = _skill_manager()
    skill_dir = _find_skill_dir(name)
    if skill_dir is None:
        return 404, {"error": {"message": f"unknown skill '{name}'"}}
    # Same refusal as skill_write: external dirs are read-only to the phone.
    if not _is_under(skill_dir, _skills_root(sm)):
        return 403, {
            "error": {"message": "skill lives in a read-only external directory"}
        }
    origin = skill_dir.resolve()
    skills_root = _skills_root(sm).resolve()
    if origin == skills_root:
        return 400, {"error": {"message": "refusing to delete the skills root"}}

    root = _skill_trash_root()
    _assert_trash_isolated(root)

    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    entry = root / f"{origin.name}-{stamp}"
    suffix = 1
    while entry.exists():
        suffix += 1
        entry = root / f"{origin.name}-{stamp}-{suffix}"
    entry.mkdir(parents=True)

    rel = origin.relative_to(skills_root)
    try:
        shutil.move(str(skill_dir), str(entry / "skill"))
    except OSError as e:
        shutil.rmtree(entry, ignore_errors=True)
        return 500, {"error": {"message": f"could not move skill to trash: {e}"}}
    meta = {
        "name": origin.name,
        "category": rel.parts[0] if len(rel.parts) > 1 else None,
        "origin": str(origin),
        "deleted_at": stamp,
    }
    (entry / "entry.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    _bust_skills_prompt_cache()
    return 200, {
        "ok": True,
        "id": entry.name,
        "name": origin.name,
        "note": "moved to trash — restorable until purged; "
        "skill index refreshes for new sessions",
    }


def skill_trash_list() -> tuple[int, dict[str, Any]]:
    """Newest first — the thing you just deleted by mistake is at the top."""
    root = _skill_trash_root()
    if not root.is_dir():
        return 200, {"entries": []}
    entries = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir():
            continue
        meta = _trash_entry_meta(entry)
        if meta is not None:
            entries.append(meta)
    return 200, {"entries": entries}


def skill_restore(entry_id: str) -> tuple[int, dict[str, Any]]:
    if not entry_id or _TRASH_ID_BAD.search(entry_id):
        return 400, {"error": {"message": "invalid trash id"}}
    entry = _skill_trash_root() / entry_id
    meta = _trash_entry_meta(entry) if entry.is_dir() else None
    if meta is None:
        return 404, {"error": {"message": f"unknown trash entry '{entry_id}'"}}
    origin = Path(str(meta.get("origin") or ""))
    if not str(origin) or not origin.is_absolute():
        return 400, {"error": {"message": "trash entry has no usable origin path"}}
    sm = _skill_manager()
    if not _is_under(origin, _skills_root(sm)):
        return 403, {
            "error": {"message": "trash entry points outside the skills directory"}
        }
    if origin.exists():
        return 409, {
            "error": {
                "message": f"'{origin.name}' exists again — rename or delete it first"
            }
        }
    origin.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(entry / "skill"), str(origin))
    except OSError as e:
        return 500, {"error": {"message": f"could not restore skill: {e}"}}
    shutil.rmtree(entry, ignore_errors=True)
    _bust_skills_prompt_cache()
    return 200, {
        "ok": True,
        "name": origin.name,
        "note": "restored — skill index refreshes for new sessions",
    }


def skill_purge(entry_id: str) -> tuple[int, dict[str, Any]]:
    if not entry_id or _TRASH_ID_BAD.search(entry_id):
        return 400, {"error": {"message": "invalid trash id"}}
    entry = _skill_trash_root() / entry_id
    if not entry.is_dir():
        return 404, {"error": {"message": f"unknown trash entry '{entry_id}'"}}
    shutil.rmtree(entry)
    return 200, {"ok": True, "id": entry_id, "note": "purged for good"}


# ---------------------------------------------------------------------------
# Session prune (Keryx 1.8) — thin wrapper over Hermes' bulk pruner (the
# storage interface since v0.23.3, hermes_state before), mirroring the
# dashboard's POST /api/sessions/prune body/response byte-for-byte where it matters (the dashboard server is disabled on this
# box, so this is the phone's only door). Only ENDED sessions are ever
# touched — that guarantee lives upstream in _prune_filter_where.
# ---------------------------------------------------------------------------

# Attribute filters that suppress the implicit 90-day default (same list as
# web_server.SessionPrune; "explicit" here = key present in the JSON body,
# the no-pydantic equivalent of model_fields_set).
_PRUNE_ATTR_FILTERS = (
    "source", "title_like", "end_reason", "cwd_prefix",
    "min_messages", "max_messages", "model_like", "provider",
    "user_id", "chat_id", "chat_type", "branch_like",
    "min_tokens", "max_tokens", "min_cost", "max_cost",
    "min_tool_calls", "max_tool_calls",
)

# Dry-run sample cap: `matched` carries the true count, the row sample stays
# phone-sized. Deliberate deviation from the dashboard (which returns all).
_PRUNE_SAMPLE_CAP = 50


def sessions_prune(
    body: dict[str, Any], db: Any = None, sessions_dir: Path | None = None
) -> dict[str, Any]:
    """Run (or dry-run) a filtered session prune. [db] injectable for tests."""
    older = body.get("older_than_days", 90)
    if older is not None:
        older = float(older)
    has_window = (
        body.get("started_before") is not None
        or body.get("started_after") is not None
    )
    if older is not None and older < 1 and not has_window:
        raise ValueError("older_than_days must be >= 1")
    attr_set = any(body.get(f) is not None for f in _PRUNE_ATTR_FILTERS)
    effective_older = older
    if has_window or (attr_set and "older_than_days" not in body):
        effective_older = None
    filters = dict(
        older_than_days=effective_older,
        source=(body.get("source") or None),
        started_before=body.get("started_before"),
        started_after=body.get("started_after"),
        title_like=(body.get("title_like") or None),
        end_reason=(body.get("end_reason") or None),
        cwd_prefix=(body.get("cwd_prefix") or None),
        min_messages=body.get("min_messages"),
        max_messages=body.get("max_messages"),
        model_like=(body.get("model_like") or None),
        provider=(body.get("provider") or None),
        user_id=(body.get("user_id") or None),
        chat_id=(body.get("chat_id") or None),
        chat_type=(body.get("chat_type") or None),
        branch_like=(body.get("branch_like") or None),
        min_tokens=body.get("min_tokens"),
        max_tokens=body.get("max_tokens"),
        min_cost=body.get("min_cost"),
        max_cost=body.get("max_cost"),
        min_tool_calls=body.get("min_tool_calls"),
        max_tool_calls=body.get("max_tool_calls"),
        archived=None if body.get("include_archived") else False,
    )
    own_db = db is None
    if own_db:
        from . import storage

        if storage.has_store():
            return _sessions_prune_store(body, effective_older, filters)
        db = storage.legacy_db()
    try:
        if body.get("dry_run"):
            rows = db.list_prune_candidates(**filters)
            return {
                "ok": True,
                "removed": 0,
                "matched": len(rows),
                # Rows are ordered oldest-first upstream.
                "oldest_started_at": rows[0]["started_at"] if rows else None,
                "newest_started_at": rows[-1]["started_at"] if rows else None,
                "sessions": [
                    {
                        "id": r["id"],
                        "source": r["source"],
                        "title": r.get("title"),
                        "model": r.get("model"),
                        "started_at": r["started_at"],
                        "message_count": r["message_count"],
                    }
                    for r in rows[:_PRUNE_SAMPLE_CAP]
                ],
            }
        if own_db and sessions_dir is None:
            from hermes_constants import get_hermes_home

            candidate = get_hermes_home() / "sessions"
            sessions_dir = candidate if candidate.exists() else None
        removed = db.prune_sessions(sessions_dir=sessions_dir, **filters)
        return {"ok": True, "removed": removed}
    finally:
        if own_db:
            db.close()


def _sessions_prune_store(
    body: dict[str, Any], older: float | None, filters: dict[str, Any], sessions_dir: Path | None = None
) -> dict[str, Any]:
    """sessions_prune on Hermes v0.23.3+'s storage interface, as the dashboard's own prune does
    it (hermes_cli/web_routers/sessions.py): the same whole-lineage selection for the preview and
    the delete, sessions with a live writer left alone, then Hermes' after-prune cleanup."""
    from . import storage

    filters = dict(filters)
    filters.pop("older_than_days", None)
    source = filters.pop("source", None)
    criteria = storage.prune_criteria(**filters)
    with storage.open_store() as store:
        skipped_open = store.maintenance.count_open_prune_matches(older, source, criteria=criteria)
        if body.get("dry_run"):
            rows = store.maintenance.list_prune_candidates(older, source, criteria=criteria, whole_lineages=True)
            return {
                "ok": True,
                "removed": 0,
                "matched": len(rows),
                "skipped_open": skipped_open,
                # Rows come ordered by last activity now, so take the start range explicitly.
                "oldest_started_at": min(r.started_at for r in rows) if rows else None,
                "newest_started_at": max(r.started_at for r in rows) if rows else None,
                "sessions": [
                    {
                        "id": r.session_id,
                        "source": r.source,
                        "title": r.title,
                        "model": r.model,
                        "started_at": r.started_at,
                        "message_count": r.message_count,
                    }
                    for r in rows[:_PRUNE_SAMPLE_CAP]
                ],
            }
        if sessions_dir is None:
            candidate = store.scope.profile_dir / "sessions"
            sessions_dir = candidate if candidate.exists() else None
        outcome = store.maintenance.prune_sessions(
            older, source, criteria=criteria, exclude_active_write_guards=True, media_root=storage.media_root())
        storage.after_sessions_removed(store, outcome.deleted_ids, sessions_dir)
        return {"ok": True, "removed": outcome.count, "skipped_open": skipped_open}


# ---------------------------------------------------------------------------
# Gateway Controls (Keryx 1.21) — a curated, non-secret slice of config.yaml
# the phone may adjust, plus the reasoning dial's write side, a redacted log
# tail, and a config-driven brain picker. Everything persists through hermes'
# own config helpers; secrets/.env are structurally out of reach because the
# keys are whitelisted here, never taken from the request.
#
# A knob is offered only while the running Hermes still has its setting (see
# _knob_available). Knobs whose key is real but absent from DEFAULT_CONFIG by
# design carry `not_in_defaults` naming the read site that proves it.
# ---------------------------------------------------------------------------

_CONFIG_KNOBS: dict[str, dict[str, Any]] = {
    # -- Behavior ------------------------------------------------------------
    "busy_input_mode": {
        "section": "display", "path": ["busy_input_mode"], "kind": "enum",
        "choices": ["queue", "steer", "interrupt"], "default": "interrupt",
        "applies": "gateway restart", "label": "Busy input", "group": "Behavior",
        "description": "What a new message does while the agent is mid-task: wait in line, steer the current run, or interrupt it.",
    },
    "max_turns": {
        "section": "agent", "path": ["max_turns"], "kind": "int", "min": 1, "max": 500, "default": 500,
        "applies": "next session", "label": "Max turns", "group": "Behavior",
        "not_in_defaults": "agent.max_turns ships unset (config.resolve_turn_limit)",
        # Hermes ships this key UNSET = no limit (config.resolve_turn_limit). An int
        # knob has no "unlimited" position, so an unset key reads as the ceiling.
        "description": "How many agent turns one task may take before it must wrap up. "
                       "Hermes' own default is no limit; setting a value here adds one.",
    },
    # -- Display -------------------------------------------------------------
    "show_reasoning": {
        "section": "display", "path": ["show_reasoning"], "kind": "bool", "default": True,
        "applies": "next turn", "label": "Reasoning blocks", "group": "Display",
        "description": "Show the brain's \U0001F4AD reasoning above each answer.",
    },
    "streaming": {
        "section": "display", "path": ["streaming"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Protocol streaming", "group": "Display",
        "description": "Stream answers as message edits when no live side-channel is connected.",
    },
    "runtime_footer": {
        "section": "display", "path": ["runtime_footer", "enabled"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Runtime footer", "group": "Display",
        "description": "The model · context% · latency · cwd line under each answer.",
    },
    "timestamps": {
        "section": "display", "path": ["timestamps"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Timestamps", "group": "Display",
        "description": "Stamp each message label with its time.",
    },
    "memory_notifications": {
        "section": "display", "path": ["memory_notifications"], "kind": "enum",
        "choices": ["off", "on", "verbose"], "default": "on",
        "applies": "next turn", "label": "Memory notices", "group": "Display",
        "description": "How loudly the agent announces memory updates: silent, a note, or the full preview.",
    },
    "tool_progress": {
        "section": "display", "path": ["tool_progress"], "kind": "enum",
        "choices": ["off", "new", "all", "verbose"], "default": "all",
        "applies": "next turn", "label": "Tool progress", "group": "Display",
        "not_in_defaults": 'display.get("tool_progress", "all")',
        "description": "Which tool calls narrate while the agent works.",
    },
    "compact": {
        "section": "display", "path": ["compact"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Compact output", "group": "Display",
        "description": "Trim the agent's chrome to the essentials.",
    },
    # -- Missions (the kanban dispatcher re-reads config every tick, so these
    #    land without a restart) --------------------------------------------
    "missions_dispatch_interval": {
        "section": "kanban", "path": ["dispatch_interval_seconds"], "kind": "int",
        "min": 15, "max": 3600, "default": 60,
        "applies": "next dispatch tick", "label": "Dispatch every", "group": "Missions",
        "description": "Seconds between dispatcher ticks — how quickly ready missions get workers.",
    },
    "missions_failure_limit": {
        "section": "kanban", "path": ["failure_limit"], "kind": "int",
        "min": 1, "max": 10, "default": 2,
        "applies": "next dispatch tick", "label": "Failure limit", "group": "Missions",
        "description": "Consecutive failures before a mission is parked as blocked.",
    },
    "missions_auto_decompose": {
        "section": "kanban", "path": ["auto_decompose"], "kind": "bool", "default": True,
        "applies": "next dispatch tick", "label": "Auto-decompose", "group": "Missions",
        "description": "Let the dispatcher break big missions into subtasks on its own.",
    },
    "missions_decompose_per_tick": {
        "section": "kanban", "path": ["auto_decompose_per_tick"], "kind": "int",
        "min": 1, "max": 10, "default": 3,
        "applies": "next dispatch tick", "label": "Decompose per tick", "group": "Missions",
        "description": "How many missions may be decomposed in one dispatcher pass.",
    },
    "missions_stale_timeout": {
        "section": "kanban", "path": ["dispatch_stale_timeout_seconds"], "kind": "int",
        "min": 600, "max": 86400, "default": 14400,
        "applies": "next dispatch tick", "label": "Stale after", "group": "Missions",
        "description": "Seconds a silent running mission may sit before the dispatcher calls it stale.",
    },
    "missions_default_assignee": {
        "section": "kanban", "path": ["default_assignee"], "kind": "enum",
        "choices_dynamic": "profiles", "default": "",
        "applies": "next dispatch tick", "label": "Default assignee", "group": "Missions",
        "not_in_defaults": "profile enum: the value space is the routing map, not the defaults",
        "description": "Which agent profile picks up missions that don't name one (blank = the dispatcher decides).",
    },
    "missions_orchestrator": {
        "section": "kanban", "path": ["orchestrator_profile"], "kind": "enum",
        "choices_dynamic": "profiles", "default": "",
        "applies": "next dispatch tick", "label": "Orchestrator", "group": "Missions",
        "not_in_defaults": "profile enum: the value space is the routing map, not the defaults",
        "description": "Profile that runs decompose/triage passes (blank = default brain).",
    },
    # -- Compression ---------------------------------------------------------
    "compression_threshold": {
        "section": "compression", "path": ["threshold"], "kind": "float",
        "min": 0.3, "max": 0.9, "default": 0.5,
        "applies": "next turn", "label": "Compress at", "group": "Compression",
        "description": "Context fill fraction that triggers compression — lower compresses earlier.",
    },
    "compression_protect_last": {
        "section": "compression", "path": ["protect_last_n"], "kind": "int",
        "min": 10, "max": 200, "default": 20,
        "applies": "next turn", "label": "Protect last", "group": "Compression",
        "description": "Recent messages never summarized away.",
    },
    "compression_message_limit": {
        "section": "compression", "path": ["hygiene_hard_message_limit"], "kind": "int",
        "min": 100, "max": 20000, "default": 5000,
        "applies": "next turn", "label": "Message ceiling", "group": "Compression",
        "description": "Hard cap on kept messages before hygiene trims the transcript.",
    },
    # -- Agent (Keryx 1.25) --------------------------------------------------
    # Everything below this line is typed and range-checked. Settings whose
    # vocabulary is open-ended (web.search_backend, context.engine — both
    # resolve plugin names) deliberately get NO enum knob: a fixed choice list
    # would go stale the moment a plugin is installed. Those live in the raw
    # config editor, which validates the whole file instead of one field.
    "agent_gateway_timeout": {
        "section": "agent", "path": ["gateway_timeout"], "kind": "int",
        "min": 30, "max": 3600, "default": 1800,
        "applies": "gateway restart", "label": "Turn timeout", "group": "Agent",
        "description": "Seconds one gateway turn may run before it is cut off.",
    },
    "agent_api_max_retries": {
        "section": "agent", "path": ["api_max_retries"], "kind": "int",
        "min": 0, "max": 10, "default": 3,
        "applies": "next session", "label": "API retries", "group": "Agent",
        "description": "How many times a failed model call is retried before the turn errors.",
    },
    "agent_task_completion_guidance": {
        "section": "agent", "path": ["task_completion_guidance"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Completion guidance", "group": "Agent",
        "description": "Nudge the agent to finish and summarize rather than trailing off.",
    },
    "agent_parallel_tool_guidance": {
        "section": "agent", "path": ["parallel_tool_call_guidance"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Parallel tool guidance", "group": "Agent",
        "description": "Encourage batching independent tool calls into one step.",
    },
    "agent_environment_probe": {
        "section": "agent", "path": ["environment_probe"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Environment probe", "group": "Agent",
        "description": "Let the agent inspect its shell environment at session start.",
    },
    # -- Tools ---------------------------------------------------------------
    "tool_output_max_bytes": {
        "section": "tool_output", "path": ["max_bytes"], "kind": "int",
        "min": 1000, "max": 500000, "default": 50000,
        "applies": "next turn", "label": "Output byte cap", "group": "Tools",
        "description": "Largest tool result kept before it is truncated.",
    },
    "tool_output_max_lines": {
        "section": "tool_output", "path": ["max_lines"], "kind": "int",
        "min": 50, "max": 20000, "default": 2000,
        "applies": "next turn", "label": "Output line cap", "group": "Tools",
        "description": "Most lines a single tool result may contribute.",
    },
    "tool_output_max_line_length": {
        "section": "tool_output", "path": ["max_line_length"], "kind": "int",
        "min": 200, "max": 20000, "default": 2000,
        "applies": "next turn", "label": "Line length cap", "group": "Tools",
        "description": "Longest single line kept intact in tool output.",
    },
    "guardrails_warnings": {
        "section": "tool_loop_guardrails", "path": ["warnings_enabled"], "kind": "bool", "default": True,
        "applies": "next turn", "label": "Loop warnings", "group": "Tools",
        "description": "Warn the agent when it repeats a failing tool call.",
    },
    "guardrails_hard_stop": {
        "section": "tool_loop_guardrails", "path": ["hard_stop_enabled"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Loop hard stop", "group": "Tools",
        "description": "Actually halt the run once a tool loop passes the hard-stop threshold.",
    },
    "guardrails_warn_after": {
        "section": "tool_loop_guardrails", "path": ["warn_after", "exact_failure"], "kind": "int",
        "min": 1, "max": 20, "default": 2,
        "applies": "next turn", "label": "Warn after", "group": "Tools",
        "description": "Identical failing calls before the first warning.",
    },
    "guardrails_stop_after": {
        "section": "tool_loop_guardrails", "path": ["hard_stop_after", "exact_failure"], "kind": "int",
        "min": 2, "max": 50, "default": 5,
        "applies": "next turn", "label": "Stop after", "group": "Tools",
        "description": "Identical failing calls before the run is halted.",
    },
    # -- Terminal ------------------------------------------------------------
    "terminal_timeout": {
        "section": "terminal", "path": ["timeout"], "kind": "int",
        "min": 10, "max": 3600, "default": 180,
        "applies": "next turn", "label": "Command timeout", "group": "Terminal",
        "description": "Seconds a shell command may run before it is killed.",
    },
    "terminal_persistent_shell": {
        "section": "terminal", "path": ["persistent_shell"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Persistent shell", "group": "Terminal",
        "description": "Keep one shell alive across commands so cd and exports stick.",
    },
    "terminal_auto_source_bashrc": {
        "section": "terminal", "path": ["auto_source_bashrc"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Source bashrc", "group": "Terminal",
        "description": "Load your shell profile before running commands.",
    },
    "terminal_lifetime": {
        "section": "terminal", "path": ["lifetime_seconds"], "kind": "int",
        "min": 30, "max": 7200, "default": 300,
        "applies": "next session", "label": "Shell lifetime", "group": "Terminal",
        "not_in_defaults": "_cleanup_inactive_envs(lifetime_seconds: int = 300)",
        "description": "Seconds an idle persistent shell is kept before being recycled.",
    },
    # -- Browser -------------------------------------------------------------
    "browser_inactivity_timeout": {
        "section": "browser", "path": ["inactivity_timeout"], "kind": "int",
        "min": 15, "max": 3600, "default": 120,
        "applies": "next turn", "label": "Idle timeout", "group": "Browser",
        "description": "Seconds an unused browser session stays open.",
    },
    "browser_command_timeout": {
        "section": "browser", "path": ["command_timeout"], "kind": "int",
        "min": 5, "max": 600, "default": 30,
        "applies": "next turn", "label": "Action timeout", "group": "Browser",
        "description": "Seconds a single browser action may take.",
    },
    "browser_allow_private_urls": {
        "section": "browser", "path": ["allow_private_urls"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Allow private URLs", "group": "Browser",
        "description": "Let the browser reach LAN and localhost addresses.",
    },
    "browser_record_sessions": {
        "section": "browser", "path": ["record_sessions"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Record sessions", "group": "Browser",
        "description": "Save a trace of each browsing session to disk.",
    },
    "browser_dialog_policy": {
        "section": "browser", "path": ["dialog_policy"], "kind": "enum",
        "choices": ["must_respond", "auto_dismiss", "auto_accept"], "default": "must_respond",
        "applies": "next turn", "label": "Dialog policy", "group": "Browser",
        "description": "What happens when a page throws an alert or confirm box.",
    },
    # -- Memory --------------------------------------------------------------
    "memory_enabled": {
        "section": "memory", "path": ["memory_enabled"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Memory", "group": "Memory",
        "description": "Inject curated long-term memory into the system prompt.",
    },
    "memory_user_profile": {
        "section": "memory", "path": ["user_profile_enabled"], "kind": "bool", "default": True,
        "applies": "next session", "label": "User profile", "group": "Memory",
        "description": "Include the learned profile of you alongside memories.",
    },
    "memory_write_approval": {
        "section": "memory", "path": ["write_approval"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Approve writes", "group": "Memory",
        "description": "Ask before the agent adds, replaces, or removes a memory.",
    },
    "memory_char_limit": {
        "section": "memory", "path": ["memory_char_limit"], "kind": "int",
        "min": 500, "max": 50000, "default": 2200,
        "applies": "next session", "label": "Memory budget", "group": "Memory",
        "description": "Characters of memory allowed into the prompt.",
    },
    "memory_user_char_limit": {
        "section": "memory", "path": ["user_char_limit"], "kind": "int",
        "min": 250, "max": 25000, "default": 1375,
        "applies": "next session", "label": "Profile budget", "group": "Memory",
        "description": "Characters of user profile allowed into the prompt.",
    },
    # -- Skills --------------------------------------------------------------
    "skills_write_approval": {
        "section": "skills", "path": ["write_approval"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Approve skill writes", "group": "Skills",
        "description": "Ask before the agent creates or edits a skill itself.",
    },
    "skills_guard_agent_created": {
        "section": "skills", "path": ["guard_agent_created"], "kind": "bool", "default": False,
        "applies": "next session", "label": "Guard agent-made skills", "group": "Skills",
        "description": "Hold skills the agent wrote for review before they load.",
    },
    "skills_template_vars": {
        "section": "skills", "path": ["template_vars"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Template vars", "group": "Skills",
        "description": "Expand {{variables}} inside SKILL.md when loading.",
    },
    "skills_inline_shell": {
        "section": "skills", "path": ["inline_shell"], "kind": "bool", "default": False,
        "applies": "next session", "label": "Inline shell", "group": "Skills",
        "description": "Let a skill run shell snippets while it loads. Off is safer.",
    },
    "skills_creation_nudge": {
        "section": "skills", "path": ["creation_nudge_interval"], "kind": "int",
        "min": 0, "max": 100, "default": 10,
        "applies": "next session", "label": "Creation nudge", "group": "Skills",
        "not_in_defaults": 'skills.get("creation_nudge_interval", 10)',
        "description": "Turns between reminders that a repeated task could become a skill (0 = never).",
    },
    "curator_enabled": {
        "section": "curator", "path": ["enabled"], "kind": "bool", "default": True,
        "applies": "gateway restart", "label": "Curator", "group": "Skills",
        "description": "Let the curator groom the skill library on a schedule.",
    },
    "curator_interval_hours": {
        "section": "curator", "path": ["interval_hours"], "kind": "int",
        "min": 1, "max": 8760, "default": 168,
        "applies": "gateway restart", "label": "Curate every", "group": "Skills",
        "description": "Hours between curator passes.",
    },
    "curator_stale_days": {
        "section": "curator", "path": ["stale_after_days"], "kind": "int",
        "min": 1, "max": 3650, "default": 14,
        "applies": "gateway restart", "label": "Stale after", "group": "Skills",
        "description": "Days unused before a skill is flagged stale.",
    },
    "curator_archive_days": {
        "section": "curator", "path": ["archive_after_days"], "kind": "int",
        "min": 1, "max": 3650, "default": 30,
        "applies": "gateway restart", "label": "Archive after", "group": "Skills",
        "description": "Days unused before a stale skill is archived out of the prompt.",
    },
    # -- Delegation ----------------------------------------------------------
    "delegation_orchestrator": {
        "section": "delegation", "path": ["orchestrator_enabled"], "kind": "bool", "default": True,
        "applies": "next session", "label": "Orchestrator", "group": "Delegation",
        "description": "Allow the agent to spawn and coordinate subagents.",
    },
    "delegation_max_children": {
        "section": "delegation", "path": ["max_concurrent_children"], "kind": "int",
        "min": 1, "max": 16, "default": 10,
        "applies": "next session", "label": "Concurrent subagents", "group": "Delegation",
        "description": "How many subagents may run at once.",
    },
    "delegation_max_depth": {
        "section": "delegation", "path": ["max_spawn_depth"], "kind": "int",
        "min": 1, "max": 5, "default": 1,
        "applies": "next session", "label": "Spawn depth", "group": "Delegation",
        "description": "How many levels deep subagents may spawn their own subagents.",
    },
    "delegation_max_iterations": {
        "section": "delegation", "path": ["max_iterations"], "kind": "int",
        "min": 5, "max": 500, "default": 250,
        # Hermes 1.0 dropped the 250 cap: the default is None (no ceiling) and
        # 0 is one of its spellings of "unlimited". _knob_spec() switches the
        # knob to that shape only on a Hermes whose default is None.
        "unlimited": 0,
        "applies": "next session", "label": "Subagent turns", "group": "Delegation",
        "description": "Turn ceiling for one subagent.",
    },
    "delegation_child_timeout": {
        "section": "delegation", "path": ["child_timeout_seconds"], "kind": "int",
        "min": 0, "max": 7200, "default": 0,
        "applies": "next session", "label": "Subagent timeout", "group": "Delegation",
        "description": "Seconds a subagent may run before it is cut off.",
    },
    "delegation_auto_approve": {
        "section": "delegation", "path": ["subagent_auto_approve"], "kind": "bool", "default": False,
        "applies": "next session", "label": "Auto-approve subagents", "group": "Delegation",
        "description": "Skip approval prompts inside subagent runs.",
    },
    # -- Voice ---------------------------------------------------------------
    "stt_enabled": {
        "section": "stt", "path": ["enabled"], "kind": "bool", "default": True,
        "applies": "gateway restart", "label": "Speech to text", "group": "Voice",
        "description": "Transcribe voice notes sent to the agent.",
    },
    "voice_auto_tts": {
        "section": "voice", "path": ["auto_tts"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Auto speak", "group": "Voice",
        "description": "Read every answer aloud without being asked.",
    },
    "voice_max_recording": {
        "section": "voice", "path": ["max_recording_seconds"], "kind": "int",
        "min": 5, "max": 600, "default": 120,
        "applies": "next turn", "label": "Recording cap", "group": "Voice",
        "description": "Longest single voice capture.",
    },
    "voice_silence_duration": {
        "section": "voice", "path": ["silence_duration"], "kind": "float",
        "min": 0.5, "max": 30.0, "default": 3.0,
        "applies": "next turn", "label": "End on silence", "group": "Voice",
        "description": "Seconds of quiet that end a recording.",
    },
    # -- Safety --------------------------------------------------------------
    "privacy_redact_pii": {
        "section": "privacy", "path": ["redact_pii"], "kind": "bool", "default": False,
        "applies": "next turn", "label": "Redact PII", "group": "Safety",
        "description": "Strip personal identifiers from what leaves the box.",
    },
    "checkpoints_enabled": {
        "section": "checkpoints", "path": ["enabled"], "kind": "bool", "default": False,
        "applies": "next session", "label": "Checkpoints", "group": "Safety",
        "description": "Snapshot files before the agent edits them, so changes can be rolled back.",
    },
    "checkpoints_max_snapshots": {
        "section": "checkpoints", "path": ["max_snapshots"], "kind": "int",
        "min": 1, "max": 500, "default": 20,
        "applies": "next session", "label": "Keep snapshots", "group": "Safety",
        "description": "How many checkpoints are retained before the oldest is pruned.",
    },
    "checkpoints_retention_days": {
        "section": "checkpoints", "path": ["retention_days"], "kind": "int",
        "min": 1, "max": 365, "default": 7,
        "applies": "next session", "label": "Keep for", "group": "Safety",
        "description": "Days a checkpoint survives before auto-pruning.",
    },
    "human_delay_mode": {
        "section": "human_delay", "path": ["mode"], "kind": "enum",
        "choices": ["off", "natural"], "default": "off",
        "applies": "next turn", "label": "Human delay", "group": "Safety",
        "description": "Pace replies at human speed instead of answering instantly.",
    },
}


def _profile_choices() -> list:
    """Dynamic enum choices for profile-shaped knobs: the routing map's named
    profiles plus 'default' plus blank (= unset). Computed fresh per call so a
    routing-map edit shows up without a payload change."""
    profiles: list = []
    try:
        safe_load, _ = _yaml()
        cfg = safe_load(_config_file().read_text()) or {}
        rp = ((cfg.get("platforms") or {}).get("matrix") or {}).get("room_profile_map") or {}
        if isinstance(rp, dict):
            profiles = sorted({str(v) for v in rp.values() if v})
    except Exception:
        pass
    if "default" not in profiles:
        profiles.append("default")
    return [""] + profiles


def _knob_choices(spec: dict[str, Any]) -> list:
    if spec.get("choices_dynamic") == "profiles":
        return _profile_choices()
    return spec.get("choices") or []


def _knob_value(cfg: dict, spec: dict[str, Any]) -> Any:
    node: Any = cfg.get(spec["section"]) or {}
    for part in spec["path"][:-1]:
        node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            return None
    return node.get(spec["path"][-1]) if isinstance(node, dict) else None


def _hermes_defaults() -> dict | None:
    """The running Hermes' DEFAULT_CONFIG, or None when it can't be read."""
    try:
        from hermes_cli.config import DEFAULT_CONFIG
    except Exception:
        return None
    return DEFAULT_CONFIG if isinstance(DEFAULT_CONFIG, dict) else None


def _knob_available(spec: dict[str, Any], defaults: dict | None) -> bool:
    """Whether the running Hermes still has the setting this knob writes.

    Hermes drops settings between versions (browser.record_sessions left main
    with the built-in browser tools); a knob for one it no longer has would
    write a key nothing reads. Unknown defaults keep every knob.
    """
    if defaults is None or spec.get("not_in_defaults"):
        return True
    node: Any = defaults.get(spec["section"])
    for part in spec["path"]:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _knob_spec(spec: dict[str, Any], defaults: dict | None) -> dict[str, Any]:
    """The knob as the running Hermes sees it.

    A knob carrying `unlimited` (the int Hermes reads as "no cap") turns into
    an uncapped-by-default knob when this Hermes' default for it is None:
    absent from config.yaml then shows that value, the setter accepts it, and
    the description says so. On an older Hermes with a numeric default the
    table entry is used unchanged.
    """
    if "unlimited" not in spec or not isinstance(defaults, dict):
        return spec
    node: Any = defaults.get(spec["section"])
    for part in spec["path"]:
        if not isinstance(node, dict) or part not in node:
            return spec
        node = node[part]
    if node is not None:
        return spec
    unlimited = spec["unlimited"]
    return {
        **spec,
        "default": unlimited,
        "min": min(spec.get("min", unlimited), unlimited),
        "description": f"{spec['description']} {unlimited} = unlimited (the default).",
    }


def _config_locked() -> set:
    """Knob keys the operator has frozen: `keryx_stream.config_locked` in
    config.yaml (non-secret settings live there, not in the environment)."""
    from hermes_cli.config import load_config

    raw = (load_config().get("keryx_stream") or {}).get("config_locked") or []
    return {str(k).strip() for k in raw if str(k).strip()}


def config_knobs_snapshot() -> dict:
    """`GET /keryx/config` — the whitelisted knobs with live values + metadata."""
    from hermes_cli.config import load_config

    cfg = load_config()
    locked = _config_locked()
    defaults = _hermes_defaults()
    knobs = []
    for key, spec in _CONFIG_KNOBS.items():
        if not _knob_available(spec, defaults):
            continue
        spec = _knob_spec(spec, defaults)
        value = _knob_value(cfg, spec)
        if value is None:
            value = spec["default"]
        knobs.append({
            "key": key,
            "label": spec["label"],
            "description": spec["description"],
            "kind": spec["kind"],
            "group": spec.get("group") or "Gateway",
            "value": value,
            "choices": _knob_choices(spec),
            "min": spec.get("min"),
            "max": spec.get("max"),
            "applies": spec["applies"],
            "locked": key in locked,
        })
    return {"knobs": knobs}


def config_knob_set(key: Any, value: Any) -> tuple[int, dict]:
    """`PUT /keryx/config` — validate + persist ONE whitelisted knob."""
    spec = _CONFIG_KNOBS.get(str(key or ""))
    if spec is None:
        return 400, {"error": {"message": f"unknown config key '{key}'"}}
    defaults = _hermes_defaults()
    if not _knob_available(spec, defaults):
        return 400, {"error": {"message": f"'{key}' is not a setting in this Hermes version"}}
    spec = _knob_spec(spec, defaults)
    if str(key) in _config_locked():
        return 403, {"error": {"message": f"'{key}' is locked by the operator"}}
    kind = spec["kind"]
    if kind == "enum":
        choices = _knob_choices(spec)
        # Dynamic choices (profile names) keep their exact case; static tables
        # are all-lowercase vocabularies, so normalize what the phone sent.
        value = str(value or "").strip()
        if not spec.get("choices_dynamic"):
            value = value.lower()
        if value not in choices:
            shown = [c if c else "(blank)" for c in choices]
            return 400, {"error": {"message": f"'{key}' must be one of: {', '.join(shown)}"}}
    elif kind == "bool":
        if not isinstance(value, bool):
            return 400, {"error": {"message": f"'{key}' takes true/false"}}
    elif kind == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            return 400, {"error": {"message": f"'{key}' takes an integer"}}
        if not (spec["min"] <= value <= spec["max"]):
            return 400, {"error": {"message": f"'{key}' must be {spec['min']}–{spec['max']}"}}
    elif kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 400, {"error": {"message": f"'{key}' takes a number"}}
        value = float(value)
        if not (spec["min"] <= value <= spec["max"]):
            return 400, {"error": {"message": f"'{key}' must be {spec['min']}–{spec['max']}"}}
    else:  # pragma: no cover - spec table is static
        return 500, {"error": {"message": "bad knob spec"}}

    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    node = cfg.setdefault(spec["section"], {})
    for part in spec["path"][:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[spec["path"][-1]] = value
    save_config(cfg)
    return 200, {"ok": True, "key": key, "value": value, "applies": spec["applies"]}


# ---------------------------------------------------------------------------
# Raw config editor (Keryx 1.25) — the escape hatch under the curated knobs.
#
# The knob table can only ever cover settings someone wrote a spec for; this
# hands the whole config.yaml to the phone. Every write is guarded because a
# phone is a bad place to edit YAML: the text must parse, it must parse to a
# mapping, load_config() must accept it, and a backup is taken first so a bad
# save is always one restore away. The optional base_hash makes a save fail
# loudly rather than silently clobbering an edit made elsewhere in between.
# ---------------------------------------------------------------------------

# A truncated paste is the realistic phone failure: select-all, fumble, save a
# fragment. Losing most of the file's top-level sections is treated as an
# accident and refused unless the caller explicitly confirms.
_CONFIG_SECTION_LOSS_GUARD = 0.5
_CONFIG_MAX_BYTES = 2_000_000


def _config_path() -> Path:
    from hermes_constants import get_config_path

    return Path(get_config_path())


def _config_hash(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def config_raw_get() -> tuple[int, dict]:
    """`GET /keryx/config/raw` — the file as text, plus the hash a later PUT
    should echo back so a concurrent edit can be detected."""
    path = _config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        return 500, {"error": {"message": f"could not read {path}: {e}"}}
    return 200, {
        "content": text,
        "hash": _config_hash(text),
        "path": str(path),
        "bytes": len(text.encode("utf-8")),
    }


def config_raw_put(body: dict[str, Any]) -> tuple[int, dict]:
    """`PUT /keryx/config/raw` — validate, back up, write, verify, roll back."""
    import os

    safe_load, YAMLError = _yaml()

    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        return 400, {"error": {"message": "content is required"}}
    if len(content.encode("utf-8")) > _CONFIG_MAX_BYTES:
        return 400, {"error": {"message": "config is implausibly large — refusing"}}

    path = _config_path()
    try:
        current = path.read_text(encoding="utf-8")
    except OSError:
        current = ""

    base_hash = str(body.get("base_hash") or "")
    if base_hash and current and base_hash != _config_hash(current):
        return 409, {
            "error": {
                "message": "config.yaml changed on the server since you opened it — "
                "reload before saving"
            }
        }

    try:
        parsed = safe_load(content)
    except YAMLError as e:
        # the parser's message carries line/column — the app shows it verbatim.
        return 400, {"error": {"message": f"YAML error: {e}"}}
    if not isinstance(parsed, dict):
        return 400, {
            "error": {"message": "config must be a mapping of top-level sections"}
        }

    if not body.get("force"):
        try:
            before = safe_load(current) if current.strip() else None
        except YAMLError:
            before = None
        if isinstance(before, dict) and before:
            kept = set(parsed) & set(before)
            if len(kept) < len(before) * _CONFIG_SECTION_LOSS_GUARD:
                lost = sorted(set(before) - set(parsed))
                return 409, {
                    "error": {
                        "message": "this save drops most of the file "
                        f"({len(before) - len(kept)} of {len(before)} sections, "
                        f"including {', '.join(lost[:5])}). Send force to confirm.",
                        "needs_force": True,
                    }
                }

    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak.keryx-{stamp}")
    try:
        if current:
            backup.write_text(current, encoding="utf-8")
    except OSError as e:
        return 500, {"error": {"message": f"could not write backup: {e}"}}

    tmp = path.with_name(f".{path.name}.keryx-tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        return 500, {"error": {"message": f"could not write config: {e}"}}

    # Last gate: Hermes' own loader has to accept the file. It knows things
    # safe_load doesn't (schema coercion, required shapes), so this is
    # where a syntactically fine but semantically broken config is caught —
    # while the backup is still one os.replace away.
    try:
        from hermes_cli.config import load_config

        load_config()
    except Exception as e:
        try:
            if current:
                path.write_text(current, encoding="utf-8")
        except OSError:
            logger.exception("config rollback failed — backup at %s", backup)
            return 500, {
                "error": {
                    "message": f"config was rejected AND rollback failed. "
                    f"Restore by hand from {backup}. ({e})"
                }
            }
        return 400, {
            "error": {
                "message": f"Hermes rejected that config, so it was rolled back: {e}"
            }
        }

    return 200, {
        "ok": True,
        "hash": _config_hash(content),
        "backup": str(backup),
        "applies": "gateway restart for most sections",
    }


def reasoning_set(level: Any) -> tuple[int, dict]:
    """`PUT /keryx/reasoning` — persist the reasoning dial (write side of the
    /keryx/capabilities read). Validates against what the ACTIVE brain accepts
    (binary local brains take none/high; cloud takes the full effort scale)."""
    caps = _reasoning_capabilities()
    levels = caps.get("reasoning", {}).get("levels") or []
    level = str(level or "").strip().lower()
    if level not in levels:
        return 400, {"error": {"message": f"level must be one of: {', '.join(levels)}"}}

    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    cfg.setdefault("agent", {})["reasoning_effort"] = level
    save_config(cfg)
    return 200, {"ok": True, "level": level, "applies": "next session"}


def logs_tail(lines_q: str) -> tuple[int, dict]:
    """`GET /keryx/logs?lines=` — redacted tail of the gateway's own log.

    journalctl first (systemd installs, --user then system), then plain log
    files under ~/.hermes. Everything goes through the agent's own secret
    redaction before it leaves the box; if redaction can't load, nothing does.
    """
    import subprocess

    try:
        lines = max(20, min(500, int(lines_q or 120)))
    except (TypeError, ValueError):
        lines = 120

    text = ""
    source = ""
    unit = str(os.getenv("KERYX_LOGS_UNIT", "") or "hermes-gateway.service")
    for scope_args in (["--user"], []):
        try:
            proc = subprocess.run(
                ["journalctl", *scope_args, "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"],
                capture_output=True, text=True, timeout=8,
            )
            if proc.returncode == 0 and proc.stdout.strip() and "-- No entries --" not in proc.stdout:
                text, source = proc.stdout, "journal"
                break
        except Exception:
            continue
    if not text:
        for candidate in (_hermes_home() / "logs" / "gateway.log",
                          _hermes_home() / "gateway.log"):
            try:
                if candidate.is_file():
                    text = "\n".join(candidate.read_text(errors="replace").splitlines()[-lines:])
                    source = "file"
                    break
            except Exception:
                continue
    if not text:
        return 501, {"error": {"message": "no log source available on this install"}}

    try:
        text = redact_outbound(text)
    except Exception:
        # Fail CLOSED: unredacted logs never leave the gateway.
        return 500, {"error": {"message": "log redaction unavailable"}}
    return 200, {"source": source, "lines": lines, "text": text}


# ctx.redact_text (Hermes 1.0+), handed over by register(); None on older Hermes.
_REDACT_TEXT: Any = None


def set_redactor(fn: Any) -> None:
    """Use the plugin context's ``redact_text`` for text leaving the gateway."""
    global _REDACT_TEXT
    _REDACT_TEXT = fn if callable(fn) else None


def redact_outbound(text: str) -> str:
    """Redact text bound for the phone; raises when no redactor can load, so
    callers fail closed. ``force=True``: it leaves the machine, so the
    operator's ``security.redact_secrets`` switch does not apply. Older Hermes
    has no ``ctx.redact_text``; there the core helper is called directly."""
    fn = _REDACT_TEXT
    if fn is not None:
        return fn(text, force=True)
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(text)


# One swap at a time; a second tap while vLLM is still booting only hurts.
_BRAIN_SWAP_LAST: dict[str, float] = {"ts": 0.0}
_BRAIN_SWAP_COOLDOWN_S = 60.0


def _brain_entries() -> list[dict[str, str]]:
    """Operator-configured brains (config.yaml `keryx.brains`, list of
    {name, command, description?}). The COMMAND never leaves the gateway —
    the phone only ever sees name + description."""
    from hermes_cli.config import load_config

    entries = []
    for raw in ((load_config().get("keryx") or {}).get("brains") or []):
        if isinstance(raw, dict) and str(raw.get("name") or "").strip() and str(raw.get("command") or "").strip():
            entries.append({
                "name": str(raw["name"]).strip(),
                "command": str(raw["command"]).strip(),
                "description": str(raw.get("description") or "").strip(),
            })
    return entries


def brains_snapshot() -> dict:
    """`GET /keryx/brains` — the picker list + what's actually serving now.
    Empty list = unconfigured; clients hide the panel."""
    caps = _reasoning_capabilities()
    return {
        "active": caps.get("model", ""),
        "brains": [
            {"name": e["name"], "description": e["description"]} for e in _brain_entries()
        ],
    }


def model_options_snapshot() -> dict:
    """`GET /keryx/model/options` — the model picker's catalog, in the desktop's
    dialect: `explicit_only` (rows the user actually signed into or configured
    — ambient credentials the gateway borrows on its own, such as a `gh` CLI
    token seeding Copilot, stay out) and no unconfigured skeletons.

    The API server's own `/api/model/options` hardcodes the opposite
    (`include_unconfigured=True`, no explicit filter) because it exists for
    programmatic clients that want the whole universe. A phone picker wants
    what a human can choose from right now; the JSON-RPC `model.options` the
    direct door speaks already honours these flags, so this route makes the
    Matrix door's catalog the same list."""
    from hermes_cli.inventory import build_model_options_payload, load_picker_context

    return build_model_options_payload(
        load_picker_context(),
        explicit_only=True,
        include_unconfigured=False,
    )


def brain_select(name: Any) -> tuple[int, dict]:
    """`POST /keryx/brain` — launch the operator's swap command for [name],
    detached (a swap that restarts this gateway must not kill itself). The
    answer is 202: watch `active` on /keryx/brains land on the new model."""
    import subprocess
    import time as _time

    name = str(name or "").strip()
    entry = next((e for e in _brain_entries() if e["name"] == name), None)
    if entry is None:
        return 404, {"error": {"message": f"unknown brain '{name}'"}}
    now = _time.time()
    if now - _BRAIN_SWAP_LAST["ts"] < _BRAIN_SWAP_COOLDOWN_S:
        return 409, {"error": {"message": "a brain swap was just started — give it a minute"}}
    _BRAIN_SWAP_LAST["ts"] = now

    log_dir = _hermes_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "keryx-brain-swap.log", "ab")
    log.write(f"\n--- {name} @ {_time.strftime('%Y-%m-%dT%H:%M:%S')} ---\n".encode())
    subprocess.Popen(
        ["bash", "-c", entry["command"]],
        stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return 202, {"ok": True, "started": name}


# ---------------------------------------------------------------------------
# Pet (Keryx 1.10) — the petdex mascot for the drawer header. Mirrors the
# desktop/TUI `pet.info` payload built in tui_gateway/server.py, but reuses
# only the engine (`agent.pet`): the phone renders the spritesheet itself.
# Pets stay configured server-side (`display.pet.enabled` / `.slug`), so the
# phone shows exactly the pet the desktop and TUI show.
# ---------------------------------------------------------------------------


def _pet_sheet_revision(spritesheet: Path) -> str:
    """Stable revision id (`mtime_ns:size`) so clients can cache the sheet."""
    try:
        stat = spritesheet.stat()
        return f"{stat.st_mtime_ns}:{stat.st_size}"
    except Exception:  # noqa: BLE001 - cosmetic, never break the surface
        return "0:0"


def pet_info(meta_only: bool = False) -> dict:
    """Active-pet payload for `GET /keryx/pet`.

    `meta_only` returns just enabled/slug/revision — a cheap probe the client
    uses to skip re-downloading an unchanged ~2MB spritesheet payload.
    Fail-open: any engine/config hiccup reports `{"enabled": False}` rather
    than erroring — the pet is cosmetic.
    """
    try:
        from agent.pet import constants, store
        from hermes_cli.config import load_config

        try:
            cfg = load_config()
            display = cfg.get("display", {}) if isinstance(cfg.get("display"), dict) else {}
            pet_cfg = display.get("pet", {}) if isinstance(display.get("pet"), dict) else {}
        except Exception:  # noqa: BLE001
            pet_cfg = {}

        if not bool(pet_cfg.get("enabled")):
            return {"enabled": False}
        pet = store.resolve_active_pet(str(pet_cfg.get("slug", "") or ""))
        if pet is None or not pet.exists:
            return {"enabled": False}

        revision = _pet_sheet_revision(pet.spritesheet)
        out: dict[str, Any] = {
            "enabled": True,
            "slug": pet.slug,
            "displayName": pet.display_name,
            "spritesheetRevision": revision,
        }
        if meta_only:
            return out

        import base64

        raw = pet.spritesheet.read_bytes()
        out.update({
            "mime": "image/png" if pet.spritesheet.suffix.lower() == ".png" else "image/webp",
            "spritesheetBase64": base64.standard_b64encode(raw).decode("ascii"),
            "frameW": constants.FRAME_W,
            "frameH": constants.FRAME_H,
            "framesPerState": constants.FRAMES_PER_STATE,
            "loopMs": constants.LOOP_MS,
            "stateRows": _pet_state_rows(pet.spritesheet),
            "framesByRow": _pet_row_frame_counts(pet.spritesheet),
        })
        return out
    except Exception:  # noqa: BLE001 - cosmetic, never break the surface
        logger.debug("keryx: pet info unavailable", exc_info=True)
        return {"enabled": False}


def _pet_state_rows(spritesheet: Path) -> list[str]:
    """Row taxonomy for the concrete sheet (legacy 8-row vs Codex 9-row)."""
    from agent.pet import constants

    try:
        from PIL import Image

        with Image.open(spritesheet) as image:
            row_count = max(1, image.height // constants.FRAME_H)
        return list(constants.state_rows_for_grid(row_count))
    except Exception:  # noqa: BLE001 - cosmetic, never break the surface
        return list(constants.STATE_ROWS)


def _pet_row_frame_counts(spritesheet: Path) -> dict[str, int]:
    """Real (padding-trimmed) frame count per concrete row name.

    Ragged sheets pad short rows with transparent frames; animating into the
    padding reads as the pet blinking out. Fail-open to `{}` — the client
    falls back to its static `framesPerState`.
    """
    try:
        from agent.pet import constants, render
        from PIL import Image

        with Image.open(spritesheet) as opened:
            image = opened.convert("RGBA")
        cols = max(1, image.width // constants.FRAME_W)
        row_count = max(1, image.height // constants.FRAME_H)
        rows = constants.state_rows_for_grid(row_count)
        out: dict[str, int] = {}
        for row_idx, name in enumerate(rows[:row_count]):
            top = row_idx * constants.FRAME_H
            count = 0
            for col in range(cols):
                left = col * constants.FRAME_W
                frame = image.crop((left, top, left + constants.FRAME_W, top + constants.FRAME_H))
                if render._frame_is_blank(frame):
                    break
                count += 1
            out[name] = count
        return out
    except Exception:  # noqa: BLE001 - cosmetic, never break the surface
        return {}


def pet_gallery(local_only: bool = False) -> dict:
    """Adoptable-pets list for the phone picker — mirrors tui_gateway `pet.gallery`.

    Merges the petdex catalog with local install state. `local_only` skips the
    remote manifest fetch (and warms it in the background) so the picker can
    render the user's own pets instantly, then follow up with the full catalog
    — the same two-phase load the desktop picker does. Fail-open: offline you
    still get whatever is installed.
    """
    try:
        from agent.pet import store

        try:
            from hermes_cli.config import load_config

            cfg = load_config()
            display = cfg.get("display", {}) if isinstance(cfg.get("display"), dict) else {}
            pet_cfg = display.get("pet", {}) if isinstance(display.get("pet"), dict) else {}
        except Exception:  # noqa: BLE001
            pet_cfg = {}

        installed = {p.slug: p for p in store.installed_pets()}

        pets: list[dict] = []
        seen: set = set()
        try:
            from agent.pet.manifest import fetch_manifest, prefetch

            if local_only:
                prefetch()
            for entry in [] if local_only else fetch_manifest():
                seen.add(entry.slug)
                pets.append({
                    "slug": entry.slug,
                    "displayName": entry.display_name,
                    "installed": entry.slug in installed,
                    "spritesheetUrl": entry.spritesheet_url,
                    # petdex's hand-picked set — the closest thing to a popularity
                    # signal, so the picker can surface these first.
                    "curated": "/curated/" in entry.spritesheet_url,
                    "generated": entry.slug in installed and installed[entry.slug].generated,
                })
        except Exception as exc:  # noqa: BLE001 - offline: installed-only below
            logger.debug("keryx: petdex manifest fetch failed: %s", exc)

        for slug, pet in installed.items():
            if slug not in seen:
                pets.append({
                    "slug": slug,
                    "displayName": pet.display_name,
                    "installed": True,
                    "spritesheetUrl": "",
                    "curated": False,
                    "generated": pet.generated,
                })

        return {
            "enabled": bool(pet_cfg.get("enabled")),
            "active": str(pet_cfg.get("slug", "") or ""),
            "pets": pets,
        }
    except Exception:  # noqa: BLE001 - cosmetic, never break the surface
        logger.debug("keryx: pet gallery unavailable", exc_info=True)
        return {"enabled": False, "active": "", "pets": []}


def pet_select(slug: str) -> tuple[int, dict]:
    """Adopt *slug* from the phone picker: install from petdex if needed, then
    persist ``display.pet.slug`` + ``enabled`` — the exact `pet.select` path the
    desktop picker takes (`store.install_pet` + `hermes_cli.pets._set_active`)."""
    from agent.pet import store
    from agent.pet.manifest import ManifestError
    from hermes_cli.pets import _set_active

    try:
        pet = store.install_pet(slug)
    except (store.PetStoreError, ManifestError) as exc:
        return 502, {"error": {"message": f"could not adopt '{slug}': {exc}"}}
    _set_active(slug)
    return 200, {"ok": True, "slug": slug, "displayName": pet.display_name}


# ---------------------------------------------------------------------------
# Hermes update (Keryx 2.4.1) — how far behind this install is, and the button
# that runs the operator's update command.
#
# Two deliberate splits:
#
#  * READ is always LOCAL. `git fetch` against this repo takes ~70 s (thousands
#    of auto-generated branches upstream), so the panel must never block on it.
#    The count comes from the refs already on disk and carries the age of the
#    last fetch; the phone decides whether that is fresh enough.
#  * REFRESH is a detached background fetch (`POST /keryx/update/check`), and
#    the phone re-reads the GET when it finishes.
#
# The update COMMAND is operator-configured and never leaves the gateway — same
# contract as `keryx.brains`. Unset = no button; the count still shows.
# ---------------------------------------------------------------------------

# One fetch at a time, and one update at a time.
_UPDATE_FETCH: dict[str, Any] = {"running": False, "error": "", "ts": 0.0}
# Last anchor-probe result, kept in memory: a preflight is only meaningful for the
# session that ran it, and a stale "ALL CLEAR" from last week is worse than none.
_UPDATE_PROBE: dict[str, Any] = {
    "running": False, "ts": 0.0, "exit": None, "output": "",
}
_PROBE_TIMEOUT_S = 900
_PROBE_OUTPUT_MAX = 4000
_UPDATE_RUN: dict[str, float] = {"ts": 0.0}
_UPDATE_RUN_COOLDOWN_S = 600.0


def _update_entry() -> dict[str, str] | None:
    """What the update button runs, in two tiers.

     1. config.yaml `keryx.update.command` — an operator's own wrapper. Any install
        carrying a local patch layer MUST set this: a bare `hermes update` would
        overwrite the patches with no rollback point.
     2. Otherwise Hermes' own recommended command for this install method — plain
        `hermes update` on a normal git checkout. A stock install therefore gets a
        working button with no configuration at all, which is the point: this ships
        to people who have never heard of anyone's private wrapper.

    `keryx.update.enabled: false` turns the button off entirely (the commits-behind
    count still shows — that is read-only and always safe).

    The COMMAND never leaves the gateway; the phone only ever sees [label].
    """
    from hermes_cli.config import load_config

    raw = (load_config().get("keryx") or {}).get("update")
    if not isinstance(raw, dict):
        raw = {}
    if raw.get("enabled") is False:
        return None

    branch = str(raw.get("branch") or "").strip() or "origin/main"
    command = str(raw.get("command") or "").strip()
    if command:
        return {
            "command": command,
            "label": str(raw.get("label") or "").strip() or command.split()[0],
            "branch": branch,
            "source": "configured",
        }

    # Tier 2. recommended_update_command() already resolves managed installs
    # (package manager, Docker, Nix) and returns GUIDANCE TEXT rather than a
    # runnable command for the ones git can't update — only offer the button
    # when what comes back is actually runnable.
    try:
        from hermes_cli.config import recommended_update_command

        default_cmd = str(recommended_update_command() or "").strip()
    except Exception:
        return None
    if not default_cmd or "\n" in default_cmd or not default_cmd.startswith("hermes "):
        return None
    return {
        "command": default_cmd,
        "label": default_cmd,
        "branch": branch,
        "source": "default",
    }


def _update_probe_entry() -> dict[str, str] | None:
    """The operator's ANCHOR SCRIPT: a read-only preflight run before committing to
    an update (config.yaml `keryx.update.probe`).

    The shape this exists for: an install carrying a patch layer needs to know
    whether its anchors still exist in the target ref BEFORE anything mutates —
    `my-update --check` is one such script, a bare `hermes update --check` is
    another, and a stock install has none and simply sees no button.

    Read-only is the CONTRACT, not something the gateway can enforce: whatever is
    named here runs verbatim. Point it at a probe, never at the update itself.
    """
    from hermes_cli.config import load_config

    raw = (load_config().get("keryx") or {}).get("update")
    if not isinstance(raw, dict):
        return None
    probe = raw.get("probe")
    # Accept both `probe: "<command>"` and `probe: {command:, label:}`.
    if isinstance(probe, dict):
        command = str(probe.get("command") or "").strip()
        label = str(probe.get("label") or "").strip()
    else:
        command = str(probe or "").strip()
        label = str(raw.get("probe_label") or "").strip()
    if not command:
        return None
    return {"command": command, "label": label or "preflight"}


def _update_tree() -> Path | None:
    try:
        from hermes_cli.main import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:
        return None


def _git(tree: Path, *args: str, timeout: int = 15) -> tuple[int, str]:
    import subprocess

    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(tree),
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return proc.returncode, (proc.stdout or "").strip()
    except Exception as exc:  # git missing, timeout, unreadable tree
        return 1, str(exc)


def _update_compare_ref(tree: Path, branch: str) -> str:
    """Resolve the ref to count against, preferring a remote that exists.

    A fork checkout has both `origin` (upstream) and `fork`; a plain install
    has only `origin`. Counting against a ref git can't resolve yields a bogus
    0 ("up to date!") — the one wrong answer this panel must never give.
    """
    if _git(tree, "rev-parse", "--verify", "--quiet", branch)[0] == 0:
        return branch
    for candidate in ("origin/main", "upstream/main", "up/main"):
        if _git(tree, "rev-parse", "--verify", "--quiet", candidate)[0] == 0:
            return candidate
    return ""


def update_snapshot() -> dict:
    """`GET /keryx/update` — local-only, ~10 ms. Never fetches.

    [behind] is -1 whenever the number cannot be trusted (shallow clone, no
    resolvable remote ref) so the client can say "unknown" instead of "0".
    """
    import time as _time

    entry = _update_entry()
    base: dict[str, Any] = {
        "supported": False,
        "reason": "",
        "behind": -1,
        "ahead": 0,
        "branch": "",
        "head": "",
        "head_branch": "",
        "version": "",
        "command_configured": entry is not None,
        "label": (entry or {}).get("label", ""),
        # "configured" = operator wrapper, "default" = Hermes' own `hermes update`.
        "command_source": (entry or {}).get("source", ""),
        "checked_at": "",
        "checking": bool(_UPDATE_FETCH["running"]),
        "check_error": str(_UPDATE_FETCH["error"] or ""),
        "running": False,
    }

    probe = _update_probe_entry()
    base["probe_configured"] = probe is not None
    base["probe_label"] = (probe or {}).get("label", "")
    base["probe_running"] = bool(_UPDATE_PROBE["running"])
    # exit is None until a probe has ever run — "not yet run" is distinct from "passed".
    base["probe_exit"] = _UPDATE_PROBE["exit"]
    base["probe_output"] = str(_UPDATE_PROBE["output"] or "")
    base["probe_at"] = ""
    if _UPDATE_PROBE["ts"]:
        import datetime as _pdt

        base["probe_at"] = _pdt.datetime.fromtimestamp(
            float(_UPDATE_PROBE["ts"]), _pdt.timezone.utc
        ).isoformat(timespec="seconds")
    try:
        from hermes_cli import __version__

        base["version"] = str(__version__)
    except Exception:
        pass

    now = _time.time()
    base["running"] = (now - _UPDATE_RUN["ts"]) < _UPDATE_RUN_COOLDOWN_S

    tree = _update_tree()
    if tree is None or not (tree / ".git").exists():
        base["reason"] = "this install is not a git checkout — update from the host"
        return base

    try:
        from hermes_cli.config import detect_install_method

        method = detect_install_method(tree)
        if method in {"docker", "nix", "nixos"}:
            base["reason"] = f"{method} installs update outside git"
            return base
    except Exception:
        pass

    base["supported"] = True
    base["head"] = _git(tree, "rev-parse", "--short", "HEAD")[1]
    base["head_branch"] = _git(tree, "rev-parse", "--abbrev-ref", "HEAD")[1]

    branch = _update_compare_ref(tree, (entry or {}).get("branch", "origin/main"))
    base["branch"] = branch
    if not branch:
        base["reason"] = "no remote branch to compare against"
        return base

    # A shallow clone (installer default) can't count honestly — the boundary
    # makes every ancestor look missing. Report presence, not a number.
    if _git(tree, "rev-parse", "--is-shallow-repository")[1] == "true":
        rc, out = _git(tree, "rev-list", "--count", f"HEAD..{branch}")
        base["reason"] = "shallow clone — exact count unavailable"
        base["behind"] = -1 if rc != 0 else (1 if out not in ("", "0") else 0)
        return base

    rc, out = _git(tree, "rev-list", "--left-right", "--count", f"HEAD...{branch}")
    if rc == 0:
        parts = out.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            base["ahead"], base["behind"] = int(parts[0]), int(parts[1])

    # Age of the count = age of the last fetch, not of this request.
    import datetime as _dt

    for name in ("FETCH_HEAD", "HEAD"):
        candidate = tree / ".git" / name
        try:
            if candidate.is_file():
                base["checked_at"] = _dt.datetime.fromtimestamp(
                    candidate.stat().st_mtime, _dt.timezone.utc
                ).isoformat(timespec="seconds")
                break
        except Exception:
            continue
    return base


def update_check() -> tuple[int, dict]:
    """`POST /keryx/update/check` — refresh the refs in the background.

    202 and return immediately: the fetch takes over a minute on this repo and
    an aiohttp worker thread is not the place to spend it.
    """
    import threading
    import time as _time

    if _UPDATE_FETCH["running"]:
        return 202, {"ok": True, "checking": True}
    tree = _update_tree()
    if tree is None or not (tree / ".git").exists():
        return 501, {"error": {"message": "not a git checkout"}}

    branch = _update_compare_ref(tree, (_update_entry() or {}).get("branch", "origin/main"))
    remote, _, ref = branch.partition("/")
    if not remote or not ref:
        return 501, {"error": {"message": "no remote branch to compare against"}}

    def _fetch() -> None:
        _UPDATE_FETCH["running"] = True
        _UPDATE_FETCH["error"] = ""
        try:
            # Clear an abandoned lock first: one crashed fetch otherwise wedges
            # every later one with "File exists" and the count silently goes stale.
            try:
                from hermes_cli.gitlock import clear_stale_git_locks

                clear_stale_git_locks(tree)
            except Exception:
                pass
            shallow = _git(tree, "rev-parse", "--is-shallow-repository")[1] == "true"
            depth = ["--depth", "1"] if shallow else []
            # Scope the fetch to the one branch: a bare `git fetch` drags in
            # thousands of upstream auto-branches.
            rc, out = _git(tree, "fetch", "--quiet", *depth, remote, ref, timeout=240)
            if rc != 0:
                _UPDATE_FETCH["error"] = (out or "fetch failed")[:200]
        except Exception as exc:
            _UPDATE_FETCH["error"] = str(exc)[:200]
        finally:
            _UPDATE_FETCH["ts"] = _time.time()
            _UPDATE_FETCH["running"] = False

    threading.Thread(target=_fetch, name="keryx-update-fetch", daemon=True).start()
    return 202, {"ok": True, "checking": True}


def update_probe() -> tuple[int, dict]:
    """`POST /keryx/update/probe` — run the operator's anchor script in the background.

    202 and return: an anchor probe fetches and diffs against the target, which is
    minutes of work, not milliseconds. Poll `probe_running` on GET /keryx/update and
    read `probe_exit` (0 = clear) plus the captured tail when it clears.
    """
    import subprocess
    import threading
    import time as _time

    entry = _update_probe_entry()
    if entry is None:
        return 501, {
            "error": {"message": "no anchor script configured (config.yaml keryx.update.probe)"}
        }
    if _UPDATE_PROBE["running"]:
        return 202, {"ok": True, "probe_running": True}

    def _run() -> None:
        _UPDATE_PROBE.update({"running": True, "exit": None, "output": ""})
        out, code = "", 1
        try:
            proc = subprocess.run(
                ["bash", "-lc", entry["command"]],
                cwd=str(Path.home()),
                capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S,
                encoding="utf-8", errors="replace",
            )
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            code = proc.returncode
        except subprocess.TimeoutExpired:
            out, code = f"probe timed out after {_PROBE_TIMEOUT_S}s", 124
        except Exception as exc:
            out, code = str(exc), 1
        # Same fail-closed rule the log tail uses: unredacted output never leaves
        # the gateway, and a probe prints whatever the operator's script prints.
        try:
            out = redact_outbound(out)
        except Exception:
            out = "(probe output withheld — redaction unavailable)"
        if len(out) > _PROBE_OUTPUT_MAX:
            out = "…" + out[-_PROBE_OUTPUT_MAX:]
        _UPDATE_PROBE.update(
            {"running": False, "ts": _time.time(), "exit": code, "output": out}
        )

    threading.Thread(target=_run, name="keryx-update-probe", daemon=True).start()
    return 202, {"ok": True, "probe_running": True, "started": entry["label"]}


def update_start() -> tuple[int, dict]:
    """`POST /keryx/update` — launch the operator's update command detached.

    Detached for the same reason a brain swap is: the command restarts (and
    reinstalls under) this very gateway, so a child in our process group would
    be killed halfway through its own update.
    """
    import subprocess
    import time as _time

    entry = _update_entry()
    if entry is None:
        return 501, {
            "error": {"message": "no update command configured (config.yaml keryx.update.command)"}
        }
    now = _time.time()
    if now - _UPDATE_RUN["ts"] < _UPDATE_RUN_COOLDOWN_S:
        return 409, {"error": {"message": "an update was just started — let it finish"}}
    _UPDATE_RUN["ts"] = now

    log_dir = _hermes_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "keryx-update.log", "ab")
    log.write(
        f"\n--- {entry['label']} @ {_time.strftime('%Y-%m-%dT%H:%M:%S')} ---\n".encode()
    )
    subprocess.Popen(
        ["bash", "-lc", entry["command"]],
        stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return 202, {"ok": True, "started": entry["label"]}


# ---------------------------------------------------------------------------
# The Shipyard — git review over the direct door (roadmap §2 "The Forge";
# renamed: the app already has a Skill Forge).
#
# A thin, confined layer over hermes_cli.web_git (the library the dashboard's
# /api/git/* routes wrap).  Three rules that the dashboard does not enforce:
#   * OFF unless `keryx.git.enabled: true` in config.yaml — a phone that can
#     commit and push is a phone that acts as the gateway's user.
#   * `path` must resolve INSIDE the gateway user's home and be a git work
#     tree (or inside one).  No other confinement exists in web_git.
#   * Diffs are clipped server-side with an honest `clipped` flag — a phone
#     socket does not want a 3000-line generated file, and silent truncation
#     is worse than a short diff.
# Revert and create-pr are deliberately NOT exposed in this landing: revert
# destroys work no git object holds; create-pr opens a PR as the user.
# ---------------------------------------------------------------------------

_SHIPYARD_DIFF_MAX_LINES = 2500
_SHIPYARD_DIFF_MAX_CHARS = 200_000


def _shipyard_enabled() -> bool:
    try:
        from hermes_cli.config import load_config

        git_cfg = (load_config().get("keryx") or {}).get("git") or {}
        return bool(git_cfg.get("enabled", False))
    except Exception:
        return False


def _shipyard_gate() -> tuple[int, dict[str, Any]] | None:
    """(status, payload) to return when the Forge is switched off (keryx.git.enabled), else None."""
    if _shipyard_enabled():
        return None
    return 403, {"error": {"message": "keryx.git is disabled on this gateway", "code": "shipyard_off"}}


def _shipyard_repo(raw: Any) -> Path:
    """Harden a client path: inside $HOME, exists, is (inside) a git work tree.
    Raises ValueError (→ 400) otherwise."""
    text = str(raw or "").strip()
    if not text or "\0" in text:
        raise ValueError("path is required")
    home = Path.home().resolve()
    try:
        p = Path(os.path.expanduser(text)).resolve(strict=True)
    except Exception:
        raise ValueError("path does not exist") from None
    if p != home and home not in p.parents:
        raise ValueError("path is outside the gateway user's home")
    if not p.is_dir():
        raise ValueError("path is not a directory")
    code, top = _git(p, "rev-parse", "--show-toplevel", timeout=10)
    if code != 0 or not top:
        raise ValueError("path is not inside a git work tree")
    return p


def _shipyard_clip(diff: str) -> dict[str, Any]:
    """Clip a unified diff by line and by byte, flagging what was cut."""
    text = diff or ""
    lines = text.splitlines()
    clipped = False
    omitted_lines = 0
    if len(lines) > _SHIPYARD_DIFF_MAX_LINES:
        omitted_lines = len(lines) - _SHIPYARD_DIFF_MAX_LINES
        lines = lines[:_SHIPYARD_DIFF_MAX_LINES]
        clipped = True
    out = "\n".join(lines)
    if len(out) > _SHIPYARD_DIFF_MAX_CHARS:
        out = out[:_SHIPYARD_DIFF_MAX_CHARS]
        cut = out.rfind("\n")
        if cut > 0:
            out = out[:cut]
        omitted_lines = max(omitted_lines, len(text.splitlines()) - out.count("\n") - 1)
        clipped = True
    return {"diff": out, "clipped": clipped, "omittedLines": omitted_lines if clipped else 0,
            "totalLines": len(text.splitlines())}


def shipyard_repos() -> dict[str, Any]:
    """The repo roster a phone can pick from: every folder of every explicit
    project plus the discovered repos — only those that are git work trees."""
    seen: dict[str, dict[str, Any]] = {}

    def _add(path: str, label: str, source: str) -> None:
        try:
            p = _shipyard_repo(path)
        except ValueError:
            return
        key = str(p)
        if key in seen:
            return
        code, branch = _git(p, "rev-parse", "--abbrev-ref", "HEAD", timeout=10)
        seen[key] = {"path": key, "label": label or p.name, "source": source,
                     "branch": branch if code == 0 and branch != "HEAD" else None}

    try:
        from hermes_cli import projects_db

        with projects_db.connect_closing() as conn:
            for proj in projects_db.list_projects(conn):
                for f in getattr(proj, "folders", []) or []:
                    _add(f.path, proj.name if len(proj.folders) == 1 else f"{proj.name} · {Path(f.path).name}", "project")
            for repo in projects_db.list_discovered_repos(conn):
                path = repo.get("path") if isinstance(repo, dict) else None
                if path:
                    _add(path, Path(path).name, "discovered")
    except Exception:
        logger.debug("shipyard: projects roster unavailable", exc_info=True)
    return {"repos": list(seen.values())}


def _shipyard_routes(router: Any, check_auth) -> None:
    from hermes_cli import web_git

    def gated(work):
        def _w(request, body):
            off = _shipyard_gate()
            if off is not None:
                return off
            try:
                return work(request, body)
            except RuntimeError as exc:  # web_git mutations raise these
                return 409, {"error": {"message": str(exc) or "git operation failed", "code": "git"}}
        return _w

    def q(request, body, key, default=""):
        v = body.get(key) if body else None
        if v is None:
            v = request.query.get(key, default)
        return v

    def _repos(request, body):
        return 200, shipyard_repos()

    def _status(request, body):
        repo = _shipyard_repo(q(request, body, "path"))
        st = web_git.repo_status(str(repo))
        return 200, {"path": str(repo), "status": st}

    def _list(request, body):
        repo = _shipyard_repo(q(request, body, "path"))
        scope = str(q(request, body, "scope", "uncommitted") or "uncommitted")
        base = q(request, body, "base", None) or None
        out = web_git.review_list(str(repo), scope, base)
        out["path"] = str(repo)
        out["scope"] = scope
        return 200, out

    def _diff(request, body):
        repo = _shipyard_repo(q(request, body, "path"))
        file_path = str(q(request, body, "file") or "").strip()
        if not file_path:
            raise ValueError("file is required")
        scope = str(q(request, body, "scope", "uncommitted") or "uncommitted")
        base = q(request, body, "base", None) or None
        staged = str(q(request, body, "staged", "")).lower() in ("1", "true")
        raw = web_git.review_diff(str(repo), file_path, scope, base, staged)
        out = _shipyard_clip(raw)
        out.update({"file": file_path, "scope": scope, "staged": staged})
        return 200, out

    def _stage(request, body):
        repo = _shipyard_repo(body.get("path"))
        return 200, web_git.review_stage(str(repo), body.get("file") or None)

    def _unstage(request, body):
        repo = _shipyard_repo(body.get("path"))
        return 200, web_git.review_unstage(str(repo), body.get("file") or None)

    def _commit_context(request, body):
        repo = _shipyard_repo(q(request, body, "path"))
        return 200, web_git.review_commit_context(str(repo))

    def _commit(request, body):
        repo = _shipyard_repo(body.get("path"))
        message = str(body.get("message") or "").strip()
        if not message:
            raise ValueError("message is required")
        push = bool(body.get("push", False))
        out = web_git.review_commit(str(repo), message, push)
        code, sha = _git(repo, "rev-parse", "--short", "HEAD", timeout=10)
        out["sha"] = sha if code == 0 else None
        out["pushed"] = push
        return 200, out

    def _push(request, body):
        repo = _shipyard_repo(body.get("path"))
        code, branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD", timeout=10)
        if code != 0 or branch == "HEAD":
            raise ValueError("HEAD is detached — nothing to push")
        out = web_git.review_push(str(repo))
        out["branch"] = branch
        return 200, out

    def _ship_info(request, body):
        repo = _shipyard_repo(q(request, body, "path"))
        return 200, web_git.review_ship_info(str(repo))

    router.add_get("/keryx/git/repos", _make_json_handler(check_auth, gated(_repos)))
    router.add_get("/keryx/git/status", _make_json_handler(check_auth, gated(_status)))
    router.add_get("/keryx/git/review/list", _make_json_handler(check_auth, gated(_list)))
    router.add_get("/keryx/git/review/diff", _make_json_handler(check_auth, gated(_diff)))
    router.add_get("/keryx/git/review/commit-context", _make_json_handler(check_auth, gated(_commit_context)))
    router.add_get("/keryx/git/review/ship-info", _make_json_handler(check_auth, gated(_ship_info)))
    router.add_post("/keryx/git/review/stage", _make_json_handler(check_auth, gated(_stage)))
    router.add_post("/keryx/git/review/unstage", _make_json_handler(check_auth, gated(_unstage)))
    router.add_post("/keryx/git/review/commit", _make_json_handler(check_auth, gated(_commit)))
    router.add_post("/keryx/git/review/push", _make_json_handler(check_auth, gated(_push)))


_KANBAN_REVIEW_CALLS = ("unblock_task", "complete_task", "reopen_review_task", "request_changes")
_KANBAN_ACTION_CALLS = ("unblock_task", "promote_task", "reclaim_task", "reassign_task",
                        "block_task", "complete_task", "archive_task")


def _kanban_review_supported() -> bool:
    """The owner-verdict routes call these kanban_db functions directly; a Hermes
    without any of them gets no review routes and no ``kanban.review`` feature."""
    try:
        from hermes_cli import kanban_db as kb
    except Exception:
        return False
    return all(callable(getattr(kb, name, None)) for name in _KANBAN_REVIEW_CALLS)


def _kanban_actions_supported() -> bool:
    """Same rule for the owner's card moves and the ``kanban.actions`` feature."""
    try:
        from hermes_cli import kanban_db as kb
    except Exception:
        return False
    return _specify_triage(kb) is not None and all(callable(getattr(kb, name, None)) for name in _KANBAN_ACTION_CALLS)


def register_panel_routes(router: Any, check_auth) -> list[str]:
    """Mount every /keryx/* panel route on the plugin's own server and return
    the feature names actually mounted (for /keryx/health)."""
    mounted: list[str] = ["capabilities", "reasoning.dial", "commands"]
    router.add_get("/keryx/capabilities", make_capabilities_handler(check_auth))
    router.add_get("/keryx/commands", make_commands_handler(check_auth))

    def _pet(request, body):
        meta = str(request.query.get("meta", "")).lower() in ("1", "true")
        return 200, pet_info(meta_only=meta)

    def _pets(request, body):
        local_only = str(request.query.get("localOnly", "")).lower() in ("1", "true")
        return 200, pet_gallery(local_only)

    def _pet_select(request, body):
        slug = str(body.get("slug") or "").strip()
        if not slug:
            raise ValueError("slug is required")
        return pet_select(slug)

    def _pet_thumb(request, body):
        slug = str(request.query.get("slug", "")).strip()
        if not slug:
            raise ValueError("slug is required")
        from agent.pet import store

        # `url` lets not-yet-installed catalog pets get a preview; the store
        # only fetches it when it points at petdex, never an arbitrary host.
        data = store.thumbnail_png(slug, source_url=str(request.query.get("url", "")))
        if not data:
            return 200, {"ok": False, "slug": slug}
        import base64

        return 200, {"ok": True, "slug": slug, "thumbBase64": base64.standard_b64encode(data).decode("ascii")}

    router.add_get("/keryx/pet", _make_json_handler(check_auth, _pet))
    router.add_get("/keryx/pets", _make_json_handler(check_auth, _pets))
    router.add_post("/keryx/pet/select", _make_json_handler(check_auth, _pet_select))
    router.add_get("/keryx/pet/thumb", _make_json_handler(check_auth, _pet_thumb))
    mounted.append("pets")

    def _board(kb, conn, request, body):
        return 200, kanban_board_snapshot(kb, conn)

    def _detail(kb, conn, request, body):
        detail = kanban_task_detail(kb, conn, request.match_info["task_id"])
        if detail is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, detail

    def _create(kb, conn, request, body):
        return 200, kanban_create(kb, conn, body)

    def _comment(kb, conn, request, body):
        text = str(body.get("body") or "").strip()
        if not text:
            raise ValueError("body is required")
        return 200, kanban_comment(kb, conn, request.match_info["task_id"], text)

    def _reply(kb, conn, request, body):
        out = kanban_reply(kb, conn, request.match_info["task_id"], body)
        if out is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, out

    def _approve(kb, conn, request, body):
        out = kanban_approve(kb, conn, request.match_info["task_id"], body)
        if out is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, out

    def _request_changes(kb, conn, request, body):
        out = kanban_request_changes(kb, conn, request.match_info["task_id"], body)
        if out is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, out

    def _action(kb, conn, request, body):
        out = kanban_action(kb, conn, request.match_info["task_id"], body)
        if out is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, out

    def _settings(kb, conn, request, body):
        out = kanban_task_settings(kb, conn, request.match_info["task_id"], body)
        if out is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, out

    def _events(kb, conn, request, body):
        since = int(request.query.get("since", 0) or 0)
        return 200, kanban_events_since(conn, since)

    def _subs(kb, conn, request, body):
        return 200, kanban_subs_list(kb, conn)

    def _subscribe(kb, conn, request, body):
        out = kanban_subscribe(kb, conn, request.match_info["task_id"], body)
        if out is None:
            return 404, {"error": {"message": "unknown task"}}
        return 200, out

    def _unsubscribe(kb, conn, request, body):
        return 200, kanban_unsubscribe(kb, conn, request.match_info["task_id"], body)

    router.add_get("/keryx/kanban/board", _make_kanban_handler(check_auth, _board))
    router.add_get("/keryx/kanban/task/{task_id}", _make_kanban_handler(check_auth, _detail))
    router.add_post("/keryx/kanban/task", _make_kanban_handler(check_auth, _create))
    router.add_post("/keryx/kanban/task/{task_id}/comment", _make_kanban_handler(check_auth, _comment))
    router.add_post("/keryx/kanban/task/{task_id}/settings", _make_kanban_handler(check_auth, _settings))
    router.add_get("/keryx/kanban/events", _make_kanban_handler(check_auth, _events))
    router.add_get("/keryx/kanban/subs", _make_kanban_handler(check_auth, _subs))
    router.add_post("/keryx/kanban/task/{task_id}/subscribe", _make_kanban_handler(check_auth, _subscribe))
    router.add_post("/keryx/kanban/task/{task_id}/unsubscribe", _make_kanban_handler(check_auth, _unsubscribe))
    mounted.append("kanban")
    if _kanban_review_supported():
        router.add_post("/keryx/kanban/task/{task_id}/reply", _make_kanban_handler(check_auth, _reply))
        router.add_post("/keryx/kanban/task/{task_id}/approve", _make_kanban_handler(check_auth, _approve))
        router.add_post("/keryx/kanban/task/{task_id}/request-changes",
                        _make_kanban_handler(check_auth, _request_changes))
        mounted.append("kanban.review")
    if _kanban_actions_supported():
        router.add_post("/keryx/kanban/task/{task_id}/action", _make_kanban_handler(check_auth, _action))
        mounted.append("kanban.actions")
    # Each run in the task detail names its worker session (``runs[].session_id``).
    mounted.append("kanban.run_sessions")

    def _skill_get(request, body):
        name = request.match_info["name"]
        if _SKILL_NAME_BAD.search(name):
            return 400, {"error": {"message": "invalid skill name"}}
        detail = skill_read(name)
        if detail is None:
            return 404, {"error": {"message": f"unknown skill '{name}'"}}
        return 200, detail

    def _skill_file_get(request, body):
        name = request.match_info["name"]
        if _SKILL_NAME_BAD.search(name):
            return 400, {"error": {"message": "invalid skill name"}}
        return skill_read_file(name, request.query.get("path", ""))

    def _skill_put(request, body):
        name = request.match_info["name"]
        if _SKILL_NAME_BAD.search(name):
            return 400, {"error": {"message": "invalid skill name"}}
        content = body.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content is required")
        return skill_write(name, content)

    def _skill_post(request, body):
        return skill_create(body)

    def _skill_delete(request, body):
        name = request.match_info["name"]
        if _SKILL_NAME_BAD.search(name):
            return 400, {"error": {"message": "invalid skill name"}}
        return skill_delete(name)

    def _skill_trash_get(request, body):
        return skill_trash_list()

    def _skill_restore(request, body):
        return skill_restore(request.match_info["entry_id"])

    def _skill_purge(request, body):
        return skill_purge(request.match_info["entry_id"])

    router.add_get("/keryx/skills/{name}", _make_json_handler(check_auth, _skill_get))
    # One sidecar file (?path=references/x.md); {name} never spans a "/", so no clash.
    router.add_get("/keryx/skills/{name}/file", _make_json_handler(check_auth, _skill_file_get))
    router.add_put("/keryx/skills/{name}", _make_json_handler(check_auth, _skill_put))
    router.add_post("/keryx/skills", _make_json_handler(check_auth, _skill_post))
    router.add_delete("/keryx/skills/{name}", _make_json_handler(check_auth, _skill_delete))
    # Trash rides its own prefix rather than /keryx/skills/trash: that path only
    # resolves while it stays registered ahead of /keryx/skills/{name}, and a
    # later reorder would silently start treating "trash" as a skill name.
    router.add_get("/keryx/skill-trash", _make_json_handler(check_auth, _skill_trash_get))
    router.add_post(
        "/keryx/skill-trash/{entry_id}/restore",
        _make_json_handler(check_auth, _skill_restore),
    )
    router.add_delete(
        "/keryx/skill-trash/{entry_id}", _make_json_handler(check_auth, _skill_purge)
    )
    mounted += ["skills", "skills.trash"]

    def _prune(request, body):
        return 200, sessions_prune(body)

    router.add_post("/keryx/sessions/prune", _make_json_handler(check_auth, _prune))
    mounted.append("sessions.prune")


    # --- Gateway Controls (Keryx 1.21) ------------------------------------

    def _reasoning_put(request, body):
        return reasoning_set(body.get("level"))

    def _config_get(request, body):
        return 200, config_knobs_snapshot()

    def _config_put(request, body):
        return config_knob_set(body.get("key"), body.get("value"))

    def _logs_get(request, body):
        return logs_tail(request.query.get("lines", ""))

    def _brains_get(request, body):
        return 200, brains_snapshot()

    def _model_options_get(request, body):
        return 200, model_options_snapshot()

    def _brain_post(request, body):
        return brain_select(body.get("name"))

    def _update_get(request, body):
        return 200, update_snapshot()

    def _update_check_post(request, body):
        return update_check()

    def _update_probe_post(request, body):
        return update_probe()

    def _update_post(request, body):
        return update_start()

    def _config_raw_get(request, body):
        return config_raw_get()

    def _config_raw_put(request, body):
        return config_raw_put(body)

    router.add_put("/keryx/reasoning", _make_json_handler(check_auth, _reasoning_put))
    router.add_get("/keryx/config", _make_json_handler(check_auth, _config_get))
    router.add_put("/keryx/config", _make_json_handler(check_auth, _config_put))
    router.add_get("/keryx/config/raw", _make_json_handler(check_auth, _config_raw_get))
    router.add_put("/keryx/config/raw", _make_json_handler(check_auth, _config_raw_put))
    router.add_get("/keryx/logs", _make_json_handler(check_auth, _logs_get))
    router.add_get("/keryx/brains", _make_json_handler(check_auth, _brains_get))
    router.add_get("/keryx/model/options", _make_json_handler(check_auth, _model_options_get))
    router.add_post("/keryx/brain", _make_json_handler(check_auth, _brain_post))
    # Hermes update (2.4.1): GET is local-only, /check refreshes refs in the
    # background, POST launches the operator's command.
    router.add_get("/keryx/update", _make_json_handler(check_auth, _update_get))
    router.add_post("/keryx/update/check", _make_json_handler(check_auth, _update_check_post))
    router.add_post("/keryx/update/probe", _make_json_handler(check_auth, _update_probe_post))
    router.add_post("/keryx/update", _make_json_handler(check_auth, _update_post))
    mounted += ["config", "config.raw", "logs", "brains", "update"]
    # Starter suggestions for an empty chat (Keryx 2.17.3), from the profile's own history.
    from .suggestions import suggestions_route

    router.add_get("/keryx/suggestions", _make_json_handler(check_auth, suggestions_route))
    mounted.append("suggestions")
    try:
        _shipyard_routes(router, check_auth)
        mounted.append("git")
    except ImportError:
        # hermes_cli.web_git is newer than the rest of what the panels need —
        # an older Hermes loses Shipyard, not every panel.
        logger.warning("keryx-stream: this Hermes has no hermes_cli.web_git — Shipyard routes are off")
    return mounted
