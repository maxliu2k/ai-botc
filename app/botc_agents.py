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
    lines = ["\n\nSCRIPT SHEET (public: every player has it; not every character is in play). "
             "\"Each night*\" means every night except the first: on Night 1 the Imp does not kill and "
             "the Monk does not protect, so a quiet first night tells you nothing."]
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
    "- Read behaviour as well as words: who rushes, who ties or dodges votes, and claims that fit "
    "other people's information a little too neatly.\n"
    "- The dead keep playing: they talk, share what they learned and hold one ghost vote, but can't "
    "nominate."
)
# Evil-only guidance, from the same games. Goes in evil seats' context, never anyone else's.
EVIL_PLAYBOOK = (
    "You're evil. How strong evil teams play: coordinate early (the Demon gives each Minion a bluff "
    "in the first private talk). Kill players nobody is talking about and leave the town's suspects "
    "alive to be executed. If your claimed role gets information, invent information that fits its "
    "ability exactly, and keep it consistent day to day; sloppy fake info "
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
    # Tics that come out of the persona are welcome: they make the table fun to watch.
    return "{}Your manner at the table: {}".format("\n\n", line)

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
    "\n\nKEEP IT MOVING: ask at most ONE question, and only when you actually want that "
    "answer. Don't close by listing "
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
        user = (
            f"Night {game.state.night_number}. {brief}\n"
            f"Players you may target (seat=name): {_menu(game, list(legal_targets))}.\n"
            + (_KILL_TIP if action == "kill" else "")
            + "Tell the Storyteller in plain words what you want to do tonight — name your target(s) "
              "clearly. The Storyteller can already see the whole Grimoire — every role, alignment, "
              "and your team — so don't recap who your allies are or lay out your long game; just "
              "state the action. 1-2 sentences, no JSON."
        )
        return p.model_alias, _seat_system(game, player_id), _seat_turn(game, player_id, user)

    async def decide(self, game: "botc.BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        legal = [int(t) for t in (request.get("legal_targets") or [])]
        n = int(request.get("n_targets", 1))
        action = request.get("action", "")
        alias = game.player(player_id).model_alias
        brief = _ACTION_BRIEF.get(action, f"Resolve your night action ({action}).")
        user = (
            f"Night {request.get('night_number')}.\n"
            f"{brief}\n"
            f"Legal targets (seat=name): {_menu(game, legal)}.\n"
            + f"Return JSON with exactly {n} seat number(s) in \"targets\" (choose from the legal seats "
            f"above) and a one-sentence \"reason\"."
        )
        # No fallback: call_model_json raises if the model cannot return valid JSON,
        # and a parsed-but-unusable answer raises below. A crash is a crash — never a
        # heuristic quietly wearing the model's mask.
        data = await avalon.call_model_json(
            alias, _seat_system(game, player_id), _seat_turn(game, player_id, user), json_schema=_NIGHT_SCHEMA,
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
        game.feed(f"Night {game.state.night_number}, your action ({action}): "
                  + ", ".join(game.player(t).name for t in picks), to=[player_id])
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


def _who(game: "botc.BotcGame", seat: Any) -> Any:
    """'seat N Name' for a 0-based engine seat; passes anything else through."""
    return f"seat {_seat_out(seat)} {game.player(seat).name}" if isinstance(seat, int) else seat


_MEMORY_NOTE = (
    "\n\nYOUR MEMORY: every turn you are shown everything you have seen and said this game, in "
    "order: the public talk, your private talks, and what you and the Storyteller said to each "
    "other. Your private thinking does not carry over between turns, so keep your story "
    "straight from what you have already said."
)


def _seat_brief(game: "botc.BotcGame", player_id: int) -> Dict[str, Any]:
    """What this seat knows from the start. Almost never changes, so it stays in the cached prefix."""
    obs = game.build_day_observation(player_id)
    me = game.player(player_id)
    ctx: Dict[str, Any] = {
        "character": obs["self_character_name"], "team": obs["self_team"],
        "ability": botc.CHARACTERS[me.believed_character].ability,
        "alignment": obs["self_alignment"],
    }
    if me.team in botc.EVIL_TEAMS:
        ctx["evil_playbook"] = EVIL_PLAYBOOK
    if obs.get("known_evil"):
        # Renumber to the 1-based board: these rows carry raw engine indices.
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
                     "Never claim a role outside this list; it is probably in play and will be caught."),
        }
    elif game.player(player_id).team == botc.TEAM_MINION:
        ctx["your_bluffs"] = {
            "safe_to_claim": [],
            "note": ("You have no bluffs of your own; only your Demon knows 3 characters that "
                     "are NOT in play. Talk to your Demon privately early and ask which one to "
                     "claim, then claim exactly that. Until you have one, don't hard-claim a "
                     "Townsfolk: an invented claim is probably held by a real player."),
        }
    return ctx


def _seat_system(game: "botc.BotcGame", player_id: int) -> str:
    """The cached head of every call this seat makes: rules, voice, who it is."""
    p = game.player(player_id)
    return (f"{RULES}{VOICE}{_MEMORY_NOTE}{_persona(p.name)}\n\nYou are {p.name}, seat {_seat_out(player_id)}.\n"
            f"Your seat (JSON):\n{json.dumps(_seat_brief(game, player_id), ensure_ascii=False)}")


def _seat_status(game: "botc.BotcGame", player_id: int) -> Dict[str, Any]:
    """The board right now. Changes constantly, so it goes after the log, outside the cache."""
    obs = game.build_day_observation(player_id)
    ctx: Dict[str, Any] = {
        "now": phase_line(game),
        "day": obs["day_number"],
        "living": {str(_seat_out(i)): game.player(i).name for i in obs["living_player_ids"]},
        "alive_count": obs["alive_count"],
        "execution_threshold": obs["execution_threshold"],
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
    }
    if obs["my_night_info"]:   # headless games; in Storyteller games this arrives by chat and is in the log
        ctx["your_night_info"] = [
            {"night": e["night"], "kind": e["kind"], "payload": _payload_seats_out(e["payload"])}
            for e in obs["my_night_info"]
        ]
    me = game.player(player_id)
    if not me.alive:
        ctx["you_are_dead"] = ("You are dead, a ghost. You still talk, share what you learned and take "
                               "part in private talks; you can't nominate; your one ghost vote is "
                               + ("still available." if me.ghost_vote_available else "spent."))
    return ctx


def _seat_turn(game: "botc.BotcGame", player_id: int, ask: str) -> str:
    """One turn's user message. The log grows only at its end, so everything up to the last
    turn's end is served from the provider's cache; only what follows it is new."""
    return (f"EVERYTHING YOU HAVE SEEN AND SAID THIS GAME:\n{game.seat_log(player_id) or '(nothing yet)'}\n\n"
            f"THE BOARD RIGHT NOW:\n{json.dumps(_seat_status(game, player_id), ensure_ascii=False)}\n\n{ask}")


class LLMDayAgent(botc.DayAgent):
    def __init__(self, *, temperature: float = 0.6) -> None:
        self.temperature = temperature

    async def _json(self, alias: str, system: str, user: str, schema: Dict[str, Any],
                    *, max_tokens: int) -> Dict[str, Any]:
        # No fallback: a real model failure crashes visibly rather than a heuristic taking the turn.
        return await avalon.call_model_json(
            alias, system, user, json_schema=schema, max_tokens=max_tokens, temperature=self.temperature
        )

    def chat_prompt(self, game: "botc.BotcGame", player_id: int, message: str):
        """(alias, system, user) for the seat's private out-of-band chat with the Storyteller."""
        p = game.player(player_id)
        user = (
            "The human Storyteller is messaging you privately, out of band from the public game. You "
            "know you are an AI playing this game; don't pretend otherwise. Stay consistent with "
            "what your seat legitimately knows and don't invent information you couldn't have. The "
            "Storyteller can already see the whole Grimoire, so keep replies short and don't spell out "
            "who your allies are or narrate your long-term plan; answer what's actually asked. When "
            "the Storyteller gives you information (your character, a night result, private "
            "knowledge), react with exactly ONE short, in-character sentence: a real reaction or "
            "what it changes for you. Never a bare 'Understood.', never a speech.\n\n"
            f"Storyteller: {message}\n\nReply with just your message: no quotes, no JSON."
        )
        return p.model_alias, _seat_system(game, player_id), _seat_turn(game, player_id, user)

    def speak_prompt(self, game: "botc.BotcGame", player_id: int, progress: Any = None,
                     ask: str = ""):
        """(alias, system, user) for a PLAIN-TEXT public statement — used by the streaming
        path.  Same context as the JSON `speak` branch, but asks for the statement directly.
        ``progress`` = (turn, cap) of the moderated discussion: early turns react and theorise,
        late turns move toward who to nominate, so the talk heads somewhere instead of circling.
        ``ask`` replaces the instruction for a specific moment (final words, a nomination speech)."""
        p = game.player(player_id)
        if ask:
            return p.model_alias, _seat_system(game, player_id), _seat_turn(game, player_id, ask)
        if progress:
            turn, cap = progress
            stage = (f"(Public turn {turn} of about {cap}.) "
                     + ("It's early in the day: react to what's been said, give a read, or float a "
                        "theory about the setup." if turn <= max(2, cap // 2) else
                        "The day is getting on: if the Storyteller has announced that nominations "
                        "are open, you may nominate now (\"I nominate <name>\"); if not, say who "
                        "you'd want to nominate once they open, and why. Or argue for holding off."))
        else:
            stage = ("React to what's been said, give a read, or float a theory about the setup; or, "
                     "if the day is getting on, say who you'd want to nominate (or nominate them, if "
                     "the Storyteller has announced nominations are open).")
        user = (
            f"It's your turn to talk in the town square. {stage} Say it the way you would at a real "
            "table: 1-2 short sentences; a fragment or a joke is fine. Reply with just what you say "
            "out loud — no quotes, no JSON, no stage directions."
        )
        return p.model_alias, _seat_system(game, player_id), _seat_turn(game, player_id, user)

    def nominate_prompt(self, game: "botc.BotcGame", player_id: int):
        """(alias, system, user) for a PLAIN-TEXT nomination turn.  The seat speaks to the table;
        if it wants an execution it says 'I nominate <name>' and the Storyteller acts on it."""
        p = game.player(player_id)
        candidates = game.living_ids()   # includes yourself: self-nomination is legal and sometimes smart
        user = (
            "Nominations are open. Most days see several nominations even when nobody dies: "
            "nominating someone to hear them defend themselves is how the table gathers information, "
            "and you can nominate yourself if your role is spent or low-risk. You can also pass. If you "
            "nominate, say clearly \"I nominate <name>\" with one line of why. "
            f"Players you could nominate: {_menu(game, candidates)}. "
            "1-2 sentences, plain text — no JSON."
        )
        return p.model_alias, _seat_system(game, player_id), _seat_turn(game, player_id, user)

    async def act(self, game: "botc.BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        kind = request.get("kind")
        alias = game.player(player_id).model_alias
        system = _seat_system(game, player_id)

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
            data = await self._json(alias, system, _seat_turn(game, player_id, user), _PICK_SCHEMA, max_tokens=700)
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
                    alias, system, _seat_turn(game, player_id, user), request.get("on_delta") or (lambda _c: None),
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
            data = await self._json(alias, system, _seat_turn(game, player_id, user), _TEXT_SCHEMA, max_tokens=1200)
            return {"text": _clip(data.get("text"), 900)}  # empty text = deliberate silence, a real choice

        if kind == "whisper_request":
            cap = int(request.get("max_group_size", 3)) - 1
            others = [i for i in game.living_ids() if i != player_id]
            user = (
                f"Optionally huddle privately this round (mutual consent only). "
                f"List up to {cap} seat number(s) you want to whisper with, or an empty list to stay "
                f"in the square. Candidates: {_menu(game, others)}."
            )
            data = await self._json(alias, system, _seat_turn(game, player_id, user), _TARGETS_SCHEMA, max_tokens=700)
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
            data = await self._json(alias, system, _seat_turn(game, player_id, user), _NOMINATE_SCHEMA, max_tokens=900)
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
            raised = request.get("yes_names") or []
            after = request.get("still_to_vote") or []
            ctx = _seat_status(game, player_id)
            block = ctx["on_the_block"]
            need = max(ctx["execution_threshold"], (block["votes"] + 1) if block else 0)
            stakes = (f"{nominee_name} needs {need} hands to go on the block"
                      + (f", replacing {block['name']} ({block['votes']}); exactly {block['votes']} ties "
                         f"and clears the block" if block else "") + ". ")
            user = (
                f"A vote is underway to execute seat "
                f"{_seat_out(nominee) if isinstance(nominee, int) else '?'} ({nominee_name}). Hands go "
                f"up one at a time, clockwise from {nominee_name}'s left. "
                f"Raised so far: {', '.join(raised) or 'nobody'} ({len(raised)}). "
                f"Still to vote after you: {', '.join(after) or 'nobody, you are last'}. {stakes}"
                f"Raise your hand only if you would be content to see {nominee_name} die today; a "
                f"failed vote is normal. Set \"vote\" true to raise your hand, false to abstain, with "
                f"a brief \"statement\"."
            )
            data = await self._json(alias, system, _seat_turn(game, player_id, user), _VOTE_SCHEMA, max_tokens=700)
            return {"vote": bool(data["vote"]), "statement": _clip(data.get("statement"), 300)}

        if kind == "slayer":
            living = game.living_ids()
            user = (
                f"You may claim the Slayer and 'shoot' once. If you really are the Slayer this kills "
                f"the Demon; otherwise nothing happens but you reveal yourself. "
                f"Set \"target\" to a seat number to shoot, or -1 to hold. Living: {_menu(game, living)}."
            )
            data = await self._json(alias, system, _seat_turn(game, player_id, user), _SLAYER_SCHEMA, max_tokens=700)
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
