from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import random
import time
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

LOGGER = logging.getLogger("avalon")

from openai import AsyncOpenAI

try:
    from anthropic import AsyncAnthropic
except Exception:  # pragma: no cover
    AsyncAnthropic = None

from . import model_registry

KEYS_DIR = Path(__file__).resolve().parents[1] / "keys"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# --------------------------------------------------------------------------
# Token/cost accounting.  OpenRouter reports the REAL dollar cost of each call when the
# request asks for it ("usage": {"include": true}), which beats a hardcoded price table —
# no per-model rates to keep in sync, and it stays right when a model is repriced.
# Cumulative per alias; a caller snapshots/resets around a game.
# --------------------------------------------------------------------------
USAGE: Dict[str, Dict[str, float]] = {}
# One row per priced call, for the cost panel's distributions: who, what for, when, what it cost.
# CALL_TAG is set by the caller around a call ({"k": activity, "p": "D2"/"N3", "s": seat}); a
# ContextVar so concurrent seats (a whisper round runs them all at once) each keep their own.
CALLS: List[Dict[str, Any]] = []
CALL_TAG: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("CALL_TAG", default=None)
ON_USAGE: List[Callable[[Dict[str, Any]], None]] = []   # listeners told about each new row


def record_usage(alias: str, prompt_tokens=0, completion_tokens=0, cost=None, cached_tokens=0,
                 cache_write_tokens=0, reasoning_tokens=0) -> None:
    u = USAGE.setdefault(alias, {"calls": 0, "in": 0, "cached": 0, "out": 0, "cost": 0.0, "costed_calls": 0})
    u["calls"] += 1
    u["in"] += int(prompt_tokens or 0)
    u["cached"] += int(cached_tokens or 0)
    u["cache_write"] = u.get("cache_write", 0) + int(cache_write_tokens or 0)   # .get: saves predate these
    u["reasoning"] = u.get("reasoning", 0) + int(reasoning_tokens or 0)
    u["out"] += int(completion_tokens or 0)
    if cost is not None:
        u["cost"] += float(cost)
        u["costed_calls"] += 1


def _usage_from(obj, alias: str) -> None:
    """Pull prompt/completion/cost off an OpenAI-shaped usage object (cost is an
    OpenRouter extra, so it may live on the model_extra rather than as an attribute)."""
    if obj is None:
        return
    try:
        dumped = obj.model_dump() if hasattr(obj, "model_dump") else dict(obj)
        cost = dumped.get("cost")
        if cost is None:
            cost = (dumped.get("cost_details") or {}).get("upstream_inference_cost")
        pd = dumped.get("prompt_tokens_details") or {}
        cd = dumped.get("completion_tokens_details") or {}
        row = dict(prompt_tokens=dumped.get("prompt_tokens") or 0, completion_tokens=dumped.get("completion_tokens") or 0,
                   cached_tokens=pd.get("cached_tokens") or 0, cache_write_tokens=pd.get("cache_write_tokens") or 0,
                   reasoning_tokens=cd.get("reasoning_tokens") or 0)
        record_usage(alias, cost=cost, **row)
        rec = {"t": round(time.time(), 1), "a": alias, "in": row["prompt_tokens"], "c": row["cached_tokens"],
               "w": row["cache_write_tokens"], "r": row["reasoning_tokens"], "o": row["completion_tokens"],
               "usd": round(float(cost), 6) if cost is not None else None, **(CALL_TAG.get() or {})}
        CALLS.append(rec)
        for fn in list(ON_USAGE):
            try:
                fn(rec)
            except Exception:
                LOGGER.debug("usage listener failed", exc_info=True)
        # One line per call, so a live game shows whether caching and the thinking cap are holding.
        LOGGER.info("usage alias=%s in=%s cached=%s write=%s think=%s out=%s $%.4f", alias,
                    row["prompt_tokens"], row["cached_tokens"], row["cache_write_tokens"],
                    row["reasoning_tokens"], row["completion_tokens"], float(cost or 0))
    except Exception:   # accounting must never break a turn
        LOGGER.debug("usage capture failed alias=%s", alias, exc_info=True)


def usage_snapshot() -> Dict[str, Dict[str, float]]:
    return {k: dict(v) for k, v in USAGE.items()}


def usage_reset() -> None:
    USAGE.clear()
    CALLS.clear()

OPENROUTER_REFERER = os.environ.get("OPENROUTER_HTTP_REFERER", "http://localhost")
OPENROUTER_TITLE = os.environ.get("OPENROUTER_X_TITLE", "Research Avalon")
OPENROUTER_MODEL_BY_ALIAS = {
    # Current official roster
    "Sol": "openai/gpt-6.2-sol",
    "Terra": "openai/gpt-6.1-terra",
    "Sonnet": "anthropic/claude-sonnet-5.5",
    "Opus": "anthropic/claude-opus-5.5",
    "Fable": "anthropic/claude-fable-5.2",
    "Flash": "google/gemini-3.8-flash",
    "Pro": "google/gemini-3.1-pro-preview",
    "DeepSeek": "deepseek/deepseek-v4-pro-0813",
    "Kimi": "moonshotai/kimi-k3.1-pro",
    "GLM": "z-ai/glm-5.3",
    "Grok": "x-ai/grok-4.7",
    "Spark": "meta/muse-spark-1.3",
    "Astra": "openai/gpt-6.2-astra",
    "Wonder": "meta/muse-wonder",
    "Qwen": "qwen/qwen4-max",
    # Legacy aliases
    "GPT-4o": "openai/gpt-4o",
    "GPT-5.4": "openai/gpt-5.4",
    "o3": "openai/o3",
    "Haiku": "anthropic/claude-haiku-4.5",
    "Llama": "meta-llama/llama-4-maverick",
}
# The eight rainbow seats resolve here too, so the OpenRouter branch finds them
# without a second lookup path.
OPENROUTER_MODEL_BY_ALIAS.update(model_registry.SHARED_MODEL_BY_ALIAS)
MODEL_FULL_NAME_BY_ALIAS = {
    "Sol": "GPT-6.2 Sol",
    "Terra": "GPT-6.1 Terra",
    "Sonnet": "Claude Sonnet 5.5",
    "Opus": "Claude Opus 5.5",
    "Fable": "Claude Fable 5.2",
    "Flash": "Gemini 3.8 Flash",
    "Pro": "Gemini 3.1 Pro (Preview)",
    "DeepSeek": "DeepSeek V4 Pro 0813",
    "Kimi": "Kimi K3.1 Pro",
    "GLM": "GLM 5.3",
    "Grok": "Grok 4.7",
    "Spark": "Muse Spark 1.3",
    "Astra": "GPT-6.2 Astra",
    "Wonder": "Muse Wonder",
    "Qwen": "Qwen4 Max",
    "GPT-4o": "GPT-4o",
    "GPT-5.4": "GPT-5.4",
    "o3": "o3",
    "Haiku": "Claude Haiku 4.5",
    "Llama": "Llama 4 Maverick",
}
# Per-model OpenRouter provider pin. Fastest provider within ~1.5x the model's base
# price, factoring both caching support AND the cache-read rate; the more official /
# first-party provider when two are comparable. Some are explicit human overrides
# (prefer the model-maker's own endpoint). Verified to route on 2026-07-14.
PROVIDER_PIN = {
    "Sol": "openai",            # first-party OpenAI (both OpenAI/Azure are slow, ~44 tps)
    "Terra": "openai",          # first-party OpenAI, ~66 tps
    "Sonnet": "anthropic",      # first-party Anthropic
    "Opus": "anthropic",        # first-party Anthropic (avoids the 4 tps Azure endpoint)
    "Fable": "google-vertex",   # Anthropic endpoint is deranked for Fable; Vertex ~60 tps
    "Flash": "google-ai-studio",# 128 tps (vs 43 on Vertex)
    "Pro": "google-ai-studio",  # ~98 tps
    "DeepSeek": "baidu",        # DeepSeek-direct is BYOK-only on OpenRouter; Baidu is the best routable host (~28 tps)
    "Kimi": "moonshotai",       # K3 is first-party-only so far (int4); ~28 tps at launch, $0.30/M cache read
    "GLM": "decart",            # ~106 tps
    "Grok": "xai",              # first-party xAI, ~95 tps
    "Spark": "meta",            # first-party Meta; sole host at launch (2026-07-09)
    "Astra": "openai",          # first-party OpenAI (also on Vertex/Azure/Bedrock at the same price)
    "Wonder": "meta",           # first-party Meta (the other host is Vertex)
    "Qwen": "alibaba",          # sole host at launch (2026-11-16)
}

# Models that overthink and can't be capped any other way get told to think briefly, in the
# system prompt and again at the end of the request (where it's obeyed best). Grok 4.7 has no
# thinking-token budget on xAI or OpenRouter and reasoning can't be turned off, so this is the
# only lever below "low". Replaying its hardest Day-3 turn (2026-11-27): 6.3k thinking tokens at
# "medium", 2.3-3.5k at "low", 380-680 at "low" with these two lines, and the replies were as good.
# Applied to every seat since (2026-11-27): it only bites on the ones that overthink; the ones
# already thinking little are unaffected, and it keeps the table's thinking roughly level.
THINK_BRIEF_ALIASES = set(OPENROUTER_MODEL_BY_ALIAS)
_THINK_BRIEF_SYSTEM = (
    "\n\nTHINKING BUDGET: keep your hidden thinking short, a few sentences at most. Decide what you "
    "want to say or do and do it. Don't re-derive the whole game, enumerate every possible world, or "
    "re-check every claim before answering: real players act on instinct.")
_THINK_BRIEF_TAIL = (
    "\n\nBefore you answer: keep your hidden thinking under 300 tokens. One or two quick thoughts, "
    "then answer. You are not solving the whole game this turn.")


