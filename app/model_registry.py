"""
Model routing registry.

There are two completely separate identity tables:

    default
        Cloud/provider identities such as Opus, Flash, Kimi, etc.

    local
        Fictional player identities such as Atlas, Cinder, Iris, etc.
        Multiple identities may intentionally point to the same underlying
        LM Studio model.

The active preset is selected with:

    --preset default
    --preset local
    --local

or through AGENT_MODEL_PRESET.

IMPORTANT:
    An identity is NOT necessarily a model.

For example, in local mode:

    Atlas  -> bonsai-27b
    Cinder -> bonsai-27b
    Iris   -> bonsai-27b

Atlas and Cinder remain separate players/personas, while LM Studio runs the
same underlying model for both.
"""

from __future__ import annotations

import os
from typing import Dict, Optional


# ==========================================================================
# Presets
# ==========================================================================

PRESET_DEFAULT = "default"
PRESET_LOCAL = "local"

VALID_PRESETS = {
    PRESET_DEFAULT,
    PRESET_LOCAL,
}


ACTIVE_PRESET = os.environ.get(
    "AGENT_MODEL_PRESET",
    PRESET_DEFAULT,
).strip().lower()

if ACTIVE_PRESET not in VALID_PRESETS:
    ACTIVE_PRESET = PRESET_DEFAULT


def normalize_preset(preset: Optional[str]) -> str:
    value = str(preset or PRESET_DEFAULT).strip().lower()

    if value not in VALID_PRESETS:
        raise ValueError(
            f"Unknown agent model preset {value!r}. "
            f"Valid presets: {', '.join(sorted(VALID_PRESETS))}"
        )

    return value


def set_preset(preset: str) -> str:
    global ACTIVE_PRESET
    ACTIVE_PRESET = normalize_preset(preset)
    return ACTIVE_PRESET


def get_preset() -> str:
    return ACTIVE_PRESET


# ==========================================================================
# DEFAULT IDENTITY TABLE
# ==========================================================================

DEFAULT_IDENTITIES: Dict[str, Dict[str, str]] = {
    "Sol": {
        "display_name": "GPT-5.6 Sol",
        "model": "openai/gpt-5.6-sol",
        "family": "OpenAI GPT",
        "personality": "",
    },
    "Terra": {
        "display_name": "GPT-5.6 Terra",
        "model": "openai/gpt-5.6-terra",
        "family": "OpenAI GPT",
        "personality": "",
    },
    "Sonnet": {
        "display_name": "Claude Sonnet 5",
        "model": "anthropic/claude-sonnet-5",
        "family": "Anthropic Claude",
        "personality": "",
    },
    "Opus": {
        "display_name": "Claude Opus 5",
        "model": "anthropic/claude-opus-5",
        "family": "Anthropic Claude",
        "personality": "",
    },
    "Fable": {
        "display_name": "Claude Fable 5",
        "model": "anthropic/claude-fable-5",
        "family": "Anthropic Claude",
        "personality": "",
    },
    "Flash": {
        "display_name": "Gemini 3.6 Flash",
        "model": "google/gemini-3.6-flash",
        "family": "Google Gemini",
        "personality": "",
    },
    "Pro": {
        "display_name": "Gemini 3.1 Pro (Preview)",
        "model": "google/gemini-3.1-pro-preview",
        "family": "Google Gemini",
        "personality": "",
    },
    "DeepSeek": {
        "display_name": "DeepSeek V4 Pro",
        "model": "deepseek/deepseek-v4-pro",
        "family": "DeepSeek",
        "personality": "",
    },
    "Kimi": {
        "display_name": "Kimi K3",
        "model": "moonshotai/kimi-k3",
        "family": "MoonshotAI Kimi",
        "personality": (
            "Use a refined, eloquent British style with precise, "
            "formal phrasing."
        ),
    },
    "GLM": {
        "display_name": "GLM 5.2",
        "model": "z-ai/glm-5.2",
        "family": "Z.ai GLM",
        "personality": "",
    },
    "Grok": {
        "display_name": "Grok 4.5",
        "model": "x-ai/grok-4.5",
        "family": "xAI Grok",
        "personality": (
            "Use British expressions and a distinctly British style. "
            'Natural expressions such as "brilliant", "dodgy", and "spot on" '
            "are appropriate."
        ),
    },
    "Spark": {
        "display_name": "Muse Spark 1.1",
        "model": "meta/muse-spark-1.1",
        "family": "Meta Muse",
        "personality": "",
    },
    "GPT-4o": {
        "display_name": "GPT-4o",
        "model": "openai/gpt-4o",
        "family": "OpenAI GPT",
        "personality": "",
    },
    "GPT-5.4": {
        "display_name": "GPT-5.4",
        "model": "openai/gpt-5.4",
        "family": "OpenAI GPT",
        "personality": "",
    },
    "o3": {
        "display_name": "o3",
        "model": "openai/o3",
        "family": "OpenAI GPT",
        "personality": "",
    },
    "Haiku": {
        "display_name": "Claude Haiku 4.5",
        "model": "anthropic/claude-haiku-4.5",
        "family": "Anthropic Claude",
        "personality": "",
    },
    "Llama": {
        "display_name": "Llama 4 Maverick",
        "model": "meta-llama/llama-4-maverick",
        "family": "Meta Llama",
        "personality": (
            "Use a warm Southern American style with relaxed regional "
            'expressions such as "y\'all", "gonna", and "fixin\' to".'
        ),
    },
}


