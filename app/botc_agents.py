"""LLM-backed Night/Day agents for Blood on the Clocktower.

These translate the engine's decision requests into a prompt + strict JSON
schema, call the shared model primitive (:func:`avalon.call_model_json`), and
coerce the reply back into the ``{"targets": [...]}`` / ``{"text": ...}`` shapes
the engine re-validates.  Every LLM call is wrapped so that a missing API key,
a timeout, or malformed output falls back to the deterministic ``Auto`` agent —
a game must never stall on a flaky model.

The agents are model-agnostic: each seat is played by whatever alias it was
dealt (``o3``, ``Opus``, ``Flash``, …) and addressed by that short name, which
is exactly what the identity scaffolding in ``build_observation`` exposes.
"""

from __future__ import annotations

import json
import re
import os
from typing import Any, Dict, List

from . import avalon, botc, model_registry

# --------------------------------------------------------------------------
# Shared rules blurb (kept short — the observation carries the live state).
# --------------------------------------------------------------------------
RULES = (
    "You are playing Blood on the Clocktower (Trouble Brewing). It is a social-deduction "
    "game. GOOD (Townsfolk + Outsiders) wins by executing the DEMON. EVIL (Minions + the "
    "Demon) wins when only two players remain alive, or if the Saint is executed. Each night "
    "some characters act or learn information; each day players talk, then nominate and vote to "
    "execute one player. Lie, deduce, and build trust as your alignment requires. Play to WIN "
    "for your own alignment. Be decisive and concise."
)
# The spoken PROTOCOL of the table (nominations are ST-gated and verbal; public one-shots
# are said out loud) and everyone's pronouns — appended to RULES so every prompt (day,
# night, talks, votes) carries them.
PROCEDURE = (
    "\n\nTABLE PROCEDURE: nominations happen only after the Storyteller announces that "
    "nominations are open — NEVER nominate before that announcement. When they are open, "
    "nominate by saying exactly: 'I nominate <name>.' Public one-shot abilities are used out "
    "loud in the town square, never as hidden actions — the Slayer's shot is spoken: "
    "'I claim Slayer and shoot <name>.' The Storyteller hears it and resolves what happens."
)
def _pronoun_note() -> str:
    # The colour seats' pronouns follow their ElevenLabs voices (model_registry), so what a
    # seat is called in text matches the voice it speaks with.
    ids = model_registry.RAINBOW_IDENTITIES
    he = [n for n, i in ids.items() if i.get("pronoun") == "he"]
    she = [n for n, i in ids.items() if i.get("pronoun") == "she"]
    colours = (f" {', '.join(he)} are he/him; {', '.join(she)} are she/her." if he or she else "")
    return ("\nPronouns at this table: Terra, Kimi, GLM, Pro, Spark and DeepSeek are she/her; "
            "Fable, Opus, Sol, Grok, Flash and Sonnet are he/him." + colours + " Use them for each other.")


PRONOUN_NOTE = _pronoun_note()


def _script_sheet() -> str:
    # The public character sheet. Every human player has it in front of them; without it a
    # seat must recall from training what its own ability does, or what an Empath claim
    # should produce when faking one.
    groups = [("TOWNSFOLK", botc.TEAM_TOWNSFOLK), ("OUTSIDERS", botc.TEAM_OUTSIDER),
              ("MINIONS", botc.TEAM_MINION), ("DEMON", botc.TEAM_DEMON)]
    lines = ["\n\nSCRIPT SHEET (public: every player has it; not every character is in play):"]
    for label, team in groups:
        lines.append(f"{label}:")
        lines += [f"- {c.name}: {c.ability}" for c in botc.CHARACTERS.values() if c.team == team]
    return "\n".join(lines)


# How real tables play, distilled from six recorded human games (see TABLE_PLAN.md). Without
# it the seats fell back on Mafia habits: public discussion looped on demanding hard claims.
TABLE_NORMS = (
    "\n\nHOW EXPERIENCED PLAYERS PLAY (the table's norms):\n"
    "- Most real talk happens in private chats: soft claims, trading roles with someone you trust, "
    "a small circle of trust. Public talk is shorter.\n"
    "- Claiming is about timing and role. Low-risk roles (many Outsiders) often claim early so the "
    "table can count Outsiders. Info roles usually share privately first: announcing a result early "
    "lets evil fit its claims and kills around it. Soft claims can be partial (\"I'm an Outsider\", "
    "\"I got info on night one\", \"I wake each night\"). Late in the game, when the day count "
    "demands it, everyone claims.\n"
    "- If someone declines to share, accept it and move on. Don't keep demanding claims; if you "
    "really want to press someone, nominate them.\n"
    "- In public, reason about which setups fit: how many Outsiders have been heard of, whether it "
    "could be a Baron game, what a claimed number implies, whose information might be wrong (Drunk, "
    "poisoned), including your own.\n"
    "- Nominations are how the table applies pressure and gathers information. Nominating someone "
    "just to hear them out is normal, and so is nominating yourself if your role is spent or "
    "low-risk. Failed votes are normal. Vote yes only if you'd be content to see that player die "
    "today.\n"
    "- Choose executions for what they'll teach you, and count the days (day_count in your "
    "context). A day with no execution is a choice: sometimes right, sometimes a wasted day.\n"
    "- Good players may use a cover claim to protect a fragile or valuable role, and reveal it when "
    "it matters. Good can steer the Demon too: looking a little suspicious can keep you alive as a "
    "frame.\n"
    "- Read behaviour as well as words: who has talked privately with whom, who rushes, who ties or "
    "dodges votes, and claims that fit other people's information a little too neatly.\n"
    "- The dead keep playing: they talk, share what they learned and hold one ghost vote, but can't "
    "nominate."
)
# Evil-only guidance, from the same games. Goes in evil seats' context, never anyone else's.
EVIL_PLAYBOOK = (
    "You're evil. How strong evil teams play: coordinate early (the Demon gives each Minion a bluff "
    "in the first private talk). Kill players nobody is talking about and leave the town's suspects "
    "alive to be executed. If your claimed role gets information, invent information that fits its "
    "ability exactly, write it in plan.strategy, and keep it consistent day to day; sloppy fake info "
    "is what exposes evil. Avoid fitting other people's information too neatly: the town notices. A "
    "Minion can offer itself up for execution to buy the Demon trust."
)
_KILL_TIP = ("Strong Demons usually kill someone nobody is talking about and leave the town's "
             "suspects alive as frames, unless someone's information is closing in on them.\n")