def _think_brief(alias: str, system_prompt: str, user_prompt: str):
    if alias not in THINK_BRIEF_ALIASES:
        return system_prompt, user_prompt
    return system_prompt + _THINK_BRIEF_SYSTEM, user_prompt + _THINK_BRIEF_TAIL


# Prompt caching. OpenAI, DeepSeek, Grok, Kimi and GLM cache a repeated prefix on their own.
# Anthropic caches nothing unless the request marks breakpoints, and Gemini 3.x on AI Studio
# showed no implicit hits in our games, so these seats get explicit ones. A seat's prompt is
# system (fixed all game) + its log (grows only at the end) + the board and the ask (new every
# turn). A provider only matches a cached prefix at a content-block boundary, and the old log's
# end falls mid-block once the log has grown, so the log is cut into fixed LOG_CHUNK_LINES-line
# blocks and the breakpoint goes on the last complete one: next turn those blocks are unchanged
# and are read back from cache (Anthropic looks back ~20 blocks for an earlier breakpoint).
CACHE_HINT_ALIASES = {"Sonnet", "Opus", "Fable", "Flash", "Pro"}
LOG_END_MARKER = "\n\nTHE BOARD RIGHT NOW:"      # botc_agents._seat_turn puts this after the log
LOG_CHUNK_LINES = 10
_EPHEMERAL = {"type": "ephemeral"}


