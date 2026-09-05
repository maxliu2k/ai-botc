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
two differ per alias (e.g. "Opus" is ``claude-opus-5`` first-party but
``anthropic/claude-opus-5`` on OpenRouter), so they are kept as separate tables
rather than derived from one another.
"""

from __future__ import annotations

import os

DEFAULT_AGENT_MODELS = {
    # --- Current official roster (aliases used by the BOTC arena) ---
    "Sol": "openai/gpt-5.6-sol",
    "Terra": "openai/gpt-5.6-terra",
    "Sonnet": "claude-sonnet-5",
    "Opus": "claude-opus-5",
    "Fable": "anthropic/claude-fable-5",
    "Flash": "gemini-3.6-flash",
    "Pro": "gemini-3.1-pro-preview",
    "DeepSeek": "deepseek/deepseek-v4-pro",
    "Kimi": "moonshotai/kimi-k3",
    "GLM": "z-ai/glm-5.2",
    "Grok": "x-ai/grok-4.5",
    "Spark": "meta/muse-spark-1.1",
    # --- Legacy aliases (retained: seats can still be dealt these by name) ---
    "GPT-4o": "gpt-4o",
    "GPT-5.4": "gpt-5.4",
    "o3": "o3",
    "Haiku": "claude-haiku-4-5-20251001",
    "Llama": "meta-llama/llama-4-maverick",
}

OPENROUTER_AGENT_MODELS = {
    "Sol": "openai/gpt-5.6-sol",
    "Terra": "openai/gpt-5.6-terra",
    "Sonnet": "anthropic/claude-sonnet-5",
    "Opus": "anthropic/claude-opus-5",
    "Fable": "anthropic/claude-fable-5",
    "Flash": "google/gemini-3.6-flash",
    "Pro": "google/gemini-3.1-pro-preview",
    "DeepSeek": "deepseek/deepseek-v4-pro",
    "Kimi": "moonshotai/kimi-k3",
    "GLM": "z-ai/glm-5.2",
    "Grok": "x-ai/grok-4.5",
    "Spark": "meta/muse-spark-1.1",
    "GPT-4o": "openai/gpt-4o",
    "GPT-5.4": "openai/gpt-5.4",
    "o3": "openai/o3",
    "Haiku": "anthropic/claude-haiku-4.5",
    "Llama": "meta-llama/llama-4-maverick",
}

AGENT_NAMES = list(DEFAULT_AGENT_MODELS.keys())

OPENROUTER_ONLY_AGENT_NAMES = {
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
# Local models (Ollama) -- the rainbow table
# ---------------------------------------------------------------------------
# Eight seats, all running the SAME local model. Duplicating one model is what
# makes local play viable on modest hardware: the weights load once and stay
# resident instead of Ollama swapping a multi-GB file between every turn.
#
# The seats are named for colours, so models address each other as "Blue" or
# "Magenta" rather than by a model name that is identical for all eight. Each
# carries a distinct persona: with the same weights, the same prompt, and the
# same temperature, eight seats converge on near-identical phrasing and their
# bluffs become trivially spottable. The persona is the only thing making them
# behave like different players. (Credit to CoolPuzzler's PR for the idea --
# an earlier version of this file used bare Q1..Q8 with nothing to tell them
# apart.)
#
# Personas describe HOW a seat argues, never WHAT it knows and never its
# alignment -- the game deals that. A persona that leaked team information
# would hand the table a free read.
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
LOCAL_MODEL_ID = os.environ.get("BOTC_LOCAL_MODEL", "qwen3.5:9b")

# Generous: a belief grimoire on CPU can legitimately run past ten minutes, and
# the SDK default (600s) would abort a call that was going to succeed.
LOCAL_TIMEOUT = float(os.environ.get("BOTC_LOCAL_TIMEOUT", "1800"))

# A local model cannot spend the token budgets sized for a frontier model: a
# 4,400-token ceiling on a CPU at single-digit tokens/sec is a twenty-minute
# call. Requests above this are clamped. (Ported from CoolPuzzler's PR.)
LOCAL_MAX_OUTPUT_TOKENS = int(os.environ.get("BOTC_LOCAL_MAX_TOKENS", "1200"))

# colour: the seat's identity everywhere -- avatar tile, logo tint, nametag.
LOCAL_IDENTITIES: Dict[str, Dict[str, str]] = {
    "Red": {
        "color": "#e6314a",
        "personality": "You are blunt and forward. You push for a decision rather than "
                       "letting a day drift, and you say plainly who you suspect and why.",
    },
    "Orange": {
        "color": "#ef7f1a",
        "personality": "You are warm and talkative. You draw quiet players out with direct "
                       "questions and you notice who is avoiding being pinned down.",
    },
    "Yellow": {
        "color": "#e3c317",
        "personality": "You are cheerful and a little scattered, but you remember exactly what "
                       "people claimed and you bring up old contradictions at awkward moments.",
    },
    "Green": {
        "color": "#3aad4e",
        "personality": "You are steady and evidence-driven. You weigh what has actually been "
                       "shown over what sounds convincing, and you resist bandwagons.",
    },
    "Cyan": {
        "color": "#17aebc",
        "personality": "You are precise and a little cold. You reason out loud in clear steps "
                       "and you ask for specifics whenever someone is vague.",
    },
    "Blue": {
        "color": "#3070d4",
        "personality": "You are calm and organised. You summarise the table's state, keep track "
                       "of who has not spoken, and try to structure the day.",
    },
    "Purple": {
        "color": "#8b3fd4",
        "personality": "You are quiet and watchful. You speak rarely and briefly, but when you "
                       "do you commit hard to a read and defend it.",
    },
    "Magenta": {
        "color": "#d6339c",
        "personality": "You are contrarian and provocative. You argue the unpopular position to "
                       "see who folds under pressure, and you distrust easy consensus.",
    },
}

LOCAL_AGENT_NAMES = set(LOCAL_IDENTITIES)
LOCAL_MODEL_BY_ALIAS = {a: LOCAL_MODEL_ID for a in LOCAL_IDENTITIES}


def local_personality(alias: str) -> str:
    """Persona line for a local seat; empty string for cloud aliases."""
    return LOCAL_IDENTITIES.get(alias, {}).get("personality", "")


def local_color(alias: str) -> str:
    """Rainbow hex for a local seat; empty string for cloud aliases."""
    return LOCAL_IDENTITIES.get(alias, {}).get("color", "")


# Registered here too so DEFAULT_AGENT_MODELS[alias] resolves for local seats.
DEFAULT_AGENT_MODELS.update(LOCAL_MODEL_BY_ALIAS)
AGENT_NAMES = list(DEFAULT_AGENT_MODELS.keys())
