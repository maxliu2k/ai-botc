"""Standalone Blood on the Clocktower server — its own FastAPI app and port.

This is deliberately isolated from ``app.server`` (the multi-mode arena): a
separate ``FastAPI()`` instance, the BOTC website, and its own websocket/event
bus.

Model identities are completely separate from the underlying model backend.

In local mode, for example:

    Atlas  -> bonsai-27b
    Cinder -> bonsai-27b
    Iris   -> bonsai-27b

The names remain distinct players everywhere in the game.

Launch:

    python -m app.botc_server --preset local

or:

    python -m app.botc_server --local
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
from pathlib import Path
from typing import Any, Dict, List, Set

mimetypes.add_type(
    "image/webp",
    ".webp",
)

from fastapi import (
    FastAPI,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

from . import model_registry


from . import avalon, botc, botc_agents

# --------------------------------------------------------------------------
# Console logging
# --------------------------------------------------------------------------
# Uvicorn configures its own logging handlers, so application loggers can
# otherwise be quiet even when LOGGER.info()/warning()/exception() is used.
# Explicitly configure the BOTC and Avalon loggers so model requests and
# raw LM Studio responses are always visible in the terminal.

_LOG_FORMAT = (
    "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
)

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)

if not any(
    isinstance(handler, logging.StreamHandler)
    and getattr(handler, "_botc_console", False)
    for handler in _root_logger.handlers
):
    _console_handler = logging.StreamHandler()
    _console_handler._botc_console = True
    _console_handler.setLevel(logging.INFO)
    _console_handler.setFormatter(
        logging.Formatter(_LOG_FORMAT)
    )
    _root_logger.addHandler(_console_handler)

LOGGER = logging.getLogger("botc.server")
LOGGER.setLevel(logging.INFO)

AVALON_LOGGER = logging.getLogger("avalon")
AVALON_LOGGER.setLevel(logging.INFO)

AVALON_LOGGER.propagate = True 
LOGGER.propagate = True

# ==========================================================================
# Identity helpers
# ==========================================================================

def active_identities() -> Dict[str, str]:
    """
    Map active public identities to themselves.

    This intentionally does NOT translate local identities into provider
    aliases. In local mode Atlas is Atlas, Cinder is Cinder, etc.
    """
    return {
        name: name
        for name in model_registry.identity_names()
    }


def roster_alias(name: str) -> str:
    """
    Resolve a display name to an active identity.

    Local identity names remain unchanged.

    For the default preset, compatibility is retained with entries such as:

        GPT-5.6 Terra -> Terra
        Claude Opus 5 -> Opus
    """
    table = model_registry.identity_table()

    if name in table:
        return name

    for identity, entry in table.items():
        if (
            entry.get("display_name")
            == name
        ):
            return identity

    return name


def local_identity_names() -> List[str]:
    return model_registry.identity_names(
        preset=model_registry.PRESET_LOCAL
    )


# ==========================================================================
# App
# ==========================================================================

app = FastAPI(
    title="Blood on the Clocktower — AI Arena"
)


# ==========================================================================
# Static files
# ==========================================================================

_STATIC = (
    Path(__file__).resolve().parent
    / "website"
    / "static"
)

_CHAR_ASSETS = _STATIC / "assets"

app.mount(
    "/assets",
    StaticFiles(
        directory=str(_CHAR_ASSETS),
        check_dir=False,
    ),
    name="assets",
)

_LOGOS = _STATIC / "logos"

app.mount(
    "/logos",
    StaticFiles(
        directory=str(_LOGOS),
        check_dir=False,
    ),
    name="logos",
)

_BOTC_ASSETS = _STATIC / "botc"

app.mount(
    "/botc-assets",
    StaticFiles(
        directory=str(_BOTC_ASSETS),
        check_dir=False,
    ),
    name="botc-assets",
)


# ==========================================================================
# Startup / restore
# ==========================================================================

@app.on_event("startup")
async def _on_startup() -> None:
    _restore_from_disk()


# ==========================================================================
# ElevenLabs voice narration
# ==========================================================================

_KEYS_DIR = (
    Path(__file__).resolve().parents[1]
    / "keys"
)

_TTS_MODEL = "eleven_flash_v2_5"

_TTS_FALLBACK_VOICE = (
    "21m00Tcm4TlvDq8ikWAM"
)

_ELEVEN_VOICES: Dict[str, Any] = {
    "map": None,
    "ts": 0.0,
}

_TTS_CACHE: Dict[str, bytes] = {}
_TTS_CACHE_ORDER: List[str] = []

_TTS_USAGE: Dict[str, Dict[str, int]] = {}

_TTS_USD_PER_1K_CHARS = 0.05


def _eleven_key() -> str:
    value = os.environ.get(
        "ELEVENLABS_API_KEY",
        "",
    ).strip()

    if value:
        return value

    path = _KEYS_DIR / "11key.txt"

    return (
        path.read_text().strip()
        if path.exists()
        else ""
    )


def _fetch_voice_map() -> Dict[str, str]:
    key = _eleven_key()

    if not key:
        return {}

    req = urllib.request.Request(
        "https://api.elevenlabs.io/v1/voices",
        headers={
            "xi-api-key": key,
        },
    )

    with urllib.request.urlopen(
        req,
        timeout=20,
    ) as response:
        data = json.loads(
            response.read().decode("utf-8")
        )

    return {
        (voice.get("name") or "")
        .strip()
        .lower(): voice.get("voice_id")
        for voice in data.get("voices", [])
        if voice.get("voice_id")
    }


async def _voice_map() -> Dict[str, str]:
    now = time.monotonic()

    cached = _ELEVEN_VOICES["map"]

    if (
        cached is not None
        and now - _ELEVEN_VOICES["ts"] < 300
    ):
        return cached

    try:
        mapping = await asyncio.to_thread(
            _fetch_voice_map
        )

    except Exception as exc:
        LOGGER.warning(
            "ElevenLabs voice list failed: %s",
            exc,
        )
        return cached or {}

    if mapping:
        _ELEVEN_VOICES["map"] = mapping
        _ELEVEN_VOICES["ts"] = now

    return mapping or cached or {}


async def _voice_for(model_name: str) -> str:
    mapping = await _voice_map()

    alias = roster_alias(model_name)

    return (
        mapping.get(
            (alias or "").strip().lower()
        )
        or mapping.get(
            (model_name or "").strip().lower()
        )
        or _TTS_FALLBACK_VOICE
    )


def _eleven_tts(
    key: str,
    voice_id: str,
    text: str,
) -> bytes:
    body = json.dumps({
        "text": text,
        "model_id": _TTS_MODEL,
        "voice_settings": {
            "stability": 0.4,
            "similarity_boost": 0.8,
        },
    }).encode("utf-8")

    request = urllib.request.Request(
        (
            "https://api.elevenlabs.io/v1/"
            f"text-to-speech/{voice_id}"
        ),
        data=body,
        headers={
            "xi-api-key": key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
    )

    with urllib.request.urlopen(
        request,
        timeout=45,
    ) as response:
        return response.read()


@app.post("/tts")
async def tts(req: Request) -> Response:
    try:
        body = await req.json()

    except Exception:
        body = {}

    text = (
        body.get("text")
        or ""
    ).strip()

    if not text:
        return JSONResponse(
            {"error": "text required"},
            status_code=400,
        )

    text = text[:1200]

    key = _eleven_key()

    if not key:
        return JSONResponse(
            {
                "error":
                    "no ElevenLabs key "
                    "(keys/11key.txt)"
            },
            status_code=503,
        )

    voice = (
        body.get("voice_id")
        or await _voice_for(
            body.get("model")
            or ""
        )
    )

    ck = hashlib.md5(
        (
            voice
            + "\x00"
            + text
        ).encode("utf-8")
    ).hexdigest()

    audio = _TTS_CACHE.get(ck)

    if audio is None:
        model_name = (
            body.get("model")
            or "?"
        )

        usage = _TTS_USAGE.setdefault(
            model_name,
            {
                "chars": 0,
                "clips": 0,
            },
        )

        usage["chars"] += len(text)
        usage["clips"] += 1

        try:
            audio = await asyncio.to_thread(
                _eleven_tts,
                key,
                voice,
                text,
            )

        except urllib.error.HTTPError as exc:
            return JSONResponse(
                {
                    "error":
                        "elevenlabs "
                        f"{exc.code}: "
                        f"{exc.read().decode('utf-8', 'replace')[:200]}"
                },
                status_code=502,
            )

        except Exception as exc:
            return JSONResponse(
                {
                    "error":
                        f"tts failed: {exc}"
                },
                status_code=502,
            )

        _TTS_CACHE[ck] = audio
        _TTS_CACHE_ORDER.append(ck)

        if len(_TTS_CACHE_ORDER) > 400:
            old = _TTS_CACHE_ORDER.pop(0)
            _TTS_CACHE.pop(old, None)

    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={
            "Cache-Control":
                "public, max-age=86400"
        },
    )


# ==========================================================================
# Costs
# ==========================================================================

@app.get("/st/costs")
async def st_costs() -> JSONResponse:
    text_usage = avalon.usage_snapshot()

    identity_table = (
        model_registry.identity_table()
    )

    alias_to_name = {
        identity: entry.get(
            "display_name",
            identity,
        )
        for identity, entry
        in identity_table.items()
    }

    rows: Dict[
        str,
        Dict[str, Any],
    ] = {}

    def row(name: str) -> Dict[str, Any]:
        return rows.setdefault(
            name,
            {
                "model": name,
                "calls": 0,
                "in": 0,
                "out": 0,
                "textUSD": 0.0,
                "chars": 0,
                "clips": 0,
                "voiceUSD": 0.0,
                "totalUSD": 0.0,
                "role": "player",
            },
        )

    for alias, usage in text_usage.items():
        name = alias_to_name.get(
            alias,
            alias,
        )

        result = row(name)

        result["calls"] += int(
            usage.get("calls", 0)
        )

        result["in"] += int(
            usage.get("in", 0)
        )

        result["out"] += int(
            usage.get("out", 0)
        )

        result["textUSD"] += float(
            usage.get("cost", 0.0)
        )

        result["uncostedCalls"] = (
            result.get("uncostedCalls", 0)
            + max(
                0,
                int(
                    usage.get("calls", 0)
                )
                - int(
                    usage.get(
                        "costed_calls",
                        0,
                    )
                ),
            )
        )

        if alias == _DIRECTOR_ALIAS:
            result["role"] = "moderator"

    for name, usage in _TTS_USAGE.items():
        result = row(name)

        result["chars"] += int(
            usage.get("chars", 0)
        )

        result["clips"] += int(
            usage.get("clips", 0)
        )

        result["voiceUSD"] += (
            usage.get("chars", 0)
            / 1000.0
        ) * _TTS_USD_PER_1K_CHARS

    for result in rows.values():
        result["totalUSD"] = round(
            result["textUSD"]
            + result["voiceUSD"],
            6,
        )

        result["textUSD"] = round(
            result["textUSD"],
            6,
        )

        result["voiceUSD"] = round(
            result["voiceUSD"],
            6,
        )

    ordered = sorted(
        rows.values(),
        key=lambda value: (
            value["role"] == "moderator",
            -value["totalUSD"],
        ),
    )

    return JSONResponse({
        "rows": ordered,
        "totals": {
            "textUSD": round(
                sum(
                    row["textUSD"]
                    for row in ordered
                ),
                6,
            ),
            "voiceUSD": round(
                sum(
                    row["voiceUSD"]
                    for row in ordered
                ),
                6,
            ),
            "totalUSD": round(
                sum(
                    row["totalUSD"]
                    for row in ordered
                ),
                6,
            ),
            "calls": sum(
                row["calls"]
                for row in ordered
            ),
            "chars": sum(
                row["chars"]
                for row in ordered
            ),
        },
        "voiceRateUSDPer1K":
            _TTS_USD_PER_1K_CHARS,
    })


@app.post("/st/costs/reset")
async def st_costs_reset() -> JSONResponse:
    avalon.usage_reset()
    _TTS_USAGE.clear()

    return JSONResponse({
        "ok": True
    })


@app.get("/tts/voices")
async def tts_voices() -> JSONResponse:
    mapping = await _voice_map()

    identities = (
        model_registry.identity_names()
    )

    by_model = {
        name: (
            mapping.get(
                model_registry
                .identity_display_name(name)
                .strip()
                .lower()
            )
            or mapping.get(
                name.strip().lower()
            )
            or _TTS_FALLBACK_VOICE
        )
        for name in identities
    }

    matched = {
        name: bool(
            mapping.get(
                model_registry
                .identity_display_name(name)
                .strip()
                .lower()
            )
            or mapping.get(
                name.strip().lower()
            )
        )
        for name in identities
    }

    return JSONResponse({
        "haveKey": bool(
            _eleven_key()
        ),
        "libraryCount": len(mapping),
        "byModel": by_model,
        "matched": matched,
        "preset":
            model_registry.get_preset(),
        "identities": identities,
    })


def default_seats() -> List[str]:
    return model_registry.identity_names()


# ==========================================================================
# In-memory game + event bus
# ==========================================================================

STATE: Dict[str, Any] = {
    "running": False,
    "events": [],
    "clients": set(),
    "summary": None,
    "grimoire": None,
    "task": None,
    "game": None,
    "chats": {},
    "chat_pending": {},
    "disc": None,
    "ai_busy": False,
    "ai_cancel": False,
    "ai_task": None,
    "dawn_pending": set(),
}


# ==========================================================================
# Shared AI agents
# ==========================================================================

_AI_DAY = botc_agents.LLMDayAgent()
_AI_NIGHT = botc_agents.LLMNightAgent()


# ==========================================================================
# BotC construction / identity boundary
# ==========================================================================

# These are ONLY used while constructing BotcGame.
#
# BotcGame currently validates the supplied roster against its legacy model
# aliases. The engine constructor does not actually call the model, so it is
# safe to construct with these temporary aliases and then immediately replace
# them with the requested public identities.
#
# None of these temporary aliases ever reach LM Studio in local mode.
_ENGINE_CONSTRUCTION_ALIASES = [
    "Fable",
    "o3",
    "Kimi",
    "Opus",
    "Terra",
    "Grok",
    "Flash",
    "GLM",
    "Sonnet",
    "DeepSeek",
    "Spark",
    "Llama",
    "Sol",
    "Pro",
    "Haiku",
]


def _engine_seats(
    seats: List[str],
) -> List[str]:
    """
    Convert public identities into aliases accepted by the current
    BotcGame constructor.

    The conversion exists ONLY at construction time.
    """
    if not model_registry.uses_local_backend():
        return list(seats)

    if len(seats) > len(
        _ENGINE_CONSTRUCTION_ALIASES
    ):
        raise ValueError(
            "Too many seats for the engine "
            "construction roster. "
            f"Maximum supported here is "
            f"{len(_ENGINE_CONSTRUCTION_ALIASES)}."
        )

    return [
        _ENGINE_CONSTRUCTION_ALIASES[i]
        for i in range(len(seats))
    ]


def _normalize_aliases(
    game: "botc.BotcGame",
    original_seats: List[str],
) -> None:
    """
    Restore public identity names after BotcGame construction.

    Local:

        Atlas -> name=Atlas, model_alias=Atlas
        Cinder -> name=Cinder, model_alias=Cinder

    Default:

        provider display names remain compatible with the existing roster.
    """
    players = game.state.players

    if len(players) != len(
        original_seats
    ):
        raise RuntimeError(
            "Seat count mismatch while "
            "applying identities: "
            f"game={len(players)} "
            f"requested={len(original_seats)}"
        )

    active = set(
        model_registry.identity_names()
    )

    for player, identity in zip(
        players,
        original_seats,
    ):
        if identity not in active:
            raise RuntimeError(
                f"Unknown identity "
                f"{identity!r} for active preset "
                f"{model_registry.get_preset()!r}. "
                f"Available identities: "
                f"{', '.join(sorted(active))}"
            )

        player.name = identity
        player.model_alias = identity


def _create_botc_game(
    seats: List[str],
    *,
    force_characters=None,
    pick_bluffs=True,
    enforce_distribution=True,
) -> "botc.BotcGame":
    """
    The single construction boundary for BOTC games.

    1. Validate the public identity roster.
    2. Construct BotcGame using aliases it currently accepts.
    3. Immediately restore the requested identity names.
    """
    requested = list(seats)

    valid = set(
        model_registry.identity_names()
    )

    unknown = [
        name
        for name in requested
        if name not in valid
    ]

    if unknown:
        raise ValueError(
            "Unknown player identities: "
            + ", ".join(
                repr(x)
                for x in unknown
            )
            + ". Available identities: "
            + ", ".join(
                sorted(valid)
            )
        )

    engine_seats = _engine_seats(
        requested
    )

    game = botc.BotcGame(
        engine_seats,
        force_characters=force_characters,
        pick_bluffs=pick_bluffs,
        enforce_distribution=enforce_distribution,
    )

    _normalize_aliases(
        game,
        requested,
    )

    return game


# ==========================================================================
# Night action request
# ==========================================================================

def _night_action_request(
    game: "botc.BotcGame",
    seat: int,
):
    player = game.player(seat)
    char = player.believed_character

    action = (
        botc.behavior_of(char)
        .get("action")
    )

    living = game.living_ids()
    others = [
        seat_id
        for seat_id in living
        if seat_id != seat
    ]

    if action == "fortune_teller":
        return (
            "fortune_teller",
            living,
            2,
        )

    if action == "poison":
        return (
            "poison",
            living,
            1,
        )

    if action == "protect":
        return (
            "protect",
            others,
            1,
        )

    if action == "butler":
        return (
            "butler",
            others,
            1,
        )

    if action == "kill":
        return (
            "kill",
            others,
            1,
        )

    if (
        char == "ravenkeeper"
        and not player.alive
    ):
        return (
            "ravenkeeper",
            [
                seat_id
                for seat_id
                in range(
                    game.seat_count
                )
                if seat_id != seat
            ],
            1,
        )

    return None


# ==========================================================================
# Event helpers
# ==========================================================================

async def _safe_send(
    websocket: WebSocket,
    event: Dict[str, Any],
) -> None:
    try:
        await websocket.send_json(event)

    except Exception:
        STATE["clients"].discard(
            websocket
        )


def emit(
    kind: str,
    **payload: Any,
) -> None:
    event = {
        "seq": len(
            STATE["events"]
        ),
        "kind": kind,
        **payload,
    }

    STATE["events"].append(
        event
    )

    _persist()

    clients: Set[
        WebSocket
    ] = STATE["clients"]

    for websocket in list(
        clients
    ):
        try:
            asyncio.create_task(
                _safe_send(
                    websocket,
                    event,
                )
            )

        except RuntimeError:
            pass


def emit_transient(
    kind: str,
    **payload: Any,
) -> None:
    event = {
        "seq": -1,
        "kind": kind,
        **payload,
    }

    for websocket in list(
        STATE["clients"]
    ):
        try:
            asyncio.create_task(
                _safe_send(
                    websocket,
                    event,
                )
            )

        except RuntimeError:
            pass


# ==========================================================================
# Autosave
# ==========================================================================

_SAVE_PATH = (
    Path(__file__).resolve().parent
    / ".botc_autosave.json"
)


def _persist() -> None:
    game = STATE.get("game")

    if game is None:
        return

    try:
        blob = json.dumps({
            "version": 1,
            "events": STATE["events"],
            "game": game.to_snapshot(),
            "chats": STATE.get(
                "chats",
                {},
            ),
        })

        temp = _SAVE_PATH.with_suffix(
            ".tmp"
        )

        temp.write_text(
            blob,
            encoding="utf-8",
        )

        os.replace(
            temp,
            _SAVE_PATH,
        )

    except Exception:
        LOGGER.exception(
            "autosave failed"
        )


def _clear_persist() -> None:
    try:
        if _SAVE_PATH.exists():
            _SAVE_PATH.unlink()

    except Exception:
        LOGGER.exception(
            "clearing autosave failed"
        )


def _restore_from_disk() -> None:
    try:
        if not _SAVE_PATH.exists():
            return

        snapshot = json.loads(
            _SAVE_PATH.read_text(
                encoding="utf-8"
            )
        )

        game = (
            botc.BotcGame
            .from_snapshot(
                snapshot["game"]
            )
        )

        # Snapshot already contains the actual public identities.
        valid = set(
            model_registry.identity_names()
        )

        for player in game.state.players:
            if (
                player.name
                not in valid
            ):
                LOGGER.warning(
                    "Restored game contains "
                    "identity %r not present "
                    "in the active preset %r",
                    player.name,
                    model_registry.get_preset(),
                )

            player.model_alias = (
                player.name
                if player.name in valid
                else roster_alias(
                    player.name
                )
            )

        STATE["game"] = game

        STATE["events"] = list(
            snapshot.get(
                "events",
                [],
            )
        )

        STATE["chats"] = {
            int(key): value
            for key, value
            in (
                snapshot.get(
                    "chats",
                    {},
                )
                or {}
            ).items()
        }

        LOGGER.info(
            "restored autosaved game: "
            "%d events, %d seats",
            len(
                STATE["events"]
            ),
            len(
                game.state.players
            ),
        )

    except Exception:
        LOGGER.exception(
            "restoring autosave failed — "
            "starting fresh"
        )

        STATE["game"] = None
        STATE["events"] = []


# ==========================================================================
# Model call wrapper
# ==========================================================================

async def _ai_call(
    seat: int,
    coro,
    timeout: float = None,
):
    emit_transient(
        "thinking",
        seat=seat,
        active=True,
    )

    try:
        return await (
            asyncio.wait_for(
                coro,
                timeout=timeout,
            )
            if timeout
            else coro
        )

    finally:
        emit_transient(
            "thinking",
            seat=seat,
            active=False,
        )


_STREAM_N = [0]

_TALK_CALL_TIMEOUT = 90.0
_REFLECT_CALL_TIMEOUT = 240.0


async def _stream_text(
    seat: int,
    kind: str,
    alias: str,
    system: str,
    user: str,
    *,
    max_tokens: int = 450,
    temperature: float = 0.7,
    extra: dict = None,
    persist: bool = True,
) -> str:
    _STREAM_N[0] += 1

    stream_id = (
        f"s{_STREAM_N[0]}"
    )

    boundary = (
        emit
        if persist
        else emit_transient
    )

    boundary(
        "stream_start",
        id=stream_id,
        seat=seat,
        stream_kind=kind,
        **(extra or {}),
    )

    emit_transient(
        "thinking",
        seat=seat,
        active=True,
    )

    first = [False]

    def on_delta(chunk: str) -> None:
        if not first[0]:
            first[0] = True

            emit_transient(
                "thinking",
                seat=seat,
                active=False,
            )

        emit_transient(
            "stream_delta",
            id=stream_id,
            delta=chunk,
        )

    try:
        text = await asyncio.wait_for(
            avalon.stream_model_text(
                alias,
                system,
                user,
                on_delta,
                max_tokens=max_tokens,
                temperature=temperature,
            ),
            _TALK_CALL_TIMEOUT,
        )

    except Exception as exc:
        emit_transient(
            "thinking",
            seat=seat,
            active=False,
        )

        boundary(
            "stream_end",
            id=stream_id,
            seat=seat,
            stream_kind=kind,
            text="",
            error=str(exc),
        )

        raise

    emit_transient(
        "thinking",
        seat=seat,
        active=False,
    )

    text = (
        text or ""
    ).strip()

    boundary(
        "stream_end",
        id=stream_id,
        seat=seat,
        stream_kind=kind,
        text=text,
        **(extra or {}),
    )

    return text


# ==========================================================================
# Automated game
# ==========================================================================

async def _run_game(
    seats: List[str],
    use_llm: bool,
) -> None:
    try:
        game = _create_botc_game(
            seats
        )

        def life_state() -> list:
            return [
                {
                    "seat": player.player_id,
                    "alive": player.alive,
                    "is_ghost": player.is_ghost,
                    "ghost_vote":
                        player.ghost_vote_available,
                }
                for player
                in game.state.players
            ]

        def push_state() -> None:
            emit(
                "state",
                phase=game.state.current_phase,
                day=game.state.day_number,
                night=game.state.night_number,
                life=life_state(),
            )

        emit(
            "setup",
            summary=botc.public_summary(
                game
            ),
            grimoire=game.grimoire_view(),
            seats=[
                {
                    "seat":
                        player.player_id,
                    "name":
                        player.name,
                }
                for player
                in game.state.players
            ],
        )

        push_state()

        night_agent = (
            botc_agents.make_night_agent(
                use_llm
            )
        )

        day_agent = (
            botc_agents.make_day_agent(
                use_llm
            )
        )

        await botc.run_botc_game(
            game,
            night_agent,
            day_agent,
            on_info=lambda event:
                emit(
                    "night_info",
                    entry=event,
                ),
            on_system=lambda event: (
                emit(
                    "system",
                    event=event,
                ),
                push_state(),
            ),
            on_public=lambda event: (
                emit(
                    "public",
                    entry=event,
                ),
                push_state(),
            ),
            on_whisper=lambda thread:
                emit(
                    "whisper",
                    thread=thread,
                ),
        )

        STATE["summary"] = (
            botc.public_summary(
                game
            )
        )

        STATE["grimoire"] = (
            game.grimoire_view()
        )

        emit(
            "game_over",
            summary=STATE["summary"],
            grimoire=STATE["grimoire"],
        )

    except Exception as exc:
        LOGGER.exception(
            "BOTC game crashed"
        )

        emit(
            "error",
            message=str(exc),
        )

    finally:
        STATE["running"] = False


# ==========================================================================
# HTTP
# ==========================================================================

@app.post("/start")
async def start(
    req: Request,
) -> JSONResponse:
    if STATE["running"]:
        return JSONResponse(
            {
                "error":
                    "a game is already running"
            },
            status_code=409,
        )

    try:
        body = await req.json()

    except Exception:
        body = {}

    seats = (
        body.get("seats")
        or default_seats()
    )

    if (
        not isinstance(seats, list)
        or not (5 <= len(seats) <= 15)
    ):
        return JSONResponse(
            {
                "error":
                    "seats must be a list "
                    "of 5..15 identities"
            },
            status_code=400,
        )

    unknown = [
        seat
        for seat in seats
        if seat
        not in model_registry.identity_names()
    ]

    if unknown:
        return JSONResponse(
            {
                "error":
                    "unknown identities: "
                    + ", ".join(
                        repr(x)
                        for x in unknown
                    )
            },
            status_code=400,
        )

    use_llm = bool(
        body.get(
            "use_llm",
            True,
        )
    )

    STATE["events"] = []
    STATE["summary"] = None
    STATE["grimoire"] = None
    STATE["running"] = True

    STATE["task"] = asyncio.create_task(
        _run_game(
            list(seats),
            use_llm,
        )
    )

    return JSONResponse({
        "ok": True,
        "seats": seats,
        "use_llm": use_llm,
        "preset":
            model_registry.get_preset(),
    })


@app.get("/state")
async def state() -> JSONResponse:
    return JSONResponse({
        "running":
            STATE["running"],
        "events":
            STATE["events"],
        "summary":
            STATE["summary"],
        "grimoire":
            STATE["grimoire"],
    })


@app.get("/script")
async def script() -> JSONResponse:
    return JSONResponse({
        "script":
            botc.script_reference(),
        "first_night":
            botc.night_sheet(True),
        "other_night":
            botc.night_sheet(False),
    })


@app.get("/config")
async def config() -> JSONResponse:
    table = (
        model_registry.identity_table()
    )

    identities = []

    for alias, info in table.items():
        identities.append({
            "alias": alias,
            "name": info.get(
                "display_name",
                alias,
            ),
            "family": info.get(
                "family",
                "Unknown",
            ),
            "model": (
                model_registry
                .lm_studio_model(alias)
                if model_registry.uses_local_backend()
                else info.get(
                    "model",
                    "",
                )
            ),
            "personality": info.get(
                "personality",
                "",
            ),
        })

    return JSONResponse({
        "preset":
            model_registry.get_preset(),
        "backend":
            (
                "lmstudio"
                if model_registry.uses_local_backend()
                else "provider"
            ),
        "identities":
            identities,
        "local_model":
            (
                model_registry.get_local_model()
                if model_registry.uses_local_backend()
                else None
            ),
    })


# ==========================================================================
# Interactive Storyteller mode
# ==========================================================================

def _st_snapshot(
    game: "botc.BotcGame",
) -> Dict[str, Any]:
    state = game.state

    return {
        "grimoire":
            game.grimoire_view(),

        "players": [
            {
                "seat":
                    player.player_id,
                "name":
                    player.name,
                "alive":
                    player.alive,
                "is_ghost":
                    player.is_ghost,
                "ghost_vote":
                    player.ghost_vote_available,
                "alignment":
                    player.alignment,
                "beliefs":
                    player.beliefs,
            }
            for player
            in state.players
        ],

        "phase":
            state.current_phase,

        "day":
            state.day_number,

        "night":
            state.night_number,

        "in_play":
            game.characters_in_play(),

        "tokens":
            game.available_reminder_tokens(),

        "winner":
            state.winner,

        "win_reason":
            state.win_reason,
    }


def _emit_st(
    game: "botc.BotcGame",
) -> None:
    emit(
        "st_state",
        **_st_snapshot(game),
    )


def _emit_beliefs(
    game: "botc.BotcGame",
    seats: List[int],
) -> None:
    for seat in seats:
        emit(
            "beliefs",
            seat=seat,
            beliefs=game.player(seat).beliefs,
        )


async def _reflect_seats(
    game: "botc.BotcGame",
    seats: List[int],
    *,
    note: str = "",
    context: str = "",
    force: bool = False,
) -> None:
    always = (
        force
        or bool(context)
    )

    due = [
        seat
        for seat in seats
        if (
            always
            or botc_agents.reflect_due(
                game,
                seat,
            )
        )
    ]

    skipped = [
        seat
        for seat in seats
        if seat not in due
    ]

    if skipped:
        emit(
            "reflect_skip",
            count=len(skipped),
            names=[
                game.player(seat).name
                for seat in skipped
            ],
        )

    async def one(
        seat: int,
    ) -> None:
        try:
            beliefs = await _ai_call(
                seat,
                _AI_DAY.reflect(
                    game,
                    seat,
                    note=note,
                    context=context,
                ),
                _REFLECT_CALL_TIMEOUT,
            )

            emit(
                "beliefs",
                seat=seat,
                beliefs=beliefs,
            )

        except Exception as exc:
            LOGGER.exception(
                "reflect failed seat=%s",
                seat,
            )

            emit(
                "ai_error",
                where="reflect",
                seat=seat,
                message=(
                    f"{type(exc).__name__}: "
                    f"{exc}"
                ),
            )

    await asyncio.gather(
        *[
            one(seat)
            for seat in due
        ]
    )


@app.post("/st/new")
async def st_new(
    req: Request,
) -> JSONResponse:
    if STATE["running"]:
        return JSONResponse(
            {
                "error":
                    "an auto game is running"
            },
            status_code=409,
        )

    try:
        body = await req.json()

    except Exception:
        body = {}

    seats = (
        body.get("seats")
        or default_seats()
    )

    if (
        not isinstance(seats, list)
        or not (5 <= len(seats) <= 15)
    ):
        return JSONResponse(
            {
                "error":
                    "seats must be a list "
                    "of 5..15 identities"
            },
            status_code=400,
        )

    chars = body.get(
        "characters"
    )

    try:
        game = _create_botc_game(
            list(seats),
            force_characters=chars,
            pick_bluffs=False,
            enforce_distribution=False,
        )

    except botc.BotcSetupError as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    except Exception as exc:
        LOGGER.exception(
            "failed to create Storyteller game"
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=400,
        )

    STATE["game"] = game
    STATE["events"] = []
    STATE["chats"] = {}
    STATE["chat_pending"] = {}
    STATE["disc"] = None

    avalon.usage_reset()
    _TTS_USAGE.clear()

    STATE["dawn_pending"] = set()

    emit(
        "setup",
        summary=botc.public_summary(
            game
        ),
        grimoire=game.grimoire_view(),
        seats=[
            {
                "seat":
                    player.player_id,
                "name":
                    player.name,
            }
            for player
            in game.state.players
        ],
    )

    _emit_st(game)

    return JSONResponse({
        "ok": True,
    })


@app.post("/st/public")
async def st_public(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()

        text = str(
            body.get(
                "text",
                "",
            )
        ).strip()

    except Exception:
        text = ""

    if not text:
        return JSONResponse(
            {"error": "empty"},
            status_code=400,
        )

    entry = game.append_public(
        -1,
        text,
        "st",
    )

    emit(
        "public",
        entry=entry,
    )

    return JSONResponse({
        "ok": True,
    })


@app.post("/st/op")
async def st_op(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()

    except Exception:
        body = {}

    operation = body.get("op")

    try:
        if operation == "set_character":
            game.st_set_character(
                int(body["seat"]),
                body["cid"],
                believed=body.get(
                    "believed"
                ),
            )

        elif operation == "toggle_alive":
            seat = int(body["seat"])

            was_alive = (
                game.player(seat).alive
            )

            game.st_set_alive(
                seat,
                not was_alive,
            )

            if (
                was_alive
                and not game.player(seat).alive
                and "NIGHT"
                in game.state.current_phase
            ):
                STATE["dawn_pending"].add(
                    seat
                )

                asyncio.create_task(
                    _reflect_seats(
                        game,
                        [seat],
                        note=(
                            "were killed in the night"
                        ),
                        context=(
                            "You were just killed "
                            "in the night; you are "
                            "now a ghost."
                        ),
                        force=True,
                    )
                )

            elif (
                not was_alive
                and game.player(seat).alive
            ):
                STATE[
                    "dawn_pending"
                ].discard(seat)

        elif operation == "toggle_ghost":
            seat = int(
                body["seat"]
            )

            game.st_set_ghost_vote(
                seat,
                not game.player(
                    seat
                ).ghost_vote_available,
            )

        elif operation == "toggle_alignment":
            game.st_toggle_alignment(
                int(body["seat"])
            )

        elif operation == "add_reminder":
            seat = int(
                body["seat"]
            )

            token = str(
                body["token"]
            )

            character = str(
                body.get(
                    "character"
                )
                or ""
            )

            kind = str(
                body.get(
                    "kind"
                )
                or "reminder"
            )

            if (
                kind == "reminder"
                and character == "drunk"
            ):
                current = game.player(
                    seat
                )

                believed = (
                    current.believed_character
                    if current.character
                    == "drunk"
                    else current.character
                )

                game.st_set_character(
                    seat,
                    "drunk",
                    believed=believed,
                )

            game.st_add_reminder(
                seat,
                token,
                character,
                kind,
            )

        elif operation == "remove_reminder":
            game.st_remove_reminder(
                int(body["index"])
            )

        elif operation == "set_bluffs":
            game.st_set_bluffs(
                list(
                    body.get(
                        "bluffs"
                    )
                    or []
                )
            )

        elif operation == "set_red_herring":
            game.st_set_red_herring(
                body.get("seat")
            )

        elif operation == "toggle_phase":
            state = game.state

            for seat in list(
                STATE.get(
                    "chat_pending",
                    {},
                )
            ):
                _flush_chat_reflect(
                    seat
                )

            if "NIGHT" in (
                state.current_phase
            ):
                game.st_set_phase(
                    botc.PHASE_DAY_DISCUSSION,
                    day=(
                        state.day_number
                        + 1
                    ),
                )

                game.reset_for_new_day()

                dawn_seats = sorted(
                    seat
                    for seat
                    in STATE[
                        "dawn_pending"
                    ]
                    if not game.player(
                        seat
                    ).alive
                )

                STATE["dawn_pending"] = set()

                if (
                    dawn_seats
                    and not STATE.get(
                        "ai_busy"
                    )
                    and STATE.get(
                        "game"
                    ) is not None
                ):
                    STATE["ai_busy"] = True
                    STATE["ai_cancel"] = False

                    STATE["ai_task"] = (
                        asyncio.create_task(
                            _run_dawn_words(
                                game,
                                dawn_seats,
                            )
                        )
                    )

            else:
                day_ending = (
                    state.day_number
                )

                game.st_set_phase(
                    botc.PHASE_NIGHT,
                    night=(
                        state.night_number
                        + 1
                    ),
                )

                if (
                    not STATE.get(
                        "ai_busy"
                    )
                    and game.living_ids()
                ):
                    STATE["ai_busy"] = True
                    STATE["ai_cancel"] = False

                    STATE["ai_task"] = (
                        asyncio.create_task(
                            _run_day_consolidation(
                                game,
                                day_ending,
                            )
                        )
                    )

        elif operation == "declare_winner":
            game.declare_winner(
                body["team"],
                body.get(
                    "reason",
                    "storyteller",
                ),
            )

        else:
            return JSONResponse(
                {
                    "error":
                        f"unknown op "
                        f"'{operation}'"
                },
                status_code=400,
            )

    except Exception as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    _emit_st(game)

    return JSONResponse({
        "ok": True,
    })


# ==========================================================================
# ST chat
# ==========================================================================

@app.get("/st/chat")
async def st_chat_history(
    seat: int,
) -> JSONResponse:
    return JSONResponse({
        "history":
            STATE.get(
                "chats",
                {},
            ).get(
                seat,
                [],
            )
    })


@app.post("/st/chat")
async def st_chat(
    req: Request,
) -> JSONResponse:
    try:
        body = await req.json()

    except Exception:
        body = {}

    seat = int(
        body.get(
            "seat",
            -1,
        )
    )

    model = str(
        body.get(
            "model",
            "",
        )
    ).strip()

    message = str(
        body.get(
            "message",
            "",
        )
    ).strip()

    if (
        not model
        or not message
    ):
        return JSONResponse(
            {
                "error":
                    "seat identity and "
                    "message are required"
            },
            status_code=400,
        )

    alias = roster_alias(model)

    game = STATE.get("game")

    ctx = ""
    table = ""

    if (
        game is not None
        and 0 <= seat
        < len(game.state.players)
    ):
        player = game.player(seat)

        char = botc.CHARACTERS.get(
            player.believed_character
        )

        if char is not None:
            if player.alive:
                status = (
                    "you are still alive"
                )

            else:
                ghost = (
                    "still hold your one "
                    "ghost vote"
                    if player.ghost_vote_available
                    else
                    "have already spent "
                    "your ghost vote"
                )

                status = (
                    "you are DEAD — a ghost. "
                    "You still take part in "
                    f"the discussion and may "
                    f"nominate, but you {ghost}"
                )

            ctx = (
                f" You are seated at seat "
                f"{seat + 1}, and you believe "
                f"you are the {char.name} "
                f"({player.team}, "
                f"{player.alignment}); "
                f"{status}."
            )

        roster = ", ".join(
            (
                f"Seat {other.player_id + 1} "
                f"= {other.name}"
                + (
                    " (you)"
                    if other.player_id
                    == seat
                    else ""
                )
            )
            for other
            in game.state.players
        )

        table = (
            " The players at the table "
            f"this game are: {roster}."
        )

    personality = (
        model_registry.identity_personality(
            alias
        )
    )

    system = (
        f"You are {model} (identity '{alias}'), "
        "a large language model competing as "
        "one player in a live game of Blood on "
        "the Clocktower: Trouble Brewing — a "
        "hidden-role social-deduction game. "
        "You are an AI; every other seat is also "
        "an AI model, and a human Storyteller "
        "referees the game and is messaging you "
        "privately and out of band from the public "
        f"game.{ctx}{table} "
        f"{personality} "
        "Speak as your identity. Stay consistent "
        "with what your seat legitimately knows. "
        "Do not invent information you couldn't "
        "have. The Storyteller can already see "
        "the entire Grimoire — every role, "
        "alignment, and team — so keep replies "
        "short and do not narrate the entire "
        "hidden game state unless asked. "
        "When the Storyteller gives you information "
        "such as your character, a night result, "
        "or private knowledge, react naturally. "
        "Do not respond with a bare 'Understood'. "
        f"{botc_agents.PRONOUN_NOTE}"
    )

    hist = (
        STATE
        .setdefault("chats", {})
        .setdefault(seat, [])
    )

    convo = "".join(
        (
            f"Storyteller: {entry['text']}\n"
            if entry["role"] == "st"
            else
            f"{alias}: {entry['text']}\n"
        )
        for entry in hist
    )

    user = (
        convo
        + f"Storyteller: {message}\n\n"
        "Reply with just your message — "
        "no quotes, no JSON."
    )

    try:
        reply = await _stream_text(
            seat,
            "chat",
            alias,
            system,
            user,
            max_tokens=1800,
            temperature=0.7,
            persist=False,
        )

    except Exception as exc:
        LOGGER.exception(
            "ST chat call failed "
            "(alias=%s)",
            alias,
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=502,
        )

    hist.append({
        "role": "st",
        "text": message,
    })

    hist.append({
        "role": "llm",
        "text": reply,
    })

    STATE.setdefault(
        "chat_pending",
        {},
    ).setdefault(
        seat,
        [],
    ).append(
        (
            message,
            reply,
        )
    )

    return JSONResponse({
        "reply": reply,
        "alias": alias,
    })


def _flush_chat_reflect(
    seat: int,
) -> bool:
    pending = (
        STATE
        .get(
            "chat_pending",
            {},
        )
        .pop(
            seat,
            None,
        )
    )

    if not pending:
        return False

    game = STATE.get("game")

    if (
        game is None
        or not (
            0 <= seat
            < len(game.state.players)
        )
    ):
        return False

    convo = "\n".join(
        (
            f'Storyteller: "{message}"\n'
            f'You replied: "{reply}"'
        )
        for message, reply
        in pending
    )

    context = (
        "The Storyteller spoke with you privately "
        "just now:\n"
        f"{convo}\n\n"
        "Fold everything you learned or decided "
        "in that conversation into your memory."
    )

    asyncio.create_task(
        _reflect_seats(
            game,
            [seat],
            note=(
                "spoke privately with "
                "the Storyteller"
            ),
            context=context,
            force=True,
        )
    )

    return True


@app.post("/st/chat/close")
async def st_chat_close(
    req: Request,
) -> JSONResponse:
    try:
        body = await req.json()

    except Exception:
        body = {}

    try:
        seat = int(
            body.get(
                "seat",
                -1,
            )
        )

    except Exception:
        return JSONResponse(
            {
                "error":
                    "seat required"
            },
            status_code=400,
        )

    return JSONResponse({
        "ok": True,
        "reflected":
            _flush_chat_reflect(seat),
    })


# ==========================================================================
# AI day actions
# ==========================================================================

def _require_seat(
    body: Dict[str, Any],
    game: "botc.BotcGame",
    key: str = "seat",
) -> int:
    seat = int(
        body[key]
    )

    if not (
        0 <= seat
        < len(game.state.players)
    ):
        raise ValueError(
            f"seat {seat} out of range"
        )

    return seat


@app.post("/st/ai/speak")
async def st_ai_speak(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()
        seat = _require_seat(
            body,
            game,
        )

    except Exception as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    alias, system, user = (
        _AI_DAY.speak_prompt(
            game,
            seat,
        )
    )

    personality = (
        model_registry.identity_personality(
            alias
        )
    )

    if personality:
        system += (
            "\n\nIdentity personality:\n"
            + personality
        )

    context = str(
        body.get(
            "context"
        )
        or ""
    ).strip()

    if context:
        user = (
            f"{context} "
            "Speak in your own voice to the whole "
            "town — this is said aloud at the table. "
            "1-3 sentences, plain text — no quotes, "
            "no JSON."
        )

    try:
        text = await _stream_text(
            seat,
            "speak",
            alias,
            system,
            user,
            max_tokens=1800,
            temperature=0.6,
        )

    except Exception as exc:
        LOGGER.exception(
            "AI speak failed "
            "(seat=%s)",
            seat,
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=502,
        )

    if text:
        game.append_public(
            seat,
            text,
            "speak",
        )

    return JSONResponse({
        "ok": True,
        "seat": seat,
        "name":
            game.player(seat).name,
        "text": text,
    })


@app.post("/st/ai/nominate")
async def st_ai_nominate(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()
        seat = _require_seat(
            body,
            game,
        )

    except Exception as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    if not game.player(seat).alive:
        return JSONResponse(
            {
                "error":
                    "a dead player "
                    "cannot nominate"
            },
            status_code=400,
        )

    alias, system, user = (
        _AI_DAY.nominate_prompt(
            game,
            seat,
        )
    )

    personality = (
        model_registry.identity_personality(
            alias
        )
    )

    if personality:
        system += (
            "\n\nIdentity personality:\n"
            + personality
        )

    try:
        text = await _stream_text(
            seat,
            "speak",
            alias,
            system,
            user,
            max_tokens=1800,
            temperature=0.6,
        )

    except Exception as exc:
        LOGGER.exception(
            "AI nominate failed "
            "(seat=%s)",
            seat,
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=502,
        )

    if text:
        game.append_public(
            seat,
            text,
            "speak",
        )

    return JSONResponse({
        "ok": True,
        "seat": seat,
        "text": text,
    })


@app.post("/st/ai/vote")
async def st_ai_vote(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()

        nominee = _require_seat(
            body,
            game,
            "nominee",
        )

    except Exception as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    try:
        raw = await botc._collect_votes(
            game,
            _AI_DAY,
            nominee,
            on_turn=lambda seat, active:
                emit_transient(
                    "thinking",
                    seat=seat,
                    active=active,
                ),
        )

    except Exception as exc:
        LOGGER.exception(
            "AI vote failed "
            "(nominee=%s)",
            nominee,
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=502,
        )

    yes = sorted(
        seat
        for seat, vote
        in raw.items()
        if vote
    )

    return JSONResponse({
        "ok": True,
        "nominee": nominee,
        "yes": yes,
        "order":
            game.voting_order(
                nominee
            ),
    })


@app.post("/st/ai/night")
async def st_ai_night(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()

        seat = _require_seat(
            body,
            game,
        )

    except Exception as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    spec = _night_action_request(
        game,
        seat,
    )

    if spec is None:
        return JSONResponse({
            "ok": True,
            "seat": seat,
            "no_action": True,
            "character":
                game.player(
                    seat
                ).believed_character,
        })

    action, legal, count = spec

    alias, system, user = (
        _AI_NIGHT.night_prompt(
            game,
            seat,
            action,
            legal,
        )
    )

    personality = (
        model_registry.identity_personality(
            alias
        )
    )

    if personality:
        system += (
            "\n\nIdentity personality:\n"
            + personality
        )

    try:
        text = await _stream_text(
            seat,
            "night",
            alias,
            system,
            user,
            max_tokens=1400,
            temperature=0.6,
            extra={
                "role":
                    game.player(
                        seat
                    ).believed_character
            },
        )

    except Exception as exc:
        LOGGER.exception(
            "AI night action failed "
            "(seat=%s action=%s)",
            seat,
            action,
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=502,
        )

    if text:
        asyncio.create_task(
            _reflect_seats(
                game,
                [seat],
                note=(
                    "was woken to use "
                    "your ability at night"
                ),
                context=(
                    "You were woken this night "
                    "and told the Storyteller: "
                    f'"{text}". '
                    "Fold it into your memory."
                ),
                force=True,
            )
        )

    return JSONResponse({
        "ok": True,
        "seat": seat,
        "action": action,
        "text": text,
    })


# ==========================================================================
# Postgame
# ==========================================================================

@app.post("/st/ai/postgame")
async def st_ai_postgame(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    try:
        body = await req.json()

        seat = _require_seat(
            body,
            game,
        )

    except Exception as exc:
        return JSONResponse(
            {
                "error":
                    str(exc)
            },
            status_code=400,
        )

    player = game.player(seat)

    def role_name(
        character_id: str,
    ) -> str:
        character = (
            botc.CHARACTERS.get(
                character_id
            )
        )

        return (
            character.name
            if character
            else character_id or "?"
        )

    roster = "\n".join(
        (
            f"Seat {other.player_id + 1} "
            f"{other.name}: "
            f"{role_name(other.character)} "
            f"({other.team}, "
            f"{other.alignment}), "
            f"{'alive' if other.alive else 'dead'}"
        )
        for other
        in game.state.players
    )

    self_note = (
        f"You were actually the "
        f"{role_name(player.character)} "
        f"({player.team}, "
        f"{player.alignment})."
    )

    if (
        player.character
        != player.believed_character
    ):
        self_note += (
            " The whole game you believed "
            "you were the "
            f"{role_name(player.believed_character)} "
            "— but you were really the Drunk; "
            "your information was false."
        )

    demon = game.demon_seat()

    demon_name = (
        game.player(demon).name
        if demon is not None
        else "unknown"
    )

    demon_alive = (
        demon is not None
        and game.player(demon).alive
    )

    outcome = (
        "the Demon is dead — GOOD won"
        if not demon_alive
        else
        "only two players remained — EVIL won"
        if len(game.living_ids()) <= 2
        else
        "the Storyteller called the game"
    )

    transcript = "\n".join(
        f"{entry['speaker_name']}: "
        f"{entry['text']}"
        for entry
        in game.state.public_log[-60:]
    ) or (
        "(no public discussion was recorded)"
    )

    personality = (
        model_registry.identity_personality(
            player.model_alias
        )
    )

    system = (
        f"You are {player.name}, "
        "a large language model that just "
        "finished playing one seat in a game "
        "of Blood on the Clocktower: Trouble "
        "Brewing against the other models at "
        "the table. The game is OVER and the "
        "full hidden truth is now revealed to "
        "you. Speak as your identity and know "
        "that you are an AI. "
        f"{personality} "
        f"{botc_agents.PRONOUN_NOTE}"
    )

    user = (
        "THE FULL TRUTH, now revealed:\n"
        f"{roster}\n\n"
        f"{self_note}\n"
        f"The Demon was {demon_name}.\n"
        f"Outcome: {outcome}.\n\n"
        "The public discussion:\n"
        f"{transcript}\n\n"
        "Post-game banter time — TRASH TALK. "
        "Call out, by name, who got played, "
        "who swallowed a bluff whole, whose "
        "big read was embarrassing, and who "
        "carried. Gloat if you won; go down "
        "swinging if you lost. Make it specific "
        "to what actually happened this game. "
        "Keep it playful, not sulky. "
        "2-4 sentences. Reply with just your "
        "comment — no quotes, no JSON."
    )

    try:
        text = await _stream_text(
            seat,
            "postgame",
            player.model_alias,
            system,
            user,
            max_tokens=2000,
            temperature=0.8,
            extra={
                "name":
                    player.name,
                "role":
                    role_name(
                        player.character
                    ),
            },
        )

    except Exception as exc:
        LOGGER.exception(
            "post-game comment failed "
            "(seat=%s)",
            seat,
        )

        return JSONResponse(
            {
                "error":
                    f"{type(exc).__name__}: "
                    f"{exc}"
            },
            status_code=502,
        )

    return JSONResponse({
        "ok": True,
        "seat": seat,
        "text": text,
    })


@app.get("/st/beliefs")
async def st_beliefs(
    seat: int,
) -> JSONResponse:
    game = STATE.get("game")

    if (
        game is None
        or not (
            0 <= seat
            < len(game.state.players)
        )
    ):
        return JSONResponse({
            "beliefs": None
        })

    return JSONResponse({
        "seat": seat,
        "beliefs":
            game.player(
                seat
            ).beliefs,
    })


# ==========================================================================
# Day-phase private talks
# ==========================================================================

MAX_TALK_MSGS = 6

_TALK_CALL_TIMEOUT = 90.0
_REFLECT_CALL_TIMEOUT = 240.0


def _cancelled() -> bool:
    return bool(
        STATE.get(
            "ai_cancel"
        )
    )


def _max_weight_matching(
    edges: List[List[int]],
) -> List[tuple]:
    best = {
        "score": (-1, -1),
        "m": [],
    }

    def rec(
        index: int,
        used: set,
        weight: int,
        chosen: List[tuple],
    ) -> None:
        score = (
            weight,
            len(chosen),
        )

        if score > best["score"]:
            best["score"] = score
            best["m"] = list(
                chosen
            )

        for j in range(
            index,
            len(edges),
        ):
            edge_weight, a, b = (
                edges[j]
            )

            if (
                a in used
                or b in used
            ):
                continue

            used.add(a)
            used.add(b)

            chosen.append(
                (a, b)
            )

            rec(
                j + 1,
                used,
                weight + edge_weight,
                chosen,
            )

            chosen.pop()

            used.discard(a)
            used.discard(b)

    rec(
        0,
        set(),
        0,
        [],
    )

    return best["m"]


def _optimal_pairs(
    picks: Dict[int, Any],
) -> List[tuple]:
    directed: Dict[
        tuple,
        int,
    ] = {}

    for a, target in picks.items():
        if (
            not isinstance(
                target,
                int,
            )
            or target == a
            or target not in picks
        ):
            continue

        key = (
            min(a, target),
            max(a, target),
        )

        directed[key] = (
            directed.get(
                key,
                0,
            )
            + 1
        )

    edges = sorted(
        (
            [
                3 if count == 2 else 1,
                a,
                b,
            ]
            for (
                a,
                b,
            ), count
            in directed.items()
        ),
        key=lambda edge: (
            -edge[0],
            edge[1],
            edge[2],
        ),
    )

    pairs = _max_weight_matching(
        edges
    )

    ordered = []

    for a, b in pairs:
        if (
            picks.get(a) == b
            and picks.get(b) != a
        ):
            ordered.append(
                (a, b)
            )

        elif (
            picks.get(b) == a
            and picks.get(a) != b
        ):
            ordered.append(
                (b, a)
            )

        else:
            ordered.append(
                (a, b)
                if a < b
                else (b, a)
            )

    return ordered


async def _collect_picks(
    game: "botc.BotcGame",
) -> Dict[int, Any]:
    living = game.living_ids()

    async def one(
        seat: int,
    ):
        if _cancelled():
            return (
                seat,
                None,
            )

        try:
            result = await _ai_call(
                seat,
                _AI_DAY.act(
                    game,
                    seat,
                    {
                        "kind":
                            "private_pick"
                    },
                ),
                _TALK_CALL_TIMEOUT,
            )

            return (
                seat,
                result.get(
                    "target"
                ),
            )

        except Exception as exc:
            LOGGER.exception(
                "private_pick failed "
                "seat=%s",
                seat,
            )

            emit(
                "ai_error",
                where="private_pick",
                seat=seat,
                message=(
                    f"{type(exc).__name__}: "
                    f"{exc}"
                ),
            )

            return (
                seat,
                None,
            )

    results = await asyncio.gather(
        *[
            one(seat)
            for seat in living
        ]
    )

    return {
        seat: target
        for seat, target
        in results
    }


async def _run_conversation(
    game: "botc.BotcGame",
    opener: int,
    other: int,
    day: int,
    turn: int,
) -> None:
    order = [
        opener,
        other,
    ]

    thread = (
        f"d{day}t{turn}-"
        f"{opener}-{other}"
    )

    transcript: List[
        tuple
    ] = []

    for index in range(
        MAX_TALK_MSGS
    ):
        if _cancelled():
            break

        speaker = order[
            index % 2
        ]

        partner = order[
            (index + 1) % 2
        ]

        emit_transient(
            "talk_live",
            phase="start",
            thread=thread,
            day=day,
            turn=turn,
            speaker=speaker,
            speaker_name=
                game.player(
                    speaker
                ).name,
            partner=partner,
        )

        def on_delta(
            chunk: str,
            _thread=thread,
            _speaker=speaker,
        ) -> None:
            emit_transient(
                "talk_live",
                phase="delta",
                thread=_thread,
                speaker=_speaker,
                delta=chunk,
            )

        try:
            result = await _ai_call(
                speaker,
                _AI_DAY.act(
                    game,
                    speaker,
                    {
                        "kind":
                            "private_talk",
                        "partner":
                            partner,
                        "on_delta":
                            on_delta,
                        "transcript": [
                            {
                                "who":
                                    game.player(
                                        seat
                                    ).name,
                                "text":
                                    text,
                            }
                            for seat, text
                            in transcript
                        ],
                    },
                ),
                _TALK_CALL_TIMEOUT,
            )

        except Exception as exc:
            LOGGER.exception(
                "private_talk failed "
                "seat=%s",
                speaker,
            )

            emit(
                "ai_error",
                where="private_talk",
                seat=speaker,
                message=(
                    f"{type(exc).__name__}: "
                    f"{exc}"
                ),
            )

            emit_transient(
                "talk_live",
                phase="end",
                thread=thread,
            )

            break

        emit_transient(
            "talk_live",
            phase="end",
            thread=thread,
        )

        text = str(
            (
                result or {}
            ).get(
                "text",
                "",
            )
        ).strip()

        disengage = bool(
            (
                result or {}
            ).get(
                "disengage"
            )
        )

        if not text:
            break

        transcript.append(
            (
                speaker,
                text,
            )
        )

        emit(
            "talk",
            thread=thread,
            day=day,
            turn=turn,
            speaker=speaker,
            speaker_name=
                game.player(
                    speaker
                ).name,
            partner=partner,
            partner_name=
                game.player(
                    partner
                ).name,
            text=text,
            disengage=disengage,
        )

        if disengage:
            break

    game.state.whisper_log.append({
        "participants":
            [
                opener,
                other,
            ],
        "day": day,
        "turn": turn,
        "kind":
            "private_talk",
        "messages": [
            {
                "speaker_id":
                    seat,
                "speaker_name":
                    game.player(
                        seat
                    ).name,
                "text":
                    text,
            }
            for seat, text
            in transcript
        ],
    })


async def _run_private_turn(
    game: "botc.BotcGame",
    day: int,
    turn: int,
) -> None:
    picks = await _collect_picks(
        game
    )

    if _cancelled():
        return

    pairs = _optimal_pairs(
        picks
    )

    paired = {
        seat
        for pair in pairs
        for seat in pair
    }

    unpaired = [
        seat
        for seat in picks
        if seat not in paired
    ]

    emit(
        "pairing",
        day=day,
        turn=turn,
        pairs=[
            [
                a,
                b,
            ]
            for a, b
            in pairs
        ],
        unpaired=unpaired,
        picks={
            str(seat): target
            for seat, target
            in picks.items()
        },
    )

    await asyncio.gather(
        *[
            _run_conversation(
                game,
                a,
                b,
                day,
                turn,
            )
            for a, b
            in pairs
        ]
    )


async def _run_private_phase(
    game: "botc.BotcGame",
    turns: int,
    start_turn: int = 1,
) -> None:
    day = game.state.day_number

    emit(
        "phase_start",
        phase="private_talks",
        day=day,
        turns=turns,
    )

    try:
        for turn in range(
            start_turn,
            start_turn + turns,
        ):
            if _cancelled():
                break

            await _run_private_turn(
                game,
                day,
                turn,
            )

        if not _cancelled():
            participants = sorted(
                {
                    seat
                    for whisper in
                    game.state.whisper_log
                    if whisper.get(
                        "day"
                    ) == day
                    for seat in
                    whisper.get(
                        "participants",
                        [],
                    )
                    if game.player(
                        seat
                    ).alive
                }
            )

            if participants:
                emit(
                    "phase_note",
                    text=(
                        "Consolidating memory "
                        "after private talks…"
                    ),
                )

                await _reflect_seats(
                    game,
                    participants,
                    note=(
                        "finished the "
                        "private-talks phase"
                    ),
                )

    except Exception as exc:
        LOGGER.exception(
            "private talks phase crashed"
        )

        emit(
            "error",
            message=(
                f"private talks: "
                f"{exc}"
            ),
        )

    finally:
        emit(
            "phase_done",
            phase="private_talks",
            day=day,
            cancelled=_cancelled(),
        )

        STATE["ai_busy"] = False


async def _run_day_consolidation(
    game: "botc.BotcGame",
    day: int,
) -> None:
    emit(
        "phase_start",
        phase="day_memory",
        day=day,
    )

    try:
        emit(
            "phase_note",
            text=(
                "Consolidating memory "
                "at the end of the day…"
            ),
        )

        await _reflect_seats(
            game,
            game.living_ids(),
            note=(
                "reached the end of the day — "
                "its public discussion and "
                "nominations"
            ),
        )

    except Exception as exc:
        LOGGER.exception(
            "day consolidation crashed"
        )

        emit(
            "error",
            message=(
                f"day memory: "
                f"{exc}"
            ),
        )

    finally:
        emit(
            "phase_done",
            phase="day_memory",
            day=day,
            cancelled=_cancelled(),
        )

        STATE["ai_busy"] = False


# ==========================================================================
# Discussion director
# ==========================================================================

def _director_alias() -> str:
    """
    The moderator is NOT a separate cloud identity in local mode.

    In local mode it uses the first local identity's routing configuration
    while remaining a non-seat internal role.
    """
    if model_registry.uses_local_backend():
        identities = (
            model_registry.identity_names()
        )

        if not identities:
            raise RuntimeError(
                "No local identities configured "
                "for discussion moderator."
            )

        return identities[0]

    return "Llama"


_DIRECTOR_SCHEMA = {
    "type": "object",
    "properties": {
        "next_seat": {
            "type": [
                "integer",
                "null",
            ],
            "description":
                "1-based seat number of the "
                "living player to speak next, "
                "or null to end the discussion",
        },
        "reason": {
            "type": "string",
        },
    },
    "required": [
        "next_seat"
    ],
    "additionalProperties": False,
}


async def _director_pick(
    game: "botc.BotcGame",
    living: List[int],
    spoken: Dict[int, int],
    last_idx: Dict[int, Any],
    turn_no: int,
    hard_cap: int,
):
    def status(
        seat: int,
    ) -> str:
        count = spoken.get(
            seat,
            0,
        )

        if count == 0:
            return (
                "has NOT spoken yet "
                "this discussion — OVERDUE"
            )

        last = last_idx.get(
            seat
        )

        gap = (
            turn_no - last
            if last is not None
            else turn_no
        )

        return (
            f"spoken {count}x, "
            f"last spoke {gap} turn"
            f"{'' if gap == 1 else 's'} ago"
        )

    roster = "\n".join(
        (
            f"Seat {seat + 1} "
            f"{game.player(seat).name} — "
            f"{status(seat)}"
        )
        for seat
        in sorted(living)
    )

    tail = (
        game.state.public_log[-24:]
    )

    transcript = "\n".join(
        (
            f"{entry.get('speaker_name', '?')}: "
            f"{entry.get('text', '')}"
        )
        for entry in tail
    ) or (
        "(nothing said yet — "
        "pick who opens the discussion)"
    )

    def overdue_key(
        seat: int,
    ):
        last = last_idx.get(
            seat
        )

        gap = (
            turn_no + 1
            if last is None
            else turn_no - last
        )

        return (
            0
            if spoken.get(
                seat,
                0,
            ) == 0
            else 1,
            -gap,
            seat,
        )

    fallback = sorted(
        living,
        key=overdue_key,
    )[0]

    def role(
        character_id: str,
    ) -> str:
        character = (
            botc.CHARACTERS.get(
                character_id
            )
        )

        return (
            character.name
            if character
            else character_id or "?"
        )

    grim = "\n".join(
        (
            f"Seat {player.player_id + 1} "
            f"{player.name}: "
            f"{role(player.character)} "
            f"({player.team}, "
            f"{player.alignment})"
            + (
                f" [believes it is the "
                f"{role(player.believed_character)}]"
                if (
                    player.character
                    != player.believed_character
                )
                else ""
            )
            + (
                " — ALIVE"
                if player.alive
                else " — DEAD"
            )
        )
        for player
        in game.state.players
    )

    grimoire = game.state.grimoire

    deaths = ", ".join(
        (
            f"{death['name']} "
            f"({death.get('cause', '?')})"
        )
        for death
        in game.state.deaths_history
    ) or "none yet"

    executions = ", ".join(
        (
            f"{execution['name']} "
            f"d{execution.get('day_number', '?')}"
        )
        for execution
        in game.state.executions_history
    ) or "none yet"

    nominations = ", ".join(
        (
            f"{game.player(item['nominator']).name}"
            "→"
            f"{game.player(item['nominee']).name}"
        )
        for item
        in game.state.nominations_today
        if (
            isinstance(item, dict)
            and "nominator" in item
            and "nominee" in item
        )
    ) or "none today"

    truth = (
        "THE GRIMOIRE (ground truth — yours alone):\n"
        f"{grim}\n"
        f"Demon seat: "
        f"{(grimoire.demon_seat + 1) if grimoire.demon_seat is not None else '?'}; "
        f"minion seats: "
        f"{[seat + 1 for seat in grimoire.minion_seats] or 'none'}; "
        f"demon bluffs: "
        f"{grimoire.demon_bluffs or 'not set'}.\n"
        f"Deaths so far: {deaths}. "
        f"Executions: {executions}. "
        f"Nominations today: {nominations}.\n"
        f"Day {game.state.day_number}, "
        f"night {game.state.night_number}."
    )

    director_alias = (
        _director_alias()
    )

    personality = (
        model_registry.identity_personality(
            director_alias
        )
    )

    system = (
        "You are the MODERATOR (chair) of the "
        "public day-phase discussion in a game "
        "of Blood on the Clocktower: Trouble "
        "Brewing. Like the Storyteller you can "
        "see the ENTIRE GRIMOIRE — every player's "
        "true character, team and alignment, "
        "the Demon, the Minions and the bluffs.\n"
        "You never speak to the table and never "
        "reveal anything. Your ONLY output is "
        "which LIVING player speaks next, or null "
        "to end. Because nothing you know can "
        "leak, use it to run a compelling and "
        "fair conversation.\n"
        "Give the floor to whoever has the most "
        "reason to speak right now: a player just "
        "named, accused or challenged, a player "
        "whose claim is in question, or a player "
        "holding useful information. Do NOT go "
        "around in seat order.\n"
        "Use the truth for PACING, not to help "
        "either side win. Let evil have its chance "
        "to answer an accusation, and let good "
        "press a real lead.\n"
        "Any player marked OVERDUE must be pulled "
        "in before the discussion closes.\n"
        "End only once accusations have been "
        "answered, arguments are repeating, and "
        "overdue players have had their chance."
    )

    if personality:
        system += (
            "\n\nModerator persona:\n"
            + personality
        )

    user = (
        f"{truth}\n\n"
        "Living players and how overdue each is "
        f"to speak:\n{roster}\n\n"
        "Recent discussion "
        "(oldest first, newest last):\n"
        f"{transcript}\n\n"
        f"This is turn {turn_no + 1} "
        f"of at most {hard_cap}. "
        "Choose the LIVING seat number to "
        'speak next, or null to end. '
        'Return JSON: {"next_seat": '
        '<seat number or null>, '
        '"reason": "<short>"}'
    )

    result = await avalon.call_model_json(
        director_alias,
        system,
        user,
        json_schema=_DIRECTOR_SCHEMA,
        max_tokens=900,
        temperature=0.4,
    )

    value = result.get(
        "next_seat",
        None,
    )

    if value is None:
        return None

    try:
        seat0 = int(value) - 1

    except Exception:
        return fallback

    return (
        seat0
        if seat0 in living
        else fallback
    )


# ==========================================================================
# Dawn
# ==========================================================================

async def _run_dawn_words(
    game: "botc.BotcGame",
    seats: List[int],
) -> None:
    emit(
        "phase_start",
        phase="dawn",
        count=len(seats),
    )

    try:
        for seat in seats:
            if _cancelled():
                break

            if not (
                0 <= seat
                < len(game.state.players)
            ):
                continue

            try:
                alias, system, _ = (
                    _AI_DAY.speak_prompt(
                        game,
                        seat,
                    )
                )

                personality = (
                    model_registry
                    .identity_personality(
                        alias
                    )
                )

                if personality:
                    system += (
                        "\n\nIdentity personality:\n"
                        + personality
                    )

                user = (
                    "You were killed in the night "
                    "and found dead at dawn. The town "
                    "has gathered and you have the floor "
                    "for your final words. As a ghost "
                    "you can no longer be executed, but "
                    "your voice still counts. Accuse who "
                    "you think killed you, reveal your "
                    "role and information, defend an "
                    "ally, or sow doubt — whatever best "
                    "serves your side now. Talk like "
                    "yourself at a real table, not like "
                    "an assistant writing a summary. "
                    "1-3 sentences, plain text — "
                    "no quotes, no JSON."
                )

                text = await _stream_text(
                    seat,
                    "speak",
                    alias,
                    system,
                    user,
                    max_tokens=1800,
                    temperature=0.7,
                )

            except Exception as exc:
                LOGGER.exception(
                    "dawn words failed "
                    "seat=%s",
                    seat,
                )

                emit(
                    "ai_error",
                    where="dawn",
                    seat=seat,
                    message=(
                        f"{type(exc).__name__}: "
                        f"{exc}"
                    ),
                )

                continue

            if text:
                game.append_public(
                    seat,
                    text,
                    "speak",
                )

    except Exception as exc:
        LOGGER.exception(
            "dawn phase crashed"
        )

        emit(
            "error",
            message=f"dawn: {exc}",
        )

    finally:
        emit(
            "phase_done",
            phase="dawn",
            cancelled=_cancelled(),
        )

        STATE["ai_busy"] = False


# ==========================================================================
# Discussion lifecycle
# ==========================================================================

def _disc_fresh(
    game: "botc.BotcGame",
) -> Dict[str, Any]:
    living = game.living_ids()

    return {
        "spoken": {
            seat: 0
            for seat in living
        },
        "last_idx": {
            seat: None
            for seat in living
        },
        "hard_cap":
            max(
                8,
                3 * max(
                    1,
                    len(living),
                ),
            ),
        "turn": 0,
    }


def _start_phase(
    coro,
) -> JSONResponse:
    if STATE.get("ai_busy"):
        return JSONResponse(
            {
                "error":
                    "an AI phase "
                    "is already running"
            },
            status_code=409,
        )

    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    STATE["ai_busy"] = True
    STATE["ai_cancel"] = False

    STATE["ai_task"] = (
        asyncio.create_task(coro)
    )

    return JSONResponse({
        "ok": True
    })


@app.post("/st/ai/private_talks")
async def st_ai_private_talks(
    req: Request,
) -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    day = game.state.day_number

    previous = max(
        [
            int(
                whisper.get(
                    "turn"
                )
                or 0
            )
            for whisper
            in game.state.whisper_log
            if whisper.get("day")
            == day
        ]
        or [0]
    )

    return _start_phase(
        _run_private_phase(
            game,
            1,
            start_turn=previous + 1,
        )
    )


@app.post("/st/ai/discussion")
async def st_ai_discussion_legacy() -> JSONResponse:
    return JSONResponse(
        {
            "error":
                "replaced by "
                "/st/ai/discussion/start "
                "+ /next"
        },
        status_code=410,
    )


@app.post("/st/ai/discussion/start")
async def st_ai_discussion_start() -> JSONResponse:
    game = STATE.get("game")

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    if STATE.get("ai_busy"):
        return JSONResponse(
            {
                "error":
                    "an AI phase "
                    "is already running"
            },
            status_code=409,
        )

    discussion = _disc_fresh(
        game
    )

    STATE["disc"] = discussion

    emit(
        "phase_start",
        phase="discussion",
    )

    return JSONResponse({
        "ok": True,
        "cap":
            discussion["hard_cap"],
    })


@app.post("/st/ai/discussion/next")
async def st_ai_discussion_next(
    req: Request,
) -> JSONResponse:
    try:
        body = await req.json()

    except Exception:
        body = {}

    game = STATE.get("game")
    discussion = STATE.get(
        "disc"
    )

    if game is None:
        return JSONResponse(
            {
                "error":
                    "no editable game — "
                    "call /st/new first"
            },
            status_code=400,
        )

    if not discussion:
        return JSONResponse(
            {
                "error":
                    "no discussion open — "
                    "call "
                    "/st/ai/discussion/start"
            },
            status_code=409,
        )

    living = game.living_ids()

    if not living:
        return JSONResponse({
            "ok": True,
            "done": True,
            "reason":
                "no living players",
        })

    if (
        discussion["turn"]
        >= discussion["hard_cap"]
    ):
        emit(
            "phase_note",
            text=(
                "discussion reached "
                "its turn cap"
            ),
        )

        return JSONResponse({
            "ok": True,
            "done": True,
            "reason":
                "turn cap",
        })

    for seat in living:
        discussion[
            "spoken"
        ].setdefault(
            seat,
            0,
        )

        discussion[
            "last_idx"
        ].setdefault(
            seat,
            None,
        )

    seat = None

    try:
        override = body.get(
            "seat"
        )

        if (
            override is not None
            and int(override)
            in living
        ):
            seat = int(
                override
            )

    except Exception:
        seat = None

    if seat is None:
        try:
            seat = await asyncio.wait_for(
                _director_pick(
                    game,
                    living,
                    discussion["spoken"],
                    discussion["last_idx"],
                    discussion["turn"],
                    discussion["hard_cap"],
                ),
                _TALK_CALL_TIMEOUT,
            )

        except Exception as exc:
            LOGGER.exception(
                "discussion director failed"
            )

            emit(
                "ai_error",
                where=(
                    "discussion moderator"
                ),
                seat=-1,
                message=(
                    f"{type(exc).__name__}: "
                    f"{exc}"
                ),
            )

            return JSONResponse({
                "ok": True,
                "done": True,
                "reason":
                    "moderator failed",
            })

    if seat is None:
        unspoken = sorted(
            (
                current
                for current in living
                if discussion[
                    "spoken"
                ].get(
                    current,
                    0,
                ) == 0
            ),
            key=lambda current: (
                discussion[
                    "last_idx"
                ].get(
                    current
                ) is not None,
                current,
            ),
        )

        if not unspoken:
            return JSONResponse({
                "ok": True,
                "done": True,
                "reason":
                    "moderator ended it",
            })

        seat = unspoken[0]

        emit(
            "phase_note",
            text=(
                f"{game.player(seat).name} "
                "hasn't spoken yet — giving "
                "them the floor before the "
                "day closes"
            ),
        )

    try:
        alias, system, user = (
            _AI_DAY.speak_prompt(
                game,
                seat,
            )
        )

        personality = (
            model_registry
            .identity_personality(
                alias
            )
        )

        if personality:
            system += (
                "\n\nIdentity personality:\n"
                + personality
            )

        text = await _stream_text(
            seat,
            "speak",
            alias,
            system,
            user,
            max_tokens=1800,
            temperature=0.6,
        )

    except Exception as exc:
        LOGGER.exception(
            "discussion speak failed "
            "seat=%s",
            seat,
        )

        emit(
            "ai_error",
            where="discussion",
            seat=seat,
            message=(
                f"{type(exc).__name__}: "
                f"{exc}"
            ),
        )

        discussion[
            "spoken"
        ][seat] = (
            discussion[
                "spoken"
            ].get(
                seat,
                0,
            )
            + 1
        )

        discussion[
            "last_idx"
        ][seat] = discussion[
            "turn"
        ]

        discussion[
            "turn"
        ] += 1

        return JSONResponse({
            "ok": True,
            "done": False,
            "seat": seat,
            "text": "",
            "error": str(exc),
        })

    if text:
        game.append_public(
            seat,
            text,
            "speak",
        )

    discussion[
        "spoken"
    ][seat] = (
        discussion[
            "spoken"
        ].get(
            seat,
            0,
        )
        + 1
    )

    discussion[
        "last_idx"
    ][seat] = discussion[
        "turn"
    ]

    discussion[
        "turn"
    ] += 1

    return JSONResponse({
        "ok": True,
        "done": False,
        "seat": seat,
        "text": text,
        "turn":
            discussion["turn"],
        "cap":
            discussion["hard_cap"],
    })


@app.post("/st/ai/discussion/end")
async def st_ai_discussion_end() -> JSONResponse:
    open_ = (
        STATE.get("disc")
        is not None
    )

    STATE["disc"] = None

    if open_:
        emit(
            "phase_done",
            phase="discussion",
            cancelled=False,
        )

    return JSONResponse({
        "ok": True,
        "closed": open_,
    })


@app.post("/st/ai/stop")
async def st_ai_stop() -> JSONResponse:
    STATE["ai_cancel"] = True

    was_busy = bool(
        STATE.get("ai_busy")
    )

    task = STATE.get(
        "ai_task"
    )

    cancelled = False

    if (
        task is not None
        and not task.done()
    ):
        task.cancel()
        cancelled = True

    STATE["ai_busy"] = False

    return JSONResponse({
        "ok": True,
        "busy": was_busy,
        "cancelled": cancelled,
    })


# ==========================================================================
# Abort
# ==========================================================================

@app.post("/st/abort")
async def st_abort() -> JSONResponse:
    STATE["ai_cancel"] = True
    STATE["ai_busy"] = False

    STATE["game"] = None
    STATE["chats"] = {}
    STATE["chat_pending"] = {}
    STATE["disc"] = None

    STATE["events"] = []
    STATE["summary"] = None
    STATE["grimoire"] = None

    _clear_persist()

    for websocket in list(
        STATE["clients"]
    ):
        try:
            asyncio.create_task(
                _safe_send(
                    websocket,
                    {
                        "seq": -1,
                        "kind":
                            "aborted",
                    },
                )
            )

        except RuntimeError:
            pass

    return JSONResponse({
        "ok": True
    })


# ==========================================================================
# WebSocket
# ==========================================================================

@app.websocket("/ws")
async def ws(
    websocket: WebSocket,
) -> None:
    await websocket.accept()

    STATE[
        "clients"
    ].add(
        websocket
    )

    await websocket.send_json({
        "seq": -1,
        "kind":
            "backlog",
        "events":
            STATE["events"],
    })

    try:
        while True:
            await websocket.receive_text()

    except WebSocketDisconnect:
        pass

    except Exception:
        pass

    finally:
        STATE[
            "clients"
        ].discard(
            websocket
        )


# ==========================================================================
# Website
# ==========================================================================

_WEBSITE_DIR = (
    Path(__file__).resolve().parent
    / "website"
)

_INDEX_PATH = (
    _WEBSITE_DIR
    / "index.html"
)


def _load_index_html() -> str:
    if not _INDEX_PATH.is_file():
        raise RuntimeError(
            f"Website file not found: "
            f"{_INDEX_PATH}"
        )

    return _INDEX_PATH.read_text(
        encoding="utf-8"
    )


@app.get(
    "/",
    response_class=HTMLResponse,
)
async def index() -> HTMLResponse:
    return HTMLResponse(
        _load_index_html()
    )


# ==========================================================================
# Entrypoint
# ==========================================================================

if __name__ == "__main__":
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(
        description=(
            "Run the Blood on the "
            "Clocktower server."
        )
    )

    parser.add_argument(
        "--preset",
        choices=(
            "default",
            "local",
        ),
        default=None,
        help=(
            "Agent model routing preset. "
            "'default' uses provider routing; "
            "'local' uses LM Studio."
        ),
    )

    parser.add_argument(
        "--local",
        action="store_true",
        help=(
            "Use the local identity table "
            "and LM Studio exclusively."
        ),
    )

    args = parser.parse_args()

    if (
        args.local
        and args.preset
        not in (
            None,
            "local",
        )
    ):
        parser.error(
            "--local cannot be combined "
            "with --preset default"
        )

    preset = (
        "local"
        if args.local
        else (
            args.preset
            or "default"
        )
    )

    model_registry.set_preset(
        preset
    )

    print(
        "Agent model preset: "
        f"{model_registry.get_preset()}"
    )

    if model_registry.uses_local_backend():
        print(
            "LM Studio endpoint: "
            f"{model_registry.lm_studio_base_url()}"
        )

        print(
            "LM Studio model: "
            f"{model_registry.get_local_model()}"
        )

        print(
            "Local identities: "
            + ", ".join(
                model_registry.identity_names()
            )
        )

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8010,
    )