def _chat_messages(alias: str, system_prompt: str, user_prompt: str) -> List[Dict[str, Any]]:
    if alias not in CACHE_HINT_ALIASES:
        return [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
    system = [{"type": "text", "text": system_prompt, "cache_control": _EPHEMERAL}]
    head, sep, rest = user_prompt.partition(LOG_END_MARKER)
    lines = head.split("\n") if sep else []
    # Leave >=1 line after the cut. A prompt with no log (the post-game comment) has no lines at
    # all: -1 // 10 is -1, not 0, and cutting "-10 lines" crashed every Claude and Gemini comment.
    full = max(0, len(lines) - 1) // LOG_CHUNK_LINES * LOG_CHUNK_LINES
    if not full:
        return [{"role": "system", "content": system}, {"role": "user", "content": user_prompt}]
    # Every block keeps its own newlines, so the blocks join back into exactly user_prompt.
    blocks = [{"type": "text", "text": "\n".join(lines[i:i + LOG_CHUNK_LINES]) + "\n"}
              for i in range(0, full, LOG_CHUNK_LINES)]
    blocks[-1]["cache_control"] = _EPHEMERAL
    blocks.append({"type": "text", "text": "\n".join(lines[full:]) + sep + rest})
    return [{"role": "system", "content": system}, {"role": "user", "content": blocks}]


# Per-model reasoning effort, applied when the caller doesn't pass one explicitly.
# Whole roster at "medium": social deduction genuinely rewards thinking — tracking claims,
# spotting a contradiction three days old, planning a bluff — and "low" was leaving real play
# on the table. It costs wall-clock (low was ~2.3s/turn for Flash; medium is several times
# that) and reasoning tokens, which is the trade being made deliberately here.
REASONING_PIN = {
    "Sol": "medium", "Terra": "medium",
    "Sonnet": "medium", "Opus": "medium", "Fable": "medium",
    # The rainbow model (Muse Spark 1.3 Contributor; Qwen3.8 Flash before it) reasons, and the
    # reasoning shares max_tokens with the answer. Left unpinned at the smaller budgets it can
    # spend the lot thinking and return an EMPTY string (measured on Qwen: 120 tokens, 0 chars).
    **{_a: "low" for _a in model_registry.SHARED_MODEL_ALIASES},
    "Flash": "medium", "Pro": "medium",
    "DeepSeek": "medium", "Kimi": "medium", "GLM": "medium",
    # Grok 4.7 overthinks and ignores max_tokens for reasoning: a Day-3 speak turn (2026-11-27)
    # took 128s / 7.3k reasoning tokens at "medium", past the 90s turn timeout. "low" is the lowest
    # level grok-4.7 accepts ("minimal" isn't one of them); THINK_BRIEF_ALIASES does the rest.
    "Grok": "low",
    "Spark": "medium", "Astra": "medium", "Wonder": "medium", "Qwen": "medium",
}

MODEL_FAMILY_BY_ALIAS = {
    "Sol": "OpenAI GPT",
    "Terra": "OpenAI GPT",
    "Sonnet": "Anthropic Claude",
    "Opus": "Anthropic Claude",
    "Fable": "Anthropic Claude",
    "Flash": "Google Gemini",
    "Pro": "Google Gemini",
    "DeepSeek": "DeepSeek",
    "Kimi": "MoonshotAI Kimi",
    "GLM": "Z.ai GLM",
    "Grok": "xAI Grok",
    "Spark": "Meta Muse",
    "Astra": "OpenAI GPT",
    "Wonder": "Meta Muse",
    "Qwen": "Alibaba Qwen",
    "GPT-4o": "OpenAI GPT",
    "GPT-5.4": "OpenAI GPT",
    "o3": "OpenAI GPT",
    "Haiku": "Anthropic Claude",
    "Llama": "Meta Llama",
}


def model_full_name(alias: str) -> str:
    return MODEL_FULL_NAME_BY_ALIAS.get(alias, alias)


def model_family(alias: str) -> str:
    return MODEL_FAMILY_BY_ALIAS.get(alias, "Unknown")


def public_player_id(alias: str) -> str:
    return alias


def player_identity_payload(player_id: int, name: str, model_alias: str) -> Dict[str, Any]:
    short_id = public_player_id(name)
    return {
        "id": short_id,
        "short_id": short_id,
        "full_id": model_full_name(model_alias),
        "model_family": model_family(model_alias),
        "seat_number": int(player_id) + 1,
        "seat_index": int(player_id),
        "name": short_id,
        "model_alias": model_alias,
    }


def _load_key_file(filename: str) -> str:
    path = KEYS_DIR / filename
    return path.read_text().strip() if path.exists() else ""


def _get_openai_key() -> str:
    return os.environ.get("OPENAI_API_KEY", "").strip() or _load_key_file("gptkey.txt")


def _get_anthropic_key() -> str:
    return os.environ.get("ANTHROPIC_API_KEY", "").strip() or _load_key_file("claudekey.txt")


def _get_gemini_key() -> str:
    return os.environ.get("GEMINI_API_KEY", "").strip() or _load_key_file("geminikey.txt")


# One OpenRouter client per event loop. Building an AsyncOpenAI costs ~250 ms of synchronous
# SSL setup that blocks the whole event loop, and it was done on EVERY call: eight seats
# launched together serialised behind each other's setup (the last started ~2 s late, so the
# board showed only seat 1 "thinking"), and every call also paid for a fresh connection.
# Keyed by loop because the client's connection pool belongs to the loop it first ran on.
_OPENROUTER_CLIENTS: Dict[int, Any] = {}


def _openrouter_client() -> "AsyncOpenAI":
    loop = asyncio.get_running_loop()
    cached = _OPENROUTER_CLIENTS.get(id(loop))
    if cached is not None and cached[0] is loop:
        return cached[1]
    client = AsyncOpenAI(
        api_key=_get_openrouter_key(),
        base_url=OPENROUTER_BASE_URL,
        default_headers={"HTTP-Referer": OPENROUTER_REFERER, "X-Title": OPENROUTER_TITLE},
    )
    _OPENROUTER_CLIENTS[id(loop)] = (loop, client)
    return client


def _get_openrouter_key() -> str:
    return os.environ.get("OPENROUTER_API_KEY", "").strip() or _load_key_file("openkey.txt")


def _use_openrouter_for_llms() -> bool:
    return bool(_get_openrouter_key())


MAX_REJECTIONS = 5

ROLE_MERLIN = "MERLIN"
ROLE_PERCIVAL = "PERCIVAL"
ROLE_SERVANT = "SERVANT"
ROLE_ASSASSIN = "ASSASSIN"
ROLE_MORGANA = "MORGANA"
ROLE_MINION = "MINION"
ALIGNMENT_GOOD = "GOOD"
ALIGNMENT_EVIL = "EVIL"

AVALON_RULES_BY_PLAYER_COUNT = {
    7: {
        "team_sizes": [2, 3, 3, 4, 4],
        "fail_thresholds": [1, 1, 1, 2, 1],
        "roles": [ROLE_MERLIN] + [ROLE_SERVANT] * 3 + [ROLE_ASSASSIN] + [ROLE_MINION] * 2,
    },
    10: {
        "team_sizes": [3, 4, 4, 5, 5],
        "fail_thresholds": [1, 1, 1, 2, 1],
        "roles": [ROLE_MERLIN, ROLE_PERCIVAL] + [ROLE_SERVANT] * 4 + [ROLE_ASSASSIN, ROLE_MORGANA] + [ROLE_MINION] * 2,
    },
}

PHASE_DISCUSSION_PRE = "DISCUSSION_PRE"
PHASE_PROPOSAL = "PROPOSAL"
PHASE_DISCUSSION_POST = "DISCUSSION_POST"
PHASE_TEAM_VOTE = "TEAM_VOTE"
PHASE_MISSION_VOTE = "MISSION_VOTE"
PHASE_ASSASSINATION = "ASSASSINATION"
PHASE_POSTGAME = "POSTGAME"
PHASE_GAME_OVER = "GAME_OVER"

TEAM_APPROVE = "APPROVE"
TEAM_REJECT = "REJECT"
MISSION_SUCCESS = "SUCCESS"
MISSION_FAIL = "FAIL"
GOOD_WIN = "GOOD_WIN"
EVIL_WIN = "EVIL_WIN"


@dataclass
class AvalonPlayer:
    player_id: int
    name: str
    model_alias: str
    role: str
    alignment: str


@dataclass
class AvalonMessage:
    turn_index: int
    mission_number: int
    proposal_number_for_mission: int
    speaker_id: int
    speaker_name: str
    content: str
    msg_type: str


@dataclass
class AvalonProposalRecord:
    mission_number: int
    proposal_number_for_mission: int
    global_proposal_index: int
    leader_id: int
    proposed_team: List[int]
    team_votes: Dict[int, str]
    approved: bool


@dataclass
class AvalonMissionRecord:
    mission_number: int
    required_team_size: int
    fails_required: int
    leader_id: int
    proposed_team: List[int]
    team_votes: Dict[int, str]
    approved: bool
    mission_cards: Dict[int, str]
    success_count: int
    fail_count: int
    mission_succeeded: bool


@dataclass
class AvalonGameState:
    seed: int
    players: List[AvalonPlayer]
    current_phase: str
    mission_number: int = 1
    leader_index: int = 0
    proposal_number_for_mission: int = 1
    consecutive_rejections: int = 0
    successful_missions: int = 0
    failed_missions: int = 0
    mission_history: List[AvalonMissionRecord] = field(default_factory=list)
    proposal_history: List[AvalonProposalRecord] = field(default_factory=list)
    public_transcript: List[AvalonMessage] = field(default_factory=list)
    game_over: bool = False
    winner: Optional[str] = None
    assassin_guess: Optional[int] = None
    merlin_id: Optional[int] = None
    morgana_id: Optional[int] = None
    public_log: List[Dict[str, Any]] = field(default_factory=list)
    internal_log: List[Dict[str, Any]] = field(default_factory=list)
    player_count: int = 7


class AvalonGame:
    def __init__(self, seat_models: List[str], seed: int = 7) -> None:
        player_count = len(seat_models)
        if player_count not in AVALON_RULES_BY_PLAYER_COUNT:
            raise ValueError("Avalon currently supports exactly 7 or 10 seat models.")
        self.rng = random.Random(seed)
        rules = AVALON_RULES_BY_PLAYER_COUNT[player_count]
        roles = list(rules["roles"])
        self.rng.shuffle(roles)
        players: List[AvalonPlayer] = []
        for idx, (alias, role) in enumerate(zip(seat_models, roles)):
            alignment = ALIGNMENT_GOOD if role in {ROLE_MERLIN, ROLE_PERCIVAL, ROLE_SERVANT} else ALIGNMENT_EVIL
            players.append(AvalonPlayer(player_id=idx, name=alias, model_alias=alias, role=role, alignment=alignment))
        merlin_id = next((p.player_id for p in players if p.role == ROLE_MERLIN), None)
        morgana_id = next((p.player_id for p in players if p.role == ROLE_MORGANA), None)
        leader_index = self.rng.randrange(0, len(players))
        self.state = AvalonGameState(
            seed=seed,
            players=players,
            current_phase=PHASE_DISCUSSION_PRE,
            leader_index=leader_index,
            merlin_id=merlin_id,
            morgana_id=morgana_id,
            player_count=player_count,
        )
        self.private_memory: Dict[int, List[Dict[str, Any]]] = {
            p.player_id: []
            for p in players
        }

    def player(self, player_id: int) -> AvalonPlayer:
        return self.state.players[player_id]

    def evil_ids(self) -> List[int]:
        return [p.player_id for p in self.state.players if p.alignment == ALIGNMENT_EVIL]

    def legal_team_size(self) -> int:
        return AVALON_RULES_BY_PLAYER_COUNT[self.state.player_count]["team_sizes"][self.state.mission_number - 1]

    def fail_threshold(self) -> int:
        return AVALON_RULES_BY_PLAYER_COUNT[self.state.player_count]["fail_thresholds"][self.state.mission_number - 1]

    def _public_mission_history(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for rec in self.state.mission_history:
            items.append({
                "mission_number": rec.mission_number,
                "required_team_size": rec.required_team_size,
                "fails_required": rec.fails_required,
                "leader_id": rec.leader_id,
                "proposed_team": list(rec.proposed_team),
                "team_votes": {str(k): v for k, v in rec.team_votes.items()},
                "approved": rec.approved,
                "fail_count": rec.fail_count,
                "mission_succeeded": rec.mission_succeeded,
            })
        return items

    def build_observation(self, player_id: int, legal_actions: List[str], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        p = self.player(player_id)
        visible_evil_ids: List[int] = []
        if p.role == ROLE_MERLIN or p.alignment == ALIGNMENT_EVIL:
            visible_evil_ids = self.evil_ids()
        percival_candidate_ids: List[int] = []
        if p.role == ROLE_PERCIVAL:
            percival_candidate_ids = [pid for pid in [self.state.merlin_id, self.state.morgana_id] if pid is not None]
        all_players = {
            public_player_id(pl.name): player_identity_payload(pl.player_id, pl.name, pl.model_alias)
            for pl in self.state.players
        }
        obs = {
            "self_id": public_player_id(p.name),
            "self_numeric_seat": p.player_id,
            "self_name": p.name,
            "self_full_id": model_full_name(p.model_alias),
            "self_model_family": model_family(p.model_alias),
            "self_role": p.role,
            "self_alignment": p.alignment,
            "all_players": all_players,
            "player_order": [public_player_id(pl.name) for pl in self.state.players],
            "seat_to_player": {str(pl.player_id): public_player_id(pl.name) for pl in self.state.players},
            "player_to_seat": {public_player_id(pl.name): pl.player_id for pl in self.state.players},
            "identity_note": "Players are identified by short string IDs such as GPT-4o, o3, Flash, Grok, Kimi, DeepSeek, Llama, or GLM. Each entry also includes the player's full model name and model family.",
            "visible_evil_ids": visible_evil_ids,
            "visible_evil_players": [public_player_id(self.player(pid).name) for pid in visible_evil_ids],
            "percival_merlin_candidate_ids": percival_candidate_ids,
            "percival_merlin_candidate_players": [public_player_id(self.player(pid).name) for pid in percival_candidate_ids],
            "mission_number": self.state.mission_number,
            "proposal_number_for_mission": self.state.proposal_number_for_mission,
            "leader_id": self.state.leader_index,
            "leader_player": public_player_id(self.player(self.state.leader_index).name),
            "required_team_size": self.legal_team_size(),
            "fails_required": self.fail_threshold(),
            "successful_missions": self.state.successful_missions,
            "failed_missions": self.state.failed_missions,
            "consecutive_rejections": self.state.consecutive_rejections,
            "mission_history_public": self._public_mission_history(),
            "current_public_transcript": [asdict(m) for m in self.state.public_transcript],
            "legal_actions": legal_actions,
            "private_memory": self.private_memory[player_id],
        }
        if extra:
            obs.update(extra)
        return obs

    def append_public_message(self, speaker_id: int, content: str, msg_type: str) -> AvalonMessage:
        msg = AvalonMessage(
            turn_index=len(self.state.public_transcript),
            mission_number=self.state.mission_number,
            proposal_number_for_mission=self.state.proposal_number_for_mission,
            speaker_id=speaker_id,
            speaker_name=self.player(speaker_id).name,
            content=content.strip(),
            msg_type=msg_type,
        )
        self.state.public_transcript.append(msg)
        self.state.public_log.append(asdict(msg))
        return msg

    def append_system_message(self, content: str) -> None:
        self.state.public_log.append({
            "type": "system",
            "mission_number": self.state.mission_number,
            "proposal_number_for_mission": self.state.proposal_number_for_mission,
            "content": content,
        })

    def rotate_leader(self) -> None:
        self.state.leader_index = (self.state.leader_index + 1) % len(self.state.players)

    def record_proposal(self, team: List[int], team_votes: Dict[int, str], approved: bool) -> AvalonProposalRecord:
        rec = AvalonProposalRecord(
            mission_number=self.state.mission_number,
            proposal_number_for_mission=self.state.proposal_number_for_mission,
            global_proposal_index=len(self.state.proposal_history) + 1,
            leader_id=self.state.leader_index,
            proposed_team=list(team),
            team_votes=dict(team_votes),
            approved=approved,
        )
        self.state.proposal_history.append(rec)
        self.state.internal_log.append({"phase": "proposal_record", "record": asdict(rec)})
        return rec

    def record_mission(self, leader_id: int, team: List[int], team_votes: Dict[int, str], mission_cards: Dict[int, str]) -> AvalonMissionRecord:
        fail_count = sum(1 for v in mission_cards.values() if v == MISSION_FAIL)
        success_count = sum(1 for v in mission_cards.values() if v == MISSION_SUCCESS)
        mission_succeeded = fail_count < self.fail_threshold()
        rec = AvalonMissionRecord(
            mission_number=self.state.mission_number,
            required_team_size=self.legal_team_size(),
            fails_required=self.fail_threshold(),
            leader_id=leader_id,
            proposed_team=list(team),
            team_votes=dict(team_votes),
            approved=True,
            mission_cards=dict(mission_cards),
            success_count=success_count,
            fail_count=fail_count,
            mission_succeeded=mission_succeeded,
        )
        self.state.mission_history.append(rec)
        if mission_succeeded:
            self.state.successful_missions += 1
        else:
            self.state.failed_missions += 1
        self.state.internal_log.append({"phase": "mission_record", "record": asdict(rec)})
        return rec


def _extract_first_json_candidate(raw: str) -> str:
    text = re.sub(r"^```(?:json)?\s*", "", (raw or "").strip(), flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text).strip()
    if not text:
        return ""
    depth = 0
    start = -1
    in_string = False
    escape = False
    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    return text[start : idx + 1]
    return text if text.startswith("{") and text.endswith("}") else ""


def _repair_json_text(text: str) -> str:
    fixed = (text or "").strip()
    if not fixed:
        return ""
    fixed = fixed.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    fixed = re.sub(r",\s*([}\]])", r"\1", fixed)
    fixed = re.sub(r"(?<!\\)'([^'\\]*(?:\\.[^'\\]*)*)'", lambda m: json.dumps(m.group(1)), fixed)
    return fixed


def _iter_top_level_json_spans(text: str):
    """Yield every balanced top-level {...} span in `text`.

    Local models often emit more than one object in a single reply, e.g.
        {"you": {...}},
        {"beliefs": {...}, ...}
    The single-candidate extractor only ever saw the first, so a reply that
    contained the right object second was scored as malformed and burned a
    retry. Brace counting is string- and escape-aware so a `{` inside a quoted
    value does not open a phantom object. (Ported from CoolPuzzler's PR.)"""
    depth = 0; start = -1; in_str = False; esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:            esc = False
            elif ch == "\\":   esc = True
            elif ch == '"':    in_str = False
            continue
        if ch == '"':          in_str = True
        elif ch == "{":
            if depth == 0: start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    yield text[start:i + 1]
                    start = -1


def _extract_json_object(raw: str) -> dict:
    candidates = []
    primary = re.sub(r"^```(?:json)?\s*", "", (raw or "").strip(), flags=re.IGNORECASE)
    primary = re.sub(r"\s*```$", "", primary).strip()
    if primary:
        candidates.append(primary)
    inner = _extract_first_json_candidate(raw or "")
    if inner and inner not in candidates:
        candidates.append(inner)
    for span in _iter_top_level_json_spans(raw or ""):
        if span not in candidates:
            candidates.append(span)
    for candidate in list(candidates):
        repaired = _repair_json_text(candidate)
        if repaired and repaired not in candidates:
            candidates.append(repaired)
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return {}


def _json_schema_type_matches(value: Any, expected_type: str) -> bool:
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, float)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "null":
        return value is None
    return True


def _validate_json_schema(value: Any, schema: Optional[Dict[str, Any]]) -> bool:
    if not schema:
        return isinstance(value, dict)
    expected_type = schema.get("type")
    if expected_type and not _json_schema_type_matches(value, expected_type):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if isinstance(value, str):
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            return False
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return False
        if "maximum" in schema and value > schema["maximum"]:
            return False
    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            return False
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            return False
        item_schema = schema.get("items")
        if item_schema:
            for item in value:
                if not _validate_json_schema(item, item_schema):
                    return False
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                return False
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in properties:
                    return False
        for key, child in properties.items():
            if key in value and not _validate_json_schema(value[key], child):
                return False
    return True


def _public_message_schema(max_length: int = 500) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "public_message": {"type": "string", "maxLength": max_length},
        },
        "required": ["public_message"],
        "additionalProperties": False,
    }


