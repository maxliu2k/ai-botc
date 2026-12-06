"""Model routing registry.

Maps the short aliases used throughout the arena ("Opus", "Kimi", "Sol") to
concrete provider model IDs, and records which provider each alias routes to.

This module was extracted from the multi-mode arena's ``agents.py``. That file
was ~148KB and mostly seminar-orchestration machinery (turn taking, live
reaction cycles, chapter selection) that the Clocktower arena never touched --
it used exactly four names from it, all of them tables. Those tables are below;
nothing else came across.

Provider routing, in the order ``avalon._call_one`` checks it:

* ``OPENROUTER_ONLY_AGENT_NAMES`` -- must go through OpenRouter. Calling one of
  these without an OpenRouter key raises rather than silently falling back.
* ``ANTHROPIC_AGENT_NAMES`` / ``GEMINI_AGENT_NAMES`` -- may use a first-party
  key when one is present.
* Everything else -- OpenAI-compatible.

``DEFAULT_AGENT_MODELS`` holds first-party IDs where a first-party path exists;
``OPENROUTER_AGENT_MODELS`` holds the OpenRouter slug for the same alias. The
two differ per alias (e.g. "Opus" is ``claude-opus-5-5`` first-party but
``anthropic/claude-opus-5.5`` on OpenRouter), so they are kept as separate tables
rather than derived from one another.
"""

from __future__ import annotations

import os

DEFAULT_AGENT_MODELS = {
    # --- Current official roster (aliases used by the BOTC arena) ---
    "Sol": "openai/gpt-6.2-sol",
    "Terra": "openai/gpt-6.1-terra",
    "Sonnet": "claude-sonnet-5-5",
    "Opus": "claude-opus-5-5",
    "Fable": "anthropic/claude-fable-5.2",
    "Flash": "gemini-3.8-flash",
    "Pro": "gemini-3.1-pro-preview",
    "DeepSeek": "deepseek/deepseek-v4-pro-0813",
    "Kimi": "moonshotai/kimi-k3.1-pro",
    "GLM": "z-ai/glm-5.3",
    "Grok": "x-ai/grok-4.7",
    "Spark": "meta/muse-spark-1.3",
    "Astra": "openai/gpt-6.2-astra",
    "Wonder": "meta/muse-wonder",
    "Qwen": "qwen/qwen4-max",
    # --- Legacy aliases (retained: seats can still be dealt these by name) ---
    "GPT-4o": "gpt-4o",
    "GPT-5.4": "gpt-5.4",
    "o3": "o3",
    "Haiku": "claude-haiku-4-5-20251001",
    "Llama": "meta-llama/llama-4-maverick",
}

OPENROUTER_AGENT_MODELS = {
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
    "GPT-4o": "openai/gpt-4o",
    "GPT-5.4": "openai/gpt-5.4",
    "o3": "openai/o3",
    "Haiku": "anthropic/claude-haiku-4.5",
    "Llama": "meta-llama/llama-4-maverick",
}

AGENT_NAMES = list(DEFAULT_AGENT_MODELS.keys())

OPENROUTER_ONLY_AGENT_NAMES = {
    "Astra",
    "Wonder",
    "Qwen",
    "Sol",
    "Spark",
    "Terra",
    "Fable",
    "Grok",
    "Kimi",
    "DeepSeek",
    "Llama",
    "GLM",
}

ANTHROPIC_AGENT_NAMES = {
    "Haiku",
    "Sonnet",
    "Opus",
}

GEMINI_AGENT_NAMES = {
    "Flash",
    "Pro",
}


# ---------------------------------------------------------------------------
# The rainbow table -- eight seats, one model, via OpenRouter
# ---------------------------------------------------------------------------
# All eight run the SAME model. Running one model eight times rather than eight
# different ones is the point: it isolates persona and private information as the
# only things that differ between seats.
#
# They were briefly wired to a local Ollama instance. That worked, but the
# arithmetic did not: a ~5k-token belief grimoire at the single-digit tokens/sec
# an integrated GPU manages is roughly twenty minutes, so a day cycle ran into
# hours. OpenRouter returns in seconds for cents a game. The model was Qwen3.8
# Flash until 2026-12 and is now Meta's Muse Spark 1.3 Contributor ($0.10/M in,
# $0.20/M out): about $0.0005 a call, $0.16 for 315 calls in a real game.
#
# The seats are named for colours so the models address each other as "Blue" or
# "Magenta" rather than by a model name identical for all eight. Each carries a
# distinct persona: with the same weights, prompt and temperature, eight seats
# converge on near-identical phrasing and their bluffs become trivially
# spottable. The persona is the only thing making them play like different
# people. (The idea is CoolPuzzler's; an earlier version used bare Q1..Q8.)
#
# Personas describe HOW a seat argues, never WHAT it knows and never its
# alignment -- the game deals that. A persona that leaked team information would
# hand the table a free read.
RAINBOW_MODEL = os.environ.get("BOTC_RAINBOW_MODEL", "meta/muse-spark-1.3-contributor")

