"""Standalone Blood on the Clocktower server — its own FastAPI app and port.

This is deliberately isolated from ``app.server`` (the multi-mode arena): a
separate ``FastAPI()`` instance, a self-contained inline spectator UI, and its
own websocket/event bus.  Nothing here imports or mutates the other game modes,
so running it never interferes with them.  Launch it on a dedicated port:

    uvicorn app.botc_server:app --port 8010
    # or:  python -m app.botc_server

Then open http://localhost:8010/ and press "Start game".  Seats are played by
AI models addressed by short name (o3, Opus, Flash, …).  Because every seat is
an AI, the spectator view is a full "Storyteller's eye": it streams the public
transcript *and* reveals the hidden Grimoire, so you can watch the deception.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Set

from pathlib import Path

# Some Windows Python installs don't know webp — register it so the bundled
# character art is served as image/webp rather than text/plain.
mimetypes.add_type("image/webp", ".webp")

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import avalon, botc, botc_agents, model_registry

LOGGER = logging.getLogger("botc.server")

# The roster shows full product names; the LLM router keys off short aliases,
# each routed to its real OpenRouter model in avalon.OPENROUTER_MODEL_BY_ALIAS.
ROSTER_ALIAS: Dict[str, str] = {
    "GPT-6.2 Sol": "Sol", "GPT-6.1 Terra": "Terra",
    "Claude Sonnet 5.5": "Sonnet", "Claude Opus 5.5": "Opus", "Claude Fable 5.2": "Fable",
    "Gemini 3.8 Flash": "Flash", "Gemini 3.1 Pro (Preview)": "Pro",
    "DeepSeek V4 Pro 0813": "DeepSeek", "Kimi K3.1 Pro": "Kimi", "GLM 5.3": "GLM", "Grok 4.7": "Grok",
    "Muse Spark 1.3": "Spark",
    "GPT-6.2 Astra": "Astra", "Muse Wonder": "Wonder", "Qwen4 Max": "Qwen",
    # Names before the 2026-11-26 upgrade, so older saved games still route.
    "Gemini 4 Argon": "Pro", "Gemini 4 Neon": "Pro",
    "GPT-5.6 Sol": "Sol",
    "GPT-5.6 Terra": "Terra",
    "Claude Sonnet 5": "Sonnet",
    "Claude Opus 5": "Opus",
    "Claude Fable 5": "Fable",
    "Gemini 3.6 Flash": "Flash",
    "DeepSeek V4 Pro": "DeepSeek",
    "Kimi K3": "Kimi",
    "GLM 5.2": "GLM",
    "Grok 4.5": "Grok",
    "Muse Spark 1.1": "Spark",
}

_CHAT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"text": {"type": "string"}}, "required": ["text"],
}

app = FastAPI(title="Blood on the Clocktower — AI Arena")

# Bundled official Pandemonium TB character art + CCC logo (Community Content
# Policy — a local copy so the UI works offline and survives CDN URL changes).
_ASSETS = Path(__file__).resolve().parent / "static" / "botc"
app.mount("/assets", StaticFiles(directory=str(_ASSETS), check_dir=False), name="assets")


@app.on_event("startup")
async def _on_startup() -> None:
    # Reload the last autosaved game when the server (re)starts, so a restart or crash
    # resumes it instead of losing it.  A startup hook (not import time) keeps bare
    # imports — e.g. the test harness — free of disk side effects.
    _restore_from_disk()


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    _persist_now()   # saves are folded into one write a moment later; don't lose the last one


# Model/provider logos — the "player" behind each seat's role token.
_LOGOS = Path(__file__).resolve().parent / "logos"
app.mount("/logos", StaticFiles(directory=str(_LOGOS), check_dir=False), name="logos")

# --------------------------------------------------------------------------
# ElevenLabs voice narration (optional). Key: keys/11key.txt or ELEVENLABS_API_KEY.
# Voices are matched to models BY NAME against the account's voice library — a voice
# named after a model's short alias (e.g. "Opus", "Grok", "Flash") narrates that
# model. No voice IDs are hardcoded, so renaming/adding a library voice just works on
# the next cache refresh. Models with no matching voice fall back to a premade voice.
# --------------------------------------------------------------------------
_KEYS_DIR = Path(__file__).resolve().parents[1] / "keys"
_TTS_MODEL = "eleven_flash_v2_5"                 # low latency, half-price per character
_TTS_FALLBACK_VOICE = "21m00Tcm4TlvDq8ikWAM"     # Rachel — for models with no library match
_ELEVEN_VOICES: Dict[str, Any] = {"map": None, "ts": 0.0}   # cached {voice_name_lower: voice_id}
_TTS_CACHE: Dict[str, bytes] = {}                # md5(voice+text) -> mp3, so replays never re-bill
_TTS_CACHE_ORDER: List[str] = []
_TTS_USAGE: Dict[str, Dict[str, int]] = {}       # model name -> characters actually synthesized
# Flash/Turbo v2.5 bill at 0.5 credits per character (1 credit = 1 character), which is
# ~$0.05 per 1000 characters at pay-as-you-go rates. Multilingual/v3 are double.
_TTS_USD_PER_1K_CHARS = 0.05


def _eleven_key() -> str:
    v = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if v:
        return v
    p = _KEYS_DIR / "11key.txt"
    return p.read_text().strip() if p.exists() else ""


def _fetch_voice_map() -> Dict[str, str]:
    """Blocking GET /v1/voices → {voice_name_lower: voice_id}. Empty if unauthorized."""
    key = _eleven_key()
    if not key:
        return {}
    req = urllib.request.Request("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    return {(v.get("name") or "").strip().lower(): v.get("voice_id")
            for v in data.get("voices", []) if v.get("voice_id")}


async def _voice_map() -> Dict[str, str]:
    now = time.monotonic()
    cached = _ELEVEN_VOICES["map"]
    if cached is not None and (now - _ELEVEN_VOICES["ts"]) < 300:
        return cached
    try:
        m = await asyncio.to_thread(_fetch_voice_map)
    except Exception as exc:
        LOGGER.warning("ElevenLabs voice list failed: %s", exc)
        return cached or {}
    if m:
        _ELEVEN_VOICES["map"] = m
        _ELEVEN_VOICES["ts"] = now
    return m or cached or {}


def _named_voice(m: Dict[str, str], model_name: str) -> str:
    """A colour seat's assigned premade voice. Library names read "Adam - Dominant, Firm",
    so match on the first name; "" if the seat has none or the voice isn't in the library."""
    first = model_registry.seat_voice(model_name).strip().lower()
    if not first:
        return ""
    return next((vid for name, vid in m.items() if name == first or name.startswith(first + " -")), "")


def _resolve_voice(m: Dict[str, str], model_name: str) -> str:
    alias = ROSTER_ALIAS.get(model_name, model_name)
    return (_named_voice(m, model_name)
            or m.get((alias or "").strip().lower())
            or m.get((model_name or "").strip().lower())
            or "")


async def _voice_for(model_name: str) -> str:
    return _resolve_voice(await _voice_map(), model_name) or _TTS_FALLBACK_VOICE


def _eleven_tts(key: str, voice_id: str, text: str) -> bytes:
    body = json.dumps({
        "text": text, "model_id": _TTS_MODEL,
        "voice_settings": {"stability": 0.4, "similarity_boost": 0.8},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
        data=body,
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"})
    with urllib.request.urlopen(req, timeout=45) as r:
        return r.read()


@app.post("/tts")
async def tts(req: Request) -> Response:
    """Synthesize one line of speech. Body: {text, model?|voice_id?}. Returns audio/mpeg.
    The model's voice is resolved from the library by name; results are cached by
    (voice, text) so a reconnect/replay never re-bills the same line."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "text required"}, status_code=400)
    text = text[:1200]                                # cap per-line spend
    key = _eleven_key()
    if not key:
        return JSONResponse({"error": "no ElevenLabs key (keys/11key.txt)"}, status_code=503)
    voice = (body.get("voice_id") or "").strip() or await _voice_for(body.get("model") or "")
    ck = hashlib.md5((voice + "\x00" + text).encode("utf-8")).hexdigest()
    audio = _TTS_CACHE.get(ck)
    if audio is None:
        # Bill only on a real synthesis — a cache hit costs nothing, so it must not be counted.
        model_name = (body.get("model") or "?")
        v = _TTS_USAGE.setdefault(model_name, {"chars": 0, "clips": 0})
        v["chars"] += len(text); v["clips"] += 1
        emit_transient("cost", **_cost_totals())
        try:
            audio = await asyncio.to_thread(_eleven_tts, key, voice, text)
        except urllib.error.HTTPError as e:
            return JSONResponse({"error": f"elevenlabs {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"},
                                status_code=502)
        except Exception as e:
            return JSONResponse({"error": f"tts failed: {e}"}, status_code=502)
        _TTS_CACHE[ck] = audio
        _TTS_CACHE_ORDER.append(ck)
        if len(_TTS_CACHE_ORDER) > 400:
            _TTS_CACHE.pop(_TTS_CACHE_ORDER.pop(0), None)
    return Response(content=audio, media_type="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


def _alias_names() -> Dict[str, str]:
    # ROSTER_ALIAS also maps retired names (Gemini 4 Neon, Claude Opus 5...) to the same alias,
    # so inverting it labelled rows with whichever old name came last. Current names win.
    names = {a: n for n, a in ROSTER_ALIAS.items()}
    names.update(avalon.MODEL_FULL_NAME_BY_ALIAS)
    return names


def _cost_rows():
    """Per-model rows (text + voice) and the game totals."""
    alias_to_name = _alias_names()
    rows: Dict[str, Dict[str, Any]] = {}

    def row(name: str) -> Dict[str, Any]:
        return rows.setdefault(name, {"model": name, "calls": 0, "in": 0, "out": 0,
                                      "textUSD": 0.0, "chars": 0, "clips": 0, "voiceUSD": 0.0,
                                      "totalUSD": 0.0, "role": "player"})

    for alias, u in avalon.usage_snapshot().items():
        name = alias_to_name.get(alias, alias)
        r = row(name)
        r["calls"] += int(u.get("calls", 0)); r["in"] += int(u.get("in", 0))
        r["cached"] = r.get("cached", 0) + int(u.get("cached", 0))
        r["cacheWrite"] = r.get("cacheWrite", 0) + int(u.get("cache_write", 0))
        r["reasoning"] = r.get("reasoning", 0) + int(u.get("reasoning", 0))
        r["out"] += int(u.get("out", 0)); r["textUSD"] += float(u.get("cost", 0.0))
        # A call OpenRouter didn't price (non-OpenRouter route, or a failure) would silently
        # understate the total, so surface how many were actually costed.
        r["uncostedCalls"] = r.get("uncostedCalls", 0) + max(0, int(u.get("calls", 0)) - int(u.get("costed_calls", 0)))

    for name, v in _TTS_USAGE.items():
        r = row(name)
        r["chars"] += int(v.get("chars", 0)); r["clips"] += int(v.get("clips", 0))
        r["voiceUSD"] += (v.get("chars", 0) / 1000.0) * _TTS_USD_PER_1K_CHARS

    for r in rows.values():
        r["totalUSD"] = round(r["textUSD"] + r["voiceUSD"], 6)
        r["textUSD"] = round(r["textUSD"], 6); r["voiceUSD"] = round(r["voiceUSD"], 6)

    ordered = sorted(rows.values(), key=lambda r: -r["totalUSD"])
    totals = {
        "textUSD": round(sum(r["textUSD"] for r in ordered), 6),
        "voiceUSD": round(sum(r["voiceUSD"] for r in ordered), 6),
        "totalUSD": round(sum(r["totalUSD"] for r in ordered), 6),
        "calls": sum(r["calls"] for r in ordered),
        "chars": sum(r["chars"] for r in ordered),
    }
    return ordered, totals


def _cost_totals() -> Dict[str, Any]:
    return _cost_rows()[1]


@app.get("/st/costs")
async def st_costs() -> JSONResponse:
    """What the game cost, per model: LLM text + ElevenLabs voice, plus every model call
    (who, what for, which day or night, tokens, $) for the cost panel's distributions.

    Text cost is what OpenRouter actually billed (returned per call), not an estimate from a
    price table — so it stays correct when a model is repriced. Voice cost is characters
    actually synthesized (cache hits excluded) at the Flash v2.5 rate."""
    ordered, totals = _cost_rows()
    names = _alias_names()
    calls = [{**c, "m": names.get(c.get("a"), c.get("a"))} for c in avalon.CALLS]
    return JSONResponse({"rows": ordered, "totals": totals, "calls": calls,
                         "voiceRateUSDPer1K": _TTS_USD_PER_1K_CHARS})


@app.post("/st/costs/reset")
async def st_costs_reset() -> JSONResponse:
    avalon.usage_reset()
    _TTS_USAGE.clear()
    emit_transient("cost", **_cost_totals())
    return JSONResponse({"ok": True})


@app.get("/tts/voices")
async def tts_voices() -> JSONResponse:
    """Diagnostics: the resolved model→voice mapping and which models matched a library voice."""
    m = await _voice_map()
    by_model = {name: (_resolve_voice(m, name) or _TTS_FALLBACK_VOICE) for name in ROSTER_ALIAS}
    matched = {name: bool(_resolve_voice(m, name)) for name in ROSTER_ALIAS}
    return JSONResponse({"haveKey": bool(_eleven_key()), "libraryCount": len(m),
                         "byModel": by_model, "matched": matched})

# Rainbow seats -- eight seats, one shared model (BOTC_RAINBOW_MODEL). Their logo follows
# that model's provider (see _rainbow_logo); distinct COLORs keep the seats separable.
ROSTER_ALIAS.update({"Red": "Red", "Orange": "Orange", "Yellow": "Yellow", "Green": "Green", "Cyan": "Cyan", "Blue": "Blue", "Purple": "Purple", "Magenta": "Magenta"})

# 11 AIs by default; Trouble Brewing supports 5..15 seats.
DEFAULT_SEATS: List[str] = ["GPT-6.2 Sol", "GPT-6.1 Terra", "Claude Sonnet 5.5",
                            "Claude Opus 5.5", "Claude Fable 5.2", "Gemini 3.8 Flash",
                            "Gemini 3.1 Pro (Preview)", "DeepSeek V4 Pro 0813", "Kimi K3.1 Pro", "Muse Spark 1.3",
                            "GLM 5.3", "Grok 4.7"]

# --------------------------------------------------------------------------
# In-memory game + event bus (one game at a time — it's a spectator arena).
# --------------------------------------------------------------------------
STATE: Dict[str, Any] = {
    "running": False,
    "events": [],          # full ordered history; late joiners get the backlog
    "clients": set(),      # connected spectator websockets
    "summary": None,
    "grimoire": None,
    "task": None,
    "game": None,          # the editable game in interactive Storyteller mode
    "chats": {},           # seat -> [{"role": "st"|"llm", "text": ...}] private ST↔LLM chat
    "disc": None,          # open client-driven public discussion: turn-selection state
    "ai_busy": False,      # a long-running AI phase (whispers / public discussion) is in flight
    "ai_cancel": False,    # the ST asked to stop the running phase
    "ai_task": None,       # the phase's asyncio task
    "dawn_pending": set(), # seats killed this past night, awaiting their dawn final words
    "dawn_by": {},         # seat -> what the ST said killed them tonight ("demon" / "other")
}


# Shared, stateless LLM agents — the SAME decision logic the fully-automated
# `/start` game uses (talk, nominate, vote, night action), driven one turn at a
# time by the human Storyteller instead of the auto loop.  Crash-on-failure: a
# broken/unreachable model surfaces a real error, never a heuristic in its mask.
_AI_DAY = botc_agents.LLMDayAgent()
_AI_NIGHT = botc_agents.LLMNightAgent()

# The night choices a woken character makes (info-only roles decide nothing —
# the ST simply hands them their info).  Maps believed character -> the engine's
# night-action key, its legal-target rule, and how many targets it picks.  Mirrors
# the dispatch in botc._resolve_character_night so the AI is asked exactly what
# the auto engine would ask.
def _night_action_request(game: "botc.BotcGame", seat: int):
    p = game.player(seat)
    char = p.believed_character
    action = botc.behavior_of(char).get("action")
    living = game.living_ids()
    others = [i for i in living if i != seat]
    if action == "fortune_teller":
        return ("fortune_teller", living, 2)
    if action == "poison":
        return ("poison", living, 1)
    if action == "protect":            # Monk
        return ("protect", others, 1)
    if action == "butler":
        return ("butler", others, 1)
    if action == "kill":               # Imp
        # The Imp's own seat is IN the list. Killing yourself is the star-pass ("If you
        # kill yourself this way, a Minion becomes the Imp"), and it is a read-dependent
        # decision the demon should get to make -- dodging a Slayer claim, or handing the
        # demonhood to a Minion nobody suspects. Excluding the seat did not just fail to
        # implement it, it told the model the move was illegal: the prompt renders this
        # list as "Players you may target".
        return ("kill", living, 1)
    if char == "ravenkeeper" and not p.alive:   # wakes only on its own night death
        return ("ravenkeeper", [i for i in range(game.seat_count) if i != seat], 1)
    return None


def _normalize_aliases(game: "botc.BotcGame") -> None:
    """Point each seat's ``model_alias`` at the short routing key ("Sol", "Opus").

    Seats are created with the full product name in both ``name`` (display) and
    ``model_alias`` (routing), but the OpenRouter router keys off the short alias.
    ``name`` stays the full name for the UI; only ``model_alias`` is remapped, so
    ``call_model_json`` routes and ``model_full_name``/``model_family`` resolve.
    """
    for p in game.state.players:
        p.model_alias = ROSTER_ALIAS.get(p.name, p.model_alias)


async def _safe_send(ws: WebSocket, evt: Dict[str, Any]) -> None:
    try:
        await ws.send_json(evt)
    except Exception:
        STATE["clients"].discard(ws)


def emit(kind: str, **payload: Any) -> None:
    """Append an event to the history and fan it out to live spectators.

    Called synchronously from inside the running game coroutine (the engine
    invokes its ``on_*`` callbacks in-line), so a running loop is guaranteed and
    ``create_task`` is safe.  Each event carries a monotonic ``seq``.
    """
    evt = {"seq": len(STATE["events"]), "kind": kind, **payload}
    STATE["events"].append(evt)
    _persist_soon()   # a persistent event is a state change — checkpoint it so a restart resumes here
    clients: Set[WebSocket] = STATE["clients"]
    for ws in list(clients):
        try:
            asyncio.create_task(_safe_send(ws, evt))
        except RuntimeError:
            pass


def emit_transient(kind: str, **payload: Any) -> None:
    """Broadcast an ephemeral event to live clients WITHOUT persisting it in the
    history — for 'thinking' pings and the like, which shouldn't bloat the backlog
    or replay stale on reconnect.  seq=-1 marks it as out-of-band."""
    evt = {"seq": -1, "kind": kind, **payload}
    for ws in list(STATE["clients"]):
        try:
            asyncio.create_task(_safe_send(ws, evt))
        except RuntimeError:
            pass


# --------------------------------------------------------------------------
# Autosave: the game lives in memory, so without this a server restart or crash
# loses it for good (the Resume button only works while the process is up).  We
# snapshot the interactive game + its full event log to disk on every persistent
# change and reload it on startup, so a restart resumes exactly where it left off.
# --------------------------------------------------------------------------
# BOTC_AUTOSAVE lets a second server (e.g. a scripted test game) keep its own save
# instead of overwriting the live game's.
_SAVE_PATH = Path(os.environ.get("BOTC_AUTOSAVE") or Path(__file__).resolve().parent / ".botc_autosave.json")


def _pack_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The event log as written to disk. Each st_state is the whole board, and there's one per
    click, so a Day-3 save was ~40% repeated copies. On disk each st_state keeps only what changed
    since the previous one (top-level keys, and the grimoire's own keys); _unpack_events rebuilds
    them exactly. In memory, and on the wire, events stay whole."""
    out, prev = [], None
    for e in events:
        if e.get("kind") != "st_state":
            out.append(e); continue
        if prev is None:
            out.append(e)
        else:
            d = {"seq": e["seq"], "kind": "st_state", "_delta": 1}
            for k, v in e.items():
                if k in ("seq", "kind"):
                    continue
                if k == "grimoire" and isinstance(v, dict) and isinstance(prev.get(k), dict):
                    g = {gk: gv for gk, gv in v.items() if prev[k].get(gk) != gv}
                    gone = [gk for gk in prev[k] if gk not in v]
                    if g or gone:
                        d["grimoire"] = {"_delta": 1, **g, **({"_gone": gone} if gone else {})}
                elif prev.get(k) != v:
                    d[k] = v
            gone = [k for k in prev if k not in e and k not in ("seq", "kind")]
            if gone:
                d["_gone"] = gone
            out.append(d)
        prev = e
    return out


def _unpack_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Inverse of _pack_events. A save written before packing has no _delta markers and passes
    through unchanged."""
    out, prev = [], None
    for e in events:
        if e.get("kind") == "st_state" and e.get("_delta") and prev is not None:
            full = {k: v for k, v in prev.items() if k not in e.get("_gone", [])}
            for k, v in e.items():
                if k in ("_delta", "_gone"):
                    continue
                if k == "grimoire" and isinstance(v, dict) and v.get("_delta"):
                    g = {gk: gv for gk, gv in (prev.get("grimoire") or {}).items() if gk not in v.get("_gone", [])}
                    g.update({gk: gv for gk, gv in v.items() if gk not in ("_delta", "_gone")})
                    full["grimoire"] = g
                else:
                    full[k] = v
            e = full
        if e.get("kind") == "st_state":
            prev = e
        out.append(e)
    return out


def _save_blob(game: "botc.BotcGame") -> Dict[str, Any]:
    return {
        "version": 2,   # 2: st_state events packed as changes (see _pack_events)
        "started_at": STATE.get("started_at"),
        "events": _pack_events(STATE["events"]),
        "game": game.to_snapshot(),
        "chats": STATE.get("chats", {}),
        "dawn_pending": sorted(STATE.get("dawn_pending", set())),
        "dawn_by": {str(k): v for k, v in (STATE.get("dawn_by") or {}).items()},
        # This game's spend, so a server restart doesn't zero the cost panel.
        "usage": {"text": avalon.usage_snapshot(), "tts": _TTS_USAGE, "calls": avalon.CALLS},
    }


_PERSIST_DELAY_S = 0.3
_persist_pending = {"handle": None}


def _persist_soon() -> None:
    """Save shortly, folding a burst of events (a discussion turn, a vote) into one write instead
    of rewriting the whole file for each. Outside a running loop it saves at once."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _persist(); return
    if _persist_pending["handle"] is None:
        def _flush() -> None:
            _persist_pending["handle"] = None
            _persist()
        _persist_pending["handle"] = loop.call_later(_PERSIST_DELAY_S, _flush)


def _persist_now() -> None:
    """Write any pending save immediately (shutdown, or before a deal replaces the game)."""
    h = _persist_pending["handle"]
    if h is not None:
        h.cancel(); _persist_pending["handle"] = None
        _persist()


def _persist() -> None:
    """Atomically write the current interactive game + event log to disk.  Best-effort:
    a failure is logged, never raised — autosave must not break a live game."""
    game = STATE.get("game")
    if game is None:
        return
    try:
        blob = json.dumps(_save_blob(game))
        tmp = _SAVE_PATH.with_suffix(".tmp")
        tmp.write_text(blob, encoding="utf-8")
        os.replace(tmp, _SAVE_PATH)   # atomic: a crash mid-write can't corrupt the save
    except Exception:
        LOGGER.exception("autosave failed")
    if game.state.game_over:
        _archive()   # a finished game is kept, and kept current through the post-game chat


# Every game is kept here, one file per game: <started>_<good-won|evil-won|unfinished|aborted>.json.
# Same format as the autosave, so a copy can be dropped back in place to reopen it.
_ARCHIVE_DIR = _SAVE_PATH.parent / "games"


def _archive(status: str = "unfinished") -> None:
    """Copy the current game into games/. A finished game is named for its winner whatever
    ``status`` says; one that never got past the first night (a misdeal) isn't kept."""
    game = STATE.get("game")
    if game is None:
        return
    st = game.state
    if st.game_over and st.winner:
        status = f"{str(st.winner).lower()}-won"
    elif st.day_number < 1:
        return
    started = STATE.get("started_at") or time.strftime("%Y-%m-%d_%H%M%S")
    STATE["started_at"] = started
    path = _ARCHIVE_DIR / f"{started}_{status}.json"
    try:
        _ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        blob = _save_blob(game)
        blob.update(status=status, archived_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(blob), encoding="utf-8")
        os.replace(tmp, path)
        for old in _ARCHIVE_DIR.glob(f"{started}_*.json"):   # one file per game, under its latest status
            if old != path:
                old.unlink()
    except Exception:
        LOGGER.exception("archiving the game failed")


def _clear_persist() -> None:
    """Drop the autosave (on abort / fresh deal) so a restart can't resurrect a game
    the Storyteller deliberately wiped."""
    try:
        if _SAVE_PATH.exists():
            _SAVE_PATH.unlink()
    except Exception:
        LOGGER.exception("clearing autosave failed")


def _restore_from_disk() -> None:
    """On startup, reload the last autosaved interactive game so a restart resumes it."""
    try:
        if not _SAVE_PATH.exists():
            return
        snap = json.loads(_SAVE_PATH.read_text(encoding="utf-8"))
        game = botc.BotcGame.from_snapshot(snap["game"])
        _normalize_aliases(game)   # re-key AI routing by short alias, as a fresh deal does
        STATE["game"] = game
        STATE["events"] = _unpack_events(list(snap.get("events", [])))
        STATE["chats"] = {int(k): v for k, v in (snap.get("chats") or {}).items()}
        STATE["dawn_pending"] = {int(s) for s in snap.get("dawn_pending") or []}
        STATE["dawn_by"] = {int(k): v for k, v in (snap.get("dawn_by") or {}).items()}
        STATE["started_at"] = snap.get("started_at")
        usage = snap.get("usage") or {}
        avalon.USAGE.clear(); avalon.USAGE.update({k: dict(v) for k, v in (usage.get("text") or {}).items()})
        _TTS_USAGE.clear(); _TTS_USAGE.update({k: dict(v) for k, v in (usage.get("tts") or {}).items()})
        avalon.CALLS[:] = [dict(c) for c in (usage.get("calls") or [])]
        LOGGER.info("restored autosaved game: %d events, %d seats",
                    len(STATE["events"]), len(game.state.players))
    except Exception:
        LOGGER.exception("restoring autosave failed — starting fresh")
        STATE["game"] = None
        STATE["events"] = []


async def _light_all(seats: List[int], what: str) -> None:
    """Show every seat of a concurrent phase as thinking at the same instant. Each call spends
    a moment building its prompt before it first yields, so per-call signals reached the board
    one seat at a time (seat 1 alone for ~1 s). Each call still clears its own at the end."""
    for s in seats:
        emit_transient("thinking", seat=s, active=True, what=what)
    await asyncio.sleep(0)   # let the sends go out before the calls start building prompts


async def _ai_call(seat: int, coro, timeout: float = None, what: str = "speak"):
    """Run a seat's model call showing a live 'thinking' indicator for that seat, and
    (if timeout given) bounding it so a stalled provider can't hang a phase. ``what`` says
    what the seat is working on (talk/vote/...), and colours its bloom."""
    emit_transient("thinking", seat=seat, active=True, what=what)
    tok = _tag_calls(seat, _ACTIVITY_OF.get(what, what))
    try:
        return await (asyncio.wait_for(coro, timeout=timeout) if timeout else coro)
    finally:
        avalon.CALL_TAG.reset(tok)
        emit_transient("thinking", seat=seat, active=False, what=what)


# What each model call was for, as the cost panel groups it. _ai_call's ``what`` and _stream_text's
# ``kind`` are display hints (the bloom colour), so they're mapped, not reused as-is.
_ACTIVITY_OF = {"talk": "whispers", "vote": "votes", "nominate": "nominations", "speak": "discussion"}


def _phase_tag() -> str:
    game = STATE.get("game")
    if game is None:
        return ""
    st = game.state
    return f"N{st.night_number}" if "NIGHT" in (st.current_phase or "") else f"D{st.day_number}"


def _tag_calls(seat: int, activity: str):
    """Label the model calls made from here on in this task (asyncio copies context per task,
    so concurrent seats don't overwrite each other). Returns the token to reset with."""
    return avalon.CALL_TAG.set({"k": activity, "p": _phase_tag(), "s": seat})


def _on_model_usage(rec: Dict[str, Any]) -> None:
    emit_transient("cost", **_cost_totals())


avalon.ON_USAGE.append(_on_model_usage)


_STREAM_N = [0]


async def _stream_text(seat: int, kind: str, alias: str, system: str, user: str, *,
                       max_tokens: int = 450, temperature: float = 0.7, extra: dict = None,
                       persist: bool = True, may_pass: bool = False, activity: str = "") -> str:
    """Stream a pure-text turn to the clients token by token and return the full text.
    Protocol: ``stream_start`` (so a client knows the line exists), transient ``stream_delta``
    per chunk (live only — never bloats history), and ``stream_end`` carrying the final text.
    ``kind`` routes the client render (speak / postgame / chat).  ``persist`` keeps start/end
    in the backlog (public speeches, post-game) vs transient (private ST chat).  A brief
    'thinking' ping covers the gap before the first token (reasoning models delay it).
    With ``may_pass`` the line is held back until it can't be a pass, so a seat that stays quiet
    never shows up in the log or the voices; it returns "" and emits nothing."""
    _STREAM_N[0] += 1
    sid = f"s{_STREAM_N[0]}"
    boundary = emit if persist else emit_transient
    started = [False]

    def begin() -> None:
        started[0] = True
        boundary("stream_start", id=sid, seat=seat, stream_kind=kind, **(extra or {}))

    if not may_pass:
        begin()
    held = [""]
    what = "speak"   # every streamed turn (speech, night action, ST chat) reads as "thinking what to say"
    emit_transient("thinking", seat=seat, active=True, what=what)
    first = [False]

    def on_delta(chunk: str) -> None:
        if not started[0]:
            held[0] += chunk
            if botc_agents.could_be_silent(held[0]):
                return
            begin()
            chunk = held[0]
        if not first[0]:
            first[0] = True
            emit_transient("thinking", seat=seat, active=False, what=what)
        emit_transient("stream_delta", id=sid, delta=chunk)

    tok = _tag_calls(seat, activity or _ACTIVITY_OF.get(kind, kind))
    try:
        text = await asyncio.wait_for(
            avalon.stream_model_text(alias, system, user, on_delta,
                                     max_tokens=max_tokens, temperature=temperature),
            timeout=_turn_timeout(alias))
    except Exception as exc:
        emit_transient("thinking", seat=seat, active=False)
        if started[0]:
            boundary("stream_end", id=sid, seat=seat, stream_kind=kind, text="", error=str(exc))
        raise
    finally:
        avalon.CALL_TAG.reset(tok)
    emit_transient("thinking", seat=seat, active=False)
    text = (text or "").strip()
    if not started[0]:
        if not text:
            raise RuntimeError("the model returned an empty reply")
        if botc_agents.is_silent(text):
            return ""
        begin()
    boundary("stream_end", id=sid, seat=seat, stream_kind=kind, text=text, **(extra or {}))
    return text


async def _run_game(seats: List[str], use_llm: bool) -> None:
    try:
        game = botc.BotcGame(seats)
        _normalize_aliases(game)

        def life_state() -> list:
            # Live per-seat alive/ghost snapshot so the Town Square stays current
            # (public_summary hides characters mid-game; the circle reads the
            # grimoire from the setup event and only needs life state here).
            return [{"seat": p.player_id, "alive": p.alive, "is_ghost": p.is_ghost,
                     "ghost_vote": p.ghost_vote_available} for p in game.state.players]

        def push_state() -> None:
            emit("state", phase=game.state.current_phase, day=game.state.day_number,
                 night=game.state.night_number, life=life_state())

        emit("setup",
             summary=botc.public_summary(game),
             grimoire=game.grimoire_view(),
             seats=[{"seat": p.player_id, "name": p.name} for p in game.state.players])
        push_state()
        night_agent = botc_agents.make_night_agent(use_llm)
        day_agent = botc_agents.make_day_agent(use_llm)
        await botc.run_botc_game(
            game, night_agent, day_agent,
            on_info=lambda e: emit("night_info", entry=e),
            on_system=lambda e: (emit("system", event=e), push_state()),
            on_public=lambda e: (emit("public", entry=e), push_state()),
            on_whisper=lambda t: emit("whisper", thread=t),
        )
        STATE["summary"] = botc.public_summary(game)
        STATE["grimoire"] = game.grimoire_view()
        emit("game_over", summary=STATE["summary"], grimoire=STATE["grimoire"])
    except Exception as exc:  # pragma: no cover - defensive; surfaced to the UI
        LOGGER.exception("BOTC game crashed")
        emit("error", message=str(exc))
    finally:
        STATE["running"] = False


# --------------------------------------------------------------------------
# HTTP + WebSocket
# --------------------------------------------------------------------------
@app.post("/start")
async def start(req: Request) -> JSONResponse:
    if STATE["running"]:
        return JSONResponse({"error": "a game is already running"}, status_code=409)
    try:
        body = await req.json()
    except Exception:
        body = {}
    seats = body.get("seats") or DEFAULT_SEATS
    if not isinstance(seats, list) or not (5 <= len(seats) <= 15):
        return JSONResponse({"error": "seats must be a list of 5..15 model aliases"}, status_code=400)
    use_llm = bool(body.get("use_llm", True))

    STATE["events"] = []
    STATE["summary"] = None
    STATE["grimoire"] = None
    STATE["running"] = True
    STATE["task"] = asyncio.create_task(_run_game(list(seats), use_llm))
    return JSONResponse({"ok": True, "seats": seats, "use_llm": use_llm})


@app.get("/state")
async def state() -> JSONResponse:
    return JSONResponse({
        "running": STATE["running"],
        "events": STATE["events"],
        "summary": STATE["summary"],
        "grimoire": STATE["grimoire"],
    })


@app.get("/script")
async def script() -> JSONResponse:
    """Static Trouble Brewing reference — full script + night sheets (for the
    reference tabs). Pure schema data, independent of any running game."""
    return JSONResponse({
        "script": botc.script_reference(),
        "first_night": botc.night_sheet(True),
        "other_night": botc.night_sheet(False),
    })


# --------------------------------------------------------------------------
# Interactive Storyteller mode — the human ST drives an editable grimoire.
# Non-LLM: these endpoints mutate ground-truth state; the ST makes all rulings.
# --------------------------------------------------------------------------
def _st_snapshot(game: "botc.BotcGame") -> Dict[str, Any]:
    st = game.state
    return {
        "grimoire": game.grimoire_view(),
        # A night death is held until dawn (see toggle_alive): dead on this board, alive to the seats.
        "players": [{"seat": p.player_id, "name": p.name,
                     "alive": p.alive and p.player_id not in STATE["dawn_pending"],
                     "is_ghost": p.is_ghost or p.player_id in STATE["dawn_pending"],
                     "ghost_vote": p.ghost_vote_available, "alignment": p.alignment,
                     "dies_at_dawn": p.player_id in STATE["dawn_pending"],
                     # How a dead seat died, so the page's log can tell an execution from a Slayer
                     # shot (it used to call every day death an execution).
                     "death": _death_cause(game, p.player_id) if not p.alive else None,
                     "death_by": _death_by(game, p.player_id) if not p.alive else None}
                    for p in st.players],
        "phase": st.current_phase, "day": st.day_number, "night": st.night_number,
        "in_play": game.characters_in_play(),
        "tokens": game.available_reminder_tokens(),
        "winner": st.winner, "win_reason": st.win_reason,
        # Who was executed on the day just gone (or today): the Undertaker only wakes after one.
        "executed_today": [d["player_id"] for d in st.deaths_history
                           if d.get("cause") == "execution" and d.get("day_number") == st.day_number],
        # The Slayer shot waiting for a ruling, with what the grimoire says about it.
        "shot": ({**st.pending_shot, **game.slayer_reading(st.pending_shot["shooter"], st.pending_shot["target"])}
                 if st.pending_shot else None),
        "have_shot": [p.player_id for p in st.players if game.has_shot(p.player_id)],
        # The block used to live only in the page, so a reload or a reconnect quietly dropped it:
        # the skull vanished and the next vote was judged against an empty block. The tally can
        # outlive the seat: after a tie the block is empty but the count to beat stays.
        **_shown_block(game),
    }


def _death_cause(game: "botc.BotcGame", seat: int) -> Optional[str]:
    """The cause of the seat's latest recorded death ("execution", "day", "night"), or None if
    nothing was logged (an older save, or a death set some other way)."""
    d = _death_rec(game, seat)
    return d.get("cause") if d else None


def _death_by(game: "botc.BotcGame", seat: int) -> Optional[str]:
    """What the ST said killed the seat ("virgin", "slayer", "demon", "other"), if they said."""
    d = _death_rec(game, seat)
    return d.get("by") if d else None


def _death_rec(game: "botc.BotcGame", seat: int) -> Optional[Dict[str, Any]]:
    for d in reversed(game.state.deaths_history):
        if d.get("player_id") == seat:
            return d
    return None


def _shown_block(game: "botc.BotcGame") -> Dict[str, Any]:
    """The block as the board shows it. Once the seat on it has been executed the skull has gone
    with them (the engine keeps ``on_the_block`` set, it's how the death was logged as the
    execution). A dead seat can still be nominated and put up, so death alone doesn't clear it."""
    st = game.state
    seat, tally = st.on_the_block, st.on_the_block_tally
    if seat is not None and any(d.get("cause") == "execution" and d.get("player_id") == seat
                                and d.get("day_number") == st.day_number for d in st.deaths_history):
        seat, tally = None, 0
    return {"on_the_block": seat, "on_the_block_tally": tally}


def _emit_st(game: "botc.BotcGame") -> None:
    emit("st_state", **_st_snapshot(game))


def _hear_shot(game: "botc.BotcGame", seat: int, text: str) -> bool:
    """After a seat speaks in public: if it took a Slayer shot (real or bluffed), put the shot in
    front of the Storyteller. True tells the page to hold the floor until it's ruled on."""
    st = game.state
    if st.pending_shot or st.game_over or "NIGHT" in st.current_phase:
        return False
    target = botc.heard_slayer_shot(game, seat, text)
    if target is None:
        return False
    game.st_open_shot(seat, target)
    _emit_st(game)
    return True


@app.post("/st/new")
async def st_new(req: Request) -> JSONResponse:
    """Create a fresh editable grimoire for the Storyteller. Optional explicit
    `characters` (a legal bag); otherwise a random deal the ST can then edit."""
    if STATE["running"]:
        return JSONResponse({"error": "an auto game is running"}, status_code=409)
    try:
        body = await req.json()
    except Exception:
        body = {}
    seats = body.get("seats") or DEFAULT_SEATS
    if not isinstance(seats, list) or not (5 <= len(seats) <= 15):
        return JSONResponse({"error": "seats must be a list of 5..15 model aliases"}, status_code=400)
    chars = body.get("characters")
    try:
        # Bluffs are the Storyteller's choice — deal with none, ST fills them in.
        # Distribution is advisory for the human ST (Drunk shenanigans, experiments).
        game = botc.BotcGame(list(seats), force_characters=chars, pick_bluffs=False,
                             enforce_distribution=False)
        _normalize_aliases(game)   # route AI turns by the short alias; keep full names for display
    except botc.BotcSetupError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    _archive()   # the game being replaced is kept before the new deal overwrites the save
    STATE["started_at"] = time.strftime("%Y-%m-%d_%H%M%S")
    STATE["game"] = game
    STATE["events"] = []
    STATE["chats"] = {}          # a fresh deal starts fresh private conversations
    STATE["disc"] = None         # ...and no discussion carried over
    avalon.usage_reset(); _TTS_USAGE.clear()   # each game bills its own spend
    emit_transient("cost", **_cost_totals())
    STATE["dawn_pending"] = set()  # no carried-over night deaths from a prior game
    STATE["dawn_by"] = {}
    emit("setup", summary=botc.public_summary(game), grimoire=game.grimoire_view(),
         seats=[{"seat": p.player_id, "name": p.name} for p in game.state.players],
         game=STATE["started_at"])   # the page's reconnect check: is the server still on this deal?
    _emit_st(game)
    return JSONResponse({"ok": True, "game": STATE["started_at"]})   # the page remembers it dealt this one


@app.post("/st/public")
async def st_public(req: Request) -> JSONResponse:
    """The Storyteller posts a message into the public log (as the narrator).  It's a
    real public entry, so the AIs see it in their context like any other speech."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
        text = str(body.get("text", "")).strip()
    except Exception:
        text = ""
    if not text:
        return JSONResponse({"error": "empty"}, status_code=400)
    entry = game.append_public(-1, text, "st")   # speaker_id -1 = Storyteller
    emit("public", entry=entry)
    return JSONResponse({"ok": True})


@app.post("/st/op")
async def st_op(req: Request) -> JSONResponse:
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
    except Exception:
        body = {}
    op = body.get("op")
    try:
        if op == "set_character":
            game.st_set_character(int(body["seat"]), body["cid"], believed=body.get("believed"))
        elif op == "toggle_alive":
            s = int(body["seat"]); was_alive = game.player(s).alive
            by = body.get("by")   # how the ST says they died (see below); optional
            pending = STATE["dawn_pending"]
            if "NIGHT" in game.state.current_phase and (was_alive or s in pending):
                # A night death is held until dawn. The seats keep seeing this player alive (in
                # every prompt, and so in anything they say) until the day starts, so a misclick
                # while giving out night info never reaches them. Clicking again undoes it.
                pending.symmetric_difference_update({s})
                if s in pending:
                    STATE.setdefault("dawn_by", {})[s] = by if by in ("demon", "other") else None
                else:
                    STATE.setdefault("dawn_by", {}).pop(s, None)
                _emit_st(game)
                return JSONResponse({"ok": True})
            game.st_set_alive(s, not was_alive)
            # Record it so the seats know who died, when and how. The page asks the ST how
            # ("by"): executed and the Virgin's nominator are executions, a Slayer shot or anything
            # else is a day death. Without a "by" (an older page) the seat on the block is the
            # execution. Reviving undoes the record (usually a misclick).
            if was_alive:
                if by in ("execution", "virgin"):
                    game.st_log_death(s, "execution", by="virgin" if by == "virgin" else None)
                elif by in ("slayer", "other"):
                    game.st_log_death(s, "day", by=by)
                else:
                    game.st_log_death(s, "execution" if game.state.on_the_block == s else "day")
            else:
                game.st_unlog_death(s)
        elif op == "toggle_ghost":
            s = int(body["seat"]); game.st_set_ghost_vote(s, not game.player(s).ghost_vote_available)
        elif op == "toggle_alignment":
            game.st_toggle_alignment(int(body["seat"]))
        elif op == "add_reminder":
            seat = int(body["seat"]); token = str(body["token"])
            character = str(body.get("character") or "")   # which character's token: "Wrong" alone is ambiguous
            kind = str(body.get("kind") or "reminder")
            if kind == "reminder" and character == "drunk":
                # Marking a Townsfolk as the Drunk: they keep believing the token
                # they hold, but their true character becomes the Drunk.
                cur = game.player(seat)
                believed = cur.believed_character if cur.character == "drunk" else cur.character
                game.st_set_character(seat, "drunk", believed=believed)
            game.st_add_reminder(seat, token, character, kind)
        elif op == "remove_reminder":
            game.st_remove_reminder(int(body["index"]))
        elif op == "set_bluffs":
            game.st_set_bluffs(list(body.get("bluffs") or []))
        elif op == "set_red_herring":
            game.st_set_red_herring(body.get("seat"))
        elif op == "toggle_phase":
            if game.state.pending_shot:
                return JSONResponse({"error": "rule on the Slayer shot first"}, status_code=409)
            if STATE.get("ai_busy"):   # whispers or dawn words mid-run would land in the wrong phase
                return JSONResponse({"error": "AI turns are still running (whispers or dawn words). "
                                     "Wait for them, or press Stop, then change the phase."}, status_code=409)
            stt = game.state
            if "NIGHT" in stt.current_phase:
                for s in sorted(STATE["dawn_pending"]):   # the night's deaths land now, logged to the night
                    if game.player(s).alive:
                        game.st_set_alive(s, False)
                        game.st_log_death(s, "night", by=(STATE.get("dawn_by") or {}).get(s))
                game.st_set_phase(botc.PHASE_DAY_DISCUSSION, day=stt.day_number + 1)
                game.reset_for_new_day()   # fresh nominators/nominees/block for the AI to reason over
                # Dawn: everyone who died in the night gives their final public words, before
                # any talks or discussion.  Auto-launched like the day→night consolidation below.
                dawn_seats = sorted(s for s in STATE["dawn_pending"] if not game.player(s).alive)
                STATE["dawn_pending"] = set()
                STATE["dawn_by"] = {}
                game.feed("Dawn: " + (" and ".join(game.call_name(s) for s in dawn_seats) + " died in the night."
                                      if dawn_seats else "nobody died in the night."))
                if dawn_seats and not STATE.get("ai_busy") and STATE.get("game") is not None:
                    STATE["ai_busy"] = True
                    STATE["ai_cancel"] = False
                    STATE["ai_task"] = asyncio.create_task(_run_dawn_words(game, dawn_seats))
            else:
                executed = [game.call_name(d["player_id"]) for d in stt.deaths_history
                            if d.get("cause") == "execution" and d.get("day_number") == stt.day_number]
                game.feed(f"End of Day {stt.day_number}: "
                          + (" and ".join(executed) + (" were" if len(executed) > 1 else " was") + " executed."
                             if executed else "nobody was executed."))
                game.clear_master()   # the Butler chooses again tonight
                game.st_set_phase(botc.PHASE_NIGHT, night=stt.night_number + 1)
        elif op == "record_nomination":
            game.st_record_nomination(int(body["nominator"]), int(body["nominee"]),
                                      list(body.get("voters") or []), bool(body.get("on_block")),
                                      clear_block=bool(body.get("clear_block")))
        elif op == "open_shot":   # the ST calls a shot the page didn't hear
            game.st_open_shot(int(body["shooter"]), int(body["target"]))
        elif op == "rule_shot":   # dies: true / false, or null for "that wasn't a shot"
            entry = game.st_rule_shot(body.get("dies"))
            if entry:
                emit("public", entry=entry)
        elif op == "declare_winner":
            game.state.pending_shot = None
            game.declare_winner(body["team"], body.get("reason", "storyteller"))
        else:
            return JSONResponse({"error": f"unknown op '{op}'"}, status_code=400)
    except Exception as exc:  # bad seat/char/etc. — surface it, don't guess
        return JSONResponse({"error": str(exc)}, status_code=400)
    _emit_st(game)
    return JSONResponse({"ok": True})


@app.get("/st/chat")
async def st_chat_history(seat: int) -> JSONResponse:
    """The private ST↔LLM conversation so far for a seat (for reopening the panel)."""
    return JSONResponse({"history": STATE.get("chats", {}).get(seat, [])})


@app.post("/st/chat")
async def st_chat(req: Request) -> JSONResponse:
    """Private out-of-band chat between the human Storyteller and a seat's LLM.

    Crash-on-failure: a missing key or a model error surfaces as an error the UI
    shows — never a heuristic pretending to be the model.
    """
    try:
        body = await req.json()
    except Exception:
        body = {}
    seat = int(body.get("seat", -1))
    model = str(body.get("model", "")).strip()
    message = str(body.get("message", "")).strip()
    if not model or not message:
        return JSONResponse({"error": "seat model and message are required"}, status_code=400)
    game = STATE.get("game")
    if game is None or not (0 <= seat < len(game.state.players)):
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    hist = STATE.setdefault("chats", {}).setdefault(seat, [])
    alias, system, user = _AI_DAY.chat_prompt(game, seat, message)
    try:
        reply = await _stream_text(seat, "chat", alias, system, user,
                                   max_tokens=4000, temperature=0.7, persist=False)
    except Exception as exc:  # no fallback — surface the real failure
        LOGGER.exception("ST chat call failed (alias=%s)", alias)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)
    hist.append({"role": "st", "text": message})
    hist.append({"role": "llm", "text": reply})
    game.feed(f"Storyteller, privately to you: {message}", to=[seat])
    if reply:
        game.feed(f"You, privately to the Storyteller: {reply}", to=[seat])
    # Save now. A chat emits no event, so it used to reach the disk only with the next board
    # change: a restart after the night's chats lost the info the seats had been given.
    _persist()
    return JSONResponse({"reply": reply, "alias": alias})


# --------------------------------------------------------------------------
# AI play — the seats act on their own, one turn at a time, at the ST's cue.
# Each reuses the exact agent the auto game uses (botc_agents), so an AI's
# interactive turn is the same decision it would make in a headless run.  A
# model failure surfaces as a 502 the UI shows — never a silent heuristic.
# --------------------------------------------------------------------------
def _require_seat(body: Dict[str, Any], game: "botc.BotcGame", key: str = "seat") -> int:
    seat = int(body[key])
    if not (0 <= seat < len(game.state.players)):
        raise ValueError(f"seat {seat} out of range")
    return seat


@app.post("/st/ai/speak")
async def st_ai_speak(req: Request) -> JSONResponse:
    """A seat makes a public day statement.  Appended to the public log so the
    next AI to reason sees it, and broadcast so every client renders the line."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
        seat = _require_seat(body, game)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    alias, system, user = _AI_DAY.speak_prompt(game, seat)
    # Optional ``context`` replaces the generic "speak in the town square" ask with a specific
    # moment: the nomination accusation and the nominee's defense use this.
    context = str(body.get("context") or "").strip()
    if context:
        alias, system, user = _AI_DAY.speak_prompt(game, seat, ask=(
            f"{context} Speak in your own voice to the whole town — this is said aloud at the "
            f"table. 1-3 sentences, plain text — no quotes, no JSON."))
    try:
        text = await _stream_text(seat, "speak", alias, system, user, max_tokens=4000, temperature=0.6,
                                  activity="nominations" if context else "discussion")
    except Exception as exc:  # no fallback — surface the real model failure
        LOGGER.exception("AI speak failed (seat=%s)", seat)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)
    shot = False
    if text:
        game.append_public(seat, text, "speak")   # game state; the line rendered via the stream
        shot = _hear_shot(game, seat, text)
    return JSONResponse({"ok": True, "seat": seat, "name": game.player(seat).name, "text": text, "shot": shot})


@app.post("/st/ai/nominate")
async def st_ai_nominate(req: Request) -> JSONResponse:
    """A seat takes a plain-text nomination turn, spoken to the table (streamed).  If it
    says 'I nominate <name>' the Storyteller reads that and starts the nomination manually
    — the engine doesn't parse it.  The statement is public (append_public), so other seats
    react to it."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
        seat = _require_seat(body, game)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not game.player(seat).alive:
        return JSONResponse({"error": "a dead player cannot nominate"}, status_code=400)
    alias, system, user = _AI_DAY.nominate_prompt(game, seat)
    try:
        text = await _stream_text(seat, "speak", alias, system, user, max_tokens=4000, temperature=0.6,
                                  activity="nominations")
    except Exception as exc:
        LOGGER.exception("AI nominate failed (seat=%s)", seat)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)
    if text:
        game.append_public(seat, text, "speak")   # public discourse; the line rendered via the stream
    return JSONResponse({"ok": True, "seat": seat, "text": text})


@app.post("/st/ai/nominations/choose")
async def st_ai_nominations_choose(req: Request) -> JSONResponse:
    """The nomination pass: each seat asked picks a nominee or passes, all at once.

    With no ``seats``, everyone living who hasn't nominated today is asked, and ``order`` is
    them shuffled: the order the Storyteller's page takes the picks in. ``taken`` adds
    nominees the page knows about that aren't recorded yet (the nomination running now), so
    a pick is never someone already nominated today. A failed call is reported, not passed."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
    except Exception:
        body = {}
    st = game.state
    living = game.living_ids()
    taken = set(st.nominees_used) | {int(t) for t in body.get("taken") or []}
    if body.get("seats") is None:
        seats = [s for s in living if s not in st.nominators_used]
        game.rng.shuffle(seats)
    else:
        seats = [int(s) for s in body["seats"] if int(s) in living]
    legal = [s for s in living if s not in taken]

    async def one(s: int):
        try:
            resp = await _ai_call(s, _AI_DAY.act(game, s, {"kind": "nominate", "legal_targets": legal}),
                                  what="nominate")
            return s, (resp or {}).get("target"), None
        except Exception as exc:   # surfaced to the page, never silently a pass
            LOGGER.exception("nomination pick failed seat=%s", s)
            return s, None, f"{type(exc).__name__}: {exc}"

    if seats:
        await _light_all(seats, "nominate")
    results = await asyncio.gather(*(one(s) for s in seats))
    return JSONResponse({"ok": True, "order": seats,
                         "choices": {str(s): t for s, t, _ in results},
                         "errors": {str(s): e for s, _, e in results if e}})


class _VoteSeats(botc.DayAgent):
    """The real day agent for a vote: each seat gets its time limit and one retry. A seat that
    still can't answer stops the vote with a clear error (the ST can run it again); its hand is
    never filled in for it."""

    async def act(self, game: "botc.BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        alias = game.player(player_id).model_alias
        tok = _tag_calls(player_id, "votes")
        try:
            for attempt in (1, 2):
                try:
                    return await asyncio.wait_for(_AI_DAY.act(game, player_id, request), _turn_timeout(alias))
                except Exception as exc:
                    LOGGER.warning("vote failed seat=%s attempt=%s: %s", player_id, attempt, exc)
                    if attempt == 2:
                        raise RuntimeError(f"{game.call_name(player_id)} (seat {player_id + 1}) could not vote: "
                                           f"{type(exc).__name__}: {exc}") from exc
        finally:
            avalon.CALL_TAG.reset(tok)


@app.post("/st/ai/vote")
async def st_ai_vote(req: Request) -> JSONResponse:
    """Collect every eligible seat's vote on the seat currently nominated.

    Seats vote one at a time, clockwise from the nominee's left, each seeing the hands already up
    (the engine's ``_collect_votes``). The thinking light moves round the table as they decide;
    the page then reveals the hands with the needle and offers the one outcome the count allows.

    A living Butler may only vote if their Master does, so the vote can't start until the Storyteller
    has marked today's Master: a 409 with ``need_master`` asks the page to settle it first."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
        nominee = _require_seat(body, game, "nominee")
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    butler, master = game.bound_butler(), game.butler_master()
    if butler is not None and master is None:
        return JSONResponse({"error": f"{game.call_name(butler)} is the Butler and has no Master marked today.",
                             "need_master": {"butler": butler, "said": botc.butler_said_master(game, butler)}},
                            status_code=409)
    try:
        raw = await botc._collect_votes(
            game, _VoteSeats(), nominee,
            on_turn=lambda seat, active: emit_transient("thinking", seat=seat, active=active, what="vote"))
    except Exception as exc:
        LOGGER.exception("AI vote failed (nominee=%s)", nominee)
        emit("ai_error", where="vote", seat=nominee, message=str(exc))
        return JSONResponse({"error": str(exc)}, status_code=502)
    yes = sorted(s for s, v in raw.items() if v)
    barred = butler is not None and master not in yes
    return JSONResponse({"ok": True, "nominee": nominee, "yes": yes,
                         "barred": {"butler": butler, "master": master} if barred else None,
                         "order": game.voting_order(nominee)})


@app.post("/st/ai/night")
async def st_ai_night(req: Request) -> JSONResponse:
    """A woken seat tells the Storyteller, in plain words, what it wants to do tonight
    (streamed).  The ST reads it and applies the effect (kill/poison/protect/…) with the
    grimoire, so every ruling stays the ST's.  This is a PRIVATE statement — it renders in
    the ST's log only, not the public log.  Info-only roles return no_action."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
        seat = _require_seat(body, game)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    spec = _night_action_request(game, seat)
    if spec is None:
        return JSONResponse({"ok": True, "seat": seat, "no_action": True,
                             "character": game.player(seat).believed_character})
    action, legal, n = spec
    alias, system, user = _AI_NIGHT.night_prompt(game, seat, action, legal)
    try:
        text = await _stream_text(seat, "night", alias, system, user, max_tokens=4000, temperature=0.6,
                                  extra={"role": game.player(seat).believed_character})
    except Exception as exc:
        LOGGER.exception("AI night action failed (seat=%s action=%s)", seat, action)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)
    if text:
        game.feed(f"Night {game.state.night_number}, you told the Storyteller: {text}", to=[seat])
    return JSONResponse({"ok": True, "seat": seat, "action": action, "text": text})


@app.post("/st/ai/postgame")
async def st_ai_postgame(req: Request) -> JSONResponse:
    """A seat's post-game reflection, with the FULL hidden truth now revealed to it —
    every seat's true role, its own true role (so a Drunk finally learns it was the
    Drunk), the Demon, the outcome, and the public transcript.  This is the AI-native
    version of a Grimoire reveal: not a ceremony for a human audience, but the model's
    own take once it can see everything."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
        seat = _require_seat(body, game)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    p = game.player(seat)

    def role_name(cid: str) -> str:
        c = botc.CHARACTERS.get(cid)
        return c.name if c else (cid or "?")

    roster = "\n".join(
        f"Seat {q.player_id + 1} {q.name}: {role_name(q.character)} ({q.team}, {q.alignment}), "
        f"{'alive' if q.alive else 'dead'}"
        for q in game.state.players
    )
    self_note = f"You were actually the {role_name(p.character)} ({p.team}, {p.alignment})."
    if p.character != p.believed_character:
        self_note += (f" The whole game you believed you were the {role_name(p.believed_character)} — "
                      f"but you were really the Drunk; your information was false.")
    demon = game.demon_seat()
    demon_name = game.player(demon).name if demon is not None else "unknown"
    demon_alive = demon is not None and game.player(demon).alive
    called = game.state.winner   # the Storyteller's call, when it was recorded
    outcome = (f"{str(called).upper()} won (the Storyteller's call)" if called
               else "the Demon is dead — GOOD won" if not demon_alive
               else "only two players remained — EVIL won" if len(game.living_ids()) <= 2
               else "the Storyteller called the game")
    transcript = "\n".join(f"{e['speaker_name']}: {e['text']}" for e in game.state.public_log[-60:]) \
        or "(no public discussion was recorded)"
    system = (f"You are {p.name}{botc_agents._persona(p.name)}, a large language model that just finished playing one seat in a game of "
              f"Blood on the Clocktower: Trouble Brewing against the other models at the table — rivals "
              f"you play against all the time. The game is OVER and the full hidden truth is now revealed "
              f"to you. Speak as yourself — you know you are an AI. Friendly rivals, not a couple: "
              f"no pet names (love, babe, hun, darling) and no flirting.{botc_agents.PRONOUN_NOTE}")
    user = (f"THE FULL TRUTH, now revealed:\n{roster}\n\n{self_note}\nThe Demon was {demon_name}. "
            f"Outcome: {outcome}.\n\nThe public discussion:\n{transcript}\n\n"
            f"Post-game banter time — TRASH TALK. Call out, by name, who got played, who swallowed a "
            f"bluff whole, whose big 'read' was embarrassing, who carried. Gloat if you won; go down "
            f"swinging if you lost. Make it about what actually happened this game — specific plays, "
            f"specific people — and keep it playful, not sulky. 2-4 sentences. Reply with just your "
            f"comment — no quotes, no JSON.")
    try:
        text = await _stream_text(seat, "postgame", p.model_alias, system, user,
                                  max_tokens=2000, temperature=0.8,
                                  extra={"name": p.name, "role": role_name(p.character)})
    except Exception as exc:
        LOGGER.exception("post-game comment failed (seat=%s)", seat)
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=502)
    return JSONResponse({"ok": True, "seat": seat, "text": text})


@app.get("/st/seat_log")
async def st_seat_log(seat: int) -> JSONResponse:
    """Everything this seat has seen and said, exactly as the model reads it each turn."""
    game = STATE.get("game")
    if game is None or not (0 <= seat < len(game.state.players)):
        return JSONResponse({"log": ""})
    return JSONResponse({"seat": seat, "log": game.seat_log(seat)})


# --------------------------------------------------------------------------
# Day-phase whispers + timed public discussion.
#
# Whispers: rounds of single messages (botc.run_whisper_round). Each round every seat
# may send one whisper to one or two players or nothing, and whatever it sends
# lands in those seats' logs at once. One click runs one private time; the Storyteller sets how
# many rounds it has (the day-flow bar's - / +), WHISPER_ROUNDS if the click doesn't say.
# Public discussion: botc.TownSquare decides whose turn it is, and any seat may pass.
#
# A model failure on one seat is surfaced and that seat skipped, never masked: one flaky model
# must not abort the whole table.
# --------------------------------------------------------------------------
# A single model call in a phase must return within this, or it's abandoned — the
# OpenRouter client has no timeout of its own, so one stalled provider call would
# otherwise freeze the whole phase forever.  Fast turns (picks/talks) get a tight
# ceiling.
_TALK_CALL_TIMEOUT = float(os.environ.get('BOTC_TALK_TIMEOUT', '90'))
# Grok 4.7 can't have its reasoning turned off or budgeted, and on a tangled seat it still ran
# 87s at "minimal" (2026-11-27 replay), so 90s cut off answers it was about to give.
_SLOW_ALIAS_TIMEOUT = {"Grok": 180.0}


def _turn_timeout(alias: str) -> float:
    return max(_TALK_CALL_TIMEOUT, _SLOW_ALIAS_TIMEOUT.get(alias, 0.0))



def _cancelled() -> bool:
    return bool(STATE.get("ai_cancel"))


class _WhisperSeats(botc.DayAgent):
    """The real day agent, with the seat lit up, a time limit, and failures shown not raised."""

    async def act(self, game: "botc.BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return await _ai_call(player_id, _AI_DAY.act(game, player_id, request),
                                  _turn_timeout(game.player(player_id).model_alias), what="talk")
        except Exception as exc:   # incl. timeout: this seat just doesn't whisper this round
            LOGGER.exception("whisper failed seat=%s", player_id)
            emit("ai_error", where="whisper", seat=player_id, message=f"{type(exc).__name__}: {exc}")
            return {}


def _emit_whisper(w: Dict[str, Any]) -> None:
    """Whispers among the same people share one thread in the Storyteller's viewer."""
    seats = sorted(w["participants"])
    emit("talk", thread=f"d{w['day']}t{w['turn']}-" + "-".join(map(str, seats)), day=w["day"], turn=w["turn"],
         round=w["round"], seats=seats, speaker=w["speaker_id"], speaker_name=w["speaker_name"], text=w["text"])


async def _light_wave(wave: List[int]) -> None:
    await _light_all(wave, "talk")


async def _run_private_phase(game: "botc.BotcGame", rounds: int, turn: int) -> None:
    day = game.state.day_number
    emit("phase_start", phase="private_talks", day=day, rounds=rounds)
    try:
        for n in range(1, rounds + 1):
            if _cancelled():
                break
            emit("whisper_round", day=day, turn=turn, round=n, rounds=rounds)
            await botc.run_whisper_round(game, _WhisperSeats(), round_no=n, rounds=rounds, turn=turn,
                                         on_whisper=_emit_whisper, on_wave=_light_wave, should_stop=_cancelled)
    except Exception as exc:  # defensive: never leave the board locked
        LOGGER.exception("whisper phase crashed")
        emit("error", message=f"whispers: {exc}")
    finally:
        emit("phase_done", phase="private_talks", day=day, cancelled=_cancelled())
        STATE["ai_busy"] = False


async def _run_dawn_words(game: "botc.BotcGame", seats: List[int]) -> None:
    """Dawn: each player found dead this morning delivers one public dying declaration.
    Runs before talks/discussion.  A ghost still has a voice in Blood on the Clocktower, so
    this is their last chance to steer the town on the record — accuse, reveal, defend, or lie."""
    emit("phase_start", phase="dawn", count=len(seats))
    try:
        for seat in seats:
            if _cancelled():
                break
            if not (0 <= seat < len(game.state.players)):
                continue
            try:
                alias, system, user = _AI_DAY.speak_prompt(game, seat, ask=(
                    "You were killed in the night and found dead at dawn. The town has gathered "
                    "and you have the floor for your final words. As a ghost you can no longer be "
                    "executed, but your voice still counts: accuse who you think killed you, reveal "
                    "your role and information, defend an ally, or sow doubt — whatever best serves "
                    "your side now. Talk like yourself at a real table — to people you have been "
                    "playing with all game — not like an assistant writing a summary. "
                    "1-3 sentences, plain text — no quotes, no JSON."))
                text = await _stream_text(seat, "speak", alias, system, user, activity="dawn",
                                          max_tokens=4000, temperature=0.7)
            except Exception as exc:   # one broken seat must not abort the dawn
                LOGGER.exception("dawn words failed seat=%s", seat)
                emit("ai_error", where="dawn", seat=seat, message=f"{type(exc).__name__}: {exc}")
                continue
            if text:
                game.append_public(seat, text, "speak")   # on the record; the line rendered via the stream
    except Exception as exc:
        LOGGER.exception("dawn phase crashed")
        emit("error", message=f"dawn: {exc}")
    finally:
        emit("phase_done", phase="dawn", cancelled=_cancelled())
        STATE["ai_busy"] = False


# --------------------------------------------------------------------------
# Public discussion — CLIENT-DRIVEN, one turn per request.
#
# This used to be a server-side `while` loop that ran up to 3x the living-player count in
# turns back to back.  It could only be cancelled between turns, so a Stop sat for the
# length of an in-flight model call and the only real escape was aborting the game.
#
# Now the client asks for ONE turn at a time.  That buys two things for free: the client
# can wait for the speaker's voice clip to finish playing before requesting the next turn
# (so the table talks in sequence, not over itself), and Pause is instant and total — it
# simply stops asking.  Turn-selection state lives here between requests.
# --------------------------------------------------------------------------
def _disc_fresh(game: "botc.BotcGame") -> Dict[str, Any]:
    return {"square": botc.TownSquare([p.player_id for p in game.state.players], game.rng), "turn": 0}


def _start_phase(coro) -> JSONResponse:
    """Guarded launch of a long-running AI phase: refuse if one's already running."""
    if STATE.get("ai_busy"):
        return JSONResponse({"error": "an AI phase is already running"}, status_code=409)
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    STATE["ai_busy"] = True
    STATE["ai_cancel"] = False
    STATE["ai_task"] = asyncio.create_task(coro)
    return JSONResponse({"ok": True})


@app.post("/st/ai/private_talks")
async def st_ai_private_talks(req: Request) -> JSONResponse:
    """Run one private time of ``rounds`` rounds of whispers (the Storyteller sets it per click;
    WHISPER_ROUNDS if not given). Turn numbers continue across clicks within a day, so each click
    is its own object in the log (Day 2 Turn 1, Turn 2, ...)."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    try:
        body = await req.json()
    except Exception:
        body = {}
    try:
        raw = (body or {}).get("rounds")
        rounds = botc.WHISPER_ROUNDS if raw is None else int(raw)   # not `or`: 0 must be refused, not read as the default
    except (TypeError, ValueError):
        return JSONResponse({"error": "rounds must be a whole number"}, status_code=400)
    if not 1 <= rounds <= 10:
        return JSONResponse({"error": "rounds must be 1..10"}, status_code=400)
    day = game.state.day_number
    prev = max([int(w.get("turn") or 0) for w in game.state.whisper_log
                if w.get("day") == day] or [0])
    resp = _start_phase(_run_private_phase(game, rounds, prev + 1))
    return resp


@app.post("/st/ai/discussion")
async def st_ai_discussion_legacy() -> JSONResponse:
    """GONE — the old fire-and-forget loop.  A stale browser tab must not be able to start
    an uninterruptible run against a live game; the client drives turns now."""
    return JSONResponse({"error": "replaced by /st/ai/discussion/start + /next"}, status_code=410)


@app.post("/st/ai/discussion/start")
async def st_ai_discussion_start() -> JSONResponse:
    """Open a discussion. Turn state is reset; the client then pulls turns with /next."""
    game = STATE.get("game")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    if STATE.get("ai_busy"):
        return JSONResponse({"error": "an AI phase is already running"}, status_code=409)
    d = _disc_fresh(game)
    STATE["disc"] = d
    emit("phase_start", phase="discussion")
    return JSONResponse({"ok": True})


@app.post("/st/ai/discussion/next")
async def st_ai_discussion_next(req: Request) -> JSONResponse:
    """Run EXACTLY ONE discussion turn: the next seat speaks or passes.

    ``{"seat": N}`` in the body is a STORYTELLER OVERRIDE: that seat gets the floor, and it counts
    as its turn this round. Returns ``done`` when the discussion is over. One request = one turn,
    so the caller controls pacing: it can wait for the voice clip to finish before asking again."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    game = STATE.get("game")
    d = STATE.get("disc")
    if game is None:
        return JSONResponse({"error": "no editable game — call /st/new first"}, status_code=400)
    if not d:
        return JSONResponse({"error": "no discussion open — call /st/ai/discussion/start"}, status_code=409)
    if game.state.pending_shot:
        return JSONResponse({"error": "rule on the Slayer shot first"}, status_code=409)
    if not game.living_ids():
        return JSONResponse({"ok": True, "done": True, "reason": "no living players"})

    square = d["square"]
    speakers = [p.player_id for p in game.state.players]   # the dead talk too (ghosts)
    seat = None
    try:
        override = body.get("seat")
        if override is not None and int(override) in speakers:
            seat = int(override)
            square.give_floor(seat)
    except Exception:
        seat = None
    if seat is None:
        seat = square.next_seat()
    if seat is None:
        return JSONResponse({"ok": True, "done": True, "reason": "everyone has had their turns"})

    turn = {"seat": seat, "round": square.round_no, "rounds": square.rounds}
    d["turn"] += 1
    try:
        alias, system, user = _AI_DAY.speak_prompt(game, seat, progress=(square.round_no, square.rounds))
        text = await _stream_text(seat, "speak", alias, system, user, max_tokens=4000, temperature=0.6, may_pass=True)
    except Exception as exc:
        LOGGER.exception("discussion speak failed seat=%s", seat)
        emit("ai_error", where="discussion", seat=seat, message=f"{type(exc).__name__}: {exc}")
        return JSONResponse({"ok": True, "done": False, "text": "", "error": str(exc), "turn": d["turn"], **turn})

    shot = False
    if text:
        game.append_public(seat, text, "speak")   # game state; the line rendered via the stream
        square.heard(seat, text, {p.player_id: p.name for p in game.state.players if p.alive})
        shot = _hear_shot(game, seat, text)
    return JSONResponse({"ok": True, "done": False, "text": text, "passed": not text, "turn": d["turn"],
                         "shot": shot, **turn})


@app.post("/st/ai/discussion/end")
async def st_ai_discussion_end() -> JSONResponse:
    """Close the discussion (the ST stopped it, or /next reported done)."""
    open_ = STATE.get("disc") is not None
    STATE["disc"] = None
    if open_:
        emit("phase_done", phase="discussion", cancelled=False)
    return JSONResponse({"ok": True, "closed": open_})


@app.post("/st/ai/stop")
async def st_ai_stop() -> JSONResponse:
    """Stop the running phase NOW.

    Setting the cancel flag alone only takes effect at the top of the next loop turn, so a
    stop could sit for the length of an in-flight model call and feel like nothing happened
    (the reason public discussion was unstoppable).  Cancelling the task interrupts the
    awaited call itself, so the phase ends immediately; each phase's ``finally`` still runs
    and clears ai_busy, and the game state is untouched — only the loop stops."""
    STATE["ai_cancel"] = True
    was_busy = bool(STATE.get("ai_busy"))
    task = STATE.get("ai_task")
    cancelled = False
    if task is not None and not task.done():
        task.cancel()
        cancelled = True
    STATE["ai_busy"] = False
    return JSONResponse({"ok": True, "busy": was_busy, "cancelled": cancelled})


@app.post("/st/abort")
async def st_abort() -> JSONResponse:
    """Discard the current game entirely — no reveal, no winner — back to a clean slate.
    Stops any running AI phase and wipes the server's game + history + chats, so a reload
    starts fresh (unlike End Game, which reveals the Grimoire and records a winner)."""
    STATE["ai_cancel"] = True
    STATE["ai_busy"] = False
    _archive("aborted")   # wiped from the table, but still kept in games/
    STATE["game"] = None
    STATE["started_at"] = None
    STATE["chats"] = {}
    STATE["disc"] = None
    STATE["events"] = []
    STATE["summary"] = None
    STATE["grimoire"] = None
    _clear_persist()   # a deliberately-wiped game must not come back on the next restart
    # Tell any live client to wipe too (sent directly, not persisted — history is cleared).
    for ws in list(STATE["clients"]):
        try:
            asyncio.create_task(_safe_send(ws, {"seq": -1, "kind": "aborted"}))
        except RuntimeError:
            pass
    return JSONResponse({"ok": True})


def _backlog_message() -> Dict[str, Any]:
    """What a page gets when its socket (re)connects: the whole history, so a reloaded or late
    page sees the whole game. It ends on a fresh snapshot of the grimoire, so the page lands on
    the board as it is now even when the history predates a field (an older save's st_state
    events carry no block). ``game`` names the deal the history belongs to: a page that is
    reconnecting to the same game runs only the events it missed instead of all of them again."""
    events = STATE["events"]
    game = STATE.get("game")
    if game is not None and not STATE["running"] and events:
        events = events + [{"seq": -1, "kind": "st_state", **_st_snapshot(game)}]
    return {"seq": -1, "kind": "backlog", "game": STATE.get("started_at"), "events": events}


@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await websocket.accept()
    STATE["clients"].add(websocket)
    await websocket.send_json(_backlog_message())
    try:
        while True:
            await websocket.receive_text()  # ignore inbound; keep the socket open
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        STATE["clients"].discard(websocket)


# OpenRouter provider prefix -> file in app/logos. An unknown provider gets no logo, and the
# client falls back to a text badge rather than showing the wrong company's mark.
_PROVIDER_LOGO = {"meta": "llama", "qwen": "qwen", "google": "gemini", "openai": "gpt",
                  "anthropic": "claude", "deepseek": "deepseek", "moonshotai": "kimi",
                  "z-ai": "glm", "x-ai": "grok"}


def _rainbow_logo() -> str:
    return _PROVIDER_LOGO.get(model_registry.RAINBOW_MODEL.split("/", 1)[0].lstrip("~"), "")


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    try:
        city_v = str(int((_ASSETS / "city3d.worker.js").stat().st_mtime))
    except OSError:
        city_v = "0"
    return HTMLResponse(_INDEX_HTML.replace("__RAINBOW_LOGO__", _rainbow_logo())
                        .replace("__ROSTER_ALIAS__", json.dumps(ROSTER_ALIAS))
                        .replace("__CITY_V__", city_v))


# --------------------------------------------------------------------------
# Inline spectator UI (self-contained — no shared static assets).
# --------------------------------------------------------------------------
_INDEX_HTML = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Blood on the Clocktower</title>
<style>
  :root{ color-scheme: dark;
    --serif:"Iowan Old Style","Palatino Linotype","Book Antiqua",Georgia,"Times New Roman",serif;
    --sans:system-ui,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    --edge:#5a2129; --ink:#f0e4cd; --ink-dim:#c9b48c; --faint:#9a7d68;
    --gold:#d7b269; --gold-dim:#b08a4a; --blood:#8f2d1e; --blood-lt:#c14631;
    --parch:#efe3c6; --parch2:#d8c39a;
    --tf:#4f7fc9; --out:#33b6a6; --min:#e2761d; --dem:#d23a2a; }
  *{ box-sizing:border-box; }
  html,body{ height:100%; }
  body{ margin:0; font:14px/1.5 var(--sans); color:var(--ink); overflow:hidden;
    background:radial-gradient(circle at 50% 45%, #5c1015 0%, #380a0e 55%, #1c0407 100%); }
  /* Night veil: a dark-grey wash that fades in over the day's ember-red when the ST switches to
     night. It's a separate layer, not a swap of the body gradient, because CSS can't transition
     between two gradients — an opacity fade on an overlay can. z-index:-1 keeps it behind all of
     `main` (z 5) and the header, sitting directly on the red canvas. */
  body::before{ content:""; position:fixed; inset:0; z-index:-1; pointer-events:none; opacity:0;
    background:radial-gradient(circle at 50% 45%, #3b3d44 0%, #26272c 55%, #131417 100%);
    transition:opacity .9s ease; }
  body.night::before{ opacity:1; }
  /* ---- 3D city backdrop canvas: full-viewport, pinned in the FAR background (z -1, behind the
     board and the translucent side panels), never intercepting the mouse, and faded in only once
     the first frame has actually rendered. These rules are load-bearing: without them the canvas
     is an unstyled in-flow element that paints OVER the page and shoves the whole UI below the
     fold (which is exactly what happened when they were once deleted alongside neighbouring CSS). */
  #city{ position:fixed; inset:0; width:100%; height:100%; z-index:-1; pointer-events:none;
    opacity:0; transition:opacity 1.4s ease; }
  #city.on{ opacity:.8; }
  /* Edge vignette — a CONSTANT frame. It used to deepen with "dread" (a 0..1 signal built from
     deaths + day count) which quietly re-graded the whole UI as a game went on; that feature is
     gone, so this is simply a fixed edge darkening. Kept as (--dread, 0..1, formerly set by
     updateAtmosphere from deaths + day count) the darkness at the edges deepens and closes inward. */
  body::after{ content:""; position:fixed; inset:0; pointer-events:none; z-index:40;
    box-shadow:inset 0 0 160px 0 rgba(12,0,2,.28);
    transition:box-shadow 1.2s ease; }
  /* While the walls are ablaze the edge vignette sits ON TOP of the fire (z 40) and muddies it — so
     fade it right down for the endgame. */
  body.burning::after{ box-shadow:inset 0 0 160px 0 rgba(18,0,2,.05); }
  /* Top bar killed: no background bar — just the Resume + settings controls
     floating in the top-right corner over the backdrop. */
  header{ position:fixed; top:0; right:0; z-index:50; padding:8px 12px; display:flex; gap:10px; align-items:center;
    background:none; border:none; box-shadow:none; }
  header h1, header .ccc, header .status{ display:none !important; }
  h1{ font:600 18px/1 var(--serif); margin:0; color:var(--gold); letter-spacing:.6px; text-shadow:0 1px 0 #000, 0 0 20px rgba(215,178,105,.3); }
  h1 .mark{ margin-right:5px; }
  .keys{ display:flex; gap:14px; color:#c58f7a; font-size:12px; } .keys b{ color:var(--gold); font-weight:600; }
  header .status{ margin-left:auto; color:var(--ink-dim); font-style:italic; } header .status:empty{ display:none; }
  .ccc{ margin-left:auto; } .ccc img{ height:26px; opacity:.85; } .ccc:hover img{ opacity:1; }
  /* The board (#square) fills the whole area so the clocktower always centres on
     the VIEWPORT; the side panels are fixed OVERLAYS that slide off without
     moving it, so collapsing a panel never shifts the camera. */
  main{ position:relative; z-index:5; height:100vh; }
  /* (#square is positioned to fill main further down, near the board styles.) */
  /* Bare backdrop mode (H key): hide ALL 2D UI so only the #city 3D canvas is
     visible, full-opacity, on black — for inspecting the backdrop on its own. */
  body.bare3d > :not(#city){ display:none !important; }
  body.bare3d{ background:#000 !important; }
  body.bare3d #city{ opacity:1 !important; }
  #logcol{ position:fixed; left:0; top:0; bottom:0; width:296px; z-index:12; display:flex; flex-direction:column; min-height:0; }
  #ref{ position:fixed; right:0; top:0; bottom:0; width:262px; z-index:12; display:flex; flex-direction:column; min-height:0; }
  #stpub{ display:flex; gap:6px; padding:8px 10px; border-top:1px solid var(--edge); border-right:1px solid var(--edge); background:linear-gradient(#20080b,#170508); }
  #stpub textarea{ flex:1; resize:none; background:#1a0609; color:var(--ink); border:1px solid var(--edge); border-radius:8px; padding:7px 9px; font:13px var(--sans); max-height:132px; overflow-y:auto; }
  #stpub textarea:focus{ outline:none; border-color:var(--gold-dim); }

  #ref{ border-left:1px solid var(--edge); display:flex; flex-direction:row; min-height:0; background:linear-gradient(rgba(24,6,9,.88),rgba(16,4,6,.94)); }   /* no backdrop blur: over the moving 3D/fire/rain it re-blurred the whole panel every frame, for a 2px blur under 85% opacity */
  /* Vertical tab rail on the LEFT edge of the panel — kept clear of the top-right Resume/gear buttons.
     Text is rotated so the rail stays narrow and the reference body keeps its reading width. */
  .tabs{ display:flex; flex-direction:column; flex:0 0 auto; border-right:1px solid var(--edge); padding-top:46px; }
  .tab{ flex:0 0 auto; padding:12px 6px; text-align:center; cursor:pointer; color:var(--faint); background:transparent; border:none; border-bottom:1px solid #3a121a; font:12px var(--serif); letter-spacing:.6px; writing-mode:vertical-rl; transform:rotate(180deg); }
  .tab:hover{ color:var(--ink-dim); } .tab.active{ color:var(--gold); background:rgba(74,20,26,.5); box-shadow:inset 2px 0 0 var(--gold-dim); }
  #ref .body{ overflow-y:auto; padding:12px 12px 20px; flex:1; }
  .teamhdr{ margin:14px 0 5px; color:var(--gold); font:600 11px/1 var(--sans); text-transform:uppercase; letter-spacing:2px; border-bottom:1px solid #3a121a; padding-bottom:4px; } .teamhdr:first-child{ margin-top:0; }
  .role{ margin-bottom:10px; } .role .rn{ font:600 14px var(--serif); } .role .ra{ color:var(--ink-dim); font-size:12.5px; }
  .ric{ width:24px; height:24px; object-fit:contain; vertical-align:middle; margin-right:7px; }
  .nrow{ margin-bottom:7px; padding:2px 0 2px 10px; border-left:2px solid #4a141c; } .nrow .nn{ color:var(--ink); font:600 13px var(--serif); } .nrow.meta .nn{ color:#c9a2e0; } .nrow .nc{ color:var(--faint); font-size:12px; }
  .nrow .nic{ width:18px; height:18px; object-fit:contain; vertical-align:middle; margin-right:6px; }
  .nrow.off{ opacity:.34; filter:grayscale(1); border-left-color:#2c1013; } .nrow.off .nn{ text-decoration:line-through; text-decoration-color:rgba(154,125,104,.6); }
  /* Who to wake: the seat(s) holding each character, right on its row. A row whose every holder
     is dead dims (no strike-through: the character IS in play, there's just nobody to wake). */
  .nrow .nwho{ color:var(--gold); font:12px var(--sans); margin-left:4px; } .nrow .nwho .gone{ color:var(--faint); }
  .nrow.dead{ opacity:.45; border-left-color:#2c1013; } .nrow.dead .nn{ color:var(--faint); }

  #square{ position:absolute; inset:0; overflow:hidden; z-index:1; }   /* fills main → board centres on the viewport */
  /* ---- Ambient background: it's a clocktower, so the dial turns. Everything here is decorative,
     pointer-events:none, and pinned behind the seats. All of it is very slow on purpose — it should
     register as atmosphere, not as something demanding attention. ---- */
  /* Breathing hearth-light behind the circle. */
  #square::before{ content:""; position:absolute; inset:-10%; z-index:0; pointer-events:none;
    background:radial-gradient(circle at 50% 50%, rgba(255,124,60,.11), rgba(140,26,14,.06) 42%, transparent 68%);
    animation:boardBreathe 13s ease-in-out infinite; transition:filter .9s ease; }
  /* At night the warm hearth-glow is desaturated and cooled so it doesn't bloom orange over the grey.
     On filter, not opacity, so it composes with boardBreathe (which animates opacity) instead of
     fighting it. */
  body.night #square::before{ filter:grayscale(.85) brightness(.6); }
  @keyframes boardBreathe{ 0%,100%{ opacity:.5; transform:scale(1); } 50%{ opacity:1; transform:scale(1.05); } }
  /* The dial's gear train. Each wheel turns about its OWN centre (transform-origin is written per
     gear by buildDial), and its period is ratioed to the main wheel so the mesh never drifts. */
  @keyframes dialSpin{ to{ transform:rotate(360deg); } }
  /* The satellites turn the other way, and they get their OWN negative keyframe rather than
     animation-direction:reverse. Reversing an animation reverses its timing function with it, so
     steps(n, jump-end) silently became jump-start: the reversed wheels jumped at the START of each
     step and then held the NEXT value for the whole second, leaving them 0.1 of a tooth ahead of the
     main wheel the entire time. Harmless while they glided (linear reversed is still linear); a
     visible mesh error the moment they began to tick. Same rotation, same timing on every wheel. */
  @keyframes dialSpinRev{ to{ transform:rotate(-360deg); } }
  /* The wheels glide — a smooth continuous turn (linear timing), not the per-second tick they used
     to do. syncGears still nudges each one onto its wall-clock phase every second, but on a linear
     animation that lands within a frame of where it already is, so it stays smooth. */
  #mandala .gear{ fill:none; stroke:#c79a52; stroke-opacity:1; stroke-width:2; transform-box:view-box;
    animation-name:dialSpin; animation-iteration-count:infinite; }
  /* Embers drifting up off the board. Sized/placed/timed per-ember from JS. */
  #embers{ position:absolute; inset:0; overflow:hidden; pointer-events:none; z-index:0; transition:opacity .9s ease; }
  /* The warm sparks are a daytime hearth thing — gone at night, when the sky is grey and starlit. */
  body.night #embers{ opacity:0; }
  #embers i{ position:absolute; bottom:-14px; border-radius:50%;
    background:radial-gradient(circle, rgba(255,196,130,.95), rgba(214,92,38,.4) 55%, transparent 72%);
    animation-name:emberRise; animation-timing-function:linear; animation-iteration-count:infinite; }
  @keyframes emberRise{
    0%{ transform:translate(0,0) scale(.5); opacity:0; }
    12%{ opacity:.8; }
    82%{ opacity:.4; }
    100%{ transform:translate(var(--dx,0px), -96vh) scale(1.05); opacity:0; } }
  @media (prefers-reduced-motion:reduce){
    #square::before,#mandala .gear{ animation:none; }
    #embers{ display:none; } }
  #mandala{ position:absolute; top:50%; left:50%; transform:translate(-50%,-50%); pointer-events:none; opacity:1;
    filter:drop-shadow(0 0 4px rgba(226,188,120,.5)) drop-shadow(0 0 12px rgba(226,188,120,.28)); }
  /* ---- Endgame fire. The four corners of the grim catch and the flames encroach inward as the game
     closes in: corners begin to smoulder at final 5, fully ablaze by final 3. --fire (0..1, from the
     alive count in updateFire) drives glow opacity and flame REACH — how far each flame licks inward
     — while the flame/spark COUNT is re-seeded per level. Behind the tokens (z 1 < token z 2). ---- */
  /* Endgame fire is a CANVAS particle system (see updateFire/fireStep). Real HTML fire needs additive
     blending — overlapping translucent particles ADD their light, which is what produces the glowing
     white core fading through orange to red. DOM shapes can't do that; canvas 'lighter' compositing
     can. Behind the tokens (z 1 < token z 2), covering the whole grim. */
  #firecanvas{ position:absolute; inset:0; z-index:1; pointer-events:none; }
  @media (prefers-reduced-motion:reduce){ #firecanvas{ display:none; } }
  /* Fire/smoke/embers OFF: the F key sets body.nofire (see the key handler). */
  body.nofire #embers{ display:none; }
  /* Rain — a canvas of falling streaks over the board, on late deadly nights
     (rain is dormant now that dread is gone). Behind the tokens (z 1) so it reads
     as atmosphere without obscuring the seats. */
  #raincanvas{ position:absolute; inset:0; z-index:1; pointer-events:none; opacity:0; transition:opacity 1.2s ease; }
  #raincanvas.on{ opacity:1; }
  @media (prefers-reduced-motion:reduce){ #raincanvas{ display:none; } }
  /* Lightning — a full-board flash bloom, opacity driven by JS (lightningFlash).
     Above the tokens/hands so the whole scene lights up for an instant. */
  #lightning{ position:absolute; inset:0; z-index:8; pointer-events:none; opacity:0;
    background:radial-gradient(120% 90% at 50% 0%, rgba(226,236,255,.95), rgba(180,200,245,.5) 40%, rgba(120,150,220,.12) 70%, transparent 90%); }
  @media (prefers-reduced-motion:reduce){ #lightning{ display:none; } }
  #circle{ position:absolute; inset:0; }
  /* Hour ticks — the clock's face symbols. Drawn in px by layoutCircle at the
     live token ring, in their own SVG at z-index 1 so they sit IN FRONT of the
     gear train (#mandala, z auto) but behind the player tokens (z 2). */
  #ticks{ position:absolute; inset:0; width:100%; height:100%; pointer-events:none; z-index:1; }
  #ticks .tick{ fill:#2a1c0c; }
  #ticks .tick.maj{ fill:#1c1206; }
  /* Clock hands. Always present: off duty they're a faint working clock showing the real time
     (short hour hand, full-length minute hand). During a nomination they go opaque, stretch to full
     reach and swing onto the nominator/nominee, then fall back to telling the time afterwards.
     Each hand is one persistent <path> whose rotation animates via a CSS transition —
     transform-box/origin make the CSS transform behave exactly like the SVG attribute.
     z-index 7 lifts them above the tokens (2, or 6 mid-animation) so they pass in front. */
  #hands{ position:absolute; inset:0; width:100%; height:100%; pointer-events:none; z-index:7; }
  #hands .hand{ transform-box:view-box; transform-origin:0 0; fill-rule:evenodd; vector-effect:non-scaling-stroke;
    transition:transform .5s cubic-bezier(.34,.09,.2,1), opacity .45s ease; }
  /* Metal, not neon: fill comes from a linear gradient (dark edge → specular band → dark edge) that
     rotates with the hand, reading as a machined bevel. No coloured glow — just a real cast shadow,
     which also separates the hands from the tokens now that they pass in front of them. */
  #hands .hand, #hands .hand-pivot{ filter:drop-shadow(0 2px 2.5px rgba(0,0,0,.6)); }
  /* On duty the hour and minute hands are one pair pointing at one nomination, so they share a
     colour — copper. They're told apart by length, not hue. */
  #hands .hand-nominator, #hands .hand-nominee{ fill:url(#mCopper); stroke:#4a2409; stroke-width:.9; }
  #hands .hand-pivot{ fill:url(#mPivot); stroke:#3d2a13; stroke-width:1.4; transition:opacity .25s ease; }
  /* Off duty they aren't the nominator and nominee any more — they're just the dial's own hands.
     So they drop their metal for the gears' flat gold, shed the cast shadow, and ghost back.
     MUST come after the metal rules above: same specificity, so source order decides. */
  #hands.idle .hand, #hands.idle .hand-pivot{ fill:#c79a52; stroke:#c79a52;
    filter:drop-shadow(0 0 4px rgba(226,188,120,.65)) drop-shadow(0 0 10px rgba(226,188,120,.35)); }
  #hands.idle .hand{ opacity:1; }
  #hands.idle .hand-pivot{ opacity:1; }
  /* The seconds needle keeps its own identity: yellow whatever the others are doing. Declared after
     the idle rules so it stays yellow when they go gold. It inherits the .5s glide, because on duty
     it travels to the nominee alongside the minute hand and must move WITH it, not snap. */
  #hands .hand-second{ fill:url(#mYellow); stroke:#4a3c05; stroke-width:.7; opacity:.85;
    filter:drop-shadow(0 1px 2px rgba(0,0,0,.55)); }
  /* Idle: a quick eased TICK once per second, not a continuous sweep. The 1s-linear sweep this
     replaces meant the SVG clock was mid-transition 100% of the time — measured at ~14% CPU all
     by itself (SVG transforms repaint on the main thread at 60fps). A .18s hop costs ~1/5 of
     that and the page sits genuinely idle between beats. (Want the sweep back? transform 1s
     linear — and the watts that come with it.) */
  #hands.idle .hand-second{ fill:#c79a52; stroke:none; opacity:1;
    filter:drop-shadow(0 0 4px rgba(226,188,120,.65)) drop-shadow(0 0 10px rgba(226,188,120,.35));
    transition:transform .18s cubic-bezier(.35,1.3,.5,1), opacity .45s ease; }
  /* Vote sweep: the seconds needle hops seat to seat — an eased hop over --step, then a hold on the
     token. Last, so it beats everything above while it's counting. */
  #hands .hand.sweeping{ transition:transform var(--step,330ms) cubic-bezier(.42,.02,.28,1), opacity .45s ease; }
  #hands .hand.off, #hands .hand-pivot.off{ opacity:0; }   /* after .idle, so no-seats still wins */
  /* Each seat is a zero-size anchor on the ring; avatar (square/logo) sits on it,
     the role token is hung inward toward the centre, the label pushed outward.
     The token/label/chips get inline transforms (radial offsets) from the JS. */
  .seat{ position:absolute; }
  .avatar{ position:absolute; top:0; left:0; transform:translate(-50%,-50%); width:calc(96px*var(--sc,1)); height:calc(96px*var(--sc,1)); border-radius:calc(12px*var(--sc,1));
    background:#0f0305; box-shadow:0 4px 16px rgba(0,0,0,.75); overflow:hidden; cursor:pointer; transition:box-shadow .12s; }
  .seat .avatar:hover{ box-shadow:0 0 0 3px var(--gold), 0 6px 20px rgba(0,0,0,.8); }
  /* Per-seat activity. WAITING = a model call is in flight for this seat (its turn, a vote,
     or a grimoire update) — a ring sweeps around the icon. SPEAKING = its voice clip is
     playing right now — a warm pulse. Both are drawn on ::after/::before so they never
     disturb the avatar's own layout or the token beneath it. */
  /* WAITING = a cool blue bloom. The old spinner was drawn inside .avatar, which is
     overflow:hidden — the ring got cropped to the rounded tile and rendered as broken arcs.
     Same halo mechanism as speaking, hung off the seat, just cold instead of warm and
     breathing slower: thinking is patient, talking is live. */
  .seat.waiting::before{ content:''; position:absolute; top:0; left:0;
    width:calc(200px*var(--sc,1)); height:calc(200px*var(--sc,1)); border-radius:50%;
    background:radial-gradient(circle, rgba(var(--wc),.85) 0%, rgba(var(--wc),.45) 45%, rgba(var(--wc),0) 72%);
    transform:translate(-50%,-50%); animation:seatwait 2.1s ease-in-out infinite; pointer-events:none; }
  .seat.waiting .avatar{ filter:brightness(1.22) saturate(1.1);
    box-shadow:0 0 0 2px rgba(var(--wc),.9), 0 0 22px 7px rgba(var(--wc),.7), 0 6px 20px rgba(0,0,0,.8); }
  /* The bloom's colour says WHAT the seat is thinking about. None of them is warm: warm red
     is reserved for SPEAKING (the voice is playing). Hover a seat for the words. */
  /* Hues 50/120/180/235 deg (~60 deg apart), memory achromatic; speaking's red sits near 8. */
  .seat.waiting{ --wc:92,105,255; }                          /* speak: what to say (blue, 235) */
  .seat.waiting[data-what="talk"]{ --wc:62,234,62; }         /* writing a whisper (green, 120) */
  .seat.waiting[data-what="vote"]{ --wc:255,219,41; }        /* deciding a vote (gold, 50) */
  @keyframes seatwait{
    0%,100%{ transform:translate(-50%,-50%) scale(.88); opacity:.55; }
    50%    { transform:translate(-50%,-50%) scale(1.08); opacity:1; } }
  /* SPEAKING = bloom, not a ring. Hover is a thin crisp gold outline, so a second gold ring
     read as "hovered" at a glance. This instead blows the icon itself out with light and
     spills a soft halo past its edges — the 2D echo of the backdrop's bloom pass. Scoped to
     `.seat .avatar.speaking` so it outranks the hover rule while a seat is talking. */
  .seat .avatar.speaking{
    filter:brightness(1.45) saturate(1.25);
    box-shadow:0 0 0 3px rgba(255,130,105,.95),
               0 0 18px 6px rgba(255,75,50,.85),
               0 0 44px 16px rgba(235,45,30,.6),
               0 0 92px 34px rgba(215,35,25,.35),
               0 6px 20px rgba(0,0,0,.8); }
  /* The spill hangs off the SEAT, not the avatar: .avatar is overflow:hidden (it crops the
     logo), which would clip any halo drawn inside it. As the seat's first child it paints
     under the avatar and token, and it animates opacity/transform only — compositor work,
     so the breathing never touches the main thread the 2D board needs. */
  .seat.speaking::before{ content:''; position:absolute; top:0; left:0;
    width:calc(230px*var(--sc,1)); height:calc(230px*var(--sc,1)); border-radius:50%;
    background:radial-gradient(circle, rgba(255,80,55,.85) 0%, rgba(235,50,32,.45) 45%, rgba(215,35,25,0) 72%);
    transform:translate(-50%,-50%); animation:seatbloom 1.3s ease-in-out infinite; pointer-events:none; }
  @keyframes seatbloom{
    0%,100%{ transform:translate(-50%,-50%) scale(.9); opacity:.7; }
    50%    { transform:translate(-50%,-50%) scale(1.16); opacity:1; } }
  @media (prefers-reduced-motion: reduce){
    .seat.waiting::before{ animation:none; opacity:.6; transform:translate(-50%,-50%) scale(1); }
    .seat.speaking::before{ animation:none; opacity:.85; transform:translate(-50%,-50%) scale(1); }
  }
  .avatar .logo{ position:absolute; top:14%; left:14%; width:72%; height:72%; object-fit:contain; }
  .avatar .alt{ display:flex; width:100%; height:100%; align-items:center; justify-content:center; color:var(--gold); font:600 16px var(--serif); letter-spacing:.5px; }
  #square:not(.dealt) .seat[data-empty]{ cursor:pointer; } #square:not(.dealt) .seat[data-empty]:hover .avatar{ box-shadow:0 0 0 3px var(--gold), 0 4px 16px rgba(0,0,0,.75); }
  .token{ position:absolute; top:0; left:0; z-index:2; width:calc(74px*var(--sc,1)); height:calc(74px*var(--sc,1)); border-radius:50%; display:flex; align-items:center; justify-content:center;
    background:radial-gradient(circle at 44% 36%, var(--parch), var(--parch2) 74%, #b89b6a); border:3px solid #7a5a3a;
    box-shadow:0 4px 14px rgba(0,0,0,.7), inset 0 1px 2px rgba(255,255,255,.35); overflow:hidden; cursor:default;
    transform:perspective(560px) rotateX(0deg); transition:transform .16s ease; }
  .token .ic{ width:95%; height:95%; object-fit:contain; transform:scale(1.08); }  /* character art (was 1.2, shrunk 10%) */
  /* Wrapper for the character face (art + curved name). On a deal this is what spins in; the
     token base underneath stays still. Static (no transform) for every other state. */
  .token .tface{ position:absolute; inset:0; z-index:2; display:flex; align-items:center; justify-content:center; }
  /* Dealt grimoire: token is a split control — top half kill/revive, bottom half reminders. */
  #square.dealt .token:not(.empty){ cursor:pointer; }
  /* Mousing over a half tilts the token slightly toward the cursor. */
  #square.dealt:not(.reveal) .token.hov-top{ transform:perspective(560px) rotateX(-13deg); }
  #square.dealt:not(.reveal) .token.hov-bot{ transform:perspective(560px) rotateX(13deg); }
  /* A dead player's token: dark-grey background (a layer over the parchment, under the art). */
  .token .dead-veil{ position:absolute; inset:0; z-index:1; pointer-events:none; background:radial-gradient(circle at 44% 36%, #4b4b53, #2b2b31 78%, #17171c); }
  /* The ghost vote, while it's unspent: a small raised hand at the top of the dead token. */
  .token .ghostvote{ position:absolute; z-index:4; pointer-events:none; left:50%; top:5%; width:calc(19px*var(--sc,1)); height:calc(19px*var(--sc,1)); translate:-50% 0;
    fill:none; stroke:#fff; stroke-width:2.5; stroke-linecap:round; stroke-linejoin:round; filter:drop-shadow(0 1px 2px rgba(0,0,0,.8)); }
  .token .ghostvote .palm{ fill:#fff; stroke:none; }
  .token .ic{ position:relative; z-index:2; }
  .token.empty{ background:radial-gradient(circle at 44% 36%, #efe3c6, #b49b6a); border-color:#8a6a4a; border-style:dashed; }
  .token.facedown{ background:radial-gradient(circle at 44% 36%, #d9c8a6, #a98f66 76%); border-color:#6a5030; } .token.facedown .back{ color:#6a4a2a; font-size:26px; }
  body.reveal .token{ cursor:pointer; } body.reveal .token:hover{ box-shadow:0 0 0 3px var(--gold), 0 5px 20px rgba(215,178,105,.5); }
  /* Token 3D animations. Positioning is on the `translate` property, leaving `transform` for these. */
  /* Deal: the whole token flips — spinning several times on the Y-axis — while staying fully opaque
     (the parchment is visible the entire time, never invisible), and the CHARACTER (art + name + border)
     fades/reveals into existence as it spins. */
  @keyframes tokDeal{ 0%{ transform:perspective(560px) rotateY(1080deg); } 100%{ transform:perspective(560px) rotateY(0deg); } }
  /* The character doesn't fade in — it pops into being at the last moment the spinning token is
     perpendicular to the screen, so the appearance is hidden inside the edge-on sliver.
     That moment is 55.1%, NOT some round number: tokDeal eases 1080deg->0deg with
     cubic-bezier(.2,.6,.3,1), so time is not proportional to angle. Solving the bezier puts the
     final 90deg crossing at 55.1% (token then 0.1% of its width; <=6.2% even a frame either side).
     Art and border swap together there, exactly as they do at the flips' edge-on point. */
  @keyframes faceIn{ 0%,55%{ opacity:0; } 55.2%,100%{ opacity:1; } }
  @keyframes dealBorder{ 0%,55%{ border-color:#7a5a3a; } 55.2%,100%{ border-color:var(--nb); } }
  /* One clean revolution: 0→360°. Continuous (no turnaround to stall), and 360° rests upright.
     Eased (not linear) so it winds up, whips through, and settles — constant speed reads mechanical.
     The cost: easing moves the edge-on crossings off 25%/75%. Solving cubic-bezier(.42,0,.58,1)
     puts the 270° crossing at 65.38%, which is where the content swaps (see swapIn/borderFlip).
     It cannot sit at 50%: at 50% the token is at 180°, facing you at full width. */
  @keyframes tokKill{ 0%{ transform:perspective(560px) rotateX(0deg); } 100%{ transform:perspective(560px) rotateX(360deg); } }
  @keyframes tokChange{ 0%{ transform:perspective(560px) rotateX(0deg); } 100%{ transform:perspective(560px) rotateX(-360deg); } }
  /* Art, background, border and text all hard-swap together at 65.4% — the 270° edge-on crossing
     under the flip's ease-in-out, so the token has ~zero width exactly then. NOT a round number:
     easing means time isn't proportional to angle, so this is solved from the bezier, and it must
     move if FLIP's timing function changes. */
  @keyframes swapIn{ 0%,65.2%{ opacity:0; } 65.6%,100%{ opacity:1; } }
  @keyframes swapOut{ 0%,65.2%{ opacity:1; } 65.6%,100%{ opacity:0; } }
  @keyframes borderFlip{ 0%,65.2%{ border-color:var(--ob); } 65.6%,100%{ border-color:var(--nb); } }
  @keyframes textFlip{ 0%,65.2%{ fill:var(--ot); } 65.6%,100%{ fill:var(--nt); } }
  .token.anim-deal{ animation:tokDeal 2.4s cubic-bezier(.2,.6,.3,1) var(--dd,0ms) backwards, dealBorder 2.4s linear var(--dd,0ms) backwards; z-index:6; }
  .token.anim-deal .tface{ animation:faceIn 2.4s ease var(--dd,0ms) backwards; }
  #square .token.anim-kill,#square .token.anim-revive{ animation:tokKill .9s ease-in-out; z-index:6; }
  #square .token.anim-change{ animation:tokChange .9s ease-in-out, borderFlip .9s linear; z-index:6; }
  /* Summoning a reminder: the owning character's own token turns over, and the reminder comes out of
     it. The same flip as a character change, but WITHOUT borderFlip — that reads --ob/--nb, which
     aren't set here, and nothing about this token is actually changing. It just flips. */
  #square .token.anim-summon{ animation:tokChange .9s ease-in-out; z-index:6; }
  /* Shedding the block: a plain flip whose only job is to carry the skull off (see .blockmark.leaving)
     when the marked player dies or night falls. Same bare flip as a summon — nothing else changes. */
  #square .token.anim-blockout{ animation:tokChange .9s ease-in-out; z-index:6; }
  /* Marking a player: the token flips and the skull swaps in on it (or, on the previously-marked
     token, swaps out) — the same bare flip, driven directly by Mark even when no vote was run. */
  #square .token.anim-mark{ animation:tokChange .9s ease-in-out; z-index:6; }
  #square .token.anim-kill .curve text,#square .token.anim-revive .curve text{ animation:textFlip .9s linear; }
  /* Voting faces. On Run every token turns over to its blank side: same parchment, same alignment
     border, same dead-grey if they're dead — just no role on it. Nothing is painted over the top;
     the role itself is swapped away at the flip's edge-on instant, so the token is only ever seen
     with its role or without it, never caught losing it.
     var(--dd) carries the per-token stagger, same plumbing the deal spin uses. `both` matters:
     backwards holds the un-flipped state through the delay, forwards keeps the face after. */
  #square .token.anim-face,#square .token.anim-unface{ animation:tokChange .9s ease-in-out var(--dd,0ms) both; z-index:6; }
  #square .token.anim-face .tface{ animation:swapOut .9s linear var(--dd,0ms) both; }
  #square .token.anim-unface .tface{ animation:swapIn .9s linear var(--dd,0ms) both; }
  /* Character change: the NEW face (:not(.tface-old)) must also stay hidden until edge-on, not just
     be covered by the old one — the art is a transparent PNG, so an old face laid over it doesn't
     hide the new icon, it lets it show straight through (the overlap). The old swaps OUT and the new
     swaps IN at the same edge-on instant, so exactly one icon is ever visible. */
  #square .token.anim-change .tface:not(.tface-old){ animation:swapIn .9s linear both; }
  /* A raised hand, printed on the blank face of everyone whose hand is up. Unlike the skull (a
     sibling of the token) this is a CHILD, so it foreshortens and turns WITH the token and arrives
     at the same edge-on instant the role leaves — a mark on the face, not a sticker floating above
     it. */
  .token .votehand{ position:absolute; inset:0; z-index:3; pointer-events:none; display:flex;
    align-items:center; justify-content:center; line-height:1; font-size:calc(40px*var(--sc,1));
    filter:drop-shadow(0 2px 3px rgba(0,0,0,.55)); }
  #square .token.anim-face .votehand{ animation:swapIn .9s linear var(--dd,0ms) both; }
  #square .token.anim-unface .votehand{ animation:swapOut .9s linear var(--dd,0ms) both; }
  /* When the needle reaches a raised hand, the flag shrinks down into a point and the tally grows
     back out of that same point: one motion, no spin (spinning looked off, and so did a cross-fade).
     They're separate elements, so the handoff is pure timing: voteStamp's delay starts exactly as
     this ends, and both sit at scale 0 there, which hides the seam. */
  @keyframes handSpiral{ 0%{ transform:scale(1); } 100%{ transform:scale(0); } }
  .token .votehand.spiral{ animation:handSpiral .2s ease-in both; }
  .token .ghostvote.reveal{ animation:swapIn .9s linear both; } .token .ghostvote.vanish{ animation:swapOut .9s linear both; }
  .token .dead-veil.reveal{ animation:swapIn .9s linear both; }   /* grey appears at the flip's edge-on point (on death) */
  .token .dead-veil.vanish{ animation:swapOut .9s linear both; }  /* old grey disappears there on revive */
  /* The outgoing face on a character change: the old art AND its old curved name together, laid over
     the incoming one at z 4 and swapped out at the flip's edge-on point. Covering only the art (as
     this used to) left the new name showing from the first frame, so the change gave itself away
     before the flip ever hid anything. */
  .token .tface-old{ z-index:4; animation:swapOut .9s linear both; }
  @media (prefers-reduced-motion:reduce){ .token.anim-deal,.token.anim-deal .tface,#square .token.anim-kill,#square .token.anim-revive,#square .token.anim-change,#square .token.anim-summon,#square .token.anim-blockout,#square .token.anim-mark,#square .token.anim-kill .curve text,#square .token.anim-revive .curve text,.token .dead-veil.reveal,.token .dead-veil.vanish,.token .tface-old{ animation:none; } .token .tface-old{ display:none; } }
  /* Grim reveal finished: every token fades + shrinks away before the grimoire resets to empty. */
  @keyframes tokClear{ to{ opacity:0; transform:perspective(560px) scale(.5); } }
  #square.clearing .token{ animation:tokClear .8s cubic-bezier(.4,0,.6,1) forwards; }
  /* Token border reflects ALIGNMENT (blue = good, red = evil), not the character's team. */
  .token.align-good{ border-color:#3f7fd6; }
  .token.align-evil{ border-color:#d43a2a; }
  .lbl{ position:absolute; top:0; left:0; white-space:nowrap; background:linear-gradient(rgba(20,4,7,.94),rgba(10,2,4,.94)); border:1px solid #4a141c; border-radius:6px; padding:3px 10px; box-shadow:0 2px 8px rgba(0,0,0,.6); text-align:center; }
  .lbl .snm{ color:var(--gold); font:600 13px var(--serif); } .lbl .claim{ color:var(--ink-dim); font-size:11px; }
  /* Character name curved along the inside-bottom arc of the token (botc.app style). */
  .token .curve{ position:absolute; inset:0; width:100%; height:100%; pointer-events:none; z-index:3; overflow:visible; }
  .token .curve text{ font-weight:700; font-family:var(--serif); }
  /* (.extras is gone: it was a centred fixed-width row wrapping the reminders, which is what made
     two of them sit side by side. Each chip now carries its own radial offset instead.) */
  /* Reminders queue inward along the seat's own radius — first one nearest its token, each next one
     a step further toward the middle of the board. Positioned individually by layoutCircle (see
     RMSTEP), not laid out by a flex row, because a row spreads them sideways across neighbouring
     seats instead of stacking them under their owner. */
  /* ---- The reminder token itself -------------------------------------------------------------
     Built like the official one: purple, the owning character's icon in the middle, and the token's
     text curved round the bottom. The curve is the SAME construction as a character token's name —
     an r=34 arc through the bottom of a 74-unit box — so the two read as the same family of object.
     One look, three sizes: in the picker, in flight, and sitting on a seat. The icon matters as much
     as the text, since "Wrong" alone doesn't say whether it came from the Washerwoman, Librarian or
     Investigator. */
  .rtok{ position:relative; border-radius:50%; overflow:hidden; flex:none;
    display:flex; align-items:center; justify-content:center;
    background:radial-gradient(circle at 44% 36%, #8a6dbe, #5d4497 58%, #33245e);
    /* 3px, matching a character token's border exactly — with box-sizing:border-box the border sets
       the content box the 95% symbol resolves against, so a 2px border here quietly made the symbol
       a bigger fraction of the token (.971) than a character's art is of theirs (.943). */
    border:3px solid #2e1f52;
    box-shadow:0 3px 10px rgba(0,0,0,.6), inset 0 1px 2px rgba(255,255,255,.30),
               inset 0 -10px 22px rgba(0,0,0,.38), inset 0 0 14px rgba(0,0,0,.22); }
  /* Symbol sized exactly like a character token's art — same 95% + scale(1.08) — so a reminder is
     the same object in a different colour, not a shrunken cousin of one. */
  .rtok .rtic{ width:95%; height:95%; object-fit:contain; transform:scale(1.08);
    position:relative; z-index:2; pointer-events:none; }
  .rtok .curve{ position:absolute; inset:0; width:100%; height:100%; pointer-events:none; z-index:3; overflow:visible; }
  .rtok .curve text{ font-weight:700; font-family:var(--serif); fill:#f2ebff; }
  /* A bluff isn't a reminder of a rule, it's a note of the CHARACTER an evil player is claiming —
     so it wears that character's own colours: plain parchment, dark text. Purple would file it with
     the mechanical tokens; this reads as the character token it stands in for. */
  .rtok.bluff{ background:radial-gradient(circle at 44% 36%, var(--parch), var(--parch2) 74%, #b89b6a);
    border-color:#7a5a3a; }
  .rtok.bluff .curve text{ fill:#111; }
  /* Paper grain — the same fractal noise the voting faces used, and for the same reason: soft-light
     lets it lighten and darken the dye instead of greying it out, which is what stops flat purple
     reading as plastic rather than dyed card. */
  .rtok::after{ content:""; position:absolute; inset:0; pointer-events:none; border-radius:50%; z-index:4;
    background-image:
      url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='p'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='4' seed='3'/%3E%3CfeColorMatrix type='saturate' values='0'/%3E%3C/filter%3E%3Crect width='120' height='120' filter='url(%23p)'/%3E%3C/svg%3E"),
      url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='60' height='60'%3E%3Cfilter id='q'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.25' numOctaves='2' seed='11'/%3E%3CfeColorMatrix type='saturate' values='0'/%3E%3C/filter%3E%3Crect width='60' height='60' filter='url(%23q)'/%3E%3C/svg%3E");
    background-size:120px 120px, 60px 60px; mix-blend-mode:soft-light; opacity:.5; }
  /* Placed on a seat. Sized off --rsc, the reminder scale — held CONSTANT (see layoutCircle) rather
     than tracking the board's --sc, so a reminder is the same size in a 6-seat game as in a 15-seat
     one instead of ballooning when the table is small. The symbol is a percentage and the text rides
     a 74-unit viewBox, so both scale with the chip; only this one number needs changing to resize a
     reminder. layoutCircle's EXTRA is derived from this size, so the two can't drift apart. */
  .chip{ position:absolute; top:0; left:0; z-index:3;
    width:calc(41px*var(--rsc,1)); height:calc(41px*var(--rsc,1)); cursor:pointer;
    border-width:calc(1.66px*var(--rsc,1)); }   /* 3px * 41/74 — see .rmfly */
  .chip:hover{ border-color:var(--gold); box-shadow:0 0 0 2px var(--gold), 0 3px 10px rgba(0,0,0,.6); }
  /* ---- A reminder token being placed ----------------------------------------------------
     The owning character's own token turns over (anim-summon) and the reminder comes out of it —
     the Poisoner flips, and a Poisoned token appears. Then it simply slides to where it belongs:
     straight line, linear, no arc and no spin. The flip IS the summoning; the travel is just travel.
     The flyer lives in its own host rather than in #circle, because layoutCircle rebuilds that
     wholesale the moment the server echoes the placement back — mid-flight — and would wipe it.
     Positioning is on `translate`, leaving `transform` free for the movement; the two would
     otherwise fight over one property (the same split the seat tokens use). */
  #rmfly{ position:absolute; inset:0; pointer-events:none; z-index:8; }
  .rmfly{ position:absolute; top:0; left:0;
    width:calc(41px*var(--rsc,1)); height:calc(41px*var(--rsc,1));      /* same size as the chip it becomes */
    margin:calc(-20.5px*var(--rsc,1)) 0 0 calc(-20.5px*var(--rsc,1));   /* centre it on the translate point */
    /* The border has to scale with the token like everything else. It's the one part that isn't a
       percentage or a viewBox unit, so left at a flat 3px it stays 3px — 4% of a player token but
       7.3% of this one — and with box-sizing:border-box it eats the content box the 95% symbol
       resolves against, quietly shrinking the symbol to .876 of the token instead of .943. */
    border-width:calc(1.66px*var(--rsc,1)); }                         /* 3px * 41/74 */
  /* Two ways a reminder comes into being.
     from-owner: the summoner's token is mid-flip, and the reminder rides the LAST 90 degrees of it
     in — the very same tokChange at the same duration and easing, started together, so the two turn
     as one object. swapIn holds it invisible until 65.2%, which is exactly where this flip passes
     -270deg and goes edge-on (solve the ease-in-out for an output of .75 and you land on 65.4%).
     So it is never seen arriving: it is simply there when the face comes back round — the same
     instant every other swap in this UI happens.
     from-centre: no seat holds that character, so there is nobody to flip. It spins into existence
     over the middle of the board instead. */
  /* The PATH stays dead straight — only the timing eases, so it leans into the move and settles at
     the end instead of running at one flat speed. Straight line, organic pace. */
  .rmfly.from-owner{ animation:tokChange .9s ease-in-out both,
                               swapIn .9s linear both,
                               rmFly var(--fly) cubic-bezier(.32,.03,.26,1) var(--flydelay) forwards; }
  .rmfly.from-centre{ animation:rmSpawn var(--spawn) cubic-bezier(.2,.85,.3,1.3) both,
                                rmFly var(--fly) cubic-bezier(.32,.03,.26,1) var(--flydelay) forwards; }
  /* A bluff moving between the bar and a player. No entrance at all: it already exists and is
     already visible, it's just somewhere else now — so it only travels. Used both ways. */
  .rmfly.moving{ animation:rmFly var(--fly) cubic-bezier(.32,.03,.26,1) var(--flydelay) forwards; }
  /* Spun out of existence on removal. Tighter and more abrupt than the way it arrived — it's being
     taken off the board, not placed on it. */
  .rmfly.leaving{ animation:rmDespawn var(--out) cubic-bezier(.5,-0.15,.75,.4) forwards; }
  @keyframes rmDespawn{ 0%{ transform:rotate(0deg) scale(1); opacity:1; }
                        100%{ transform:rotate(400deg) scale(0); opacity:0; } }
  @keyframes rmSpawn{ 0%{ transform:rotate(-400deg) scale(0); opacity:0; } 55%{ opacity:1; }
                      100%{ transform:rotate(0deg) scale(1); opacity:1; } }
  /* Straight and linear, by request. `forwards` and NOT `both` is load-bearing: with backwards fill
     this would apply from t=0 and — being later in the list — stomp the entrance (the flip, or the
     spin-in) before the token had even appeared. It ends on the chip's resting place at scale 1, so
     it simply becomes it. */
  @keyframes rmFly{ 0%{ transform:translate(0,0); } 100%{ transform:translate(var(--dx),var(--dy)); } }
  @media (prefers-reduced-motion:reduce){ .rmfly{ display:none; } }
  /* Private ST↔LLM chat panel — overlays the left log column when a seat is clicked. */
  /* Storyteller's private chat with a seat — a centered floating CARD (not a side panel),
     so the public log stays visible on the left at all times. */
  #chat{ position:fixed; left:50%; top:50%; transform:translate(-50%,-50%); width:min(460px,92vw); max-height:84vh;
    z-index:45; display:none; flex-direction:column; overflow:hidden;   /* above the side-panel collapse tabs (41), below dialogs (50) */
    background:linear-gradient(rgba(26,7,10,.98),rgba(13,3,6,.99)); border:1px solid var(--edge); border-radius:14px; box-shadow:0 18px 60px rgba(0,0,0,.6); }
  #chat.on{ display:flex; }
  #chatHead{ display:flex; align-items:center; gap:9px; padding:10px 12px; border-bottom:1px solid var(--edge); background:linear-gradient(#2c0a0e,#1b0508); }
  #chatHead .clogo{ width:30px; height:30px; border-radius:7px; flex:0 0 auto; overflow:hidden; display:flex; align-items:center; justify-content:center; }
  #chatHead .clogo img{ width:78%; height:78%; object-fit:contain; }
  #chatHead .cnm{ flex:1; min-width:0; } #chatHead .cnm b{ display:block; color:var(--gold); font:600 14px var(--serif); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  #chatHead .cnm span{ color:var(--faint); font-size:11px; } #chatHead .cclose{ background:none; border:none; color:var(--ink-dim); font-size:22px; line-height:1; cursor:pointer; padding:0 4px; } #chatHead .cclose:hover{ color:var(--gold); }
  #chatBody{ flex:1; min-height:0; overflow-y:auto; padding:14px 12px; display:flex; flex-direction:column; gap:9px; }
  .cmsg{ max-width:86%; padding:7px 11px; border-radius:12px; font:13px/1.5 var(--sans); white-space:pre-wrap; word-wrap:break-word; }
  .cmsg.st{ align-self:flex-end; background:linear-gradient(#7a2a1c,#5a2016); color:#ffe9d6; border:1px solid var(--blood-lt); border-bottom-right-radius:3px; }
  .cmsg.llm{ align-self:flex-start; background:rgba(34,14,18,.92); color:var(--ink); border:1px solid var(--edge); border-bottom-left-radius:3px; }
  .cmsg.pending{ color:var(--faint); font-style:italic; } .cmsg.err{ align-self:center; max-width:100%; color:var(--dem); font-style:italic; font-size:12px; text-align:center; }
  #chatEmpty{ color:var(--faint); text-align:center; margin:auto; font-style:italic; font-size:13px; }
  #chatInput{ display:flex; gap:6px; padding:10px; border-top:1px solid var(--edge); }
  #chatText{ flex:1; resize:none; background:#1a0609; color:var(--ink); border:1px solid var(--edge); border-radius:8px; padding:8px; font:13px var(--sans); }
  #chatText:focus{ outline:none; border-color:var(--gold-dim); }
  .hub{ position:absolute; top:50%; left:50%; transform:translate(-50%,-50%); text-align:center; width:250px; pointer-events:none; }
  .hub *{ pointer-events:auto; }
  .hub .sub{ color:var(--ink-dim); font-size:12.5px; margin-top:2px; } .hub .bluffs{ margin-top:8px; }
  .hub .bluff{ display:inline-block; background:rgba(20,6,9,.7); border:1px dashed var(--gold-dim); border-radius:7px; padding:2px 8px; margin:2px; font:12px var(--serif); color:#d8c8a4; cursor:pointer; } .hub .bluff:hover{ border-style:solid; color:#fff; }
  .hub .reveal-hint{ color:var(--gold-dim); font-style:italic; font-size:12px; margin-top:8px; } .hub .victor{ margin-top:8px; cursor:pointer; }
  /* "Which side won?" — two team plates showing the cast that actually played. */
  .vicpanel{ min-width:min(720px,92vw); }
  .vicpanel h3{ text-align:center; font-size:17px; letter-spacing:.4px; }
  .viccards{ display:flex; gap:14px; margin-top:16px; align-items:stretch; }
  .viccard{ flex:1; cursor:pointer; text-align:center; border-radius:14px; padding:16px 14px 14px;
    background:linear-gradient(rgba(255,255,255,.03),rgba(0,0,0,.25)); border:1px solid var(--edge);
    transition:transform .14s ease, box-shadow .18s ease, border-color .18s ease; font:inherit; color:inherit; }
  .viccard:hover{ transform:translateY(-3px); }
  .viccard.good{ border-color:#2f5f9e; } .viccard.evil{ border-color:#8d2a20; }
  .viccard.good:hover{ border-color:#5b9bf0; box-shadow:0 0 0 1px #5b9bf0, 0 10px 34px rgba(60,120,220,.35); }
  .viccard.evil:hover{ border-color:#e8503f; box-shadow:0 0 0 1px #e8503f, 0 10px 34px rgba(220,60,40,.35); }
  .vc-title{ font:700 22px var(--serif); letter-spacing:2px; text-transform:uppercase; }
  .viccard.good .vc-title{ color:#7fb2f5; } .viccard.evil .vc-title{ color:#f0705f; }
  .vc-roles{ display:flex; flex-wrap:wrap; justify-content:center; gap:10px 12px; margin:14px 0 4px; min-height:64px; }
  .vc-role{ display:flex; flex-direction:column; align-items:center; width:62px; }
  .vc-role img{ width:44px; height:44px; object-fit:contain; filter:drop-shadow(0 2px 3px rgba(0,0,0,.6)); }
  .vc-role i{ font:normal 9.5px var(--sans); color:var(--ink-dim); margin-top:2px; letter-spacing:.2px;
    max-width:62px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .vc-none{ color:var(--faint); font:italic 12px var(--sans); align-self:center; }
  .vc-cta{ margin-top:10px; padding-top:9px; border-top:1px solid var(--edge);
    font:600 12px var(--sans); letter-spacing:1.4px; text-transform:uppercase; color:var(--ink-dim); }
  .viccard.good:hover .vc-cta{ color:#9cc6ff; } .viccard.evil:hover .vc-cta{ color:#ffa393; }
  /* The winner call: no plaque — enormous glowing letters in the winning side's colour.
     It must ESCAPE .hub's 250px box: as a block child of a narrow parent, a nowrap line this
     long simply overflowed to the right and read as badly off-centre. Absolute + its own
     translate centres it on the board's true middle regardless of its width. */
  .hub .banner{ position:absolute; left:50%; top:50%; transform:translate(-50%,-50%);
    width:max-content; background:none; border:none; padding:0; font:800 64px/1.05 var(--serif);
    letter-spacing:4px; text-transform:uppercase; text-align:center; white-space:nowrap;
    animation:victorIn 1.4s cubic-bezier(.2,.7,.3,1) both; }
  @keyframes victorIn{ 0%{ opacity:0; transform:translate(-50%,-50%) scale(.82); }
                       100%{ opacity:1; transform:translate(-50%,-50%) scale(1); } }
  @media (prefers-reduced-motion:reduce){ .hub .banner{ animation:none; } }
  .hub .banner.good{ color:#5b9bf0; text-shadow:0 0 16px rgba(70,130,220,.95), 0 0 56px rgba(70,130,220,.55), 0 3px 10px rgba(0,0,0,.85); }
  .hub .banner.evil{ color:#e8503f; text-shadow:0 0 16px rgba(226,60,40,.95), 0 0 56px rgba(226,60,40,.55), 0 3px 10px rgba(0,0,0,.85); }
  /* Bottom-left: the three demon-bluff slots. Each is a real .token (same parchment, art, curved
     name, alignment border, and deal-spin as the circle tokens), just laid out in a fixed-size row. */
  /* --sc .554 = 41/74: a bluff waiting in the bar is the same size as the reminder token it becomes
     when it goes onto a player, so the move is one object travelling, not a resize. */
  #bluffbar{ position:absolute; left:18px; bottom:16px; z-index:7; --sc:.776; }   /* 1.4x the old .554 (41px -> 57px): legible */
  #bluffbar .row{ display:flex; gap:12px; }
  #bluffbar .token{ position:relative; top:auto; left:auto; cursor:pointer; }
  #bluffbar .token:hover{ translate:0 -2px; box-shadow:0 0 0 2px var(--gold), 0 6px 16px rgba(0,0,0,.7), inset 0 1px 2px rgba(255,255,255,.35); }
  #bluffbar .token.empty .plus{ color:#6a4a2a; font:600 24px var(--serif); }
  /* Once every bluff is accounted for, an empty slot is just a hole where one is currently out with
     a player — so it shows nothing at all. visibility, NOT display:none: the slot has to keep its
     layout box, because bluffSlotPos measures it to know where a returning bluff should land, and a
     display:none element has no box to measure. It also stops being hoverable/clickable for free. */
  #bluffbar .token.empty.gone{ visibility:hidden; }
  /* While a bluff is being dragged, the seats that can take it light up and the rest fade back —
     only evil players claim a bluff, so a good seat is not a target and shouldn't look like one. */
  /* A bluff is armed: the seats that can take it light up and the rest fade back. Only evil players
     claim a bluff, so a good seat is not a target and shouldn't look like one. */
  body.bluff-arm .seat:not([data-evil]){ opacity:.35; }
  body.bluff-arm .seat[data-evil] .avatar{ box-shadow:0 0 0 3px var(--gold), 0 0 22px rgba(215,178,105,.7); }
  body.bluff-arm .seat[data-evil]{ cursor:copy; }
  /* The armed bluff itself, so it's clear which one is in hand. */
  #bluffbar .token.armed{ box-shadow:0 0 0 3px var(--gold), 0 0 20px rgba(232,178,58,.9), inset 0 1px 2px rgba(255,255,255,.35); translate:0 -3px; }
  /* Bottom-right: day/night counter + how many characters are still alive. */
  #daybox{ position:absolute; right:18px; bottom:16px; z-index:7; min-width:96px; text-align:center; padding:9px 15px; border-radius:11px;
    background:linear-gradient(rgba(26,7,10,.92),rgba(14,3,5,.95)); border:1px solid var(--edge); box-shadow:0 4px 16px rgba(0,0,0,.6); }
  #daybox .dl{ font:600 16px var(--serif); letter-spacing:2px; color:var(--gold); text-shadow:0 0 14px rgba(215,178,105,.35); }
  #daybox.night .dl{ color:#9fbcf0; text-shadow:0 0 14px rgba(120,150,220,.35); }
  #daybox .dv{ margin-top:3px; font:600 14px var(--sans); color:var(--ink); } #daybox .dv span{ font-weight:400; font-size:11px; color:var(--ink-dim); }
  /* Held-N feedback: N must be held a full second to change phase (prevents accidental day/night
     flips). Sits just above the daybox. Kept in layout and toggled by opacity, not display, so the
     fill's width transition fires reliably. The bar fills over exactly 1s; the actual toggle is a
     JS timer of the same length, so what you see IS the countdown. */
  #phasehold{ position:absolute; right:18px; bottom:92px; z-index:8; width:132px; text-align:center;
    padding:7px 10px 8px; border-radius:9px; background:linear-gradient(#20080b,#150507);
    border:1px solid var(--edge); box-shadow:0 6px 18px rgba(0,0,0,.6);
    opacity:0; pointer-events:none; transition:opacity .12s ease; }
  #phasehold.on{ opacity:1; }
  #phasehold span{ font:600 9.5px var(--sans); letter-spacing:1.2px; text-transform:uppercase; color:var(--gold-dim); }
  #phasehold .track{ margin-top:6px; height:5px; border-radius:3px; background:#3a121a; overflow:hidden; }
  #phasehold .fill{ height:100%; width:0; border-radius:3px; background:linear-gradient(90deg,var(--gold-dim),var(--gold)); }
  #phasehold.on .fill{ width:100%; transition:width 1s linear; }   /* charge synced to the 1s hold */
  /* The nomination bar sits in the middle of the clock face, over the decorative hub. The clock
     hands pass under it (z 7 vs 9) and emerge from behind, like a plaque laid on the dial. */
  #nombar{ position:absolute; top:50%; left:50%; translate:-50% -50%; z-index:9; min-width:0; max-width:26%; text-align:center; display:none;
    background:linear-gradient(rgba(30,8,11,.97),rgba(16,4,6,.98)); border:1px solid var(--blood-lt); border-radius:10px; padding:7px 11px 8px;
    box-shadow:0 10px 34px rgba(0,0,0,.72), 0 0 30px rgba(180,50,40,.25); transition:opacity .4s ease; }
  #nombar.on{ display:block; }
  /* A Run is the one time this plaque is pure occlusion: it sits on the hub the hands emerge from,
     and the tally it shows is already being counted out in gold on the tokens themselves. So it
     ghosts out for the whole run — click, flip, sweep — and fades back with the final tally. It
     keeps its pointer-events on purpose: the ST can still hit Close where it has always been to
     abort a sweep. */
  #nombar.running{ opacity:0; }   /* completely invisible during a Run (still fades via the transition) */
  #nombar .nomtitle{ font:600 12.5px var(--serif); color:var(--gold); letter-spacing:.2px; white-space:nowrap; } #nombar .nomtitle b{ color:#ffcf8c; }
  #nombar .nomtally{ margin-top:3px; font:700 19px var(--serif); color:#ffe1b0; line-height:1; white-space:nowrap; }
  #nombar .nomtally .thr{ margin-left:5px; font:400 11px var(--sans); color:var(--ink-dim); }

  #nombar .nombtns{ margin-top:7px; display:flex; gap:5px; justify-content:center; }
  #nombar .nb{ cursor:pointer; border-radius:8px; padding:6px 15px; font:600 13px var(--sans); border:1px solid var(--edge); background:#2a0e12; color:var(--ink); transition:background .12s, border-color .12s; }
  #nombar .nb:hover{ border-color:var(--gold-dim); }
  #nombar .nb.run{ background:#233a23; border-color:#3f6b3f; color:#d8f0d8; } #nombar .nb.run:hover{ background:#2d4a2d; }
  #nombar .nb.mark{ background:#5a1810; border-color:var(--blood-lt); color:#ffdcc0; } #nombar .nb.mark:hover{ background:#6e1e14; }
  #nombar .nb[disabled]{ opacity:.45; cursor:default; border-color:var(--edge); }
  /* A Slayer shot waiting for a ruling: the same plaque, in the same place. It outranks a
     nomination (a shot can be taken in an accusation or a defence), so that one hides under it. */
  #shotbar{ position:absolute; top:50%; left:50%; translate:-50% -50%; z-index:10; width:max-content; max-width:min(270px,44%); text-align:center; display:none;
    background:linear-gradient(rgba(30,8,11,.97),rgba(16,4,6,.98)); border:1px solid var(--blood-lt); border-radius:10px; padding:9px 13px 10px;
    box-shadow:0 10px 34px rgba(0,0,0,.72), 0 0 30px rgba(180,50,40,.25); }
  #shotbar.on{ display:block; } #shotbar.on ~ #nombar{ visibility:hidden; }
  #shotbar .shtitle{ font:600 14px var(--serif); color:var(--gold); } #shotbar .shtitle b{ color:#ffcf8c; }
  #shotbar .shwhy{ margin-top:3px; font:400 11.5px/1.35 var(--sans); color:var(--ink-dim); }
  #shotbar .shbtns{ margin-top:8px; display:flex; flex-wrap:wrap; gap:5px; justify-content:center; }
  #shotbar .nb{ cursor:pointer; border-radius:8px; padding:6px 12px; font:600 12.5px var(--sans); border:1px solid var(--edge); background:#2a0e12; color:var(--ink); }
  #shotbar .nb:hover:not([disabled]){ border-color:var(--gold-dim); } #shotbar .nb[disabled]{ opacity:.45; cursor:default; }
  #shotbar .nb.sug{ background:#5a1810; border-color:var(--gold); color:#ffdcc0; }
  #shotbar .nb.no{ background:transparent; border-color:transparent; color:var(--ink-dim); font-weight:400; padding:3px 12px; }
  /* The same buttons in an overlay panel (the reminder-text prompt). The rules above are scoped to
     #nombar, so without these the panel's Place/Cancel fall back to unstyled browser grey — the one
     off-theme spot on the board. Place reads as a green confirm, matching Run/AI-votes. */
  .panel .nombtns{ margin-top:12px; display:flex; gap:8px; }
  .panel .nb{ cursor:pointer; border-radius:8px; padding:6px 15px; font:600 13px var(--sans); border:1px solid var(--edge); background:#2a0e12; color:var(--ink); transition:background .12s, border-color .12s; }
  .panel .nb:hover{ border-color:var(--gold-dim); }
  .panel .nb.run{ background:#233a23; border-color:#3f6b3f; color:#d8f0d8; } .panel .nb.run:hover{ background:#2d4a2d; }
  /* Seat markers: a marked vote (green ring), the nominee/nominator (dashed outlines), the block
     (red ring + badge), the current seat during a Run sweep (bright gold ring), a drag target. */
  .seat.voted .token{ box-shadow:0 0 0 3px #45b049, 0 0 14px rgba(69,176,73,.55), inset 0 1px 2px rgba(255,255,255,.35); }
  /* No dashed rings on the nominator/nominee: the hands physically point at both of them,
     which says it better than an outline that just read as visual noise on the token art. */
  .seat.on-block .token{ box-shadow:0 0 0 3px #d0392b, 0 0 20px rgba(208,57,43,.75), inset 0 1px 2px rgba(255,255,255,.35); }
  /* Armed nominator: their square glows while you pick who they're nominating. */
  .seat.nom-arm .avatar{ box-shadow:0 0 0 3px #e8b23a, 0 0 22px rgba(232,178,58,.85); }
  /* Marked for execution: a skull on the token's face. A child of the token, like the raised hand,
     so it turns with it rather than hanging above it — z 5 clears the art (2), the hand (3) and the
     outgoing face of a character change (4). See blockMark in layoutCircle. */
  .token .blockmark{ position:absolute; inset:0; z-index:5; pointer-events:none; display:flex;
    align-items:center; justify-content:center; line-height:1; font-size:calc(40px*var(--sc,1));
    filter:drop-shadow(0 2px 4px rgba(0,0,0,.85)); }
  /* The freshly-marked skull swaps in at the flip's edge-on point (65.2%), the same instant the
     character face comes back round — so it appears DURING the flip, integrated with it, rather than
     popping in afterwards at the settle. */
  .token .blockmark.fresh{ animation:swapIn .9s linear var(--dd,0ms) both; }
  /* The mirror: the skull leaves at the flip's edge-on point — swapping OUT as the token turns over
     when its player dies (the kill flip) or when night falls (a bare blockout flip). Set on .leaving,
     which is only rendered while that removal flip is running. */
  .token .blockmark.leaving{ animation:swapOut .9s linear var(--dd,0ms) both; }
  /* A seat that was ALREADY on the block when a LATER nomination runs: its skull lives on the
     character face, so it rides that flip exactly as the role does — turning away out of sight when
     the token flips to its blank voting face, and coming back when it flips home. (While the vote
     sits faced, the character face is hidden, so the render drops the skull entirely; see blockMark.)
     Without this the old skull sat pasted on the blank voting face all through the new vote. */
  #square .token.anim-face .blockmark.ride{ animation:swapOut .9s linear var(--dd,0ms) both; }
  #square .token.anim-unface .blockmark.ride{ animation:swapIn .9s linear var(--dd,0ms) both; }
  /* Left on each raised hand as the needle reaches it: the running total. Sits above the skull
     (z 7) so a marked seat still reads. */
  /* A child of the token now (like the skull and the raised hand), so it turns WITH the token and
     leaves as part of the flip. The round token's overflow:hidden contains its glow. z 6 clears the
     art (2), hand (3) and skull (5). padding-bottom lifts the serif digit ~4px onto the token's
     optical centre — it has cap-height but no descender, so it rides low in its own line box. */
  .votemark{ position:absolute; inset:0; z-index:6; pointer-events:none;
    display:flex; align-items:center; justify-content:center;
    font:700 calc(60px*var(--sc,1))/1 var(--serif); letter-spacing:.5px;   /* same face as the token names */
    padding-bottom:calc(8px*var(--sc,1)); }
  /* The tally grows and fades in, with a slight overshoot, so the eye catches which token was just
     counted. Positioning lives on the `translate` property (see tft), leaving `transform` free for
     this — the two would otherwise fight over the same property. Duration is kept under SWEEP_MS so
     it finishes before the next hop re-renders the number static. */
  @keyframes voteStamp{
    0%  { transform:scale(0); }
    100%{ transform:scale(1); } }
  /* The delay is the handoff: it starts as handSpiral finishes shrinking the flag to a point, so the
     number grows out of that same point. `both` keeps it at scale 0 (invisible) through the delay. */
  .votemark.stamp{ animation:voteStamp .26s cubic-bezier(.2,.75,.3,1.25) .2s both; }
  /* On the flip back it leaves at the edge-on instant, like the role arriving underneath it. */
  .votemark.fade{ animation:swapOut .9s linear var(--dd,0ms) both; }
  /* Bloom. The glyph core is pushed near-white so it reads as emitting light rather than just being
     coloured, then amber is layered at widening radii. The tight dark ring underneath is
     load-bearing: it's the outline that keeps a near-white glyph legible against the pale parchment
     face it now sits on. */
  .votemark.yes{ color:#fffbe8;                                   /* counted — the tally so far */
    text-shadow:0 0 2px rgba(50,26,0,1), 0 0 5px rgba(60,30,0,.9),
                0 0 8px  rgba(255,224,120,1), 0 0 16px rgba(255,196,40,.95),
                0 0 30px rgba(255,176,16,.8), 0 0 52px rgba(255,166,0,.55); }

  #log{ flex:1; min-height:0; border-right:1px solid var(--edge); overflow-y:auto; padding:14px 15px 24px; background:linear-gradient(rgba(21,5,8,.88),rgba(15,3,6,.94));   /* no backdrop blur, see #ref */ }
  /* Public-log message kinds: ST narration + action log stand out from AI speech. */
  .k-st{ color:#e6d3a8; } .k-st .who{ color:var(--gold); }
  .k-action{ color:var(--gold-dim); font-style:italic; font-size:12.5px; }
  .line{ margin-bottom:9px; padding-left:10px; border-left:2px solid #4a141c; font:13.5px/1.5 var(--serif); }
  .line .who{ color:var(--gold); font-weight:600; }
  .k-dawn,.k-execution,.k-vote,.k-win,.k-system{ color:var(--gold-dim); font-style:italic; } .k-death{ color:var(--dem); } .muted{ color:var(--faint); }

  #overlay{ display:none; position:fixed; inset:0; background:rgba(10,2,4,.72); z-index:50; backdrop-filter:blur(3px); } #overlay.on{ display:block; }
  .panel{ position:absolute; top:50%; left:50%; transform:translate(-50%,-50%); background:linear-gradient(#2a0c10,#1a0609); border:1px solid var(--gold-dim); border-radius:12px; padding:18px; max-height:84vh; overflow-y:auto; width:580px; max-width:92vw; box-shadow:0 22px 70px rgba(0,0,0,.8); }
  .panel h3{ margin:0 0 12px; color:var(--gold); font:600 17px var(--serif); }
  .picker{ display:flex; flex-wrap:wrap; gap:6px; }
.algrow{ margin:0 0 12px; display:flex; gap:8px; }
  .algbtn{ display:flex; flex-direction:column; align-items:flex-start; gap:1px; width:100%; cursor:pointer;
    border-radius:8px; padding:8px 13px; border:1px solid var(--edge); background:linear-gradient(#33121a,#230b10);
    color:var(--ink); font:600 13px var(--sans); text-align:left; transition:border-color .12s, background .12s; }
  .algbtn:hover{ border-color:var(--gold); background:linear-gradient(#421823,#2c0e15); }
  .algbtn b{ color:var(--gold); }
  .algbtn span{ font:400 11px var(--sans); color:var(--faint); }
  .pick{ background:rgba(25,8,10,.8); border:1px solid var(--edge); border-radius:7px; padding:5px 9px; cursor:pointer; font:13px var(--serif); }
  .pick:hover{ border-color:var(--gold); } .pick.sel{ background:#5a2016; border-color:var(--blood-lt); color:#fff; } .pick.off{ opacity:.4; cursor:not-allowed; filter:grayscale(.65); color:var(--faint); }
  .pic{ width:18px; height:18px; object-fit:contain; vertical-align:middle; margin-right:5px; }
  /* Reminder-token picker: the same .rtok object as the board's, just the biggest of the three
     sizes — this is the one place the curved text is meant to be read comfortably. */
  /* Custom token text. maxlength is not arbitrary: the curved text rides a ~95-unit arc at font-size
     9, which is about 20 characters before it runs off the ends of the token. */
  .tin{ width:100%; margin:2px 0 12px; padding:9px 11px; border-radius:8px; border:1px solid var(--edge);
    background:#1b070a; color:var(--ink); font:15px var(--serif); outline:none; }
  .tin:focus{ border-color:var(--gold); }
  .tin::placeholder{ color:var(--faint); font-style:italic; }
  .rmpicker{ display:flex; flex-wrap:wrap; gap:9px; justify-content:flex-start; }
  .rmtok{ width:74px; height:74px; cursor:pointer; transition:transform .12s ease, box-shadow .12s ease; }
  .rmtok:not(.off):hover{ transform:translateY(-2px);
    box-shadow:0 0 0 2px var(--gold), 0 8px 18px rgba(0,0,0,.7), inset 0 1px 2px rgba(255,255,255,.30),
               inset 0 -10px 22px rgba(0,0,0,.38); }
  /* Unavailable: already on the board, or its character was never dealt. Dead to the touch, and the
     title says which. Same treatment the character pickers use for a role you can't choose. */
  .rmtok.off{ opacity:.32; cursor:not-allowed; filter:grayscale(.85); }
  .counts{ margin:10px 0; color:var(--ink-dim); } .counts b.bad{ color:var(--dem); } .counts b.ok{ color:var(--out); }
  /* Bag builder (key 5): round tokens like the official Grimoire. The bag is the tray at the top;
     tokens on the script below are dimmed, and leave an empty ring behind when they fly into it. */
  .panel.bagpanel{ width:800px; }
  .bagpanel .token{ position:relative; top:auto; left:auto; --sc:.9; transform:none; cursor:pointer; }
  .baghead{ display:flex; align-items:baseline; justify-content:space-between; flex-wrap:wrap; gap:6px 16px; }
  .baghead h3{ margin:0; }
  .bagsum{ display:flex; gap:6px; flex-wrap:wrap; }
  .tally{ border:1px solid var(--tc); color:var(--tc); border-radius:12px; padding:2px 9px; font:600 12px var(--sans); }
  .tally.ok{ background:var(--tc); color:#1a0608; } .tally.over{ border-style:dashed; }
  .bagtray{ display:flex; flex-wrap:wrap; gap:10px; min-height:67px; margin:12px 0 2px; padding:10px; border:1px solid var(--gold-dim); border-radius:12px;
    background:radial-gradient(ellipse at 50% 0%, rgba(215,178,105,.10), rgba(0,0,0,.30)); }
  .bagtray .token:hover{ box-shadow:0 0 0 3px var(--gold), 0 6px 14px rgba(0,0,0,.7); translate:0 -2px; }
  .trayslot,.bslot{ width:calc(74px*.9); height:calc(74px*.9); border-radius:50%; flex:none; }
  .trayslot{ border:2px dashed rgba(215,178,105,.28); }
  .bslot.empty{ border:2px dashed rgba(215,178,105,.18); cursor:pointer; }
  .bslot.empty:hover{ border-color:rgba(215,178,105,.5); }
  .bagnote{ margin:6px 0 0; color:var(--gold); font:12px var(--sans); min-height:0; } .bagnote:empty{ display:none; }
  .teamhdr .tcount{ margin-left:8px; color:var(--ink-dim); letter-spacing:1px; } .teamhdr .tcount.ok{ color:inherit; }
  .bagtoks{ display:flex; flex-wrap:wrap; gap:10px; padding:6px 2px 6px; }
  .bagtoks .token{ opacity:.5; filter:grayscale(.6) brightness(.85); transition:opacity .15s, filter .15s, translate .15s; }
  .bagtoks .token:hover{ opacity:.9; filter:none; translate:0 -2px; }
  .bagpanel .token.off, .bagpanel .token.off:hover{ opacity:.22; filter:grayscale(1); translate:none; cursor:not-allowed; }
  .bagpanel .token.flying{ z-index:20; }
  .bagtray{ position:relative; }
  .bagtray.needsdrunk::after{ content:'Needs a Drunk'; position:absolute; top:-9px; right:12px; background:#3a1a0a; color:var(--gold); border:1px solid var(--gold-dim); border-radius:8px; padding:1px 8px; font:700 10px var(--sans); letter-spacing:.5px; }
  /* Token pickers (demon bluffs): the bag's round tokens, but in full colour, since here every one
     is a live choice; what can't be chosen is greyed (its title says why). */
  .panel.tokpanel{ width:800px; }
  .tokpanel .token{ position:relative; top:auto; left:auto; --sc:.9; transform:none; cursor:pointer; transition:translate .15s, box-shadow .15s; }
  .picktoks{ display:flex; flex-wrap:wrap; gap:10px; padding:6px 2px 6px; }
  .tokpanel .token:not(.off):hover{ translate:0 -2px; box-shadow:0 0 0 3px var(--gold), 0 6px 14px rgba(0,0,0,.7); }
  .tokpanel .token.off{ opacity:.22; filter:grayscale(1); cursor:not-allowed; }
  .bagfoot{ margin-top:12px; display:flex; align-items:center; gap:6px; flex-wrap:wrap; } .bagfoot .bagstate{ margin-left:8px; }
  .btn:disabled{ opacity:.45; cursor:default; }
  #refbody .nrow.wake{ cursor:pointer; } #refbody .nrow.wake:hover{ background:rgba(215,178,105,.06); }
  #refbody .nrow.next{ box-shadow:inset 3px 0 0 var(--gold); background:rgba(215,178,105,.08); }
  #refbody .nrow.done{ opacity:.55; } #refbody .nrow.condno{ opacity:.45; }
  #refbody .nchk{ display:inline-flex; align-items:center; justify-content:center; width:15px; height:15px; margin-right:6px; vertical-align:-3px;
    border:1px solid var(--gold-dim); border-radius:3px; color:var(--gold); font-size:11px; cursor:pointer; }
  #refbody .nh[data-nseat]{ text-decoration:underline dotted; text-underline-offset:2px; } #refbody .nh.hdone{ text-decoration:line-through; }
  #refbody .ncond{ font:11px var(--sans); margin:2px 0 0 21px; } #refbody .ncond.yes{ color:var(--gold); } #refbody .ncond.no{ color:var(--faint); font-style:italic; }
  header .status{ transition:opacity .5s; } header .status.fading{ opacity:0; }

  /* ===== Liquid Glass (⚙ → Glass: Full / Light / Off) ==========================================
     After Apple's 2025 material. Its rules, followed here: glass is for the CONTROLS layer only —
     header buttons, the day bar, the nomination plaque — and for transient sheets (dialogs, chat,
     the settings popover); never for content (the log, the reference sheet, the board stay solid);
     never glass on glass (buttons inside a glass bar are plain, dialogs sit on a dim, not a blur);
     capsule controls; concentric corners. The look is three layers: a blurred, saturated view of
     what's behind (backdrop-filter), a faint tint with a top sheen, and a bright rim whose
     highlight follows the pointer. "Full" adds the lens: an SVG displacement map, made per capsule
     size (see lgMap), bends the city at the edges. That works only in Chromium; elsewhere Full
     acts as Light. Cost scales with area, so only the small capsules get the lens. */
  /* Saturation is kept modest: the city's sky is already deep red, and a stronger boost turned small
     capsules over it into solid red discs. */
  :root{ --lg-tint:rgba(34,12,17,.36); --lg-tint-strong:rgba(26,7,11,.76); --lg-edge:rgba(255,232,205,.17);
         --lg-blur:7px; --lg-sat:135%; --lg-bright:1.07; }
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn){ position:relative; }   /* the bars are already fixed/absolute */
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn,#dayflow,#nombar,#shotbar){
    isolation:isolate; border-radius:999px; border:1px solid var(--lg-edge);
    background:linear-gradient(180deg, rgba(255,255,255,.14) 0%, rgba(255,255,255,.045) 42%, rgba(255,255,255,0) 58%, rgba(255,255,255,.035) 100%), var(--lg-tint);
    -webkit-backdrop-filter:blur(var(--lg-blur)) saturate(var(--lg-sat)) brightness(var(--lg-bright));
            backdrop-filter:blur(var(--lg-blur)) saturate(var(--lg-sat)) brightness(var(--lg-bright));
    box-shadow:inset 0 1px 0 rgba(255,255,255,.30), inset 0 -1px 1px rgba(255,255,255,.06), 0 6px 22px rgba(0,0,0,.40), 0 1px 2px rgba(0,0,0,.45);
    transition:transform .18s cubic-bezier(.3,.7,.3,1.4), filter .18s, opacity .4s ease; }
  /* The rim: a 1px ring (masked to the border) lit from wherever the pointer is. */
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn,#dayflow,#nombar,#shotbar)::after{
    content:''; position:absolute; inset:-1px; border-radius:inherit; padding:1px; pointer-events:none; z-index:3;
    background:radial-gradient(130% 120% at var(--lgx,24%) var(--lgy,0%), rgba(255,255,255,.9), rgba(255,240,220,.26) 34%, rgba(255,255,255,.05) 64%, rgba(255,235,210,.20) 100%);
    -webkit-mask:linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0); -webkit-mask-composite:xor; mask-composite:exclude; opacity:.7; transition:opacity .2s; }
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn):hover:not([disabled]){ filter:brightness(1.18); border-color:var(--lg-edge); }
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn,#dayflow,#nombar,#shotbar):hover::after{ opacity:1; }
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn):active:not([disabled]){ transform:scale(.95); }   /* presses in like a droplet */
  body.lg #ttsBtn.on{ color:var(--gold); box-shadow:inset 0 1px 0 rgba(255,255,255,.30), 0 0 14px rgba(214,175,54,.35), 0 6px 22px rgba(0,0,0,.40); }
  /* Tinted glass for the buttons that carry meaning (Apple's "prominent" glass). */
  body.lg .hbtn.abort{ --lg-tint:rgba(120,18,30,.30); color:#f2b7c2; }
  body.lg .hbtn.start{ --lg-tint:rgba(30,110,40,.30); } body.lg .hbtn.end{ --lg-tint:rgba(150,30,18,.34); }
  body.lg .hbtn.talks{ --lg-tint:rgba(30,70,110,.30); }
  /* The day bar is ONE glass capsule; its buttons are plain shapes inside it, not more glass. */
  body.lg #dayflow{ padding:6px 8px; gap:4px; }
  body.lg .df-btn, body.lg .df-step{ background:transparent; border:1px solid transparent; border-radius:999px; box-shadow:none; color:var(--ink); }
  body.lg .df-btn:hover:not(:disabled), body.lg .df-step:hover:not(:disabled){ background:rgba(255,255,255,.09); border-color:rgba(255,255,255,.10); }
  body.lg .df-btn.stop{ background:rgba(170,40,26,.38); border-color:rgba(255,160,140,.25); color:#ffe2d0; }
  body.lg .df-wr{ background:rgba(255,255,255,.05); border-radius:999px; }
  body.lg .df-step:last-child{ border-radius:999px; }
  /* The plaque always sits on the pale clock face: like Apple's glass over light content, it goes
     darker (heavier tint, dimmed backdrop) so its gold text keeps its contrast. */
  body.lg #nombar{ --lg-tint:rgba(24,6,10,.70); --lg-bright:.75; --lg-blur:10px; border-radius:24px; padding:9px 14px 10px; box-shadow:inset 0 1px 0 rgba(255,255,255,.30), 0 10px 34px rgba(0,0,0,.55), 0 0 30px rgba(180,50,40,.22); }
  body.lg #nombar .nb{ border-radius:999px; background:rgba(255,255,255,.07); border:1px solid rgba(255,255,255,.12); }
  body.lg #nombar .nb.run{ background:rgba(40,120,50,.40); border-color:rgba(150,230,150,.28); }
  body.lg #nombar .nb.mark{ background:rgba(170,40,26,.45); border-color:rgba(255,160,140,.30); }
  /* Sheets: regular glass, heavier tint for text, concentric 26px corners around capsule buttons. */
  body.lg :is(#overlay .panel, #chat, #settingsPanel){
    background:linear-gradient(180deg, rgba(255,255,255,.075), rgba(255,255,255,0) 26%), var(--lg-tint-strong);
    -webkit-backdrop-filter:blur(26px) saturate(140%) brightness(.78); backdrop-filter:blur(26px) saturate(140%) brightness(.78);   /* dimmed: text sits on it */
    border:1px solid var(--lg-edge); border-radius:26px;
    box-shadow:inset 0 1px 0 rgba(255,255,255,.20), inset 0 0 0 1px rgba(255,255,255,.03), 0 24px 70px rgba(0,0,0,.58); }
  body.lg #settingsPanel{ border-radius:22px; }
  body.lg #overlay{ -webkit-backdrop-filter:none; backdrop-filter:none; background:rgba(8,2,4,.52); }   /* a dim, not a second glass */
  body.lg .btn{ border-radius:999px; background:linear-gradient(180deg, rgba(255,255,255,.16), rgba(255,255,255,0) 55%), rgba(165,48,34,.62);
    border:1px solid rgba(255,170,150,.30); box-shadow:inset 0 1px 0 rgba(255,255,255,.22); }
  body.lg .btn.ghost{ background:rgba(255,255,255,.06); border-color:rgba(255,255,255,.14); }
  body.lg .btn:hover:not(:disabled){ filter:brightness(1.15); }
  body.lg .tab.active{ background:linear-gradient(90deg, rgba(255,255,255,.10), rgba(255,255,255,.03)); border-radius:12px; box-shadow:inset 0 1px 0 rgba(255,255,255,.16); }
  body.lg .preset{ border-radius:999px; }

  /* ===== Modern theme (Glass: Full / Light; Off keeps the gothic parchment look) ===============
     What makes Apple's glass read as modern rather than ornamental is restraint: frosted, neutral
     panes with a thin bright edge; monochrome symbols; one clean sans-serif; colour only as accent
     (system blue for good, system red for evil); no brass, parchment, gears or glow. So in glass
     mode the whole board follows that: the fonts and palette switch, the dial becomes a smoked-glass
     face with fine ticks and slim hands, the side panels float as glass sidebars (as Apple's do),
     and the tokens become frosted discs with a white symbol and a thin alignment ring.
     Tokens, labels and the dial use static gradients (no backdrop-filter): there are many of them,
     and a live blur on each would cost every frame. Only Full blurs the two sidebars. */
  body.lg{ --serif:-apple-system,"SF Pro Text","Inter","Segoe UI Variable Text","Segoe UI",system-ui,sans-serif;
           --sans:-apple-system,"SF Pro Text","Inter","Segoe UI Variable Text","Segoe UI",system-ui,sans-serif;
           --ink:#f5f5f7; --ink-dim:rgba(235,235,245,.72); --faint:rgba(235,235,245,.42); --edge:rgba(255,255,255,.12);
           --gold:#f5f5f7; --gold-dim:rgba(235,235,245,.55); --good:#0a84ff; --evil:#ff453a; }
  /* -- Tokens: frosted discs, white symbol, thin alignment ring -- */
  body.lg .token{
    background:linear-gradient(160deg, rgba(255,255,255,.30), rgba(255,255,255,.12) 45%, rgba(255,255,255,.07)), rgba(46,46,54,.62);
    border:1.5px solid rgba(255,255,255,.42);
    box-shadow:0 8px 22px rgba(0,0,0,.38), inset 0 1px 0 rgba(255,255,255,.6), inset 0 -1px 0 rgba(255,255,255,.08); }
  body.lg .token.align-good{ border-color:rgba(255,255,255,.42); box-shadow:0 0 0 2.5px var(--good), 0 8px 22px rgba(0,0,0,.38), inset 0 1px 0 rgba(255,255,255,.6); }
  body.lg .token.align-evil{ border-color:rgba(255,255,255,.42); box-shadow:0 0 0 2.5px var(--evil), 0 8px 22px rgba(0,0,0,.38), inset 0 1px 0 rgba(255,255,255,.6); }
  /* The character art keeps its colour (blue for good, red for evil); a lift and a soft shadow keep
     it crisp on the frosted disc. */
  body.lg .token .ic, body.lg .rtok .rtic{ filter:brightness(1.12) saturate(1.08) drop-shadow(0 1px 2px rgba(0,0,0,.4)); }
  body.lg .token .curve text{ fill:rgba(255,255,255,.92) !important; stroke:none; font-family:var(--sans) !important; font-weight:600 !important; letter-spacing:1.1px; }
  /* Dead: the token goes behind smoked, frosted glass — the art turns MONOCHROME, darker and
     slightly soft, under a dark tint with a glass rim.
     All of it lives on the veil element, raised ABOVE the art here (its backdrop-filter does the
     greying), because the veil is the one thing timed to the flip: it appears at the edge-on instant
     of a death's flip and leaves at the edge-on instant of a revive's (.reveal / .vanish). The art
     used to be faded by a rule on the seat's .dead class, which switches the moment the death is
     recorded, so it went see-through BEFORE the flip got there. The alignment ring stays: the
     Storyteller still needs to see which side a dead player was on. */
  body.lg .token .dead-veil{ z-index:3; border-radius:50%;
    background:radial-gradient(circle at 50% 30%, rgba(40,40,48,.28), rgba(6,6,10,.62) 85%);
    -webkit-backdrop-filter:grayscale(1) blur(.6px) brightness(.72); backdrop-filter:grayscale(1) blur(.6px) brightness(.72);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.16), inset 0 0 0 1px rgba(255,255,255,.07); }
  body.lg .token.empty{ background:rgba(255,255,255,.05); border:1.5px dashed rgba(255,255,255,.32); box-shadow:none; }
  body.lg #bluffbar .token.empty .plus{ color:rgba(255,255,255,.7); font-family:var(--sans); font-weight:300; }
  body.lg .token.facedown .back{ color:rgba(255,255,255,.75); }
  @keyframes dealBorderLg{ 0%,55%{ border-color:rgba(255,255,255,.42); } 55.2%,100%{ border-color:rgba(255,255,255,.42); } }
  body.lg .token.anim-deal{ animation-name:tokDeal, dealBorderLg; }
  /* Reminders: small frosted discs tinted iOS purple; a bluff is tinted blue (the good character it claims). */
  body.lg .rtok{ background:linear-gradient(160deg, rgba(255,255,255,.28), rgba(255,255,255,.08) 50%), rgba(175,82,222,.55);
    border-color:rgba(255,255,255,.40); box-shadow:0 4px 12px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.55); }
  body.lg .rtok::after{ display:none; }
  body.lg .rtok .curve text{ fill:#fff; font-family:var(--sans) !important; font-weight:600 !important; letter-spacing:.8px; }
  body.lg .rtok.bluff{ background:linear-gradient(160deg, rgba(255,255,255,.28), rgba(255,255,255,.08) 50%), rgba(10,132,255,.50); border-color:rgba(255,255,255,.40); }
  body.lg .rtok.bluff .curve text{ fill:#fff; }
  /* -- The players' model tiles: squircles with a glass rim, like app icons. -- */
  body.lg .avatar{ border-radius:26%; box-shadow:0 10px 26px rgba(0,0,0,.45), 0 0 0 1px rgba(255,255,255,.14); }
  body.lg .avatar::after{ content:''; position:absolute; inset:0; border-radius:inherit; pointer-events:none; z-index:2;
    background:linear-gradient(165deg, rgba(255,255,255,.24), rgba(255,255,255,0) 42%); box-shadow:inset 0 0 0 1px rgba(255,255,255,.16), inset 0 1px 0 rgba(255,255,255,.4); }
  body.lg .seat .avatar:hover{ box-shadow:0 0 0 2px #fff, 0 10px 26px rgba(0,0,0,.45); }
  /* -- Seat labels: small glass capsules. -- */
  body.lg .lbl{ background:rgba(28,28,34,.66); border:1px solid rgba(255,255,255,.14); border-radius:999px; padding:3px 11px;
    box-shadow:0 4px 14px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.14); }
  body.lg .lbl .snm{ color:var(--ink); font:600 12px var(--sans); } body.lg .lbl .claim{ color:var(--ink-dim); font:500 11px var(--sans); }
  /* -- The dial: a smoked-glass face, fine white ticks, slim hands; no gears, brass or hearth glow. -- */
  body.lg #mandala{ border-radius:50%; filter:none;
    background:radial-gradient(circle at 50% 38%, rgba(58,58,68,.80), rgba(22,22,28,.90) 68%, rgba(14,14,18,.93));
    box-shadow:inset 0 1px 0 rgba(255,255,255,.22), inset 0 0 0 1px rgba(255,255,255,.10), inset 0 -24px 60px rgba(0,0,0,.35), 0 30px 80px rgba(0,0,0,.45); }
  body.lg #mandala > *{ display:none; }   /* the gear train (it also spun under a glow filter every frame) */
  body.lg #square::before{ display:none; }
  body.lg #ticks .tick{ fill:rgba(255,255,255,.28); } body.lg #ticks .tick.maj{ fill:rgba(255,255,255,.75); }
  body.lg #hands .hand{ fill:#f5f5f7; stroke:none; }
  body.lg #hands .hand-second, body.lg #hands .hand-nominator, body.lg #hands .hand-nominee{ fill:#f5f5f7; stroke:none; opacity:1; }   /* all white: told apart by length */
  /* Modern hands (the CSS d property swaps the path; other browsers keep the ornate shape): slim
     tapered hour/minute hands with rounded tips and short tails, a hairline second hand, and a plain
     white cap over the crossing — no outline ring (it cut a dark circle through the white hands)
     and no shadows. */
  body.lg #hands .hand-nominator, body.lg #hands .hand-nominee{ d:path('M -10,-2.4 L 92,-1.5 Q 100,0 92,1.5 L -10,2.4 Q -13,0 -10,-2.4 Z'); }
  body.lg #hands .hand-second{ d:path('M -18,-0.9 L 100,-0.5 L 100,0.5 L -18,0.9 Z'); }
  body.lg #hands .hand-pivot{ fill:#f5f5f7; stroke:none; r:5px; }
  body.lg #hands .hand, body.lg #hands .hand-pivot{ filter:none !important; }
  /* -- Side panels: floating glass sidebars, inset from the window edge with rounded corners. -- */
  body.lg #logcol{ top:10px; bottom:10px; left:10px; border-radius:22px; overflow:hidden; }
  body.lg #ref{ top:10px; bottom:10px; right:10px; border-radius:22px; overflow:hidden; }
  body.lg #logcol, body.lg #ref{ background:rgba(24,24,30,.74); border:1px solid rgba(255,255,255,.12);
    box-shadow:inset 0 1px 0 rgba(255,255,255,.14), 0 20px 50px rgba(0,0,0,.45); }
  body.lg.lg-full #logcol, body.lg.lg-full #ref{ background:rgba(24,24,30,.58); -webkit-backdrop-filter:blur(24px) saturate(140%); backdrop-filter:blur(24px) saturate(140%); }
  body.lg #log{ background:transparent; border-right:none; }
  body.lg #stpub{ background:transparent; border-top:1px solid rgba(255,255,255,.08); }
  body.lg #stpub textarea, body.lg #chatText{ background:rgba(255,255,255,.06); border:1px solid rgba(255,255,255,.12); border-radius:14px; color:var(--ink); }
  body.lg .teamhdr{ font-family:var(--sans); letter-spacing:1.4px; border-bottom-color:rgba(255,255,255,.08); }
  body.lg .tab{ color:var(--faint); border-bottom-color:rgba(255,255,255,.06); }
  body.lg .tab.active{ color:var(--ink); }
  /* The sidebar arrows: small glass capsules just outside each floating panel; a collapsed panel
     slides fully off screen (the 10px inset used to leave a sliver showing). */
  body.lg .coltoggle{ width:22px; height:46px; border-radius:999px !important; border:1px solid var(--lg-edge) !important; color:var(--ink); opacity:.85;
    background:linear-gradient(180deg, rgba(255,255,255,.14), rgba(255,255,255,.03) 50%), var(--lg-tint);
    -webkit-backdrop-filter:blur(var(--lg-blur)) saturate(var(--lg-sat)); backdrop-filter:blur(var(--lg-blur)) saturate(var(--lg-sat));
    box-shadow:inset 0 1px 0 rgba(255,255,255,.3), 0 6px 18px rgba(0,0,0,.4); }
  body.lg .coltoggle:hover{ opacity:1; filter:brightness(1.15); }
  body.lg #lcolToggle{ left:314px; } body.lg.lcol-collapsed #lcolToggle{ left:8px; }
  body.lg #rcolToggle{ right:280px; } body.lg.rcol-collapsed #rcolToggle{ right:8px; }
  body.lg.lcol-collapsed #logcol{ transform:translateX(calc(-100% - 14px)); }
  body.lg.rcol-collapsed #ref{ transform:translateX(calc(100% + 14px)); }

  /* -- Header clear of the floating right sidebar (it used to sit 262px in, flush with the old
        edge-to-edge panel, so the gear touched the glass panel). -- */
  body.lg:not(.rcol-collapsed) header{ right:290px; }
  body.lg:not(.rcol-collapsed) #settingsPanel{ right:302px; }
  /* -- The last of the old maroon: scrollbars, selects, menus, chat, pickers and odds and ends. -- */
  body.lg ::-webkit-scrollbar-thumb{ background:rgba(255,255,255,.16); } body.lg ::-webkit-scrollbar-thumb:hover{ background:rgba(255,255,255,.28); }
  body.lg select{ background:rgba(255,255,255,.07) !important; color:var(--ink) !important; border:1px solid rgba(255,255,255,.16) !important; border-radius:8px !important; }
  body.lg select option{ background:#1c1c22; color:var(--ink); }
  body.lg .menu{ background:var(--lg-tint-strong); -webkit-backdrop-filter:blur(26px) saturate(140%); backdrop-filter:blur(26px) saturate(140%);
    border:1px solid var(--lg-edge); border-radius:14px; box-shadow:inset 0 1px 0 rgba(255,255,255,.16), 0 16px 44px rgba(0,0,0,.5); }
  body.lg .menu button:hover{ background:rgba(255,255,255,.08); }
  body.lg #chatHead{ background:rgba(255,255,255,.04); border-bottom-color:rgba(255,255,255,.08); }
  body.lg #chatInput, body.lg #chatSeatLog{ border-top-color:rgba(255,255,255,.08); }
  body.lg .seatlog-head{ background:rgba(255,255,255,.04); color:var(--ink-dim); }
  body.lg .cmsg.st{ background:var(--good); color:#fff; border-color:transparent; }
  body.lg .cmsg.llm{ background:rgba(255,255,255,.09); border-color:rgba(255,255,255,.08); }
  body.lg .line{ border-color:rgba(255,255,255,.06); }
  body.lg .nrow{ border-color:rgba(255,255,255,.06); }
  body.lg .talkturn-line:hover{ background:rgba(255,255,255,.06); }
  body.lg .think{ background:rgba(28,28,34,.66); border-color:rgba(255,255,255,.12); }
  body.lg .hub .bluff, body.lg #daybox{ background:rgba(28,28,34,.62); border-color:rgba(255,255,255,.12); }
  body.lg #phasehold{ background:rgba(28,28,34,.72); border-color:rgba(255,255,255,.14); }
  body.lg #phasehold .track{ background:rgba(255,255,255,.10); }
  body.lg .pick{ background:rgba(255,255,255,.05); border-color:rgba(255,255,255,.12); border-radius:999px; }
  body.lg .pick:hover{ border-color:rgba(255,255,255,.4); }
  body.lg .pick.sel{ background:rgba(10,132,255,.32); border-color:var(--good); }
  body.lg .preset{ background:rgba(255,255,255,.06); border-color:rgba(255,255,255,.14); color:var(--ink); }
  body.lg .preset.on{ background:rgba(10,132,255,.28); border-color:var(--good); color:#fff; }
  body.lg .stepper button{ background:rgba(255,255,255,.08); border-color:rgba(255,255,255,.14); color:var(--ink); border-radius:999px; }
  body.lg .panel .nb{ background:rgba(255,255,255,.07); border-color:rgba(255,255,255,.14); border-radius:999px; }
  body.lg .panel hr{ border-color:rgba(255,255,255,.1) !important; }
  /* Header capsules and sheets pick up the neutral palette too. */
  body.lg :is(.hbtn,#costBtn,#ttsBtn,#settingsBtn){ color:var(--ink); }
  body.lg #ttsBtn.on{ color:#fff; box-shadow:inset 0 1px 0 rgba(255,255,255,.30), 0 0 0 1.5px var(--good), 0 6px 22px rgba(0,0,0,.40); }
  body.lg .btn{ background:linear-gradient(180deg, rgba(255,255,255,.18), rgba(255,255,255,0) 60%), var(--good); border:1px solid rgba(255,255,255,.22); color:#fff; font-family:var(--sans); font-weight:600; }
  body.lg .btn.ghost{ background:rgba(255,255,255,.08); border-color:rgba(255,255,255,.14); }
  :root{ --lg-tint:rgba(40,40,48,.34); --lg-tint-strong:rgba(24,24,30,.74); }
  body.lg #nombar{ --lg-tint:rgba(22,22,28,.74); }
  .algbtn i{ font-style:normal; }
  body.lg .algbtn{ background:rgba(255,255,255,.08); border:1px solid rgba(255,255,255,.14); border-radius:16px; padding:9px 14px; color:var(--ink); font-family:var(--sans); }
  body.lg .algbtn:hover{ background:rgba(255,255,255,.14); border-color:rgba(255,255,255,.26); }
  body.lg .algbtn b{ color:#fff; } body.lg .algbtn span{ color:var(--ink-dim); }
  body.lg #shotbar{ --lg-tint:rgba(22,22,28,.80); --lg-bright:.75; --lg-blur:10px; border-radius:24px; padding:11px 16px 11px; }
  body.lg #shotbar .shtitle, body.lg #shotbar .shtitle b{ color:#fff; font-family:var(--sans); } body.lg #shotbar .shtitle{ font-weight:500; }
  body.lg #shotbar .nb{ border-radius:999px; background:rgba(255,255,255,.09); border-color:rgba(255,255,255,.14); }
  body.lg #shotbar .nb.sug{ background:linear-gradient(180deg, rgba(255,255,255,.18), rgba(255,255,255,0) 60%), var(--good); border-color:rgba(255,255,255,.25); color:#fff; }
  body.lg #shotbar .nb.no{ background:transparent; border-color:transparent; }
  /* Accessibility: more contrast → a heavier tint and a solid edge. */
  @media (prefers-contrast: more){ body.lg{ --lg-tint:rgba(22,6,10,.82); --lg-tint-strong:rgba(18,5,8,.92); --lg-edge:rgba(255,232,205,.55); } }
  .panel.deathpanel{ width:380px; } .deathopts{ display:flex; flex-direction:column; gap:7px; margin-top:12px; } .deathopts .btn{ text-align:left; }
  .presets{ display:flex; flex-wrap:wrap; gap:6px; flex:1; align-items:center; }
  .preset{ border:1px solid #6a2a30; background:#2a0c10; color:#ffe9d6; border-radius:14px; padding:3px 10px; cursor:pointer; font:13px var(--serif); white-space:nowrap; }
  .preset:hover{ border-color:var(--gold); } .preset.on{ border-color:var(--gold); background:#4a1a14; color:var(--gold); }
  .preset .pdel{ margin-left:6px; opacity:.6; } .preset .pdel:hover{ opacity:1; color:#ff8a7a; }
  .srow{ display:flex; align-items:center; gap:8px; margin-bottom:6px; } .srow label{ width:60px; color:var(--gold); font:600 13px var(--serif); }
  select{ background:#1a0609; color:var(--ink); border:1px solid var(--edge); border-radius:6px; padding:5px 7px; font:13px var(--sans); }
  .btn{ background:linear-gradient(#a5372a,#7c2b1e); border:1px solid var(--blood-lt); color:#ffe9d6; border-radius:7px; padding:6px 13px; cursor:pointer; font:13px var(--serif); } .btn.ghost{ background:#2a0c10; }
  .stepper{ display:inline-flex; align-items:center; gap:10px; } .stepper button{ width:30px; height:30px; border-radius:6px; border:1px solid var(--edge); background:#2a0c10; color:var(--gold); font-size:18px; cursor:pointer; }
  .menu{ position:fixed; background:linear-gradient(#2c0e12,#1a0609); border:1px solid var(--gold-dim); border-radius:9px; z-index:60; min-width:184px; overflow:hidden; box-shadow:0 12px 40px rgba(0,0,0,.8); }
  .menu .menu-title{ padding:7px 12px; color:var(--gold); font:600 12px var(--serif); border-bottom:1px solid var(--edge); }
  .menu button{ display:block; width:100%; text-align:left; border:none; background:none; padding:8px 13px; font:13px var(--serif); color:var(--ink); cursor:pointer; } .menu button:hover{ background:#4a141c; }
  ::-webkit-scrollbar{ width:10px; } ::-webkit-scrollbar-thumb{ background:#4a141c; border-radius:6px; } ::-webkit-scrollbar-track{ background:transparent; }
  /* ---- AI play: the seats talk, nominate, vote and act on the ST's cue ---- */
  /* Public statements in the log read as spoken lines, tagged with the model's colour. */
  .k-speak b{ color:var(--gold); } .k-nomination{ color:var(--blood-lt); font-style:italic; }
  /* A speech bubble floats over the speaking seat's token for a few seconds, then fades. */
  #bubbles{ position:absolute; inset:0; pointer-events:none; z-index:14; }
  .bubble{ position:absolute; max-width:210px; padding:8px 11px; border-radius:11px; font:12.5px/1.4 var(--sans);
    color:#f7ecd6; background:linear-gradient(#39161a,#24090c); border:1px solid var(--gold-dim);
    box-shadow:0 8px 24px rgba(0,0,0,.6); translate:-50% -100%; transform-origin:50% 100%;
    animation:bubbleIn .22s ease-out both; }
  .bubble.fading{ animation:bubbleOut .5s ease-in both; }
  .bubble .who{ display:block; color:var(--gold); font:600 11px var(--serif); margin-bottom:2px; }
  .bubble::after{ content:""; position:absolute; left:50%; bottom:-7px; translate:-50% 0; border:7px solid transparent;
    border-top-color:#24090c; border-bottom:0; }
  @keyframes bubbleIn{ from{ opacity:0; scale:.85; } to{ opacity:1; scale:1; } }
  @keyframes bubbleOut{ from{ opacity:1; } to{ opacity:0; } }
  .nb.ai{ background:#1f2d3a; border-color:#3a5a72; color:#cfe4f3; } .nb.ai:hover{ background:#26384a; } .nb.ai.busy{ opacity:.7; cursor:default; }
  /* Public-log line for a turn of whispers: one clickable handle per Day/Turn that pops open
     that turn's model↔model whispers (the messages themselves stay out of the log). */
  .k-talkturn{ text-align:center; margin:4px 0; }
  .talkturn-line{ cursor:pointer; display:inline-block; color:var(--gold-dim); font:600 11.5px var(--sans);
    border:1px solid var(--edge); border-radius:7px; padding:3px 11px; transition:background .12s, border-color .12s, color .12s; }
  .talkturn-line:hover{ border-color:var(--gold-dim); background:#331521; color:var(--gold); }
  /* The seat's running log, a collapsible drawer in its panel. */
  #chatSeatLog{ border-top:1px solid var(--edge); display:flex; flex-direction:column; max-height:46vh; }
  .seatlog-head{ width:100%; text-align:left; background:#1c0a10; color:var(--gold-dim); border:none;
    padding:8px 12px; font:600 12px var(--sans); cursor:pointer; }
  .seatlog-head:hover{ color:var(--gold); }
  .seatlog-body{ overflow-y:auto; padding:8px 11px 12px; display:flex; flex-direction:column; gap:7px; }
  .seat-log{ white-space:pre-wrap; color:var(--ink-dim); font-size:11.5px; line-height:1.45; }
  /* ---- Header lifecycle controls: Start / End / New game, and the Talks viewer ---- */
  #hdrctl{ display:flex; gap:8px; margin-left:auto; align-items:center; }
  header .status{ margin-left:12px; }   /* was auto — now the control cluster owns the right side */
  .ccc{ margin-left:8px; }
  .hbtn{ cursor:pointer; border-radius:8px; padding:6px 13px; font:600 12.5px var(--sans); border:1px solid var(--edge);
    background:#241016; color:var(--ink); transition:background .12s,border-color .12s; }
  .hbtn:hover:not([disabled]){ border-color:var(--gold-dim); background:#331521; }
  .hbtn.start{ background:#233a23; border-color:#3f6b3f; color:#d8f0d8; }
  .hbtn.end{ background:#5a1810; border-color:var(--blood-lt); color:#ffdcc0; }
  .hbtn.talks{ background:#1f2d3a; border-color:#3a5a72; color:#cfe4f3; }
  .hbtn.abort{ background:#210a0d; border-color:#5a2129; color:#c79; } .hbtn.abort:hover:not([disabled]){ background:#2e0e12; border-color:var(--blood-lt); color:#e9a; }
  .hbtn[disabled]{ opacity:.4; cursor:default; }
  .hbtn-hint{ color:var(--faint); font:12px var(--sans); } .hbtn-hint b{ color:var(--gold-dim); }
  .k-postgame{ color:var(--ink-dim); } .k-postgame .pg-who{ font-weight:700; } .k-postgame .pg-role{ color:var(--faint); font-style:italic; }
  .k-night{ color:var(--ink-dim); } .k-night .night-who{ font-weight:700; } .k-night .night-role{ color:#c9a2e0; font-style:italic; font-size:12px; }
  /* Streaming text: a blinking caret while tokens are still arriving. */
  .stream-text.streaming::after{ content:'▋'; color:var(--gold); margin-left:1px; animation:blink 1s steps(1) infinite; }
  @keyframes blink{ 50%{ opacity:0; } }
  .cmsg.streaming::after{ content:'▋'; color:var(--gold-dim); margin-left:1px; animation:blink 1s steps(1) infinite; }
  .endrow{ display:flex; gap:10px; margin:6px 0 2px; } .endrow .hbtn{ flex:1; padding:12px; font-size:15px; text-align:center; }
  /* Whisper viewer overlay: each group's whispers as a chat, grouped by day/turn. */
  .talks-panel{ width:640px; }
  .tv-day{ color:var(--gold); font:600 14px var(--serif); margin:14px 0 4px; border-bottom:1px solid var(--edge); padding-bottom:3px; } .tv-day:first-of-type{ margin-top:2px; }
  .tv-turn{ color:var(--gold-dim); font:600 11px var(--sans); text-transform:uppercase; letter-spacing:1px; margin:9px 0 5px; }
  .tv-thread{ border:1px solid var(--edge); border-radius:9px; padding:8px 10px; margin-bottom:8px; background:rgba(31,45,58,.14); }
  .tv-pair{ color:#cfe4f3; font:600 12.5px var(--sans); margin-bottom:6px; }
  .tv-msg{ max-width:82%; padding:6px 9px; border-radius:9px; font:12.5px/1.4 var(--sans); margin-bottom:5px; }
  .tv-msg.l{ background:#33121a; align-self:flex-start; margin-right:auto; }
  .tv-msg.r{ background:#1e2b38; margin-left:auto; }
  .tv-thread{ display:flex; flex-direction:column; }
  .tv-who{ display:block; color:var(--gold-dim); font:600 10.5px var(--sans); margin-bottom:1px; }
  .tv-empty{ color:var(--faint); font-style:italic; }
  /* The seat's own private PLAN — its agenda + intended moves, set apart from the read. */
  /* Day-flow control bar (whispers / public discussion / stop) — a pill fixed at bottom-centre. */
  #dayflow{ position:fixed; bottom:16px; left:50%; translate:-50% 0; z-index:38; display:none; gap:8px;
    align-items:center; padding:7px 9px; border-radius:12px; background:linear-gradient(#2a0e12,#190609);
    border:1px solid var(--gold-dim); box-shadow:0 10px 34px rgba(0,0,0,.7); }
  #dayflow.on{ display:flex; }
  .df-btn{ cursor:pointer; border-radius:8px; padding:7px 13px; font:600 13px var(--sans); border:1px solid var(--edge);
    background:#241016; color:var(--ink); transition:background .12s,border-color .12s; }
  .df-btn:hover{ border-color:var(--gold-dim); background:#331521; } .df-btn small{ color:var(--faint); font-weight:400; margin-left:4px; }
  .df-btn.stop{ background:#5a1810; border-color:var(--blood-lt); color:#ffdcc0; }
  .df-btn:disabled, .df-step:disabled{ opacity:.45; cursor:default; }
  .df-btn:disabled:hover{ border-color:var(--edge); background:#241016; }
  /* Whispers + its round stepper read as one control: the button, then a slim - / + pair. */
  .df-wr{ display:flex; align-items:stretch; gap:2px; }
  .df-wr .df-btn{ border-top-right-radius:3px; border-bottom-right-radius:3px; }
  .df-step{ cursor:pointer; width:24px; border:1px solid var(--edge); background:#241016; color:var(--gold);
    font:700 14px/1 var(--sans); border-radius:3px; padding:0; }
  .df-step:last-child{ border-top-right-radius:8px; border-bottom-right-radius:8px; }
  .df-step:hover:not(:disabled){ border-color:var(--gold-dim); background:#331521; }
  .df-run{ color:var(--gold); font:600 13px var(--sans); padding:0 6px; display:flex; align-items:center; gap:7px; }
  .df-run::before{ content:""; width:9px; height:9px; border-radius:50%; background:var(--gold);
    box-shadow:0 0 8px var(--gold); animation:dfpulse 1s ease-in-out infinite; }
  @keyframes dfpulse{ 0%,100%{ opacity:.35; } 50%{ opacity:1; } }
  /* Private-talk transcript in the log: a turn header, then locked 1:1 lines. */
  .k-talkhdr{ color:var(--gold-dim); font:600 12px var(--sans); margin-top:6px; border-top:1px dashed var(--edge); padding-top:6px; }
  .k-talkmsg{ color:var(--ink-dim); } .k-talkmsg .lock{ opacity:.6; } .k-talkmsg b{ color:var(--ink); }
  .k-talkmsg .dis{ color:var(--faint); font-style:italic; font-size:11px; }
  .k-phase{ color:var(--gold); font:600 12px var(--sans); text-align:center; margin:5px 0; }
  .k-aierr{ color:var(--blood-lt); font-size:12px; }
  /* "Thinking" indicator — pinned at the foot of the log while any seat has a model call in flight. */
  #thinkbar{ position:fixed; left:0; bottom:0; width:296px; max-width:38vw; z-index:37; display:none; padding:10px 14px 12px;
    background:linear-gradient(transparent, rgba(17,4,7,.94) 45%); pointer-events:none; }
  /* The thinking bar is RETIRED: it sat exactly where the ST types, and the per-seat blue
     bloom on the board already says who's thinking. The render path still runs; it just
     never shows. */
  #thinkbar.on{ display:none; }
  .think{ display:inline-flex; align-items:center; gap:9px; color:var(--gold-dim); font:600 12px var(--sans);
    background:linear-gradient(#241016,#1a0b0f); border:1px solid var(--gold-dim); border-radius:20px; padding:6px 13px;
    box-shadow:0 6px 20px rgba(0,0,0,.6); max-width:100%; }
  .think .who{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .think .dots{ display:inline-flex; gap:3px; flex:0 0 auto; }
  .think .dots i{ width:5px; height:5px; border-radius:50%; background:var(--gold); animation:think 1.1s ease-in-out infinite; }
  .think .dots i:nth-child(2){ animation-delay:.18s; } .think .dots i:nth-child(3){ animation-delay:.36s; }
  @keyframes think{ 0%,70%,100%{ opacity:.28; transform:translateY(0); } 32%{ opacity:1; transform:translateY(-3px); } }

  /* ---- Collapsible side panels (fixed overlays; the board never moves) ------- */
  #logcol,#ref{ overflow:hidden; transition:transform .22s ease; }
  body.lcol-collapsed #logcol{ transform:translateX(-100%); pointer-events:none; }
  body.rcol-collapsed #ref{ transform:translateX(100%); pointer-events:none; }
  body.lcol-collapsed #thinkbar{ display:none !important; }
  .coltoggle{ position:fixed; top:50%; transform:translateY(-50%); z-index:41; width:19px; height:56px; padding:0;
    display:flex; align-items:center; justify-content:center; cursor:pointer; color:var(--gold); font-size:13px; line-height:1;
    background:linear-gradient(#241016,#180a0e); border:1px solid var(--gold-dim); opacity:.72; transition:left .22s ease,right .22s ease,opacity .15s; }
  .coltoggle:hover{ opacity:1; }
  #lcolToggle{ left:296px; border-radius:0 8px 8px 0; border-left:none; }
  body.lcol-collapsed #lcolToggle{ left:0; }
  #rcolToggle{ right:262px; border-radius:8px 0 0 8px; border-right:none; }
  body.rcol-collapsed #rcolToggle{ right:0; }
  /* The header controls (voice, volume, settings, Abort...) sit beside the right panel when
     it's open, sliding with it, rather than on top of its contents. */
  header, #settingsPanel{ transition:right .22s ease; }
  body:not(.rcol-collapsed) header{ right:262px; }
  body:not(.rcol-collapsed) #settingsPanel{ right:276px; }

  /* ---- Settings / keybinds (gear in the header) ----------------------------- */
  #settingsBtn{ cursor:pointer; background:linear-gradient(#241016,#180a0e); color:var(--gold); border:1px solid var(--gold-dim);
    border-radius:8px; width:32px; height:32px; font-size:16px; display:flex; align-items:center; justify-content:center; flex:0 0 auto; }
  #settingsBtn:hover{ filter:brightness(1.25); }
  /* Narration lives in the header, not buried in a submenu: an opt-in feature with no
     visible state is indistinguishable from a broken one. Dim = off, lit gold = on. */
  #ttsBtn{ cursor:pointer; background:linear-gradient(#241016,#180a0e); color:var(--faint); border:1px solid var(--edge);
    border-radius:8px; width:32px; height:32px; font-size:15px; display:flex; align-items:center; justify-content:center; flex:0 0 auto; }
  #ttsBtn:hover{ filter:brightness(1.25); }
  #ttsBtn.on{ color:var(--gold); border-color:var(--gold-dim); box-shadow:0 0 10px rgba(214,175,54,.35); }
  #settingsPanel{ position:fixed; top:48px; right:14px; z-index:60; width:256px; display:none;
    background:linear-gradient(rgba(28,8,11,.97),rgba(18,5,8,.98)); border:1px solid var(--gold-dim); border-radius:10px;
    padding:12px 14px; box-shadow:0 12px 34px rgba(0,0,0,.6); }
  #settingsPanel.on{ display:block; }
  #settingsPanel h3{ margin:0 0 8px; color:var(--gold); font:600 13px var(--serif); }
  #settingsPanel ul{ list-style:none; margin:0; padding:0; }
  #settingsPanel li{ color:var(--ink-dim); font-size:12.5px; padding:3px 0; display:flex; gap:9px; align-items:baseline; }
  #settingsPanel li b{ color:var(--gold); min-width:52px; display:inline-block; font-weight:600; }
  #settingsPanel .hint{ margin-top:9px; padding-top:8px; border-top:1px solid var(--edge); color:var(--faint); font-size:11px; line-height:1.55; }
  /* Game cost: header pill + panel. Gold = model calls, blue = voice (validated as a pair against
     the panel's #1f080c surface: CVD dE 23, normal dE 25, both >= 3:1). Text never wears them. */
  #costBtn{ cursor:pointer; background:linear-gradient(#241016,#180a0e); color:var(--gold); border:1px solid var(--gold-dim);
    border-radius:8px; height:32px; padding:0 10px; font:600 13px var(--sans); font-variant-numeric:tabular-nums; flex:0 0 auto; }
  #costBtn:hover{ filter:brightness(1.25); }
  .panel.costpanel{ width:min(880px,94vw); --c-text:#b8892f; --c-voice:#4f7fc9; --c-grid:rgba(240,228,205,.10); font-family:var(--sans); }
  .costpanel .chead{ display:flex; align-items:center; justify-content:space-between; }
  .costpanel h3{ margin:0; }
  .costpanel .csub{ color:var(--faint); font-size:12px; margin:4px 0 12px; }
  .costpanel .chero{ display:flex; align-items:baseline; gap:12px; margin-bottom:12px; }
  .costpanel .cbig{ font:600 48px/1 var(--sans); color:var(--ink); }
  .costpanel .cbiglab{ color:var(--ink-dim); font-size:13px; }
  .costpanel .ctiles{ display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:8px; margin-bottom:6px; }
  .costpanel .ctile{ background:rgba(0,0,0,.22); border:1px solid var(--c-grid); border-radius:8px; padding:8px 10px; }
  .costpanel .ctile .tl{ color:var(--ink-dim); font-size:11.5px; }
  .costpanel .ctile .tv{ color:var(--ink); font:600 20px var(--sans); margin:2px 0; }
  .costpanel .ctile .ts{ color:var(--faint); font-size:11px; }
  .costpanel section{ margin-top:16px; }
  .costpanel h4{ margin:0 0 8px; color:var(--gold); font:600 13px var(--serif); }
  .costpanel h4 span{ color:var(--faint); font:400 11px var(--sans); margin-left:8px; }
  .costpanel .clegend{ display:flex; gap:14px; color:var(--ink-dim); font-size:11.5px; margin:-2px 0 8px; }
  .costpanel .clegend i{ display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:6px; vertical-align:-1px; }
  .costpanel .crow{ display:flex; align-items:center; gap:10px; padding:3px 0; border-radius:6px; }
  .costpanel .crow:hover{ background:rgba(255,255,255,.04); }
  .costpanel .clab{ flex:0 0 200px; display:flex; align-items:center; gap:8px; color:var(--ink); font-size:12.5px; min-width:0; }
  .costpanel .clab span{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .costpanel .clab small{ color:var(--faint); font-size:11px; margin-left:auto; padding-right:4px; }
  .costpanel .cchip{ flex:0 0 20px; width:20px; height:20px; border-radius:50%; display:flex; align-items:center; justify-content:center; overflow:hidden; }
  .costpanel .cchip img{ width:14px; height:14px; object-fit:contain; }
  .costpanel .ctrack{ flex:1; min-width:0; }
  .costpanel .cbar{ display:flex; align-items:center; height:14px; }
  .costpanel .seg{ flex:none; height:14px; min-width:2px; }
  .costpanel .seg.t{ background:var(--c-text); }
  .costpanel .seg.v{ background:var(--c-voice); margin-left:2px; }
  .costpanel .seg.end{ border-radius:0 4px 4px 0; }
  .costpanel .cbar em{ font-style:normal; color:var(--ink-dim); font-size:12px; margin-left:8px; font-variant-numeric:tabular-nums; white-space:nowrap; }
  .costpanel .ccols{ display:flex; gap:6px; height:170px; overflow-x:auto; }
  .costpanel .ccol{ flex:1 0 44px; max-width:72px; display:flex; flex-direction:column; align-items:center; border-radius:6px; }
  .costpanel .ccol:hover{ background:rgba(255,255,255,.04); }
  .costpanel .cwell{ flex:1; width:100%; display:flex; flex-direction:column; justify-content:flex-end; align-items:center;
    border-bottom:1px solid rgba(240,228,205,.22); }
  .costpanel .cwell em{ font-style:normal; color:var(--ink-dim); font-size:11px; margin-bottom:3px; font-variant-numeric:tabular-nums; }
  .costpanel .cstick{ width:22px; background:var(--c-text); border-radius:4px 4px 0 0; }
  .costpanel .ccol b{ color:var(--faint); font:400 11px var(--sans); padding:4px 0 2px; }
  #cstrip svg{ display:block; }
  #cstrip .g{ stroke:var(--c-grid); stroke-width:1; }
  #cstrip .ax{ fill:var(--faint); font:11px var(--sans); font-variant-numeric:tabular-nums; }
  #cstrip .ml{ fill:var(--ink); font:12px var(--sans); }
  #cstrip .dot{ fill:var(--c-text); fill-opacity:.8; stroke:#1f080c; stroke-width:2; cursor:default; }
  #cstrip .dot:hover{ fill-opacity:1; stroke:var(--ink); }
  #cstrip .med{ stroke:var(--ink); stroke-width:2; stroke-linecap:round; }
  .costpanel .ctable{ margin-top:16px; color:var(--ink-dim); font-size:12px; }
  .costpanel .ctable summary{ cursor:pointer; color:var(--gold); font:600 13px var(--serif); }
  .costpanel .ctable table{ width:100%; border-collapse:collapse; margin-top:8px; font-variant-numeric:tabular-nums; }
  .costpanel .ctable th, .costpanel .ctable td{ text-align:right; padding:4px 6px; border-bottom:1px solid var(--c-grid); }
  .costpanel .ctable th:first-child, .costpanel .ctable td:first-child{ text-align:left; }
  .costpanel .ctable th{ color:var(--faint); font-weight:500; }
  .costpanel .cempty{ color:var(--faint); padding:18px 0 6px; }
  #costTip{ position:fixed; z-index:80; display:none; pointer-events:none; max-width:280px; padding:8px 10px; border-radius:8px;
    background:rgba(14,4,6,.97); border:1px solid var(--gold-dim); color:var(--ink-dim); font:12px/1.5 var(--sans);
    box-shadow:0 8px 24px rgba(0,0,0,.6); }
  #costTip b{ color:var(--ink); }
</style></head>
<body class="stmode">
<canvas id="city" aria-hidden="true"></canvas>
<header>
  <h1><span class="mark">&#10086;</span> Blood on the Clocktower</h1>
  <div id="hdrctl"></div>
  <span class="status" id="status"></span>
  <button id="costBtn" title="Game cost (C)" aria-label="Game cost">$0.00</button>
  <button id="ttsBtn" title="Voice narration (ElevenLabs)" aria-label="Toggle voice narration">&#128266;</button>
  <input type="range" id="ttsVol" min="0" max="100" step="1" value="100" title="Voice volume" aria-label="Voice volume"
         style="width:84px;accent-color:var(--gold);cursor:pointer;margin:0 6px 0 -2px;vertical-align:middle">
  <button id="settingsBtn" title="Keybinds &amp; settings" aria-label="Keybinds and settings">&#9881;</button>
  <a class="ccc" href="https://bloodontheclocktower.com" target="_blank" rel="noopener" title="Character art & data are property of The Pandemonium Institute, used under the Community Content Policy"><img src="/assets/ccc.png" alt="Community Content"></a>
</header>
<div id="settingsPanel">
  <h3>Keybinds</h3>
  <ul>
    <li><b>1</b> Seat manager</li>
    <li><b>5</b> Bag builder</li>
    <li><b>P</b> Whispers</li>
    <li><b>C</b> Game cost</li>
    <li><b>H</b> Hide all UI (3D backdrop only)</li>
    <li><b>hold N</b> Advance night / day</li>
    <li><b>hold G</b> End the game</li>
    <li><b>Esc</b> Close panels</li>
    <li><b>FPS</b> <span id="fpsStat">UI &mdash; &middot; 3D &mdash;</span></li>
  </ul>
  <label id="ttsRow" style="display:flex;gap:9px;align-items:center;cursor:pointer;margin-top:9px;padding-top:8px;border-top:1px solid var(--edge);color:var(--ink-dim);font-size:12.5px">
    <input type="checkbox" id="ttsToggle" style="accent-color:var(--gold);cursor:pointer">
    <span>Voice narration <span style="color:var(--faint)">(ElevenLabs — each model its own voice)</span></span>
  </label>
  <label style="display:flex;gap:9px;align-items:center;margin-top:8px;color:var(--ink-dim);font-size:12.5px">
    <span>Background</span>
    <select id="bgFps" style="background:#180a0e;color:var(--gold);border:1px solid var(--gold-dim);border-radius:6px;padding:2px 4px;cursor:pointer">
      <option value="60">Smooth (60 fps)</option><option value="30">Balanced (30 fps)</option>
      <option value="15">Light (15 fps)</option><option value="0">Paused</option>
    </select>
  </label>
  <label style="display:flex;gap:9px;align-items:center;margin-top:8px;color:var(--ink-dim);font-size:12.5px">
    <span>Glass</span>
    <select id="glassMode" style="background:#180a0e;color:var(--gold);border:1px solid var(--gold-dim);border-radius:6px;padding:2px 4px;cursor:pointer">
      <option value="full">Full (lens)</option><option value="light">Light (blur only)</option><option value="off">Off (solid)</option>
    </select>
  </label>
  <div class="hint">Click a seat → AI turn · right-click a seat to manage. Use the &lsaquo;&nbsp;&rsaquo; tabs at the screen edges to collapse the side panels.</div>
</div>
<button id="lcolToggle" class="coltoggle" title="Collapse / expand the log panel" aria-label="Toggle left panel">&lsaquo;</button>
<button id="rcolToggle" class="coltoggle" title="Collapse / expand the reference panel" aria-label="Toggle right panel">&rsaquo;</button>
<main>
  <div id="ref"><div class="tabs"><button class="tab active" data-t="script">Full script</button><button class="tab" data-t="first">First night</button><button class="tab" data-t="other">Other nights</button></div><div class="body" id="refbody"><span class="muted">Loading reference...</span></div></div>
  <div id="square"><svg id="mandala" width="440" height="440" viewBox="0 0 440 440"></svg><svg id="ticks"></svg><svg id="hands"></svg><div id="embers"></div><canvas id="firecanvas"></canvas><canvas id="raincanvas"></canvas><div id="lightning"></div><div id="circle"></div><div id="rmfly"></div><div id="bubbles"></div><div class="hub" id="hub"></div><div id="bluffbar"></div><div id="daybox"></div><div id="phasehold"><span>Hold to change phase</span><div class="track"><div class="fill"></div></div></div><div id="shotbar"></div><div id="nombar"></div></div>
  <div id="logcol"><div id="log"></div><div id="stpub"><textarea id="stpubText" rows="1" placeholder="Speak to the table…"></textarea><button class="btn" id="stpubSend">Post</button></div></div>
</main>
<div id="thinkbar"></div>
<div id="overlay"></div>
<div id="dayflow"></div>
<div id="chat"><div id="chatHead"></div><div id="chatBody"></div><div id="chatSeatLog"></div><div id="chatInput"><textarea id="chatText" rows="2" placeholder="Message this player privately…"></textarea><button class="btn" id="chatSend">Send</button></div></div>
<!-- Three.js is no longer loaded on the main thread — the 3D backdrop runs entirely in
     /assets/city3d.worker.js, which importScripts() three.min.js off the main thread. -->
<script>
const $=s=>document.querySelector(s);
const circleEl=$('#circle'), hubEl=$('#hub'), logEl=$('#log'), statusEl=$('#status'), overlay=$('#overlay'), squareEl=$('#square');
const bluffbarEl=$('#bluffbar'), dayboxEl=$('#daybox'), nombarEl=$('#nombar'), shotbarEl=$('#shotbar'), handsEl=$('#hands'), ticksEl=$('#ticks'), phaseHoldEl=$('#phasehold');
// Hour ticks for the clock face — 12 marks, majors at 12/3/6/9. Drawn in px at
// the live token ring by layoutCircle, in the #ticks SVG (z 1) so they sit IN
// FRONT of the gear train but behind the tokens. Replaces the old 3D dial
// markers (which lived behind the 2D gears and couldn't be layered over them).
function drawTicks(cx, cy, R, sc){
  if(!ticksEl) return;
  // Sit the ticks on the gear-tip ring (~0.8R): the gears reach ~0.68R and the
  // player tokens ring the outside, so this is the band where a tick lands ON
  // the gears (proving they're behind it) while staying clear of the tokens.
  const rOuter = R * 0.82;
  let out='';
  for(let i=0;i<12;i++){
    const maj = (i%3===0);
    const w = (maj?5.5:3.2)*sc, len = maj ? R*0.075 : R*0.048;
    const x = cx - w/2, y = cy - rOuter;             // a vertical bar at 12 o'clock...
    out += `<rect class="tick${maj?' maj':''}" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${w.toFixed(1)}" height="${len.toFixed(1)}" rx="${(w*0.4).toFixed(1)}" `
         + `transform="rotate(${i*30} ${cx.toFixed(1)} ${cy.toFixed(1)})"/>`;   // ...rotated into place
  }
  ticksEl.innerHTML = out;
}
// ---- The dial is a real gear train, not gear-ish decoration. Meshing is genuine:
//   · every wheel shares one module (tooth size), the only way teeth can interlock;
//   · a satellite sits at exactly rPitch(main)+rPitch(sat) — the meshing centre distance;
//   · its bearing off the main wheel is a whole multiple of the main's tooth pitch, so a tooth
//     always points at it, and the satellite is phased so a GAP faces back — tooth into gap;
//   · periods are ratioed T_sat = T_main * N_sat/N_main and reversed, so they stay meshed for
//     ever rather than drifting apart after a few minutes.
const DIAL_C=220, DIAL_M=6;                    // dial centre in viewBox units, and the gear module
function gearPath(cx,cy,m,N,phase){
  const rp=m*N/2, ro=rp+m, rr=rp-1.25*m, step=2*Math.PI/N;   // pitch / addendum / dedendum radii
  const P=(a,r)=>`${(cx+r*Math.cos(a)).toFixed(2)},${(cy+r*Math.sin(a)).toFixed(2)}`;
  let d='';
  for(let i=0;i<N;i++){ const a=phase+i*step;                // one tooth centred on each step
    d+=(i?'L':'M')+P(a-step*.30,rr)+'L'+P(a-step*.16,ro)     // flank up
       +'L'+P(a+step*.16,ro)+'L'+P(a+step*.30,rr);           // tip, then flank down (root arcs implicitly)
  }
  return d+'Z';
}
(function buildDial(){
  const man=$('#mandala'); if(!man) return;
  // linear = a smooth continuous turn, no per-second stepping. Note there is deliberately NO
  // animation-delay here: delay counts from when the animation starts (first style resolution), not
  // from when this line read the clock, so using it to phase-pin was always a guess. syncGears()
  // sets each animation's currentTime from the epoch instead — exact, and self-correcting each tick.
  const tick=_=>`animation-timing-function:linear`;
  // The MAIN wheel now turns at the second hand's own rate: 60s per revolution, 6 deg/sec, the same
  // sweep. A meshed train can only pin ONE wheel to a given rate — the satellites are geared to the
  // main wheel, so they MUST turn faster in proportion to their tooth count (24/N), and there is no
  // way around that without breaking the meshing (equal rates would need equal sizes). So the three
  // satellites run at MAIN_T*N/24 = 30s, 20s, 15s — visibly quicker, which is what a smaller cog on
  // a shared train does. The turn is smooth now, not stepped; only the main wheel matches the second
  // hand's full rate, the satellites being geared off it.
  const MAIN_N=24, MAIN_T=60, stepM=2*Math.PI/MAIN_N, rpM=DIAL_M*MAIN_N/2;
  const sats=[{N:12,k:-4},{N:8,k:10},{N:6,k:5}];   // k = bearing in whole main-gear tooth pitches
  let g=`<path class="gear" data-t="${MAIN_T}" d="${gearPath(DIAL_C,DIAL_C,DIAL_M,MAIN_N,0)}" `
       +`style="transform-origin:${DIAL_C}px ${DIAL_C}px;animation-duration:${MAIN_T}s;${tick(MAIN_T)}"/>`
       // Centre pinion: a small wheel on the SAME arbor as the main one — same centre, same period,
       // same direction. It isn't meshed to it, it's fixed to it, like a clock's centre arbor, so
       // their relative angle never changes. Its tooth count is MAIN_N/2 and its phase is 0, which
       // parks every pinion tooth on every second tooth of the main wheel and keeps it there — the
       // thing that actually makes the eye read the two as one rigid part rather than two gears.
       +`<path class="gear" data-t="${MAIN_T}" d="${gearPath(DIAL_C,DIAL_C,2.5,MAIN_N/2,0)}" `
       +`style="transform-origin:${DIAL_C}px ${DIAL_C}px;animation-duration:${MAIN_T}s;${tick(MAIN_T)}"/>`;
  for(const s of sats){
    const phi=s.k*stepM, rpS=DIAL_M*s.N/2, dist=rpM+rpS;
    const cx=DIAL_C+dist*Math.cos(phi), cy=DIAL_C+dist*Math.sin(phi);
    const stepS=2*Math.PI/s.N, phase=phi+Math.PI-0.5*stepS;   // gap, not tooth, faces the main wheel
    const T=MAIN_T*s.N/MAIN_N;
    g+=`<path class="gear" data-t="${T}" d="${gearPath(cx,cy,DIAL_M,s.N,phase)}" `
      +`style="transform-origin:${cx.toFixed(1)}px ${cy.toFixed(1)}px;animation-duration:${T}s;${tick(T)};animation-name:dialSpinRev"/>`
      ;
  }
  // (No tick ring. At r=196 units it rendered ~16-25px OUTSIDE the token circle at every board size,
  // so #square always clipped it and only stray arcs survived in the corners. The gear train is the
  // dial now; a ring would have to live inside the tokens to be worth having.)
  man.innerHTML=g;
})();

// Scatter the embers once. Negative delays start each one mid-flight, so the board is already
// alive on load instead of waiting ~20s for the first to climb into view.
(function seedEmbers(){
  const host=$('#embers'); if(!host) return;
  for(let i=0;i<120;i++){
    const e=document.createElement('i'), dur=11+Math.random()*22, sz=(1.2+Math.random()*3.6).toFixed(1);
    e.style.cssText=`left:${(Math.random()*100).toFixed(1)}%;width:${sz}px;height:${sz}px;`
      +`--dx:${(Math.random()*90-45).toFixed(0)}px;`
      +`animation-duration:${dur.toFixed(1)}s;animation-delay:${(-Math.random()*dur).toFixed(1)}s;`;
    host.appendChild(e);
  }
})();
// ==== 3D CITY BACKDROP — runs entirely in a Web Worker via OffscreenCanvas, so the
// main thread stays free for a smooth 60fps 2D UI. All the scene code now lives in
// /assets/city3d.worker.js; here we just hand it the canvas and feed it DOM state. ====
(function initCityWorker(){
  var canvas = document.getElementById('city');
  if (!canvas) return;
  if (!canvas.transferControlToOffscreen || typeof Worker === 'undefined' || typeof OffscreenCanvas === 'undefined') {
    console.warn('OffscreenCanvas/Worker unsupported — 3D backdrop skipped (board unaffected)');
    return;
  }
  var worker, off;
  // Carry the page's own cache-buster onto the worker URL. Without it the browser happily
  // reuses a cached worker script while the page reloads fresh — so backdrop edits appeared
  // to do nothing, and worse, looked "verified" against stale code.
  // ?v= is the worker file's modification time (filled in by the server), so an edited city is
  // never served from the browser's cache — it once kept running an old copy after a change.
  try { worker = new Worker('/assets/city3d.worker.js?v=__CITY_V__' + (location.search ? '&' + location.search.slice(1) : '')); }
  catch (e) { console.error('city worker failed to start — backdrop disabled', e); return; }
  function night(){ return document.body.classList.contains('night') ? 1 : 0; }

  function dpr(){ return Math.min(window.devicePixelRatio || 1, 1.0); }
  worker.onmessage = function(e){
    var d = e.data || {};
    if (d.type === 'shown') { canvas.classList.add('on'); }
    else if (d.type === 'error') { console.error('city worker error —', d.message); }
    else if (d.type === 'log') { (d.level === 'error' || d.level === 'uncaught' ? console.error : console.warn)('city worker:', d.text); }
  };
  try { off = canvas.transferControlToOffscreen(); }
  catch (e) { console.error('transferControlToOffscreen failed — backdrop disabled', e); return; }
  var bgFps=30; try{ var f=parseInt(localStorage.getItem('botc.bgfps'),10); if([0,15,30,60].indexOf(f)>=0) bgFps=f; }catch(e){}
  // Which city to build: the futuristic one under the Glass theme (Full or Light), the gothic one
  // under Off. Same rule as lgMode() further down, which can't be called yet at this point.
  var cityFuture=(function(){ try{ var gm=localStorage.getItem('botc.glass'); if(gm==='off') return false; if(gm==='full'||gm==='light') return true; }catch(e){}
    return !(window.matchMedia && matchMedia('(prefers-reduced-transparency: reduce)').matches); })();
  window.__cityFuture=cityFuture;
  worker.postMessage({ type:'init', canvas: off, w: innerWidth, h: innerHeight, dpr: dpr(),
                       night: night(), dread: 0, boardGeo: window.__boardGeo || null, bloom: true, fps: bgFps, future: cityFuture }, [off]);
  window.__bgFps=bgFps;
  // Feed DOM-state changes to the worker on a light 10Hz poll (off the render path).
  var lW=innerWidth, lH=innerHeight, lN=night(), lHid=document.hidden, lBG=window.__boardGeo || null;
  setInterval(function(){
    var w=innerWidth, h=innerHeight, n=night(), hid=document.hidden, bg=window.__boardGeo || null;
    var m={ type:'env' }, dirty=false;
    if (w!==lW || h!==lH) { m.w=w; m.h=h; m.dpr=dpr(); lW=w; lH=h; dirty=true; }
    if (n!==lN) { m.night=n; lN=n; dirty=true; }
    if (hid!==lHid) { m.hidden=hid; lHid=hid; dirty=true; }
    if (bg && bg!==lBG) { m.boardGeo=bg; lBG=bg; dirty=true; }
    if (dirty) worker.postMessage(m);
  }, 100);
  window.__cityWorker = worker;
})();

// ---- Right-click a bluff, then right-click a player, to note what they're claiming to be --------
// Same two-beat shape as arming a nomination, and for the same reason: dragging was a headache.
// Right-click the bluff to arm it, right-click the PLAYER's square (not their token) to place it.
// Right-clicking the armed bluff again — or Escape — puts it down.
// Only evil seats take one: a bluff is a lie an evil player tells, so a good seat isn't a target and
// never lights up.
let bluffPending=null;   // index of the armed bluff in the bar; null when nothing is armed
// All three bluffs chosen — counting the bar AND any already handed out, so it stays true once a
// bluff has been passed to a player (which empties its bar slot). You can only start handing bluffs
// out once the full set is decided.
function bluffsDecided(){ return bluffs.filter(Boolean).length + reminderTokens.filter(t=>t.kind==='bluff').length >= 3; }
function bluffPick(i){
  if(!dealt || revealMode || !bluffs[i]) return;      // an empty slot has nothing to arm
  if(!bluffsDecided()) return;                        // choose all three before handing any out
  bluffPending = (bluffPending===i) ? null : i;
  document.body.classList.toggle('bluff-arm', bluffPending!==null);
  renderCorners();
}
function cancelBluff(){
  if(bluffPending===null) return;
  bluffPending=null; document.body.classList.remove('bluff-arm'); renderCorners();
}
function placeBluff(seat){
  const i=bluffPending, cid=bluffs[i];
  if(cid==null){ cancelBluff(); return; }
  if(String((seats[seat]||{}).alignment||'').toLowerCase()!=='evil') return;   // only evil players bluff
  bluffPending=null; document.body.classList.remove('bluff-arm');
  const from=bluffSlotPos(i), to=chipAnchor(seat, reminderTokens.filter(t=>t.seat===seat).length);
  if(from && to){
    // It MOVES: no summoning flip, no spin — it's already a token, it just travels. The server drops
    // it from the bar on the echo (~20ms), so it isn't in two places at once for any visible time.
    flyingRm={seat, token:nameOf(cid), character:cid};
    mkFlyer(nameOf(cid), cid, 'moving bluff', from, to, `--fly:${RM_TRAVEL_MS}ms;--flydelay:0ms`, RM_TRAVEL_MS);
    clearTimeout(flyT);
    flyT=setTimeout(()=>{ flyingRm=null; layoutCircle(); }, RM_TRAVEL_MS);
  }
  op({op:'add_reminder', seat, token:nameOf(cid), character:cid, kind:'bluff'});
  renderCorners();
}
bluffbarEl.addEventListener('contextmenu',e=>{
  const b=e.target.closest('[data-bluff]'); if(!b) return;
  e.preventDefault(); bluffPick(+b.dataset.bluff);
});
// Where a bar slot sits, in #square's coordinates — #rmfly is inset:0 of #square, so a flyer can be
// handed these directly. Measured rather than computed: the bar is laid out by flexbox, not geometry.
function bluffSlotPos(i){
  const el=bluffbarEl.querySelector(`[data-bluff="${i}"]`); if(!el) return null;
  const r=el.getBoundingClientRect(), sq=squareEl.getBoundingClientRect();
  if(!r.width) return null;
  return { x:r.left+r.width/2-sq.left, y:r.top+r.height/2-sq.top };
}

bluffbarEl.addEventListener('click',e=>{ const b=e.target.closest('[data-bluff]'); if(!b) return; const i=+b.dataset.bluff;
  // A demon bluffs a GOOD character that isn't in the game and isn't already one of its other
  // bluffs — so evil roles, anything dealt to a seat, and the bluffs already taken are all greyed.
  const inPlay=charsInPlay(), taken=new Set(bluffs.filter(Boolean));
  pickRole('Set demon bluff '+(i+1),
    cid=>{ const arr=bluffs.slice(); arr[i]=cid; op({op:'set_bluffs',bluffs:arr.filter(Boolean)}); },
    r=> (r.team==='minion' || r.team==='demon') ? 'evil' : inPlay.has(r.id) ? 'in play' : taken.has(r.id) ? 'already a bluff' : false,
    null, {tokens:true}); });
const MODELS=['Red','Orange','Yellow','Green','Cyan','Blue','Purple','Magenta','GPT-6.2 Sol','GPT-6.1 Terra','Claude Sonnet 5.5','Claude Opus 5.5','Claude Fable 5.2','Gemini 3.8 Flash','Gemini 3.1 Pro (Preview)','DeepSeek V4 Pro 0813','Kimi K3.1 Pro','Muse Spark 1.3','GLM 5.3','Grok 4.7','GPT-6.2 Astra','Muse Wonder','Qwen4 Max'];
// Default: the 8 rainbow seats (the cheap rainbow model). The ST can change seats/count, or
// pick a preset lineup, in the seat manager (key 1).
let seatSetup=['Red','Orange','Yellow','Green','Cyan','Blue','Purple','Magenta'];
// Lineups one click away in the seat manager. Built-ins are fixed; the ST's own are saved in
// localStorage ('botc.presets') as [{name, seats:[...]}], so they survive reloads and restarts.
const BUILTIN_PRESETS=[
  {name:'Rainbow 8', seats:['Red','Orange','Yellow','Green','Cyan','Blue','Purple','Magenta']},
  {name:'Turing 8', seats:['GPT-6.2 Sol','GPT-6.1 Terra','Claude Sonnet 5.5','Claude Opus 5.5','Gemini 3.8 Flash','Gemini 3.1 Pro (Preview)','Kimi K3.1 Pro','Grok 4.7']},
  {name:'Every model', seats:MODELS.slice(8)},
];
function loadPresets(){
  try{ const a=JSON.parse(localStorage.getItem('botc.presets')||'[]');
       return Array.isArray(a) ? a.filter(p=>p && typeof p.name==='string' && Array.isArray(p.seats)
                                        && p.seats.length>=5 && p.seats.length<=15 && p.seats.every(s=>MODELS.includes(s))) : []; }
  catch(e){ return []; }
}
function savePresets(a){ try{ localStorage.setItem('botc.presets', JSON.stringify(a)); }catch(e){} }
const DIST={5:[3,0,1,1],6:[3,1,1,1],7:[5,0,1,1],8:[5,1,1,1],9:[5,2,1,1],10:[7,0,2,1],11:[7,1,2,1],12:[7,2,2,1],13:[9,0,3,1],14:[9,1,3,1],15:[9,2,3,1]};
const TEAMS=['townsfolk','outsider','minion','demon'];
const TCOL={townsfolk:'#6ba0e0',outsider:'#3fd6bf',minion:'#e2761d',demon:'#e8604f'};
// Darker team colours for the curved name printed on the light parchment token (readability).
const TXTCOL={townsfolk:'#204a80',outsider:'#0b6151',minion:'#8a430a',demon:'#961c11'};
// Short aliases — mirrors ROSTER_ALIAS in botc_server.py. Used where the full product names are
// too long to be readable, e.g. the nomination bar.
// The server's ROSTER_ALIAS is merged over this, so retired names (older saves) shorten too.
const ALIAS=Object.assign({'Red':'Red','Orange':'Orange','Yellow':'Yellow','Green':'Green','Cyan':'Cyan','Blue':'Blue','Purple':'Purple','Magenta':'Magenta','GPT-6.2 Sol':'Sol','GPT-6.1 Terra':'Terra','Claude Sonnet 5.5':'Sonnet','Claude Opus 5.5':'Opus','Claude Fable 5.2':'Fable','Gemini 3.8 Flash':'Flash','Gemini 3.1 Pro (Preview)':'Pro','DeepSeek V4 Pro 0813':'DeepSeek','Kimi K3.1 Pro':'Kimi','Muse Spark 1.3':'Spark','GLM 5.3':'GLM','Grok 4.7':'Grok','GPT-6.2 Astra':'Astra','Muse Wonder':'Wonder','Qwen4 Max':'Qwen'}, __ROSTER_ALIAS__);
const aliasOf=nm=>ALIAS[nm]||nm||'?';
const LOGO={'Red':'__RAINBOW_LOGO__','Orange':'__RAINBOW_LOGO__','Yellow':'__RAINBOW_LOGO__','Green':'__RAINBOW_LOGO__','Cyan':'__RAINBOW_LOGO__','Blue':'__RAINBOW_LOGO__','Purple':'__RAINBOW_LOGO__','Magenta':'__RAINBOW_LOGO__','GPT-6.2 Sol':'gpt','GPT-6.1 Terra':'gpt','Claude Sonnet 5.5':'claude','Claude Opus 5.5':'claude','Claude Fable 5.2':'claude','Gemini 3.8 Flash':'gemini','Gemini 3.1 Pro (Preview)':'gemini','DeepSeek V4 Pro 0813':'deepseek','Kimi K3.1 Pro':'kimi','GLM 5.3':'glm','Grok 4.7':'grok','Muse Spark 1.3':'llama','GPT-6.2 Astra':'gpt','Muse Wonder':'llama','Qwen4 Max':'qwen'};
// Per-model accent colours (brand-tuned).
const COLOR={'Red':'#e6314a','Orange':'#ef7f1a','Yellow':'#e3c317','Green':'#3aad4e','Cyan':'#17aebc','Blue':'#3070d4','Purple':'#8b3fd4','Magenta':'#d6339c','GPT-6.2 Sol':'#ffffff','GPT-6.1 Terra':'#ffd23b','Claude Sonnet 5.5':'#b5651d','Claude Opus 5.5':'#ff6200','Claude Fable 5.2':'#ef6a4d','Gemini 3.8 Flash':'#4285F4','Gemini 3.1 Pro (Preview)':'#111d52','DeepSeek V4 Pro 0813':'#adefff','Kimi K3.1 Pro':'#37c24a','GLM 5.3':'#6d2342','Grok 4.7':'#000000','Muse Spark 1.3':'#e93ae9','GPT-6.2 Astra':'#b19cff','Muse Wonder':'#0866ff','Qwen4 Max':'#615ced'};
const colorOf=m=>COLOR[m]||'#7a5a3a';
// CSS filter applied to specific provider logos (e.g. render the Claude mark near-white).
const LOGOFILTER={claude:'saturate(0.68) brightness(1.24)', glm:'brightness(0)'};
// Nametag text colour — usually the model colour, but overridden where that colour is unreadable on the dark panel.
const LABELCOL={'Grok 4.7':'#ffffff','Gemini 3.1 Pro (Preview)':'#6f8ae0','GLM 5.3':'#c46a86'};
const labelColorOf=m=>LABELCOL[m]||colorOf(m);
// Symmetrical idle ornament for the town-square centre (concentric circles + diamonds).
let seats={}, grimoire=null, refData=null, reminderTokens=[], bluffs=[], redHerring=null, tokensAvail=[], lastPhase={phase:''};
let revealMode=false, revealVictor=null, dealt=false, refTab='script'; const revealed=new Set();
let victorShown=false;   // the winner is known at 'G' but only ANNOUNCED once every seat is turned
let gameWinner=null;               // 'GOOD' | 'EVIL' if a winner was ever recorded (legacy/server path)
let postgame=false;                // the game has ended (hold G): Grimoire revealed, seats give post-game comments
const postgameComments={};         // seat -> its post-game comment (cached so re-clicking doesn't regenerate)
function isEnded(){ return postgame || !!gameWinner; }
let talkThreads={}, talkOrder=[];  // private model↔model whispers, keyed by thread id, for the viewer
let talkTurnLines=new Set();        // "day:turn" keys already given a clickable line in the public log
let startedThisSession=false, pendingResume=null;  // a fresh open shows setup; a prior game on the server is offered as "Resume", not auto-started
const thinkingSeats=new Map();     // seat -> what its in-flight model call is doing (speak/pick/talk/vote)
const THINK_LABEL={speak:'thinking what to say', talk:'writing a whisper',
                   vote:'deciding their vote', nominate:'deciding whether to nominate'};
let pendingAnim={}, dealFlag=false, settleT=0, clearT=0;  // one-shot token animations keyed by seat; dealFlag = the deal spin is in flight; settleT = post-flip re-render; clearT = post-reveal auto-clear
let bluffAnim={}, bluffSettleT=0;  // one-shot spin for a bluff token when it's (re)selected; bluffSettleT = its post-spin settle
// Animation lengths, mirrored from the CSS. The settle re-renders below MUST outlast these or they
// cut the animation off mid-spin — keep them in step with the .anim-* rules.
const FLIP_MS=900, DEAL_MS=2400, DEAL_STAGGER_MS=380, DEAL_TEAM_GAP_MS=450, SETTLE_PAD_MS=90;
// Vote sweep: 0.5s per character, split into an eased hop to the next seat and a short hold on it.
// The hold is what makes it read as a clock ticking round rather than a smooth pan; the easing is
// what keeps the hop organic. SWEEP_TRAVEL_MS is fed to CSS as --step and is also the delay before
// the vote is counted, so the count still lands exactly as the hand arrives.
const SWEEP_MS=500, SWEEP_TRAVEL_MS=330, SWEEP_PAUSE_MS=SWEEP_MS-SWEEP_TRAVEL_MS;
let aiPhase={running:false, label:''};   // a long-running AI day phase (whispers / discussion)
let nomination=null;               // {nominator, nominee, votes:Set<seat>, running, runTally} — the live nomination, or null
let blockSeat=null, blockVotes=0;  // who is currently on the block, and the vote count that put them there
let nomPending=null;               // seat armed as nominator (right-clicked their square); next right-click picks the nominee
let geo={cx:0,cy:0,R:0,TOK:0,ids:[],n:0};  // live circle geometry, published by layoutCircle so the clock hands can aim

// Which characters the Storyteller must actually run tonight: the true tokens on
// seats PLUS believed tokens (a Drunk still gets woken as the role they think
// they are).  Returns null before a deal, so nothing greys out during setup.
function inPlayInfo(){
  if(!dealt) return null;
  const ids=new Set(); let hasMinion=false, hasDemon=false;
  Object.values(seats).forEach(s=>{
    if(s.character){ ids.add(s.character); const tm=teamOf(s.character); if(tm==='minion')hasMinion=true; if(tm==='demon')hasDemon=true; }
    if(s.believed) ids.add(s.believed);
  });
  return {ids,hasMinion,hasDemon};
}

function esc(s){ return String(s==null?'':s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
function roleOf(cid){ return refData?refData.script.find(x=>x.id===cid):null; }
function nameOf(cid){ const r=roleOf(cid); return r?r.name:(cid||'?'); }
function teamOf(cid){ const r=roleOf(cid); return r?r.team:'townsfolk'; }
// Character art is alignment-tinted: _g (good, blue) and _e (evil, red).
const naturalAlign=cid=>(teamOf(cid)==='minion'||teamOf(cid)==='demon')?'e':'g';
const ICON=(cid,align)=>cid?('/assets/'+cid+'_'+(align||naturalAlign(cid))+'.webp'):'';

async function op(body){ const r=await fetch('/st/op',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}); if(!r.ok){ const e=await r.json(); statusEl.textContent='error: '+(e.error||r.status); } }

function syncSetupSeats(){ seats={}; seatSetup.forEach((m,i)=>seats[i]={name:m,character:null,believed:null,alive:true,is_ghost:false,ghost_vote:true}); dealt=false; squareEl.classList.remove('dealt'); layoutCircle(); renderHub(null); }

// After the Grim reveal finishes (victor shown), fade every token away and reset the
// grimoire to an empty table — same seats/models, no characters — ready to re-deal.
function clearGrim(){
  if(!dealt) return;
  squareEl.classList.add('clearing');
  setTimeout(()=>{
    squareEl.classList.remove('clearing');
    revealMode=false; revealed.clear(); revealVictor=null; document.body.classList.remove('reveal');
    fireworksStop(); const _fc2=$('#firecanvas'); if(_fc2) _fc2.classList.remove('on');
    Object.values(seats).forEach(s=>{ s.character=null; s.believed=null; s.alive=true; s.is_ghost=false; s.ghost_vote=true; delete s.alignment; });
    reminderTokens=[]; bluffs=[]; redHerring=null; pendingAnim={}; liveAnim={}; nomination=null; nomPending=null; blockSeat=null; blockVotes=0;
    clearTimeout(flyT); flyingRm=null; $('#rmfly').innerHTML='';   // a stale flyingRm would hide a chip for good
    dealt=false; squareEl.classList.remove('dealt');
    layoutCircle(); renderHub(null);
  }, 820);
}

// Endgame fire — a canvas particle system with ADDITIVE blending (globalCompositeOperation:'lighter'),
// the standard technique for HTML fire. Overlapping translucent embers add their light: dense at the
// burning corners it stacks to a white-hot core, thinning to orange then red as particles rise and
// spread. Intensity ramps with how few players remain — the first flames appear VERY quietly at 7
// alive and build to fully ablaze by final 3: 0.08 + (7-alive)/4*0.92 = 0.08 / 0.31 / 0.54 / 0.77 / 1
// at 7 / 6 / 5 / 4 / 3 alive (nothing above 7). More fire => more
// sparks (quadratic). The four corners emit particles that drift toward the centre, curling upward on
// buoyancy — flames encroaching inward. Only runs while something is burning.
let fireCtx=null, fireParts=[], fireRAF=0, fireInten=0, fireW=0, fireH=0, fireLast=0, fireSpr=null, fireSprk=null, fireSmoke=null;
// ---- Victory fireworks — the fire canvas, long dormant, gets a second job. --------------
// Launched when the winner is called; tinted the winning side's colour (GOOD blue / EVIL
// red). Rockets rise from the bottom, burst into gravity-bent sparks, trails fade via a
// destination-out wash. Runs its own rAF only while active; fireworksStop() fully clears.
let fwRAF=0, fwLast=0, fwPal=null, fwCtx2=null; const fwRockets=[], fwSparks=[];
const FW_PALS={ good:['#8ec2ff','#5b9bf0','#dcecff','#3f7fd6'], evil:['#ffb0a0','#e8503f','#ffd9c8','#d43a2a'] };
// Fireworks live in the 3D city when the backdrop is up: real bursts over the skyline,
// occluded by towers as the camera orbits and lit by the bloom pass. The 2D canvas below is
// only a fallback for when the worker isn't running (no WebGL / OffscreenCanvas).
function fireworksStart(side){
  const s=(side==='evil'?'evil':'good');
  if(window.__cityWorker){ window.__cityWorker.postMessage({type:'fireworks', on:true, side:s}); return; }
  const cv=$('#firecanvas'); if(!cv) return;
  fwPal=FW_PALS[side]||FW_PALS.good;
  if(cv.width!==innerWidth||cv.height!==innerHeight){ cv.width=innerWidth; cv.height=innerHeight; }
  fwCtx2=cv.getContext('2d');
  if(!fwRAF){ fwLast=0; fwRAF=requestAnimationFrame(fwTick); }
}
function fireworksStop(){
  if(window.__cityWorker) window.__cityWorker.postMessage({type:'fireworks', on:false, clear:true});
  fwRockets.length=0; fwSparks.length=0; fwPal=null;
  if(fwRAF){ cancelAnimationFrame(fwRAF); fwRAF=0; }
  const cv=$('#firecanvas'); if(cv&&fwCtx2) fwCtx2.clearRect(0,0,cv.width,cv.height);
}
function fwTick(ts){
  fwRAF=requestAnimationFrame(fwTick);
  if(!fwLast){ fwLast=ts; return; }
  const dt=Math.min(0.05,(ts-fwLast)/1000); fwLast=ts;
  const cv=$('#firecanvas'); if(!cv||!fwPal) return;
  const W=cv.width, H=cv.height, g=fwCtx2;
  g.globalCompositeOperation='destination-out'; g.fillStyle='rgba(0,0,0,0.16)'; g.fillRect(0,0,W,H);
  g.globalCompositeOperation='lighter';
  if(Math.random()<dt*1.5) fwRockets.push({x:W*(0.10+0.80*Math.random()), y:H+6,
    vx:(Math.random()-0.5)*70, vy:-H*(0.55+0.35*Math.random()), fuse:0.8+Math.random()*0.5,
    c:fwPal[(Math.random()*fwPal.length)|0]});
  for(let i=fwRockets.length-1;i>=0;i--){ const r=fwRockets[i];
    r.x+=r.vx*dt; r.y+=r.vy*dt; r.vy+=H*0.30*dt; r.fuse-=dt;
    g.fillStyle=r.c; g.fillRect(r.x-1.5, r.y-5, 3, 9);
    if(r.fuse<=0 || r.vy>-40){
      const n=48+((Math.random()*42)|0);
      for(let k=0;k<n;k++){ const a=Math.PI*2*k/n+Math.random()*0.25, sp=H*(0.10+0.22*Math.random());
        fwSparks.push({x:r.x, y:r.y, vx:Math.cos(a)*sp, vy:Math.sin(a)*sp,
                       life:0.9+Math.random()*0.8, age:0, c:fwPal[(Math.random()*fwPal.length)|0]}); }
      fwRockets.splice(i,1);
    }
  }
  for(let i=fwSparks.length-1;i>=0;i--){ const p=fwSparks[i];
    p.age+=dt; if(p.age>=p.life){ fwSparks.splice(i,1); continue; }
    p.vy+=H*0.13*dt; p.vx*=(1-0.6*dt); p.vy*=(1-0.25*dt);
    p.x+=p.vx*dt; p.y+=p.vy*dt;
    g.globalAlpha=1-p.age/p.life; g.fillStyle=p.c; g.fillRect(p.x-1.5, p.y-1.5, 3, 3);
  }
  g.globalAlpha=1; g.globalCompositeOperation='source-over';
}
// Fire/smoke/embers are permanently OFF (the F toggle was removed).
let fireEnabled = false;
function applyFirePref(){ document.body.classList.toggle('nofire', !fireEnabled); }
applyFirePref();
// Rain + lightning: later, deadlier nights turn stormy. Rain intensity tracks
// nothing at present (dread, its only driver, was removed); lightning
// flashes ride on top once the storm is heavy. Own canvas + RAF, gated so it
// costs nothing on calm/day boards.
let rainCtx=null, rainDrops=[], rainRAF=0, rainInten=0, rainW=0, rainH=0, rainLast=0, lightNext=0;
function fireSprite(kind){                          // pre-rendered soft puff, drawn per particle (cheap)
  const c=document.createElement('canvas'); c.width=c.height=64; const x=c.getContext('2d');
  const g=x.createRadialGradient(32,32,0,32,32,32);
  if(kind==='hot'){ g.addColorStop(0,'rgba(255,250,225,1)'); g.addColorStop(.4,'rgba(255,180,70,.6)'); g.addColorStop(1,'rgba(255,120,30,0)'); }
  else if(kind==='smoke'){ g.addColorStop(0,'rgba(46,42,48,.92)'); g.addColorStop(.5,'rgba(30,27,32,.44)'); g.addColorStop(1,'rgba(18,16,20,0)'); }
  else   { g.addColorStop(0,'rgba(255,236,180,.95)'); g.addColorStop(.35,'rgba(255,146,46,.5)'); g.addColorStop(.72,'rgba(206,54,18,.13)'); g.addColorStop(1,'rgba(150,20,8,0)'); }
  x.fillStyle=g; x.fillRect(0,0,64,64); return c;
}
function fireResize(){
  const cv=$('#firecanvas'); if(!cv) return;
  const dpr=Math.min(2, window.devicePixelRatio||1);
  fireW=squareEl.clientWidth; fireH=squareEl.clientHeight;
  // Only when the size changed. This runs on every board redraw, and setting a canvas's width
  // reallocates its buffer and wipes it (a one-frame flicker of the effect, every redraw).
  const tw=Math.max(1,Math.round(fireW*dpr)), th=Math.max(1,Math.round(fireH*dpr));
  if(fireCtx && cv.width===tw && cv.height===th) return;
  cv.width=tw; cv.height=th;
  cv.style.width=fireW+'px'; cv.style.height=fireH+'px';
  fireCtx=cv.getContext('2d'); fireCtx.setTransform(dpr,0,0,dpr,0,0);
}
function fireEmit(n){ return Math.floor(n)+(Math.random()<(n%1)?1:0); }
// Emitted anywhere along a side wall (dir=+1 left wall licking right, -1 right wall licking left).
// Velocity is dominantly inward; buoyancy then curls each ember upward — a wall of fire reaching in.
function fireSpawnWall(wallX,dir,inten,spark){
  const spd=(spark?150:70)*(0.55+Math.random()*0.8)*(0.7+inten*0.5);
  fireParts.push({ x:wallX+dir*Math.random()*3*inten, y:Math.random()*fireH,   // hard against the wall
    vx:dir*spd*(0.7+Math.random()*0.55), vy:(Math.random()-.5)*spd*0.45-(spark?55:26),
    age:0, life:(spark?2.9:1.05)*(0.65+Math.random()*0.7),   // sparks linger, drifting up
    size:(spark?4.5:46)*(0.55+Math.random()*0.8)*(0.55+inten*0.6), spark,
    smoke:document.body.classList.contains('night') });   // its form is fixed at birth — fire by day, smoke by night
}
function fireStep(ts){
  if(!fireCtx){ fireRAF=0; return; }
  const dt=Math.min(0.05, fireLast?(ts-fireLast)/1000:0.016); fireLast=ts;
  if(fireInten>0 && fireParts.length<2600){   // headroom for the longer-lived sparks
    for(const dir of [1,-1]){                       // +1 left wall, -1 right wall — emission scales with wall height
      const wallX=dir>0?0:fireW;
      for(let k=fireEmit(fireInten*fireH/100);k>0;k--) fireSpawnWall(wallX,dir,fireInten,false);
      for(let k=fireEmit(fireInten*fireInten*fireH/240);k>0;k--) fireSpawnWall(wallX,dir,fireInten,true);
    }
  }
  for(let i=fireParts.length-1;i>=0;i--){ const p=fireParts[i]; p.age+=dt;
    if(p.age>=p.life){ fireParts.splice(i,1); continue; }
    p.vy-=(p.spark?42:150)*dt;                                 // buoyancy: sparks drift gently, flames curl up
    p.vx+=(Math.random()-.5)*90*dt; p.vy+=(Math.random()-.5)*70*dt;   // turbulence
    p.x+=p.vx*dt; p.y+=p.vy*dt;
    if(p.y<-70){ fireParts.splice(i,1); }                      // risen off the top — stop drawing it
  }
  // Each particle keeps the form it was BORN with: fire (additive glow) or, at night, thick dark
  // smoke (bigger billowing puffs, normal compositing so overlaps build up and obscure). So on a
  // day/night flip the existing flames burn out as flames while new ones rise as smoke, and vice
  // versa — no instant swap. Composite op is set per particle since the two forms mix mid-transition.
  fireCtx.clearRect(0,0,fireW,fireH);
  for(const p of fireParts){ const f=p.age/p.life;
    if(p.smoke){
      fireCtx.globalCompositeOperation='source-over';
      fireCtx.globalAlpha=(p.spark?0.32:0.5)*Math.sin((1-f)*Math.PI);
      const sz=p.size*(p.spark?1.5:2.1)*(0.6+f*0.9);      // billow outward as it rises
      fireCtx.drawImage(fireSmoke, p.x-sz/2, p.y-sz/2, sz, sz);
    } else {
      fireCtx.globalCompositeOperation='lighter';
      fireCtx.globalAlpha=p.spark?(1-f)*0.9:Math.sin((1-f)*Math.PI)*0.55;
      const sz=p.size*(p.spark?(1-f*0.6):(0.55+f));
      fireCtx.drawImage(p.spark?fireSprk:fireSpr, p.x-sz/2, p.y-sz/2, sz, sz);
    } }
  fireCtx.globalAlpha=1; fireCtx.globalCompositeOperation='source-over';
  if(fireInten>0 || fireParts.length) fireRAF=requestAnimationFrame(fireStep);
  else { fireRAF=0; fireCtx.clearRect(0,0,fireW,fireH); }
}
function updateFire(){
  const cv=$('#firecanvas'); if(!cv) return;
  if(!fireSpr){ fireSpr=fireSprite('warm'); fireSprk=fireSprite('hot'); fireSmoke=fireSprite('smoke'); }
  fireResize();
  const alive=Object.values(seats).filter(s=>s.alive!==false).length;
  fireInten=(fireEnabled && dealt && !revealMode && geo.n) ? Math.max(0, Math.min(1, 0.08 + (7-alive)/4*0.92)) : 0;
  if(!fireEnabled && fireParts.length){ fireParts.length=0; if(fireCtx) fireCtx.clearRect(0,0,fireW,fireH); }
  document.body.classList.toggle('burning', fireInten>0);   // fades the edge vignette off the fire
  // Atmosphere signals shared by the skyline / fog / vignette. --life dims the city windows as seats
  // die. (The companion "dread" signal that also re-graded the vignette/fog/horizon is gone.)
  const total=(geo && geo.n) || Object.keys(seats).length || 0;
  const lp=(typeof lastPhase!=='undefined' && lastPhase) ? lastPhase : null;
  const dayN=(lp && lp.day) || 0, dead=Math.max(0, total-alive);
  const life=(dealt && total) ? Math.max(0, Math.min(1, alive/total)) : 1;
  // DREAD REMOVED. It scaled with deaths and day count and re-graded the entire scene —
  // vignette, fog, red horizon, storminess — which meant a small table looked colder and
  // darker than a big one at the same point in the game (a death was worth 2x as much dread
  // at 5 seats as at 8). --life (alive/total) is untouched; it only dims the city windows.
  const lifeS=life.toFixed(3);   // a root custom property: only touch it when it changes (restyles the page)
  if(lifeS!==updateFire.life){ updateFire.life=lifeS; document.documentElement.style.setProperty('--life', lifeS); }
  if(!fireRAF && (fireInten>0 || fireParts.length)){ fireLast=0; fireRAF=requestAnimationFrame(fireStep); }
  updateWeather();
}

// ---- Rain + lightning -------------------------------------------------------
// Rain/lightning machinery, currently dormant — see updateWeather. Lightning kicks in
// once rain is heavy, if something sets rainInten again. Runs on
// its own canvas/RAF, only while it's actually raining.
function rainResize(){
  const cv=$('#raincanvas'); if(!cv) return;
  const dpr=Math.min(2, window.devicePixelRatio||1);
  rainW=squareEl.clientWidth; rainH=squareEl.clientHeight;
  // Only when the size changed. This runs on every board redraw, and setting a canvas's width
  // reallocates its buffer and wipes it (a one-frame flicker of the effect, every redraw).
  const tw=Math.max(1,Math.round(rainW*dpr)), th=Math.max(1,Math.round(rainH*dpr));
  if(rainCtx && cv.width===tw && cv.height===th) return;
  cv.width=tw; cv.height=th;
  cv.style.width=rainW+'px'; cv.style.height=rainH+'px';
  rainCtx=cv.getContext('2d'); rainCtx.setTransform(dpr,0,0,dpr,0,0);
}
function lightningFlash(){
  const el=$('#lightning'); if(!el) return;
  // A hard double-strike: snap bright, fall off, a fainter second beat, fall off.
  const beat=(op,fall)=>{ el.style.transition='none'; el.style.opacity=String(op);
    requestAnimationFrame(()=>{ el.style.transition='opacity '+fall+'s ease'; el.style.opacity='0'; }); };
  beat(0.85,0.55);
  setTimeout(()=>beat(0.5,0.42), 110);
}
function rainStep(ts){
  if(!rainCtx){ rainRAF=0; return; }
  const dt=Math.min(0.05, rainLast?(ts-rainLast)/1000:0.016); rainLast=ts;
  const target=Math.round(rainInten*300);            // up to ~300 streaks
  while(rainDrops.length<target){
    rainDrops.push({ x:Math.random()*(rainW+80)-40, y:Math.random()*rainH, z:Math.random(),
                     v:(520+Math.random()*380) }); }
  rainCtx.clearRect(0,0,rainW,rainH);
  rainCtx.lineCap='round';
  for(let i=rainDrops.length-1;i>=0;i--){ const d=rainDrops[i];
    d.y+=d.v*dt;                                        // straight down — vertical rain, no wind slant
    if(d.y>rainH+24){
      if(rainDrops.length>target){ rainDrops.splice(i,1); continue; }
      d.y=-24; d.x=Math.random()*(rainW+80)-40; d.z=Math.random(); d.v=520+Math.random()*380;
    }
    const len=8+d.z*16, a=0.16+d.z*0.28;
    rainCtx.strokeStyle='rgba(190,208,236,'+a.toFixed(2)+')';
    rainCtx.lineWidth=0.7+d.z*0.9;
    rainCtx.beginPath();
    rainCtx.moveTo(d.x, d.y);
    rainCtx.lineTo(d.x, d.y-len);                       // vertical streak
    rainCtx.stroke();
  }
  // Lightning once the storm is heavy — Poisson-ish: schedule the next strike,
  // more frequent as it intensifies (every ~4s heavy .. ~14s just-raining).
  if(rainInten>0.4){
    const now=Date.now();
    if(lightNext===0) lightNext=now+2000+Math.random()*4000;
    else if(now>=lightNext){ lightningFlash(); lightNext=now+(4000+Math.random()*10000)*(1.2-rainInten); }
  } else { lightNext=0; }
  if(rainInten>0 || rainDrops.length) rainRAF=requestAnimationFrame(rainStep);
  else { rainRAF=0; rainCtx.clearRect(0,0,rainW,rainH); }
}
// Rain had exactly one driver — dread — so with dread gone it no longer starts by itself.
// The machinery (vertical rain, lightning) is intact and still honours rainInten, so it can be
// re-tied to anything (a night flag, a toggle) with a single line here.
function updateWeather(){
  const cv=$('#raincanvas'); if(!cv) return;
  rainInten=0;
  cv.classList.toggle('on', rainInten>0.02);
  if(rainInten<=0.02 && lightNext){ lightNext=0; }
  if(rainInten>0){ rainResize(); if(!rainRAF){ rainLast=0; rainRAF=requestAnimationFrame(rainStep); } }
}

// Reminder tokens hold a CONSTANT size across board sizes (see .chip / --rsc). 1.0 = 41px, the old
// size, which read as too small to make out; 1.4 (~57px) is legible and still tucks under a token.
// layoutCircle derives the reminder queue's spacing from this, so it's the only number to change.
const RSCALE=1.4;
// Replace only the seats whose markup changed. The board used to be rebuilt whole on every call —
// every seat's DOM, style and paint — and a vote's sweep calls this once per seat it passes (15
// rebuilds a vote at 15 players). A full rebuild also restarted any token animation still in flight
// on seats that hadn't changed at all. A different seat count rebuilds whole, as before.
let seatHtmlCache=[];
// `fresh`: seats whose flip starts with this render; they're always redrawn, so it starts from 0
// even when the markup happens to match. Returns the seats that were redrawn.
function patchSeats(ids, htmls, fresh){
  const kids=circleEl.children;
  if(kids.length!==htmls.length || seatHtmlCache.length!==htmls.length){
    circleEl.innerHTML=htmls.join(''); seatHtmlCache=htmls.slice(); return ids.slice();
  }
  const tpl=document.createElement('template'), drawn=[];
  for(let i=0;i<htmls.length;i++){
    if(htmls[i]===seatHtmlCache[i] && kids[i] && kids[i].dataset.seat===String(ids[i]) && !fresh.has(ids[i])) continue;
    tpl.innerHTML=htmls[i];
    const el=tpl.content.firstElementChild; if(el) circleEl.replaceChild(el, kids[i]);
    seatHtmlCache[i]=htmls[i]; drawn.push(ids[i]);
  }
  return drawn;
}
// Flips in flight: seat -> {an, t0, end}. pendingAnim only STARTS a flip. The board is redrawn for
// all sorts of reasons while one plays (above all the server's echo of the click that caused it,
// ~20 ms later), and a redraw without the flip used to cancel it: the skull popped in on a token
// that never turned. Now a flip is drawn until its time is up, and a token that does have to be
// redrawn half way picks its flip up where it was.
const GHOST_HAND='<path d="M7.4 12.5V7.2M10.6 11.5V4.9M13.8 11.5V5.3M17 12.5V7.6"/><path d="M4.6 12.6l3 4.2c1 2.3 2.6 3.4 5 3.4 2.9 0 4.9-2 4.9-5v-3.4"/><path class="palm" d="M6 11.2h12.4v4c0 3-2.3 5.2-5.5 5.2-2.3 0-4-1-5-3.2z"/>';
let liveAnim={}, liveT=0;
const FLIP_ANIMS=new Set(['tokDeal','dealBorder','dealBorderLg','faceIn','tokKill','tokChange','borderFlip','textFlip','swapIn','swapOut']);
function startFlips(now){   // returns the seats whose flip starts now
  const fresh=new Set();
  for(const k in pendingAnim){ const s=+k, an=pendingAnim[k]; fresh.add(s);
    liveAnim[s]={an, t0:now, end:now+(an.delay||0)+(an.type==='deal'?DEAL_MS:FLIP_MS)}; }
  for(const k in liveAnim) if(now>=liveAnim[k].end || !seats[k]) delete liveAnim[k];
  pendingAnim={};   // one-shot: consumed by this render
  return fresh;
}
function resumeFlips(ids, drawn, fresh, now){
  drawn.forEach(s=>{ const l=liveAnim[s]; if(!l || fresh.has(s)) return;
    const tok=circleEl.children[ids.indexOf(s)].querySelector('.token'); if(!tok) return;
    tok.getAnimations({subtree:true}).forEach(a=>{ if(FLIP_ANIMS.has(a.animationName)) a.currentTime=now-l.t0; }); });
  clearTimeout(liveT);   // and one clean render once the last of them has landed
  const ends=Object.values(liveAnim).map(l=>l.end);
  if(ends.length) liveT=setTimeout(()=>layoutCircle(), Math.max(...ends)-now+SETTLE_PAD_MS);
}
function layoutCircle(){
  // During a history replay the board is drawn once at the end (see flushReplay), not after every
  // event; animations from the past aren't replayed either.
  if(replaying){ replayDeferred.add('layout'); pendingAnim={}; liveAnim={}; if(nomination) nomination.freshMark=null; return; }
  const W=squareEl.clientWidth, H=squareEl.clientHeight;
  const ids=Object.keys(seats).map(Number).sort((a,b)=>a-b), n=ids.length; if(!n){ circleEl.innerHTML=''; seatHtmlCache=[]; handsEl.innerHTML=''; if(ticksEl) ticksEl.innerHTML=''; return; }
  // Scale tokens/avatars to the seat spacing. The upper clamp is 1.0 — the
  // 12-player baseline — so small games hold that size instead of ballooning
  // (an 8-player ring would otherwise scale to ~1.48 and swamp the screen);
  // rosters larger than 12 still shrink to keep neighbours from colliding.
  const scale=Math.max(0.72, Math.min(1.0, Math.sin(Math.PI/n)/Math.sin(Math.PI/12)));
  // The nametag hangs LBL beyond the top and bottom seats, so the ring has to leave room for it —
  // sizing R purely off the box crops the top tag against #square's overflow:hidden. Clamp R so the
  // outermost thing (that tag, not the avatar) still lands inside the board.
  const LBL=48*scale+20, LBL_HALF_H=13, EDGE_PAD=8;
  const R=Math.max(60, Math.min(Math.min(W,H)*0.38, H/2 - LBL - LBL_HALF_H - EDGE_PAD));
  const cx=W/2, cy=H/2;
  circleEl.style.setProperty('--sc', scale.toFixed(3));
  circleEl.style.setProperty('--rsc', RSCALE.toFixed(3));   // reminders stay one size, board aside
  circleEl.style.setProperty('--board-r', Math.round(R) + 'px');
  const man=$('#mandala'); if(man){ const md=Math.round(2*R+120); man.style.width=md+'px'; man.style.height=md+'px'; }
  const byseat={}; reminderTokens.forEach((t,i)=>{ (byseat[t.seat]=byseat[t.seat]||[]).push({token:t.token,character:t.character,kind:t.kind||'reminder',index:i}); });
  const px=v=>(v>=0?`+ ${v.toFixed(1)}px`:`- ${(-v).toFixed(1)}px`);
  const tf=(dx,dy)=>`transform:translate(calc(-50% ${px(dx)}), calc(-50% ${px(dy)}))`;
  // Token uses the individual `translate` property for positioning so its `transform`
  // stays free for the 3D flip/spin animations (they compose independently).
  const tft=(dx,dy)=>`translate:calc(-50% ${px(dx)}) calc(-50% ${px(dy)})`;
  // Offsets scale with the tokens so the geometry stays proportional.
  // (LBL is set further up, since R has to be clamped around it. The nametag is wide (~200px) but
  // the avatar is only ~96px tall, so it parks straight above/below rather than radially — a radial
  // offset can't clear the label's width.)
  // EXTRA is how far the first reminder sits inward of the seat. It's derived so the reminder just
  // TOUCHES the character token — tucking 5px under its edge rather than floating off it — which
  // reclaims the gap the old +8-air spacing pushed the whole queue out by. The character token's
  // radius is 37*scale (it tracks the board); a reminder's is a FIXED 20.5*RSCALE (it does not). So
  // their centres want (37*scale + 20.5*RSCALE) apart, minus 5 for the tuck, measured from the token
  // centre that already sits TOK inward — hence TOK + 37*scale + 20.5*RSCALE - 5.
  // RMSTEP: reminders queue INWARD, one behind the other — a fixed 41*RSCALE across plus 3 of air, so
  // consecutive tokens sit just clear of each other without the inner one hiding the outer's text.
  const RMR=20.5*RSCALE;   // reminder radius, board-independent
  const TOK=58*scale, EXTRA=TOK+37*scale+RMR-5, RMSTEP=41*RSCALE+3, ROLEDROP=52*scale;
  geo={cx,cy,R,TOK,EXTRA,RMSTEP,ids,n};   // published for the clock hands and the reminder travel
  // Publish the board circle in VIEWPORT px for the 3D camera rig: the clocktower
  // dial is framed to sit exactly behind this circle every frame (the UI is the
  // clock's face), so the rig needs the live centre, ring radius and token inset.
  { const bb=squareEl.getBoundingClientRect();
    window.__boardGeo={x:bb.left+cx, y:bb.top+cy, r:R, tok:TOK}; }
  drawTicks(cx, cy, R, scale);
  const now=performance.now(), fresh=startFlips(now);
  const seatHtml=ids.map((seat,i)=>{
    const s=seats[seat], ang=-Math.PI/2 + i*2*Math.PI/n, co=Math.cos(ang), so=Math.sin(ang);
    const ax=cx+R*co, ay=cy+R*so;                              // avatar (square) centre, on the ring
    const an=liveAnim[seat]&&liveAnim[seat].an;
    // Voting state, needed early: it decides whether the role is drawn at all.
    const facing=!!(an&&an.type==='face'), unfacing=!!(an&&an.type==='unface');
    const facedNow=!!(nomination && nomination.faced);
    // A faced token carries no role. Through BOTH flips it's still drawn, so it has something to
    // swap out of / into at the edge-on instant; it's only actually gone once the token has settled.
    // During the end-game reveal an un-turned seat is faced too: blank parchment, no role, no
    // glyph. Same rule as a vote face, so both flips animate through it identically.
    const revealHidden = revealMode && !revealed.has(seat);
    const showRole = (!facedNow && !revealHidden) || facing || unfacing;
    const mk = nomination && nomination.marks ? nomination.marks[seat] : null;
    // Only the one just counted animates; the rest re-render static. Without that, every existing
    // number would replay its entrance on each hop, since layoutCircle rebuilds them all.
    const freshMark = !!(nomination && nomination.freshMark===seat);
    const shown=!revealMode || revealed.has(seat);
    const cid=(shown && s.character)?(revealMode?s.character:(s.believed||s.character)):null;
    const dead=s.alive?'':' dead';
    // Dead player: a dark-grey layer over the token (revealed/vanished at the flip's edge-on point).
    let deadVeil='';
    // Every dead token looks the same; one that still HAS its ghost vote carries a small raised hand,
    // and loses it when the vote is spent. (A vote in progress shows its own flag instead.)
    const ghostUp = (facedNow && nomination.votes.has(seat)) || (unfacing && an.up);
    const hand=c=>`<svg class="ghostvote${c}" viewBox="0 0 24 24">${GHOST_HAND}</svg>`;
    if(!s.alive){ const c=an&&an.type==='kill'?' reveal':'';
      deadVeil=`<div class="dead-veil${c}"></div>`+(s.ghost_vote!==false && !ghostUp && shown ? hand(c) : ''); }
    else if(an&&an.type==='revive') deadVeil=`<div class="dead-veil vanish"></div>`+(an.ghost?hand(' vanish'):'');              // revived: old grey fades off mid-flip
    // A token still in the air has no chip yet — drop exactly ONE match, so placing a second copy
    // of something the seat already holds still shows the first.
    const chipList=(byseat[seat]||[]).slice();
    if(flyingRm && flyingRm.seat===seat){
      const k=chipList.findIndex(c=>c.token===flyingRm.token && c.character===flyingRm.character);
      if(k>=0) chipList.splice(k,1);
    }
    // Each one steps a further RMSTEP toward the middle, so a seat's reminders form a queue running
    // inward from its token rather than a row spreading across its neighbours.
    const chips=chipList.map((c,ci)=>{
      const d=EXTRA+ci*RMSTEP;
      return `<span class="chip rtok${c.kind==='bluff'?' bluff':''}" data-rm="${c.index}" title="${esc(rtokTitle(c))}" style="${tft(-d*co,-d*so)}">`
        +rtokFace(c.token, c.character)+`</span>`;
    }).join('');
    const lg=LOGO[s.name], col=colorOf(s.name);
    const logoImg=lg?`<img class="logo" src="/logos/${lg}.png" alt=""${LOGOFILTER[lg]?` style="filter:${LOGOFILTER[lg]}"`:''} onerror="this.style.display='none'">`
                    :`<span class="alt">${esc((s.name||'?').slice(0,4))}</span>`;
    const av=`<div class="avatar" style="background-color:${col}">${logoImg}</div>`;
    let tokClass, tokInner='';
    if(cid){ const al=(s.alignment||'').toLowerCase(); const algSuffix=al==='evil'?'e':(al==='good'?'g':null);
             tokClass=`token t-${teamOf(cid)} align-${al==='evil'?'evil':'good'}`;
             const nm=esc(nameOf(cid).toUpperCase());
             const txtCol=s.alive?'#111':'#e8e8e8';   // dead players get light text (readable on the grey background)
             tokInner=`<div class="tface"><img class="ic" src="${ICON(cid,algSuffix)}" alt="" onerror="this.style.display='none'">`
               +`<svg class="curve" viewBox="0 0 74 74"><defs><path id="arc${seat}" d="M 3.51,42.88 A 34,34 0 0 0 70.49,42.88"/></defs>`
               +`<text font-size="9" style="fill:${txtCol}"><textPath href="#arc${seat}" startOffset="50%" text-anchor="middle">${nm}</textPath></text></svg></div>`; }
    else if(!s.character){ tokClass='token empty'; tokInner=''; }
    // A dealt-but-hidden token in the reveal is BLANK parchment (below); the ornamented
    // facedown back is only for seats that never had a character at all.
    else if(revealMode){ tokClass='token'; tokInner=''; }
    else { tokClass='token facedown'; tokInner='<span class="back">&#10086;</span>'; }
    if(!showRole) tokInner='';   // faced: blank parchment, nothing on it
    const tokTitle=cid?`${nameOf(cid)}${s.alive?'':s.ghost_vote===false?' (dead, ghost vote used)':' (dead, still has a ghost vote)'} — top: kill/revive · bottom: add reminder · right-click: change character / flip alignment`:'';
    const animCls=an?` anim-${an.type}`:''; const animSty=(an&&an.delay)?`;--dd:${an.delay}ms`:'';
    // Old/new colours for the hard-swap at the flip's edge-on (border on alignment change, text on kill/revive).
    let varSty='';
    if(an&&an.type==='change'){ const nb=(String(s.alignment).toLowerCase()==='evil')?'#d43a2a':'#3f7fd6'; varSty=`;--ob:${an.oldBorder||nb};--nb:${nb}`; }
    else if(an&&an.type==='deal'){ const nb=(String(s.alignment).toLowerCase()==='evil')?'#d43a2a':'#3f7fd6'; varSty=`;--nb:${nb}`; }
    else if(an&&an.type==='kill') varSty=`;--ot:#111;--nt:#e8e8e8`;
    else if(an&&an.type==='revive') varSty=`;--ot:#e8e8e8;--nt:#111`;
    // On a change flip, the OLD art covers the new until the token hits edge-on (50%), then reveals it.
    // The whole OLD face — art AND curved name — laid over the new one until the flip hits edge-on.
    // Its own arc id (oarc) so it can't collide with the live face's defs.
    let icOld='';
    if(an&&an.type==='change'&&an.oldCid){
      const onm=esc(nameOf(an.oldCid).toUpperCase()), otxt=an.oldAlive?'#111':'#e8e8e8';
      icOld=`<div class="tface tface-old"><img class="ic" src="${ICON(an.oldCid,an.oldSuf)}" alt="" onerror="this.style.display='none'">`
        +`<svg class="curve" viewBox="0 0 74 74"><defs><path id="oarc${seat}" d="M 3.51,42.88 A 34,34 0 0 0 70.49,42.88"/></defs>`
        +`<text font-size="9" style="fill:${otxt}"><textPath href="#oarc${seat}" startOffset="50%" text-anchor="middle">${onm}</textPath></text></svg></div>`;
    }
    // The raised hand, drawn on the blank face. Only for a vote that hasn't been counted yet — the
    // instant the needle counts it, it shrinks away into the tally, so it gets exactly one more
    // render (carrying .spiral) and then never again. During the flip back the nomination is already
    // gone, so both the hand-up state and whether it had been counted ride on the anim itself.
    let handUp=false;
    if(unfacing)       handUp = !!an.up && an.n==null;   // a counted seat shows its number, not a hand
    else if(facedNow)  handUp = nomination.votes.has(seat) && (!mk || freshMark);
    const voteHand = handUp ? `<div class="votehand${freshMark?' spiral':''}">&#128681;</div>` : '';
    const onBlock=(seat===blockSeat);
    const freshBlock = !!(an && an.newBlock);   // set on any flip that marks this seat (unface or a bare mark)
    const blockOut = !!(an && an.blockOut);
    // The skull lives on the token's CHARACTER face, so it shows whenever that face is up and rides
    // every flip the way the face does. Three ways it draws:
    //   fresh   — this seat was just marked: swaps IN on the flip that lands the block.
    //   leaving — its block just ended (death / night falls): swaps OUT on that removal flip.
    //             (Knocked off by a VOTE, it needs no exit: the token is on its blank face by then,
    //             and simply turns back over without it.)
    //   ride    — already on the block while a LATER nomination flips the table: it turns away with
    //             the role as the token goes to its blank voting face, and returns when it flips home.
    // While a vote sits faced (blank faces up, needle sweeping) the character face — and so the skull
    // — is hidden: onBlock is still true but showRole is false, so blockMark is dropped entirely.
    const rideBlock = onBlock && !freshBlock && !blockOut;
    const showBlock = freshBlock || blockOut || (onBlock && (facing || unfacing || !facedNow));
    const blockMark = showBlock
      ? `<div class="blockmark${freshBlock?' fresh':''}${blockOut?' leaving':''}${rideBlock?' ride':''}" title="On the block — ${blockVotes} vote${blockVotes===1?'':'s'}">&#128128;</div>` : '';
    // The running total left on each raised hand as the needle passes. INSIDE the token now, so it
    // flips with it and leaves at the edge-on instant on the flip back (.fade), just like the skull.
    const markN = unfacing ? an.n : (mk ? mk.n : null);
    const voteMark = markN!=null
      ? `<div class="votemark yes${freshMark?' stamp':''}${unfacing?' fade':''}"${(unfacing&&an.delay)?` style="--dd:${an.delay}ms"`:''}>${markN}</div>`
      : '';
    const tok=`<div class="${tokClass}${animCls}" title="${esc(tokTitle)}" style="${tft(-TOK*co,-TOK*so)}${animSty}${varSty}">${deadVeil}${tokInner}${icOld}${voteHand}${blockMark}${voteMark}</div>`;
    // Top-half seats get the tag above, bottom-half below — always pushed away from the circle,
    // and clear of the token, which hangs inward on the opposite side.
    const lbl=`<div class="lbl" style="${tf(0, so>=0 ? LBL : -LBL)}"><span class="snm">Seat ${seat+1}</span> &middot; <span class="claim" style="color:${labelColorOf(s.name)}">${esc(s.name||'unassigned')}</span></div>`;
    // (No .extras wrapper any more: it was a centred flex row, which is exactly what made two
    // reminders sit side by side. Each chip now carries its own radial offset.)
    // Nomination / voting / on-the-block markers.
    let nomCls='';
    if(nomination){ if(nomination.votes.has(seat)) nomCls+=' voted'; if(nomination.nominee===seat) nomCls+=' nominee'; if(nomination.nominator===seat) nomCls+=' nominator'; }
    if(nomPending===seat) nomCls+=' nom-arm';
    // data-evil marks the seats a demon bluff may be dropped on — only evil players claim one.
    const isEvil=String(s.alignment||'').toLowerCase()==='evil';
    return `<div class="seat${dead}${nomCls}${onBlock&&!freshBlock?' on-block':''}" data-seat="${seat}"${!s.character?' data-empty="1"':''}${isEvil?' data-evil="1"':''} style="left:${ax}px;top:${ay}px">${av}${lbl}${tok}${chips}</div>`;
  });
  resumeFlips(ids, patchSeats(ids, seatHtml, fresh), fresh, now);
  renderHands();
  updateFire();    // the centre burns hotter as the game closes in
  if(nomination) nomination.freshMark=null;   // ditto the tally's grow-in
  paintSeatStates();   // this render replaced the avatars — re-apply waiting/speaking state
}

function renderHub(st){
  st=st||lastPhase; lastPhase=st;
  if(replaying){ replayDeferred.add('hub'); return; }   // drawn once when the replay ends
  // The reveal is always played at night — curtain down, fireworks over a dark city.
  const night=/NIGHT/.test(st.phase||'') || revealMode;
  hubEl.className='hub'+(night?' night':'');
  document.body.classList.toggle('night', night);   // fades the whole board to dark grey (see body::before)
  updateFire();   // re-evaluate fire + weather now the day/night class has flipped (rain is night-only)
  // Day/night, alive count, and bluffs all live in the board corners now — the centre keeps
  // only the small decorative mark (no big "NIGHT 1" text).
  // No decorative mark any more — the dial's own centre pinion is what lives at the middle now.
  let html='';
  // Post-game IS the reveal, so it must carry the victor control too — this branch used to
  // short-circuit past the revealMode one below, leaving no way to call the winning side.
  // The called winner is a MONUMENT, not a chip: huge, in the winning side's colour, with
  // fireworks running behind (see fireworksStart). No how-to hint text — the board is the hint.
  // No winner text at all — the fireworks over the city say who won, in their colour. The
  // centre of the board stays clear so the turning tokens are the only thing to look at.
  hubEl.innerHTML=html;
  renderCorners();
  renderNomination();
}

// ---- Clock hands: reach from the centre of the clock out to a seat ----
// Drawn once, pointing along +X with the pivot at (0,0) and the tip at x=100: a rounded
// counterweight tail behind the pivot, a slim shaft, a pierced diamond, then a long taper to
// the point. Placed with a CSS transform so rotation animates instead of being redrawn.
const HAND_D='M -15,0 C -15,-6 -10.5,-7 -5,-3.1 L 50,-2.4 L 62,-7.8 L 74,-2.4 L 100,0 L 74,2.4 L 62,7.8 L 50,2.4 L -5,3.1 C -10.5,7 -15,6 -15,0 Z'
            +' M 62,-3.2 A 3.2,3.2 0 1 1 62,3.2 A 3.2,3.2 0 1 1 62,-3.2 Z';
// The seconds hand is deliberately a different animal from the other two: no counterweight bulge,
// no pierced diamond — just a long thin needle with a small round tail poise, which is what a real
// sweep second hand looks like. Same 0..100 reach so it shares handScale().
const SEC_D='M -22,0 C -22,-3.6 -18.6,-4.2 -13,-1.6 L 96,-0.85 L 100,0 L 96,0.85 L -13,1.6 C -18.6,4.2 -22,3.6 -22,0 Z'
           +' M -15,-3.4 A 3.4,3.4 0 1 1 -15,3.4 A 3.4,3.4 0 1 1 -15,-3.4 Z';
// Hand angles, kept CUMULATIVE (never wrapped back into 0-360). That matters twice over: a vote
// sweep adds +360 and must turn forwards rather than rewind, and re-aiming (duty <-> clock) should
// take the short way round rather than unwinding whole turns.
let nomDeg=null;      // nominee hand — doubles as the MINUTE hand when idle
let hourDeg=null;     // nominator hand — doubles as the HOUR hand when idle (drawn shorter)
let secDeg=null;      // seconds needle — parks on the nominee for a nomination, else tells the time
// The three hands are ONE set with fixed proportions. Duty and idle differ only by a single overall
// scale, so the hands keep exactly the same relative sizes whatever they happen to be doing.
const HOUR_LEN=.70;   // hour hand — 70% of the minute hand: clearly shorter, not stubby
const MIN_LEN=1;      // minute hand — full reach, stopping just short of the token
const SEC_LEN=.864;   // seconds needle — between the two, nearer the minute hand
const IDLE_LEN=.88;   // off duty the whole set draws back a little, proportions untouched
// Angular speed (deg/sec) the seconds needle travels while catching back up to real time
// after a nomination. Above 360 this can no longer be done by stepping per tick — the gap is
// never more than a full turn, so any step that big collapses back into a single jump capped
// at 360deg/s by the 1s transition. So the re-sync drives the TRANSITION DURATION instead:
// cover the whole remaining arc in gap/SEC_RESYNC_DPS seconds. Worst case (a full lap) is
// 360/540 = 0.67s.
const SEC_RESYNC_DPS=540;
// Clockwise ONLY. Returns the smallest angle equivalent to `target` that is still >= where the hand
// already is, so a hand can only ever advance. A "nearest angle" version would take the short way
// round and tick backwards whenever that was closer — clocks don't do that.
// The 1e-6 slack matters: a sweep lands on the nominee by accumulating 360/n a seat at a time, which
// for most seat counts overshoots 360 by a float hair. Without the slack, ceil() would read that hair
// as "a whole turn behind" and send the needle round again before it could hold.
const forwardDeg=(cur,target)=>{
  if(cur===null||target===null) return target;
  return target + Math.ceil((cur-target)/360 - 1e-6)*360;
};
// Real time as hand angles. 0deg points east, so 12 o'clock is -90.
function clockAngles(){
  const d=new Date(), h=d.getHours()%12, m=d.getMinutes(), s=d.getSeconds();
  return { hour:-90 + h*30 + m*0.5 + s*(0.5/60), minute:-90 + m*6 + s*0.1, second:-90 + s*6 };
}
function angForSeat(seat){ const i=geo.ids.indexOf(seat); return i<0?null:(-Math.PI/2 + i*2*Math.PI/geo.n); }
function degForSeat(seat){ const a=angForSeat(seat); return a===null?null:a*180/Math.PI; }
function handScale(){ return Math.max(20, geo.R-geo.TOK-8)/100; }   // tip stops just short of the token
// Metal gradients. Laid across the hand's width (y -8→8 in the path's own coordinates, where the
// hand points along +X), so each reads dark edge → specular band → dark edge, like a bevelled
// clock hand. They ride the CSS transform with the hand, so the sheen stays put on the metal.
const METAL=[
  ["mCopper",   "#5d2f0d","#c9793a","#f9d3ad","#8d4a1c","#3a1c06"],   // copper — BOTH duty hands
  ["mYellow",   "#6d5806","#f0d02e","#fffbc8","#d9b81a","#4f3f04"],   // yellow — the seconds needle
  ["mPivot",    "#4a3517","#b9954f","#f6e6bd","#8a6c33","#2e2010"],   // brass hub cap
];
const METAL_DEFS='<defs>'+METAL.map(([id,a,b,c,d,e])=>
  `<linearGradient id="${id}" x1="0" y1="-8" x2="0" y2="8" gradientUnits="userSpaceOnUse">`
  +`<stop offset="0" stop-color="${a}"/><stop offset=".28" stop-color="${b}"/>`
  +`<stop offset=".44" stop-color="${c}"/><stop offset=".62" stop-color="${d}"/>`
  +`<stop offset="1" stop-color="${e}"/></linearGradient>`).join('')+'</defs>';

function buildHands(){
  if(handsEl.firstChild) return;
  handsEl.innerHTML=METAL_DEFS
                   +`<path class="hand hand-nominator" d="${HAND_D}"/><path class="hand hand-nominee" d="${HAND_D}"/>`
                   +`<path class="hand hand-second" d="${SEC_D}"/>`
                   +`<circle class="hand-pivot" r="7"/>`;
  const s=handScale();
  handsEl.querySelectorAll('.hand').forEach(el=>{ el.classList.add('off');
    el.style.transform=`translate(${geo.cx}px,${geo.cy}px) rotate(-90deg) scale(${s})`; });
  handsEl.getBoundingClientRect();   // flush layout so the first reveal sweeps from 12 o'clock rather than snapping
}
function setHand(el, deg, show, len){
  el.classList.toggle('off', !show);
  if(show && deg!=null) el.style.transform=`translate(${geo.cx}px,${geo.cy}px) rotate(${deg}deg) scale(${handScale()*(len||1)})`;
}
// Two modes. Idle: the hands are a working clock — faint, hour hand short, minute hand full.
// On duty: they go opaque, stretch to full reach, and swing to the nominator/nominee. Afterwards
// they simply fall back to telling the time. Every re-aim goes through forwardDeg, so a hand can
// only ever advance clockwise — it will take the long way round rather than tick backwards.
function renderHands(){
  buildHands();
  const nEl=handsEl.querySelector('.hand-nominator'), eEl=handsEl.querySelector('.hand-nominee'),
        sEl=handsEl.querySelector('.hand-second'), pv=handsEl.querySelector('.hand-pivot');
  const have=!!geo.n, duty=!!nomination && have;
  pv.setAttribute('cx',geo.cx); pv.setAttribute('cy',geo.cy);
  pv.classList.toggle('off',!have);
  handsEl.classList.toggle('idle',!duty);
  if(!have){ nEl.classList.add('off'); eEl.classList.add('off'); sEl.classList.add('off'); return; }
  const k = duty ? 1 : IDLE_LEN;   // the ONLY thing that differs between duty and idle
  const sweeping = duty && nomination.running;
  sEl.classList.toggle('sweeping', !!sweeping);
  if(duty){
    sEl.style.transitionDuration = '';   // drop any re-sync timing so .sweeping's --step governs
    // The needle stops telling the time for the whole nomination. It parks under the minute hand on
    // the nominee and sits there; Run sends it round to count (startSweep drives secDeg, hence the
    // !sweeping guard); it ends the round back on the nominee and holds. Only Close or Mark drops
    // the nomination and lets it go back to the clock.
    hourDeg = forwardDeg(hourDeg, degForSeat(nomination.nominator));
    nomDeg  = forwardDeg(nomDeg,  degForSeat(nomination.nominee));
    if(!sweeping) secDeg = forwardDeg(secDeg, degForSeat(nomination.nominee));
  } else {
    const t=clockAngles();
    hourDeg = forwardDeg(hourDeg, t.hour);
    nomDeg  = forwardDeg(nomDeg,  t.minute);
    // Re-syncing after a nomination. The needle can be parked anywhere on the ring, and
    // forwardDeg would hand it the whole remaining arc in ONE tick — which the 1s transition
    // then whips through. Instead it travels at a steady rate until it lines up with real
    // time, so the return reads as the same smooth sweep, just hurrying.
    // It has to out-pace the clock to arrive at all: the target is itself moving at 6deg/s,
    // so matching 6 would hold the gap open forever. SEC_RESYNC_DPS is the closing rate.
    const gap = forwardDeg(secDeg, t.second) - secDeg;      // forward distance, 0..360
    // A normal tick is 6deg; anything much larger means the needle is off telling the time
    // (it just came back from a nomination). Cover that arc at a fixed angular speed, then
    // hand the hand back to the plain 1s-per-6deg sweep.
    sEl.style.transitionDuration = (gap > 12) ? (gap/SEC_RESYNC_DPS).toFixed(3)+'s' : '';
    secDeg = forwardDeg(secDeg, t.second);
  }
  setHand(nEl, hourDeg, true, HOUR_LEN*k);
  setHand(eEl, nomDeg,  true, MIN_LEN*k);
  setHand(sEl, secDeg,  true, SEC_LEN*k);
}
// The needle and the gears have to jump on the SAME beat, so both are pinned to the wall clock
// rather than to whenever this script happened to load. A plain setInterval(1000) free-runs from
// page load and would sit up to a whole second out of phase with the gears' step boundaries — which
// is what made them look unsynced. This re-aims at each second boundary instead (+6ms so getSeconds
// has certainly rolled over) and re-derives the wait every time, so it can't drift.
// The re-arm is in a finally: unlike the setInterval this replaced, a self-rearming chain is
// one-shot if its body ever throws — the clock would stop for good and only a reload would bring it
// back. The tick must outlive any single bad frame.
(function tickLoop(){
  setTimeout(()=>{
    try{ if(geo.n) renderHands(); syncGears(); }
    finally{ tickLoop(); }
  }, 1000 - (Date.now()%1000) + 6);
})();
// Pin every wheel's step clock to the epoch: currentTime = now mod period puts the boundaries on
// whole wall-clock seconds, the same instant the needle is told to move. Cheap enough (5 wheels) to
// redo each tick, which also mops up any drift between the animation clock and the system clock.
function syncGears(){
  const now=Date.now();
  for(const g of document.querySelectorAll('#mandala .gear')){
    const a=g.getAnimations()[0], T=+g.dataset.t*1000;
    if(a && T>0) a.currentTime = now % T;
  }
}

// ---- Nominations & voting (client-side Storyteller aid) ----
const FACE_STAGGER_MS=70;                     // slight ripple round the circle, not one flat snap
// How long a staggered face flip takes end to end — the last token starts last and still has to land.
const faceFlipMs=()=> (Math.max(1,Object.keys(seats).length)-1)*FACE_STAGGER_MS + FLIP_MS + SETTLE_PAD_MS;
// Flip every token onto its voting face, or back to its character. The static faced state renders
// from nomination.faced; this only drives the one-shot flip between the two.
// `marks` matters on the way back: a seat the needle already counted is showing a number, not a
// hand, and re-drawing a hand on it would make one pop back into existence mid-flip.
function flipFaces(kind, votes, marks, newBlock){
  pendingAnim={};
  Object.keys(seats).map(Number).sort((a,b)=>a-b).forEach((s,i)=>{
    pendingAnim[s] = kind==='face' ? {type:'face', delay:i*FACE_STAGGER_MS}
                                   : {type:'unface', up:votes.has(s),
                                      n:(marks&&marks[s])?marks[s].n:null,
                                      newBlock:(newBlock!=null && s===newBlock),
                                      delay:i*FACE_STAGGER_MS};
  });
  layoutCircle();
  // Settle once the LAST flip lands, or the one-shot anim class lingers and tokens never rest.
  clearTimeout(settleT); settleT=setTimeout(()=>layoutCircle(), faceFlipMs());
}
function livingCount(){ return Object.values(seats).filter(s=>s.alive).length; }
function majorityNeeded(){ return Math.ceil(livingCount()/2); }
function startNomination(nominator, nominee){
  if(!dealt || revealMode) return;   // nominating yourself is legal (the right-click flow can't, the pass can)
  if(noms.active){ noms.taken.add(nominee); noms.nominators.add(nominator); }
  nomination={nominator, nominee, votes:new Set(), running:false, faced:false, runTally:0, runSeat:null, marks:{}};
  discNomPause();   // a nomination takes the floor — hold the discussion until it's resolved
  add('action', `&#9878; <b>${esc(aliasOf(seats[nominator]&&seats[nominator].name))}</b> nominates <b>${esc(aliasOf(seats[nominee]&&seats[nominee].name))}</b>.`);
  renderNomination(); layoutCircle();
}
// Right-click a player's square: the first arms them as the nominator, the second picks who
// they nominate. Right-clicking the armed player again (or Esc) cancels.
// Arming the nominator is a tap; naming the NOMINEE is a deliberate HOLD (same 1s meter as the
// phase/end-game holds). A nomination reshapes the day, and a mis-aimed right-click used to fire
// one instantly — releasing early now cancels the whole thing rather than nominating the wrong seat.
let nomHoldT=0, nomHoldSeat=null;
function nominatePick(seat){
  if(nomPending===null){ nomPending=seat; renderNomination(); layoutCircle(); }
  else if(nomPending===seat){ nomPending=null; renderNomination(); layoutCircle(); }
  else startNomHold(seat);
}
function startNomHold(seat){
  if(nomHoldSeat!==null || nomPending===null) return;
  nomHoldSeat=seat;
  showHoldMeter('Hold to nominate '+(aliasOf(seats[seat]&&seats[seat].name)||('seat '+(seat+1))));
  nomHoldT=setTimeout(()=>{
    const from=nomPending; nomHoldSeat=null; nomPending=null;
    hideHoldMeter(); startNomination(from, seat);
  }, 1000);
}
// Released early — the nomination is abandoned entirely (both seats disarmed), so a slip can
// never leave a half-built nomination lying around.
function cancelNomHold(){
  if(nomHoldSeat===null) return;
  clearTimeout(nomHoldT); nomHoldSeat=null; hideHoldMeter();
  nomPending=null; renderNomination(); layoutCircle();
  statusEl.textContent='nomination cancelled — hold to confirm next time';
}
function cancelPending(){ cancelNomHold(); if(nomPending!==null){ nomPending=null; renderNomination(); layoutCircle(); } }
// Mark and Close both end the nomination — so both flip the tokens back to their characters.
// The votes have to be captured before nomination is dropped, since the flip back still needs to
// know which face each token is leaving.
// `newBlock` is the seat (if any) that Mark just put on the block. It rides along so that seat's
// skull can be held back until the flip lands, WITHOUT holding back the skull of a seat that was
// already on the block from an earlier nomination — that one has to stay put through the flip
// rather than blink out and back.
// Does this vote put the nominee on the block? `need` is the hands it takes: a living majority,
// or one more than whoever is already up. Matching that player's count is a tie, which empties
// the block (nobody dies). The count outlives the tie: with the block empty after a tie at V
// (bSeat null, bVotes V) a later nominee still needs V+1, and V again changes nothing.
function voteVerdict(n, nominee, bSeat, bVotes){
  const maj=majorityNeeded(), other=(bVotes>0 && bSeat!==nominee);
  const need=other?Math.max(maj, bVotes+1):maj;
  return {need, qualifies:n>=need, tie:other && n>=maj && n===bVotes};
}
// What a seat is called in everything the players read: the model's short alias, plus the seat
// number when two seats share a model. Mirrors BotcGame.call_name on the server.
function callName(s){
  const a=aliasOf(seats[s]&&seats[s].name);
  const dup=Object.values(seats).filter(x=>aliasOf(x&&x.name)===a).length>1;
  return dup ? `${a} ${s+1}` : a;
}
// `info` is the block as it stood BEFORE this nomination: {prevBlock, prevVotes, tie}.
function endNomination(newBlock, oldBlock, info){
  info=info||{prevBlock:blockSeat, prevVotes:blockVotes, tie:false};
  const faced=nomination.faced, votes=new Set(nomination.votes),
        marks=Object.assign({}, nomination.marks||{});   // captured before nomination is dropped
  // RECORD IT IN THE GAME. Nominations used to live only in this page, so every seat's context
  // said "no nominations today, nobody on the block" even mid-vote. Mark = on the block.
  op({op:'record_nomination', nominator:nomination.nominator, nominee:nomination.nominee,
      voters:[...votes], on_block:newBlock!=null, clear_block:!!info.tie});
  // PUBLISH THE HANDS. Votes in BOTC are public — the whole table sees who went up — but in
  // ST mode nothing wrote the result into the game's public log, so the seats never learned
  // who voted for whom (they only knew what players SAID about it). One narrator line makes
  // the record part of every seat's log.
  if(faced || votes.size){
    const aName=callName(nomination.nominator), dName=callName(nomination.nominee);
    const who=[...votes].sort((x,y)=>x-y).map(callName).filter(Boolean);
    // Say what actually happened. Every Close used to print "No one goes on the block", so a
    // Close on a vote that had the numbers read "4 of 3 needed. No one goes on the block" and the
    // seats spent the next discussion arguing about the contradiction.
    const pb=info.prevBlock, pv=info.prevVotes, v=voteVerdict(votes.size, nomination.nominee, pb, pv);
    const pName=pb!=null?callName(pb):'';
    const outcome = newBlock!=null ? `${dName} goes on the block.`
      : info.tie ? (pb!=null ? `That ties ${pName}'s ${pv}, so nobody is on the block now.`
                             : `That ties the earlier ${pv}, so the block stays empty.`)
      : v.qualifies ? `The Storyteller kept ${dName} off the block.`
      : (pb!=null && pb!==nomination.nominee) ? `${pName} stays on the block.`
      : pv>0 ? `The block stays empty.`
      : `No one goes on the block.`;
    const line=`Votes on ${dName} (nominated by ${aName}): `
      +(who.length?`${who.join(', ')} raised ${who.length===1?'their hand':'hands'}`:'no hands went up')
      +` — ${votes.size} of ${v.need} needed. `+outcome;
    try{ fetch('/st/public',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:line})}); }catch(e){}
  }
  nomination=null; renderNomination();
  discNomResume();   // nomination resolved (Mark or Close) — the discussion takes the floor back
  nomsAfterNomination();     // ...or the nomination pass waits for "Next nomination"
  // A tie empties the block. Only the seat goes: blockVotes stays as the count a later nominee has
  // to beat. The skull isn't on the blank voting face, so the seat turns back over without it.
  if(info.tie && info.prevBlock!=null) blockSeat=null;
  if(faced){ flipFaces('unface', votes, marks, newBlock); return; }  // the vote's flip-back carries the new skull
  // No vote was run, so there's no flip-back — drive a bare flip on the marked token(s) directly, so
  // the skull still swaps IN on the new one and OUT on any it replaced (both flip when re-marking).
  if(newBlock!=null){
    pendingAnim={};
    pendingAnim[newBlock]={type:'mark', newBlock:true};
    if(oldBlock!=null && oldBlock!==newBlock) pendingAnim[oldBlock]={type:'mark', blockOut:true};
    layoutCircle();
    clearTimeout(settleT); settleT=setTimeout(()=>layoutCircle(), FLIP_MS+SETTLE_PAD_MS);
  } else layoutCircle();
}
// The hands have been counted once the needle has gone all the way round.
function nominationCounted(){ return !!(nomination && nomination.faced && !nomination.running && !nomination.runPhase); }
// The count decides; the Storyteller only confirms it. There used to be separate Mark and Close
// buttons, and a Close on a vote with the numbers let the Imp walk (Day 3: 4 of 3). Now the bar
// offers the one outcome the rules allow: Mark and Close (enough hands), Remove Mark and Close
// (a tie with whoever is up empties the block), or Close.
function resolveNomination(){
  if(!nominationCounted()) return;
  const v=voteVerdict(nomination.votes.size, nomination.nominee, blockSeat, blockVotes), bar=nomination.barred;
  if(bar) add('action', `<b>${esc(callName(bar.butler))}</b> (the Butler) couldn't vote: ${esc(callName(bar.master))}, their Master, didn't.`);
  if(v.qualifies){
    const seat=nomination.nominee, prev=blockSeat, prevVotes=blockVotes;   // the block before this vote
    blockSeat=seat; blockVotes=nomination.votes.size;            // put nominee on the block, replacing any prior
    add('action', `&#9878; <b>${esc(aliasOf(seats[seat]&&seats[seat].name))}</b> on the block (${blockVotes} vote${blockVotes===1?'':'s'}).`);
    endNomination(seat, prev, {prevBlock:prev, prevVotes, tie:false});
  } else {
    endNomination(undefined, undefined, {prevBlock:blockSeat, prevVotes:blockVotes, tie:v.tie});
  }
}
// Before the vote: drop a nomination made by mistake. Nothing is recorded and nobody is used up.
function cancelNomination(){
  if(!nomination || nomination.prelude || nomination.runPhase || nomination.faced) return;
  nomination=null; renderNomination(); layoutCircle();
  discNomResume(); nomsAfterNomination();
}
function clearBlock(){ blockSeat=null; blockVotes=0; }
// Run is two beats: first every token turns over to its blank face, carrying a raised hand for
// anyone voting, and only once that lands does the needle start round. Sweeping mid-flip would
// re-render the tokens and kill the flip.
// One staged speech of the nomination rite. It resolves once the line starts speaking, so the
// next stage's model call runs while this one is heard. A failed call is logged and skipped:
// one flaky model must not strand the whole nomination.
async function nomSpeech(seat, ctx, label){
  statusEl.textContent=label;
  const n0=ttsEnqueued; let d={};
  try{
    const r=await fetch('/st/ai/speak',{method:'POST',headers:{'Content-Type':'application/json'},
                                body:JSON.stringify({seat, context:ctx})});
    d=await r.json();
  }catch(e){ console.warn('nomination speech failed', e); }
  await speechStarted(n0);
  await shotRuled(d.shot);   // a Slayer shot taken in the speech is settled before the rite goes on
}
async function runVote(){
  if(!nomination || nomination.running || nomination.faced || nomination.prelude) return;
  // Run is the whole rite: the nominator makes their case, the nominee answers it, the seats vote
  // one at a time round the table, and the needle counts the hands. There is no manual count:
  // every hand is the seat's own. If the vote fails, Run asks again without repeating the speeches.
  const nom=nomination, accuser=nom.nominator, accused=nom.nominee;
  const aName=callName(accuser), dName=callName(accused), self=accuser===accused;
  nom.prelude=true; nom.voteFailed=false; renderNomination();
  if(!nom.spoken){
    await nomSpeech(accuser, self
      ? `You have just nominated yourself for execution. Tell the town why.`
      : `You have just nominated ${dName} for execution. Make your accusation to the town: why them, why today.`,
      aName+(self?' explains the self-nomination…':' makes the accusation…'));
    if(nomination!==nom || nomination.faced || nomination.running){ nom.prelude=false; return; }
    if(!self){
      await nomSpeech(accused,
        `${aName} has nominated you for execution and the town is about to vote. This is your defense — answer the accusation.`,
        dName+' answers…');
      if(nomination!==nom || nomination.faced || nomination.running){ nom.prelude=false; return; }
    }
    nom.spoken=true; renderNomination();
  }
  const ok=await aiVotes();      // runs while the defence is being heard
  if(ok) nomsPrefetch();         // whoever else picked this nominee chooses again, before it's their turn
  await ttsSettle(0);            // the hands are shown only once the defence has been said
  nom.prelude=false;
  if(nomination!==nom || nomination.faced || nomination.running) return;   // changed mid-call
  if(!ok){ nom.voteFailed=true; renderNomination(); return; }   // the error is on the status line
  renderNomination();
  // runPhase spans the WHOLE run — click, flip, sweep — where `faced` alone can't: faced is equally
  // true during the opening flip and after the needle has stopped, so it can't tell a run in
  // progress from a finished one. Only this flag knows when to give the board back.
  nomination.faced=true; nomination.marks={}; nomination.runPhase=true;
  renderNomination(); flipFaces('face');
  clearTimeout(settleT);   // wait out the whole staggered ripple, not just one flip
  settleT=setTimeout(()=>{ if(!nomination) return; layoutCircle(); startSweep(); }, faceFlipMs());
}
function startSweep(){
  if(!nomination || nomination.running) return;
  const ids=Object.keys(seats).map(Number).sort((a,b)=>a-b), n=ids.length, start=ids.indexOf(nomination.nominee);
  const order=[]; for(let k=1;k<=n;k++) order.push(ids[(start+k)%n]);   // clockwise from the nominee, ending on the nominee
  nomination.running=true; nomination.runTally=0; nomination.runSeat=nomination.nominee; nomination.marks={};
  // The SECONDS needle does the counting; the minute hand stays put on the nominee throughout. The
  // needle has been parked on the nominee since the nomination was made, so this is normally a no-op
  // — it's here so the first hop is guaranteed to start from the nominee.
  secDeg = forwardDeg(secDeg, degForSeat(nomination.nominee));
  renderHands(); renderNomination(); layoutCircle();
  const sEl=handsEl.querySelector('.hand-second');
  sEl.style.setProperty('--step', SWEEP_TRAVEL_MS+'ms');
  const finish=()=>{ if(nomination){ nomination.running=false; nomination.runSeat=null; nomination.runPhase=false; }
                     renderHands(); renderNomination(); layoutCircle(); };
  let step=0;
  // One seat per tick: an eased hop (SWEEP_TRAVEL_MS), then a hold on the token (SWEEP_PAUSE_MS).
  // The vote is counted and stamped on arrival — during the hold — never while the hand is moving.
  const advance=()=>{
    if(!nomination || !nomination.running || step>=order.length) return finish();
    const s=order[step];
    secDeg += 360/n; renderHands();                        // hop the needle forwards one seat; never rewinds
    setTimeout(()=>{                                       // the hand has landed on this seat
      if(!nomination || !nomination.running) return finish();
      nomination.runSeat=s;
      // Gold token (hand up): count it and leave the running total glowing on the face.
      // Purple token (hand down): nothing at all — the colour already said it.
      if(nomination.votes.has(s)){ nomination.runTally++; nomination.marks[s]={n:nomination.runTally}; nomination.freshMark=s; }
      renderNomination(); layoutCircle();                  // safe to re-render: the hand is parked mid-hold
      step++; setTimeout(advance, SWEEP_PAUSE_MS);         // pause on the token, then move on
    }, SWEEP_TRAVEL_MS);
  };
  setTimeout(advance, 60);   // let the parked frame commit so the first hop animates from the nominee
}
function renderNomination(){
  // No bar while merely armed — the gold ring on that player's square already says who's nominating,
  // and a panel sitting over the board to explain it was just in the way. Esc / right-clicking them
  // again still cancels. The bar appears only once there's a real nomination to run.
  if(!nomination){ nombarEl.classList.remove('on','running'); nombarEl.innerHTML=''; return; }
  const na=seats[nomination.nominator], nb=seats[nomination.nominee];
  const tally = nomination.running ? nomination.runTally : nomination.votes.size;
  // With nobody on the block you just need the living majority to go up — there is no tie to hit,
  // so only "to die" is real. Once someone IS up on V votes, matching V clears the block (nobody
  // dies) and beating it puts you up instead.
  // After a tie the block is empty but the tied count still has to be beaten.
  const thresh = (blockSeat!=null)
    ? `/ ${blockVotes} tie &middot; ${blockVotes+1} die`
    : blockVotes>0
    ? `/ ${Math.max(majorityNeeded(), blockVotes+1)} to die &middot; tied at ${blockVotes}`
    : `/ ${majorityNeeded()} to die`;
  // One button at a time. Before the vote: Run (or Cancel a mistaken nomination). While it runs:
  // what is happening. Once counted: the single outcome the count allows.
  let btns;
  if(nominationCounted()){
    const vv=voteVerdict(nomination.votes.size, nomination.nominee, blockSeat, blockVotes);
    const label=vv.qualifies ? 'Mark and Close' : (vv.tie && blockSeat!=null) ? 'Remove Mark and Close' : 'Close';
    btns=`<button class="nb${vv.qualifies?' mark':''}" data-nom="resolve">${label}</button>`;
  } else if(nomination.prelude || nomination.runPhase){
    btns=`<button class="nb run" disabled>${nomination.runPhase?'Counting…':nomination.spoken?'Voting…':'Speaking…'}</button>`;
  } else {
    btns=`<button class="nb run" data-nom="run">${nomination.voteFailed?'Retry vote &#9654;':'Run &#9654;'}</button>`
        +`<button class="nb" data-nom="cancel">Cancel</button>`;
  }
  // Deliberately terse: this plaque sits over the middle of the board, so it carries only what
  // can't be read off the tokens themselves.
  nombarEl.innerHTML =
    `<div class="nomtitle"><b>${esc(callName(nomination.nominator))}</b> &rarr; <b>${esc(callName(nomination.nominee))}</b></div>`
    +`<div class="nomtally">${tally}<span class="thr">${thresh}</span></div>`
    +`<div class="nombtns">${btns}</div>`;
  nombarEl.classList.add('on');
  nombarEl.classList.toggle('running', !!nomination.runPhase);
}
// Ask the seats how they vote on the nominee, one at a time clockwise (the server runs the round;
// the thinking light moves seat to seat). Returns true once the hands are in.
async function aiVotes(){
  if(!nomination || nomination.running || nomination.faced) return false;
  const nominee=nomination.nominee;
  statusEl.textContent='Voting on '+callName(nominee)+', round the table…';
  try{
    const r=await fetch('/st/ai/vote',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({nominee})});
    const d=await r.json();
    if(d.need_master){   // today's Master isn't marked: ask, mark it, and take the vote again
      const m=await askMaster(d.need_master.butler, d.need_master.said);
      if(m==null){ statusEl.textContent='The vote needs the Butler\'s Master. Retry vote to choose.'; return false; }
      flyReminder(m, 'Master', 'butler', 'reminder');
      await op({op:'add_reminder', seat:m, token:'Master', character:'butler', kind:'reminder'});
      return nomination && nomination.nominee===nominee ? aiVotes() : false;
    }
    if(!r.ok){ statusEl.textContent='Vote stopped: '+(d.error||r.status)+' Retry vote to ask again.'; return false; }
    if(nomination && nomination.nominee===nominee && !nomination.faced){
      nomination.votes=new Set(d.yes||[]); nomination.barred=d.barred||null;
      statusEl.textContent=(d.yes||[]).length+' hand'+((d.yes||[]).length===1?'':'s')+' up — counting…';
      return true;
    }
    return false;
  }catch(e){ statusEl.textContent='Vote error: '+e; return false; }
  finally{ if(nomination) { renderNomination(); layoutCircle(); } }
}
// Who the Butler chose last night, when no Master token is on the board. What they told the
// Storyteller is offered first. Resolves to a seat, or null if it's dismissed.
let masterAsk=null;
function askMaster(butler, said){
  return new Promise(res=>{
    const ids=Object.keys(seats).map(Number).filter(s=>s!==butler).sort((a,b)=>(b===said)-(a===said) || a-b);
    overlay.innerHTML=`<div class="panel deathpanel masterpanel"><h3>Who is ${esc(callName(butler))}'s Master today?</h3>`
      +`<p class="muted">${esc(callName(butler))} is the Butler and may only vote if their Master does.${said!=null?` Last night they named ${esc(callName(said))}.`:''}</p>`
      +`<div class="deathopts">`+ids.map(s=>`<button class="btn${s===said?'':' ghost'}" data-master="${s}">${esc(callName(s))}${seats[s].alive?'':' (dead)'}</button>`).join('')+`</div></div>`;
    overlay.classList.add('on');
    masterAsk=res;
    overlay.querySelectorAll('[data-master]').forEach(b=>b.onclick=()=>{ masterAsk=null; closeOverlay(); res(+b.dataset.master); });
  });
}
nombarEl.addEventListener('click',e=>{ const b=e.target.closest('[data-nom]'); if(!b) return;
  const a=b.dataset.nom; if(a==='run') runVote(); else if(a==='resolve') resolveNomination(); else if(a==='cancel') cancelNomination(); });

// Board-corner readouts: 3 demon-bluff token slots (bottom-left) and the day/alive box (bottom-right).
function renderCorners(){
  if(replaying){ replayDeferred.add('corners'); return; }
  const showB = dealt && !revealMode;
  bluffbarEl.style.display = showB ? '' : 'none';
  if(showB){
    // Each bluff slot is a real token (same parchment/art/curved-name/border as the circle),
    // and spins in via anim-deal when it's freshly (re)selected.
    // The + is an invitation to CHOOSE a bluff, so it only belongs while some are still unchosen.
    // Once all three are accounted for — sitting in the bar or passed out to a player — an empty
    // slot means "that one's out there", not "click to add one", and a + would be a lie.
    // Counting both sides is what makes "decided" and "passed out" the same test: the moment a bluff
    // moves onto a player the bar loses it and the board gains it, so the total never changes.
    const decided = bluffsDecided();
    const slots=[0,1,2].map(i=>{
      // A bluff still flying home isn't in the bar yet, however much the server already thinks so.
      const cid = (bluffs[i]===bluffHidden) ? null : bluffs[i];
      if(!cid) return `<div class="token empty${decided?' gone':''}" data-bluff="${i}"${decided?'':` title="set bluff ${i+1}"`}>`
        +`${decided?'':'<span class="plus">+</span>'}</div>`;
      const spin=bluffAnim[i]?' anim-deal':'', nm=esc(nameOf(cid).toUpperCase());
      const armed=(bluffPending===i)?' armed':'';
      // Until the full set is chosen, a bluff can't be handed out — the title says so instead of
      // describing the place gesture.
      const title = decided
        ? `${nameOf(cid)} — bluff ${i+1} · right-click, then right-click an evil player's square to mark it as their claim`
        : `${nameOf(cid)} — choose all three demon bluffs before handing any out`;
      return `<div class="token align-good${spin}${armed}" data-bluff="${i}" title="${esc(title)}" style="--nb:#3f7fd6">`
        +`<div class="tface"><img class="ic" src="${ICON(cid)}" alt="" onerror="this.style.display='none'">`
        +`<svg class="curve" viewBox="0 0 74 74"><defs><path id="barc${i}" d="M 3.51,42.88 A 34,34 0 0 0 70.49,42.88"/></defs>`
        +`<text font-size="9" style="fill:#111"><textPath href="#barc${i}" startOffset="50%" text-anchor="middle">${nm}</textPath></text></svg></div></div>`;
    }).join('');
    bluffbarEl.innerHTML = `<div class="row">${slots}</div>`;   // no caption — the tokens speak for themselves
    bluffAnim={};  // one-shot spins consumed by this render
  }
  dayboxEl.style.display = dealt ? '' : 'none';
  if(dealt){
    const st=lastPhase||{}, night=/NIGHT/.test(st.phase||'');
    const total=Object.keys(seats).length, alive=Object.values(seats).filter(s=>s.alive).length;
    const lab = night ? ('Night '+(st.night||'')).trim() : (/[A-Z]/.test(st.phase||'') ? ('Day '+(st.day||'')).trim() : '');
    dayboxEl.className = night ? 'night' : '';
    dayboxEl.innerHTML = (lab?`<div class="dl">${esc(lab)}</div>`:'') + `<div class="dv">${alive} <span>of ${total} alive</span></div>`;
  }
}

function add(kind,html){ const d=document.createElement('div'); d.className='line k-'+kind; d.innerHTML=html; logEl.appendChild(d); scrollSoon(logEl); }

// Animated "thinking" pill at the foot of the log — which seats have a model call in flight.
function renderThinkbar(){
  const el=$('#thinkbar'); if(!el) return;
  if(!thinkingSeats.size){ el.classList.remove('on'); el.innerHTML=''; return; }
  const names=[...thinkingSeats.keys()].map(s=>aliasOf(seats[s]&&seats[s].name)).filter(Boolean);
  const label = names.length===0 ? 'thinking' : names.length<=3 ? names.join(', ')+' thinking' : names.length+' models thinking';
  el.innerHTML=`<span class="think"><span class="dots"><i></i><i></i><i></i></span><span class="who">${esc(label)}</span></span>`;
  el.classList.add('on');
}
function clearThinking(){ thinkingSeats.clear(); renderThinkbar(); paintSeatStates(); }
// Paint per-seat activity straight onto the existing DOM. Deliberately NOT a layoutCircle()
// call: these flip many times a turn, and a relayout would restart token animations.
function paintSeatStates(){
  if(!circleEl) return;
  circleEl.querySelectorAll('.seat[data-seat]').forEach(el=>{
    const s=+el.dataset.seat, av=el.querySelector('.avatar'); if(!av) return;
    const waiting = thinkingSeats.has(s) && ttsSeat!==s, speaking = ttsSeat===s;
    const what = waiting ? (thinkingSeats.get(s)||'speak') : '';
    el.dataset.what = what;                               // colours the bloom (CSS [data-what])
    av.title = what ? `${aliasOf(seats[s]&&seats[s].name)||''} — ${THINK_LABEL[what]||'thinking'}` : '';
    av.classList.toggle('waiting', waiting);
    av.classList.toggle('speaking', speaking);
    // Both blooms hang off the seat wrapper — .avatar is overflow:hidden and would crop them.
    el.classList.toggle('waiting', waiting);
    el.classList.toggle('speaking', speaking);
  });
}

// ---- Streaming pure-text turns (chat / public speech / post-game) render token by token ----
const streamState={};   // id -> {kind, seat, span, buf, held}
let replaying=false;     // true while old events are re-run on load: draw them, never speak them
// A public line in the log. Without `text` it's an empty line for a stream to fill.
function speakLine(seat, text){
  const d=document.createElement('div'); d.className='line k-speak';
  d.innerHTML=`<b>${esc(aliasOf(seats[seat]&&seats[seat].name))}</b>: <span class="stream-text${text==null?' streaming':''}"></span>`;
  logEl.appendChild(d); const span=d.querySelector('.stream-text');
  if(text!=null){ span.textContent=text; scrollSoon(logEl); }
  return span;
}
function streamStart(evt){
  const id=evt.id, kind=evt.stream_kind, seat=evt.seat; let span=null;
  if(kind==='speak' && ttsOn && !replaying){
    // A voiced line is held back and shown when its voice starts (see ttsSpeak), so the board
    // stays in step with what you hear while the next seats are already being written.
    streamState[id]={kind, seat, span:null, buf:'', held:true}; return;
  }
  if(kind==='speak'){
    span=speakLine(seat);
  } else if(kind==='postgame'){
    const d=document.createElement('div'); d.className='line k-postgame';
    d.innerHTML=`<span class="pg-who" style="color:${labelColorOf(seats[seat]&&seats[seat].name)}">${esc(aliasOf(evt.name))}</span> <span class="pg-role">was the ${esc(evt.role||'?')}</span>: <span class="stream-text streaming"></span>`;
    logEl.appendChild(d); span=d.querySelector('.stream-text');
  } else if(kind==='night'){
    const d=document.createElement('div'); d.className='line k-night';
    d.innerHTML=`&#127769; <span class="night-who" style="color:${labelColorOf(seats[seat]&&seats[seat].name)}">${esc(aliasOf(seats[seat]&&seats[seat].name))}</span> <span class="night-role">(${esc(nameOf(evt.role))})</span>: <span class="stream-text streaming"></span>`;
    logEl.appendChild(d); span=d.querySelector('.stream-text');
  } else if(kind==='chat'){
    if(chatSeat===seat) span=chatBodyEl.querySelector('.cmsg.pending');   // the "thinking" bubble becomes the stream target
    if(span){ span.classList.remove('pending'); span.classList.add('streaming'); span.textContent=''; }
  }
  streamState[id]={kind, seat, span, buf:''};
  if(kind!=='chat') scrollSoon(logEl);
}
// A streamed line arrives a few characters at a time, hundreds of times a speech. Reading
// scrollHeight to scroll after each one forced a layout of the whole log every time; the text is
// still set at once, but the scroll now happens at most once a frame.
const scrollWant=new Set(); let scrollRaf=0;
function scrollSoon(el){
  scrollWant.add(el);
  if(!scrollRaf) scrollRaf=requestAnimationFrame(()=>{ scrollRaf=0; scrollWant.forEach(x=>{ x.scrollTop=x.scrollHeight; }); scrollWant.clear(); });
}
function streamDelta(evt){
  const st=streamState[evt.id]; if(!st) return; st.buf+=evt.delta;
  if(st.span){ st.span.textContent=st.buf; scrollSoon(st.kind==='chat'?chatBodyEl:logEl); }
}
function streamEnd(evt){
  const st=streamState[evt.id], text=(evt.text||(st&&st.buf)||'').trim();
  if(st&&st.held){
    delete streamState[evt.id];
    if(text) ttsSpeak(st.seat, text, ()=>speakLine(st.seat, text));
    return;
  }
  if(st&&st.span){ st.span.textContent=text; st.span.classList.remove('streaming'); }
  if(st && !text && st.kind!=='chat'){   // the call failed: no empty "Flash:" line, and nothing cached, so a click asks again
    const line=st.span&&st.span.closest('.line'); if(line) line.remove();
    delete streamState[evt.id]; return;
  }
  if(st){
    if(st.kind==='postgame'){ postgameComments[st.seat]=text; }
    else if(st.kind==='chat'){ chatStreamFinal(st.seat, text); }
    // Narrate LIVE spoken turns only (never backlog replay below) — the seat's own voice.
    if(!replaying && (st.kind==='speak' || st.kind==='night' || st.kind==='postgame')) ttsSpeak(st.seat, text);
    delete streamState[evt.id];
  } else if(evt.stream_kind==='postgame' && text){ showPostgame(evt.seat, text); }  // backlog with no live start
  else if(evt.stream_kind==='speak' && text){ renderSpeech({speaker_id:evt.seat, speaker_name:seats[evt.seat]&&seats[evt.seat].name, text, kind:'speak'}); }
}

// ---- ElevenLabs voice narration (optional; off by default) ------------------
// A LIVE spoken line is sent to /tts (which picks the seat's model voice from the
// library) and the returned clip is played. Clips play ONE AT A TIME through a queue
// so voices never overlap. The server caches by text, so this doesn't re-bill replays.
// Narration is ON by default now — it's the point of the arena. Only an explicit '0' (the ST
// having turned it off) keeps it quiet, so a fresh browser starts with voices.
let ttsOn=true; try{ ttsOn = localStorage.getItem('botc.tts')!=='0'; }catch(e){}
let ttsVolume=1; try{ const v=parseFloat(localStorage.getItem('botc.ttsVol')); if(v>=0 && v<=1) ttsVolume=v; }catch(e){}
const ttsQueue=[]; let ttsPlaying=false, ttsAudio=null, ttsSeat=null;   // ttsSeat = seat whose voice is playing
let ttsEnqueued=0;   // lines ever queued, so a caller can tell when the line it asked for has arrived
// Queue a line to be spoken. `show` (optional) draws it on the board; it runs when the voice
// starts, or straight away if there's no voice. The clip is fetched now, so it's ready by then.
function ttsSpeak(seat, text, show){
  // NOTE: deliberately no document.hidden check. This is narration you LISTEN to — dropping
  // lines because the tab wasn't foreground meant tabbing away silently lost whole speeches.
  const name = seats[seat] && seats[seat].name;
  if(!ttsOn || !text || !name){ if(show) show(); return; }
  const item={seat, name, text:text.slice(0,1200), show};
  item.clip=fetchClip(item);
  ttsQueue.push(item); ttsEnqueued++;
  pumpTts();
}
async function fetchClip(item){   // never rejects: {blob} or {error}
  try{
    const r=await fetch('/tts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:item.name, text:item.text})});
    if(!r.ok){ let msg=r.status; try{ msg=(await r.json()).error||msg; }catch(e){} return {error:msg}; }
    return {blob:await r.blob()};
  }catch(e){ return {error:String(e)}; }
}
async function pumpTts(){
  if(ttsPlaying || !ttsQueue.length || !ttsOn) return;
  const item=ttsQueue.shift(); ttsPlaying=true; let url=null, wd=0, finished=false;
  if(item.show) item.show();   // the line appears as its voice starts
  // done() is idempotent and watchdogged: if the browser stalls a clip (audio-device hiccup,
  // throttled tab, a play() promise that simply never settles), the watchdog forces completion
  // so nothing waiting on ttsSettle — the discussion pump, the nomination rite — can deadlock.
  const done=()=>{ if(finished) return; finished=true; clearTimeout(wd);
                   if(url) URL.revokeObjectURL(url); ttsPlaying=false; ttsAudio=null;
                   ttsSeat=null; paintSeatStates(); pumpTts(); };
  try{
    const clip=await item.clip;
    if(clip.error){
      statusEl.textContent='voice: '+clip.error;      // a silent failure is indistinguishable from "off"
      console.warn('TTS request failed:', clip.error);
      done(); return;
    }
    const blob=clip.blob; url=URL.createObjectURL(blob);
    const a=new Audio(url); ttsAudio=a; a.onended=done; a.onerror=done;
    a.volume=ttsVolume;
    a.playbackRate=1.0;    // natural speaking pace
    wd=setTimeout(done, Math.min(90, blob.size/16000 + 12)*1000);   // clip length (128kbps mp3) + margin
    ttsSeat=item.seat; paintSeatStates();      // glow starts with the voice, not the request
    a.play().catch(err=>{
      // Browsers block audio until the page has been interacted with. Swallowing this made
      // narration look broken with no clue why — say it out loud instead.
      statusEl.textContent = (err && err.name==='NotAllowedError')
        ? 'voice blocked by the browser — click anywhere on the page once to allow audio'
        : 'voice playback failed: '+((err&&err.message)||err);
      console.warn('TTS play failed:', err);
      done();
    });
  }catch(e){ statusEl.textContent='voice: '+e; console.warn('TTS error:', e); done(); }
}
function ttsStopAll(){ ttsQueue.splice(0).forEach(i=>{ if(i.show) i.show(); });   // still show what wasn't said
  if(ttsAudio){ try{ ttsAudio.pause(); }catch(e){} } ttsPlaying=false; ttsAudio=null; ttsSeat=null; paintSeatStates(); }
// Resolve once the table is SILENT again: everything queued has been said. The first
// loop waits briefly for this turn's clip to be queued at all — the audio is enqueued by
// the websocket stream_end, which can land just after the turn's HTTP response.
async function ttsSettle(grace=1500){
  if(!ttsOn) return;                                   // narration off → pace by generation only
  const t0=Date.now();
  while(Date.now()-t0 < grace && !ttsPlaying && !ttsQueue.length) await new Promise(r=>setTimeout(r,60));
  // Absolute cap: settle NEVER outlives the per-clip watchdogs by much. Waiting forever here
  // is how one stalled clip used to freeze the discussion pump and the nomination rite.
  while((ttsPlaying || ttsQueue.length) && Date.now()-t0 < 120000) await new Promise(r=>setTimeout(r,120));
}
// Resolve once the line requested after `n0` lines had been queued starts speaking (at once if
// it was a pass or voices are off). The next model call starts then, so it's written while
// this line is heard, but never runs more than one line ahead of the voices.
async function speechStarted(n0){
  if(!ttsOn) return;
  const t0=Date.now();
  while(ttsEnqueued<=n0 && Date.now()-t0 < 1500) await new Promise(r=>setTimeout(r,60));
  while(ttsQueue.length && Date.now()-t0 < 120000) await new Promise(r=>setTimeout(r,120));
}

// ---- AI public speech: a line in the log AND a bubble over the speaker's token ----
const bubbleEls={};   // seat -> its one live bubble (a new statement replaces the old)
function showBubble(seat, name, text){
  const host=$('#bubbles'), c=tokenCenter(seat);
  if(!host || !c || !text) return;
  const old=bubbleEls[seat]; if(old){ if(old._t) clearTimeout(old._t); old.remove(); }
  const el=document.createElement('div'); el.className='bubble';
  el.style.left=c.x+'px'; el.style.top=(c.y-22)+'px';
  el.innerHTML=`<span class="who" style="color:${labelColorOf(name)}">${esc(aliasOf(name))}</span>${esc(text)}`;
  host.appendChild(el); bubbleEls[seat]=el;
  const life=Math.min(15000, 4500+text.length*45);   // longer lines linger longer
  el._t=setTimeout(()=>{ el.classList.add('fading');
    setTimeout(()=>{ if(bubbleEls[seat]===el){ el.remove(); delete bubbleEls[seat]; } }, 520); }, life);
}
function renderSpeech(entry){
  if(!entry) return;
  const name=entry.speaker_name||'', seat=entry.speaker_id, text=entry.text||'';
  if(entry.kind==='st' || seat===-1){ add('st', `<span class="who">Storyteller:</span> ${esc(text)}`); return; }
  add(entry.kind==='nomination'?'nomination':'speak', `<b>${esc(aliasOf(name))}</b>: ${esc(text)}`);
}

function renderRef(which){
  which=which||refTab; refTab=which;
  if(replaying){ replayDeferred.add('ref'); return; }
  if(!refData) return; const b=$('#refbody');
  if(which==='script'){ b.innerHTML=TEAMS.map(t=>{ const rows=refData.script.filter(r=>r.team===t); if(!rows.length)return'';
    return `<div class="teamhdr">${t} (${rows.length})</div>`+rows.map(r=>`<div class="role"><img class="ric" src="${ICON(r.id)}" onerror="this.style.display='none'"><span class="rn" style="color:${TCOL[t]}">${esc(r.name)}</span><div class="ra">${esc(r.ability)}</div></div>`).join(''); }).join('');
  } else { const rows=which==='first'?refData.first_night:refData.other_night; const ip=inPlayInfo();
    const nSeats=Object.keys(seats).length, tonight=dealt && /NIGHT/.test((lastPhase&&lastPhase.phase)||'');
    loadNightDone();
    // First pass: what each row is tonight. Second: which wakeable row is next.
    const info=rows.map(r=>{
      let off=false, dead=false, h=[], cond=null;
      if(ip){ if(r.kind==='character') off=!ip.ids.has(r.id);
        // Minion and Demon info only happen at 7 or more players (their own reminders say so).
        else if(r.name==='Minion info') off=!ip.hasMinion || nSeats<7;
        else if(r.name==='Demon info') off=!ip.hasDemon || nSeats<7; }
      if(ip && !off){
        h = r.kind==='character' ? nightHolders(r.id) : r.name==='Minion info' ? teamHolders('minion') : r.name==='Demon info' ? teamHolders('demon') : [];
        // Nobody left to wake: every holder died before tonight. A seat killed tonight (held for
        // dawn) misses anything after the kill, except the Ravenkeeper, who wakes BECAUSE of it.
        if(r.kind==='character') dead=h.length>0 && !h.some(x=>x.alive || (x.tonight && r.id==='ravenkeeper'));
        if(which==='other' && !dead) cond=wakeCondition(r.id, h);
      }
      const key=r.id||r.name;
      const wake=tonight && !off && !dead && h.length>0 && (!cond || cond.ok);
      const done=wake && h.every(x=>nightDone.has(key+'|'+x.seat));
      return {r, key, off, dead, h, cond, wake, done};
    });
    const next=(info.find(x=>x.wake && !x.done)||{}).key;
    b.innerHTML=info.map(({r,key,off,dead,h,cond,wake,done})=>{
      const who=h.map(x=>`<span class="nh${x.alive?'':' gone'}${nightDone.has(key+'|'+x.seat)?' hdone':''}"${wake?` data-nseat="${x.seat}" title="Open ${esc(x.label)}'s chat with a starter message"`:''}>`
        +`${x.alive?'':'&#128128;'}${esc(x.label)}${x.drunk?' (Drunk)':''}</span>`).join(', ');
      return `<div class="nrow ${r.kind}${off?' off':''}${dead?' dead':''}${cond&&!cond.ok?' condno':''}${wake?' wake':''}${done?' done':''}${key===next?' next':''}" data-nkey="${esc(key)}">`
        +(wake?`<span class="nchk" data-nchk="1" title="${done?'Mark as not done':'Mark as done'}">${done?'&#10003;':''}</span>`:'')
        +(r.id?`<img class="nic" src="${ICON(r.id)}" onerror="this.style.display='none'">`:'')+`<span class="nn">${esc(r.name)}</span>`
        +(who?`<span class="nwho">&middot; ${who}</span>`:'')
        +(cond?`<div class="ncond ${cond.ok?'yes':'no'}">${esc(cond.why)}</div>`:'')
        +(r.reminder?`<div class="nc">${esc(r.reminder)}</div>`:'')+`</div>`;
    }).join(''); }
}
// ---- The night sheet as the Storyteller's checklist --------------------------------------------
// Clicking a holder (or a row) opens their chat with a starter message for that wake, the first
// blank selected. Sending it ticks them off; the next row to do is lit. The tick list is kept per
// game and night in this tab (sessionStorage), so a reload doesn't lose it.
let executedToday=[];          // seats executed on the day just gone (st_state.executed_today)
const nightDone=new Set();     // `${rowKey}|${seat}`, done tonight
let nightDoneKey=null, nightTask=null;   // nightTask: {key, seat} while a chat opened from the sheet is pending
function nightKey(){ return 'botc.nd.'+(streamGame||'')+'.'+((lastPhase&&lastPhase.night)||0); }
function loadNightDone(){ const k=nightKey(); if(k===nightDoneKey) return; nightDoneKey=k; nightDone.clear();
  try{ JSON.parse(sessionStorage.getItem(k)||'[]').forEach(x=>nightDone.add(x)); }catch(e){} }
function saveNightDone(){ try{ sessionStorage.setItem(nightDoneKey, JSON.stringify([...nightDone])); }catch(e){} }
function teamHolders(team){
  return Object.keys(seats).map(Number).sort((a,b)=>a-b).filter(s=>teamOf(seats[s].character)===team)
    .map(s=>({seat:s, label:callName(s), alive:seats[s].alive!==false, tonight:!!seats[s].dies_at_dawn, drunk:false}));
}
// Characters that wake on other nights only when something happened. Without this they looked like
// every other row, so it was easy to wake someone who shouldn't.
function wakeCondition(cid, h){
  if(cid==='undertaker') return executedToday.length
    ? {ok:true, why:`${executedToday.map(callName).join(' and ')} ${executedToday.length>1?'were':'was'} executed today`}
    : {ok:false, why:'Only after an execution today; nobody was executed'};
  if(cid==='ravenkeeper') return h.some(x=>x.tonight) ? {ok:true, why:'Killed tonight: wakes to learn a character'}
                                                       : {ok:false, why:'Only if killed tonight'};
  if(cid==='scarletwoman'){ const gone=Object.values(seats).some(p=>p.character==='imp' && p.alive===false && !p.dies_at_dawn);
    return gone ? {ok:true, why:'The Demon is dead: if she became the Imp, tell her'} : {ok:false, why:'Only if the Demon died today'}; }
  return null;
}
function nightStarter(key, seat){
  const n=(lastPhase&&lastPhase.night)||1;
  const names=ids=>ids.map(callName).join(', ');
  const ids=Object.keys(seats).map(Number).sort((a,b)=>a-b), team=t=>ids.filter(s=>teamOf(seats[s].character)===t);
  switch(key){
    case 'Minion info': { const others=team('minion').filter(x=>x!==seat);
      return `You are a Minion. The Demon is ${names(team('demon'))||'___'}.`+(others.length?` Your fellow Minion${others.length>1?'s are':' is'} ${names(others)}.`:''); }
    case 'Demon info': { const m=team('minion'), bl=(bluffs||[]).filter(Boolean).map(c=>nameOf(c)||c);
      return `You are the Demon. Your Minion${m.length===1?' is':'s are'} ${names(m)||'___'}. Three characters not in play, safe to bluff: ${bl.length?bl.join(', '):'___'}.`; }
    case 'poisoner': return `Night ${n}: who do you poison tonight?`;
    case 'monk': return `Night ${n}: who do you protect tonight? (Not yourself.)`;
    case 'imp': return `Night ${n}: who do you kill tonight?`;
    case 'scarletwoman': return `The Demon has died. You are now the Imp.`;
    case 'washerwoman': case 'librarian': case 'investigator': return `Night ${n}: one of ___ and ___ is the ___.`;
    case 'chef': return `Night ${n}: you learn ___.`;
    case 'empath': return `Night ${n}: you learn ___.`;
    case 'fortuneteller': return `Night ${n}: choose two players, and I'll tell you whether either of them is the Demon.`;
    case 'butler': return `Night ${n}: choose your master (not yourself). Tomorrow you may only vote if they vote too.`;
    case 'undertaker': { const x=executedToday[0];
      return x!=null && seats[x] ? `Night ${n}: the player executed today, ${callName(x)}, was the ${nameOf(seats[x].character)||'___'}.` : `Night ${n}: the player executed today was the ___.`; }
    case 'ravenkeeper': return `You died tonight. Choose a player, and you'll learn their character.`;
    case 'spy': return `Night ${n}: here is the Grimoire.\n\n`+grimoireText();
    default: return `Night ${n}: ___`;
  }
}
// The starter last put in the box. An untouched one is replaced by the next row's, and cleared on
// close; anything the Storyteller typed is left alone. (Without this, closing one row's chat unsent
// and opening another sent the first row's message.)
let lastStarter=null;
async function openNightTask(key, seat){
  nightTask={key, seat};
  await openChat(seat);
  const v=chatTextEl.value.trim();
  if(!v || v===(lastStarter||'').trim()){
    chatTextEl.value=lastStarter=nightStarter(key, seat);
    const i=chatTextEl.value.indexOf('___');
    chatTextEl.focus(); if(i>=0) chatTextEl.setSelectionRange(i, i+3);
  }
}
$('#refbody').addEventListener('click', e=>{
  const row=e.target.closest('.nrow.wake'); if(!row) return;
  const key=row.dataset.nkey, info=rowHolders(key);
  if(e.target.closest('[data-nchk]')){   // the tick box: toggle the whole row by hand
    const all=info.every(x=>nightDone.has(key+'|'+x.seat));
    info.forEach(x=>all ? nightDone.delete(key+'|'+x.seat) : nightDone.add(key+'|'+x.seat));
    saveNightDone(); renderRef(); return;
  }
  const hs=e.target.closest('[data-nseat]');
  const seat = hs ? +hs.dataset.nseat : ((info.find(x=>!nightDone.has(key+'|'+x.seat))||info[0]||{}).seat);
  if(seat!=null) openNightTask(key, seat);
});
function rowHolders(key){
  return key==='Minion info' ? teamHolders('minion') : key==='Demon info' ? teamHolders('demon') : nightHolders(key);
}
// The seats the Storyteller wakes for a character: whoever holds it, or (a Drunk) believes they
// do. `tonight` = killed this night and held for dawn (dead on the board, not yet to the seats).
function nightHolders(cid){
  return Object.keys(seats).map(Number).sort((a,b)=>a-b).filter(s=>{ const x=seats[s];
      return x.character===cid || (x.believed===cid && x.character==='drunk'); })
    .map(s=>{ const x=seats[s];
      return {seat:s, label:callName(s), alive:x.alive!==false, tonight:!!x.dies_at_dawn,
              drunk:x.character==='drunk' && x.believed===cid}; });
}
// The reference panel follows the clock: dusk opens tonight's wake order (the first-night sheet on
// Night 1, the other-nights sheet after), dawn goes back to the script. Only on the change itself,
// so a tab the Storyteller picks by hand stays put until the next dusk or dawn.
function setRefTab(t){
  document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('active', x.dataset.t===t));
  renderRef(t);
}
function followPhase(prev, st){
  if(!st || !st.phase) return;
  const wasNight=/NIGHT/.test((prev&&prev.phase)||''), isNight=/NIGHT/.test(st.phase);
  if(isNight && (!wasNight || (prev&&prev.night)!==st.night)) setRefTab(st.night>1 ? 'other' : 'first');
  else if(!isNight && wasNight) setRefTab('script');
}

/* overlays */
function closeOverlay(){ if(masterAsk && overlay.querySelector('.masterpanel')){ const r=masterAsk; masterAsk=null; r(null); }
  if(demonAsk && overlay.querySelector('.demonpanel')) demonAsk=false; overlay.classList.remove('on'); overlay.innerHTML=''; if(typeof talksView!=='undefined') talksView=null;
  if(typeof costView!=='undefined'){ costView=false; const t=document.getElementById('costTip'); if(t) t.style.display='none'; } }
overlay.onclick=e=>{ if(e.target===overlay) closeOverlay(); };
// `disable` is optional: a predicate over the script row. Disabled entries grey out and go dead —
// they keep their slot so the script still reads as the script, they just can't be chosen.
// `extra` is optional: {html, onClick} for a control above the list (used for the alignment flip).
// disable(r) -> falsy (choosable), true, or a short reason string (shown in the token's title).
// opts.tokens: round tokens like the bag builder instead of the button list; a team with nothing
// choosable is left out entirely (for a bluff that's all of evil — rows of grey are just noise).
function pickRole(title, cb, disable, extra, opts){
  if(opts&&opts.tokens){
    overlay.innerHTML=`<div class="panel tokpanel"><h3>${esc(title)}</h3>${extra?extra.html:''}`+TEAMS.map(t=>{
      const rows=refData.script.filter(r=>r.team===t);
      if(!rows.some(r=>!(disable&&disable(r)))) return '';
      const evil=(t==='minion'||t==='demon');
      return `<div class="teamhdr" style="color:${TCOL[t]}">${t}</div><div class="picktoks">`+rows.map(r=>{
        const why=disable&&disable(r), off=!!why;
        const title=`${r.name}${typeof why==='string'?' — '+why:''}\n\n${r.ability||''}`;
        return `<div class="token ${evil?'align-evil':'align-good'}${off?' off':''}" data-cid="${r.id}" title="${esc(title)}">`
          +`<div class="tface"><img class="ic" src="${ICON(r.id)}" alt="" onerror="this.style.display='none'">`
          +`<svg class="curve" viewBox="0 0 74 74"><defs><path id="pkarc-${r.id}" d="M 3.51,42.88 A 34,34 0 0 0 70.49,42.88"/></defs>`
          +`<text font-size="9" style="fill:${TXTCOL[t]}"><textPath href="#pkarc-${r.id}" startOffset="50%" text-anchor="middle">${esc(r.name.toUpperCase())}</textPath></text></svg></div></div>`;
      }).join('')+`</div>`; }).join('')+`</div>`;
    overlay.classList.add('on');
    overlay.querySelectorAll('.picktoks .token:not(.off)').forEach(el=>el.onclick=()=>{ closeOverlay(); cb(el.dataset.cid); });
    if(extra) overlay.querySelectorAll('[data-extra]').forEach(b=>b.onclick=()=>{ closeOverlay(); extra.onClick(b.dataset.extra); });
    return;
  }
  overlay.innerHTML=`<div class="panel"><h3>${esc(title)}</h3>${extra?extra.html:''}`+TEAMS.map(t=>{ const rows=refData.script.filter(r=>r.team===t); if(!rows.length)return'';
    return `<div class="teamhdr">${t}</div><div class="picker">`+rows.map(r=>{
      const off=!!(disable&&disable(r));
      // No inline colour when off, or it would beat .pick.off's faint colour (inline always wins).
      return `<div class="pick${off?' off':''}" data-cid="${r.id}"${off?'':` style="color:${TCOL[t]}"`}>`
            +`<img class="pic" src="${ICON(r.id)}" onerror="this.style.display='none'">${esc(r.name)}</div>`;
    }).join('')+`</div>`; }).join('')+`</div>`;
  overlay.classList.add('on');
  overlay.querySelectorAll('.pick:not(.off)').forEach(el=>el.onclick=()=>{ closeOverlay(); cb(el.dataset.cid); });
  if(extra) overlay.querySelectorAll('[data-extra]').forEach(b=>b.onclick=()=>{ closeOverlay(); extra.onClick(b.dataset.extra); });
}
// Characters actually in play = the TRUE tokens on the seats. Deliberately not the believed ones:
// a Drunk who thinks they're the Chef means the Drunk is in play and the Chef is not, so the Chef
// is still fair game to bluff.
const charsInPlay=()=> new Set(Object.values(seats).map(s=>s.character).filter(Boolean));
// Right-clicking a token opens this: pick a new character, or flip the alignment on its own.
// Alignment used to live on the token's bottom half, which is now the reminder picker — so it needs
// a home, and "keep the character, swap the side" is exactly a character-menu action.
function characterMenu(seat){
  const s=seats[seat]||{}, al=String(s.alignment||'').toLowerCase();
  const other = al==='evil' ? 'GOOD' : 'EVIL';
  // Anyone living can shoot once a game, by day: a bluffed shot is as legal as a real one.
  const canShoot = s.alive && !shot && !haveShot.has(seat) && lastPhase && !/NIGHT/.test(lastPhase.phase||'');
  pickRole(`${aliasOf(s.name)} — change character`,
    cid=>op({op:'set_character',seat,cid}),
    null,
    { html:`<div class="algrow"><button class="algbtn" data-extra><i>Flip alignment to <b>${other}</b></i><span>keeps the character</span></button>`
        +(canShoot?`<button class="algbtn" data-extra="shot"><i>Slayer shot&hellip;</i><span>they claim Slayer and shoot someone</span></button>`:'')+`</div>`,
      onClick:x=> x==='shot' ? shotMenu(seat) : op({op:'toggle_alignment',seat}) });
}
// A reminder token's face: the owning character's icon in the middle, the token's own text curved
// round the bottom. Deliberately the SAME arc a character token's name rides (r=34 through the
// bottom of a 74-unit box), so a reminder reads as the same kind of object as the role it came from.
// Each textPath needs its own id: duplicate ids and every textPath on the page resolves to whichever
// came first, so all sixteen tokens would end up wearing the same word.
let rtokUid=0;
function rtokFace(token, character){
  const id='rmarc'+(++rtokUid);
  // A reminder shows its character's symbol; the custom token (no character) gets the official
  // botc.app generic "custom" mark — the gold squiggle (characters/generic/custom.webp).
  const src = character ? ICON(character) : '/assets/custom.webp';
  return `<img class="rtic" src="${src}" alt="" onerror="this.style.display='none'">`
    +`<svg class="curve" viewBox="0 0 74 74"><defs><path id="${id}" d="M 3.51,42.88 A 34,34 0 0 0 70.49,42.88"/></defs>`
    +`<text font-size="9"><textPath href="#${id}" startOffset="50%" text-anchor="middle">${esc(String(token).toUpperCase())}</textPath></text></svg>`;
}
// What a placed token says on hover. A bluff and a custom note aren't "<token> — <character>".
function rtokTitle(c){
  if(c.kind==='bluff')  return `Bluffing ${nameOf(c.character)} (click to remove)`;
  if(c.kind==='custom') return `${c.token} — Storyteller note (click to remove)`;
  return `${c.token} — ${nameOf(c.character)||c.character} (click to remove)`;
}
// ---- Placing a reminder token: it rides the owner's flip in, then slides over ----
const RM_SPAWN_MS=420, RM_TRAVEL_MS=520, RM_LEAVE_MS=380;
// Only when it spins in at the centre: a beat to read it before it sets off. An owned token doesn't
// need one — the 900ms flip it rode in on is its own pause.
const RM_CENTRE_HOLD_MS=260;
let flyingRm=null, flyT=null;   // the token currently in transit — its chip is held back until it lands
let bluffHidden=null, bluffHomeT=null;   // a bluff on its way back to the bar — kept out of it until it lands
// Every travelling token is built the same way: positioned on `translate`, moved on `transform`.
// `cls` picks the entrance (from-owner / from-centre / moving / leaving); `vars` its timings.
function mkFlyer(token, character, cls, from, to, vars, life){
  const el=document.createElement('div');
  el.className='rmfly rtok '+cls;
  el.style.cssText=`--sc:${circleEl.style.getPropertyValue('--sc')||1};--rsc:${RSCALE.toFixed(3)};`
    +`translate:${from.x.toFixed(1)}px ${from.y.toFixed(1)}px;`
    +`--dx:${(to.x-from.x).toFixed(1)}px;--dy:${(to.y-from.y).toFixed(1)}px;`+(vars||'');
  el.innerHTML=rtokFace(token, character);
  $('#rmfly').appendChild(el);
  // Its OWN timer, deliberately not one of the shared ones: those get cleared when the next token is
  // placed, and this must not be. Sharing one stranded the previous token on the board for good.
  setTimeout(()=>el.remove(), (life||0)+60);
  return el;
}
// Where a seat's TOKEN sits. Not the avatar: the token hangs inward off the ring by TOK.
function tokenCenter(seat){
  const i=geo.ids.indexOf(seat); if(i<0||!geo.n) return null;
  const a=-Math.PI/2 + i*2*Math.PI/geo.n;
  return { x:geo.cx+(geo.R-geo.TOK)*Math.cos(a), y:geo.cy+(geo.R-geo.TOK)*Math.sin(a) };
}
// Where the idx'th reminder in a seat's inward queue sits. This is what a travelling token aims at,
// so it stops exactly where its chip will be and simply becomes it — and it must be the slot this
// one will actually TAKE, not the first: land on slot 0 when the seat already holds two and the
// token would visibly jump two places inward the moment the chip took over.
function chipAnchor(seat, idx){
  const i=geo.ids.indexOf(seat); if(i<0||!geo.n) return null;
  const a=-Math.PI/2 + i*2*Math.PI/geo.n, d=geo.R-(geo.EXTRA+(idx||0)*geo.RMSTEP);
  return { x:geo.cx+d*Math.cos(a), y:geo.cy+d*Math.sin(a) };
}
// By TRUE character: a Drunk who believes they're the Washerwoman is not the Washerwoman, and
// has no business throwing her tokens.
function seatOfCharacter(cid){
  for(const s of Object.keys(seats).map(Number)) if(seats[s] && seats[s].character===cid) return s;
  return null;
}
// Taking one off the board: the chip itself is gone the moment the server echoes the removal, so the
// spin-out is a ghost left standing in its place. Same object, same spot — it just isn't the live
// chip any more, which is what lets it outlive the re-render that deletes it.
function spinOutReminder(idx){
  const host=$('#rmfly'), t=reminderTokens[idx];
  if(!host || !t || !geo.n) return;
  // Its place in ITS OWN seat's queue — not its index in the flat list, which counts every seat.
  const mine=reminderTokens.filter(x=>x.seat===t.seat);
  const p=chipAnchor(t.seat, mine.indexOf(t));
  if(!p) return;
  mkFlyer(t.token, t.character, 'leaving', p, p, `--out:${RM_LEAVE_MS}ms`, RM_LEAVE_MS);
}
// A bluff isn't destroyed when it comes off a player — it goes back to the bar it came from, so it
// travels home rather than spinning out. The server has already put it back by the time it lands,
// which is why bluffHidden keeps it out of the bar until it gets there: otherwise it would be
// sitting in the slot AND flying towards it.
function flyBluffHome(idx){
  const t=reminderTokens[idx];
  if(!t || !geo.n) return false;
  const mine=reminderTokens.filter(x=>x.seat===t.seat);
  const from=chipAnchor(t.seat, mine.indexOf(t));
  const slot=Math.min(bluffs.filter(Boolean).length, 2);   // where the server will put it back
  const to=bluffSlotPos(slot);
  if(!from || !to) return false;
  bluffHidden=t.character;
  mkFlyer(t.token, t.character, 'moving bluff', from, to, `--fly:${RM_TRAVEL_MS}ms;--flydelay:0ms`, RM_TRAVEL_MS);
  clearTimeout(bluffHomeT);
  bluffHomeT=setTimeout(()=>{ bluffHidden=null; renderCorners(); }, RM_TRAVEL_MS);
  return true;
}
// Removing a token: a bluff goes home, anything else spins out of existence.
function removeReminderAt(i){
  const t=reminderTokens[i];
  if(!(t && t.kind==='bluff' && flyBluffHome(i))) spinOutReminder(i);
  op({op:'remove_reminder', index:i});
}
function flyReminder(target, token, character, kind){
  const host=$('#rmfly');
  if(!host || !geo.n) return;
  const idx=reminderTokens.filter(t=>t.seat===target).length;   // the slot it will take in the queue
  const to=chipAnchor(target, idx);                             // land on its resting place, not on the token
  if(!to) return;
  // The owning character summons it by turning their own token over, and the reminder rides the last
  // 90 degrees of that flip in (see .rmfly.from-owner). When no seat holds that character there is
  // nobody to flip, so it spins into existence over the middle of the board instead — the
  // Storyteller's own hand. That is the normal case for a good part of this picker, which is
  // script-scoped rather than in-play-scoped: the Washerwoman's "Wrong" is offered whether or not
  // she was dealt. It is also the usual case for "Is The Drunk", which is what MAKES a seat the
  // Drunk (though once one exists, that seat owns the character and will do the flip for any copy).
  const from0=seatOfCharacter(character), owned=(from0!=null);
  const from = owned ? tokenCenter(from0) : {x:geo.cx, y:geo.cy};
  // The flip is driven the way every other flip in here is: set the anim and let the server's echo
  // render it. Rendering it ourselves would consume pendingAnim, and the echo ~20ms later would
  // rebuild the token WITHOUT the class and kill the flip 20ms in.
  if(owned) pendingAnim[from0]={type:'summon'};
  // Travel starts when its entrance finishes — for an owned token that's when the flip lands (it has
  // been visible and turning with it since 65.2% of it). A centre-spawned one gets an extra beat to
  // be read before it sets off; the owned one already had the whole flip for that.
  const travelAt = owned ? FLIP_MS : RM_SPAWN_MS+RM_CENTRE_HOLD_MS;
  mkFlyer(token, character, (owned?'from-owner':'from-centre')+(kind==='bluff'?' bluff':''),
          from, to, `--spawn:${RM_SPAWN_MS}ms;--fly:${RM_TRAVEL_MS}ms;--flydelay:${travelAt}ms`,
          travelAt+RM_TRAVEL_MS);
  // Hold the chip back until it arrives: the server echoes the placement in ~20ms, which would
  // otherwise have the chip sitting there for the whole time the token is still on its way.
  flyingRm={seat:target, token, character};
  clearTimeout(flyT);
  flyT=setTimeout(()=>{ flyingRm=null; layoutCircle(); }, travelAt+RM_TRAVEL_MS);
}
// Reminder tokens are (token, character) pairs, never bare text: "Wrong" belongs to three different
// characters and "No Ability" to two, so the character travels with the pick and the icon is what
// tells them apart on screen. The title attribute spells the pairing out for anyone unsure.
// Why a token can't be placed, or null if it can. Two reasons: it's already on the board (each is a
// physical object — there is exactly one Washerwoman "Wrong"), or its character isn't in the game at
// all, so it has nothing to remind you of. Globals are exempt from the in-play rule (the Drunk's
// token is what MAKES a seat the Drunk, so it must stay live precisely when no Drunk is in play),
// and Custom from both — those are the ST's own words, and there can be any number of them.
// The Drunk is never dealt — it hides as a surplus Townsfolk. So the bag itself says whether a
// Drunk exists: dealt Townsfolk exceeding the script distribution for this seat count (Baron
// shifts the target by -2 TF / +2 Outsiders) means one of them is secretly the Drunk. If the
// counts match, there is no Drunk, and the token would only let the ST corrupt a legal bag.
// Once the token is placed the surplus disappears (that seat becomes the Drunk, an Outsider),
// so this also naturally forbids a second Drunk.
function drunkExpected(){
  const chars=Object.values(seats).map(s=>s.character).filter(Boolean);
  const n=chars.length, base=DIST[n]; if(!base) return false;
  let tf=base[0]; if(chars.includes('baron')) tf-=2;
  return chars.filter(c=>teamOf(c)==='townsfolk').length > tf;
}
function rmUnavailable(t, inPlay, used){
  if(t.kind==='custom') return null;
  if(used.has((t.character||'')+'|'+t.token)) return 'already on the board';
  if(t.character==='drunk' && t.kind==='reminder' && !drunkExpected())
    return 'no Drunk in this bag — the Townsfolk count matches the script';
  if(!t.global && !inPlay.has(t.character)) return (nameOf(t.character)||t.character)+' is not in play';
  return null;
}
function pickToken(title, cb){
  // Believed as well as true: a Drunk who thinks they're the Washerwoman is still shown her tokens,
  // so her reminders have to stay available even though no real Washerwoman was dealt.
  const inPlay=new Set();
  Object.values(seats).forEach(s=>{ if(s.character) inPlay.add(s.character); if(s.believed) inPlay.add(s.believed); });
  const used=new Set(reminderTokens.map(t=>(t.character||'')+'|'+t.token));
  overlay.innerHTML=`<div class="panel"><h3>${esc(title)}</h3><div class="rmpicker">`
    +tokensAvail.map((t,i)=>{
      const why=rmUnavailable(t, inPlay, used);
      const tip = why ? `${t.token} — ${why}`
                      : (t.kind==='custom' ? 'Write your own' : `${t.token} — ${nameOf(t.character)||t.character}`);
      return `<div class="rmtok rtok${why?' off':''}" data-i="${i}" title="${esc(tip)}">`
        +rtokFace(t.token, t.character)+`</div>`;
    }).join('')
    +`</div></div>`;
  overlay.classList.add('on');
  overlay.querySelectorAll('.rmtok:not(.off)').forEach(el=>el.onclick=()=>{
    const t=tokensAvail[+el.dataset.i];
    // The custom token has no words of its own yet — ask for them, and only then place it.
    if(t.kind==='custom') askText('Reminder text', s=>cb({token:s, character:'', kind:'custom'}));
    else { closeOverlay(); cb({...t, kind:t.kind||'reminder'}); }
  });
}
// Small text prompt in the same panel. The global key handler already ignores keys typed into an
// input, so Enter/Escape here can't also fire a board shortcut.
function askText(title, cb){
  overlay.innerHTML=`<div class="panel"><h3>${esc(title)}</h3>`
    +`<input class="tin" maxlength="20" placeholder="e.g. saw the Grimoire" spellcheck="false">`
    +`<div class="nombtns"><button class="nb run" data-ok>Place</button><button class="nb" data-cancel>Cancel</button></div></div>`;
  overlay.classList.add('on');
  const inp=overlay.querySelector('.tin');
  const go=()=>{ const v=inp.value.trim(); if(!v) return; closeOverlay(); cb(v); };
  overlay.querySelector('[data-ok]').onclick=go;
  overlay.querySelector('[data-cancel]').onclick=closeOverlay;
  inp.addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault(); go(); }
                                      else if(e.key==='Escape'){ closeOverlay(); } });
  inp.focus();
}
/* Player panel: clicking a seat opens the private ST↔LLM chat for that seat (plus what
   that seat has seen). Model↔model whispers live in the public log instead — one "Day X, Turn X" line
   per turn, which pops open that turn's conversations. */
let chatSeat=null; const chatHistory={};
let seatLogOpen=false, seatLogText='';   // the seat's own running log, as the model reads it
const chatEl=$('#chat'), chatHeadEl=$('#chatHead'), chatBodyEl=$('#chatBody'), chatTextEl=$('#chatText'),
      chatSeatLogEl=$('#chatSeatLog');
async function openChat(seat){
  chatSeat=seat; const s=seats[seat]; if(!s) return;
  if(!chatHistory[seat]){ try{ const r=await fetch('/st/chat?seat='+seat); const d=await r.json(); chatHistory[seat]=(d.history||[]).map(m=>({role:m.role,text:m.text})); }catch(e){ chatHistory[seat]=[]; } }
  await refreshSeatLog();
  renderChat(); chatEl.classList.add('on');
}
// A collapsible drawer showing everything this seat has seen and said.
async function refreshSeatLog(){
  if(chatSeat==null || !seatLogOpen) return;
  try{ const r=await fetch('/st/seat_log?seat='+chatSeat); const d=await r.json(); seatLogText=d.log||''; }catch(e){ seatLogText=''; }
  renderSeatLog();
}
function renderSeatLog(){
  if(!chatSeatLogEl) return;
  if(chatSeat==null){ chatSeatLogEl.innerHTML=''; return; }
  const head=`<button class="seatlog-head" id="seatLogToggle">${seatLogOpen?'▾':'▸'} What this seat has seen</button>`;
  chatSeatLogEl.innerHTML = seatLogOpen ? head+`<div class="seatlog-body"><div class="seat-log">${esc(seatLogText||'Nothing yet.')}</div></div>` : head;
  const t=$('#seatLogToggle'); if(t) t.onclick=()=>{ seatLogOpen=!seatLogOpen; renderSeatLog(); refreshSeatLog(); };
}
function closeChat(){ chatSeat=null; nightTask=null; if(lastStarter && chatTextEl.value.trim()===lastStarter.trim()) chatTextEl.value=''; lastStarter=null; chatEl.classList.remove('on'); }
function renderChat(){
  if(chatSeat==null) return; const s=seats[chatSeat]; if(!s) return;
  const lg=LOGO[s.name], col=colorOf(s.name);
  chatHeadEl.innerHTML=`${lg?`<div class="clogo" style="background:${col}"><img src="/logos/${lg}.png"${LOGOFILTER[lg]?` style="filter:${LOGOFILTER[lg]}"`:''}></div>`:''}`
    +`<div class="cnm"><b>${esc(s.name)}</b><span>${s.character?('Seat '+(chatSeat+1)+' &middot; '+esc(nameOf(s.character))):('Seat '+(chatSeat+1))}</span></div>`
    +`<button class="cclose" id="chatClose" title="Close">&times;</button>`;
  $('#chatClose').onclick=closeChat;
  const h=chatHistory[chatSeat]||[];
  chatBodyEl.innerHTML=h.length?h.map(m=>`<div class="cmsg ${m.role}${m.pending?' pending':''}">${esc(m.text)}</div>`).join('')
    :`<div id="chatEmpty">Message ${esc(s.name)} privately.<br>They reply as their seat.</div>`;
  chatBodyEl.scrollTop=chatBodyEl.scrollHeight;
  renderSeatLog();
  chatTextEl.focus();
}
async function sendChat(){
  if(chatSeat==null) return; const t=chatTextEl.value.trim(); if(!t) return;
  const seat=chatSeat, s=seats[seat]; const h=chatHistory[seat]=chatHistory[seat]||[];
  h.push({role:'st',text:t}); chatTextEl.value='';
  if(nightTask && nightTask.seat===seat){ loadNightDone(); nightDone.add(nightTask.key+'|'+seat); saveNightDone(); nightTask=null; renderRef(); }
  // Empty pending bubble — the reply streams into it (stream events fill it live; see streamStart/End).
  h.push({role:'llm', text:'', pending:true}); renderChat();
  try{
    const r=await fetch('/st/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seat,model:s.name,message:t})});
    if(!r.ok){ const d=await r.json(); const p=h.find(m=>m.pending); if(p){ p.pending=false; p.role='err'; p.text='error: '+(d.error||r.status); } if(chatSeat===seat) renderChat(); }
    // on success the stream (chatStreamFinal) already filled + finalized the bubble
  }catch(e){ const p=h.find(m=>m.pending); if(p){ p.pending=false; p.role='err'; p.text='error: '+e; } if(chatSeat===seat) renderChat(); }
}
// Finalize the streamed chat reply into history (called from streamEnd for kind='chat').
function chatStreamFinal(seat, text){
  const h=chatHistory[seat]; if(!h) return;
  const p=h.find(m=>m.pending);
  if(p){ p.pending=false; p.text=text||'(no reply)'; } else h.push({role:'llm', text:text||'(no reply)'});
  if(chatSeat===seat) renderChat();
}
$('#chatSend').onclick=sendChat;
chatTextEl.addEventListener('keydown',e=>{ if(e.key==='Enter'&&!e.shiftKey){ e.preventDefault(); sendChat(); } else if(e.key==='Escape'){ closeChat(); } });

// ---- Storyteller posts to the public log (narrator voice) ----
const stpubTextEl=$('#stpubText');
// The compose box grows with its content (to a cap) instead of scrolling inside one line.
// The box is border-box, so scrollHeight (content + padding) is its border short: setting height to
// it left the text 2px taller than the box and showed a scrollbar on a single line. Add the border
// back, and only allow scrolling once it has hit its cap.
function stpubAutosize(){
  const el=stpubTextEl; el.style.height='auto';
  const want=el.scrollHeight+(el.offsetHeight-el.clientHeight)+1;   // +1: fractional borders round (0.8px at 125%)
  el.style.height=Math.min(want,132)+'px'; el.style.overflowY = want>132 ? 'auto' : 'hidden';
}
stpubTextEl.addEventListener('input', stpubAutosize);
async function sendStPublic(){
  const t=stpubTextEl.value.trim(); if(!t) return;
  if(!dealt){ statusEl.textContent='deal a game first'; return; }
  stpubTextEl.value=''; stpubAutosize();
  try{ const r=await fetch('/st/public',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})});
    if(!r.ok){ const d=await r.json(); statusEl.textContent='public: '+(d.error||r.status); } }
  catch(e){ statusEl.textContent='public error: '+e; }
}
$('#stpubSend').onclick=sendStPublic;
stpubTextEl.addEventListener('keydown',e=>{ if(e.key==='Enter'&&!e.shiftKey){ e.preventDefault(); sendStPublic(); } });

// ---- Day-flow controls: run whispers, then a timed public discussion ----
const dayflowEl=$('#dayflow');
// Whisper rounds are the Storyteller's call each time (each day doesn't need the same amount). The
// default tracks how close the game is to its end: at 3 alive it's the last day, so 0; at 4-5 it's
// the second to last, so 1; otherwise 3. Once the ST changes it, that stands for the rest of the day.
const WR_MAX=8;
const whisperCfg={day:null, n:0, touched:false};
function whisperDefault(){ const alive=livingCount(); return alive<=3 ? 0 : alive<=5 ? 1 : 3; }
function whisperRounds(){
  const d=(lastPhase&&lastPhase.day)||0;
  if(whisperCfg.day!==d){ whisperCfg.day=d; whisperCfg.touched=false; }
  if(!whisperCfg.touched) whisperCfg.n=whisperDefault();
  return whisperCfg.n;
}
function renderDayFlow(){
  if(!dayflowEl) return;
  const night=/NIGHT/.test((lastPhase&&lastPhase.phase)||'');
  const show = dealt && !revealMode && !gameWinner && (!night || aiPhase.running);   // day-phase only, not after the game's ended
  if(!show){ dayflowEl.classList.remove('on'); dayflowEl.innerHTML=''; return; }
  dayflowEl.classList.add('on');
  // The client drives discussion, so its controls take precedence over the generic phase bar.
  if(disc.active){
    const st = shot ? 'Waiting for your ruling on the shot'
             : disc.pickArmed ? 'Click a seat to give them the floor'
             : disc.nomHold ? 'Paused for the nomination'
             : disc.paused ? (disc.busy?'Pausing — letting them finish…':'Paused') : (disc.round?`Discussion — round ${disc.round} of ${disc.rounds}`:'Discussion');
    dayflowEl.innerHTML=`<span class="df-run">${esc(st)}</span>`
      +`<button class="df-btn" data-df="pick">${disc.pickArmed?'Cancel pick':'Pick speaker'}</button>`
      +`<button class="df-btn" data-df="${disc.paused?'resume':'pause'}">${disc.paused?'Resume':'Pause'}</button>`
      +`<button class="df-btn stop" data-df="discend">End</button>`;
    return;
  }
  if(noms.active){
    const st = nomination ? 'Nominations — vote in progress'
             : noms.busy ? 'Nominations — choosing…'
             : `Nominations — ${Math.min(noms.idx, noms.order.length)} of ${noms.order.length} asked`;
    dayflowEl.innerHTML=`<span class="df-run">${esc(st)}</span>`
      +(noms.waiting && !nomination ? `<button class="df-btn" data-df="nomsnext">Next nomination</button>` : '')
      +`<button class="df-btn stop" data-df="nomsend">End nominations</button>`;
    return;
  }
  if(aiPhase.running){
    dayflowEl.innerHTML=`<span class="df-run">${esc(aiPhase.label||'AI phase running')}</span>`
      +`<button class="df-btn stop" data-df="stop">Stop</button>`;
    return;
  }
  const wr=whisperRounds();
  dayflowEl.innerHTML=`<span class="df-wr"><button class="df-btn" data-df="talks"${wr?'':' disabled'}>Whispers<small>${wr} round${wr===1?'':'s'}</small></button>`
    +`<button class="df-step" data-df="wr-" title="Fewer whisper rounds"${wr<=0?' disabled':''}>&minus;</button>`
    +`<button class="df-step" data-df="wr+" title="More whisper rounds"${wr>=WR_MAX?' disabled':''}>+</button></span>`
    +(discInterrupted ? `<button class="df-btn" data-df="disc" title="A reload cut the discussion short">Restart discussion</button>`
                      : `<button class="df-btn" data-df="disc">Public discussion</button>`)
    +(nomsOpenDay!=null && lastPhase && nomsOpenDay===lastPhase.day
      ? `<button class="df-btn" data-df="nomscont" title="Nominations were open before the reload; whoever has nominated or been nominated is skipped">Continue nominations</button>`
      : `<button class="df-btn" data-df="noms">Nominations</button>`);
}
// After replaying the history (Resume, or a reconnect): a discussion is driven by this page, so a
// reload ends it, and its 'phase_start' with no 'phase_done' left a "Public discussion" bar that
// never went away. Offer to restart it instead.
// Resuming replays the whole history, and every board update used to redraw the board and the hub
// along the way (a Day-3 game: ~100 ms in one block, growing with the game). They're deferred
// while replaying and drawn once here.
const replayDeferred=new Set();
function flushReplay(){
  const d=new Set(replayDeferred); replayDeferred.clear();
  if(d.has('hub')) renderHub();
  if(d.has('layout')) layoutCircle();
  if(d.has('corners')) renderCorners();
  if(d.has('ref')) renderRef();
}
function afterReplay(){
  flushReplay();
  renderShot();
  if(aiPhase.running && aiPhase.label==='Public discussion' && !disc.active){ aiPhase.running=false; discInterrupted=true; }
  renderDayFlow();
}

// ---- Nominations: one pass round the table -------------------------------------------------
// Everyone living who hasn't nominated today picks at once (a nominee, or pass); the picks are
// then taken in shuffled order. A pick starts the usual rite (accusation, defence, vote) and the
// pass waits for the Storyteller's Mark or Close. Anyone whose pick has been nominated by then
// chooses again; that call starts as soon as the votes are in, so it's usually ready in time.
let nomsOpenDay=null, discInterrupted=false;   // what a reload cut short (see afterReplay)
const noms={active:false, busy:false, waiting:false, order:[], idx:0, picks:{}, redo:{}, failed:new Set(), taken:new Set(), nominators:new Set()};
const seatName=s=>aliasOf(seats[s]&&seats[s].name)||('seat '+(s+1));
async function nomsChoose(list){
  const r=await fetch('/st/ai/nominations/choose',{method:'POST',headers:{'Content-Type':'application/json'},
                      body:JSON.stringify({seats:list, taken:[...noms.taken]})});
  const d=await r.json(); if(!r.ok) throw new Error(d.error||r.status);
  const errs=Object.entries(d.errors||{});
  errs.forEach(([s])=>noms.failed.add(+s));   // a failed call is not a pass: asked again at their turn
  if(errs.length) statusEl.textContent='nomination call failed: '+errs.map(([s,m])=>`${seatName(+s)} (${m})`).join('; ');
  return d;
}
async function nomsStart(cont){
  if(noms.active || nomination) return;
  if(disc.active) await discEnd();
  Object.assign(noms,{active:true, busy:true, waiting:false, order:[], idx:0, picks:{}, redo:{}, failed:new Set(), taken:new Set(), nominators:new Set()});
  renderDayFlow(); statusEl.textContent='Nominations: everyone is choosing…';
  try{
    // Continuing after a reload: they're already open, and the server already skips anyone who
    // has nominated or been nominated today.
    if(!cont) await fetch('/st/public',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:'Nominations are open.'})});
    const d=await nomsChoose(null);
    noms.order=d.order||[]; noms.picks=d.choices||{};
  }catch(e){ statusEl.textContent='nominations: '+e; noms.busy=false; nomsEnd(false); return; }
  noms.busy=false; nomsPump();
}
function nomsPrefetch(){
  if(!noms.active || !nomination) return;
  const t=nomination.nominee;
  noms.order.slice(noms.idx).forEach(s=>{
    if(noms.picks[s]===t && !noms.redo[s])
      noms.redo[s]=nomsChoose([s]).then(d=>(d.choices||{})[s]??null).catch(e=>{ statusEl.textContent='nominations: '+e; return null; });
  });
}
// After each nomination is Marked or Closed the pass holds until "Next nomination", so the
// Storyteller can end a nomination without the next one starting. With nobody left to ask it
// just closes.
function nomsAfterNomination(){
  if(!noms.active) return;
  if(noms.idx>=noms.order.length){ nomsEnd(true); return; }
  noms.waiting=true; renderDayFlow();
}
function nomsNext(){ if(!noms.active || nomination) return; noms.waiting=false; nomsPump(); }
async function nomsPump(){
  if(!noms.active || noms.busy || noms.waiting || nomination) return;
  noms.busy=true; renderDayFlow();
  try{
    while(noms.active && noms.idx<noms.order.length){
      const s=noms.order[noms.idx];
      if(noms.nominators.has(s) || !(seats[s]&&seats[s].alive)){ noms.idx++; continue; }
      let pick = noms.redo[s] ? await noms.redo[s] : noms.picks[s];
      if(noms.failed.delete(s)){   // their call failed: one more try, now
        statusEl.textContent=`${seatName(s)} is asked again…`;
        const d=await nomsChoose([s]); pick=(d.errors||{})[s] ? null : ((d.choices||{})[s]??null);
        noms.failed.delete(s);
      }
      if(pick!=null && noms.taken.has(pick)){   // their pick was nominated since: choose again
        statusEl.textContent=`${seatName(s)} chooses again…`;
        pick=((await nomsChoose([s])).choices||{})[s]??null;
      }
      noms.idx++;
      if(!noms.active) break;
      if(pick!=null && !noms.taken.has(pick)){
        noms.busy=false;
        startNomination(s, pick);
        renderDayFlow();
        runVote();     // accusation, defence, votes; the Storyteller then Marks or Closes
        return;
      }
    }
  }catch(e){ statusEl.textContent='nominations: '+e; }
  noms.busy=false;
  if(noms.active && noms.idx>=noms.order.length) nomsEnd(true); else renderDayFlow();
}
function nomsEnd(finished){
  if(!noms.active) return;
  noms.active=false; noms.busy=false; noms.waiting=false; renderDayFlow();
  if(finished) add('action','&#9878; Nominations closed: everyone has had their chance.');
  // Said either way: the seats learn it, and a reload then knows the pass is over.
  try{ fetch('/st/public',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:'Nominations are closed.'})}); }catch(e){}
}

// ---- Slayer shots ------------------------------------------------------------------------------
// Any living seat may claim Slayer and shoot, the Slayer or not. The server hears it in what they
// say and holds it here as `shot`; the board advises, the Storyteller rules, and the table is told
// the same two things whoever was shooting: they die, or nothing happens.
let shot=null, haveShot=new Set(), demonAsk=false, shotTold=false;
// A Scarlet Woman marked as the new Demon counts as it, even before her token is changed.
const isDemonSeat=s=>teamOf((seats[s]||{}).character)==='demon' || reminderTokens.some(t=>t.seat===s && t.token==='Is The Demon');
const SHOT_POLL_MS=80, sleepMs=ms=>new Promise(r=>setTimeout(r,ms));
// Resolves once no shot is waiting (nor the question of what the Demon's death means). With
// `expected`, a reply has just said there is one: give its board update a moment to land first.
async function shotRuled(expected){
  for(let t0=Date.now(); expected && !shot && Date.now()-t0<1500;) await sleepMs(SHOT_POLL_MS);
  while(shot || demonAsk) await sleepMs(SHOT_POLL_MS);
}
function setShot(evt){
  shot=evt.shot||null; haveShot=new Set(evt.have_shot||[]);
  if(!replaying) renderShot();
}
function renderShot(){
  const on=!!shot && dealt && !revealMode;
  shotbarEl.classList.toggle('on', on);
  if(!on){ shotbarEl.innerHTML=''; return; }
  const me=esc(callName(shot.shooter)), self=shot.shooter===shot.target, them=esc(callName(shot.target));
  const gone=!(seats[shot.target]&&seats[shot.target].alive);
  shotbarEl.innerHTML=`<div class="shtitle"><b>${me}</b> shoots <b>${self?'themselves':them}</b></div>`
    +`<div class="shwhy">${esc(shot.why.charAt(0).toUpperCase()+shot.why.slice(1))}.</div>`
    +`<div class="shbtns"><button class="nb${shot.kills?' sug':''}" data-shot="dies"${gone?' disabled':''}>${them} dies</button>`
    +`<button class="nb${shot.kills?'':' sug'}" data-shot="nothing">Nothing happens</button>`
    +`<button class="nb no" data-shot="no" title="They were only talking about shooting. The table isn't told anything.">Not a shot</button></div>`;
}
shotbarEl.addEventListener('click', async e=>{
  const b=e.target.closest('[data-shot]'); if(!b || b.disabled || !shot) return;
  const a=b.dataset.shot, target=shot.target, was=isDemonSeat(target);
  shotbarEl.querySelectorAll('button').forEach(x=>x.disabled=true);
  demonAsk = a==='dies' && was;   // held from here, so no seat speaks or votes before the question is answered
  await op({op:'rule_shot', dies: a==='no' ? null : a==='dies'});
  if(demonAsk) setTimeout(()=>{ if(shot){ demonAsk=false; renderShot(); } else demonDown(target); }, FLIP_MS+SETTLE_PAD_MS);
  else setTimeout(()=>{ if(shot) renderShot(); }, 600);   // the ruling didn't take (the status line says why): offer it again
});
// The Demon was shot. Good wins, unless an able Scarlet Woman was there with five or more alive.
function demonDown(target){
  if(isEnded()){ demonAsk=false; return; }
  const ids=Object.keys(seats).map(Number), living=ids.filter(s=>seats[s].alive);
  if(living.some(isDemonSeat)){ demonAsk=false; return; }
  const before=living.length+1, sw=living.find(s=>seats[s].character==='scarletwoman');
  const sick=sw!=null && reminderTokens.some(t=>t.seat===sw && t.kind==='reminder' && t.character==='poisoner');
  const takes=sw!=null && before>=5 && !sick, nm=sw!=null?esc(callName(sw)):'';
  const why = takes ? `${before} players were alive, so ${nm}, the Scarlet Woman, becomes the Demon and the game goes on.`
    : sw==null ? 'No Scarlet Woman is alive to take over, so good wins.'
    : sick ? `${nm} is the Scarlet Woman but is poisoned, so good wins.`
    : `${nm} is the Scarlet Woman, but only ${before} players were alive, so good wins.`;
  const opts=[...(takes?[['sw',`${nm} becomes the Demon`]]:[]), ['good','Good wins: end the game'], ['on','Keep playing']];
  overlay.innerHTML=`<div class="panel deathpanel demonpanel"><h3>${esc(callName(target))} was the Demon</h3><p class="muted">${why}</p>`
    +`<div class="deathopts">`+opts.map(([k,l],i)=>`<button class="btn${i?' ghost':''}" data-dd="${k}">${l}</button>`).join('')+`</div></div>`;
  overlay.classList.add('on');
  overlay.querySelectorAll('[data-dd]').forEach(b=>b.onclick=async()=>{
    const k=b.dataset.dd;
    if(k==='good'){ await endGameHold('GOOD'); return; }   // (its closeOverlay lets go of the floor)
    closeOverlay();
    if(k==='sw'){ op({op:'add_reminder', seat:sw, token:'Is The Demon', character:'scarletwoman', kind:'reminder'});
      statusEl.textContent=`${callName(sw)} is marked as the Demon. Tell them tonight, then change their character to the Imp.`; }
  });
}
// For a shot the page didn't hear: right-click the shooter's token, then pick who they shoot.
function shotMenu(seat){
  const ids=Object.keys(seats).map(Number).sort((a,b)=>a-b).filter(s=>seats[s].alive);
  overlay.innerHTML=`<div class="panel deathpanel"><h3>Who does ${esc(callName(seat))} shoot?</h3>`
    +`<p class="muted">You rule on it next. The table is told they claimed Slayer and shot.</p>`
    +`<div class="deathopts">`+ids.map(s=>`<button class="btn ghost" data-at="${s}">${esc(callName(s))}${s===seat?' (themselves)':''}</button>`).join('')+`</div></div>`;
  overlay.classList.add('on');
  overlay.querySelectorAll('[data-at]').forEach(b=>b.onclick=()=>{ closeOverlay(); op({op:'open_shot', shooter:seat, target:+b.dataset.at}); });
}

// ---- Public discussion: one turn per request, paced by the speaker's VOICE -------------
// The server no longer loops. This pulls a single turn, waits for that seat to finish
// speaking out loud, then pulls the next. Pause gates the NEXT request only — the seat
// currently talking always finishes their sentence.
const disc={active:false, paused:false, busy:false, turn:0, round:0, rounds:0, nomHold:false,
            pickArmed:false, override:null};   // ST override: armed by 'Pick speaker', consumed next turn
async function discStart(){
  try{
    const r=await fetch('/st/ai/discussion/start',{method:'POST'});
    const d=await r.json();
    if(!r.ok){ statusEl.textContent='discussion: '+(d.error||r.status); return; }
  }catch(e){ statusEl.textContent='discussion: '+e; return; }
  disc.active=true; disc.paused=false; disc.turn=0; disc.round=0; renderDayFlow(); discPump();
}
async function discPump(){
  if(!disc.active || disc.paused || disc.busy) return;
  disc.busy=true;
  const ov=disc.override; disc.override=null;   // consumed exactly once, even if the call fails
  try{
    await shotRuled();   // nobody speaks over a shot that's waiting for a ruling
    if(!disc.active || disc.paused){ disc.override=ov; disc.busy=false; renderDayFlow(); return; }
    const n0=ttsEnqueued;
    const r=await fetch('/st/ai/discussion/next',{method:'POST',headers:{'Content-Type':'application/json'},
                        body:JSON.stringify(ov!=null?{seat:ov}:{})});
    const d=await r.json();
    if(r.status===409 && /Slayer shot/.test(d.error||'')){   // called while this request was on its way
      await shotRuled(true); disc.override=ov; disc.busy=false; discPump(); return; }
    if(!r.ok){ statusEl.textContent='discussion: '+(d.error||r.status); disc.busy=false; discEnd(); return; }
    if(d.done){ disc.busy=false; discEnd(); return; }
    disc.turn=d.turn||disc.turn+1; disc.round=d.round; disc.rounds=d.rounds; renderDayFlow();
    if(!d.passed) await speechStarted(n0);   // the next seat writes while this one is heard
    if(d.shot) await shotRuled(true);        // unless it took a Slayer shot: that gets its ruling first
  }catch(e){ statusEl.textContent='discussion: '+e; disc.busy=false; discEnd(); return; }
  disc.busy=false;
  if(disc.active && !disc.paused) discPump(); else renderDayFlow();
}
function discPause(){ disc.paused=true; renderDayFlow(); }   // never cuts the current voice
function discResume(){ if(!disc.active) return; disc.paused=false; disc.nomHold=false; renderDayFlow(); discPump(); }
// A live nomination commandeers the floor: the discussion auto-pauses (the seat currently
// speaking still finishes its line and voice — pause only gates the NEXT turn) and resumes by
// itself when the nomination is Marked or Closed. A pause the ST set by hand is left alone.
function discNomPause(){ if(disc.active && !disc.paused){ disc.paused=true; disc.nomHold=true; renderDayFlow(); } }
function discNomResume(){ if(disc.active && disc.nomHold){ disc.nomHold=false; disc.paused=false; renderDayFlow(); discPump(); } }
async function discEnd(){
  const was=disc.active; disc.active=false; disc.paused=false; disc.turn=0; renderDayFlow();
  if(was){ try{ await fetch('/st/ai/discussion/end',{method:'POST'}); }catch(e){} }
}
async function dayFlowAction(a){
  if(a==='stop'){ try{ await fetch('/st/ai/stop',{method:'POST'}); statusEl.textContent='stopping…'; }catch(e){} return; }
  if(a==='disc'){ discInterrupted=false; discStart(); return; }
  if(a==='noms'){ nomsStart(); return; }
  if(a==='nomscont'){ nomsStart(true); return; }
  if(a==='nomsend'){ nomsEnd(false); return; }
  if(a==='nomsnext'){ nomsNext(); return; }
  if(a==='pause'){ discPause(); return; }
  if(a==='resume'){ discResume(); return; }
  if(a==='discend'){ discEnd(); return; }
  if(a==='pick'){ disc.pickArmed=!disc.pickArmed; renderDayFlow(); return; }
  if(a==='wr-' || a==='wr+'){
    whisperCfg.n=Math.max(0, Math.min(WR_MAX, whisperRounds()+(a==='wr+'?1:-1))); whisperCfg.touched=true;
    renderDayFlow(); return;
  }
  if(a!=='talks') return;
  const rounds=whisperRounds();
  if(!rounds) return;   // 0 rounds: no whispers this day
  const url = '/st/ai/private_talks';
  try{
    const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({rounds})});
    const d=await r.json(); if(!r.ok) statusEl.textContent='error: '+(d.error||r.status);
  }catch(e){ statusEl.textContent='error: '+e; }
}
dayflowEl.addEventListener('click',e=>{ const b=e.target.closest('[data-df]'); if(b) dayFlowAction(b.dataset.df); });

// Marking a player dead asks how. The board used to guess: whoever was on the block was the
// execution and any other day death a plain "died", so a Virgin's nominator (an execution by the
// rules) or a Slayer shot couldn't be recorded as what it was. Executions matter beyond the log:
// they end the day's story for the seats and are what the Undertaker learns about.
function askDeathCause(s){
  const night=/NIGHT/.test((lastPhase&&lastPhase.phase)||''), nm=esc(callName(s));
  const inPlay=cid=>Object.values(seats).some(p=>p.character===cid || p.believed===cid);
  const opts = night
    ? [['demon','Killed by the Demon'], ['other','Died some other way']]
    : [['execution', s===blockSeat ? `Executed (on the block with ${blockVotes})` : 'Executed'],
       ...(inPlay('slayer') ? [['slayer','Shot by the Slayer']] : []),
       ...(inPlay('virgin') ? [['virgin','Executed: nominated the Virgin']] : []),
       ['other','Died some other way']];
  overlay.innerHTML=`<div class="panel deathpanel"><h3>How did ${nm} die?</h3>`
    +(night?`<p class="muted">The death is held until dawn; the seats don't hear what caused it.</p>`:'')
    +`<div class="deathopts">`+opts.map(([k,l],i)=>`<button class="btn${i?' ghost':''}" data-by="${k}">${esc(l)}</button>`).join('')
    +`</div><div style="margin-top:10px"><button class="btn ghost" id="dcCancel">Cancel</button></div></div>`;
  overlay.classList.add('on');
  overlay.querySelectorAll('[data-by]').forEach(b=>b.onclick=()=>{ closeOverlay(); op({op:'toggle_alive', seat:s, by:b.dataset.by}); });
  $('#dcCancel').onclick=closeOverlay;
  const first=overlay.querySelector('[data-by]'); if(first) first.focus();   // Enter takes the first (most likely) answer
}
function seatManager(){
  // Mid-game the seats are fixed. Done used to rebuild them from this list, which blanked the
  // dealt board on this page (the server still had the game; only a reload brought it back).
  if(dealt && !isEnded()){
    const ids=Object.keys(seats).map(Number).sort((a,b)=>a-b);
    overlay.innerHTML=`<div class="panel"><h3>Seats &amp; models</h3>`
      +ids.map(s=>`<div class="srow"><label>Seat ${s+1}</label><span>${esc(seats[s].name||'')}</span></div>`).join('')
      +`<p class="muted" style="margin-top:10px">The seats are fixed while a game is dealt. End the game (hold G) or Abort it to change them.</p>`
      +`<div style="margin-top:12px"><button class="btn" id="done">Close</button></div></div>`;
    overlay.classList.add('on'); $('#done').onclick=closeOverlay; return;
  }
  let naming=false;   // the "Save as preset" name box is open
  function draw(){
    const n=seatSetup.length, mine=loadPresets();
    const same=p=>p.seats.length===n && p.seats.every((s,i)=>s===seatSetup[i]);
    const chip=(p,i,own)=>`<span class="preset${same(p)?' on':''}" data-pre="${own?'u':'b'}${i}" title="${esc(p.seats.map(aliasOf).join(', '))}">`
      +`${esc(p.name)} <span class="muted">${p.seats.length}</span>`
      +(own?`<span class="pdel" data-pdel="${i}" title="Delete this preset">&times;</span>`:'')+`</span>`;
    overlay.innerHTML=`<div class="panel"><h3>Seats &amp; models</h3>`
      +`<div class="srow" style="flex-wrap:wrap;align-items:flex-start"><label>Presets</label><div class="presets">`
      +BUILTIN_PRESETS.map((p,i)=>chip(p,i,false)).join('')+mine.map((p,i)=>chip(p,i,true)).join('')
      +(naming
        ? `<span class="presetsave"><input id="preName" maxlength="40" placeholder="Preset name" style="width:140px"> <button class="btn" id="preOk">Save</button> <button class="btn ghost" id="preNo">Cancel</button></span>`
        : `<button class="btn ghost" id="preSave" title="Save the seats below as a preset">+ Save current</button>`)
      +`</div></div>`
      +`<div class="srow"><label>Count</label><div class="stepper"><button id="dec" ${n<=5?'disabled':''}>&minus;</button><b style="color:var(--gold);font-size:16px">${n}</b><button id="inc" ${n>=15?'disabled':''}>+</button></div><span class="muted" style="margin-left:12px">Trouble Brewing: ${DIST[n].join(' / ')} (TF/OUT/MIN/DEM)</span></div><hr style="border-color:#4a141c">`
      +seatSetup.map((m,i)=>`<div class="srow"><label>Seat ${i+1}</label><select data-i="${i}">`+MODELS.map(x=>`<option ${x===m?'selected':''}>${esc(x)}</option>`).join('')+`</select></div>`).join('')
      +`<div style="margin-top:14px"><button class="btn" id="done">Done</button></div></div>`;
    overlay.classList.add('on');
    $('#dec').onclick=()=>{ if(seatSetup.length>5){ seatSetup.pop(); draw(); } };
    $('#inc').onclick=()=>{ if(seatSetup.length<15){ seatSetup.push(MODELS[seatSetup.length%MODELS.length]); draw(); } };
    overlay.querySelectorAll('select').forEach(sel=>sel.onchange=()=>{ seatSetup[+sel.dataset.i]=sel.value; draw(); });
    overlay.querySelectorAll('[data-pre]').forEach(el=>el.onclick=e=>{
      if(e.target.closest('[data-pdel]')) return;
      const k=el.dataset.pre, p=(k[0]==='b'?BUILTIN_PRESETS:mine)[+k.slice(1)];
      if(p){ seatSetup=p.seats.slice(); draw(); }
    });
    overlay.querySelectorAll('[data-pdel]').forEach(el=>el.onclick=()=>{
      const a=loadPresets(); a.splice(+el.dataset.pdel,1); savePresets(a); draw(); });
    const save=()=>{
      const name=($('#preName').value||'').trim(); if(!name) return;
      const a=loadPresets().filter(p=>p.name!==name);   // same name overwrites
      a.push({name, seats:seatSetup.slice()}); savePresets(a); naming=false; draw();
    };
    if(naming){
      const inp=$('#preName'); inp.focus();
      inp.onkeydown=e=>{ if(e.key==='Enter'){ e.preventDefault(); save(); } else if(e.key==='Escape'){ e.preventDefault(); e.stopPropagation(); naming=false; draw(); } };
      $('#preOk').onclick=save; $('#preNo').onclick=()=>{ naming=false; draw(); };
    } else $('#preSave').onclick=()=>{ naming=true; draw(); };
    $('#done').onclick=()=>{ closeOverlay(); syncSetupSeats(); };
  }
  draw();
}
// The bag builder (key 5): every character on the script as a round token, like the official
// Grimoire, with the bag itself as a tray at the top. Clicking a token flies it into the bag and
// clicking it there flies it home; its spot on the script keeps an empty ring so nothing reflows.
// Shuffle (or S) sends the bag's tokens home, then flies a random legal bag in one token at a time.
// The Drunk is never in the bag (official convention): it stays greyed out, and a Drunk is made after
// the deal by putting "Is The Drunk" on a Townsfolk, so that bag holds one Townsfolk too many and
// one Outsider too few. The builder recognises that bag and tags it "needs a Drunk" (the tallies
// then count it as legal); which Townsfolk is the Drunk is the ST's call, after the deal. Shuffle
// makes such a bag itself when the Baron needs a fourth Outsider (9, 12 and 15 players, where
// Butler, Recluse and Saint are all there is).
let bagLast=null;   // {n, sel:[...]}: reopening 5 for the same player count keeps your picks
function bagBuilder(){
  const n=seatSetup.length, base=DIST[n]; if(!base){ statusEl.textContent='need 5-15 seats'; return; }
  let sel=new Set(bagLast && bagLast.n===n ? bagLast.sel : []), busy=false;
  const script=refData.script, LABEL={townsfolk:'Townsfolk',outsider:'Outsiders',minion:'Minions',demon:'Demon'};
  const rank=id=>{ const i=script.findIndex(r=>r.id===id); return TEAMS.indexOf(script[i].team)*100+i; };
  const counts=()=>{ const c={townsfolk:0,outsider:0,minion:0,demon:0}; sel.forEach(id=>c[teamOf(id)]++); return c; };
  const required=()=>{ let [tf,out,mn,dm]=base; if(sel.has('baron')){out+=2;tf-=2;} return {townsfolk:tf,outsider:out,minion:mn,demon:dm}; };
  const reduce=window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  function tokHtml(r){
    const off=(r.id==='drunk'), evil=(r.team==='minion'||r.team==='demon');
    const title= off ? `Drunk — ${r.ability}\n\nThe Drunk never goes in the bag. To have one, put one extra Townsfolk in the bag (one Outsider fewer), then after the deal put "Is The Drunk" on the Townsfolk who will be it.`
                     : `${r.name} — ${r.ability}`;
    return `<div class="token ${evil?'align-evil':'align-good'}${off?' off':''}" data-cid="${r.id}" title="${esc(title)}">`
      +`<div class="tface"><img class="ic" src="${ICON(r.id)}" alt="" onerror="this.style.display='none'">`
      +`<svg class="curve" viewBox="0 0 74 74"><defs><path id="bagarc-${r.id}" d="M 3.51,42.88 A 34,34 0 0 0 70.49,42.88"/></defs>`
      +`<text font-size="9" style="fill:${TXTCOL[r.team]}"><textPath href="#bagarc-${r.id}" startOffset="50%" text-anchor="middle">${esc(r.name.toUpperCase())}</textPath></text></svg></div></div>`;
  }
  overlay.innerHTML=`<div class="panel bagpanel"><div class="baghead"><h3>Build the bag <span class="muted">(${n} players)</span></h3><div class="bagsum"></div></div>`
    +`<div class="bagtray" title="The bag — click a token to put it back"></div>`
    +`<div class="bagnote"></div>`
    +TEAMS.map(t=>`<div class="teamhdr" style="color:${TCOL[t]}">${LABEL[t]} <span class="tcount" data-t="${t}"></span></div>`
      +`<div class="bagtoks">`+script.filter(r=>r.team===t).map(r=>`<div class="bslot" data-slot="${r.id}">${tokHtml(r)}</div>`).join('')+`</div>`).join('')
    +(dealt && !isEnded() ? `<div class="bagnote" style="display:block">A game is in progress. Dealing replaces it (the current game is kept in games/ as unfinished).</div>` : '')
    +`<div class="bagfoot"><button class="btn" id="deal2">${dealt && !isEnded() ? 'Replace the current game' : 'Deal &amp; open grimoire'}</button>`
    +` <button class="btn ghost" id="shuf2" title="Fill the bag with a random legal setup (S)">&#127922; Shuffle</button>`
    +` <button class="btn ghost" id="clear2">Clear</button> <button class="btn ghost" id="cancel2">Cancel</button>`
    +`<span class="muted bagstate"></span></div></div>`;
  overlay.classList.add('on');
  const panel=overlay.querySelector('.bagpanel'), tray=panel.querySelector('.bagtray');
  const tokEl=id=>panel.querySelector(`.token[data-cid="${id}"]`), slotEl=id=>panel.querySelector(`.bslot[data-slot="${id}"]`);
  // Put every token where `sel` says it belongs, then FLIP: each one that moved starts drawn at its
  // old spot and glides to the new one. `delay` (id -> ms) staggers the flights.
  function place(delay){
    const els=[...panel.querySelectorAll('.token[data-cid]')];
    const first=new Map(els.map(e=>[e, e.getBoundingClientRect()]));
    const dOf=e=>(delay&&delay[e.dataset.cid])||0;
    // A token brightens (or dims) as it sets off, not the moment it's picked: arm its fade with the
    // same delay as its flight BEFORE the move changes which rule styles it.
    if(!reduce) els.forEach(e=>{ if(sel.has(e.dataset.cid)!==(e.parentNode===tray)) e.style.transition=`opacity 300ms ${dOf(e)}ms, filter 300ms ${dOf(e)}ms`; });
    [...sel].sort((a,b)=>rank(a)-rank(b)).forEach(id=>tray.appendChild(tokEl(id)));   // bag order: by team, then script
    els.forEach(e=>{ if(!sel.has(e.dataset.cid)){ const s=slotEl(e.dataset.cid); if(e.parentNode!==s) s.appendChild(e); } });
    panel.querySelectorAll('.bslot').forEach(s=>s.classList.toggle('empty', !s.firstElementChild));
    tray.querySelectorAll('.trayslot').forEach(x=>x.remove());
    for(let i=sel.size;i<n;i++) tray.insertAdjacentHTML('beforeend','<div class="trayslot"></div>');   // the bag's empty places
    if(!reduce) els.forEach(e=>{
      const a=first.get(e), b=e.getBoundingClientRect(), dx=a.left-b.left, dy=a.top-b.top;
      if(Math.abs(dx)<1 && Math.abs(dy)<1){ if(e.style.transition) setTimeout(()=>{ e.style.transition=''; }, dOf(e)+400); return; }
      const d=dOf(e);
      e.style.transform=`translate(${dx}px,${dy}px)`; e.classList.add('flying');   // transform isn't in the armed transition, so this is instant
      e.offsetWidth;   // commit the start position before turning the transition on
      e.style.transition=`transform 560ms cubic-bezier(.25,.75,.25,1) ${d}ms, opacity 300ms ${d}ms, filter 300ms ${d}ms`;
      e.style.transform='';
      const my=e._fly=(e._fly||0)+1;   // a newer flight of this token owns the cleanup, not this one
      setTimeout(()=>{ if(e._fly===my){ e.style.transition=''; e.classList.remove('flying'); } }, d+620);
    });
    bagLast={n, sel:[...sel]};
    tally();
  }
  let needsDrunk=false;
  function tally(){
    const c=counts(), base=required();
    // One Townsfolk over and one Outsider short is a bag with a Drunk in it: one of those Townsfolk
    // will really be the Drunk. Count it that way, so the bag reads as legal, and tag the bag.
    needsDrunk = c.townsfolk===base.townsfolk+1 && c.outsider===base.outsider-1 && c.minion===base.minion && c.demon===base.demon;
    const req = needsDrunk ? {...base, townsfolk:base.townsfolk+1, outsider:base.outsider-1} : base;
    const legal=TEAMS.every(t=>c[t]===req[t]);
    panel.querySelector('.bagsum').innerHTML=TEAMS.map(t=>`<span class="tally ${c[t]===req[t]?'ok':c[t]>req[t]?'over':''}" style="--tc:${TCOL[t]}">${c[t]}/${req[t]} ${LABEL[t]}</span>`).join('')
      +(needsDrunk?`<span class="tally ok" style="--tc:var(--gold)">+ Drunk</span>`:'');
    panel.querySelectorAll('.tcount').forEach(s=>{ const t=s.dataset.t; s.textContent=`${c[t]} / ${req[t]}`; s.classList.toggle('ok', c[t]===req[t]); });
    tray.classList.toggle('needsdrunk', needsDrunk);
    panel.querySelector('.bagnote').textContent = [sel.has('baron') ? 'Baron: +2 Outsiders, −2 Townsfolk' : '',
      needsDrunk ? 'Needs a Drunk: one of these Townsfolk is really the Drunk. After the deal, put "Is The Drunk" on the one you choose.' : ''].filter(Boolean).join(' · ');
    panel.querySelector('.bagstate').innerHTML = legal ? (needsDrunk ? '&#10003; Legal bag, with a Drunk' : '&#10003; Legal bag')
      : sel.size ? 'Off-standard bag: you can still deal' : 'Click tokens to put them in the bag, or Shuffle';
    panel.querySelector('#clear2').disabled = busy || !sel.size;
    panel.querySelector('#shuf2').disabled = busy;
  }
  function randomBag(){
    const pool=t=>script.filter(r=>r.team===t && r.id!=='drunk').map(r=>r.id);
    const take=(arr,k)=>{ const a=arr.slice(); for(let i=a.length-1;i>0;i--){ const j=Math.floor(Math.random()*(i+1)); [a[i],a[j]]=[a[j],a[i]]; } return a.slice(0,Math.max(0,k)); };
    let [tf,out,mn,dm]=base;
    const minions=take(pool('minion'), mn);
    if(minions.includes('baron')){ out+=2; tf-=2; }
    // Only three Outsiders can go in the bag. When the Baron asks for a fourth (9, 12, 15 players)
    // it's the Drunk, whose place in the bag is one more Townsfolk; the ST picks which one is it.
    const extra=Math.max(0, out-pool('outsider').length);
    const tfs=take(pool('townsfolk'), tf+extra);
    return new Set([...tfs, ...take(pool('outsider'),out-extra), ...minions, ...take(pool('demon'),dm)]);
  }
  const stagger=(ids,step=70)=>Object.fromEntries([...ids].sort((a,b)=>rank(a)-rank(b)).map((id,i)=>[id, i*step]));
  function shuffle(){
    if(busy) return;
    const next=randomBag();
    if(reduce || !sel.size){ sel=next; place(stagger(next)); return; }
    // Everything in the bag goes home first (quick ripple), then the new bag flies in one by one.
    const was=[...sel]; busy=true; sel=new Set(); place(stagger(was,30)); tally();
    setTimeout(()=>{ busy=false; sel=next; place(stagger(next)); }, 600+30*was.length);
  }
  panel.addEventListener('click', e=>{
    if(busy) return;
    const t=e.target.closest('.token[data-cid], .bslot.empty'); if(!t) return;
    const id=t.dataset.cid||t.dataset.slot; if(id==='drunk') return;
    sel.has(id)?sel.delete(id):sel.add(id); place();
  });
  panel.querySelector('#shuf2').onclick=shuffle;
  panel.querySelector('#clear2').onclick=()=>{ if(busy) return; const was=[...sel]; sel=new Set(); place(stagger(was,30)); };
  panel.querySelector('#cancel2').onclick=closeOverlay;
  panel.querySelector('#deal2').onclick=async()=>{ const d=needsDrunk; closeOverlay(); bagLast=null; await stNew(seatSetup.slice(),[...sel]);
    if(d && !/error/.test(statusEl.textContent)) statusEl.textContent='Dealt with a Drunk in the bag: put "Is The Drunk" on the Townsfolk you choose.'; };
  place();
}
async function stNew(seatList, characters){
  statusEl.textContent='dealing...'; logEl.innerHTML='';
  const r=await fetch('/st/new',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seats:seatList,characters})});
  if(!r.ok){ const e=await r.json(); statusEl.textContent='error: '+(e.error||r.status); }
  else {
    statusEl.textContent='';
    // This tab dealt it: remember so, even if the live 'setup' arrives inside a reconnect's backlog.
    try{ const d=await r.json(); if(d.game) sessionStorage.setItem(DRIVE_KEY, d.game); }catch(e){}
  }
}

// ---- Game lifecycle: Start / End / New — a clear, discoverable alternative to the
// keyboard-only setup+reveal flow, and the only path that records the winner server-side.
function renderHdrCtl(){
  const el=$('#hdrctl'); if(!el) return;
  let html='';
  // (The "Talks (N)" header button is gone — the per-turn lines in the LOG are the one home
  // for whispers now; the P key still opens the all-days viewer if ever needed.)
  if(pendingResume && !dealt) html+=`<button class="hbtn" data-hc="resume" title="Continue the game the server is still holding">&#8635; Resume game</button>`;
  if(!dealt){ /* nothing in the header — press 5 to build the bag and deal */ }
  else if(isEnded()){
    // Closing "Which side won?" used to strand the reveal with no winner and no way back to it.
    if(revealMode && !revealVictor && !gameWinner) html+=`<button class="hbtn" data-hc="victor">&#127942; Call the winner</button>`;
    html+=`<button class="hbtn" data-hc="new">&#43; New Game</button>`;
  }
  else html+=`<button class="hbtn abort" data-hc="abort" title="Wipe this game without revealing the Grimoire">Abort</button>`;
  // The Spy sees the Grimoire. Rather than the ST retyping the whole board into its chat, copy
  // it as text ready to paste. Shown whenever a game is dealt (a Spy can die and still be worth
  // showing it to, and the ST may want a snapshot for any reason).
  if(dealt && !isEnded()) html+=`<button class="hbtn" data-hc="grim" title="Copy the full Grimoire as text — paste it to the Spy">&#128203; Copy Grimoire</button>`;
  el.innerHTML=html;
}
// The Grimoire as plain text: seating order, true characters, alignment, who's alive, the
// reminder tokens actually on the board, and the demon's bluffs — i.e. everything the Spy
// would see looking at it.
function grimoireText(){
  const ids=Object.keys(seats).map(Number).sort((a,b)=>a-b);
  const lines=[];
  const lp=(typeof lastPhase!=='undefined'&&lastPhase)?lastPhase:null;
  lines.push(`GRIMOIRE — ${/NIGHT/.test((lp&&lp.phase)||'')?('Night '+((lp&&lp.night)||'?')):('Day '+((lp&&lp.day)||'?'))}`);
  lines.push('');
  ids.forEach(s=>{
    const p=seats[s]||{}, cid=p.character;
    // Every token on this seat, qualified by its OWNING character — "Wrong" alone is ambiguous
    // (the Washerwoman, Librarian and Investigator each own one), and the Spy would see which.
    const toks=(reminderTokens||[]).filter(t=>t.seat===s).map(t=>
        t.kind==='bluff'  ? `bluffing ${nameOf(t.character)||t.character}`
      : t.kind==='custom' ? `"${t.token}" (ST note)`
      : `${t.token}${t.character?` (${nameOf(t.character)||t.character})`:''}`);
    let line=`Seat ${s+1}. ${aliasOf(p.name)} — ${cid?(nameOf(cid)||cid):'(no character)'}`;
    if(cid) line+=` [${teamOf(cid)}, ${String(p.alignment||'').toUpperCase()||'?'}]`;
    if(p.believed && p.believed!==cid) line+=` (believes they are the ${nameOf(p.believed)||p.believed})`;
    line+= p.alive===false ? ' — DEAD' : ' — alive';
    if(p.alive===false && p.ghost_vote===false) line+=', ghost vote spent';
    if(toks.length) line+=`  · tokens: ${toks.join(', ')}`;
    lines.push(line);
  });
  // EVERY reminder token on the board, in one block — including any not sitting on a seat,
  // which the per-seat lines above would otherwise drop silently.
  const all=(reminderTokens||[]);
  lines.push('');
  if(all.length){
    lines.push(`Reminder tokens on the board (${all.length}):`);
    all.forEach(t=>{
      const who = (t.seat!=null && seats[t.seat]) ? aliasOf(seats[t.seat].name) : '(not on a player)';
      const what = t.kind==='bluff'  ? `bluff: ${nameOf(t.character)||t.character}`
                 : t.kind==='custom' ? `"${t.token}" (ST note)`
                 : `${t.token}${t.character?` — ${nameOf(t.character)||t.character}'s`:''}`;
      lines.push(`  · ${what} → ${who}`);
    });
  } else lines.push('Reminder tokens on the board: none');
  const bl=(bluffs||[]).filter(Boolean).map(c=>nameOf(c)||c);
  if(bl.length){ lines.push(''); lines.push(`Demon bluffs (not in play): ${bl.join(', ')}`); }
  if(redHerring!=null && seats[redHerring]) lines.push(`Fortune Teller red herring: ${aliasOf(seats[redHerring].name)}`);
  return lines.join('\n');
}
async function copyGrimoire(){
  if(!dealt){ statusEl.textContent='deal a game first'; return; }
  const txt=grimoireText();
  try{ await navigator.clipboard.writeText(txt); }
  catch(e){   // clipboard API needs focus/permission — fall back to a hidden textarea
    const ta=document.createElement('textarea'); ta.value=txt; ta.style.position='fixed'; ta.style.opacity='0';
    document.body.appendChild(ta); ta.select();
    try{ document.execCommand('copy'); }catch(e2){ statusEl.textContent='copy failed — see console'; console.log(txt); }
    ta.remove();
  }
  // Name the Spy if there is one, so the ST knows exactly who to paste it to.
  const spy=Object.keys(seats).map(Number).find(s=>seats[s]&&seats[s].character==='spy');
  statusEl.textContent = spy!=null
    ? `Grimoire copied — paste it to ${aliasOf(seats[spy].name)} (the Spy).`
    : 'Grimoire copied to the clipboard.';
}
function resumeGame(){ if(!pendingResume) return; startedThisSession=true; const ev=pendingResume; pendingResume=null; logEl.innerHTML=''; talkTurnLines=new Set(); replaying=true; try{ ev.forEach(handle); }finally{ replaying=false; } markDriving(); afterReplay(); renderHdrCtl(); }
// A tab that was running a game picks it back up by itself after a reload; only a fresh tab (or
// another game) is offered "Resume game". sessionStorage is per tab and survives a reload.
const DRIVE_KEY='botc.driving';
function markDriving(){ try{ if(streamGame) sessionStorage.setItem(DRIVE_KEY, streamGame); }catch(e){} }
function wasDriving(game){ try{ return !!game && sessionStorage.getItem(DRIVE_KEY)===game; }catch(e){ return false; } }
// Wipe back to the setup screen with no reveal (used by Abort and by the server's 'aborted' broadcast).
function resetToSetup(){ resetGame(); pendingResume=null; logEl.innerHTML=''; clearThinking(); syncSetupSeats(); renderHdrCtl(); renderDayFlow(); }
function abortGame(){
  overlay.innerHTML=`<div class="panel"><h3>&#9888; Abort game?</h3>`
    +`<p class="muted" style="margin:0 0 12px">Discards everything and returns to setup. The Grimoire is <b>not</b> revealed and no winner is recorded. This can't be undone.</p>`
    +`<div style="display:flex;gap:10px"><button class="hbtn abort" id="abortyes">Abort &amp; wipe</button><button class="btn ghost" id="abortno">Cancel</button></div></div>`;
  overlay.classList.add('on');
  $('#abortyes').onclick=async()=>{ closeOverlay(); try{ await fetch('/st/abort',{method:'POST'}); }catch(e){} resetToSetup(); statusEl.textContent='game aborted'; };
  $('#abortno').onclick=closeOverlay;
}
function startGame(){ startedThisSession=true; pendingResume=null; resetGame(); stNew(seatSetup.slice(), null); }   // deal a fresh random-legal game with the current roster
// End the game (hold G): reveal the whole Grimoire at once — no click-to-reveal ceremony, which
// only matters for a human audience — and switch seats into post-game mode, where clicking each
// AI gets its reflection now that the full truth is on the table.
async function endGameHold(victor){   // `victor`: already known (the Demon was shot), so it isn't asked
  if(!dealt || isEnded()) return;
  postgame=true;
  try{ await fetch('/st/ai/stop',{method:'POST'}); }catch(e){}          // halt any running AI phase
  // Everything flips FACE DOWN first: the reveal is a ceremony, not a data dump. The ST
  // calls the winning side, then turns each player over one at a time — and that same click
  // is what gives them the floor for their post-game comment.
  revealMode=true; revealed.clear(); victorShown=false;
  document.body.classList.add('reveal'); nomination=null; nomPending=null;
  // Every token TURNS OVER to a blank face — the same staggered flip a vote uses, so the whole
  // circle goes over in a ripple rather than snapping. renderHub() first: revealMode forces
  // night, and the flip should play against the dark board.
  pendingAnim={};
  Object.keys(seats).map(Number).sort((a,b)=>a-b).forEach((s,i)=>{ pendingAnim[s]={type:'face', delay:i*FACE_STAGGER_MS}; });
  add('phase', `&#127917; Game over — tokens face down. ${victor?'Click':'Call the winning side, then click'} each seat to turn it over and hear them.`);
  renderHub(); layoutCircle(); renderHdrCtl(); renderDayFlow();
  clearTimeout(settleT); settleT=setTimeout(()=>layoutCircle(), faceFlipMs());
  // Record the winner now; it stays secret until the last token turns.
  if(victor) setVictor(victor); else askVictor();
}
function setVictor(v){
  revealVictor=v; closeOverlay(); renderHub(); renderHdrCtl();
  // Record it in the game too. It used to live only on this page, so the server never knew a
  // game had ended (and couldn't keep it in games/ as finished).
  op({op:'declare_winner', team:revealVictor.toLowerCase(), reason:'storyteller'});
  // The fireworks ARE the announcement — no giant text. They start the instant the winner
  // is named and keep going through the whole reveal.
  fireworksStart(revealVictor==='GOOD'?'good':'evil');
  statusEl.textContent=revealVictor+(Object.keys(seats).every(x=>revealed.has(+x)) ? ' wins.' : ' wins — turn the seats over.');
}
// Which side won? Asked once, at 'G'. The answer is held back — the board announces it only
// after every seat has been turned over, so the reveal builds instead of opening with the result.
function askVictor(){
  // Each side is shown as the ROSTER THAT ACTUALLY PLAYED — every good role on the left, every
  // evil role on the right, drawn from the grimoire. The ST picks a side by clicking its team,
  // so the choice is made against the real cast rather than an abstract word.
  const side=t=>Object.keys(seats).map(Number).sort((a,b)=>a-b)
    .map(s=>seats[s]&&seats[s].character).filter(c=>c && (t==='good' ? (teamOf(c)==='townsfolk'||teamOf(c)==='outsider')
                                                                    : (teamOf(c)==='minion'||teamOf(c)==='demon')));
  const card=(t,label)=>{
    const roles=side(t);
    return `<button class="viccard ${t}" data-vic="${t==='good'?'GOOD':'EVIL'}">`
      +`<div class="vc-title">${label}</div>`
      +`<div class="vc-roles">`+ (roles.length
          ? roles.map(c=>`<span class="vc-role" title="${esc(nameOf(c)||c)}">`
              +`<img src="${ICON(c, t==='good'?'g':'e')}" alt="" onerror="this.style.display='none'">`
              +`<i>${esc(nameOf(c)||c)}</i></span>`).join('')
          : `<span class="vc-none">no roles dealt</span>`)
      +`</div><div class="vc-cta">${label} wins</div></button>`;
  };
  overlay.innerHTML=`<div class="panel vicpanel"><h3>Which side won?</h3>`
    +`<div class="viccards">${card('good','Good')}${card('evil','Evil')}</div></div>`;
  overlay.classList.add('on');
  overlay.querySelectorAll('[data-vic]').forEach(b=>b.onclick=()=>setVictor(b.dataset.vic));
}
// A seat's post-game reflection, with the full truth revealed.  Cached so re-clicking just re-shows it.
const postgamePending=new Set();
async function postGameComment(seat){
  const s=seats[seat]; if(!s) return;
  if(postgameComments[seat]!==undefined){ statusEl.textContent=aliasOf(s.name)+' already commented (see the log).'; return; }
  if(postgamePending.has(seat)) return;   // already generating (its comment streams in)
  postgamePending.add(seat);
  try{
    const r=await fetch('/st/ai/postgame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seat})});
    if(!r.ok){ const d=await r.json(); statusEl.textContent=`${aliasOf(s.name)}'s comment failed; click them to try again. (${d.error||r.status})`; }
    // success: the stream (streamStart/Delta/End) renders + caches the comment
  }catch(e){ statusEl.textContent='post-game error: '+e; }
  finally{ postgamePending.delete(seat); }
}
function showPostgame(seat, text){
  const s=seats[seat]||{}, role=s.character?nameOf(s.character):'?';
  add('postgame', `<span class="pg-who" style="color:${labelColorOf(s.name)}">${esc(aliasOf(s.name))}</span> <span class="pg-role">was the ${esc(role)}</span>: ${esc(text)}`);
}
function resetGame(){ shot=null; haveShot=new Set(); demonAsk=false; shotTold=false; renderShot();
  revealMode=false; revealVictor=null; gameWinner=null; postgame=false; document.body.classList.remove('reveal');
  fireworksStop(); const _fc=$('#firecanvas'); if(_fc) _fc.classList.remove('on');
  nomination=null; nomPending=null; blockSeat=null; blockVotes=0; revealed.clear();
  talkThreads={}; talkOrder=[]; talkTurnLines=new Set(); Object.keys(postgameComments).forEach(k=>delete postgameComments[k]); clearTimeout(clearT);
  streamGame=null; lastSeq=-1; lastSig=null;   // the board no longer follows any history
  clearLeftovers();
}
// What belongs to one game and isn't redrawn from the next one's events. Abort used to leave the
// reminder tokens on the empty table, and the private chats in the page: a seat's old conversation
// was still there when it was opened again, even in the next game.
function clearLeftovers(){
  closeChat(); for(const k in chatHistory) delete chatHistory[k]; seatLogText='';
  reminderTokens=[]; bluffs=[]; redHerring=null; bluffPending=null; document.body.classList.remove('bluff-arm');
  clearTimeout(flyT); flyingRm=null; $('#rmfly').innerHTML=''; clearTimeout(bluffHomeT); bluffHidden=null;
  pendingAnim={}; liveAnim={}; clearTimeout(liveT);
  executedToday=[]; nightDone.clear(); nightDoneKey=null; whisperCfg.day=null; whisperCfg.touched=false;
  disc.active=disc.paused=disc.nomHold=disc.pickArmed=false; disc.override=null; discInterrupted=false;
  noms.active=noms.waiting=false; nomsOpenDay=null; aiPhase={running:false, label:''};
  for(const k in streamState) delete streamState[k];   // a line still arriving belongs to the old table
  ttsQueue.length=0; ttsStopAll();
  for(const k in bubbleEls){ if(bubbleEls[k]&&bubbleEls[k].remove) bubbleEls[k].remove(); delete bubbleEls[k]; }
}
function newGame(){ resetGame(); logEl.innerHTML=''; startGame(); }
$('#hdrctl').addEventListener('click',e=>{ const b=e.target.closest('[data-hc]'); if(!b) return;
  const a=b.dataset.hc; if(a==='talks') openTalksViewer(); else if(a==='bag') bagBuilder(); else if(a==='new') newGame(); else if(a==='resume') resumeGame(); else if(a==='abort') abortGame(); else if(a==='grim') copyGrimoire(); else if(a==='victor') askVictor(); });

// ---- Whisper viewer: every group's whispers, as a chat ----
function threadHtml(t){
  const who=t.seats.map(s=>esc(aliasOf(nameOfSeat(s)))).join(t.seats.length>2?', ':' &harr; ');
  return `<div class="tv-thread"><div class="tv-pair">${who}</div>`
    +t.messages.map(m=>`<div class="tv-msg ${m.seat===t.seats[0]?'l':'r'}"><span class="tv-who">${esc(aliasOf(m.name))}</span>${esc(m.text)}</div>`).join('')
    +`</div>`;
}
// ---- Game cost: header pill + panel (C) ---------------------------------------------------
// The server sends a 'cost' transient after every billed model call or voice clip, so the pill is
// live; the panel pulls /st/costs (per-model rows + one row per model call) and redraws itself,
// debounced, while open. Model cost is what OpenRouter billed; voice is ElevenLabs characters.
const costBtn=$('#costBtn');
let costView=false, costTimer=0, costTips=[];
const ACT_LABEL={discussion:'Discussion', whispers:'Whispers', night:'Night actions', nominations:'Nominations',
  votes:'Votes', dawn:'Dawn words', chat:'Your private chats', postgame:'Post-game', '':'Untagged'};
function usd(v){ v=+v||0; return v>=1 ? '$'+v.toFixed(2) : v>=0.01 ? '$'+v.toFixed(3) : '$'+v.toFixed(4); }
function kfmt(n){ n=+n||0; return n>=10000 ? (n/1000).toFixed(0)+'K' : n>=1000 ? (n/1000).toFixed(1)+'K' : String(Math.round(n)); }
function paintCostBtn(t){ if(costBtn&&t) costBtn.textContent='$'+(+t.totalUSD||0).toFixed(2); }
function phaseKey(p){ const m=/^([ND])(\d+)$/.exec(p||''); return m ? (+m[2])*2-(m[1]==='N'?1:0) : 1e9; }
function phaseName(p){ const m=/^([ND])(\d+)$/.exec(p||''); return m ? (m[1]==='N'?'Night ':'Day ')+m[2] : 'Unknown'; }
function median(a){ if(!a.length) return 0; const s=[...a].sort((x,y)=>x-y), h=s.length>>1; return s.length%2?s[h]:(s[h-1]+s[h])/2; }
function costTip(html){ costTips.push(html); return costTips.length-1; }
async function fetchCosts(){ const r=await fetch('/st/costs'); return r.json(); }
async function refreshCostBtn(){ try{ paintCostBtn((await fetchCosts()).totals); }catch(e){} }
function costLive(totals){
  paintCostBtn(totals);
  if(!costView) return;
  clearTimeout(costTimer); costTimer=setTimeout(()=>{ if(costView) renderCostPanel(); }, 700);
}
function modelChip(m){
  const lg=LOGO[m], col=colorOf(m);
  return `<span class="cchip" style="background:${col}">${lg?`<img src="/logos/${lg}.png" alt=""${LOGOFILTER[lg]?` style="filter:${LOGOFILTER[lg]}"`:''} onerror="this.style.display='none'">`:''}</span>`;
}
function openCostPanel(){ costView=true; overlay.classList.add('on');
  overlay.innerHTML=`<div class="panel costpanel"><h3>Game cost</h3><div class="muted">Loading…</div></div>`; renderCostPanel(); }
async function renderCostPanel(){
  let d; try{ d=await fetchCosts(); }catch(e){ return; }
  if(!costView) return;
  paintCostBtn(d.totals);
  costTips=[];
  const T=d.totals, calls=(d.calls||[]).filter(c=>c.usd!=null), rows=d.rows||[];
  const inTok=calls.reduce((a,c)=>a+(c.in||0),0), cached=calls.reduce((a,c)=>a+(c.c||0),0),
        think=calls.reduce((a,c)=>a+(c.r||0),0), clips=rows.reduce((a,r)=>a+(r.clips||0),0);
  const tiles=[
    ['Models', usd(T.textUSD), `${T.calls} calls`],
    ['Voice', usd(T.voiceUSD), `${clips} clips`],
    ['Per model call', calls.length?usd(T.textUSD/calls.length):'—', calls.length?`median ${usd(median(calls.map(c=>c.usd)))}`:''],
    ['Prompt read from cache', inTok?Math.round(100*cached/inTok)+'%':'—', `${kfmt(cached)} of ${kfmt(inTok)} tokens`],
    ['Thinking per call', calls.length?kfmt(think/calls.length):'—', 'tokens, average'],
  ];
  let h=`<div class="panel costpanel"><div class="chead"><h3>Game cost</h3><button class="btn" id="costClose">Close</button></div>`
    +`<div class="csub">Live. Model calls at what OpenRouter billed, plus ElevenLabs voice.</div>`
    +`<div class="chero"><div class="cbig">${usd(T.totalUSD)}</div><div class="cbiglab">this game so far</div></div>`
    +`<div class="ctiles">`+tiles.map(([l,v,s])=>`<div class="ctile"><div class="tl">${l}</div><div class="tv">${v}</div><div class="ts">${s}</div></div>`).join('')+`</div>`;
  if(!rows.length){
    h+=`<div class="cempty">Nothing billed yet this game.</div></div>`;
    overlay.innerHTML=h; wireCostPanel(); return;
  }
  // By model: stacked bar, model calls then voice.
  const maxM=Math.max(...rows.map(r=>r.totalUSD))||1;
  h+=`<section><h4>By model</h4><div class="clegend"><span><i style="background:var(--c-text)"></i>Model calls</span><span><i style="background:var(--c-voice)"></i>Voice</span></div>`;
  for(const r of rows){
    const cp=r.in?Math.round(100*(r.cached||0)/r.in):0, tc=r.calls?Math.round((r.reasoning||0)/r.calls):0;
    const ti=costTip(`<b>${esc(r.model)}</b><br>Model calls ${usd(r.textUSD)} · ${r.calls} calls<br>Voice ${usd(r.voiceUSD)} · ${r.clips} clips`
      +`<br>Prompt from cache ${cp}%<br>Thinking ${kfmt(tc)} tokens per call`);
    const wt=84*r.textUSD/maxM, wv=84*r.voiceUSD/maxM;   // the longest bar leaves room for its value
    h+=`<div class="crow" data-ti="${ti}"><div class="clab">${modelChip(r.model)}<span>${esc(r.model)}</span></div>`
      +`<div class="ctrack"><div class="cbar">`
      +(r.textUSD>0?`<span class="seg t${r.voiceUSD>0?'':' end'}" style="width:${wt}%"></span>`:'')
      +(r.voiceUSD>0?`<span class="seg v end" style="width:${wv}%"></span>`:'')
      +`<em>${usd(r.totalUSD)}</em></div></div></div>`;
  }
  h+=`</section>`;
  // By activity.
  const byAct={};
  for(const c of calls){ const k=c.k||''; (byAct[k]=byAct[k]||{usd:0,n:0}); byAct[k].usd+=c.usd; byAct[k].n++; }
  const acts=Object.entries(byAct).sort((a,b)=>b[1].usd-a[1].usd), maxA=Math.max(...acts.map(a=>a[1].usd),0)||1;
  if(acts.length){
    h+=`<section><h4>By activity <span>model calls only</span></h4>`;
    for(const [k,v] of acts){
      const ti=costTip(`<b>${ACT_LABEL[k]||esc(k)}</b><br>${usd(v.usd)} · ${v.n} calls<br>${usd(v.usd/v.n)} per call<br>${Math.round(100*v.usd/(T.textUSD||1))}% of model cost`);
      h+=`<div class="crow" data-ti="${ti}"><div class="clab"><span>${ACT_LABEL[k]||esc(k)}</span><small>${v.n}</small></div>`
        +`<div class="ctrack"><div class="cbar"><span class="seg t end" style="width:${84*v.usd/maxA}%"></span><em>${usd(v.usd)}</em></div></div></div>`;
    }
    h+=`</section>`;
  }
  // By day and night: columns in game order.
  const byP={};
  for(const c of calls){ const p=c.p||''; (byP[p]=byP[p]||{usd:0,n:0,acts:{}}); byP[p].usd+=c.usd; byP[p].n++; byP[p].acts[c.k||'']=(byP[p].acts[c.k||'']||0)+c.usd; }
  const phases=Object.entries(byP).sort((a,b)=>phaseKey(a[0])-phaseKey(b[0])), maxP=Math.max(...phases.map(p=>p[1].usd),0)||1;
  if(phases.length){
    h+=`<section><h4>By day and night <span>model calls only</span></h4><div class="ccols">`;
    for(const [p,v] of phases){
      const top=Object.entries(v.acts).sort((a,b)=>b[1]-a[1]).slice(0,3).map(([k,u])=>`${ACT_LABEL[k]||esc(k)} ${usd(u)}`).join('<br>');
      const ti=costTip(`<b>${phaseName(p)}</b><br>${usd(v.usd)} · ${v.n} calls<br>${top}`);
      h+=`<div class="ccol" data-ti="${ti}"><div class="cwell"><em>${usd(v.usd)}</em><div class="cstick" style="height:${Math.max(2,82*v.usd/maxP)}%"></div></div><b>${esc(p||'?')}</b></div>`;
    }
    h+=`</div></section>`;
  }
  // Cost per call: one dot per call, a row per model, median tick.
  const models=rows.filter(r=>calls.some(c=>c.m===r.model)).map(r=>r.model);
  if(models.length){
    h+=`<section><h4>Cost per call <span>each dot is one model call · line = median</span></h4><div id="cstrip"></div></section>`;
  }
  // Table view.
  h+=`<details class="ctable"><summary>Table</summary><table><thead><tr><th>Model</th><th>Calls</th><th>Prompt tokens</th><th>From cache</th>`
    +`<th>Thinking / call</th><th>Output</th><th>Model $</th><th>Voice $</th><th>Total</th></tr></thead><tbody>`
    +rows.map(r=>`<tr><td>${esc(r.model)}</td><td>${r.calls}</td><td>${kfmt(r.in)}</td><td>${r.in?Math.round(100*(r.cached||0)/r.in)+'%':'—'}</td>`
      +`<td>${r.calls?kfmt((r.reasoning||0)/r.calls):'—'}</td><td>${kfmt(r.out)}</td><td>${usd(r.textUSD)}</td><td>${usd(r.voiceUSD)}</td><td>${usd(r.totalUSD)}</td></tr>`).join('')
    +`</tbody></table></details></div>`;
  const pnl=overlay.querySelector('.costpanel'), keep=pnl?pnl.scrollTop:0, open=!!(pnl&&pnl.querySelector('details[open]'));
  overlay.innerHTML=h;
  const np=overlay.querySelector('.costpanel'); np.scrollTop=keep; if(open){ const dt=np.querySelector('details'); if(dt) dt.open=true; }
  if(models.length) drawCostStrip(models, calls);
  wireCostPanel();
}
function drawCostStrip(models, calls){
  const host=$('#cstrip'); if(!host) return;
  const W=Math.max(320, host.clientWidth), LAB=170, R=4, ROW=26, PADR=18, top=6;
  const maxC=Math.max(...calls.map(c=>c.usd))||1;
  const nice=[0.001,0.002,0.005,0.01,0.02,0.05,0.1,0.2,0.5,1,2,5].find(s=>maxC/s<=5)||1;
  const xMax=Math.ceil(maxC/nice)*nice, X=v=>LAB+(W-LAB-PADR)*v/xMax, H=top+models.length*ROW+22;
  let s=`<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">`;
  for(let v=0; v<=xMax+1e-9; v+=nice){
    s+=`<line class="g" x1="${X(v)}" x2="${X(v)}" y1="${top}" y2="${H-20}"/><text class="ax" x="${X(v)}" y="${H-6}" text-anchor="middle">${v<1e-9?'$0':usd(v)}</text>`;
  }
  models.forEach((m,i)=>{
    const cy=top+i*ROW+ROW/2, mine=calls.filter(c=>c.m===m);
    s+=`<text class="ml" x="${LAB-10}" y="${cy+4}" text-anchor="end">${esc(m)}</text>`;
    mine.forEach((c,j)=>{
      const jit=((j*7919)%9-4)*1.3;   // fixed jitter so redraws don't shuffle the dots
      const ti=costTip(`<b>${esc(m)}</b>${c.s!=null?' · seat '+(c.s+1):''}<br>${ACT_LABEL[c.k||'']||esc(c.k)} · ${phaseName(c.p)}`
        +`<br>${usd(c.usd)}<br>prompt ${kfmt(c.in)} (${kfmt(c.c)} cached)<br>thinking ${kfmt(c.r)} · output ${kfmt(c.o)}`);
      s+=`<circle class="dot" data-ti="${ti}" cx="${X(c.usd).toFixed(1)}" cy="${(cy+jit).toFixed(1)}" r="${R}"/>`;
    });
    const md=X(median(mine.map(c=>c.usd)));
    s+=`<line class="med" x1="${md}" x2="${md}" y1="${cy-9}" y2="${cy+9}"/>`;
  });
  host.innerHTML=s+`</svg>`;
}
function wireCostPanel(){
  const c=$('#costClose'); if(c) c.onclick=closeOverlay;
  const pnl=overlay.querySelector('.costpanel'); if(!pnl) return;
  let tip=$('#costTip'); if(!tip){ tip=document.createElement('div'); tip.id='costTip'; document.body.appendChild(tip); }
  pnl.onmousemove=e=>{ const el=e.target.closest('[data-ti]');
    if(!el){ tip.style.display='none'; return; }
    tip.innerHTML=costTips[+el.dataset.ti]||''; tip.style.display='block';
    const x=Math.min(e.clientX+14, innerWidth-tip.offsetWidth-8), y=Math.min(e.clientY+14, innerHeight-tip.offsetHeight-8);
    tip.style.left=x+'px'; tip.style.top=y+'px'; };
  pnl.onmouseleave=()=>{ tip.style.display='none'; };
}
if(costBtn) costBtn.addEventListener('click',()=>{ overlay.classList.contains('on')&&costView ? closeOverlay() : openCostPanel(); });
refreshCostBtn();

function openTalksViewer(){
  const byDay={};
  talkOrder.forEach(id=>{ const t=talkThreads[id]; if(t){ (byDay[t.day]=byDay[t.day]||[]).push(t); } });
  let html=`<div class="panel talks-panel"><h3>&#128274; Whispers</h3>`;
  const days=Object.keys(byDay).map(Number).sort((a,b)=>a-b);
  if(!days.length) html+=`<div class="tv-empty">No whispers yet.</div>`;
  days.forEach(day=>{
    html+=`<div class="tv-day">Day ${day}</div>`;
    const byTurn={}; byDay[day].forEach(t=>{ (byTurn[t.turn]=byTurn[t.turn]||[]).push(t); });
    Object.keys(byTurn).map(Number).sort((a,b)=>a-b).forEach(turn=>{
      html+=`<div class="tv-turn">Turn ${turn}</div>`+byTurn[turn].map(threadHtml).join('');
    });
  });
  html+=`<div style="margin-top:14px"><button class="btn" id="tvclose">Close</button></div></div>`;
  overlay.innerHTML=html; overlay.classList.add('on');
  $('#tvclose').onclick=closeOverlay;
}
function talkTurnLine(day, turn){
  const key=day+':'+turn; if(talkTurnLines.has(key)) return; talkTurnLines.add(key);
  add('talkturn', `<span class="talkturn-line" data-day="${day}" data-turn="${turn}">&#128274; Day ${day}, Turn ${turn} — whispers</span>`);
}
function nameOfSeat(s){ return (seats[s]&&seats[s].name)||('Seat '+(s+1)); }
// One turn's whispers, popped from its public-log line. While it's open, each whisper that
// lands re-renders it, so the ST can watch them arrive.
let talksView=null;   // {day, turn} while the viewer is open
function renderTurnTalks(){
  if(!talksView) return;
  const day=talksView.day, turn=talksView.turn;
  const threads=talkOrder.map(id=>talkThreads[id]).filter(t=>t && t.day===day && t.turn===turn);
  let html=`<div class="panel talks-panel"><h3>&#128274; Whispers — Day ${day}, Turn ${turn}</h3>`;
  if(!threads.length) html+=`<div class="tv-empty">Waiting for the first whispers…</div>`;
  html+=threads.map(threadHtml).join('');
  html+=`<div style="margin-top:14px"><button class="btn" id="tvclose">Close</button></div></div>`;
  const pn0=overlay.querySelector('.talks-panel'), keepScroll=pn0?pn0.scrollTop:null, atBottom=pn0? (pn0.scrollTop+pn0.clientHeight>=pn0.scrollHeight-40) : true;
  overlay.innerHTML=html; overlay.classList.add('on');
  const pn=overlay.querySelector('.talks-panel');
  if(pn) pn.scrollTop = atBottom ? pn.scrollHeight : (keepScroll||0);   // follow the stream unless the ST scrolled up
  $('#tvclose').onclick=()=>{ talksView=null; closeOverlay(); };
}
function renderTurnTalksLive(day, turn){
  if(talksView && talksView.day===day && talksView.turn===turn && overlay.classList.contains('on')) renderTurnTalks();
}
function openTurnTalks(day, turn){ talksView={day, turn}; renderTurnTalks(); }
// A "Day X, Turn X" line in the public log opens that turn's talks.
logEl.addEventListener('click',e=>{ const t=e.target.closest('.talkturn-line'); if(t) openTurnTalks(+t.dataset.day, +t.dataset.turn); });

/* menus & interaction */
let menuEl=null; function closeMenu(){ if(menuEl){ menuEl.remove(); menuEl=null; } }
document.addEventListener('click',e=>{ if(menuEl && !menuEl.contains(e.target)) closeMenu(); });
circleEl.addEventListener('click',e=>{
  const rm=e.target.closest('[data-rm]'); if(rm){ removeReminderAt(+rm.dataset.rm); return; }
  const seatEl=e.target.closest('[data-seat]'); if(!seatEl) return; const s=+seatEl.dataset.seat;
  // ST override armed: this click hands the floor to that seat ahead of the queue.
  if(disc.active && disc.pickArmed){
    if(seats[s] && seats[s].alive!==false){
      disc.pickArmed=false; disc.override=s;
      statusEl.textContent=aliasOf(seats[s].name)+' gets the floor next.';
      renderDayFlow();
      if(disc.paused) discResume();   // picking someone while paused means "and go"
    }
    return;
  }
  // Post-game: one click does both — turns the token face up (revealing the true role) AND
  // gives that player the floor. Re-clicking a revealed seat just re-shows/re-speaks it.
  if(isEnded()){
    // Turning a player over: a real flip (the same bare turn a summon uses), with the role
    // swapping in at the edge-on instant — not a role that just blinks into existence.
    if(!revealed.has(s)){
      revealed.add(s);
      pendingAnim={}; pendingAnim[s]={type:'unface'};
      layoutCircle();
      clearTimeout(settleT); settleT=setTimeout(()=>layoutCircle(), FLIP_MS+SETTLE_PAD_MS);
      if(!revealVictor && !gameWinner && Object.keys(seats).every(x=>revealed.has(+x))) setTimeout(askVictor, FLIP_MS);
    }
    postGameComment(s);
    return;
  }
  if(e.target.closest('.avatar')){ openChat(s); return; }   // clicking the player square opens the private chat
  if(revealMode){ revealed.has(s)?revealed.delete(s):revealed.add(s); layoutCircle(); return; }
  // Dealt grimoire: the token is split — top half kills/revives, bottom half flips alignment.
  const tokEl=e.target.closest('.token'); if(!tokEl || !dealt) return;
  if(nomination) return;   // during a nomination the hands are the seats' own: a click neither votes nor kills
  const r=tokEl.getBoundingClientRect();
  if(e.clientY < r.top + r.height/2){                                                                   // top: dead ↔ alive
    if(seats[s] && seats[s].alive) askDeathCause(s); else op({op:'toggle_alive',seat:s});               // a death asks how; a revive (or undoing a held night kill) doesn't
  }
  else pickToken('Add reminder to '+aliasOf(seats[s]&&seats[s].name),                     // bottom: reminders
                 t=>{ flyReminder(s, t.token, t.character, t.kind);
                      op({op:'add_reminder',seat:s,token:t.token,character:t.character,kind:t.kind}); });
});
// Right-click a token: the character menu (change character, or flip alignment on its own).
circleEl.addEventListener('contextmenu',e=>{ const tokEl=e.target.closest('.token'), avEl=e.target.closest('.avatar'), seatEl=e.target.closest('[data-seat]');
  if(!seatEl || !dealt) return; const s=+seatEl.dataset.seat;
  if(avEl && !revealMode){ e.preventDefault();
    if(bluffPending!==null){ placeBluff(s); return; }   // a bluff in hand goes down first
    nominatePick(s); return; }                          // otherwise: arm nominator, then pick nominee
  if(tokEl){ e.preventDefault(); characterMenu(s); } });
// Highlight the half of the token the cursor is over (top=kill, bottom=reminder), tracking the mouse.
function clearHover(){ circleEl.querySelectorAll('.token.hov-top,.token.hov-bot').forEach(t=>t.classList.remove('hov-top','hov-bot')); }
circleEl.addEventListener('mousemove',e=>{
  const tok=e.target.closest('.token');
  circleEl.querySelectorAll('.token.hov-top,.token.hov-bot').forEach(t=>{ if(t!==tok) t.classList.remove('hov-top','hov-bot'); });
  if(!tok||!dealt||revealMode||tok.classList.contains('empty')){ if(tok) tok.classList.remove('hov-top','hov-bot'); return; }
  const r=tok.getBoundingClientRect(), top=e.clientY < r.top+r.height/2;
  tok.classList.toggle('hov-top',top); tok.classList.toggle('hov-bot',!top);
});
circleEl.addEventListener('mouseleave',clearHover);
// (The hub's old bluff branch is gone — bluffs live in the corner bar now, and a second unguarded
// entry point would quietly sidestep the evil/in-play greying.)
// (The click-to-cycle victor control is gone — the winner is asked for once, at 'G', and the
// fireworks carry the answer. Nothing in the hub centre is clickable during the reveal.)

// Changing day/night takes a deliberate one-second hold of N, not a tap — a stray keypress shouldn't
// flip the whole table's phase. The bar fills over 1s; only if it completes does the phase toggle.
// nConsumed stops a held key from toggling again every second — it re-arms only on release.
let nHoldT=0, nHolding=false, nConsumed=false;
// One place that positions and shows the hold meter, so every hold (phase / end game /
// nomination) sits clear of the daybox AND of the reference sidebar when it's open — the card
// used to sit under the panel and the two stacked on top of each other.
function showHoldMeter(label){
  if(!phaseHoldEl) return;
  phaseHoldEl.querySelector('span').textContent=label;
  if(dayboxEl.offsetHeight) phaseHoldEl.style.bottom=(16+dayboxEl.offsetHeight+12)+'px';
  const refOpen = !document.body.classList.contains('rcol-collapsed');
  const refW = refOpen ? (($('#ref')||{}).offsetWidth||0) : 0;
  phaseHoldEl.style.right=(18+refW)+'px';       // slide inward past the open reference panel
  phaseHoldEl.classList.add('on');
}
function hideHoldMeter(){ if(phaseHoldEl) phaseHoldEl.classList.remove('on'); }
function startPhaseHold(){
  if(nHolding || nConsumed || !dealt || isEnded()) return;
  nHolding=true;
  showHoldMeter('Hold to change phase');
  nHoldT=setTimeout(()=>{
    nHolding=false; nConsumed=true; phaseHoldEl.classList.remove('on');
    if(dealt) advancePhase();
  }, 1000);
}
// Holding N used to flip the phase whatever was going on. A vote in flight was thrown away (its
// result came back after the nomination was gone), the nominations pass and its "counting…" line
// carried on into later days, and a living player left on the block was never executed. Now a
// running turn has to finish first, the day's open flows close with it, and the block is asked about.
async function advancePhase(){
  const night=/NIGHT/.test((lastPhase&&lastPhase.phase)||'');
  if(shot){ statusEl.textContent='Rule on the Slayer shot first.'; return; }
  if(nomination){ statusEl.textContent=`Finish the nomination of ${callName(nomination.nominee)} first: Mark, Close or Cancel it.`; return; }
  if(noms.busy || disc.busy){ statusEl.textContent='A seat is still taking its turn. Pause, or wait for it, then hold N again.'; return; }
  if(!night && blockSeat!=null && seats[blockSeat] && seats[blockSeat].alive){ endDayPrompt(); return; }
  await closeDayFlows(); op({op:'toggle_phase'});
}
async function closeDayFlows(){ if(noms.active) nomsEnd(false); if(disc.active) await discEnd(); statusEl.textContent=''; }
function endDayPrompt(){
  const s=blockSeat, nm=esc(callName(s));
  overlay.innerHTML=`<div class="panel"><h3>${nm} is on the block</h3>`
    +`<p class="muted">With ${blockVotes} vote${blockVotes===1?'':'s'}. At the end of the day, the player on the block is executed.</p>`
    +`<div style="margin-top:12px"><button class="btn" id="edExec">Execute ${nm} and end the day</button> `
    +`<button class="btn ghost" id="edSkip">End the day without an execution</button> <button class="btn ghost" id="edCancel">Cancel</button></div></div>`;
  overlay.classList.add('on');
  $('#edCancel').onclick=closeOverlay;
  $('#edSkip').onclick=async()=>{ closeOverlay(); await closeDayFlows(); op({op:'toggle_phase'}); };
  // The kill goes through first and plays its flip; night falls once it has landed.
  $('#edExec').onclick=async()=>{ closeOverlay(); await closeDayFlows(); await op({op:'toggle_alive',seat:s,by:'execution'});
    setTimeout(()=>op({op:'toggle_phase'}), FLIP_MS+SETTLE_PAD_MS); };
}
function cancelPhaseHold(){ clearTimeout(nHoldT); nHolding=false; if(phaseHoldEl) phaseHoldEl.classList.remove('on'); }
// Hold G to END the game (mirrors the hold-N pattern) — a deliberate hold, not a stray keypress.
let gHoldT=0, gHolding=false, gConsumed=false;
function startEndHold(){
  if(gHolding || gConsumed || !dealt || isEnded()) return;
  gHolding=true;
  showHoldMeter('Hold to end game');
  gHoldT=setTimeout(()=>{ gHolding=false; gConsumed=true; hideHoldMeter(); endGameHold(); }, 1000);
}
function cancelEndHold(){ clearTimeout(gHoldT); gHolding=false; if(phaseHoldEl) phaseHoldEl.classList.remove('on'); }
document.addEventListener('keydown',e=>{
  const t=e.target; if(t && typeof t.matches==='function' && t.matches('input,textarea,select')) return;
  const k=e.key.toLowerCase();
  if(k==='1'){ e.preventDefault(); overlay.classList.contains('on')?closeOverlay():seatManager(); }
  else if(k==='5'){ e.preventDefault(); overlay.classList.contains('on')?closeOverlay():bagBuilder(); }
  else if(k==='s' && overlay.querySelector('#shuf2')){ e.preventDefault(); overlay.querySelector('#shuf2').click(); }   // S = shuffle, in the bag builder
  else if(k==='n'){ e.preventDefault(); if(!e.repeat) startPhaseHold(); }   // HOLD a full second — see startPhaseHold
  else if(k==='g'){ e.preventDefault(); if(!e.repeat) startEndHold(); }     // HOLD a full second to END the game
  else if(k==='p'){ e.preventDefault(); overlay.classList.contains('on')?closeOverlay():openTalksViewer(); }
  else if(k==='c'){ e.preventDefault(); overlay.classList.contains('on')?closeOverlay():openCostPanel(); }
  else if(k==='h'){ e.preventDefault(); document.body.classList.toggle('bare3d'); }   // hide all UI → just the 3D backdrop
  else if(k==='escape'){ if(window.__closeSettings) window.__closeSettings(); if(document.body.classList.contains('bare3d')) document.body.classList.remove('bare3d'); closeOverlay(); closeMenu(); closeChat(); cancelPending(); cancelBluff(); }
});
// Releasing N/G (or the window losing focus) cancels a partial hold and re-arms it for next time.
document.addEventListener('keyup',e=>{ const k=e.key.toLowerCase();
  if(k==='n'){ cancelPhaseHold(); nConsumed=false; } else if(k==='g'){ cancelEndHold(); gConsumed=false; } });
window.addEventListener('blur',()=>{ cancelPhaseHold(); nConsumed=false; cancelEndHold(); gConsumed=false; cancelNomHold(); });
// The nominee hold is a MOUSE hold: releasing the button (anywhere) resolves it.
window.addEventListener('mouseup', cancelNomHold);
circleEl.addEventListener('mouseleave', cancelNomHold);


// ---- Liquid Glass: mode, pointer-lit rim, and the lens ---------------------------------------
// Mode: the ST's choice (⚙), else Off when the system asks for reduced transparency, else Full in
// Chromium (the only engine that runs SVG filters as a backdrop-filter) and Light elsewhere.
const LG_SEL='.hbtn,#costBtn,#ttsBtn,#settingsBtn,#dayflow,#nombar,#shotbar';
const lgChromium=!!(navigator.userAgentData && navigator.userAgentData.brands && navigator.userAgentData.brands.some(b=>/Chromium/.test(b.brand)));
function lgMode(){
  let m=null; try{ m=localStorage.getItem('botc.glass'); }catch(e){}
  if(m==='full'||m==='light'||m==='off') return m;
  if(window.matchMedia && matchMedia('(prefers-reduced-transparency: reduce)').matches) return 'off';
  return lgChromium ? 'full' : 'light';
}
let lgCur='off';
function lgSet(m){
  lgCur=m; document.body.classList.toggle('lg', m!=='off'); document.body.classList.toggle('lg-full', m==='full');
  const sel=$('#glassMode'); if(sel) sel.value=m;
  document.querySelectorAll(LG_SEL).forEach(lgApply);
}
// The lens. A displacement map for a rounded rectangle of this exact size: within a band along the
// edge, each pixel samples the backdrop from further in (R/G = x/y offset, 128 = none), strongest
// at the rim, so the city bends at the glass edge the way a thick pane bends light. One map per
// size, cached; the filter is referenced from the element's own backdrop-filter.
const lgMaps=new Map(); let lgDefs=null;
function lgMap(w,h,r){
  const key=w+'x'+h+'x'+r; if(lgMaps.has(key)) return lgMaps.get(key);
  const id='lgf'+lgMaps.size;
  const cv=document.createElement('canvas'); cv.width=w; cv.height=h;
  const ctx=cv.getContext('2d'), img=ctx.createImageData(w,h), d=img.data;
  const band=Math.max(4, Math.min(16, h*0.42)), hw=w/2, hh=h/2;
  for(let y=0;y<h;y++) for(let x=0;x<w;x++){
    const px=x+0.5-hw, py=y+0.5-hh, ax=Math.abs(px), ay=Math.abs(py);
    const qx=ax-(hw-r), qy=ay-(hh-r);
    let dist, nx, ny;
    if(qx>0 && qy>0){ const L=Math.hypot(qx,qy)||1; dist=r-L; nx=Math.sign(px)*qx/L; ny=Math.sign(py)*qy/L; }
    else if(qx>qy){ dist=hw-ax; nx=Math.sign(px); ny=0; }
    else { dist=hh-ay; nx=0; ny=Math.sign(py); }
    const t=Math.max(0, Math.min(1, 1-dist/band)), m=t*t;          // 0 inside, 1 at the rim
    const i=(y*w+x)*4;
    d[i]=Math.round(128-nx*m*127); d[i+1]=Math.round(128-ny*m*127); d[i+2]=128; d[i+3]=255;
  }
  ctx.putImageData(img,0,0);
  if(!lgDefs){ lgDefs=document.createElementNS('http://www.w3.org/2000/svg','svg'); lgDefs.setAttribute('width','0'); lgDefs.setAttribute('height','0');
    lgDefs.style.position='absolute'; lgDefs.setAttribute('aria-hidden','true'); document.body.appendChild(lgDefs); }
  const scale=Math.round(Math.min(18, h*0.36));
  lgDefs.insertAdjacentHTML('beforeend',
    `<filter id="${id}" x="0" y="0" width="${w}" height="${h}" filterUnits="userSpaceOnUse" primitiveUnits="userSpaceOnUse" color-interpolation-filters="sRGB">`
    +`<feImage href="${cv.toDataURL()}" x="0" y="0" width="${w}" height="${h}" preserveAspectRatio="none" result="m"/>`
    +`<feDisplacementMap in="SourceGraphic" in2="m" scale="${scale}" xChannelSelector="R" yChannelSelector="G"/></filter>`);
  lgMaps.set(key,id); return id;
}
function lgApply(el){
  if(lgCur!=='full' || !lgChromium){ el.style.backdropFilter=''; el.style.webkitBackdropFilter=''; return; }
  const w=Math.round(el.offsetWidth), h=Math.round(el.offsetHeight); if(w<4||h<4) return;
  const r=Math.min(h/2, w/2, parseFloat(getComputedStyle(el).borderTopLeftRadius)||h/2);
  const f=`url(#${lgMap(w,h,Math.round(r))}) blur(var(--lg-blur)) saturate(var(--lg-sat)) brightness(var(--lg-bright))`;
  if(el.style.backdropFilter!==f){ el.style.backdropFilter=f; el.style.webkitBackdropFilter=f; }
}
// Capsules come and go (the header's buttons are re-rendered; the day bar shows and hides), so
// each is watched for size, and the header for new ones.
const lgRO=new ResizeObserver(es=>es.forEach(e=>lgApply(e.target)));
function lgWatch(){ document.querySelectorAll(LG_SEL).forEach(el=>{ if(!el._lg){ el._lg=1; lgRO.observe(el); } lgApply(el); }); }
new MutationObserver(lgWatch).observe($('#hdrctl'), {childList:true});
// The rim's highlight follows the pointer across a capsule (one write a frame).
let lgPt=null, lgRaf=0;
document.addEventListener('pointermove', e=>{
  if(lgCur==='off') return;
  const el=e.target.closest && e.target.closest(LG_SEL); if(!el) return;
  lgPt={el, x:e.clientX, y:e.clientY};
  if(!lgRaf) lgRaf=requestAnimationFrame(()=>{ lgRaf=0; const p=lgPt; if(!p) return; const b=p.el.getBoundingClientRect();
    p.el.style.setProperty('--lgx', ((p.x-b.left)/b.width*100).toFixed(1)+'%'); p.el.style.setProperty('--lgy', ((p.y-b.top)/b.height*100).toFixed(1)+'%'); });
}, {passive:true});
document.addEventListener('pointerout', e=>{ const el=e.target.closest && e.target.closest(LG_SEL);
  if(el && !el.contains(e.relatedTarget)){ el.style.removeProperty('--lgx'); el.style.removeProperty('--lgy'); } });
$('#glassMode').addEventListener('change', e=>{ try{ localStorage.setItem('botc.glass', e.target.value); }catch(_){} lgSet(e.target.value);
  // The city is built once, at load: switching between the gothic and the futuristic one reloads
  // the page (a game this tab was running resumes by itself).
  if(typeof window.__cityFuture==='boolean' && (e.target.value!=='off')!==window.__cityFuture) location.reload(); });
lgSet(lgMode()); lgWatch();

// ---- The status line expires --------------------------------------------------------------
// It used to keep whatever it was last told until something else spoke, so "3 hands up —
// counting…" or a voice warning could sit there long after it meant anything. A message now fades
// after 9 s (errors after 20 s), but not while a turn it may be describing is still running.
(function(){
  let t=0;
  const busy=()=> noms.busy || disc.busy || !!(nomination && nomination.running) || aiPhase.running;
  const arm=()=>{
    clearTimeout(t); statusEl.classList.remove('fading');
    const txt=statusEl.textContent; if(!txt) return;
    t=setTimeout(function tick(){
      if(busy()){ t=setTimeout(tick, 2000); return; }
      statusEl.classList.add('fading');
      t=setTimeout(()=>{ if(statusEl.textContent===txt) statusEl.textContent=''; statusEl.classList.remove('fading'); }, 500);
    }, /error|failed/i.test(txt) ? 20000 : 9000);
  };
  new MutationObserver(arm).observe(statusEl, {childList:true, characterData:true, subtree:true});
})();

// ---- Settings popover (keybinds) + collapsible side panels ------------------
(function(){
  const gear=$('#settingsBtn'), panel=$('#settingsPanel'), lT=$('#lcolToggle'), rT=$('#rcolToggle');
  function syncArrows(){
    const lc=document.body.classList.contains('lcol-collapsed'), rc=document.body.classList.contains('rcol-collapsed');
    if(lT) lT.innerHTML = lc?'&rsaquo;':'&lsaquo;';
    if(rT) rT.innerHTML = rc?'&lsaquo;':'&rsaquo;';
  }
  function persist(){ try{ localStorage.setItem('botc.lcol',document.body.classList.contains('lcol-collapsed')?'1':'0');
    localStorage.setItem('botc.rcol',document.body.classList.contains('rcol-collapsed')?'1':'0'); }catch(e){} }
  try{ if(localStorage.getItem('botc.lcol')==='1') document.body.classList.add('lcol-collapsed');
       if(localStorage.getItem('botc.rcol')==='1') document.body.classList.add('rcol-collapsed'); }catch(e){}
  if(gear&&panel){
    gear.addEventListener('click',e=>{ e.stopPropagation(); panel.classList.toggle('on'); syncFps(); });
    document.addEventListener('click',e=>{ if(panel.classList.contains('on') && !panel.contains(e.target) && e.target!==gear){ panel.classList.remove('on'); fpsStop(); } });
  }
  // Panels are fixed overlays over a full-area board, so toggling them never moves
  // the clocktower — no relayout needed.
  if(lT) lT.addEventListener('click',()=>{ document.body.classList.toggle('lcol-collapsed'); syncArrows(); persist(); });
  if(rT) rT.addEventListener('click',()=>{ document.body.classList.toggle('rcol-collapsed'); syncArrows(); persist(); });
  syncArrows();
  const ttsT=$('#ttsToggle'), ttsB=$('#ttsBtn');
  window.__setTts=function(v){
    ttsOn=!!v;
    try{ localStorage.setItem('botc.tts', ttsOn?'1':'0'); }catch(e){}
    if(ttsT) ttsT.checked=ttsOn;
    if(ttsB){ ttsB.classList.toggle('on', ttsOn); ttsB.innerHTML = ttsOn?'&#128266;':'&#128263;';
              ttsB.title = 'Voice narration: '+(ttsOn?'ON':'OFF'); }
    if(!ttsOn) ttsStopAll();
    statusEl.textContent = 'voice narration '+(ttsOn?'on':'off');
  };
  if(ttsT) ttsT.addEventListener('change',()=>window.__setTts(ttsT.checked));
  if(ttsB) ttsB.addEventListener('click',()=>window.__setTts(!ttsOn));
  window.__setTts(ttsOn);   // paint the initial state so OFF is visibly OFF
  const bgEl=$('#bgFps');
  if(bgEl){
    bgEl.value=String(window.__bgFps!=null ? window.__bgFps : 30);
    bgEl.addEventListener('change',()=>{
      const f=parseInt(bgEl.value,10);
      try{ localStorage.setItem('botc.bgfps', String(f)); }catch(e){}
      if(window.__cityWorker) window.__cityWorker.postMessage({type:'fps', fps:f});
      statusEl.textContent='background: '+(f?f+' fps':'paused');
    });
  }
  const volEl=$('#ttsVol');
  if(volEl){
    const paintVol=()=>{ volEl.value=Math.round(ttsVolume*100); volEl.title='Voice volume: '+Math.round(ttsVolume*100)+'%'; };
    volEl.addEventListener('input',()=>{
      ttsVolume=Math.max(0, Math.min(1, volEl.value/100));
      if(ttsAudio) ttsAudio.volume=ttsVolume;   // the line being spoken changes too
      try{ localStorage.setItem('botc.ttsVol', String(ttsVolume)); }catch(e){}
      paintVol();
    });
    paintVol();
  }
  // FPS readout — runs ONLY while the panel is open. The UI number comes from an rAF
  // sampler, and a permanently re-arming rAF would itself force the page to produce frames
  // (the very cost we spent all day removing), so it must die with the panel. The 3D number
  // is the worker's own frame counter, diffed once a second over the message bridge.
  const fpsEl=$('#fpsStat');
  let fpsRaf=0, fpsFrames=0, fpsT0=0, fpsIv=0, wkPrev=null;
  function fpsTick(){ fpsFrames++; fpsRaf=requestAnimationFrame(fpsTick); }
  function fpsStart(){
    if(fpsIv) return;
    fpsFrames=0; fpsT0=performance.now(); wkPrev=null; fpsRaf=requestAnimationFrame(fpsTick);
    fpsIv=setInterval(()=>{
      const now=performance.now(), ui=Math.round(fpsFrames/((now-fpsT0)/1000)); fpsFrames=0; fpsT0=now;
      const wk=window.__cityWorker;
      if(!wk){ if(fpsEl) fpsEl.textContent='UI '+ui+' · 3D off'; return; }
      const h=e=>{ if(!(e.data&&e.data.type==='fpsprobe')) return; wk.removeEventListener('message',h);
        let txt='UI '+ui+' · 3D …';
        if(wkPrev && e.data.now>wkPrev.now){
          const bf=(e.data.frames-wkPrev.frames)/((e.data.now-wkPrev.now)/1000);
          txt='UI '+ui+' · 3D '+(isFinite(bf)&&bf>=0?Math.round(bf):0);
        }
        wkPrev={frames:e.data.frames, now:e.data.now};
        if(fpsEl) fpsEl.textContent=txt; };
      wk.addEventListener('message',h); wk.postMessage({type:'fpsprobe'});
    },1000);
  }
  function fpsStop(){ if(!fpsIv) return; clearInterval(fpsIv); fpsIv=0; cancelAnimationFrame(fpsRaf); fpsRaf=0; wkPrev=null; if(fpsEl) fpsEl.textContent='UI — · 3D —'; }
  function syncFps(){ panel && panel.classList.contains('on') ? fpsStart() : fpsStop(); }
  window.__closeSettings=function(){ if(panel) panel.classList.remove('on'); fpsStop(); };
  // (The private chat is a centered card now, so opening it deliberately does NOT touch the
  // left panel — the ST's collapse state is theirs to control.)
})();

// Where this page is in the server's history: the deal it belongs to (the server's started_at)
// and the last persistent event it ran (seq, and the event itself as JSON). A reconnect to the
// same game runs only what came after; anything else replays from the top.
let streamGame=null, lastSeq=-1, lastSig=null;
function handle(evt){
  if(evt.kind!=='backlog' && pendingResume && !startedThisSession && !dealt){
    // Still on "Resume game": the server's game is going on without this page (a whisper or
    // a discussion turn that was in flight at the reload). Keep its events for the Resume
    // replay instead of drawing them on the setup screen, where Resume would then lose them.
    if(evt.kind==='setup'){ pendingResume=null; startedThisSession=true; }   // a new deal (another tab) replaces it
    else if(evt.kind==='aborted'){ pendingResume=null; }
    else if(evt.seq>=0){ pendingResume.push(evt); return; }
  }
  if(evt.seq>=0){
    // The same event twice (live, and in a backlog sent as it went out) would draw it twice.
    if(!replaying && evt.seq<=lastSeq && evt.kind!=='setup') return;
    lastSeq=evt.seq; lastSig=JSON.stringify(evt);
  }
  switch(evt.kind){
    case 'backlog': {
      // On a FRESH open, don't auto-resume a game the server is still holding from before —
      // offer it as "Resume" and show the setup screen instead.
      const events=evt.events||[];
      if(!startedThisSession && events.some(e=>e.kind==='setup')){ pendingResume=events; streamGame=evt.game||null;
        if(wasDriving(evt.game)){ resumeGame(); break; }
        renderHdrCtl(); break; }
      // A reconnect mid-session (server restart, network blip): if the server is still on the
      // game this board shows, run only the events the page missed (plus the closing snapshot).
      // Replaying all of it used to append every log line a second time and re-deal the tokens.
      const same=lastSeq>=0 && streamGame!=null && evt.game===streamGame
        && events[lastSeq] && JSON.stringify(events[lastSeq])===lastSig;
      let todo=events;
      if(same) todo=events.filter(e=>!(e.seq>=0) || e.seq>lastSeq);
      else if(events.some(e=>e.kind==='setup')){ logEl.innerHTML=''; talkTurnLines=new Set(); }   // a different game: start the log over
      streamGame=evt.game||null;
      if(!events.some(e=>e.seq>=0)){ lastSeq=-1; lastSig=null; }
      replaying=true; try{ todo.forEach(handle); }finally{ replaying=false; } afterReplay(); break; }
    case 'setup': { grimoire=evt.grimoire; if(evt.game) streamGame=evt.game;
      if(!replaying){ startedThisSession=true; markDriving(); }   // dealt live (here, or the bag builder): this page follows the game now
      const tc=(grimoire&&grimoire.true_characters)||{}, bel=(grimoire&&grimoire.believed_characters)||{};
      const wasDealt=dealt;
      seats={}; (evt.seats||[]).forEach(s=>seats[s.seat]={name:s.name,character:tc[s.seat],believed:bel[s.seat]||tc[s.seat],alive:true,is_ghost:false,ghost_vote:true,alignment:(['minion','demon'].includes(teamOf(tc[s.seat]))?'evil':'good')});
      seatLogText=''; shot=null; haveShot=new Set(); demonAsk=false; shotTold=false; renderShot();
      reminderTokens=(grimoire&&grimoire.reminder_tokens)||[]; bluffs=(grimoire&&grimoire.demon_bluffs)||[]; redHerring=grimoire&&grimoire.red_herring_seat;
      revealed.clear(); revealVictor=null; revealMode=false; document.body.classList.remove('reveal'); clearTimeout(clearT); squareEl.classList.remove('clearing'); nomination=null; nomPending=null; blockSeat=null; blockVotes=0; dealt=true; squareEl.classList.add('dealt');
      gameWinner=null; talkThreads={}; talkOrder=[]; talkTurnLines=new Set(); clearThinking(); renderHdrCtl();   // a fresh deal is a fresh game
      // Deal: spin every token in (up/down) as the character fades in, a team at a time: the Demon
      // first, then the Minions, the Outsiders and the Townsfolk (by seat within a team), with an
      // extra beat between teams so each reads as a group.
      pendingAnim={};
      const DEAL_RANK={demon:0,minion:1,outsider:2,townsfolk:3}, rk=s=>{ const r=DEAL_RANK[teamOf(seats[s].character)]; return r==null?4:r; };
      let lastDelay=0;
      Object.keys(seats).map(Number).sort((a,b)=>rk(a)-rk(b)||a-b).forEach((seat,i,arr)=>{
        const groups=new Set(arr.slice(0,i+1).map(rk)).size-1;   // team boundaries crossed so far
        lastDelay=i*DEAL_STAGGER_MS+groups*DEAL_TEAM_GAP_MS;
        pendingAnim[seat]={type:'deal',delay:lastDelay}; });
      dealFlag=true;
      layoutCircle(); renderHub(null); renderRef();
      // Once the last token has finished dealing, re-render clean so tokens settle to their
      // final static state (drops the one-shot anim class; borders rest at their alignment colour).
      clearTimeout(settleT); settleT=setTimeout(()=>{ if(dealt&&!revealMode) layoutCircle(); }, lastDelay+DEAL_MS+SETTLE_PAD_MS);
      break; }
    case 'st_state': { const g=evt.grimoire, tc=g.true_characters||{}, bel=g.believed_characters||{};
      executedToday=evt.executed_today||[];
      const told=shotTold; shotTold=false;   // the Storyteller's line has just announced this death
      if(dealFlag){
        // The st_state that immediately follows a deal — refresh data but DON'T re-render
        // (that would clobber the deal spin still playing from the setup render).
        (evt.players||[]).forEach(p=>{ seats[p.seat]=Object.assign(seats[p.seat]||{},{name:p.name,character:tc[p.seat],believed:bel[p.seat]||tc[p.seat],alive:p.alive,is_ghost:p.is_ghost,ghost_vote:p.ghost_vote,alignment:p.alignment}); });
        reminderTokens=g.reminder_tokens||[]; bluffs=g.demon_bluffs||[]; redHerring=g.red_herring_seat; tokensAvail=evt.tokens||[]; dealt=true;
        dealFlag=false; const prevPh=lastPhase; renderHub({phase:evt.phase,day:evt.day,night:evt.night}); followPhase(prevPh, lastPhase); renderRef(); setShot(evt); renderDayFlow(); break;
      }
      // Detect what changed for per-token animations, comparing before overwriting.
      (evt.players||[]).forEach(p=>{ const prev=seats[p.seat]||{}, nc=tc[p.seat], na=p.alignment;
        if(prev.alive===true && p.alive===false){ pendingAnim[p.seat]={type:'kill'};                       // died: flip + grey background reveals mid-flip
          // A night click is only held for dawn (and can be undone), so it isn't logged here:
          // the "Dawn: … died in the night." line announces it once it's real.
          // Only an execution is called one: a day death off the block (a Slayer shot) says "died".
          // The server names the cause; an older save without it keeps the old wording.
          if(!p.dies_at_dawn && !(told && p.death_by==='slayer')) add('action', `&#128128; <b>${esc(aliasOf(p.name))}</b> `
            +(p.death_by==='virgin' ? 'was executed for nominating the Virgin.'
              : p.death_by==='slayer' ? 'was shot by the Slayer and died.'
              : p.death==='day' ? 'died.' : p.death==='night' ? 'died in the night.' : 'was executed.'));
          if(p.seat===blockSeat){ pendingAnim[p.seat].blockOut=true; blockSeat=null; blockVotes=0; } }     // ...and if they were marked, the skull leaves on that same flip
        else if(prev.dies_at_dawn && !p.dies_at_dawn && p.alive===false)                                  // a held night death has landed at dawn
          add('action', `&#128128; <b>${esc(aliasOf(p.name))}</b> died in the night.`);
        else if(prev.alive===false && p.alive===true){ pendingAnim[p.seat]={type:'revive', ghost:prev.ghost_vote!==false};               // revived: flip + grey background vanishes mid-flip
          // Usually undoing a misclick. Say so, or the log keeps a death that the server has dropped.
          // (A held night death undone before dawn was never logged, so there's nothing to take back.)
          if(!prev.dies_at_dawn) add('action', `&#8634; <b>${esc(aliasOf(p.name))}</b> is alive again.`); }
        else if(prev.character!=null && prev.alignment!=null && (prev.character!==nc || String(prev.alignment).toLowerCase()!==String(na||'').toLowerCase())){
          const pcid=prev.believed||prev.character, pa=(prev.alignment||'').toLowerCase(), psuf=pa==='evil'?'e':(pa==='good'?'g':null);
          // Carry the whole old face — id, alignment suffix and alive state — not just its art URL.
          // The curved name is a separate element from the art, so covering only the art let the NEW
          // name show from frame one while the OLD art was still up.
          pendingAnim[p.seat]={type:'change', oldCid:pcid, oldSuf:psuf, oldAlive:prev.alive!==false,
                               oldBorder:pa==='evil'?'#d43a2a':'#3f7fd6'};   // art + name + border all swap mid-flip
        }
        seats[p.seat]=Object.assign(seats[p.seat]||{},{name:p.name,character:nc,believed:bel[p.seat]||nc,alive:p.alive,is_ghost:p.is_ghost,ghost_vote:p.ghost_vote,alignment:na,dies_at_dawn:!!p.dies_at_dawn});
        });
      reminderTokens=g.reminder_tokens||[];
      const nBluffs=g.demon_bluffs||[];   // spin any bluff that was just (re)selected
      for(let i=0;i<3;i++){ if(nBluffs[i] && nBluffs[i]!==bluffs[i]) bluffAnim[i]=true; }
      bluffs=nBluffs; redHerring=g.red_herring_seat; tokensAvail=evt.tokens||[]; dealt=true; squareEl.classList.add('dealt');
      if(Object.keys(bluffAnim).length){ clearTimeout(bluffSettleT); bluffSettleT=setTimeout(()=>renderCorners(), DEAL_MS+SETTLE_PAD_MS); }
      if(/NIGHT/.test(evt.phase||'')){                                                                     // block & nominations are daytime-only
        // Flip the skull off the block as night falls — unless that seat is already animating (e.g.
        // it died this very tick, which carries its own blockOut).
        if(blockSeat!=null && !pendingAnim[blockSeat]) pendingAnim[blockSeat]={type:'blockout', blockOut:true};
        blockSeat=null; blockVotes=0; nomination=null; nomPending=null;
      } else if(replaying && 'on_the_block' in evt){
        // Reloading the page (Resume) or reconnecting replays the history into a blank board, and
        // the block lived only here — so it came back empty, while the server and every seat's
        // prompt still had someone on it. Take the server's word for it while replaying. Live,
        // the page leads (it times the skull to the flips) and the server only follows.
        // (The server already leaves out a block whose seat has been executed.)
        blockSeat=(evt.on_the_block==null?null:+evt.on_the_block); blockVotes=evt.on_the_block_tally||0;
      }
      const flipped=Object.keys(pendingAnim).length>0, prevPh=lastPhase;
      renderHub({phase:evt.phase,day:evt.day,night:evt.night}); followPhase(prevPh, lastPhase); layoutCircle(); renderRef();
      // After a flip finishes, re-render once so the token settles to its clean static state
      // (removes the one-shot anim class; text/border rest at their final values).
      if(flipped){ clearTimeout(settleT); settleT=setTimeout(()=>layoutCircle(), FLIP_MS+SETTLE_PAD_MS); }
      // A winner declared server-side (End Game, or an engine auto-win) puts the board into its ended state.
      if(evt.winner && !isEnded()){ gameWinner=evt.winner; postgame=true; revealMode=true; document.body.classList.add('reveal'); revealed.clear(); Object.keys(seats).map(Number).forEach(s=>revealed.add(s)); nomination=null; nomPending=null; renderHub(); renderHdrCtl(); }
      setShot(evt); renderDayFlow(); renderHdrCtl();   // day/night just changed — re-gate day-flow bar + lifecycle
      break; }
    case 'cost': costLive(evt); break;
    case 'thinking': { if(evt.active) thinkingSeats.set(evt.seat, evt.what||'speak'); else thinkingSeats.delete(evt.seat); renderThinkbar(); paintSeatStates(); break; }
    case 'stream_start': streamStart(evt); break;
    case 'stream_delta': streamDelta(evt); break;
    case 'stream_end': streamEnd(evt); break;
    case 'aborted': resetToSetup(); statusEl.textContent='game aborted'; break;   // server wiped the game
    case 'public': { if((evt.entry||{}).kind==='st' && / claims Slayer and shoots .* dies\.$/.test(evt.entry.text||'')) shotTold=true;
      renderSpeech(evt.entry);   // an AI seat spoke or nominated
      // The nomination pass lives in this page, so a reload ends it. Remember from the log
      // whether today's was still open, so it can be continued.
      const en=evt.entry||{};
      if(en.speaker_id===-1){ const was=nomsOpenDay;
        if(en.text==='Nominations are open.') nomsOpenDay=en.day; else if(en.text==='Nominations are closed.') nomsOpenDay=null;
        if(nomsOpenDay!==was && !replaying) renderDayFlow(); }
      break; }
    case 'phase_start': {
      aiPhase.running=true;
      const lbl = evt.phase==='private_talks' ? 'Whispers'
                : evt.phase==='dawn' ? 'Dawn — final words' : 'Public discussion';
      aiPhase.label=lbl;
      add('phase', evt.phase==='private_talks' ? `&#128274; Whispers begin (Day ${evt.day})`
                 : evt.phase==='dawn' ? `&#128128; Dawn — the dead speak their final words` : `&#128172; Public discussion begins`);
      renderDayFlow(); break; }
    case 'phase_done': {
      aiPhase.running=false; clearThinking();   // belt-and-suspenders: drop any stray thinking state
      const nm = evt.phase==='private_talks'?'Whispers' : evt.phase==='dawn'?'Dawn final words' : 'Public discussion';
      add('phase', nm+(evt.cancelled?' stopped':' complete')+'.');
      renderDayFlow(); break; }
    case 'whisper_round': {
      // The turn's log line exists from the first round, so the ST can open it and watch.
      talkTurnLine(evt.day, evt.turn);
      aiPhase.label=`Whispers — round ${evt.round} of ${evt.rounds}`;
      renderDayFlow(); renderTurnTalksLive(evt.day, evt.turn);
      break; }
    case 'talk': {   // one whisper (or, from an older save, one line of a paired talk)
      let th=talkThreads[evt.thread];
      if(!th){ th=talkThreads[evt.thread]={day:evt.day, turn:evt.turn, seats:evt.seats||[evt.speaker, evt.partner], messages:[]}; talkOrder.push(evt.thread); }
      th.messages.push({seat:evt.speaker, name:evt.speaker_name, text:evt.text});
      talkTurnLine(evt.day, evt.turn);
      renderTurnTalksLive(evt.day, evt.turn);
      break; }
    case 'phase_note': statusEl.textContent=evt.text||''; add('phase', `<span class="muted">${esc(evt.text||'')}</span>`); break;
    case 'ai_error': add('aierr', `&#9888; AI ${esc(evt.where||'')} error (seat ${(+evt.seat)+1}): ${esc(evt.message||'')}`); break;
    case 'system': { const ev=evt.event||{}; if(ev.event==='night_death') add('death',`&#127769; ${esc(ev.name)} was killed in the night.`); break; }
    case 'error': add('death',`<span class="k-death">error: ${esc(evt.message)}</span>`); break;
  }
}

document.querySelectorAll('.tab').forEach(tb=>tb.onclick=()=>setRefTab(tb.dataset.t));
async function loadRef(){ try{ refData=await(await fetch('/script')).json(); renderRef('script'); }catch(e){ $('#refbody').innerHTML='<span class="muted">reference unavailable</span>'; } layoutCircle(); }
function connect(){ const proto=location.protocol==='https:'?'wss':'ws'; const sock=new WebSocket(`${proto}://${location.host}/ws`); sock.onmessage=m=>handle(JSON.parse(m.data)); sock.onclose=()=>setTimeout(connect,1500); }
window.addEventListener('resize',layoutCircle);
syncSetupSeats(); renderHdrCtl(); loadRef(); connect();
</script>
</body></html>"""


if __name__ == "__main__":  # pragma: no cover
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8010)