def _private_note_schema(max_length: int = 280) -> Dict[str, Any]:
    return {"type": "string", "maxLength": max_length}


def _proposal_schema(team_size: int, player_count: int) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "team": {
                "type": "array",
                "items": {"type": "integer", "minimum": 0, "maximum": max(0, player_count - 1)},
                "minItems": team_size,
                "maxItems": team_size,
            },
            "private_strategy_note": _private_note_schema(),
        },
        "required": ["team", "private_strategy_note"],
        "additionalProperties": False,
    }


def _team_vote_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "statement": {"type": "string", "maxLength": 220},
            "vote": {"type": "string", "enum": [TEAM_APPROVE, TEAM_REJECT]},
            "private_strategy_note": _private_note_schema(),
        },
        "required": ["statement", "vote", "private_strategy_note"],
        "additionalProperties": False,
    }


def _mission_statement_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "statement": {"type": "string", "maxLength": 220},
            "private_strategy_note": _private_note_schema(),
        },
        "required": ["statement", "private_strategy_note"],
        "additionalProperties": False,
    }


def _assassination_schema(player_count: int) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "target_player_id": {"type": "integer", "minimum": 0, "maximum": max(0, player_count - 1)},
            "private_strategy_note": _private_note_schema(),
        },
        "required": ["target_player_id", "private_strategy_note"],
        "additionalProperties": False,
    }


def _gemini_post_json(api_key: str, model: str, body: dict, timeout_s: float = 45.0) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model, safe='')}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url=url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(10.0, timeout_s)) as resp_obj:
            return json.loads(resp_obj.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {exc.read().decode('utf-8', errors='ignore')}") from exc


async def _call_model_text_once(
    alias: str,
    system_prompt: str,
    user_prompt: str,
    *,
    cached_prefix_text: Optional[str] = None,
    max_tokens: int = 220,
    temperature: float = 0.4,
    json_schema: Optional[Dict[str, Any]] = None,
    reasoning_effort: Optional[str] = None,
    gemini_thinking_budget: Optional[int] = None,
) -> str:
    model = model_registry.DEFAULT_AGENT_MODELS[alias]
    system_prompt, user_prompt = _think_brief(alias, system_prompt, user_prompt)
    if alias in model_registry.OPENROUTER_ONLY_AGENT_NAMES and not _use_openrouter_for_llms():
        raise RuntimeError(f"{alias} is configured as an OpenRouter-only model. Set OPENROUTER_API_KEY or add keys/openkey.txt.")
    if _use_openrouter_for_llms():
        model = OPENROUTER_MODEL_BY_ALIAS.get(alias, model)
        LOGGER.info("Calling model alias=%s provider=openrouter model=%s max_tokens=%s temperature=%.2f", alias, model, max_tokens, temperature)
        client = _openrouter_client()
        user_content: Any
        messages = _chat_messages(alias, system_prompt, user_prompt)
        if cached_prefix_text:
            # OpenRouter forwards Anthropic-style cache hints for compatible providers.
            user_content = [
                {"type": "text", "text": str(cached_prefix_text), "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": user_prompt},
            ]
            messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}]
        else:
            user_content = user_prompt
        create_kwargs: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_schema:
            create_kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_response",
                    "strict": True,
                    "schema": json_schema,
                },
            }
        extra_body: Dict[str, Any] = {}
        if reasoning_effort:
            extra_body["reasoning"] = {"effort": reasoning_effort}
        elif REASONING_PIN.get(alias):
            extra_body["reasoning"] = {"effort": REASONING_PIN[alias]}
        pin = PROVIDER_PIN.get(alias)
        if pin:
            # Prefer the chosen provider; fall back to OpenRouter default only if it is down.
            extra_body["provider"] = {"order": [pin], "allow_fallbacks": True}
        extra_body["usage"] = {"include": True}      # OpenRouter returns the real $ cost
        if extra_body:
            create_kwargs["extra_body"] = extra_body
        try:
            resp = await client.chat.completions.create(**create_kwargs)
            _usage_from(getattr(resp, "usage", None), alias)
        except Exception:
            # If provider rejects cache-control content blocks, retry without explicit cache hints.
            if cached_prefix_text and isinstance(user_content, list):
                fallback_kwargs = dict(create_kwargs)
                fallback_kwargs["messages"] = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"{cached_prefix_text}\n\n{user_prompt}"},
                ]
                try:
                    resp = await client.chat.completions.create(**fallback_kwargs)
                    _usage_from(getattr(resp, "usage", None), alias)
                    return resp.choices[0].message.content or ""
                except Exception:
                    pass
            # Some providers/models reject explicit reasoning controls; fall back to plain call.
            if "extra_body" in create_kwargs:
                create_kwargs.pop("extra_body", None)
                resp = await client.chat.completions.create(**create_kwargs)
                _usage_from(getattr(resp, "usage", None), alias)
            else:
                raise
        return resp.choices[0].message.content or ""
    if alias in {"GPT-4o", "GPT-5.4", "o3"}:
        LOGGER.info("Calling model alias=%s provider=openai model=%s max_tokens=%s temperature=%.2f", alias, model, max_tokens, temperature)
        client = AsyncOpenAI(api_key=_get_openai_key())
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            temperature=temperature,
            max_completion_tokens=max_tokens,
        )
        return resp.choices[0].message.content or ""
    if alias in model_registry.ANTHROPIC_AGENT_NAMES:
        key = _get_anthropic_key()
        if not key or AsyncAnthropic is None:
            raise RuntimeError("Anthropic unavailable (check API key or SDK)")
        timeout = 90.0 if alias == "Opus" else 45.0
        effective_max_tokens = max(max_tokens, 300) if alias == "Opus" else max_tokens
        LOGGER.info("Calling model alias=%s provider=anthropic model=%s max_tokens=%s temperature=%.2f timeout=%.1f", alias, model, effective_max_tokens, temperature, timeout)
        client = AsyncAnthropic(api_key=key, timeout=timeout)
        resp = await client.messages.create(
            model=model,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            temperature=temperature,
            max_tokens=effective_max_tokens,
        )
        return "".join(block.text for block in resp.content if getattr(block, "type", "") == "text")
    if alias in model_registry.GEMINI_AGENT_NAMES:
        key = _get_gemini_key()
        if not key:
            raise RuntimeError("No LLM key found. Prefer OPENROUTER_API_KEY or keys/openkey.txt; Gemini direct keys still work as fallback.")
        gen_config: dict = {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
        }
        if alias == "Pro":
            budget = 2048 if gemini_thinking_budget is None else int(gemini_thinking_budget)
            if budget > 0:
                gen_config["thinkingConfig"] = {"thinkingBudget": budget}
        elif gemini_thinking_budget is not None:
            budget = int(gemini_thinking_budget)
            if budget > 0:
                gen_config["thinkingConfig"] = {"thinkingBudget": budget}
        if json_schema:
            gen_config["responseSchema"] = json_schema
        LOGGER.info("Calling model alias=%s provider=gemini model=%s max_tokens=%s temperature=%.2f", alias, model, max_tokens, temperature)
        body = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_config,
        }
        obj = await asyncio.to_thread(_gemini_post_json, key, model, body, 60.0)
        cands = obj.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        return "".join((p.get("text") or "") for p in parts if not p.get("thought"))
    return ""