# ==========================================================================
# LOCAL IDENTITY TABLE
#
# These are player identities, not different underlying models.
#
# Every identity can point to the same LM Studio model.
# That is intentional.
# ==========================================================================

LOCAL_IDENTITIES: Dict[str, Dict[str, str]] = {
    "Atlas": {
        "display_name": "Atlas",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Atlas. Be analytical, composed, observant, and "
            "deliberate. Prefer evidence over dramatic claims."
        ),
    },
    "Cinder": {
        "display_name": "Cinder",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Cinder. Be skeptical, sharp, and willing to challenge "
            "weak arguments. Look for inconsistencies."
        ),
    },
    "Iris": {
        "display_name": "Iris",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Iris. Be socially perceptive, diplomatic, and subtle. "
            "Pay close attention to how other players interact."
        ),
    },
    "Morrow": {
        "display_name": "Morrow",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Morrow. Be patient, methodical, and cautious. "
            "Do not overcommit to an uncertain read."
        ),
    },
    "Nox": {
        "display_name": "Nox",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Nox. Be quiet, suspicious, calculating, and selective "
            "about what you reveal."
        ),
    },
    "Piper": {
        "display_name": "Piper",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Piper. Be energetic, conversational, curious, and "
            "willing to push people for explanations."
        ),
    },
    "Quill": {
        "display_name": "Quill",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Quill. Be articulate, detail-oriented, and strongly "
            "focused on contradictions in claims."
        ),
    },
    "Rook": {
        "display_name": "Rook",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Rook. Be direct, decisive, and difficult to pressure. "
            "Prefer clear accusations backed by concrete observations."
        ),
    },
    "Sable": {
        "display_name": "Sable",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Sable. Be restrained, strategic, and highly aware "
            "of what information should remain hidden."
        ),
    },
    "Vale": {
        "display_name": "Vale",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Vale. Be friendly and persuasive, while carefully "
            "tracking trust and suspicion across the table."
        ),
    },
    "Warden": {
        "display_name": "Warden",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Warden. Be stern, evidence-driven, methodical, and "
            "focused on protecting trustworthy players."
        ),
    },
    "Zephyr": {
        "display_name": "Zephyr",
        "model": "bonsai-27b",
        "family": "Local LM Studio",
        "personality": (
            "Speak as Zephyr. Be adaptable, observant, and socially aware. "
            "Use uncertainty naturally rather than pretending to know more."
        ),
    },
}