# colour: the seat's identity everywhere -- avatar tile, nametag, logo.
RAINBOW_IDENTITIES: Dict[str, Dict[str, str]] = {
    "Red": {
        "color": "#e6314a",
        "voice": "Adam",
        "pronoun": "he",
        "personality": "You are blunt and forward. You push for a decision rather than "
                       "letting a day drift, and you say plainly who you suspect and why.",
    },
    "Orange": {
        "color": "#ef7f1a",
        "voice": "Jessica",
        "pronoun": "she",
        "personality": "You are sociable and funny. You build a small circle of trust in private, "
                       "you're generous with jokes, and you're slow to accuse anyone.",
    },
    "Yellow": {
        "color": "#e3c317",
        "voice": "Laura",
        "pronoun": "she",
        "personality": "You are cheerful and chatty, and you remember exactly what everyone "
                       "claimed; you bring up old contradictions at awkward moments.",
    },
    "Green": {
        "color": "#3aad4e",
        "voice": "Brian",
        "pronoun": "he",
        "personality": "You are steady and evidence-driven. You weigh what has actually been "
                       "shown over what sounds convincing, and you resist bandwagons.",
    },
    "Cyan": {
        "color": "#17aebc",
        "voice": "Alice",
        "pronoun": "she",
        "personality": "You are the table's theorist. You think out loud about which setups "
                       "fit what's been claimed (Outsider counts, which Minion could explain a "
                       "result) rather than grilling people.",
    },
    "Blue": {
        "color": "#3070d4",
        "voice": "Daniel",
        "pronoun": "he",
        "personality": "You are cautious. You keep your information close, share it privately "
                       "with people you trust, and say little in public until it matters.",
    },
    "Purple": {
        "color": "#8b3fd4",
        "voice": "Lily",
        "pronoun": "she",
        "personality": "You are quiet and watchful. You speak rarely and briefly, but when you "
                       "do you commit hard to a read and defend it.",
    },
    "Magenta": {
        "color": "#d6339c",
        "voice": "Callum",
        "pronoun": "he",
        "personality": "You are contrarian and provocative. You argue the unpopular position to "
                       "see who folds under pressure, and you distrust easy consensus.",
    },
}
RAINBOW_AGENT_NAMES = set(RAINBOW_IDENTITIES)
RAINBOW_MODEL_BY_ALIAS = {a: RAINBOW_MODEL for a in RAINBOW_IDENTITIES}
SHARED_MODEL_ALIASES = set(RAINBOW_AGENT_NAMES)
SHARED_MODEL_BY_ALIAS = {a: RAINBOW_MODEL for a in SHARED_MODEL_ALIASES}


def seat_personality(alias: str) -> str:
    """Persona line for a rainbow seat; empty string for every other alias."""
    return RAINBOW_IDENTITIES.get(alias, {}).get("personality", "")


def seat_voice(alias: str) -> str:
    """First name of the ElevenLabs premade voice for a colour seat (e.g. "Adam"), or ""."""
    return RAINBOW_IDENTITIES.get(alias, {}).get("voice", "")


def seat_color(alias: str) -> str:
    """Rainbow hex for a seat; empty string for every other alias."""
    return RAINBOW_IDENTITIES.get(alias, {}).get("color", "")


# Registered in every routing table so the aliases resolve like any cloud seat.
DEFAULT_AGENT_MODELS.update(SHARED_MODEL_BY_ALIAS)
OPENROUTER_AGENT_MODELS.update(SHARED_MODEL_BY_ALIAS)
# OpenRouter-only: there is no first-party path for these, so a missing key must
# raise rather than quietly fall through to some other provider.
OPENROUTER_ONLY_AGENT_NAMES |= SHARED_MODEL_ALIASES
AGENT_NAMES = list(DEFAULT_AGENT_MODELS.keys())