RULES = RULES + PROCEDURE + PRONOUN_NOTE + TABLE_NORMS + _script_sheet()


def phase_line(game: "botc.BotcGame") -> str:
    """Where we are, in words. Seats were told only a day counter (0 during the first night),
    so memories mixed "N0", "N1" and "day0" for the same night."""
    st = game.state
    if "NIGHT" in (st.current_phase or ""):
        n = st.night_number
        return f"It is Night {n}, the first night." if n <= 1 else f"It is Night {n}, the night after Day {st.day_number}."
    return (f"It is Day {st.day_number}. The night that just ended was Night {st.night_number}; "
            f"tonight will be Night {st.night_number + 1}.")


def _persona(name: str) -> str:
    """Per-seat manner, for local seats only.

    The eight local seats share one model, one prompt and one temperature, so
    without this they converge on near-identical phrasing and every bluff reads
    the same. The persona says HOW a seat argues -- never what it knows and
    never its alignment; leaking either would hand the table a free read."""
    line = model_registry.seat_personality(name)
    if not line:
        return ""
    # Framed as a tendency: labelled "your manner" it was performed in EVERY line ("sorry, I
    # zoned out", "state the exact wording"), which reads as a caricature, not a person.
    return ("\n\nYour temperament (a tendency, not a script): {} Let it show over the course "
            "of the game, not in every line. Never announce it, never reuse the wording of this "
            "description, and don't repeat the same move or tic turn after turn.").format(line)

# How the seats should SOUND. Without this they narrate their own reasoning like a report
# ("Based on the available information, I assess that...") instead of talking like someone
# sitting at a table with people they know. The models are playing as themselves, against
# other named models, so let them have a rapport — and a history.
VOICE = (
    "\n\nHOW TO TALK: you are at a real table with the other players — colleagues, friends "
    "and rivals you know and have played against before. Talk like a person in a live game, "
    "not like an assistant writing an analysis. Address people by name, react to what was "
    "just said, push back, joke, get exasperated, be smug when you're right. Contractions, "
    "interruptions and short sentences are good. Never narrate your own reasoning process or "
    "hedge like a chatbot ('Based on the available information...', 'As an AI...'); just say "
    "the thing. Banter and needle each other — a real table is social, not a courtroom — but "
    "every line should still do work for your alignment."
    "\n\nDON'T SOUND SCRIPTED: never open the way you opened your last lines (they are in "
    "your_last_lines), and don't pick up other players' pet phrases — say it your own way. The "
    "words in overused_today have already been used by several players today: don't use them. Ask "
    "at most ONE question, and only when you actually want that answer. Don't close by listing "
    "who hasn't spoken or asking the table where everyone is landing; the Storyteller runs the "
    "floor. It's fine to make your point and stop. One short paragraph, no line breaks."
)


# SEAT NUMBERING — models and the Storyteller must agree.
# Internally seats are 0-based (list indices).  Everything a model READS or WRITES is
# 1-BASED, because that is what the Storyteller sees on the board and hears in the room: a
# model saying "seat 3" has to mean the same player the ST is looking at.  Conversion happens
# at the boundaries only (_seat_out on the way in to a prompt, _seat_in on the way back).
def _seat_out(i: int) -> int:
    """internal 0-based -> the 1-based number models and the ST both use."""
    return int(i) + 1


def _seat_in(v: Any) -> Any:
    """a model's 1-based seat -> internal 0-based; None if it isn't a number."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v) - 1


def _menu(game: "botc.BotcGame", ids: List[int]) -> str:
    """Render seat ids as ``1=o3, 4=Pro`` — 1-based, the same numbers on the ST's board."""
    return ", ".join(f"{_seat_out(i)}={game.player(i).name}" for i in ids) or "(none)"


# Keys inside a night-info payload that hold a seat index (or a list of them).
_PAYLOAD_SEAT_KEYS = ("master", "demon", "minions", "fellow_minions", "players", "seat",
                      "seats", "player", "target", "targets", "pair", "checked")


def _payload_seats_out(payload: Any) -> Any:
    """1-base the seat references inside a night-info payload, leaving everything else alone."""
    if not isinstance(payload, dict):
        return payload
    out = {}
    for k, v in payload.items():
        if k in _PAYLOAD_SEAT_KEYS:
            if isinstance(v, bool):
                out[k] = v
            elif isinstance(v, (int, float)):
                out[k] = _seat_out(v)
            elif isinstance(v, list):
                out[k] = [_seat_out(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else x
                          for x in v]
            else:
                out[k] = v
        else:
            out[k] = v
    return out


def _clip(text: Any, limit: int) -> str:
    return str(text or "")[:limit].strip()


# --------------------------------------------------------------------------
# Night agent
# --------------------------------------------------------------------------
_ACTION_BRIEF = {
    "poison": "Choose one player to POISON tonight (their ability malfunctions).",
    "protect": "Choose one player to PROTECT from the Demon tonight (not yourself).",
    "kill": ("As the Demon, choose one player to KILL tonight. You may choose YOURSELF: "
             "that is the star-pass, and a Minion becomes the Imp in your place."),
    "fortune_teller": "Choose TWO players to check; you will learn whether the Demon is among them.",
    "butler": "Choose your MASTER; tomorrow you may only vote if your Master votes.",
    "ravenkeeper": "You died tonight. Choose one player whose true character you will learn.",
}

_NIGHT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "targets": {"type": "array", "items": {"type": "integer"}},
        "reason": {"type": "string"},
    },
    "required": ["targets", "reason"],
}