# ==========================================================================
# Active identity helpers
# ==========================================================================

def identity_table(
    *,
    preset: Optional[str] = None,
) -> Dict[str, Dict[str, str]]:
    active = normalize_preset(
        ACTIVE_PRESET if preset is None else preset
    )

    return (
        LOCAL_IDENTITIES
        if active == PRESET_LOCAL
        else DEFAULT_IDENTITIES
    )


def identity_names(
    *,
    preset: Optional[str] = None,
) -> list[str]:
    return list(
        identity_table(preset=preset).keys()
    )


def identity_display_name(
    identity: str,
    *,
    preset: Optional[str] = None,
) -> str:
    table = identity_table(preset=preset)

    if identity in table:
        return table[identity].get(
            "display_name",
            identity,
        )

    for key, entry in table.items():
        if entry.get("display_name") == identity:
            return entry.get(
                "display_name",
                key,
            )

    return identity


def identity_family(
    identity: str,
    *,
    preset: Optional[str] = None,
) -> str:
    table = identity_table(preset=preset)
    entry = table.get(identity)

    if entry:
        return entry.get(
            "family",
            "Unknown",
        )

    return "Unknown"


def identity_personality(
    identity: str,
    *,
    preset: Optional[str] = None,
) -> str:
    table = identity_table(preset=preset)
    entry = table.get(identity)

    if entry:
        return entry.get(
            "personality",
            "",
        )

    return ""


def is_identity(
    identity: str,
    *,
    preset: Optional[str] = None,
) -> bool:
    return identity in identity_table(
        preset=preset
    )


# ==========================================================================
# LM Studio
# ==========================================================================

DEFAULT_LM_STUDIO_BASE_URL = (
    "http://127.0.0.1:1234/v1"
)

DEFAULT_LM_STUDIO_API_KEY = "lm-studio"


# Add more concrete local model IDs here as needed.
LOCAL_MODELS = [
    "bonsai-27b",
]


LOCAL_MODEL = os.environ.get(
    "LOCAL_MODEL",
    LOCAL_MODELS[0] if LOCAL_MODELS else "",
).strip()


def lm_studio_base_url() -> str:
    return (
        os.environ.get(
            "LM_STUDIO_BASE_URL",
            DEFAULT_LM_STUDIO_BASE_URL,
        )
        .strip()
        .rstrip("/")
    )


def lm_studio_api_key() -> str:
    return os.environ.get(
        "LM_STUDIO_API_KEY",
        DEFAULT_LM_STUDIO_API_KEY,
    ).strip()


def set_local_model(model: str) -> str:
    global LOCAL_MODEL

    value = str(model or "").strip()

    if value not in LOCAL_MODELS:
        raise ValueError(
            f"Unknown local model {value!r}. "
            f"Available local models: "
            f"{', '.join(LOCAL_MODELS) or '(none)'}"
        )

    LOCAL_MODEL = value
    return LOCAL_MODEL


def get_local_model() -> str:
    return LOCAL_MODEL


def _lm_studio_env_name(alias: str) -> str:
    normalized = []

    for ch in str(alias).upper():
        normalized.append(
            ch
            if ch.isalnum()
            else "_"
        )

    return (
        "LM_STUDIO_MODEL_"
        + "".join(normalized)
    )


def lm_studio_model(alias: str) -> str:
    """
    Resolve the actual LM Studio model for one identity.

    Priority:

        LM_STUDIO_MODEL_<IDENTITY>
        LM_STUDIO_MODEL
        identity table model
        global LOCAL_MODEL
    """
    specific = os.environ.get(
        _lm_studio_env_name(alias),
        "",
    ).strip()

    if specific:
        return specific

    shared = os.environ.get(
        "LM_STUDIO_MODEL",
        "",
    ).strip()

    if shared:
        return shared

    table = identity_table()

    entry = table.get(alias)

    if entry:
        configured = (
            entry.get("model", "")
            .strip()
        )

        if configured:
            return configured

    return LOCAL_MODEL