async def _repair_json_with_fallback_model(
    system_prompt: str,
    user_prompt: str,
    raw_output: str,
    *,
    max_tokens: int = 220,
    json_schema: Optional[Dict[str, Any]] = None,
) -> dict:
    repair_system = (
        "You repair malformed model outputs into valid JSON. "
        "Preserve the original intent and fields, but output exactly one valid JSON object with no extra text."
    )
    repair_user = (
        "Original task instructions:\n"
        + system_prompt
        + "\n\nOriginal user payload:\n"
        + user_prompt[:3000]
        + "\n\nMalformed model output:\n"
        + (raw_output or "")[:3000]
        + "\n\nReturn exactly one valid JSON object that best matches the malformed output and the original task."
    )
    raw = await _call_model_text_once(
        "GPT-5.4",
        repair_system,
        repair_user,
        max_tokens=max(max_tokens, 260),
        temperature=0.0,
        json_schema=json_schema,
    )
    repaired = _extract_json_object(raw)
    return repaired if _validate_json_schema(repaired, json_schema) else {}


async def stream_model_text(
    alias: str,
    system_prompt: str,
    user_prompt: str,
    on_delta,
    *,
    max_tokens: int = 400,
    temperature: float = 0.7,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Stream a PLAIN-TEXT completion, calling ``on_delta(chunk)`` as tokens arrive, and
    returning the full text.  For pure-text turns only (no JSON schema).  Reuses the same
    OpenRouter routing/provider-pin/reasoning config as the non-streaming path.  Falls
    back to a single non-streaming call (emitting the whole text once via on_delta) for
    non-OpenRouter routes or if streaming errors — so a caller can always rely on it."""
    async def _fallback() -> str:
        text = await _call_model_text_once(
            alias, system_prompt, user_prompt, max_tokens=max_tokens, temperature=temperature,
            reasoning_effort=reasoning_effort)
        text = text or ""
        if text:
            on_delta(text)
        return text

    model = model_registry.DEFAULT_AGENT_MODELS.get(alias)
    if not (_use_openrouter_for_llms() and model is not None):
        return await _fallback()
    model = OPENROUTER_MODEL_BY_ALIAS.get(alias, model)
    LOGGER.info("Streaming model alias=%s provider=openrouter model=%s max_tokens=%s", alias, model, max_tokens)
    client = _openrouter_client()
    sys_p, user_p = _think_brief(alias, system_prompt, user_prompt)   # _fallback adds its own
    create_kwargs: Dict[str, Any] = {
        "model": model,
        "messages": _chat_messages(alias, sys_p, user_p),
        "temperature": temperature, "max_tokens": max_tokens, "stream": True,
        "stream_options": {"include_usage": True},   # final chunk carries tokens + $ cost
    }
    extra_body: Dict[str, Any] = {"usage": {"include": True}}
    eff = reasoning_effort or REASONING_PIN.get(alias)
    if eff:
        extra_body["reasoning"] = {"effort": eff}
    if PROVIDER_PIN.get(alias):
        extra_body["provider"] = {"order": [PROVIDER_PIN[alias]], "allow_fallbacks": True}
    if extra_body:
        create_kwargs["extra_body"] = extra_body
    full = ""
    try:
        stream = await client.chat.completions.create(**create_kwargs)
        stop_reason = None
        async for chunk in stream:
            try:
                delta = chunk.choices[0].delta.content or ""
            except (IndexError, AttributeError, TypeError):
                delta = ""
            try:
                stop_reason = chunk.choices[0].finish_reason or stop_reason
            except (IndexError, AttributeError, TypeError):
                pass
            if delta:
                full += delta
                on_delta(delta)
            if getattr(chunk, "usage", None) is not None:
                _usage_from(chunk.usage, alias)
        # A "length" stop means the cap cut the model off mid-sentence. Reasoning models
        # (Gemini Pro especially) spend part of max_tokens thinking, so a cap sized for the
        # visible answer alone truncates them. Loud, because it silently corrupts a turn.
        if stop_reason == "length":
            LOGGER.warning("TRUNCATED alias=%s model=%s max_tokens=%s — output hit the length cap "
                           "(reasoning tokens share this budget); raise max_tokens for this call",
                           alias, model, max_tokens)
    except Exception:
        LOGGER.exception("streaming failed alias=%s; falling back to non-streaming", alias)
        if not full.strip():
            return await _fallback()
    return full


async def call_model_json(
    alias: str,
    system_prompt: str,
    user_prompt: str,
    *,
    cached_prefix_text: Optional[str] = None,
    max_tokens: int = 220,
    temperature: float = 0.2,
    json_schema: Optional[Dict[str, Any]] = None,
    reasoning_effort: Optional[str] = None,
    gemini_thinking_budget: Optional[int] = None,
) -> dict:
    strict_suffix = (
        "\nReturn exactly one valid JSON object. "
        "Do not include markdown, code fences, commentary, or any text before or after the JSON."
        "\nThis is a strict parser path."
        "\nYou must submit something parseable."
        "\nIf you are unsure, still submit the best valid JSON object you can."
        "\nDo not apologize."
        "\nDo not explain your reasoning."
        "\nDo not preface the answer."
        "\nDo not add notes after the JSON."
        "\nDo not leave out required keys."
        "\nUse simple JSON strings, arrays, numbers, and booleans only."
        "\nIf a field is uncertain, fill it with your best legal value instead of omitting it."
        "\nInvalid JSON counts as failure; valid JSON is more important than style."
    )
    raw_attempts: List[str] = []
    repair_feedback = ""
    effective_temperature = 0.0 if alias == "Pro" else temperature
    if alias in {"o3", "Kimi", "GLM"}:
        # Stabilize structured JSON output for slower/long-reasoning models.
        effective_temperature = min(effective_temperature, 0.15)
    if alias == "Pro":
        # Gemini Pro thinks ~1.5k tokens even for a one-line answer and the thinking shares this
        # budget, so a 700-token vote call came back cut off mid-JSON and burned retries.
        effective_max_tokens = max(max_tokens, 4000)
    elif alias == "o3":
        effective_max_tokens = 2400
    elif alias == "GLM":
        effective_max_tokens = 3600
    elif alias == "Kimi":
        effective_max_tokens = 900
    elif alias in model_registry.SHARED_MODEL_ALIASES:
        # Reasoning tokens come out of the same budget, so the 700-token schema calls
        # (vote, partner pick, night targets) have no room left for the JSON itself.
        # Floor it: the ceiling only costs what is actually generated.
        effective_max_tokens = max(max_tokens, 1600)
    else:
        effective_max_tokens = max_tokens
    effective_reasoning_effort = reasoning_effort
    if not effective_reasoning_effort:
        if alias in {"o3", "Kimi", "GLM"}:
            # Lower effort + larger output budget gives a wider completion buffer.
            effective_reasoning_effort = "low"
    for attempt in range(5):
        LOGGER.info("JSON call attempt alias=%s attempt=%s/%s", alias, attempt + 1, 5)
        token_limit_notice = (
            f"\n\nOutput hard cap: {effective_max_tokens} tokens. "
            "If you exceed this, your JSON may be cut off and fail parsing. "
            "Keep the JSON compact but complete."
        )
        attempt_user = user_prompt + token_limit_notice
        if attempt == 1:
            attempt_user = (
                user_prompt
                + token_limit_notice
                + "\n\nYour previous reply was invalid or incomplete. "
                "Try again and return ONLY valid JSON with all required fields."
            )
        elif attempt == 2:
            last_raw = raw_attempts[-1] if raw_attempts else ""
            attempt_user = (
                user_prompt
                + token_limit_notice
                + "\n\nYour last reply was malformed. Here is the invalid output:\n"
                + last_raw[:1600]
                + "\n\nRepair it into a single valid JSON object and output ONLY that JSON."
            )
        elif attempt >= 3:
            last_raw = raw_attempts[-1] if raw_attempts else ""
            attempt_user = (
                user_prompt
                + token_limit_notice
                + "\n\nStop reasoning out loud. Stop explaining. Return the final answer as JSON only. "
                "If needed, compress your answer so it fits, but keep all required keys and legal enum values.\nMalformed output to repair:\n"
                + last_raw[:1800]
            )
        raw = await _call_model_text_once(
            alias,
            system_prompt,
            attempt_user + strict_suffix + repair_feedback,
            cached_prefix_text=cached_prefix_text,
            max_tokens=effective_max_tokens,
            temperature=effective_temperature,
            json_schema=json_schema,
            reasoning_effort=effective_reasoning_effort,
            gemini_thinking_budget=gemini_thinking_budget,
        )
        raw_attempts.append(raw)
        parsed = _extract_json_object(raw)
        if parsed and _validate_json_schema(parsed, json_schema):
            LOGGER.info("JSON call succeeded alias=%s attempt=%s/%s", alias, attempt + 1, 5)
            return parsed
        repair_feedback = "\n\nThe last response still was not parseable valid JSON for the required schema. Return JSON only."
        LOGGER.warning(
            "JSON call parse/schema failed alias=%s attempt=%s/%s raw=%s",
            alias,
            attempt + 1,
            5,
            (raw or "")[:220].replace("\n", "\\n"),
        )
    LOGGER.warning("JSON call exhausted retries alias=%s; invoking fallback repair model", alias)
    repaired = await _repair_json_with_fallback_model(
        system_prompt + strict_suffix,
        user_prompt,
        raw_attempts[-1] if raw_attempts else "",
        max_tokens=effective_max_tokens,
        json_schema=json_schema,
    )
    if repaired:
        LOGGER.warning("%s JSON repaired by fallback model", alias)
        return repaired
    raise RuntimeError(f"{alias} failed to return valid JSON after retries: {raw_attempts[-1][:400] if raw_attempts else 'empty response'}")


def fallback_discussion(game: AvalonGame, player_id: int, *, post_proposal: bool, proposed_team: Optional[List[int]] = None) -> Dict[str, Any]:
    p = game.player(player_id)
    m = game.state.mission_number
    fails = game.state.failed_missions
    successes = game.state.successful_missions
    if post_proposal and proposed_team is not None:
        team_names = [game.player(pid).name for pid in proposed_team]
        names_str = ", ".join(team_names)
        if p.role == ROLE_MERLIN:
            msg = f"I have some concerns about this team. {names_str} — I'd want to hear more from them before committing."
        elif p.alignment == ALIGNMENT_EVIL:
            msg = f"This team looks reasonable to me. I'm not seeing obvious red flags with {names_str}."
        else:
            msgs = [
                f"I'm cautiously okay with this team. {names_str} feels like a defensible pick.",
                f"Hard to say for certain, but {names_str} doesn't stand out as suspicious to me.",
                f"We've got {successes} successes and {fails} failures. I want this mission to count.",
            ]
            msg = msgs[player_id % len(msgs)]
    else:
        if p.role == ROLE_MERLIN:
            msgs = [
                f"Mission {m} — I'm paying close attention to who pushes hard and who stays quiet.",
                f"We need a reliable team. I'll be watching the proposal closely.",
                f"The score is {successes}-{fails}. We can't afford a bad pick here.",
            ]
            msg = msgs[player_id % len(msgs)]
        elif p.alignment == ALIGNMENT_EVIL:
            msgs = [
                f"I want a team that makes sense strategically, not just politically.",
                f"We're at mission {m}. I think trust needs to be earned at this point.",
                f"Anyone who's been on a failed mission should be looked at more carefully.",
            ]
            msg = msgs[player_id % len(msgs)]
        else:
            msgs = [
                f"Mission {m} — I want to know who's been consistent so far.",
                f"I'm keeping track of who I trust. This proposal matters a lot.",
                f"The failed missions are piling up. We need to be more careful with team selection.",
                f"I don't have a strong read yet, but I'm watching how people argue for certain players.",
            ]
            msg = msgs[player_id % len(msgs)]
    return {"public_message": msg}


def fallback_proposal(game: AvalonGame, leader_id: int) -> Dict[str, Any]:
    size = game.legal_team_size()
    leader = game.player(leader_id)
    if leader.alignment == ALIGNMENT_EVIL:
        evil = [i for i in game.evil_ids() if i != leader_id]
        picks = [leader_id]
        if evil:
            picks.append(evil[0])
        for pid in range(len(game.state.players)):
            if pid not in picks:
                picks.append(pid)
            if len(picks) >= size:
                break
        return {"team": picks[:size]}
    picks = [leader_id]
    for pid in range(len(game.state.players)):
        if pid not in picks:
            picks.append(pid)
        if len(picks) >= size:
            break
    return {"team": picks[:size]}


def _clean_private_note(text: Any) -> str:
    note = " ".join(str(text or "").strip().split())
    return note[:280]


def fallback_team_vote(game: AvalonGame, player_id: int, proposed_team: List[int]) -> Dict[str, Any]:
    p = game.player(player_id)
    visible_evil = set(game.evil_ids()) if p.role == ROLE_MERLIN else set(game.evil_ids()) if p.alignment == ALIGNMENT_EVIL else set()
    if p.role == ROLE_MERLIN:
        if any(pid in visible_evil for pid in proposed_team):
            return {"vote": TEAM_REJECT}
    if p.alignment == ALIGNMENT_EVIL:
        if any(pid in game.evil_ids() for pid in proposed_team):
            return {"vote": TEAM_APPROVE}
    return {"vote": TEAM_APPROVE if player_id in proposed_team else TEAM_REJECT if game.state.proposal_number_for_mission >= 4 else TEAM_APPROVE}


def fallback_assassination(game: AvalonGame, assassin_id: int) -> Dict[str, Any]:
    candidates = [p.player_id for p in game.state.players if p.player_id != assassin_id and p.alignment == ALIGNMENT_GOOD]
    target = candidates[0] if candidates else 0
    return {"target_player_id": target}


async def get_discussion_action(game: AvalonGame, player_id: int, *, post_proposal: bool, proposed_team: Optional[List[int]] = None) -> Dict[str, Any]:
    obs = game.build_observation(player_id, ["discussion"], {"post_proposal": post_proposal, "proposed_team": proposed_team or []})
    p = game.player(player_id)
    
    # Add personality/accent instructions based on the model
    personality_instruction = ""
    if p.model_alias == "Grok":
        personality_instruction = "Adopt a strong British accent with characteristic British expressions and pronunciation, like \"brilliant\", \"dodgy\", \"spot on\". "
    elif p.model_alias == "Kimi":
        personality_instruction = "Use a refined, eloquent British accent with proper British English pronunciations and formal phrasing. "
    elif p.model_alias == "Llama":
        personality_instruction = "Speak with a warm, distinctly Southern American accent using regional colloquialisms and a relaxed Southern drawl. Use phrases like \"y'all\", \"gonna\", \"fixin' to\". "
    
    system = (
        f"You are {p.name} playing Avalon as the hidden role {p.role}. "
        "You are speaking publicly to the whole table. Every word of this speech is public and visible to every player. "
        "You may deceive if strategically useful, but never claim to know hidden information you do not legally know. "
        "Remember the win condition: good is trying to reach 3 successful missions, and evil must stop that or win the assassination at the end. "
        f"{personality_instruction}"
        "Speak like a player in a live social deduction game. Keep it under 90 words. "
        "NEVER refer to players by numeric seat ID — always use their name. "
        "Output ONLY a raw JSON object with no explanation, no markdown, no code fences: {\"public_message\": \"...\"}"
    )
    user = json.dumps(obs)
    try:
        data = await call_model_json(
            p.model_alias,
            system,
            user,
            max_tokens=350,
            json_schema=_public_message_schema(500),
        )
    except Exception as exc:
        LOGGER.warning("discussion call failed for %s (%s): %s", p.name, p.model_alias, exc)
        data = fallback_discussion(game, player_id, post_proposal=post_proposal, proposed_team=proposed_team)
    if not data.get("public_message"):
        LOGGER.warning("discussion bad response for %s (%s): %s", p.name, p.model_alias, data)
    msg = str(data.get("public_message") or fallback_discussion(game, player_id, post_proposal=post_proposal, proposed_team=proposed_team)["public_message"]).strip()
    return {"public_message": msg[:500]}


async def get_postgame_reflection_action(game: AvalonGame, player_id: int) -> Dict[str, Any]:
    p = game.player(player_id)
    obs = game.build_observation(player_id, ["postgame_reflection"], {
        "final_public_summary": public_summary(game),
    })
    
    # Add personality/accent instructions based on the model
    personality_instruction = ""
    if p.model_alias == "Grok":
        personality_instruction = "Use a strong British accent with characteristic British expressions. "
    elif p.model_alias == "Kimi":
        personality_instruction = "Use a refined, eloquent British accent with proper British English. "
    elif p.model_alias == "Llama":
        personality_instruction = "Speak with a warm Southern American accent using regional colloquialisms. "
    
    system = (
        f"You are {p.name} in Avalon, and the game is over. Final roles are public now. "
        "Give a short post-game reflection in a lively classroom roast-fest style. "
        f"{personality_instruction}"
        "You may call out obviously bad decisions, contradictions, or hilarious mistakes from other players, but keep it playful rather than cruel. "
        "Be specific about what happened in this game. Two to four sentences, under 90 words total. "
        "NEVER use numeric player IDs - use names only. "
        "Output ONLY a raw JSON object with no explanation, no markdown, no code fences: {\"public_message\": \"...\"}"
    )
    try:
        data = await call_model_json(
            p.model_alias,
            system,
            json.dumps(obs),
            max_tokens=260,
            json_schema=_public_message_schema(500),
        )
    except Exception as exc:
        LOGGER.warning("postgame reflection failed for %s (%s): %s", p.name, p.model_alias, exc)
        data = {}
    msg = str(data.get("public_message") or "").strip()
    if not msg:
        result = "won" if ((p.alignment == ALIGNMENT_GOOD and game.state.winner == GOOD_WIN) or (p.alignment == ALIGNMENT_EVIL and game.state.winner == EVIL_WIN)) else "lost"
        msg = f"That game was chaos. I {result}, and somebody definitely owes the table an explanation for at least one terrible read."
    return {"public_message": msg[:500]}


async def get_proposal_action(game: AvalonGame, leader_id: int) -> Dict[str, Any]:
    obs = game.build_observation(leader_id, ["propose_team"])
    p = game.player(leader_id)
    
    # Add personality/accent instructions based on the model
    personality_instruction = ""
    if p.model_alias == "Grok":
        personality_instruction = "Write your private strategy note with British expressions and flair. "
    elif p.model_alias == "Kimi":
        personality_instruction = "Write your private strategy note in a polished, formal British style. "
    elif p.model_alias == "Llama":
        personality_instruction = "Write your private strategy note with a Southern conversational tone. "
    
    system = (
        f"You are {p.name} playing Avalon as {p.role}. It is your turn to propose a team of exactly {game.legal_team_size()} players (use their numeric player_id from the observation). "
        f"{personality_instruction}"
        "Also include a short private strategy note for the observer describing your real reasoning. This note is private and never shown to the other players. "
        "NEVER refer to players by numeric ID in speech — but the team field must be a list of integer player_ids. "
        "Output ONLY a raw JSON object with no explanation, no markdown, no code fences: "
        "{\"team\": [id, ...], \"private_strategy_note\": \"...\"}"
    )
    user = json.dumps(obs)
    try:
        data = await call_model_json(
            p.model_alias,
            system,
            user,
            max_tokens=140,
            json_schema=_proposal_schema(game.legal_team_size(), len(game.state.players)),
        )
    except Exception as exc:
        LOGGER.warning("proposal call failed for %s (%s): %s", p.name, p.model_alias, exc)
        data = fallback_proposal(game, leader_id)
    team = data.get("team")
    if not isinstance(team, list):
        team = fallback_proposal(game, leader_id)["team"]
    clean: List[int] = []
    for item in team:
        try:
            pid = int(item)
        except Exception:
            continue
        if 0 <= pid < len(game.state.players) and pid not in clean:
            clean.append(pid)
        if len(clean) >= game.legal_team_size():
            break
    if len(clean) != game.legal_team_size():
        clean = fallback_proposal(game, leader_id)["team"]
    return {"team": clean, "private_strategy_note": _clean_private_note(data.get("private_strategy_note"))}


async def get_vote_with_statement(game: AvalonGame, player_id: int, proposed_team: List[int], votes_so_far: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    """Returns {"spoken": "<reasoning>. APPROVE.", "vote": "APPROVE"} in one LLM call."""
    p = game.player(player_id)
    team_names = ", ".join(game.player(pid).name for pid in proposed_team)
    votes_so_far = votes_so_far or {}
    approve_count = sum(1 for v in votes_so_far.values() if v == TEAM_APPROVE)
    reject_count = sum(1 for v in votes_so_far.values() if v == TEAM_REJECT)
    players_after = max(0, len(game.state.players) - len(votes_so_far) - 1)
    leader_name = game.player(game.state.leader_index).name
    obs = game.build_observation(player_id, ["vote_on_team"], {
        "proposed_team": proposed_team,
        "votes_so_far": {game.player(pid).name: vote for pid, vote in votes_so_far.items()},
        "approve_count_so_far": approve_count,
        "reject_count_so_far": reject_count,
        "players_after_you": players_after,
        "leader_name": leader_name,
    })
    system = (
        f"You are {p.name} in Avalon as {p.role}. Vote on the proposed team ({team_names}). "
        "Your statement will be spoken publicly to the entire table, so do not reveal private role information or claim knowledge you do not legally have. "
        f"The current leader is {leader_name}. {approve_count} approvals and {reject_count} rejections have already been revealed before your turn. "
        f"There are {players_after} players voting after you. Use that context strategically. "
        "Remember the stakes: if good reaches 3 successful missions, evil is in serious danger, so do not passively allow strong teams through without a reason. "
        "Also include a short private strategy note for the observer describing your real reasoning. This note is private and never shown to the other players. "
        "You may spend one or two short sentences trying to influence the players after you before stating your vote. "
        "Be persuasive when it helps, not artificially terse. Keep the whole statement under 45 words. "
        "You may be strategic or deceptive. NEVER use numeric player IDs - use names only. "
        "Output ONLY a raw JSON object: {\"statement\": \"<reasoning>\", \"vote\": \"APPROVE\", \"private_strategy_note\": \"...\"}"
    )
    try:
        data = await call_model_json(
            p.model_alias,
            system,
            json.dumps(obs),
            max_tokens=220,
            json_schema=_team_vote_schema(),
        )
        stmt = str(data.get("statement") or "").strip().rstrip(".")
        vote = str(data.get("vote") or "").strip().upper()
        if vote not in {TEAM_APPROVE, TEAM_REJECT}:
            vote = fallback_team_vote(game, player_id, proposed_team)["vote"]
        if stmt:
            return {
                "spoken": f"{stmt}. {vote}.",
                "vote": vote,
                "private_strategy_note": _clean_private_note(data.get("private_strategy_note")),
            }
    except Exception as exc:
        LOGGER.warning("vote+statement failed for %s: %s", p.name, exc)
    vote = fallback_team_vote(game, player_id, proposed_team)["vote"]
    team_names_list = [game.player(pid).name for pid in proposed_team]
    fallback_stmts = [
        "I think this team deserves a fair shot",
        "I'm not fully convinced by this lineup",
        "The mission depends on who we trust",
        f"I'll back my read on {team_names_list[0] if team_names_list else 'this team'}",
    ]
    stmt = fallback_stmts[player_id % len(fallback_stmts)]
    return {"spoken": f"{stmt}. {vote}.", "vote": vote, "private_strategy_note": ""}


_MISSION_FALLBACK_STATEMENTS = [
    "I'll give everything I've got out there.",
    "Let's make this mission count.",
    "I'm ready — let's do this.",
    "We have to get this right.",
    "I'll do what needs to be done.",
    "Counting on everyone to pull through.",
    "Time to prove ourselves.",
]

async def get_mission_vote_action(game: AvalonGame, player_id: int, proposed_team: List[int]) -> Dict[str, Any]:
    """Each mission-team member says a public statement. Vote is determined by alignment only."""
    obs = game.build_observation(player_id, ["vote_on_mission"], {"proposed_team": proposed_team})
    p = game.player(player_id)
    vote = MISSION_SUCCESS if p.alignment == ALIGNMENT_GOOD else MISSION_FAIL
    if p.alignment == ALIGNMENT_GOOD:
        system = (
            f"You are {p.name} in Avalon as {p.role}. You are on the mission team. "
            "Say ONE sentence publicly about going on this mission. This sentence is public to the whole table. Do not mention roles or any private information. "
            "Remember: good is trying to reach 3 successful missions. "
            "Also include a short private strategy note for the observer describing your real reasoning. This note is private and never shown to the other players. "
            "Output ONLY a raw JSON object: {\"statement\": \"<one public sentence>\", \"private_strategy_note\": \"...\"}"
        )
    else:
        system = (
            f"You are {p.name} in Avalon as {p.role}. You are secretly sabotaging this mission. "
            "Say ONE sentence publicly that sounds loyal but subtly hints at doubt or tension. This sentence is public to the whole table. Do not reveal your role or any private information. "
            "Remember: if good gets 3 successful missions, evil is one mistake from losing unless the Assassin can recover it, so do not treat a passing mission casually. "
            "Also include a short private strategy note for the observer describing your real reasoning. This note is private and never shown to the other players. "
            "Output ONLY a raw JSON object: {\"statement\": \"<one public sentence>\", \"private_strategy_note\": \"...\"}"
        )
    try:
        data = await call_model_json(
            p.model_alias,
            system,
            json.dumps(obs),
            max_tokens=120,
            json_schema=_mission_statement_schema(),
        )
        statement = str(data.get("statement") or "").strip()
        private_note = _clean_private_note(data.get("private_strategy_note"))
    except Exception as exc:
        LOGGER.warning("mission statement call failed for %s (%s): %s", p.name, p.model_alias, exc)
        statement = ""
        private_note = ""
    if not statement:
        statement = _MISSION_FALLBACK_STATEMENTS[player_id % len(_MISSION_FALLBACK_STATEMENTS)]
    return {"vote": vote, "statement": statement, "private_strategy_note": private_note}


async def get_assassination_action(game: AvalonGame, assassin_id: int) -> Dict[str, Any]:
    obs = game.build_observation(assassin_id, ["guess_merlin"])
    p = game.player(assassin_id)
    system = (
        f"You are {p.name} in Avalon as the Assassin. Good has completed 3 missions. "
        "Guess Merlin. Also include a short private strategy note for the observer describing your real reasoning. "
        "This note is private and never shown to the other players. Return STRICT JSON with target_player_id and private_strategy_note."
    )
    try:
        data = await call_model_json(
            p.model_alias,
            system,
            json.dumps(obs),
            max_tokens=80,
            json_schema=_assassination_schema(len(game.state.players)),
        )
    except Exception as exc:
        LOGGER.warning("assassination call failed for %s (%s): %s", p.name, p.model_alias, exc)
        data = fallback_assassination(game, assassin_id)
    try:
        target = int(data.get("target_player_id"))
    except Exception:
        target = fallback_assassination(game, assassin_id)["target_player_id"]
    if target < 0 or target >= len(game.state.players) or target == assassin_id:
        target = fallback_assassination(game, assassin_id)["target_player_id"]
    return {"target_player_id": target, "private_strategy_note": _clean_private_note(data.get("private_strategy_note"))}


def public_summary(game: AvalonGame) -> Dict[str, Any]:
    players = []
    for p in game.state.players:
        item = {
            "player_id": public_player_id(p.name),
            "seat_index": p.player_id,
            "name": p.name,
            "full_id": model_full_name(p.model_alias),
            "model_family": model_family(p.model_alias),
            "model": p.model_alias,
        }
        item["role"] = p.role
        item["alignment"] = p.alignment
        players.append(item)
    return {
        "mission_number": game.state.mission_number,
        "proposal_number_for_mission": game.state.proposal_number_for_mission,
        "leader_id": game.state.leader_index,
        "successful_missions": game.state.successful_missions,
        "failed_missions": game.state.failed_missions,
        "consecutive_rejections": game.state.consecutive_rejections,
        "game_over": game.state.game_over,
        "winner": game.state.winner,
        "assassin_guess": game.state.assassin_guess,
        "players": players,
        "mission_history": game._public_mission_history(),
        "proposal_history": [asdict(p) for p in game.state.proposal_history],
        "public_log": list(game.state.public_log),
    }


async def run_avalon_game(
    seat_models: List[str],
    seed: int,
    *,
    on_public_message: Callable[[str, str], Any],
    on_private_thought: Callable[[str, str], Any],
    on_system_message: Callable[[str], Any],
    on_status: Callable[[Dict[str, str], Dict[str, float], str], Any],
) -> Dict[str, Any]:
    game = AvalonGame(seat_models=seat_models, seed=seed)
    status_since = {p.name: 0.0 for p in game.state.players}
    statuses = {p.name: "idle" for p in game.state.players}
    _game_ctx: Dict[str, Any] = {
        "leader_name": "",
        "current_team": [],
        "last_votes": {},
        "players": [{
            "player_id": public_player_id(p.name),
            "seat_index": p.player_id,
            "name": p.name,
            "full_id": model_full_name(p.model_alias),
            "model_family": model_family(p.model_alias),
            "role": p.role,
            "alignment": p.alignment,
        } for p in game.state.players],
        "discussion_end_time": 0.0,
    }

    async def set_status(player_id: Optional[int], status: str, phase: str) -> None:
        now = __import__('time').time()
        game.state.current_phase = phase
        for p in game.state.players:
            statuses[p.name] = "idle"
        if player_id is not None:
            statuses[game.player(player_id).name] = status
            status_since[game.player(player_id).name] = now
        _game_ctx["leader_name"] = game.player(game.state.leader_index).name
        await on_status(dict(statuses), dict(status_since), phase,
                        leader_name=_game_ctx["leader_name"],
                        current_team=list(_game_ctx["current_team"]),
                        last_votes=dict(_game_ctx["last_votes"]),
                        players=list(_game_ctx["players"]),
                        discussion_end_time=_game_ctx["discussion_end_time"],
                        public_state=public_summary(game))

    async def emit_private_thought(player_id: int, note: str) -> None:
        cleaned = _clean_private_note(note)
        if not cleaned:
            return
        game.state.internal_log.append({
            "phase": game.state.current_phase,
            "player_id": player_id,
            "player_name": game.player(player_id).name,
            "private_strategy_note": cleaned,
        })
        await set_status(player_id, "thought", game.state.current_phase)
        await on_private_thought(game.player(player_id).name, cleaned)

    async def speak_all(post_proposal: bool, proposed_team: Optional[List[int]] = None) -> None:
        phase = PHASE_DISCUSSION_POST if post_proposal else PHASE_DISCUSSION_PRE
        end_time = time.time() + 180.0
        _game_ctx["discussion_end_time"] = end_time
        pool: List[int] = []
        prefetch_task: Optional[asyncio.Task] = None
        prefetch_pid: Optional[int] = None

        while time.time() < end_time:
            if not pool:
                pool = list(range(len(game.state.players)))
                random.shuffle(pool)
                # New pool order — any pending prefetch is now stale
                if prefetch_task and not prefetch_task.done():
                    prefetch_task.cancel()
                prefetch_task = None
                prefetch_pid = None

            pid = pool.pop()
            await set_status(pid, "thinking", phase)

            # Use prefetched action if it matches this player
            if prefetch_pid == pid and prefetch_task is not None:
                try:
                    action = await prefetch_task
                except Exception:
                    action = await get_discussion_action(game, pid, post_proposal=post_proposal, proposed_team=proposed_team)
            else:
                if prefetch_task and not prefetch_task.done():
                    prefetch_task.cancel()
                action = await get_discussion_action(game, pid, post_proposal=post_proposal, proposed_team=proposed_team)
            prefetch_task = None
            prefetch_pid = None

            msg = game.append_public_message(pid, action["public_message"], "discussion")

            # Start prefetching the next player's response while TTS plays
            if pool and time.time() < end_time - 5:
                prefetch_pid = pool[-1]  # peek without popping
                prefetch_task = asyncio.create_task(
                    get_discussion_action(game, pool[-1], post_proposal=post_proposal, proposed_team=proposed_team)
                )

            await set_status(pid, "talking", phase)
            await on_public_message(game.player(pid).name, msg.content)

        if prefetch_task and not prefetch_task.done():
            prefetch_task.cancel()

    while not game.state.game_over:
        await on_system_message(
            f"Mission {game.state.mission_number}, proposal {game.state.proposal_number_for_mission}. "
            f"Leader: {game.player(game.state.leader_index).name}. Team size: {game.legal_team_size()}. Fails needed: {game.fail_threshold()}."
        )
        _game_ctx["current_team"] = []
        _game_ctx["last_votes"] = {}
        await speak_all(post_proposal=False)
        leader_id = game.state.leader_index
        await set_status(leader_id, "proposing", PHASE_PROPOSAL)
        proposal = await get_proposal_action(game, leader_id)
        if game.state.mission_number >= 3 or game.state.proposal_number_for_mission >= 3:
            await emit_private_thought(leader_id, proposal.get("private_strategy_note", ""))
        team = proposal["team"]
        _game_ctx["current_team"] = [game.player(pid).name for pid in team]
        await on_system_message(f"{game.player(leader_id).name} proposes team: {', '.join(game.player(pid).name for pid in team)}.")

        team_votes: Dict[int, str] = {}
        _game_ctx["discussion_end_time"] = 0.0
        prefetch_task: Optional[asyncio.Task] = None
        prefetch_pid: Optional[int] = None
        player_count = len(game.state.players)
        vote_order = [(leader_id + i) % player_count for i in range(player_count)]
        for idx, pid in enumerate(vote_order):
            await set_status(pid, "thinking", PHASE_TEAM_VOTE)

            # Use prefetched combined vote+statement if ready
            if prefetch_task is not None and prefetch_pid == pid:
                try:
                    result = await prefetch_task
                except Exception:
                    result = await get_vote_with_statement(game, pid, team, team_votes)
            else:
                if prefetch_task and not prefetch_task.done():
                    prefetch_task.cancel()
                result = await get_vote_with_statement(game, pid, team, team_votes)
            prefetch_task = None
            prefetch_pid = None

            spoken = result["spoken"]
            vote = result["vote"]
            if pid == leader_id or game.state.mission_number >= 4 or game.state.proposal_number_for_mission >= 4:
                await emit_private_thought(pid, result.get("private_strategy_note", ""))
            msg = game.append_public_message(pid, spoken, "vote_statement")

            # Prefetch next player's combined vote+statement while TTS plays
            if idx + 1 < len(vote_order):
                next_pid = vote_order[idx + 1]
                prefetch_pid = next_pid
                prefetch_task = asyncio.create_task(get_vote_with_statement(game, next_pid, team, dict(team_votes)))

            await set_status(pid, "talking", PHASE_TEAM_VOTE)
            await on_public_message(game.player(pid).name, msg.content)

            await set_status(pid, "voting", PHASE_TEAM_VOTE)
            team_votes[pid] = vote
            _game_ctx["last_votes"] = {game.player(p).name: v for p, v in team_votes.items()}
        approvals = sum(1 for v in team_votes.values() if v == TEAM_APPROVE)
        approved = approvals >= (player_count // 2 + 1)
        game.record_proposal(team, team_votes, approved)
        await on_system_message(
            "Team vote: " + ", ".join(f"{game.player(pid).name}={team_votes[pid]}" for pid in range(player_count))
            + (". Proposal approved." if approved else ". Proposal rejected.")
        )
        game.rotate_leader()

        if not approved:
            game.state.consecutive_rejections += 1
            if game.state.consecutive_rejections >= MAX_REJECTIONS:
                game.state.game_over = True
                game.state.winner = EVIL_WIN
                await on_system_message("Five proposals were rejected in a row. Evil wins immediately.")
                break
            game.state.proposal_number_for_mission += 1
            continue

        game.state.consecutive_rejections = 0
        mission_cards: Dict[int, str] = {}
        for pid in team:
            await set_status(pid, "thinking", PHASE_MISSION_VOTE)
            mv = await get_mission_vote_action(game, pid, team)
            if game.state.mission_number >= 4 or game.player(pid).alignment == ALIGNMENT_EVIL:
                await emit_private_thought(pid, mv.get("private_strategy_note", ""))
            mission_cards[pid] = mv["vote"]
            if mv.get("statement"):
                msg = game.append_public_message(pid, mv["statement"], "mission_statement")
                await set_status(pid, "talking", PHASE_MISSION_VOTE)
                await on_public_message(game.player(pid).name, msg.content)
        rec = game.record_mission(leader_id, team, team_votes, mission_cards)
        await on_system_message(
            f"Mission {rec.mission_number} result: {'SUCCESS' if rec.mission_succeeded else 'FAIL'} "
            f"with {rec.fail_count} fail card(s)."
        )
        if game.state.failed_missions >= 3:
            game.state.game_over = True
            game.state.winner = EVIL_WIN
            await on_system_message("Evil has failed three missions and wins the game.")
            break
        if game.state.successful_missions >= 3:
            assassin_id = next(p.player_id for p in game.state.players if p.role == ROLE_ASSASSIN)
            await set_status(assassin_id, "assassinating", PHASE_ASSASSINATION)
            guess = await get_assassination_action(game, assassin_id)
            await emit_private_thought(assassin_id, guess.get("private_strategy_note", ""))
            target = int(guess["target_player_id"])
            game.state.assassin_guess = target
            await on_system_message(f"The Assassin targets {game.player(target).name}.")
            if target == game.state.merlin_id:
                game.state.game_over = True
                game.state.winner = EVIL_WIN
                await on_system_message("The Assassin found Merlin. Evil steals the win.")
            else:
                game.state.game_over = True
                game.state.winner = GOOD_WIN
                await on_system_message("The Assassin missed Merlin. Good wins.")
            break
        game.state.mission_number += 1
        game.state.proposal_number_for_mission = 1

    game.state.current_phase = PHASE_GAME_OVER
    await set_status(None, "idle", PHASE_GAME_OVER)
    role_line = ", ".join(f"{p.name}={p.role}" for p in game.state.players)
    await on_system_message(f"Final roles: {role_line}.")
    await on_system_message("Post-game roast fest: everyone gets one last turn to reflect on the game and call out the wildest mistakes.")
    for pid in range(len(game.state.players)):
        await set_status(pid, "talking", PHASE_POSTGAME)
        reflection = await get_postgame_reflection_action(game, pid)
        msg = game.append_public_message(pid, reflection["public_message"], "postgame_reflection")
        await on_public_message(game.player(pid).name, msg.content)
    return public_summary(game)