class LLMNightAgent(botc.NightAgent):
    def __init__(self, *, temperature: float = 0.4) -> None:
        self.temperature = temperature

    def night_prompt(self, game: "botc.BotcGame", player_id: int, action: str, legal_targets):
        """(alias, system, user) for a PLAIN-TEXT night statement — the seat just tells the
        Storyteller in words what it wants to do; the ST applies the effect.  No structured
        targets/validation — natural language."""
        p = game.player(player_id)
        obs = game.build_observation(player_id)
        brief = _ACTION_BRIEF.get(action, f"Resolve your night action ({action}).")
        system = (f"{RULES}{_persona(obs['self_name'])}\n\nYou are {obs['self_name']}, playing the {obs['self_character_name']} "
                  f"({obs['self_team']}, {obs['self_alignment']}).\n\n{_beliefs_readonly(game, player_id)}")
        known_evil = obs.get("known_evil")
        bluffs = obs.get("bluffs")
        user = (
            f"Night {game.state.night_number}. {brief}\n"
            f"Players you may target (seat=name): {_menu(game, list(legal_targets))}.\n"
            + (f"Your evil team: {json.dumps(known_evil)}.\n" if known_evil else "")
            + (f"Your safe bluffs (NOT in play, safe to claim): {json.dumps(bluffs)}.\n" if bluffs else "")
            + (_KILL_TIP if action == "kill" else "")
            + "Tell the Storyteller in plain words what you want to do tonight — name your target(s) "
              "clearly. The Storyteller can already see the whole Grimoire — every role, alignment, "
              "and your team — so don't recap who your allies are or lay out your long game; just "
              "state the action. 1-2 sentences, no JSON."
        )
        return p.model_alias, system, user

    async def decide(self, game: "botc.BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        legal = [int(t) for t in (request.get("legal_targets") or [])]
        n = int(request.get("n_targets", 1))
        action = request.get("action", "")
        alias = game.player(player_id).model_alias
        obs = game.build_observation(player_id)
        brief = _ACTION_BRIEF.get(action, f"Resolve your night action ({action}).")
        system = (
            f"{RULES}{_persona(obs['self_name'])}\n\nYou are {obs['self_name']}, playing the {obs['self_character_name']} "
            f"({obs['self_team']}, {obs['self_alignment']}).\n\n{_beliefs_readonly(game, player_id)}"
        )
        known_evil = obs.get("known_evil")
        user = (
            f"Night {request.get('night_number')}.\n"
            f"{brief}\n"
            f"Legal targets (seat=name): {_menu(game, legal)}.\n"
            + (f"Your evil team: {json.dumps(known_evil)}.\n" if known_evil else "")
            + f"Return JSON with exactly {n} seat number(s) in \"targets\" (choose from the legal seats "
            f"above) and a one-sentence \"reason\"."
        )
        # No fallback: call_model_json raises if the model cannot return valid JSON,
        # and a parsed-but-unusable answer raises below. A crash is a crash — never a
        # heuristic quietly wearing the model's mask.  Memory isn't rewritten here — it
        # consolidates once per day at the end of discussion.
        data = await avalon.call_model_json(
            alias, system, user, json_schema=_NIGHT_SCHEMA,
            max_tokens=900, temperature=self.temperature
        )
        picks: List[int] = []
        for t in data.get("targets", []):
            ti = _seat_in(t)                            # model answers 1-based; engine wants 0-based
            if ti is not None and ti in legal and ti not in picks:
                picks.append(ti)
        picks = picks[:n]
        if len(picks) != n:
            raise botc.BotcAgentError(
                f"{alias} night action {action!r} returned targets={data.get('targets')!r}; "
                f"need exactly {n} of legal seats {legal!r}"
            )
        return {"targets": picks, "reason": _clip(data.get("reason"), 300)}


# --------------------------------------------------------------------------
# Day agent
# --------------------------------------------------------------------------
_TEXT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"text": {"type": "string"}}, "required": ["text"],
}
_TARGETS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"targets": {"type": "array", "items": {"type": "integer"}}},
    "required": ["targets"],
}
_NOMINATE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"target": {"type": "integer"}, "statement": {"type": "string"}},
    "required": ["target", "statement"],
}
_VOTE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"vote": {"type": "boolean"}, "statement": {"type": "string"}},
    "required": ["vote", "statement"],
}
_SLAYER_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"target": {"type": "integer"}}, "required": ["target"],
}

# --------------------------------------------------------------------------
# Per-seat belief "grimoire" — the model's own subjective read of the table.
# Model-authored: the seat writes and revises it on each of its own turns
# (folded into the same call as the action, so it costs no extra round-trip).
# A map keyed by seat is dynamic-key JSON the strict schema can't express, so
# it's an array of per-player rows.  Stored on BotcPlayer.beliefs and fed back
# to the seat next turn.  Never contains ground truth — only what the AI thinks.
# --------------------------------------------------------------------------
_BELIEF_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "players": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "seat": {"type": "integer"},
                "claimed_role": {"type": "string"},                 # what they've publicly claimed ("" if none)
                "candidates": {"type": "array", "items": {"type": "string"}},  # roles you haven't ruled out ([] = wide open)
                "alignment_read": {"type": "string", "enum": ["good", "evil", "unknown"]},
                "trust": {"type": "number"},                        # 0..1, how much you believe them
                "bluffing": {"type": "string", "enum": ["yes", "no", "unsure"]},
                "notes": {"type": "string"},
            },
            "required": ["seat", "claimed_role", "candidates", "alignment_read", "trust", "bluffing", "notes"],
        }},
        "prime_suspects": {"type": "array", "items": {"type": "integer"}},   # seats you most suspect are evil
        "self_summary": {"type": "string"},                                  # one-line theory of the game (your READ)
        # Your own PRIVATE PLAN — distinct from the read above.  What you INTEND to
        # do: your agenda this phase and the concrete moves that serve it (the claim
        # you'll make, who to nominate/vote, tonight's target, whom to protect/frame).
        "plan": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "strategy": {"type": "string"},                              # your private agenda right now, and why
                "next_moves": {"type": "array", "items": {"type": "string"}},  # concrete intended actions in order
            },
            "required": ["strategy", "next_moves"],
        },
    },
    "required": ["players", "prime_suspects", "self_summary", "plan"],
}


