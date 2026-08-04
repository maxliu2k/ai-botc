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