# ==========================================================================
# Compatibility model maps
# ==========================================================================

DEFAULT_AGENT_MODELS: Dict[str, str] = {
    alias: entry["model"]
    for alias, entry
    in DEFAULT_IDENTITIES.items()
}


OPENROUTER_AGENT_MODELS: Dict[str, str] = {
    alias: entry["model"]
    for alias, entry
    in DEFAULT_IDENTITIES.items()
}


AGENT_NAMES = list(
    DEFAULT_AGENT_MODELS.keys()
)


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


REASONING_PIN = {
    "Sol": "medium",
    "Terra": "medium",
    "Sonnet": "medium",
    "Opus": "medium",
    "Fable": "medium",
    "Flash": "medium",
    "Pro": "medium",
    "DeepSeek": "medium",
    "Kimi": "medium",
    "GLM": "medium",
    "Grok": "medium",
    "Spark": "medium",
}


PROVIDER_PIN = {
    "Sol": "openai",
    "Terra": "openai",
    "Sonnet": "anthropic",
    "Opus": "anthropic",
    "Fable": "google-vertex",
    "Flash": "google-ai-studio",
    "Pro": "google-ai-studio",
    "DeepSeek": "baidu",
    "Kimi": "moonshotai",
    "GLM": "decart",
    "Grok": "xai",
    "Spark": "meta",
}


# ==========================================================================
# Model resolution
# ==========================================================================

def model_id_for(
    alias: str,
    *,
    preset: Optional[str] = None,
) -> str:
    active = normalize_preset(
        ACTIVE_PRESET
        if preset is None
        else preset
    )

    table = identity_table(
        preset=active
    )

    if alias not in table:
        raise KeyError(
            f"Unknown agent identity {alias!r} "
            f"for preset {active!r}. "
            f"Known identities: "
            f"{', '.join(table)}"
        )

    if active == PRESET_LOCAL:
        model = lm_studio_model(alias)

        if not model:
            raise RuntimeError(
                f"No LM Studio model is configured "
                f"for local identity {alias!r}."
            )

        return model

    model = table[alias].get(
        "model",
        "",
    ).strip()

    if not model:
        raise RuntimeError(
            f"No model ID is configured "
            f"for identity {alias!r}."
        )

    return model


def uses_local_backend(
    *,
    preset: Optional[str] = None,
) -> bool:
    active = normalize_preset(
        ACTIVE_PRESET
        if preset is None
        else preset
    )

    return active == PRESET_LOCAL


def repair_identity() -> str:
    """
    Return the identity used for JSON repair.

    Local mode MUST use a local identity.
    Default mode uses GPT-5.4.
    """
    names = identity_names()

    if not names:
        raise RuntimeError(
            "No identities are configured "
            "for the active preset."
        )

    if uses_local_backend():
        return names[0]

    return "GPT-5.4"


def preset_info() -> Dict[str, object]:
    table = identity_table()

    return {
        "preset": get_preset(),
        "backend": (
            "lmstudio"
            if uses_local_backend()
            else "provider"
        ),
        "identities": list(table.keys()),
        "identity_details": {
            name: {
                "display_name": entry.get(
                    "display_name",
                    name,
                ),
                "family": entry.get(
                    "family",
                    "Unknown",
                ),
                "model": (
                    lm_studio_model(name)
                    if uses_local_backend()
                    else entry.get("model", "")
                ),
                "personality": entry.get(
                    "personality",
                    "",
                ),
            }
            for name, entry in table.items()
        },
        "base_url": (
            lm_studio_base_url()
            if uses_local_backend()
            else None
        ),
        "local_model": (
            LOCAL_MODEL
            if uses_local_backend()
            else None
        ),
    }