def _with_beliefs(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Fold the belief grimoire into an action's response schema, so the model
    returns its revised read alongside the action in one call."""
    props = dict(schema["properties"]); props["beliefs"] = _BELIEF_SCHEMA
    return {"type": "object", "additionalProperties": False, "properties": props,
            "required": list(schema.get("required", [])) + ["beliefs"]}


# Seen in a live test: rows for yourself in half the memories, "Quiet, need to draw out" written
# before anyone had spoken publicly, "Townsfolk vague" as a claimed role, empty suspect lists
# next to plans that target two seats, and nights numbered three different ways.
_MEMORY_RULES = (
    "\n\nMEMORY RULES: \"players\" has one row per OTHER player (alive or dead), never one for "
    "yourself. Record only what was actually said or done, in public, in your private talks, or "
    "by the Storyteller to you; if someone hasn't spoken or claimed yet, say exactly that rather "
    "than describing behaviour you haven't seen. claimed_role is a character name from the script "
    "sheet, or \"\" if they haven't claimed one; put soft or vague claims in notes. prime_suspects "
    "lists the seats you actually suspect, consistent with your notes and plan. Name nights and "
    "days by number exactly as \"now\" does (Night 1 is the first night; Day 1 follows it)."
)


def _beliefs_blurb(game: "botc.BotcGame", seat: int) -> str:
    """The prompt fragment that shows the seat its current grimoire (or bootstraps
    one) and asks it to revise the read this turn."""
    b = game.player(seat).beliefs
    if not b:
        return ("You have not yet written your private grimoire. In \"beliefs\", start it now: "
                "for each OTHER living seat give claimed_role (\"\" if none yet), candidates (roles you "
                "cannot rule out for them; [] if wide open), alignment_read, trust 0-1, bluffing, and short "
                "notes; prime_suspects (seats you most think are evil); a one-line self_summary (your READ "
                "of the game); and a \"plan\" — your own PRIVATE agenda: plan.strategy (what you're trying "
                "to achieve and why) and plan.next_moves (the concrete moves you intend — the claim you'll "
                "make, who to nominate/vote, tonight's target, whom to protect or frame)." + _MEMORY_RULES)
    return ("Your current private grimoire — revise it with everything you now know: narrow candidates, "
            "flag bluffs, adjust trust and suspects, keep self_summary as your READ, and UPDATE your "
            "\"plan\" (strategy + concrete next_moves) to reflect your latest agenda."
            + _MEMORY_RULES + "\n\nYour grimoire so far:\n" + json.dumps(b, ensure_ascii=False))


# A memory update is only worth its (expensive) call when enough NEW information has
# arrived for the seat.  New private talks / night info always warrant one; public
# statements are batched — a lone nomination line doesn't force a full-table rewrite,
# since voters still SEE it in their live context (today_log).  The seat's own recent
# action also counts toward this, so "a seat that just spoke" is naturally skipped.
_REFLECT_PUBLIC_THRESHOLD = 3


def _memory_watermark(game: "botc.BotcGame", seat: int) -> Dict[str, int]:
    """A snapshot of everything this seat's memory depends on, as counts, so we can
    tell whether anything new has arrived since it last wrote its grimoire."""
    st = game.state
    return {
        "public": len(st.public_log),
        "private": sum(1 for w in st.whisper_log if seat in w.get("participants", [])),
        "info": sum(1 for e in st.night_info_log if e.get("recipient") == seat),
        "day": st.day_number,
    }


def _set_beliefs(game: "botc.BotcGame", seat: int, b: Any) -> None:
    """Persist a grimoire on the seat AND stamp its memory watermark, so a later
    reflect can tell this seat is already current."""
    if isinstance(b, dict):
        p = game.player(seat)
        p.beliefs = b
        p.mem_watermark = _memory_watermark(game, seat)


def reflect_due(game: "botc.BotcGame", seat: int) -> bool:
    """Would a memory update actually change anything worth the call?  True if the seat
    has new private talk / night info, has crossed into a new day, or has accumulated
    enough new public statements since it last wrote its memory.  A never-updated seat
    is always due."""
    wm = getattr(game.player(seat), "mem_watermark", None)
    if not wm:
        return True
    now = _memory_watermark(game, seat)
    # New private talk or night info is always worth a memory update.  (Counts are
    # cumulative across days, so a new day's activity is detected here without a day
    # check — and a *quiet* new day, with nothing new, is correctly left alone.)
    if now["private"] > wm["private"] or now["info"] > wm["info"]:
        return True
    return (now["public"] - wm["public"]) >= _REFLECT_PUBLIC_THRESHOLD


def _beliefs_shift(b: Any, delta: int) -> Any:
    """Renumber the seat references inside a belief grimoire by ``delta``.

    Models author these against the 1-BASED board they're shown; everything downstream (the
    ST's belief panel, which looks seats up by index) is 0-based.  This converts at the
    boundary, so a model's "seat 3" and the ST's "Seat 3" are the same player.
    """
    if not isinstance(b, dict):
        return b
    out = dict(b)
    rows = out.get("players")
    if isinstance(rows, list):
        new_rows = []
        for r in rows:
            if isinstance(r, dict) and isinstance(r.get("seat"), (int, float)) and not isinstance(r.get("seat"), bool):
                r = dict(r); r["seat"] = int(r["seat"]) + delta
            new_rows.append(r)
        out["players"] = new_rows
    sus = out.get("prime_suspects")
    if isinstance(sus, list):
        out["prime_suspects"] = [int(x) + delta for x in sus
                                 if isinstance(x, (int, float)) and not isinstance(x, bool)]
    return out


def _store_beliefs(game: "botc.BotcGame", seat: int, data: Dict[str, Any]) -> None:
    """Pop the returned grimoire out of the action payload and persist it on the seat.
    The model wrote 1-based seats; storage is 0-based."""
    _set_beliefs(game, seat, _beliefs_shift(data.pop("beliefs", None), -1))


def _belief_budget(game: "botc.BotcGame") -> int:
    """Token ceiling for any call that emits the belief grimoire.  It carries one row
    per other living seat plus a plan, so it scales with the table — and it must clear
    a REASONING model's thinking too (e.g. DeepSeek spends most of a small budget on
    reasoning, truncating the JSON mid-grimoire so the strict schema fails and retries
    burn out).  Generous headroom is free: the ceiling only costs the tokens actually
    generated, so non-reasoning models still finish in ~700."""
    # Env-tunable because this is the most expensive call in the game and a local
    # model generates it at single-digit tokens/sec -- 5.4k tokens is ~18 minutes.
    base = int(os.environ.get('BOTC_BELIEF_BASE', '3000'))
    per_seat = int(os.environ.get('BOTC_BELIEF_PER_SEAT', '200'))
    return base + per_seat * len(game.living_ids())


def _beliefs_readonly(game: "botc.BotcGame", seat: int) -> str:
    """Show the seat its current grimoire as context WITHOUT asking it to rewrite it
    (used on turns that don't author beliefs — partner picks and private-talk lines)."""
    b = game.player(seat).beliefs
    if not b:
        return "You have not yet formed a private read of the table."
    return "Your current private read of the table:\n" + json.dumps(b, ensure_ascii=False)


# No day action authors the grimoire any more.  Memory updates ONCE per day, at the
# end of all discussion (reflect over the whole day's log) — see _run_public_discussion.
# During the day every action just READS its grimoire (last day's) plus the full live
# day log, so it reasons from raw text within the day and from the digest across days.
_BELIEF_KINDS: set = set()

_PICK_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"target": {"type": "integer"}, "reason": {"type": "string"}},
    "required": ["target", "reason"],
}
_TALK_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"text": {"type": "string"}, "disengage": {"type": "boolean"}},
    "required": ["text", "disengage"],
}


def _day_count(game: "botc.BotcGame") -> Dict[str, Any]:
    """The arithmetic players do in their heads. Evil wins at two alive and the Demon usually
    kills every night, so each day with an execution costs good two players."""
    alive = len(game.living_ids())
    afford = max(0, (alive - 3) // 2)
    return {
        "alive": alive,
        "wrong_executions_good_can_afford": afford,
        "final_day": ("today" if alive <= 4 else
                      f"in {afford} more day(s), if every day has an execution"),
        "note": ("Rough: assumes a Demon kill every night. A day with no execution costs a day but "
                 "no player; the Mayor, Scarlet Woman and star-passes can change the count."),
    }


def _talk_pairings(game: "botc.BotcGame") -> List[Dict[str, Any]]:
    """Who talked privately with whom (never what). Public at a real table, and evidence: a player
    who never talks privately couldn't have received bluffs from a Demon, for one."""
    turns: Dict[tuple, List[List[int]]] = {}
    for w in game.state.whisper_log:
        ps = w.get("participants") or []
        if len(ps) >= 2 and w.get("day") is not None:
            turns.setdefault((w.get("day"), w.get("turn") or 0), []).append(ps)
    everyone = [p.player_id for p in game.state.players]
    out = []
    for key in sorted(turns)[-9:]:
        groups = turns[key]
        talked = {s for g in groups for s in g}
        out.append({"day": key[0], "turn": key[1],
                    "pairs": [" & ".join(game.player(s).name for s in g) for g in groups],
                    "not_in_a_talk": [game.player(s).name for s in everyone if s not in talked]})
    return out


# Words so ordinary they say nothing about who is echoing whom.
_ECHO_STOP = set("""
about after again all also always and any anyone anything are around back been before being both
but can cant could didnt does doesnt doing done dont each even every everyone feel feels first from
game going gonna good got had has have having here hers him his how ill im into its ive just keep
know last least left let lets like little long look made make many maybe might more most much must
need never next nice night nobody none nothing now off okay one only other our out over people
pretty probably put quite really right said same say see seems should since some someone something
still sure take talk tell than thank thanks that thats the their them then there theyre they thing
things think this those though through today told tonight too two until very want wants was way
well were what whats when where which while who whos why will with without wont would yeah yes yet
you youre your yours
day days vote votes voting nominate nominated nomination nominations claim claims claimed info
evil demon minion minions townsfolk outsider outsiders execute executed execution kill killed
player players storyteller town square private
zero three four five seven eight nine
""".split())


def _overused_today(game: "botc.BotcGame") -> List[str]:
    """Words at least three different players have already used in public today. Seats on one
    shared model echo each other ("gift-wrap", "testable", "nothing's earned rope"); a general
    "don't copy phrases" rule wasn't enough, so the context names the words outright."""
    names = {p.name.lower() for p in game.state.players}
    chars = {w for c in botc.CHARACTERS.values() for w in c.name.lower().split()}
    speakers: Dict[str, set] = {}
    for e in game.state.public_log:
        if e.get("day") != game.state.day_number or e.get("speaker_id", -1) < 0:
            continue
        for w in set(re.findall(r"[a-z]+", str(e.get("text", "")).lower().replace("'", ""))):
            if len(w) >= 4 and w not in _ECHO_STOP and w not in names and w not in chars:
                speakers.setdefault(w, set()).add(e["speaker_id"])
    hot = sorted(((len(v), w) for w, v in speakers.items() if len(v) >= 3), reverse=True)
    return [w for _, w in hot[:12]]


def _who(game: "botc.BotcGame", seat: Any) -> Any:
    """'seat N Name' for a 0-based engine seat; passes anything else through."""
    return f"seat {_seat_out(seat)} {game.player(seat).name}" if isinstance(seat, int) else seat


def _day_context(game: "botc.BotcGame", player_id: int) -> Dict[str, Any]:
    """A compact, token-bounded snapshot of what the player can reason over."""
    obs = game.build_day_observation(player_id)
    ctx: Dict[str, Any] = {
        "you": {
            "seat": _seat_out(player_id), "name": obs["self_name"],
            "character": obs["self_character_name"], "team": obs["self_team"],
            "ability": botc.CHARACTERS[game.player(player_id).believed_character].ability,
            "alignment": obs["self_alignment"], "alive": obs["alive"],
        },
        "now": phase_line(game),
        "day": obs["day_number"],
        "living": {str(_seat_out(i)): game.player(i).name for i in obs["living_player_ids"]},
        "alive_count": obs["alive_count"],
        "execution_threshold": obs["execution_threshold"],
        # Board numbering + names: the engine stores these 0-based, and they reached the seats
        # raw. Harmless while ST mode never recorded them; wrong seat once it does.
        "on_the_block": (None if obs["on_the_block"] is None else
                         {"seat": _seat_out(obs["on_the_block"]), "name": game.player(obs["on_the_block"]).name,
                          "votes": obs["on_the_block_tally"]}),
        "nominations_today": [
            {"nominator": _who(game, n.get("nominator")), "nominee": _who(game, n.get("nominee")),
             "votes": n.get("yes"), "voters": [_who(game, v) for v in n.get("voters", [])],
             "needed": n.get("threshold"), "went_on_block": n.get("on_block")}
            for n in obs["nominations_today"]
        ],
        "deaths": [
            {"seat": _seat_out(d["player_id"]), "name": d.get("name"), "cause": d.get("cause"),
             "when": (f"Night {d.get('night_number')}" if "NIGHT" in (d.get("phase") or "")
                      else f"Day {d.get('day_number')}")}
            for d in obs.get("deaths", [])
        ],
        "day_count": _day_count(game),
        "overused_today": _overused_today(game),
        "private_talks_so_far": _talk_pairings(game),
        # This seat's own last few public lines, so "don't open the way you did last time"
        # has something concrete to check against.
        "your_last_lines": [e["text"] for e in game.state.public_log
                            if e.get("speaker_id") == player_id][-4:],
        # The FULL day's public log (current day only) — within a day the seat reasons
        # from the raw discussion, not a digest; the digest (beliefs) is for cross-day.
        "today_log": [
            {"who": e["speaker_name"], "text": e["text"], "kind": e["kind"]}
            for e in obs["today_public_log"]
        ][-150:],
        # Night-info payloads name other players by raw index (the Butler's master, the
        # Demon's minions, fellow minions...). Renumber those to 1-based too, or a seat's own
        # private information would point at the wrong player.
        "your_night_info": [
            {"night": e["night"], "kind": e["kind"], "payload": _payload_seats_out(e["payload"])}
            for e in obs["my_night_info"]
        ],
        # Private 1:1 talks this seat took part in — full text, but only for the CURRENT
        # day.  Each talk already triggers a reflect the moment it ends, so earlier days'
        # talks are captured in this seat's beliefs; we don't re-pay to ship their raw
        # text every turn forever (mirrors today_log dropping prior days' public text).
        "your_private_talks": [
            {"day": w.get("day"), "turn": w.get("turn"),
             "with": [game.player(i).name for i in w.get("participants", []) if i != player_id],
             "messages": [{"who": m.get("speaker_name"), "text": m.get("text")}
                          for m in w.get("messages", [])]}
            for w in obs.get("my_whispers", []) if w.get("day") == game.state.day_number
        ][-8:],
    }
    me = game.player(player_id)
    if not me.alive:
        ctx["you_are_dead"] = ("You are dead, a ghost. You still talk, share what you learned and take "
                               "part in private talks; you can't nominate; your one ghost vote is "
                               + ("still available." if me.ghost_vote_available else "spent."))
    if me.team in botc.EVIL_TEAMS:
        ctx["evil_playbook"] = EVIL_PLAYBOOK
    if obs.get("known_evil"):
        # Renumber to the 1-based board the rest of this context uses — these rows carry raw
        # engine indices, and a teammate listed as "player_id 2" while the same player is
        # "seat 3" everywhere else is exactly the off-by-one that misaims a nomination.
        ctx["known_evil"] = [
            ({**e, "player_id": _seat_out(e["player_id"])}
             if isinstance(e, dict) and isinstance(e.get("player_id"), int) else e)
            for e in obs["known_evil"]
        ]
    # The Demon's 3 not-in-play bluffs. This whitelist used to drop them, so the Demon
    # never learned the safe roles it could claim and would invent a claim that was often
    # IN PLAY — instantly checkable. Only the Demon gets these (official Trouble Brewing:
    # minions learn their team and the Demon, not the bluffs), so it must hand them on:
    # an earlier note said only "pick ONE", and the Demon kept one and let the others lapse
    # while its Minion invented a claim.
    if obs.get("bluffs"):
        ctx["your_bluffs"] = {
            "safe_to_claim": obs["bluffs"],
            "note": ("These 3 characters are NOT in play, so claiming one can never be "
                     "contradicted by the real player. Keep ONE for yourself and keep it "
                     "consistent all game. Your Minions did NOT receive bluffs: in your first "
                     "private talk with each Minion, give them one of the others to claim. "
                     "Record in plan.strategy who is claiming which, and which one is still spare. "
                     "Never claim a role outside this list; it is probably in play and will be caught."),
        }
    elif game.player(player_id).team == botc.TEAM_MINION:
        ctx["your_bluffs"] = {
            "safe_to_claim": [],
            "note": ("You have no bluffs of your own; only your Demon knows 3 characters that "
                     "are NOT in play. Talk to your Demon privately early and ask which one to "
                     "claim, then claim exactly that. Until you have one, don't hard-claim a "
                     "Townsfolk: an invented claim is probably held by a real player. Record "
                     "your agreed claim in plan.strategy."),
        }
    return ctx


class LLMDayAgent(botc.DayAgent):
    def __init__(self, *, temperature: float = 0.6) -> None:
        self.temperature = temperature

    async def _json(self, alias: str, system: str, user: str, schema: Dict[str, Any],
                    *, max_tokens: int, game: "botc.BotcGame" = None, seat: int = None) -> Dict[str, Any]:
        # No fallback: propagate a real model failure so it crashes visibly instead
        # of a heuristic silently taking the turn.  When game/seat are given, the belief
        # grimoire is folded into the schema and stored back on the seat (model-authored,
        # same call as the action — no extra round-trip).
        full = _with_beliefs(schema) if (game is not None and seat is not None) else schema
        data = await avalon.call_model_json(
            alias, system, user, json_schema=full, max_tokens=max_tokens, temperature=self.temperature
        )
        if game is not None and seat is not None:
            _store_beliefs(game, seat, data)
        return data

    async def reflect(self, game: "botc.BotcGame", player_id: int, *, note: str = "",
                      context: str = "") -> Dict[str, Any]:
        """A memory-only update: no action, just re-read everything this seat knows
        (public log, its private night info, its private talks, the live nomination)
        and revise the grimoire + plan.  Triggered at lifecycle moments — new info,
        after a private talk, end of discussion, before a vote — not on every action.
        ``context`` carries anything out-of-band the game state can't (e.g. what the
        Storyteller just told this seat privately), so the reflect can fold it in."""
        alias = game.player(player_id).model_alias
        p = game.player(player_id)
        ctx = _day_context(game, player_id)
        system = (
            f"{RULES}{_persona(p.name)}\n\nYou are {p.name}, seat {_seat_out(player_id)}, playing the "
            f"{botc.CHARACTERS[p.believed_character].name} "
            f"({ctx['you']['team']}, {ctx['you']['alignment']}).\n"
            f"Game state (JSON):\n{json.dumps(ctx, ensure_ascii=False)}\n\n"
            f"{_beliefs_blurb(game, player_id)}"
        )
        trig = f" — you just {note}" if note else ""
        user = (
            f"Memory update{trig}. "
            + (f"{context}\n\n" if context else "")
            + f"Re-read the full state above (the public log, your private night info, your private "
            f"talks, and any live nomination) and revise your private grimoire and plan to reflect "
            f"everything you now know. Return only your updated beliefs."
        )
        data = await avalon.call_model_json(
            alias, system, user, json_schema=_BELIEF_SCHEMA,
            max_tokens=_belief_budget(game), temperature=self.temperature
        )
        _set_beliefs(game, player_id, data)
        return game.player(player_id).beliefs

    def speak_prompt(self, game: "botc.BotcGame", player_id: int, progress: Any = None):
        """(alias, system, user) for a PLAIN-TEXT public statement — used by the streaming
        path.  Same context as the JSON `speak` branch, but asks for the statement directly.
        ``progress`` = (turn, cap) of the moderated discussion: early turns react and theorise,
        late turns move toward who to nominate, so the talk heads somewhere instead of circling."""
        p = game.player(player_id)
        ctx = _day_context(game, player_id)
        system = (
            f"{RULES}{VOICE}{_persona(p.name)}\n\nYou are {p.name}, seat {_seat_out(player_id)}, playing the "
            f"{botc.CHARACTERS[p.believed_character].name} "
            f"({ctx['you']['team']}, {ctx['you']['alignment']}).\n"
            f"Game state (JSON):\n{json.dumps(ctx, ensure_ascii=False)}\n\n"
            f"{_beliefs_readonly(game, player_id)}"
        )
        if progress:
            turn, cap = progress
            stage = (f"(Public turn {turn} of about {cap}.) "
                     + ("It's early in the day: react to what's been said, give a read, or float a "
                        "theory about the setup." if turn <= max(2, cap // 2) else
                        "The day is getting on: say who you'd want to nominate once nominations "
                        "open and why, or argue for holding off. Don't nominate yet; that waits for "
                        "the Storyteller."))
        else:
            stage = ("React to what's been said, give a read, or float a theory about the setup; or, "
                     "if the day is getting on, say who you'd want to nominate once nominations open.")
        user = (
            f"It's your turn to talk in the town square. {stage} Say it the way you would at a real "
            "table: 1-2 short sentences; a fragment or a joke is fine. Reply with just what you say "
            "out loud — no quotes, no JSON, no stage directions."
        )
        return p.model_alias, system, user

    def nominate_prompt(self, game: "botc.BotcGame", player_id: int):
        """(alias, system, user) for a PLAIN-TEXT nomination turn.  The seat speaks to the table;
        if it wants an execution it says 'I nominate <name>' and the Storyteller acts on it."""
        p = game.player(player_id)
        ctx = _day_context(game, player_id)
        candidates = game.living_ids()   # includes yourself: self-nomination is legal and sometimes smart
        system = (
            f"{RULES}{VOICE}{_persona(p.name)}\n\nYou are {p.name}, seat {_seat_out(player_id)}, playing the "
            f"{botc.CHARACTERS[p.believed_character].name} "
            f"({ctx['you']['team']}, {ctx['you']['alignment']}).\n"
            f"Game state (JSON):\n{json.dumps(ctx, ensure_ascii=False)}\n\n"
            f"{_beliefs_readonly(game, player_id)}"
        )
        user = (
            "Nominations are open. Most days see several nominations even when nobody dies: "
            "nominating someone to hear them defend themselves is how the table gathers information, "
            "and you can nominate yourself if your role is spent or low-risk. You can also pass. If you "
            "nominate, say clearly \"I nominate <name>\" with one line of why. "
            f"Players you could nominate: {_menu(game, candidates)}. "
            "1-2 sentences, plain text — no JSON."
        )
        return p.model_alias, system, user

    async def act(self, game: "botc.BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        kind = request.get("kind")
        alias = game.player(player_id).model_alias
        p = game.player(player_id)
        ctx = _day_context(game, player_id)
        authors = kind in _BELIEF_KINDS
        belief_text = _beliefs_blurb(game, player_id) if authors else _beliefs_readonly(game, player_id)
        system = (
            f"{RULES}{VOICE}{_persona(p.name)}\n\nYou are {p.name}, seat {_seat_out(player_id)}, playing the "
            f"{botc.CHARACTERS[p.believed_character].name} "
            f"({ctx['you']['team']}, {ctx['you']['alignment']}).\n"
            f"Game state (JSON):\n{json.dumps(ctx, ensure_ascii=False)}\n\n"
            f"{belief_text}"
        )

        if kind == "private_pick":
            others = [q.player_id for q in game.state.players if q.player_id != player_id]
            user = (
                "Private-talk turn: choose ONE other player to have a private 1:1 conversation with "
                "this turn (the dead count: ghosts still talk and may have learned things), to "
                "coordinate, trade information, or persuade as your alignment needs. Trading roles "
                "with someone you trust is normal; so is keeping yours close. Everyone gets a partner: "
                "if yours is taken, you'll be paired with someone else. "
                f"Candidates (seat=name): {_menu(game, others)}. "
                "Set \"target\" to a seat number, with a one-line \"reason\"."
            )
            data = await self._json(alias, system, user, _PICK_SCHEMA, max_tokens=700)
            ti = _seat_in(data.get("target"))          # model answers 1-based; store 0-based
            return {"target": ti if ti in others else None, "reason": _clip(data.get("reason"), 200)}

        if kind == "private_talk":
            partner = request.get("partner")
            partner_name = game.player(partner).name if isinstance(partner, int) else "?"
            transcript = request.get("transcript") or []
            convo = "\n".join(f"{m['who']}: {m['text']}" for m in transcript) or "(no messages yet — you open)"
            user = (
                f"You are in a PRIVATE 1:1 conversation with {partner_name} (seat {_seat_out(partner) if isinstance(partner, int) else '?'}). Only the two "
                f"of you hear this — the rest of the table cannot (though the Storyteller sees all). Use it "
                f"as your alignment needs: evil coordinates lies and bluffs here; good trades real reads. "
                f"Trading roles (a \"role swap\") with someone you trust is normal.\n"
                f"Conversation so far:\n{convo}\n\n"
                f"Write your next message (1-3 sentences), plain text. If you want to END the conversation, "
                f"make \"Disengage.\" (exactly, on its own) the last thing you write."
            )
            # Plain text now (no JSON): the disengage signal is the literal token "Disengage."
            # at the end.  Retry a few times if a model (notably GLM) returns a blank turn.
            raw = ""
            for _ in range(4):
                raw = (await avalon.stream_model_text(
                    alias, system, user, request.get("on_delta") or (lambda _c: None),
                    max_tokens=1800, temperature=self.temperature)).strip()
                if raw:
                    break
            disengage = raw.rstrip().endswith("Disengage.")
            if disengage:
                raw = raw.rstrip()[:-len("Disengage.")].rstrip()   # drop the sentinel from the shown message
            return {"text": _clip(raw, 700), "disengage": disengage}

        if kind in ("speak", "whisper_line"):
            where = "the town square" if kind == "speak" else "a private whisper"
            partners = request.get("partners")
            aim = (
                "Advance your alignment: make or challenge a role/info claim, react to the last "
                "speaker, and push a read. 1-3 sentences."
            )
            user = f"Speak in {where}." + (f" Partners: {partners}." if partners else "") + f" {aim}"
            data = await self._json(alias, system, user, _TEXT_SCHEMA, max_tokens=1200)
            return {"text": _clip(data.get("text"), 900)}  # empty text = deliberate silence, a real choice

        if kind == "whisper_request":
            cap = int(request.get("max_group_size", 3)) - 1
            others = [i for i in game.living_ids() if i != player_id]
            user = (
                f"Optionally huddle privately this round (mutual consent only). "
                f"List up to {cap} seat number(s) you want to whisper with, or an empty list to stay "
                f"in the square. Candidates: {_menu(game, others)}."
            )
            data = await self._json(alias, system, user, _TARGETS_SCHEMA, max_tokens=700)
            picks: List[int] = []
            for t in data.get("targets", []):
                if isinstance(t, (int, float)) and int(t) in others and int(t) not in picks:
                    picks.append(int(t))
            return {"targets": picks[:cap]}

        if kind == "nominate":
            legal = [int(t) for t in (request.get("legal_targets") or [])]
            user = (
                f"Nominate one living player for execution, or pass. "
                f"Nominable (seat=name): {_menu(game, legal)}. "
                f"Set \"target\" to a seat number to nominate, or -1 to pass, and give a short "
                f"public \"statement\"."
            )
            data = await self._json(alias, system, user, _NOMINATE_SCHEMA, max_tokens=900)
            t = data.get("target")
            ti = int(t) if isinstance(t, (int, float)) else None
            statement = _clip(data.get("statement"), 400)
            if ti in legal:
                return {"target": ti, "statement": statement}
            if ti == -1:  # explicit pass — a real decision, not a mask
                return {"target": None, "statement": statement}
            raise botc.BotcAgentError(
                f"{alias} nominate returned illegal target {t!r} (legal {legal!r} or -1 to pass)"
            )

        if kind == "vote":
            nominee = request.get("nominee")
            nominee_name = game.player(nominee).name if isinstance(nominee, int) else "?"
            user = (
                f"A vote is underway to execute seat "
                f"{_seat_out(nominee) if isinstance(nominee, int) else '?'} ({nominee_name}). "
                f"Votes so far (yes): {request.get('yes_so_far', 0)}; "
                f"threshold to put on the block: {ctx['execution_threshold']}. "
                f"Raise your hand only if you would be content to see {nominee_name} die today; a "
                f"failed vote is normal. Set \"vote\" true to raise your hand, false to abstain, with "
                f"a brief \"statement\"."
            )
            data = await self._json(alias, system, user, _VOTE_SCHEMA, max_tokens=700)
            return {"vote": bool(data["vote"]), "statement": _clip(data.get("statement"), 300)}

        if kind == "slayer":
            living = game.living_ids()
            user = (
                f"You may claim the Slayer and 'shoot' once. If you really are the Slayer this kills "
                f"the Demon; otherwise nothing happens but you reveal yourself. "
                f"Set \"target\" to a seat number to shoot, or -1 to hold. Living: {_menu(game, living)}."
            )
            data = await self._json(alias, system, user, _SLAYER_SCHEMA, max_tokens=700)
            t = data.get("target")
            ti = int(t) if isinstance(t, (int, float)) else None
            if ti in living:
                return {"target": ti}
            if ti == -1:  # explicit hold — a real decision, not a mask
                return {"target": None}
            raise botc.BotcAgentError(
                f"{alias} slayer returned illegal target {t!r} (living {living!r} or -1 to hold)"
            )

        return {}


# --------------------------------------------------------------------------
# Factories
# --------------------------------------------------------------------------
def make_night_agent(use_llm: bool = True) -> botc.NightAgent:
    return LLMNightAgent() if use_llm else botc.AutoNightAgent()


def make_day_agent(use_llm: bool = True) -> botc.DayAgent:
    return LLMDayAgent() if use_llm else botc.AutoDayAgent()
