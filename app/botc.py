"""Blood on the Clocktower — Trouble Brewing engine (base layer).

This module implements the *foundation* of the BOTC mode, milestone 1 of the
agreed outline:

  * the full Trouble Brewing character registry (all 22 characters) as data,
  * the three-layer state model (player + hidden Grimoire + game state),
  * the seeded, fully *serial* setup pipeline (distribution -> character
    selection -> Baron/Drunk handling -> bag assembly + seating -> evil
    knowledge -> demon bluffs -> Fortune Teller red herring),
  * deterministic helpers the later night/day loops will consume
    (night-order generation, win-condition checks, observation building).

Design note on concurrency: night abilities resolve **strictly in series**
(the night order is meaningful). Only the daytime open discussion is allowed to
run agent calls in parallel. Nothing in this module is async; setup is
deterministic synchronous code driven by a seeded RNG.

The night/day game loops, the misinformation/registration engine, and the
Storyteller-agent interface are later milestones and intentionally not here yet.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import random
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import avalon

LOGGER = logging.getLogger("botc")

# --------------------------------------------------------------------------
# Teams
# --------------------------------------------------------------------------
TEAM_TOWNSFOLK = "townsfolk"
TEAM_OUTSIDER = "outsider"
TEAM_MINION = "minion"
TEAM_DEMON = "demon"

ALIGNMENT_GOOD = "GOOD"
ALIGNMENT_EVIL = "EVIL"

GOOD_TEAMS = {TEAM_TOWNSFOLK, TEAM_OUTSIDER}
EVIL_TEAMS = {TEAM_MINION, TEAM_DEMON}

# --------------------------------------------------------------------------
# Phases
# --------------------------------------------------------------------------
PHASE_SETUP = "SETUP"
PHASE_NIGHT = "NIGHT"
PHASE_DAWN = "DAWN"
PHASE_DAY_DISCUSSION = "DAY_DISCUSSION"
PHASE_NOMINATIONS = "NOMINATIONS"
PHASE_VOTE = "VOTE"
PHASE_EXECUTION = "EXECUTION"
PHASE_POSTGAME = "POSTGAME"
PHASE_GAME_OVER = "GAME_OVER"


# --------------------------------------------------------------------------
# Character registry — official botc.app / Pandemonium custom-script schema.
#
# CharacterDef mirrors the official role object: lowercase ``id``, lowercase
# ``team``, ``ability`` text, numeric ``firstNight``/``otherNight`` (0 = no
# wake), Storyteller ``*Reminder`` cues, ``reminders``/``remindersGlobal``
# token labels, ``setup`` flag, and ``jinxes``/``special``.  Engine-only
# behaviour (info payload kind, setup deltas, misregistration, on-death wake)
# lives in the separate ``_BEHAVIOR`` table below so this object stays a clean
# interchange record.
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class CharacterDef:
    id: str
    name: str
    team: str
    ability: str = ""
    firstNight: int = 0
    otherNight: int = 0
    firstNightReminder: str = ""
    otherNightReminder: str = ""
    reminders: Tuple[str, ...] = ()
    remindersGlobal: Tuple[str, ...] = ()
    setup: bool = False
    jinxes: Tuple[Dict[str, str], ...] = ()
    special: Tuple[Dict[str, Any], ...] = ()


# firstNight/otherNight use the canonical Trouble Brewing night-order numbers
# (0 = does not wake).  Only the *relative* order is load-bearing for the engine
# walk: Poisoner first; Monk before Imp; Imp before Empath.
_CHARACTER_LIST: List[CharacterDef] = [
    # ---- Townsfolk (13) ----
    CharacterDef("washerwoman", "Washerwoman", TEAM_TOWNSFOLK,
                 "You start knowing that 1 of 2 players is a particular Townsfolk.",
                 firstNight=33, firstNightReminder="Show a Townsfolk token, then point to two players.",
                 reminders=("Townsfolk", "Wrong")),
    CharacterDef("librarian", "Librarian", TEAM_TOWNSFOLK,
                 "You start knowing that 1 of 2 players is a particular Outsider. (Or that zero are in play.)",
                 firstNight=34, firstNightReminder="Show an Outsider token, then point to two players.",
                 reminders=("Outsider", "Wrong")),
    CharacterDef("investigator", "Investigator", TEAM_TOWNSFOLK,
                 "You start knowing that 1 of 2 players is a particular Minion.",
                 firstNight=35, firstNightReminder="Show a Minion token, then point to two players.",
                 reminders=("Minion", "Wrong")),
    CharacterDef("chef", "Chef", TEAM_TOWNSFOLK,
                 "You start knowing how many pairs of evil players there are.",
                 firstNight=36, firstNightReminder="Show the finger-count of evil pairs."),
    CharacterDef("empath", "Empath", TEAM_TOWNSFOLK,
                 "Each night, you learn how many of your 2 alive neighbours are evil.",
                 firstNight=37, otherNight=53,
                 firstNightReminder="Show the finger-count of evil living neighbours.",
                 otherNightReminder="Show the finger-count of evil living neighbours."),
    CharacterDef("fortuneteller", "Fortune Teller", TEAM_TOWNSFOLK,
                 "Each night, choose 2 players: you learn if either is a Demon. There is a good player that registers as a Demon to you.",
                 firstNight=38, otherNight=54,
                 firstNightReminder="The player points to two players; nod if either is the Demon (or the red herring).",
                 otherNightReminder="The player points to two players; nod if either is the Demon (or the red herring).",
                 reminders=("Red Herring",)),
    CharacterDef("undertaker", "Undertaker", TEAM_TOWNSFOLK,
                 "Each night*, you learn which character died by execution today.",
                 otherNight=55, otherNightReminder="Show the character token of the executed player.",
                 reminders=("Died Today",)),
    CharacterDef("monk", "Monk", TEAM_TOWNSFOLK,
                 "Each night*, choose a player (not yourself): they are safe from the Demon tonight.",
                 otherNight=12, otherNightReminder="The player points to a player; mark them Safe.",
                 reminders=("Safe",)),
    CharacterDef("ravenkeeper", "Ravenkeeper", TEAM_TOWNSFOLK,
                 "If you die at night, you are woken to choose a player: you learn their character.",
                 otherNight=52, otherNightReminder="If they died tonight: they point to a player; show that character token."),
    CharacterDef("virgin", "Virgin", TEAM_TOWNSFOLK,
                 "The 1st time you are nominated, if the nominator is a Townsfolk, they are executed immediately.",
                 reminders=("No Ability",)),
    CharacterDef("slayer", "Slayer", TEAM_TOWNSFOLK,
                 "Once per game, during the day, publicly choose a player: if they are the Demon, they die.",
                 reminders=("No Ability",)),
    CharacterDef("soldier", "Soldier", TEAM_TOWNSFOLK,
                 "You are safe from the Demon."),
    CharacterDef("mayor", "Mayor", TEAM_TOWNSFOLK,
                 "If only 3 players live & no execution occurs, your team wins. If you die at night, another player might die instead."),
    # ---- Outsiders (4) ----
    CharacterDef("butler", "Butler", TEAM_OUTSIDER,
                 "Each night, choose a player (not yourself): tomorrow, you may only vote if they are voting too.",
                 firstNight=39, otherNight=67,
                 firstNightReminder="The player points to their Master.",
                 otherNightReminder="The player points to their Master.",
                 reminders=("Master",)),
    CharacterDef("drunk", "Drunk", TEAM_OUTSIDER,
                 "You do not know you are the Drunk. You think you are a Townsfolk character, but you are not.",
                 setup=True, remindersGlobal=("Is The Drunk",)),
    CharacterDef("recluse", "Recluse", TEAM_OUTSIDER,
                 "You might register as evil & as a Minion or Demon, even if dead."),
    CharacterDef("saint", "Saint", TEAM_OUTSIDER,
                 "If you die by execution, your team loses."),
    # ---- Minions (4) ----
    CharacterDef("poisoner", "Poisoner", TEAM_MINION,
                 "Each night, choose a player: they are poisoned tonight and tomorrow day.",
                 firstNight=17, otherNight=8,
                 firstNightReminder="The player points to a player; mark them Poisoned.",
                 otherNightReminder="The player points to a player; mark them Poisoned.",
                 reminders=("Poisoned",)),
    CharacterDef("spy", "Spy", TEAM_MINION,
                 "Each night, you see the Grimoire. You might register as good & as a Townsfolk or Outsider, even if dead.",
                 # 49 / 68: the Spy goes LAST on both nights, after the Butler. It matters --
                 # earlier and the Grimoire it is shown has none of that night's info tokens on
                 # it yet (Washerwoman/Librarian/Investigator markers, the Fortune Teller's two
                 # picks, the Butler's master), and on later nights it has not seen the kill.
                 firstNight=49, otherNight=68,
                 firstNightReminder="Show the Grimoire for as long as the Spy needs.",
                 otherNightReminder="Show the Grimoire for as long as the Spy needs."),
    CharacterDef("scarletwoman", "Scarlet Woman", TEAM_MINION,
                 "If there are 5 or more players alive & the Demon dies, you become the Demon. (Travellers don't count.)",
                 otherNight=19,
                 otherNightReminder="If the Scarlet Woman became the Demon today, show them the YOU ARE token, then the Demon token.",
                 reminders=("Is The Demon",)),
    CharacterDef("baron", "Baron", TEAM_MINION,
                 "There are extra Outsiders in play. [+2 Outsiders]",
                 setup=True),
    # ---- Demon (1) ----
    CharacterDef("imp", "Imp", TEAM_DEMON,
                 "Each night*, choose a player: they die. If you kill yourself this way, a Minion becomes the Imp.",
                 otherNight=24, otherNightReminder="The player points to a player; that player dies.",
                 # "Starpass" is OURS, not in the official roles.json (which lists only "Dead").
                 # A real Storyteller need — it marks the Imp killing itself so a Minion becomes the
                 # Imp — but do not "correct" it back by diffing against the official data.
                 reminders=("Dead", "Starpass")),
]

CHARACTERS: Dict[str, CharacterDef] = {c.id: c for c in _CHARACTER_LIST}

# Engine-only behaviour, keyed by character id (NOT part of the official schema,
# kept out of CharacterDef so the schema object stays interchange-clean).
#   info        -> the truthful payload the (harness) resolver computes
#   action      -> the night choice the resolver asks the player agent for
#   setup_delta -> team-count adjustment at setup (Baron)
#   registers_as-> Recluse/Spy misregistration hint
#   wake:on_death-> kept off the scheduled walk (Ravenkeeper wakes only if it dies)
_BEHAVIOR: Dict[str, Dict[str, Any]] = {
    "washerwoman": {"info": "one_of_two_is_townsfolk"},
    "librarian": {"info": "one_of_two_is_outsider_or_zero"},
    "investigator": {"info": "one_of_two_is_minion"},
    "chef": {"info": "adjacent_evil_pair_count"},
    "empath": {"info": "living_neighbor_evil_count"},
    "fortuneteller": {"info": "demon_among_two_yes_no", "action": "fortune_teller"},
    "undertaker": {"info": "executed_character"},
    "monk": {"action": "protect"},
    "ravenkeeper": {"info": "learned_character", "wake": "on_death"},
    "virgin": {"trigger": "nomination"},
    "slayer": {"day_ability": "slayer"},
    "soldier": {"demon_immune": True},
    "mayor": {"win_mod": True},
    "butler": {"action": "butler"},
    "drunk": {"malfunction": True},
    "recluse": {"registers_as": "evil_variable"},
    "saint": {"lose_if_executed": True},
    "poisoner": {"action": "poison"},
    "spy": {"info": "sees_grimoire", "registers_as": "good_variable"},
    "scarletwoman": {"transform": True},
    "baron": {"setup_delta": {TEAM_OUTSIDER: 2, TEAM_TOWNSFOLK: -2}},
    "imp": {"action": "kill"},
}


def behavior_of(character_id: str) -> Dict[str, Any]:
    return _BEHAVIOR.get(character_id, {})


def setup_delta_of(character_id: str) -> Dict[str, int]:
    return dict(_BEHAVIOR.get(character_id, {}).get("setup_delta", {}))


TOWNSFOLK_IDS = [c.id for c in _CHARACTER_LIST if c.team == TEAM_TOWNSFOLK]
OUTSIDER_IDS = [c.id for c in _CHARACTER_LIST if c.team == TEAM_OUTSIDER]
MINION_IDS = [c.id for c in _CHARACTER_LIST if c.team == TEAM_MINION]
DEMON_IDS = [c.id for c in _CHARACTER_LIST if c.team == TEAM_DEMON]

# player_count -> (townsfolk, outsider, minion, demon).  Standard TB table 5..15.
DISTRIBUTION: Dict[int, Tuple[int, int, int, int]] = {
    5: (3, 0, 1, 1),
    6: (3, 1, 1, 1),
    7: (5, 0, 1, 1),
    8: (5, 1, 1, 1),
    9: (5, 2, 1, 1),
    10: (7, 0, 2, 1),
    11: (7, 1, 2, 1),
    12: (7, 2, 2, 1),
    13: (9, 0, 3, 1),
    14: (9, 1, 3, 1),
    15: (9, 2, 3, 1),
}


def team_of(character_id: str) -> str:
    return CHARACTERS[character_id].team


def is_good_character(character_id: str) -> bool:
    return CHARACTERS[character_id].team in GOOD_TEAMS


# --------------------------------------------------------------------------
# State model
# --------------------------------------------------------------------------
@dataclass
class BotcPlayer:
    player_id: int
    name: str
    model_alias: str
    character: str               # TRUE character id (Grimoire truth)
    team: str                    # TRUE team
    believed_character: str      # what the player thinks they are (Drunk lies; else == character)
    alive: bool = True
    is_ghost: bool = False
    ghost_vote_available: bool = True
    # ST override of good/evil independent of the character's team (registration,
    # homebrew, or manual rulings).  None = derive from the character's team.
    alignment_override: Optional[str] = None
    # transient night status (set by later milestones)
    poisoned: bool = False
    protected_tonight: bool = False
    used_oneshot: Dict[str, bool] = field(default_factory=dict)
    # This seat's own subjective read of the table — a private belief "grimoire" the
    # model authors and revises on its own turns (who it thinks each other seat is,
    # candidate roles it hasn't ruled out, trust, suspected bluffs, prime suspects).
    # None until the seat first acts.  Never ground truth — it's what the AI believes.

    @property
    def alignment(self) -> str:
        if self.alignment_override in (ALIGNMENT_GOOD, ALIGNMENT_EVIL):
            return self.alignment_override
        return ALIGNMENT_EVIL if self.team in EVIL_TEAMS else ALIGNMENT_GOOD


@dataclass
class ReminderToken:
    seat: int
    token: str
    character: str               # the character this token belongs to (its icon)
    kind: str = "reminder"       # reminder | bluff (what an evil player is claiming) | custom (ST free text)


@dataclass
class Grimoire:
    """The Storyteller-only hidden ground truth."""
    true_characters: Dict[int, str]
    demon_seat: Optional[int]
    minion_seats: List[int]
    drunk_seat: Optional[int] = None
    red_herring_seat: Optional[int] = None
    demon_bluffs: List[str] = field(default_factory=list)
    reminder_tokens: List[ReminderToken] = field(default_factory=list)
    night_log: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class BotcGameState:
    players: List[BotcPlayer]
    grimoire: Grimoire
    current_phase: str
    day_number: int = 0
    night_number: int = 1
    game_over: bool = False
    winner: Optional[str] = None
    win_reason: Optional[str] = None
    public_log: List[Dict[str, Any]] = field(default_factory=list)
    whisper_log: List[Dict[str, Any]] = field(default_factory=list)
    night_info_log: List[Dict[str, Any]] = field(default_factory=list)
    feed: List[Dict[str, Any]] = field(default_factory=list)   # everything said or told, in order
    deaths_history: List[Dict[str, Any]] = field(default_factory=list)
    executions_history: List[Dict[str, Any]] = field(default_factory=list)
    nominations_today: List[Dict[str, Any]] = field(default_factory=list)
    nominators_used: set = field(default_factory=set)
    nominees_used: set = field(default_factory=set)
    votes_today: Dict[int, Any] = field(default_factory=dict)
    on_the_block: Optional[int] = None
    on_the_block_tally: int = 0
    # Storyteller games: the Slayer shot waiting for a ruling ({"shooter", "target"}), and every
    # shot ruled on, real or bluffed ({"day", "shooter", "target", "died"}).
    pending_shot: Optional[Dict[str, Any]] = None
    slayer_shots: List[Dict[str, Any]] = field(default_factory=list)


class BotcSetupError(ValueError):
    pass


class BotcAgentError(RuntimeError):
    """An agent failed to produce a usable decision.

    Raised (never swallowed) so a broken or unreachable model crashes the game
    with a real error instead of a heuristic silently standing in for it.  The
    deterministic ``Auto*`` agents never raise this, so headless runs stay robust.
    """


# --------------------------------------------------------------------------
# The game
# --------------------------------------------------------------------------
class BotcGame:
    """Trouble Brewing game.  Construction performs the full setup pipeline.

    Discretionary setup choices (which legal character set, who the Drunk
    believes they are, the demon's 3 bluffs, the Fortune Teller red herring) are
    made here with an unseeded RNG, so every game is a fresh deal.  In the
    interactive product these slots are the human Storyteller's decisions; the
    engine still owns legality, exactly as it does now.

    ``force_characters`` lets tests pin an exact in-play set (must satisfy the
    distribution after setup modifiers such as the Baron).
    """

    def __init__(
        self,
        seat_models: List[str],
        *,
        force_characters: Optional[List[str]] = None,
        pick_bluffs: bool = True,
        enforce_distribution: bool = True,
    ) -> None:
        seat_count = len(seat_models)
        if seat_count not in DISTRIBUTION:
            raise BotcSetupError(
                f"Trouble Brewing supports {min(DISTRIBUTION)}-{max(DISTRIBUTION)} players, got {seat_count}."
            )
        # Unseeded: every game is a fresh, non-reproducible deal.
        self.rng = random.Random()
        self.seat_count = seat_count

        in_play = self._select_characters(seat_count, force_characters)
        self._validate_in_play(seat_count, in_play, enforce_distribution=enforce_distribution)

        # Assign the (true) character tokens to seats in random order.
        tokens = list(in_play)
        self.rng.shuffle(tokens)

        players: List[BotcPlayer] = []
        drunk_seat: Optional[int] = None
        for seat, (alias, character) in enumerate(zip(seat_models, tokens)):
            believed = character
            if character == "drunk":
                believed = self._pick_drunk_belief(in_play)
                drunk_seat = seat
            players.append(
                BotcPlayer(
                    player_id=seat,
                    name=alias,
                    model_alias=alias,
                    character=character,
                    team=team_of(character),
                    believed_character=believed,
                )
            )

        demon_seat = next((p.player_id for p in players if p.team == TEAM_DEMON), None)
        minion_seats = [p.player_id for p in players if p.team == TEAM_MINION]

        grimoire = Grimoire(
            true_characters={p.player_id: p.character for p in players},
            demon_seat=demon_seat,
            minion_seats=minion_seats,
            drunk_seat=drunk_seat,
        )

        # Structural reminder tokens known at setup.
        if drunk_seat is not None:
            grimoire.reminder_tokens.append(ReminderToken(drunk_seat, "Is The Drunk", "drunk"))

        # Demon bluffs: 3 good characters genuinely not in play.  In the interactive
        # ST flow this is the Storyteller's choice, so the deal leaves it empty
        # (pick_bluffs=False) for the ST to fill; the auto/test harness auto-picks.
        grimoire.demon_bluffs = self._pick_demon_bluffs(players) if pick_bluffs else []

        # Fortune Teller red herring: a good player who always pings as Demon to the FT.
        if any(p.character == "fortuneteller" for p in players):
            grimoire.red_herring_seat = self._pick_red_herring(players)
            if grimoire.red_herring_seat is not None:
                grimoire.reminder_tokens.append(
                    ReminderToken(grimoire.red_herring_seat, "Red Herring", "fortuneteller")
                )

        self.state = BotcGameState(
            players=players,
            grimoire=grimoire,
            current_phase=PHASE_NIGHT,
            day_number=0,
            night_number=1,
        )

    # ---- setup helpers ----------------------------------------------------
    def _sample(self, pool: List[str], k: int) -> List[str]:
        if k <= 0:
            return []
        if k > len(pool):
            raise BotcSetupError(f"Cannot draw {k} from a pool of {len(pool)}.")
        return self.rng.sample(sorted(pool), k)

    def _select_characters(self, seat_count: int, force: Optional[List[str]]) -> List[str]:
        if force is not None:
            chosen = list(force)
            for cid in chosen:
                if cid not in CHARACTERS:
                    raise BotcSetupError(f"Unknown character '{cid}'.")
            return chosen

        base_tf, base_out, base_min, base_dem = DISTRIBUTION[seat_count]
        demon = self._sample(DEMON_IDS, base_dem)
        minions = self._sample(MINION_IDS, base_min)

        # Apply setup modifiers (Baron is the only one in TB).
        out_count, tf_count = base_out, base_tf
        for cid in demon + minions:
            for team, delta in setup_delta_of(cid).items():
                if team == TEAM_OUTSIDER:
                    out_count += delta
                elif team == TEAM_TOWNSFOLK:
                    tf_count += delta
        out_count = max(0, min(out_count, len(OUTSIDER_IDS)))
        tf_count = max(0, seat_count - base_dem - base_min - out_count)

        outsiders = self._sample(OUTSIDER_IDS, out_count)
        townsfolk = self._sample(TOWNSFOLK_IDS, tf_count)
        return demon + minions + outsiders + townsfolk

    def _validate_in_play(self, seat_count: int, in_play: List[str],
                          enforce_distribution: bool = True) -> None:
        # Structural guards always apply: one distinct token per seat.
        if len(in_play) != seat_count:
            raise BotcSetupError(f"Need {seat_count} characters, got {len(in_play)}.")
        if len(set(in_play)) != len(in_play):
            raise BotcSetupError("Duplicate characters in play are not allowed in Trouble Brewing.")
        # The team-distribution guideline is advisory for a human Storyteller (e.g.
        # Drunk shenanigans or off-standard experiments), so it can be waived.
        if not enforce_distribution:
            return
        counts = {TEAM_TOWNSFOLK: 0, TEAM_OUTSIDER: 0, TEAM_MINION: 0, TEAM_DEMON: 0}
        for cid in in_play:
            counts[team_of(cid)] += 1
        base_tf, base_out, base_min, base_dem = DISTRIBUTION[seat_count]
        exp_out, exp_tf = base_out, base_tf
        for cid in in_play:
            for team, delta in setup_delta_of(cid).items():
                if team == TEAM_OUTSIDER:
                    exp_out += delta
                elif team == TEAM_TOWNSFOLK:
                    exp_tf += delta
        expected = {TEAM_TOWNSFOLK: exp_tf, TEAM_OUTSIDER: exp_out,
                    TEAM_MINION: base_min, TEAM_DEMON: base_dem}
        if counts != expected:
            raise BotcSetupError(
                f"Illegal setup for {seat_count} players: have {counts}, expected {expected} "
                f"(after setup modifiers)."
            )

    def _pick_drunk_belief(self, in_play: List[str]) -> str:
        remaining = sorted(set(TOWNSFOLK_IDS) - set(in_play))
        if not remaining:                       # pathological; fall back to any townsfolk
            remaining = sorted(TOWNSFOLK_IDS)
        return self.rng.choice(remaining)

    def _pick_demon_bluffs(self, players: List[BotcPlayer]) -> List[str]:
        in_play_true = {p.character for p in players}
        believed = {p.believed_character for p in players}
        good_pool = sorted(
            cid for cid in (TOWNSFOLK_IDS + OUTSIDER_IDS)
            if cid not in in_play_true and cid not in believed
        )
        k = min(3, len(good_pool))
        return self.rng.sample(good_pool, k)

    def _pick_red_herring(self, players: List[BotcPlayer]) -> Optional[int]:
        good_seats = sorted(p.player_id for p in players if p.team in GOOD_TEAMS)
        if not good_seats:
            return None
        return self.rng.choice(good_seats)

    # ---- basic queries ----------------------------------------------------
    def player(self, player_id: int) -> BotcPlayer:
        return self.state.players[player_id]

    def call_name(self, player_id: int) -> str:
        """What the table calls this player in everything the seats read: the model's short
        alias (Sol, Kimi, Pro...), plus the seat number when two seats share a model.

        Full display names leaked two names per seat: the log said "Gemini 4 Neon" while the
        Storyteller's vote lines (and the pronoun note) said "Pro", and players shortened
        "Kimi K3.1 Pro" to "Pro" too, so one name meant two people and votes were misread."""
        p = self.state.players[player_id]
        base = p.model_alias or p.name
        if sum(1 for q in self.state.players if (q.model_alias or q.name) == base) > 1:
            return f"{base} {player_id + 1}"
        return base

    def living_players(self) -> List[BotcPlayer]:
        return [p for p in self.state.players if p.alive]

    def living_ids(self) -> List[int]:
        return [p.player_id for p in self.living_players()]

    def evil_ids(self) -> List[int]:
        return [p.player_id for p in self.state.players if p.team in EVIL_TEAMS]

    def demon_seat(self) -> Optional[int]:
        return next((p.player_id for p in self.state.players if p.team == TEAM_DEMON and p.alive), None)

    def characters_in_play(self) -> List[str]:
        return [p.character for p in self.state.players]

    def seat_to_left(self, seat: int) -> int:
        return (seat + 1) % self.seat_count

    def seat_to_right(self, seat: int) -> int:
        return (seat - 1) % self.seat_count

    def living_neighbors(self, seat: int) -> Tuple[Optional[int], Optional[int]]:
        """Nearest living players clockwise and counter-clockwise (for the Empath)."""
        n = self.seat_count
        left = right = None
        for step in range(1, n):
            cand = (seat + step) % n
            if self.state.players[cand].alive:
                left = cand
                break
        for step in range(1, n):
            cand = (seat - step) % n
            if self.state.players[cand].alive:
                right = cand
                break
        return left, right

    # ---- night order (pure, used by the later serial night loop) ----------
    def _wake_index(self, player: BotcPlayer, *, first_night: bool) -> Optional[int]:
        # The Drunk wakes on the schedule of the character it *believes* it is.
        cdef = CHARACTERS[player.believed_character]
        # Ravenkeeper (wake:on_death) is not on the scheduled walk — it is woken by
        # ``_resolve_imp`` when it dies at night, so exclude it here.
        if behavior_of(cdef.id).get("wake") == "on_death":
            return None
        order = cdef.firstNight if first_night else cdef.otherNight
        # 0 (the schema's "does not wake") and negative are never scheduled.
        return order if order and order > 0 else None

    def first_night_order(self) -> List[Tuple[str, Optional[int]]]:
        """Ordered first-night steps: meta steps then character wakes.

        Returns a list of ``(kind, seat)`` where kind is "minion_info",
        "demon_info", or "character".
        """
        steps: List[Tuple[str, Optional[int]]] = []
        if any(p.team == TEAM_MINION for p in self.state.players):
            steps.append(("minion_info", None))
        if any(p.team == TEAM_DEMON for p in self.state.players):
            steps.append(("demon_info", None))
        steps.extend(self._character_wakes(first_night=True))
        return steps

    def other_night_order(self) -> List[Tuple[str, int]]:
        return self._character_wakes(first_night=False)

    def _character_wakes(self, *, first_night: bool) -> List[Tuple[str, int]]:
        wakes: List[Tuple[int, int]] = []
        for p in self.state.players:
            if not p.alive:
                continue
            idx = self._wake_index(p, first_night=first_night)
            if idx is not None:
                wakes.append((idx, p.player_id))
        wakes.sort(key=lambda t: (t[0], t[1]))
        return [("character", seat) for _idx, seat in wakes]

    # ---- win conditions ---------------------------------------------------
    def declare_winner(self, team: str, reason: str) -> str:
        """Lock in a winner once.  Event-driven outcomes (Saint, Mayor) call this
        directly; the first declaration wins, giving an explicit precedence."""
        if not self.state.game_over:
            self.state.game_over = True
            self.state.winner = team
            self.state.win_reason = reason
        return self.state.winner

    def evaluate_win(self) -> Optional[str]:
        """The single authoritative win checklist, safe to call at any checkpoint.

        Precedence (first match wins; earlier event-driven declarations are kept):
          1. Already decided (Saint-executed / Mayor / a prior call) -> keep it.
          2. No living Demon -> GOOD.  By this point any Scarlet-Woman catch has
             already fired inside ``record_death``, so "no living Demon" is the
             true state, not a premature good win.
          3. Only two players alive -> EVIL.  This is NOT a "parity" rule: with
             3+ alive, Good can still execute the Demon even when the living are
             evil-majority, because dead players keep a one-shot ghost vote.  So
             Evil wins only at the final two, never merely at living-parity.
        Saint and Mayor are not structural, so they are declared by their
        handlers (``resolve_execution``) rather than re-derived here.
        """
        if self.state.game_over and self.state.winner:
            return self.state.winner
        if self.demon_seat() is None:
            return self.declare_winner(ALIGNMENT_GOOD, "demon_dead")
        if len(self.living_ids()) <= 2:
            return self.declare_winner(ALIGNMENT_EVIL, "two_players_left")
        return None

    # Backwards-compatible alias.
    def check_win(self) -> Optional[str]:
        return self.evaluate_win()

    def _maybe_scarlet_woman_catch(self) -> bool:
        """When the Demon dies with 5+ alive, an able Scarlet Woman becomes the Demon.

        Called from ``record_death`` right after a true Demon is marked dead, so
        win evaluation never prematurely awards Good while a catch is pending.
        The Imp self-kill / star-pass succession is handled in milestone 6.
        """
        if self.demon_seat() is not None:
            return False  # a Demon is still alive; nothing to catch
        # "5 or more players alive when the Demon dies" — the Demon is already
        # marked dead here, so living + the just-dead Demon must be >= 5.
        if len(self.living_ids()) + 1 < 5:
            return False
        sw = next((p for p in self.state.players
                   if p.alive and p.character == "scarletwoman" and not self.is_impaired(p)), None)
        if sw is None:
            return False
        sw.character = "imp"
        sw.team = TEAM_DEMON
        self.state.grimoire.true_characters[sw.player_id] = "imp"
        self.state.grimoire.demon_seat = sw.player_id
        if sw.player_id in self.state.grimoire.minion_seats:
            self.state.grimoire.minion_seats.remove(sw.player_id)
        self.state.grimoire.reminder_tokens.append(ReminderToken(sw.player_id, "Is The Demon", "scarletwoman"))
        return True

    # ---- night-state mutation --------------------------------------------
    def is_impaired(self, player: BotcPlayer) -> bool:
        """True when an ability malfunctions: poisoned (this night) or the Drunk.

        Milestone 2 uses this to gate *active effects* (a poisoned Monk does not
        protect, a poisoned Imp does not kill).  Fabricating false *information*
        for an impaired info role is deferred to the Storyteller agent
        (milestone 5); for now impaired info roles still receive the truth, but
        each delivery is tagged ``impaired`` so it is easy to reroute later.
        """
        return bool(player.poisoned) or player.character == "drunk"

    def reset_night_status(self) -> None:
        """Wear off the previous night's poison/protection at dusk."""
        for p in self.state.players:
            p.poisoned = False
            p.protected_tonight = False
        self.state.grimoire.reminder_tokens = [
            t for t in self.state.grimoire.reminder_tokens
            if t.token not in ("Poisoned", "Safe", "Master")
        ]

    def record_death(self, player_id: int, cause: str) -> Optional[Dict[str, Any]]:
        p = self.player(player_id)
        if not p.alive:
            return None
        was_demon = p.team == TEAM_DEMON
        p.alive = False
        p.is_ghost = True
        rec = {
            "phase": self.state.current_phase,
            "day_number": self.state.day_number,
            "night_number": self.state.night_number,
            "player_id": player_id,
            "name": p.name,
            "cause": cause,
        }
        self.state.deaths_history.append(rec)
        # Any Demon death may be caught by the Scarlet Woman (execution, slayer, ...).
        if was_demon:
            self._maybe_scarlet_woman_catch()
        return rec

    def record_execution(self, player_id: int) -> Dict[str, Any]:
        p = self.player(player_id)
        rec = {
            "day_number": self.state.day_number,
            "player_id": player_id,
            "name": p.name,
            "character": p.character,  # Grimoire truth; the Undertaker reads this next night
        }
        self.state.executions_history.append(rec)
        return rec

    # ---- Storyteller-mode records -------------------------------------------
    # In ST mode the grimoire is edited by hand, so nothing wrote these histories: every seat's
    # context said "no deaths, no nominations, nobody on the block" all game. These log what the
    # Storyteller did, with no rulings of their own.
    def st_log_death(self, seat: int, cause: str, by: Optional[str] = None) -> None:
        """Record a death the ST applied (st_set_alive already flipped the seat). Unlike
        record_death there is no Scarlet Woman side effect: in ST mode that's the ST's call.
        ``cause`` is "execution", "day" or "night"; ``by`` is what the ST said did it: "virgin"
        (an execution), "slayer" or "other" by day, "demon" or "other" by night."""
        p = self.player(seat)
        rec = {
            "phase": self.state.current_phase, "day_number": self.state.day_number,
            "night_number": self.state.night_number, "player_id": seat, "name": p.name, "cause": cause,
        }
        if by:
            rec["by"] = by
        self.state.deaths_history.append(rec)
        if cause == "execution":
            self.record_execution(seat)

    def st_unlog_death(self, seat: int) -> None:
        """The ST revived a seat (usually a misclick): drop its latest recorded death."""
        deaths = self.state.deaths_history
        for i in range(len(deaths) - 1, -1, -1):
            if deaths[i].get("player_id") == seat:
                if deaths.pop(i).get("cause") == "execution":
                    ex = self.state.executions_history
                    for j in range(len(ex) - 1, -1, -1):
                        if ex[j].get("player_id") == seat:
                            ex.pop(j)
                            break
                return

    def st_record_nomination(self, nominator: int, nominee: int, voters: List[int],
                             on_block: bool, clear_block: bool = False) -> Dict[str, Any]:
        """Record a nomination the ST ran: who nominated whom, the raised hands, and whether
        the ST put the nominee on the block (Mark) or not (Close). ``clear_block``: the vote
        tied whoever was up, which empties the block (nobody dies). The tally stays, as it does
        in ``tally_vote``: a later nominee has to beat the tied count, not just reach a majority,
        and ``threshold`` records that real need rather than the bare majority."""
        st = self.state
        self.player(nominator), self.player(nominee)          # validate both seats
        need = self.execution_threshold()
        if st.on_the_block_tally and st.on_the_block != nominee:
            need = max(need, st.on_the_block_tally + 1)
        hands = sorted({int(v) for v in voters})
        for v in hands:   # a dead player's raised hand is their one ghost vote, gone for good
            if not self.player(v).alive:
                self.player(v).ghost_vote_available = False
        st.nominators_used.add(nominator)
        st.nominees_used.add(nominee)
        rec = {"day": st.day_number, "nominator": nominator, "nominee": nominee, "yes": len(hands),
               "voters": hands, "threshold": need, "on_block": bool(on_block)}
        st.nominations_today.append(rec)
        if on_block:
            st.on_the_block = nominee
            st.on_the_block_tally = len(hands)
        elif clear_block:
            st.on_the_block = None   # a tie: nobody dies, but the count to beat stays
        return rec

    # ---- Storyteller controls (human-driven grimoire editing) -------------
    # These mutate the ground-truth Grimoire directly for the interactive ST
    # console.  The engine validates ids/seats but makes no rulings of its own —
    # the human Storyteller decides everything (see the alignment plan §2.5).
    def _recompute_evil_seats(self) -> None:
        g = self.state.grimoire
        g.demon_seat = next((p.player_id for p in self.state.players if p.team == TEAM_DEMON), None)
        g.minion_seats = [p.player_id for p in self.state.players if p.team == TEAM_MINION]

    def st_set_character(self, seat: int, character_id: str, *, believed: Optional[str] = None) -> None:
        if character_id not in CHARACTERS:
            raise BotcSetupError(f"Unknown character '{character_id}'.")
        p = self.player(seat)
        p.character = character_id
        p.team = team_of(character_id)
        # A Drunk still believes a Townsfolk; otherwise belief tracks the truth.
        p.believed_character = believed if believed is not None else character_id
        p.alignment_override = None  # changing the character resets to the natural alignment
        self.state.grimoire.true_characters[seat] = character_id
        self.state.grimoire.drunk_seat = next(
            (q.player_id for q in self.state.players if q.character == "drunk"), None)
        self._recompute_evil_seats()

    def st_toggle_alignment(self, seat: int) -> None:
        """Flip a seat between good and evil without changing its character."""
        p = self.player(seat)
        p.alignment_override = ALIGNMENT_GOOD if p.alignment == ALIGNMENT_EVIL else ALIGNMENT_EVIL

    def st_set_alive(self, seat: int, alive: bool) -> None:
        p = self.player(seat)
        p.alive = bool(alive)
        p.is_ghost = not p.alive
        if p.alive:
            p.ghost_vote_available = True

    # ---- Slayer shots in Storyteller games -----------------------------------
    # Anyone living may claim Slayer and shoot: a bluffed shot is part of the game. So a shot is
    # opened for whoever says it, and everything the table hears afterwards is worded the same
    # whether it was real, poisoned, badly aimed or a bluff. Only the Storyteller sees why.
    def has_shot(self, seat: int) -> bool:
        """This seat has already taken (or faked) its one Slayer shot."""
        return (any(x["shooter"] == seat for x in self.state.slayer_shots)
                or any(t.seat == seat and t.character == "slayer" and t.token == "No Ability"
                       for t in self.state.grimoire.reminder_tokens))

    def slayer_reading(self, shooter: int, target: int) -> Dict[str, Any]:
        """What the grimoire says this shot does, and why, for the Storyteller's eyes only.
        Advice, not a ruling: a Recluse may register as the Demon, for one."""
        p, t = self.player(shooter), self.player(target)
        me, them = self.call_name(shooter), self.call_name(target)
        poisoned = p.poisoned or any(k.seat == shooter and k.kind == "reminder" and k.character == "poisoner"
                                     for k in self.state.grimoire.reminder_tokens)
        if p.character == "drunk" and p.believed_character == "slayer":
            why = f"{me} is the Drunk"
        elif p.character != "slayer":
            why = f"a bluff: {me} is the {CHARACTERS[p.character].name}"
        elif self.has_shot(shooter):
            why = f"{me} has already used the ability"
        elif poisoned:
            why = f"{me} is poisoned"
        elif not t.alive:
            why = f"{them} is already dead"
        elif t.team == TEAM_DEMON:
            return {"kills": True, "why": f"a real shot, and {them} is the {CHARACTERS[t.character].name}"}
        elif any(k.seat == target and k.token == "Is The Demon" for k in self.state.grimoire.reminder_tokens):
            return {"kills": True, "why": f"a real shot, and {them} is marked as the Demon"}   # Scarlet Woman, not swapped yet
        elif t.character == "recluse":
            why = f"a real shot, but {them} is the Recluse (who may register as the Demon)"
        else:
            why = f"a real shot, but {them} is the {CHARACTERS[t.character].name}"
        return {"kills": False, "why": why}

    def st_open_shot(self, shooter: int, target: int) -> None:
        """Put a shot in front of the Storyteller. Nothing has happened yet."""
        if not (0 <= shooter < self.seat_count and 0 <= target < self.seat_count):
            raise ValueError("no such seat")
        if "NIGHT" in self.state.current_phase:
            raise ValueError("a Slayer shot happens during the day")
        if self.state.game_over:
            raise ValueError("the game is over")
        if not self.player(shooter).alive:
            raise ValueError(f"{self.call_name(shooter)} is dead and can't shoot")
        if self.state.pending_shot:
            raise ValueError("rule on the shot already waiting first")
        self.state.pending_shot = {"shooter": shooter, "target": target}

    def st_rule_shot(self, dies: Optional[bool]) -> Optional[Dict[str, Any]]:
        """Settle the waiting shot: the target dies, nothing happens, or (None) it was never a shot.
        Returns the public entry announcing it, or None when there was nothing to announce."""
        shot = self.state.pending_shot
        if not shot:
            raise ValueError("no Slayer shot is waiting")
        if dies and not self.player(shot["target"]).alive:
            raise ValueError(f"{self.call_name(shot['target'])} is already dead")
        self.state.pending_shot = None
        if dies is None:
            return None
        shooter, target = shot["shooter"], shot["target"]
        p = self.player(shooter)
        if p.believed_character == "slayer" and not self.has_shot(shooter):
            self.st_add_reminder(shooter, "No Ability", "slayer")   # spent, hit or miss (the Drunk's too)
        self.state.slayer_shots.append({"day": self.state.day_number, "shooter": shooter,
                                        "target": target, "died": bool(dies)})
        them = self.call_name(target)
        entry = self.append_public(-1, f"{self.call_name(shooter)} claims Slayer and shoots "
                                       f"{'themselves' if target == shooter else them}. "
                                       f"{f'{them} dies.' if dies else 'Nothing happens.'}", "st")
        if dies:
            self.st_set_alive(target, False)
            self.st_log_death(target, "day", by="slayer")
        return entry

    def st_set_ghost_vote(self, seat: int, available: bool) -> None:
        self.player(seat).ghost_vote_available = bool(available)

    def st_add_reminder(self, seat: int, token: str, character: str,
                        kind: str = "reminder") -> None:
        """Place a token on a seat.  Three kinds, each with its own rule — none of them
        guesses, because a token the ST can't account for is worse than an error:

        ``reminder`` — a real script token.  ``character`` is which character's it is:
            three characters each own a "Wrong", so the PAIR is the identity, and the
            character is what the icon is drawn from.  An unknown pair raises.
        ``bluff`` — what an evil player is claiming to be.  Free choice of character
            (the ST may mark a bluff that isn't one of the demon's three), but it must
            be a real character, since the whole point is to show its token.
        ``custom`` — the ST's own words.  No character, so no icon; any text but blank.
        """
        self.player(seat)  # bounds check
        if kind == "custom":
            if not str(token).strip():
                raise ValueError("a custom reminder needs some text")
            character = ""
        elif kind == "bluff":
            if character not in CHARACTERS:
                raise ValueError(f"cannot bluff {character!r}: not a character")
            token = CHARACTERS[character].name
            # A bluff MOVES: it is one object, and it is now on a player rather than sitting in the
            # demon's set.  Done here rather than as a second op from the UI so the bar and the board
            # can never disagree about where it is.  st_remove_reminder puts it back.
            g = self.state.grimoire
            g.demon_bluffs = [b for b in g.demon_bluffs if b != character]
        elif kind == "reminder":
            if not any(t["token"] == token and t["character"] == character
                       for t in self.available_reminder_tokens() if t["kind"] == "reminder"):
                raise ValueError(f"no reminder token {token!r} belongs to character {character!r}")
        else:
            raise ValueError(f"unknown reminder kind {kind!r}")
        self.state.grimoire.reminder_tokens.append(
            ReminderToken(seat, str(token), str(character), str(kind)))

    def st_remove_reminder(self, index: int) -> None:
        toks = self.state.grimoire.reminder_tokens
        if not (0 <= index < len(toks)):
            return
        t = toks.pop(index)
        # A bluff came out of the demon's set when it was placed, so taking it off a player returns
        # it there.  Capped at 3: if the ST has re-set the bluffs meanwhile the bar can be full, and
        # a fourth has nowhere to go back to — the removal still stands, it just doesn't return.
        if t.kind == "bluff" and t.character in CHARACTERS:
            g = self.state.grimoire
            if t.character not in g.demon_bluffs and len(g.demon_bluffs) < 3:
                g.demon_bluffs.append(t.character)

    def st_set_bluffs(self, character_ids: List[str]) -> None:
        for cid in character_ids:
            if cid not in CHARACTERS:
                raise BotcSetupError(f"Unknown bluff '{cid}'.")
        self.state.grimoire.demon_bluffs = list(character_ids)[:3]

    def st_set_red_herring(self, seat: Optional[int]) -> None:
        self.state.grimoire.red_herring_seat = seat

    def st_set_phase(self, phase: str, *, day: Optional[int] = None, night: Optional[int] = None) -> None:
        self.state.current_phase = phase
        if day is not None:
            self.state.day_number = int(day)
        if night is not None:
            self.state.night_number = int(night)

    def available_reminder_tokens(self) -> List[Dict[str, str]]:
        """Every reminder token on the script, each tagged with the character that owns it.

        Script-scoped, and deliberately NOT de-duplicated across characters: the
        Washerwoman, Librarian and Investigator each own a token that just reads
        "Wrong", and the Virgin and Slayer each own a "No Ability".  Collapsing them
        to one string (which this used to do) throws away which character it is, and
        the ST can no longer tell them apart.  The (token, character) pair is the
        identity; the character is also what the icon is drawn from.

        Script-scoped rather than in-play-scoped because the Drunk's token is what
        makes a Townsfolk the Drunk, and the Drunk is never in the bag — there is no
        "in play" moment to key it off.  Travellers are excluded: we don't seat them."""
        out: List[Dict[str, str]] = []
        for cid, c in CHARACTERS.items():
            if c.team not in (TEAM_TOWNSFOLK, TEAM_OUTSIDER, TEAM_MINION, TEAM_DEMON):
                continue
            seen: set = set()
            # `global` matters to the UI, which greys out tokens whose character isn't in play: a
            # global one is exempt, because it isn't gated on that character being dealt.  The Drunk
            # is the whole reason — its token is what MAKES a seat the Drunk, so it has to stay
            # available precisely when no Drunk is in play yet.
            for tok in c.reminders:
                if tok in seen:
                    continue
                seen.add(tok)
                out.append({"token": tok, "character": cid, "kind": "reminder", "global": False})
            for tok in c.remindersGlobal:
                if tok in seen:
                    continue
                seen.add(tok)
                out.append({"token": tok, "character": cid, "kind": "reminder", "global": True})
        # Last: the ST's own words, for the things no script token covers.  It owns no
        # character, so it has no icon — the text is the whole of it.
        out.append({"token": "Custom", "character": "", "kind": "custom", "global": True})
        return out

    # ---- day-state mutation ----------------------------------------------
    def append_public(self, speaker_id: Optional[int], text: str, kind: str) -> Dict[str, Any]:
        is_st = speaker_id is None or speaker_id < 0
        entry = {
            "turn": len(self.state.public_log),
            "day": self.state.day_number,
            "speaker_id": -1 if is_st else speaker_id,
            "speaker_name": "Storyteller" if is_st else self.player(speaker_id).name,
            "text": str(text).strip(),
            "kind": kind,
        }
        self.state.public_log.append(entry)
        self.feed(f"{'Storyteller' if is_st else self.call_name(speaker_id)}: {entry['text']}")
        return entry

    def feed(self, text: str, to: Optional[List[int]] = None) -> None:
        """Add a line to the running record: every seat if ``to`` is None, else only those seats.

        Append-only, and each seat reads its lines in order on every turn, so it remembers the
        whole game and the provider can serve all but the newest lines from its prompt cache.
        Never edit or reorder entries: that would break the cache from that point on."""
        st = self.state
        when = f"Night {st.night_number}" if "NIGHT" in st.current_phase else f"Day {st.day_number}"
        if not st.feed or st.feed[-1]["when"] != when:
            st.feed.append({"text": f"=== {when} ===", "to": None, "when": when})
        st.feed.append({"text": str(text).strip(), "to": sorted(to) if to is not None else None, "when": when})

    def seat_log(self, seat: int) -> str:
        """Everything this seat has seen and said, oldest first."""
        return "\n".join(e["text"] for e in self.state.feed if e["to"] is None or seat in e["to"])

    def append_system(self, text: str, kind: str = "system") -> Dict[str, Any]:
        return self.append_public(-1, text, kind)

    def reset_for_new_day(self) -> None:
        self.state.nominators_used = set()
        self.state.nominees_used = set()
        self.state.votes_today = {}
        self.state.on_the_block = None
        self.state.on_the_block_tally = 0
        self.state.nominations_today = []

    def voting_order(self, nominee: int) -> List[int]:
        """Seats that may vote, clockwise from the player to the nominee's left.

        Ends on the nominee (a player may vote on their own nomination).  Dead
        players are included only while they still hold their one ghost vote.
        """
        order: List[int] = []
        for step in range(1, self.seat_count + 1):
            seat = (nominee + step) % self.seat_count
            p = self.player(seat)
            if p.alive or p.ghost_vote_available:
                order.append(seat)
        return order

    def butler_master(self) -> Optional[int]:
        for t in reversed(self.state.grimoire.reminder_tokens):
            if t.token == "Master" and t.character == "butler":
                return t.seat
        return None

    def clear_master(self) -> None:
        """Dusk: last night's choice of Master is over, and the Butler picks again tonight."""
        g = self.state.grimoire
        g.reminder_tokens = [t for t in g.reminder_tokens if not (t.token == "Master" and t.character == "butler")]

    def bound_butler(self) -> Optional[int]:
        """The seat that votes as the Butler: it may only vote if its Master does. Living only: the
        dead have no ability, so a dead Butler spends its ghost vote freely. A poisoned Butler isn't
        actually bound, but doesn't know that, so it keeps to the rule like anyone who thinks they
        are the Butler."""
        return next((p.player_id for p in self.state.players if p.alive and p.believed_character == "butler"), None)

    def vote_turns(self, nominee: int) -> List[int]:
        """The order seats are asked in: clockwise, except that a Butler whose Master comes later
        waits for them and goes straight after. At a table they'd watch their Master's hand."""
        order = self.voting_order(nominee)
        butler, master = self.bound_butler(), self.butler_master()
        if butler in order and master in order and order.index(master) > order.index(butler):
            order.remove(butler)
            order.insert(order.index(master) + 1, butler)
        return order

    def execution_threshold(self) -> int:
        return math.ceil(len(self.living_ids()) / 2)

    # ---- views ------------------------------------------------------------
    def build_observation(self, player_id: int, legal_actions: Optional[List[str]] = None,
                          extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Per-player view.  Signature and identity scaffolding mirror the Avalon
        and Mafia engines (``avalon.public_player_id`` short IDs, an ``all_players``
        directory, an ``extra`` context dict merged last) so the shared agent/server
        layer can drive this game with no BOTC-specific adapter.  Numeric seat ids
        are kept alongside the short ids because the night/day action protocol
        addresses targets by seat.
        """
        p = self.player(player_id)
        shown_char = CHARACTERS[p.believed_character]
        all_players = {
            avalon.public_player_id(q.name): avalon.player_identity_payload(q.player_id, q.name, q.model_alias)
            for q in self.state.players
        }
        obs: Dict[str, Any] = {
            # ---- identity scaffolding (shared shape with Avalon/Mafia) ----
            "self_id": avalon.public_player_id(p.name),
            "self_numeric_seat": player_id,
            "self_name": p.name,
            "self_full_id": avalon.model_full_name(p.model_alias),
            "self_model_family": avalon.model_family(p.model_alias),
            "all_players": all_players,
            "player_order": [avalon.public_player_id(q.name) for q in self.state.players],
            "seat_to_player": {str(q.player_id): avalon.public_player_id(q.name) for q in self.state.players},
            "player_to_seat": {avalon.public_player_id(q.name): q.player_id for q in self.state.players},
            "identity_note": ("Players are identified by short string IDs such as GPT-4o, o3, Flash, "
                              "Grok, Kimi, DeepSeek, Llama, or GLM. Each entry also includes the "
                              "player's full model name and model family."),
            # ---- botc self view (the player sees what they BELIEVE they are; a Drunk never learns the truth) ----
            "self_character": shown_char.id,
            "self_character_name": shown_char.name,
            "self_team": shown_char.team,
            "self_alignment": ALIGNMENT_EVIL if shown_char.team in EVIL_TEAMS else ALIGNMENT_GOOD,
            "alive": p.alive,
            "is_ghost": p.is_ghost,
            "ghost_vote_available": p.ghost_vote_available,
            "living_player_ids": self.living_ids(),
            "living_players": [avalon.public_player_id(self.player(pid).name) for pid in self.living_ids()],
            "seating": [
                {"player_id": q.player_id, "short_id": avalon.public_player_id(q.name),
                 "name": q.name, "alive": q.alive, "is_ghost": q.is_ghost}
                for q in self.state.players
            ],
            "legal_actions": list(legal_actions or []),
            "phase": self.state.current_phase,
            "day_number": self.state.day_number,
            "night_number": self.state.night_number,
            "public_log_tail": self.state.public_log[-30:],
            "my_night_info": [e for e in self.state.night_info_log if e.get("recipient") == player_id],
            "deaths": list(self.state.deaths_history),
        }
        # Evil players (minions + demon) know their team.  A Drunk is GOOD and gets nothing.
        if p.team in EVIL_TEAMS:
            # Who the team is, and which of them is the Demon -- never which Minion each one
            # is (official rules: the Demon learns its Minions, not their characters).
            obs["known_evil"] = [
                {"player_id": q.player_id, "short_id": avalon.public_player_id(q.name),
                 "name": self.call_name(q.player_id), "team": q.team}
                for q in self.state.players if q.team in EVIL_TEAMS and q.player_id != player_id
            ]
            demon_seat = self.state.grimoire.demon_seat
            obs["demon_player_id"] = demon_seat
            obs["demon_player"] = (avalon.public_player_id(self.player(demon_seat).name)
                                   if demon_seat is not None else None)
            if p.team == TEAM_DEMON:
                obs["bluffs"] = list(self.state.grimoire.demon_bluffs)
        if extra:
            obs.update(extra)
        return obs

    def build_day_observation(self, player_id: int, legal_actions: Optional[List[str]] = None,
                              extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Everything a player needs to reason during the day.

        This is the backbone of an *accurate, active* discussion: it is rebuilt
        fresh on every turn so each agent reasons over the current transcript,
        its own private night info, the whispers it took part in, and the live
        nomination/vote state.  When the LLM layer (milestone 8) prompts a
        player it should lean on these fields to drive concrete play — make a
        role/info claim, react to the latest speaker, defend against the live
        nomination, and decide nominations/votes — rather than vague chatter.
        Whispers are private: a player only ever sees threads it participated in.
        """
        obs = self.build_observation(player_id, legal_actions)
        obs.update({
            "today_public_log": [e for e in self.state.public_log if e.get("day") == self.state.day_number],
            "recent_public_log": self.state.public_log[-120:],
            "my_whispers": [w for w in self.state.whisper_log if player_id in w["participants"]],
            "nominations_today": list(self.state.nominations_today),
            "nominators_used": sorted(self.state.nominators_used),
            "nominees_used": sorted(self.state.nominees_used),
            "on_the_block": self.state.on_the_block,
            "on_the_block_tally": self.state.on_the_block_tally,
            "alive_count": len(self.living_ids()),
            "execution_threshold": self.execution_threshold(),
        })
        if extra:  # per-call context wins, matching the Avalon/Mafia convention
            obs.update(extra)
        return obs

    def public_summary(self) -> Dict[str, Any]:
        """Back-compat shim; the canonical view is the module-level ``public_summary``
        (function form, matching the Avalon/Mafia interface the server consumes)."""
        return public_summary(self)

    def grimoire_view(self) -> Dict[str, Any]:
        """Full hidden truth for the Storyteller agent / debrief."""
        g = self.state.grimoire
        return {
            "true_characters": dict(g.true_characters),
            # What each seat BELIEVES it is (== true, except the Drunk believes a
            # Townsfolk).  The ST view shows the believed token; the player reveal
            # shows the true character.
            "believed_characters": {p.player_id: p.believed_character for p in self.state.players},
            "demon_seat": g.demon_seat,
            "minion_seats": list(g.minion_seats),
            "drunk_seat": g.drunk_seat,
            "red_herring_seat": g.red_herring_seat,
            "demon_bluffs": list(g.demon_bluffs),
            "reminder_tokens": [
                {"seat": t.seat, "token": t.token, "character": t.character, "kind": t.kind}
                for t in g.reminder_tokens
            ],
        }

    # ---- persistence ------------------------------------------------------
    # A full, JSON-safe round-trip of the live game so it can survive a server
    # restart or crash (the server autosaves it to disk).  Explicit rather than
    # dataclasses.asdict so int-keyed dicts and sets serialize cleanly and the
    # reload can't silently drift from the field list.
    def to_snapshot(self) -> Dict[str, Any]:
        st = self.state
        g = st.grimoire
        return {
            "players": [
                {
                    "player_id": p.player_id, "name": p.name, "model_alias": p.model_alias,
                    "character": p.character, "team": p.team,
                    "believed_character": p.believed_character, "alive": p.alive,
                    "is_ghost": p.is_ghost, "ghost_vote_available": p.ghost_vote_available,
                    "alignment_override": p.alignment_override, "poisoned": p.poisoned,
                    "protected_tonight": p.protected_tonight, "used_oneshot": dict(p.used_oneshot),
                }
                for p in st.players
            ],
            "grimoire": {
                "true_characters": {str(k): v for k, v in g.true_characters.items()},
                "demon_seat": g.demon_seat, "minion_seats": list(g.minion_seats),
                "drunk_seat": g.drunk_seat, "red_herring_seat": g.red_herring_seat,
                "demon_bluffs": list(g.demon_bluffs),
                "reminder_tokens": [
                    {"seat": t.seat, "token": t.token, "character": t.character, "kind": t.kind}
                    for t in g.reminder_tokens
                ],
                "night_log": list(g.night_log),
            },
            "current_phase": st.current_phase, "day_number": st.day_number,
            "night_number": st.night_number, "game_over": st.game_over,
            "winner": st.winner, "win_reason": st.win_reason,
            "public_log": list(st.public_log), "whisper_log": list(st.whisper_log),
            "night_info_log": list(st.night_info_log), "deaths_history": list(st.deaths_history),
            "feed": list(st.feed),
            "executions_history": list(st.executions_history),
            "nominations_today": list(st.nominations_today),
            "nominators_used": sorted(st.nominators_used), "nominees_used": sorted(st.nominees_used),
            "votes_today": {str(k): v for k, v in st.votes_today.items()},
            "on_the_block": st.on_the_block, "on_the_block_tally": st.on_the_block_tally,
            "pending_shot": st.pending_shot, "slayer_shots": list(st.slayer_shots),
        }

    @classmethod
    def from_snapshot(cls, snap: Dict[str, Any]) -> "BotcGame":
        """Rebuild a game from ``to_snapshot`` output, bypassing the (random) deal."""
        game = cls.__new__(cls)          # skip __init__ so we don't re-deal a fresh game
        game.rng = random.Random()       # only used for future discretionary choices
        known = {f.name for f in dataclasses.fields(BotcPlayer)}   # older saves carry retired fields
        players = [BotcPlayer(**{k: v for k, v in d.items() if k in known}) for d in snap["players"]]
        game.seat_count = len(players)
        gd = snap["grimoire"]
        grimoire = Grimoire(
            true_characters={int(k): v for k, v in gd["true_characters"].items()},
            demon_seat=gd.get("demon_seat"), minion_seats=list(gd.get("minion_seats", [])),
            drunk_seat=gd.get("drunk_seat"), red_herring_seat=gd.get("red_herring_seat"),
            demon_bluffs=list(gd.get("demon_bluffs", [])),
            reminder_tokens=[ReminderToken(**t) for t in gd.get("reminder_tokens", [])],
            night_log=list(gd.get("night_log", [])),
        )
        game.state = BotcGameState(
            players=players, grimoire=grimoire,
            current_phase=snap["current_phase"], day_number=snap.get("day_number", 0),
            night_number=snap.get("night_number", 1), game_over=snap.get("game_over", False),
            winner=snap.get("winner"), win_reason=snap.get("win_reason"),
            public_log=list(snap.get("public_log", [])), whisper_log=list(snap.get("whisper_log", [])),
            night_info_log=list(snap.get("night_info_log", [])),
            feed=list(snap.get("feed", [])),
            deaths_history=list(snap.get("deaths_history", [])),
            executions_history=list(snap.get("executions_history", [])),
            nominations_today=list(snap.get("nominations_today", [])),
            nominators_used=set(snap.get("nominators_used", [])),
            nominees_used=set(snap.get("nominees_used", [])),
            votes_today={int(k): v for k, v in snap.get("votes_today", {}).items()},
            on_the_block=snap.get("on_the_block"), on_the_block_tally=snap.get("on_the_block_tally", 0),
            pending_shot=snap.get("pending_shot"), slayer_shots=list(snap.get("slayer_shots") or []),
        )
        return game


def public_summary(game: "BotcGame") -> Dict[str, Any]:
    """JSON-safe public view of the game (no hidden Grimoire truth).

    Module-level to match the Avalon/Mafia game interface consumed by the
    server and agent layer: ``public_summary(game)`` rather than a method.
    Player entries carry the shared identity fields (short ``player_id``,
    ``seat_index``, ``full_id``, ``model_family``); true characters and teams are
    revealed only once the game is over.
    """
    st = game.state
    players: List[Dict[str, Any]] = []
    for p in st.players:
        item = {
            "player_id": avalon.public_player_id(p.name),
            "seat_index": p.player_id,
            "name": p.name,
            "full_id": avalon.model_full_name(p.model_alias),
            "model_family": avalon.model_family(p.model_alias),
            "model": p.model_alias,
            "alive": p.alive,
            "is_ghost": p.is_ghost,
            "ghost_vote_available": p.ghost_vote_available,
        }
        if st.game_over:
            item["character"] = p.character
            item["character_name"] = CHARACTERS[p.character].name
            item["team"] = p.team
        players.append(item)
    return {
        "phase": st.current_phase,
        "day_number": st.day_number,
        "night_number": st.night_number,
        "game_over": st.game_over,
        "winner": st.winner,
        "win_reason": st.win_reason,
        "players": players,
        "deaths": list(st.deaths_history),
        "executions": list(st.executions_history),
        "public_log": st.public_log[-60:],
    }


# --------------------------------------------------------------------------
# Static script reference (for the UI reference tabs) — pure schema data.
# --------------------------------------------------------------------------
_TEAM_ORDER = {TEAM_TOWNSFOLK: 0, TEAM_OUTSIDER: 1, TEAM_MINION: 2, TEAM_DEMON: 3}


def script_reference() -> List[Dict[str, Any]]:
    """The full in-play script (all 22 TB roles) grouped by team, with ability
    text and reminder tokens — powers the 'Full script' reference tab."""
    ordered = sorted(_CHARACTER_LIST, key=lambda c: _TEAM_ORDER[c.team])
    return [
        {"id": c.id, "name": c.name, "team": c.team, "ability": c.ability,
         "reminders": list(c.reminders), "setup": c.setup}
        for c in ordered
    ]


def night_sheet(first_night: bool) -> List[Dict[str, Any]]:
    """The ordered night sheet — characters that act, sorted by the canonical
    ``firstNight``/``otherNight`` number, with the Storyteller's reminder cue.
    Powers the 'First night' / 'Other nights' reference tabs.  Ravenkeeper is
    listed (official night order) even though the engine wakes it only on death.
    """
    rows: List[Dict[str, Any]] = []
    rows.append({"kind": "meta", "name": "Dusk",
                 "reminder": "Start the Night Phase."})
    if first_night:
        rows.append({"kind": "meta", "name": "Minion info",
                     "reminder": "If there are 7 or more players, wake all Minions: they learn each other and who the Demon is."})
        rows.append({"kind": "meta", "name": "Demon info",
                     "reminder": "If there are 7 or more players, wake the Demon: they learn the Minions and 3 not-in-play bluffs."})
    acting: List[Tuple[int, Dict[str, Any]]] = []
    for c in _CHARACTER_LIST:
        num = c.firstNight if first_night else c.otherNight
        if num and num > 0:
            acting.append((num, {
                "kind": "character", "id": c.id, "name": c.name,
                "reminder": c.firstNightReminder if first_night else c.otherNightReminder,
            }))
    acting.sort(key=lambda t: t[0])
    rows.extend(row for _num, row in acting)
    rows.append({"kind": "meta", "name": "Dawn",
                 "reminder": "Wait for a few seconds. End the Night Phase."})
    return rows


# ==========================================================================
# Night engine (milestone 2) — STRICTLY SERIAL.
#
# The night walk resolves one character at a time, in night-order.  Active
# roles (Poisoner, Monk, Imp, Fortune Teller, Butler, Ravenkeeper) consult an
# injected ``NightAgent``; info roles receive truthful info computed from the
# Grimoire.  Nothing here runs concurrently — the ordering is the whole point.
# ==========================================================================

class NightAgent:
    """Resolves a single player's night choice.

    ``request`` is ``{"action", "legal_targets", "n_targets", "character",
    "night_number", "observation"}``.  Return ``{"targets": [ids...]}``.
    The later LLM wiring (milestone 8) implements this by prompting the player
    agent; the engine always re-validates the returned targets.
    """

    async def decide(self, game: "BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError


class AutoNightAgent(NightAgent):
    """Random legal-move fallback used for headless runs and tests."""

    async def decide(self, game: "BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        legal = list(request.get("legal_targets") or [])
        n = int(request.get("n_targets", 1))
        if len(legal) <= n:
            return {"targets": legal}
        return {"targets": game.rng.sample(sorted(legal), n)}


class ScriptedNightAgent(NightAgent):
    """Wraps a plain function ``fn(game, player_id, request) -> {"targets": [...]}`` for tests."""

    def __init__(self, fn) -> None:
        self.fn = fn

    async def decide(self, game: "BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        return self.fn(game, player_id, request)


def _emit(cb, payload) -> None:
    if cb is not None:
        cb(payload)


def _deliver_info(
    game: BotcGame,
    recipient: int,
    character: str,
    kind: str,
    payload: Dict[str, Any],
    *,
    impaired: bool,
    text: str = "",
    on_info=None,
) -> Dict[str, Any]:
    entry = {
        "night": game.state.night_number,
        "recipient": recipient,
        "character": character,
        "kind": kind,
        "payload": payload,
        "impaired": impaired,
        "text": text,
    }
    game.state.night_info_log.append(entry)
    _emit(on_info, entry)
    return entry


async def _ask(game: BotcGame, agent: NightAgent, player_id: int, action: str,
               legal_targets: List[int], *, n_targets: int = 1) -> List[int]:
    request = {
        "action": action,
        "legal_targets": list(legal_targets),
        "n_targets": n_targets,
        "character": game.player(player_id).character,
        "night_number": game.state.night_number,
    }
    # No masking: a raising agent propagates and crashes the game with a real
    # error, rather than a random legal pick impersonating the model's decision.
    resp = await agent.decide(game, player_id, request)
    targets: List[int] = []
    for t in (resp or {}).get("targets", []):
        ti = int(t)
        if ti in legal_targets and ti not in targets:
            targets.append(ti)
    if len(targets) == n_targets:
        return targets
    # Fewer legal targets than requested is a forced, legitimate choice (not a
    # fallback); any other mismatch means the agent returned an illegal answer.
    if len(legal_targets) <= n_targets:
        return list(legal_targets)
    raise BotcAgentError(
        f"seat {player_id} action {action!r} returned {targets!r}; "
        f"expected {n_targets} of legal targets {list(legal_targets)!r}"
    )


# ---- truthful info computations (Grimoire-based) -------------------------
def _one_of_two(game: BotcGame, self_id: int, real_id: int) -> List[int]:
    others = [q.player_id for q in game.state.players if q.player_id not in (self_id, real_id)]
    decoy = game.rng.choice(others) if others else real_id
    pair = [real_id, decoy]
    game.rng.shuffle(pair)
    return pair


def _washerwoman_payload(game: BotcGame, self_id: int) -> Dict[str, Any]:
    pool = [q for q in game.state.players if q.team == TEAM_TOWNSFOLK and q.player_id != self_id]
    if not pool:
        return {"character": None, "players": []}
    real = game.rng.choice(pool)
    return {"character": real.character, "players": _one_of_two(game, self_id, real.player_id)}


def _librarian_payload(game: BotcGame, self_id: int) -> Dict[str, Any]:
    pool = [q for q in game.state.players if q.team == TEAM_OUTSIDER and q.player_id != self_id]
    if not pool:
        return {"character": None, "players": [], "outsider_count": 0}
    real = game.rng.choice(pool)
    return {"character": real.character, "players": _one_of_two(game, self_id, real.player_id)}


def _investigator_payload(game: BotcGame, self_id: int) -> Dict[str, Any]:
    pool = [q for q in game.state.players if q.team == TEAM_MINION and q.player_id != self_id]
    if not pool:
        return {"character": None, "players": []}
    real = game.rng.choice(pool)
    return {"character": real.character, "players": _one_of_two(game, self_id, real.player_id)}


def _chef_pairs(game: BotcGame) -> int:
    players = game.state.players
    n = len(players)
    count = 0
    for i in range(n):
        a, b = players[i], players[(i + 1) % n]
        if a.team in EVIL_TEAMS and b.team in EVIL_TEAMS:
            count += 1
    return count


def _empath_count(game: BotcGame, self_id: int) -> int:
    left, right = game.living_neighbors(self_id)
    return sum(1 for nb in (left, right) if nb is not None and game.player(nb).team in EVIL_TEAMS)


# ---- per-character night resolution --------------------------------------
async def _resolve_character_night(game: BotcGame, p: BotcPlayer, agent: NightAgent,
                                   *, first_night: bool, on_info=None, on_system=None) -> None:
    # Dispatch on the BELIEVED character so the Drunk performs its believed role.
    char = p.believed_character
    sid = p.player_id
    impaired = game.is_impaired(p)
    living = game.living_ids()

    if char == "washerwoman":
        _deliver_info(game, sid, char, "washerwoman", _washerwoman_payload(game, sid),
                      impaired=impaired, on_info=on_info)
    elif char == "librarian":
        _deliver_info(game, sid, char, "librarian", _librarian_payload(game, sid),
                      impaired=impaired, on_info=on_info)
    elif char == "investigator":
        _deliver_info(game, sid, char, "investigator", _investigator_payload(game, sid),
                      impaired=impaired, on_info=on_info)
    elif char == "chef":
        _deliver_info(game, sid, char, "chef", {"count": _chef_pairs(game)},
                      impaired=impaired, on_info=on_info)
    elif char == "empath":
        _deliver_info(game, sid, char, "empath", {"count": _empath_count(game, sid)},
                      impaired=impaired, on_info=on_info)
    elif char == "undertaker":
        # During night N the just-finished day is ``day_number``; the Undertaker
        # learns who was executed on it (if anyone).
        last = game.state.executions_history[-1] if game.state.executions_history else None
        executed = last["character"] if (last and last["day_number"] == game.state.day_number) else None
        _deliver_info(game, sid, char, "undertaker", {"executed_character": executed},
                      impaired=impaired, on_info=on_info)
    elif char == "spy":
        _deliver_info(game, sid, char, "spy", {"grimoire": game.grimoire_view()},
                      impaired=impaired, on_info=on_info)
    elif char == "fortuneteller":
        targets = await _ask(game, agent, sid, "fortune_teller", living, n_targets=2)
        rh = game.state.grimoire.red_herring_seat
        demon_present = any(game.player(t).team == TEAM_DEMON for t in targets) or (rh in targets)
        _deliver_info(game, sid, char, "fortune_teller",
                      {"targets": targets, "demon_present": bool(demon_present)},
                      impaired=impaired, on_info=on_info)
    elif char == "butler":
        legal = [i for i in living if i != sid]
        targets = await _ask(game, agent, sid, "butler", legal, n_targets=1)
        master = targets[0]
        game.state.grimoire.reminder_tokens.append(ReminderToken(master, "Master", "butler"))
        _deliver_info(game, sid, char, "butler", {"master": master}, impaired=impaired, on_info=on_info)
    elif char == "poisoner":
        targets = await _ask(game, agent, sid, "poison", living, n_targets=1)
        victim = game.player(targets[0])
        victim.poisoned = True
        game.state.grimoire.reminder_tokens.append(ReminderToken(victim.player_id, "Poisoned", "poisoner"))
    elif char == "monk":
        legal = [i for i in living if i != sid]
        targets = await _ask(game, agent, sid, "protect", legal, n_targets=1)
        target = game.player(targets[0])
        if not impaired:  # a poisoned/drunk Monk's protection silently fails
            target.protected_tonight = True
            game.state.grimoire.reminder_tokens.append(ReminderToken(target.player_id, "Safe", "monk"))
    elif char == "imp":
        await _resolve_imp(game, p, agent, on_info=on_info, on_system=on_system)
    # All other believed characters have no scheduled night action.


async def _resolve_imp(game: BotcGame, imp: BotcPlayer, agent: NightAgent, *, on_info=None, on_system=None) -> None:
    # Milestone 2: the Imp targets any other living player (self-kill / star-pass
    # and the Scarlet-Woman catch are milestone 6).
    legal = [i for i in game.living_ids() if i != imp.player_id]
    if not legal:
        return
    targets = await _ask(game, agent, imp.player_id, "kill", legal, n_targets=1)
    victim = game.player(targets[0])

    blocked = (
        game.is_impaired(imp)                                            # poisoned Imp does not kill
        or (victim.character == "soldier" and not game.is_impaired(victim))  # Soldier immune (unless impaired)
        or victim.protected_tonight                                      # Monk protected
    )
    if blocked:
        return
    game.record_death(victim.player_id, cause="demon")
    game.evaluate_win()  # a night kill can end the game (down to the final two)
    _emit(on_system, {"event": "night_death", "player_id": victim.player_id, "name": victim.name})

    # Ravenkeeper: if it just died at night, it wakes and learns a character.
    if victim.character == "ravenkeeper":
        legal_rk = [i for i in range(game.seat_count) if i != victim.player_id]
        picked = await _ask(game, agent, victim.player_id, "ravenkeeper", legal_rk, n_targets=1)
        learned = game.player(picked[0]).character
        _deliver_info(game, victim.player_id, "ravenkeeper", "ravenkeeper",
                      {"target": picked[0], "learned_character": learned},
                      impaired=game.is_impaired(victim), on_info=on_info)


# ---- public entry points -------------------------------------------------
async def run_first_night(game: BotcGame, agent: Optional[NightAgent] = None,
                          *, on_info=None, on_system=None) -> None:
    agent = agent or AutoNightAgent()
    game.state.current_phase = PHASE_NIGHT
    game.state.night_number = 1
    game.reset_night_status()
    for kind, seat in game.first_night_order():
        if kind == "minion_info":
            demon_seat = game.state.grimoire.demon_seat
            for m in game.state.players:
                if m.team == TEAM_MINION and m.alive:
                    fellow = [q.player_id for q in game.state.players
                              if q.team == TEAM_MINION and q.player_id != m.player_id]
                    _deliver_info(game, m.player_id, m.character, "minion_info",
                                  {"fellow_minions": fellow, "demon": demon_seat},
                                  impaired=game.is_impaired(m), on_info=on_info)
        elif kind == "demon_info":
            demon = next((q for q in game.state.players if q.team == TEAM_DEMON), None)
            if demon is not None:
                _deliver_info(game, demon.player_id, demon.character, "demon_info",
                              {"minions": list(game.state.grimoire.minion_seats),
                               "bluffs": list(game.state.grimoire.demon_bluffs)},
                              impaired=game.is_impaired(demon), on_info=on_info)
        elif kind == "character":
            p = game.player(seat)
            if p.alive:
                await _resolve_character_night(game, p, agent, first_night=True,
                                               on_info=on_info, on_system=on_system)


async def run_other_night(game: BotcGame, agent: Optional[NightAgent] = None,
                          *, on_info=None, on_system=None) -> None:
    agent = agent or AutoNightAgent()
    game.state.current_phase = PHASE_NIGHT
    game.reset_night_status()
    for _kind, seat in game.other_night_order():
        p = game.player(seat)
        if p.alive:  # a player killed earlier this same night does not act
            await _resolve_character_night(game, p, agent, first_night=False,
                                           on_info=on_info, on_system=on_system)


# ==========================================================================
# Day engine (milestone 3) — dawn, structured whispers, discussion,
# nominations, the exact voting/execution math, and end-of-day win checks.
#
# The discussion is turn-based so every speaker reasons over an up-to-date
# transcript (accuracy).  The LLM layer may *prefetch* the next speaker while
# the current one "talks" (the only place parallelism is allowed); the night
# remains strictly serial.  Whispers are single messages, private to the
# sender and the people they name.
# ==========================================================================

class DayAgent:
    """Resolves a single player's daytime decision.

    ``request["kind"]`` is one of: ``speak``, ``whisper``, ``nominate``,
    ``vote``, ``slayer``.  Response shapes:

      * speak                 -> ``{"text": str}``  (empty text = stay silent)
      * whisper               -> ``{"to": [int, ...], "text": str}`` (one or two
        seats; an empty list or empty text sends nothing)
      * nominate              -> ``{"target": Optional[int], "statement": str}``
      * vote                  -> ``{"vote": bool, "statement": str}``
      * slayer                -> ``{"target": Optional[int]}``
    """

    async def act(self, game: "BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError


class AutoDayAgent(DayAgent):
    """Quiet, deterministic default: it keeps a headless game legal and bounded.

    It says nothing, never whispers, passes on nominations, and votes no, so an
    unscripted game simply runs out the day without executions.  Real games use
    an LLM ``DayAgent`` (milestone 8); tests use ``ScriptedDayAgent``.
    """

    async def act(self, game: "BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        kind = request.get("kind")
        if kind == "speak":
            return {"text": ""}
        if kind == "whisper":
            return {"to": [], "text": ""}
        if kind == "nominate":
            return {"target": None, "statement": ""}
        if kind == "vote":
            return {"vote": False, "statement": ""}
        if kind == "slayer":
            return {"target": None}
        return {}


class ScriptedDayAgent(DayAgent):
    def __init__(self, fn) -> None:
        self.fn = fn

    async def act(self, game: "BotcGame", player_id: int, request: Dict[str, Any]) -> Dict[str, Any]:
        return self.fn(game, player_id, request)


# ---- dawn -----------------------------------------------------------------
def open_day(game: BotcGame, *, on_public=None, on_system=None) -> Optional[str]:
    """Advance to a new day, announce overnight deaths, and run win checks."""
    game.state.day_number += 1
    game.state.current_phase = PHASE_DAWN
    announced_any = False
    for d in game.state.deaths_history:
        if d.get("cause") == "demon" and not d.get("announced"):
            d["announced"] = True
            announced_any = True
            _emit(on_public, game.append_system(f'{d["name"]} was found dead at dawn.', "dawn"))
    if not announced_any:
        _emit(on_public, game.append_system("No one died in the night.", "dawn"))
    return game.check_win()


# ---- whispers -------------------------------------------------------------
# Private time is rounds of single messages, the way dwarkeshsp/clocktower (MIT) runs it. There
# are no rooms and nobody has to agree: each round every seat, the dead too, may send one whisper
# to one or two players, or nothing. A back-and-forth is just replies over later rounds, and a
# seat can keep several going at once.
WHISPER_ROUNDS = 5
WHISPER_WAVES = 1           # groups per round; above 1, later groups can answer earlier ones, but each costs a model call's wait
MAX_WHISPER_RECIPIENTS = 2


def whisper_waves(seats: List[int], rng: random.Random) -> List[List[int]]:
    """Shuffle the seats and cut them into waves. A wave acts at once; waves go in order."""
    order = list(seats)
    rng.shuffle(order)
    n = len(order)
    return [order[i * n // WHISPER_WAVES:(i + 1) * n // WHISPER_WAVES] for i in range(WHISPER_WAVES)]


def _whisper_recipients(resp: Any, game: BotcGame, sender: int) -> List[int]:
    """The valid people a whisper is addressed to, capped."""
    seats = {p.player_id for p in game.state.players}
    out: List[int] = []
    for t in (resp or {}).get("to") or []:
        if isinstance(t, int) and t in seats and t != sender and t not in out:
            out.append(t)
    return out[:MAX_WHISPER_RECIPIENTS]


async def run_whisper_round(game: BotcGame, agent: DayAgent, *, round_no: int = 1,
                            rounds: int = WHISPER_ROUNDS, turn: int = 1, on_whisper=None,
                            on_wave=None, should_stop=None) -> None:
    """One round: every seat, in shuffled waves, may send one whisper.

    A whisper reaches the logs of its sender and recipients as soon as it lands, so the next
    wave can already answer it. ``on_wave`` is awaited with each wave's seats before it runs.
    """
    day = game.state.day_number
    request = {"kind": "whisper", "round": round_no, "rounds": rounds}

    async def one(seat: int) -> None:
        resp = await agent.act(game, seat, dict(request))
        to = _whisper_recipients(resp, game, seat)
        text = str((resp or {}).get("text", "")).strip()
        if not to or not text:
            return
        name = game.player(seat).name
        entry = {"day": day, "turn": turn, "round": round_no, "kind": "whisper",
                 "participants": [seat, *to], "speaker_id": seat, "speaker_name": name, "text": text}
        game.state.whisper_log.append(entry)
        names = " and ".join(game.call_name(t) for t in to)
        game.feed(f"Whisper from {game.call_name(seat)} to {names}: {text}", to=[seat, *to])
        _emit(on_whisper, entry)

    for wave in whisper_waves([p.player_id for p in game.state.players], game.rng):
        if should_stop and should_stop():
            return
        if on_wave:
            await on_wave(wave)
        await asyncio.gather(*[one(s) for s in wave])


# ---- the town square ------------------------------------------------------
DISCUSSION_ROUNDS = 2


class TownSquare:
    """Whose turn it is in the public discussion.

    Each round everyone, the dead too, gets a turn in shuffled order and may pass. A living seat
    that was just named moves to the front, or gets one extra turn if it has already gone, at most
    once a round so two seats can't trade blows all day. A round where nobody speaks ends it.
    """

    def __init__(self, seats: List[int], rng: random.Random, rounds: int = DISCUSSION_ROUNDS) -> None:
        self.seats, self.rng, self.rounds = list(seats), rng, rounds
        self.round_no = 0
        self._deal()

    def _deal(self) -> None:
        self.round_no += 1
        self.queue = list(self.seats)
        self.rng.shuffle(self.queue)
        self.jumped: set = set()
        self.spoke = False

    def next_seat(self) -> Optional[int]:
        """The next seat to talk, or None when the discussion is over."""
        if not self.queue:
            if self.round_no >= self.rounds or not self.spoke:
                return None
            self._deal()
        return self.queue.pop(0)

    def give_floor(self, seat: int) -> None:
        """The Storyteller handed this seat the floor: that was its turn this round."""
        if seat in self.queue:
            self.queue.remove(seat)

    def heard(self, seat: int, text: str, living_names: Dict[int, str]) -> None:
        """Record a spoken line. Anyone it names replies next, in the order they were named."""
        self.spoke = True
        named = []
        for s, name in living_names.items():
            m = re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text)
            if m and s != seat and s not in self.jumped:
                named.append((m.start(), s))
        for _, s in sorted(named, reverse=True):
            self.jumped.add(s)
            self.give_floor(s)
            self.queue.insert(0, s)


# ---- slayer (public day ability) -----------------------------------------
# Hearing a shot in what a seat says out loud. It only ever opens a question for the Storyteller
# (who can answer "not a shot"), so a doubtful line is let through rather than missed; what is
# filtered out is ordinary talk ABOUT shooting: ifs, plans, someone else's shot, an old shot.
_SHOT_VERB = re.compile(
    r"\b(?:shoot|shooting|slay|slaying"
    r"|(?:use|using|take|taking|fire|firing|spend|spending|aim|aiming|point|pointing)\b[^,;:]{0,40}?"
    r"\b(?:shot|ability|power|bullet|gun)\b\s*(?:on|at|against|:)"
    r"|my (?:slayer )?(?:target|shot) (?:is|goes to))(?!\w)", re.I)
_SHOT_LABEL = re.compile(r"^\W*(?:my |i claim )?slayer(?:'s)? shot\s*(?:on|at|:)", re.I)   # "Slayer shot: Opus"
_SHOT_ME = re.compile(r"\b(?:I|I'm|I'll|my|claiming)\b", re.I)
_SHOT_HEDGE = re.compile(
    r"\b(?:if|would|could|should|might|may|can|cannot|not|never|when|whether|until|before|unless|instead|ready to"
    r"|rather|tempted|thinking|considering|planning|plan|save|saving|hold|holding|keep|keeping|said|says|told"
    r"|shall i|do i|you|he|she|they|we|who|someone|somebody|anyone|let|the slayer (?:will|to|must|needs))\b"
    r"|n't\b|'d\b", re.I)
_SHOT_AFTER = re.compile(
    r"^['’]s\b|^\W*(?:tomorrow|tonight|later|next|if|unless|when|once|a|an|did|failed|missed|was|proves|means|didn't)\b", re.I)


def _name_finder(game: BotcGame, speaker: int):
    """(regex matching any player's name, "seat N" or "myself"; match -> seat or None)."""
    names = [(f"{n}", p.player_id) for p in game.state.players for n in {game.call_name(p.player_id), p.name}]
    names.sort(key=lambda x: -len(x[0]))
    # Names are matched as written: "Pro", "Flash" and "Red" are ordinary words in lower case.
    who = re.compile("|".join([rf"(?<!\w){re.escape(n)}(?!\w)" for n, _ in names] + [r"\b[Ss]eat \d+\b", r"\bmyself\b"]))
    seat_of = dict(names)

    def seat(m: "re.Match") -> Optional[int]:
        w = m.group(0)
        if w == "myself":
            return speaker
        if w in seat_of:
            return seat_of[w]
        n = int(w.split()[1]) - 1
        return n if 0 <= n < game.seat_count else None
    return who, seat


def butler_said_master(game: BotcGame, butler: int) -> Optional[int]:
    """Who the Butler named to the Storyteller last night, as a suggestion for an unplaced token."""
    night = f"Night {game.state.night_number}"
    who, seat = _name_finder(game, butler)
    for e in reversed(game.state.feed):
        if e["when"] != night or e["to"] != [butler]:
            continue
        said = re.match(r"(?:You, privately to the Storyteller|Night \d+, you told the Storyteller|Night \d+, your action \(butler\)): (.*)",
                        e["text"], re.S)
        named = [x for x in (seat(m) for m in who.finditer(said.group(1))) if x not in (None, butler)] if said else []
        if named:
            return named[0]
    return None


def heard_slayer_shot(game: BotcGame, speaker: int, text: str) -> Optional[int]:
    """The seat ``speaker`` just shot out loud ("I claim Slayer and shoot Opus"), or None."""
    if not game.player(speaker).alive or game.has_shot(speaker):
        return None
    said = re.sub(r"[*_`]", "", str(text or "")).replace("’", "'").replace("…", " ").replace("...", " ")
    who, seat = _name_finder(game, speaker)

    seen = 0   # where this sentence starts, so "Opus, I'm the Slayer. I shoot you." finds its Opus
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", said):
        start = said.find(sentence, seen); seen = start + len(sentence)
        label = _SHOT_LABEL.search(sentence)
        for m in ([label] if label else _SHOT_VERB.finditer(sentence)):
            before, after = sentence[:m.start()], sentence[m.end():]
            if not label:
                me = list(_SHOT_ME.finditer(before)) or ([m] if m.group(0).lower().startswith("my ") else [])
                clause = re.split(r"[,;:]|\s[—–-]+\s|—", before)[-1]
                if not me or _SHOT_HEDGE.search(clause):
                    continue
                if me[-1] is not m and who.search(before[me[-1].end():]):
                    continue   # "I want Kimi to shoot Opus"
            hit = who.search(after[:60])
            if hit:
                target = seat(hit)
                if target is not None and not _SHOT_AFTER.search(after[hit.end():]):
                    return target
            elif re.match(r"\s*(?:at )?you\b", after, re.I):
                named = [x for x in (seat(h) for h in who.finditer(said[:start + m.start()])) if x not in (None, speaker)]
                if named:
                    return named[-1]
    return None


async def run_slayer_window(game: BotcGame, agent: DayAgent, *, on_public=None, on_system=None) -> None:
    for pid in list(game.living_ids()):
        if game.state.game_over:
            return
        p = game.player(pid)
        if p.believed_character != "slayer" or p.used_oneshot.get("slayer"):
            continue
        resp = await agent.act(game, pid, {"kind": "slayer", "observation": game.build_day_observation(pid)})
        target = (resp or {}).get("target")
        if not isinstance(target, int) or target not in game.living_ids():
            continue
        p.used_oneshot["slayer"] = True
        _emit(on_public, game.append_public(pid, f"uses the Slayer ability on {game.call_name(target)}.", "slayer"))
        works = (p.character == "slayer" and not game.is_impaired(p)
                 and game.player(target).team == TEAM_DEMON)
        if works:
            game.record_death(target, cause="slayer")
            _emit(on_public, game.append_system(f"{game.call_name(target)} dies. They were the Demon!", "slayer"))
            game.check_win()
        else:
            _emit(on_public, game.append_system("Nothing happens.", "slayer"))


# ---- open discussion ------------------------------------------------------
async def run_discussion(game: BotcGame, agent: DayAgent, *, turns: int, on_public=None) -> None:
    game.state.current_phase = PHASE_DAY_DISCUSSION
    counts: Dict[int, int] = {pid: 0 for pid in game.living_ids()}
    consecutive_pass = 0
    for _ in range(turns):
        living = game.living_ids()
        if not living:
            break
        # Fairness: least-spoken first; ties broken by seat.
        pid = min(living, key=lambda i: (counts.get(i, 0), i))
        counts[pid] = counts.get(pid, 0) + 1
        resp = await agent.act(game, pid, {"kind": "speak", "observation": game.build_day_observation(pid)})
        text = str((resp or {}).get("text", "")).strip()
        if text:
            _emit(on_public, game.append_public(pid, text, "speech"))
            consecutive_pass = 0
        else:
            consecutive_pass += 1
            if consecutive_pass >= len(living):
                break


# ---- voting math (pure / deterministic) ----------------------------------
def tally_nomination(game: BotcGame, nominee: int, raw_votes: Dict[int, bool],
                     *, on_public=None) -> Dict[str, Any]:
    """Apply Butler + ghost-vote rules, tally, and update the on-the-block state.

    ``raw_votes`` maps voter seat -> raw hand (True=for).  Mutates the game:
    spends ghost votes for counted dead voters and updates ``on_the_block``.
    """
    alive = len(game.living_ids())
    threshold = math.ceil(alive / 2)
    master = game.butler_master()
    valid: List[int] = []
    for voter, yes in raw_votes.items():
        if not yes:
            continue
        p = game.player(voter)
        if not p.alive and not p.ghost_vote_available:
            continue
        if p.character == "butler" and p.alive and not game.is_impaired(p):
            if master is None or not raw_votes.get(master, False):
                continue  # the Butler may only vote when its Master votes
        valid.append(voter)
    for voter in valid:  # spend ghost votes (a raised dead hand is gone for good)
        if not game.player(voter).alive:
            game.player(voter).ghost_vote_available = False
    tally = len(valid)

    on_block = tie = False
    if tally >= threshold:
        if tally > game.state.on_the_block_tally:
            game.state.on_the_block = nominee
            game.state.on_the_block_tally = tally
            on_block = True
        elif tally == game.state.on_the_block_tally:
            game.state.on_the_block = None  # a tie clears the block; the count to beat stays
            tie = True
    rec = {"day": game.state.day_number, "nominee": nominee, "yes": tally,
           "threshold": threshold, "on_block": on_block, "tie": tie}
    game.state.nominations_today.append(rec)
    return rec


async def _collect_votes(game: BotcGame, agent: DayAgent, nominee: int, *, on_public=None,
                         on_turn=None) -> Dict[int, bool]:
    """Ask each eligible seat how it votes, one at a time, clockwise from the nominee's left.

    As at a real table, a seat sees the hands already up before it commits, and knows who still
    votes after it. It is the same number of calls as voting all at once, so it costs the same;
    it takes the sum of the calls instead of the slowest one. (It was simultaneous from 2026-11-13
    for speed; sequential again since 2026-12-06, because the running count is part of the game.)
    ``on_turn(voter, active)`` brackets each call so a UI can show whose turn it is; it fires in a
    finally, so a seat can't be left stuck 'thinking' when its call blows up.

    The Butler may only vote if their Master does, so they're asked once the Master's hand is up, and
    not at all if it stayed down (no call: there is nothing for them to decide).
    """
    order = game.vote_turns(nominee)
    butler, master = game.bound_butler(), game.butler_master()
    results: Dict[int, bool] = {}
    hands: List[int] = []
    for i, voter in enumerate(order):
        if voter == butler and master not in hands:
            results[voter] = False
            continue
        obs = game.build_day_observation(voter)
        if on_turn:
            on_turn(voter, True)
        try:
            resp = await agent.act(game, voter, {"kind": "vote", "nominee": nominee,
                                                 "votes_so_far": list(hands), "yes_so_far": len(hands),
                                                 "voted_before": order[:i], "still_to_vote": order[i + 1:],
                                                 "master": master if voter == butler else None,
                                                 "observation": obs})
        finally:
            if on_turn:
                on_turn(voter, False)
        results[voter] = bool((resp or {}).get("vote"))
        if results[voter]:
            hands.append(voter)
    if butler in results and master is not None and master not in hands:
        why = "kept their hand down" if master in results else "has no vote left"
        game.feed(f"You couldn't vote on {game.call_name(nominee)}: your Master, {game.call_name(master)}, {why}.",
                  to=[butler])
    return results


# ---- virgin ---------------------------------------------------------------
def _resolve_virgin(game: BotcGame, nominator: int, nominee: int, *, on_public=None) -> bool:
    """Returns True if the Virgin trigger executed the nominator (ending the day)."""
    v = game.player(nominee)
    if v.believed_character != "virgin" or v.used_oneshot.get("virgin"):
        return False
    v.used_oneshot["virgin"] = True  # consumed on the first nomination, trigger or not
    nom = game.player(nominator)
    # Trigger only if the Virgin's ability is intact and the nominator registers
    # as a Townsfolk.  (Spy/Recluse misregistration is a milestone-5 ST choice.)
    if v.character == "virgin" and not game.is_impaired(v) and nom.team == TEAM_TOWNSFOLK:
        game.record_execution(nominator)
        game.record_death(nominator, cause="execution")
        _emit(on_public, game.append_system(
            f"{game.call_name(nom.player_id)} nominated the Virgin and is executed immediately!", "execution"))
        game.check_win()
        return True
    return False


# ---- nominations ----------------------------------------------------------
async def run_nominations(game: BotcGame, agent: DayAgent, *, on_public=None, on_system=None) -> Optional[str]:
    game.state.current_phase = PHASE_NOMINATIONS
    for nominator in list(game.living_ids()):
        if game.state.game_over:
            return "game_over"
        if nominator in game.state.nominators_used or not game.player(nominator).alive:
            continue
        legal = [i for i in game.living_ids() if i not in game.state.nominees_used]
        resp = await agent.act(game, nominator, {"kind": "nominate", "legal_targets": legal,
                                                 "observation": game.build_day_observation(nominator)})
        nominee = (resp or {}).get("target")
        if not isinstance(nominee, int) or nominee not in legal:
            continue  # passed
        game.state.nominators_used.add(nominator)
        game.state.nominees_used.add(nominee)
        _emit(on_public, game.append_public(
            nominator, f"nominates {game.call_name(nominee)}.", "nomination"))

        game.state.current_phase = PHASE_VOTE
        if _resolve_virgin(game, nominator, nominee, on_public=on_public):
            return "virgin_execution"  # the day's single execution already happened
        raw = await _collect_votes(game, agent, nominee, on_public=on_public)
        rec = tally_nomination(game, nominee, raw, on_public=on_public)
        _emit(on_public, game.append_system(
            f'{game.call_name(nominee)}: {rec["yes"]} vote(s) (needs {rec["threshold"]}).', "vote"))
        game.state.current_phase = PHASE_NOMINATIONS
    return None


# ---- execution + end-of-day checks ---------------------------------------
def resolve_execution(game: BotcGame, *, on_public=None, on_system=None) -> Optional[int]:
    game.state.current_phase = PHASE_EXECUTION
    seat = game.state.on_the_block
    if seat is None:
        # Mayor: 3 alive and no execution today -> good wins.
        if len(game.living_ids()) == 3:
            mayor = next((p for p in game.living_players()
                          if p.character == "mayor" and not game.is_impaired(p)), None)
            if mayor is not None:
                game.declare_winner(ALIGNMENT_GOOD, "mayor")
                _emit(on_public, game.append_system(
                    "No execution with three alive — the Mayor's team wins!", "win"))
        else:
            _emit(on_public, game.append_system("No one is executed today.", "execution"))
        return None

    p = game.player(seat)
    game.record_execution(seat)
    game.record_death(seat, cause="execution")  # may trigger a Scarlet Woman catch
    _emit(on_public, game.append_system(f"{game.call_name(seat)} is executed.", "execution"))
    # Saint takes precedence and is event-driven; evaluate the rest of the checklist after.
    if p.character == "saint" and not game.is_impaired(p):
        game.declare_winner(ALIGNMENT_EVIL, "saint_executed")
        _emit(on_public, game.append_system("The Saint was executed — evil wins!", "win"))
        return seat
    game.evaluate_win()
    return seat


# ---- full day orchestrator ------------------------------------------------
async def run_day(game: BotcGame, agent: Optional[DayAgent] = None, *, whisper_rounds: int = WHISPER_ROUNDS,
                  discussion_turns: Optional[int] = None,
                  on_public=None, on_system=None, on_whisper=None) -> None:
    agent = agent or AutoDayAgent()
    open_day(game, on_public=on_public, on_system=on_system)
    if game.state.game_over:
        return
    game.reset_for_new_day()
    game.state.current_phase = PHASE_DAY_DISCUSSION
    for r in range(whisper_rounds):
        await run_whisper_round(game, agent, round_no=r + 1, rounds=whisper_rounds, on_whisper=on_whisper)
    await run_slayer_window(game, agent, on_public=on_public, on_system=on_system)
    if game.state.game_over:
        return
    turns = discussion_turns if discussion_turns is not None else 2 * len(game.living_ids())
    await run_discussion(game, agent, turns=turns, on_public=on_public)
    outcome = await run_nominations(game, agent, on_public=on_public, on_system=on_system)
    if not game.state.game_over and outcome != "virgin_execution":
        resolve_execution(game, on_public=on_public, on_system=on_system)


# ==========================================================================
# Full-game orchestrator — first night, then alternating day/night until a win.
# ==========================================================================
async def run_botc_game(
    game: BotcGame,
    night_agent: Optional[NightAgent] = None,
    day_agent: Optional[DayAgent] = None,
    *,
    max_days: int = 20,
    whisper_rounds: int = WHISPER_ROUNDS,
    discussion_turns: Optional[int] = None,
    on_info=None,
    on_system=None,
    on_public=None,
    on_whisper=None,
) -> Dict[str, Any]:
    """Drive a complete Trouble Brewing game to a decided winner.

    The night stays strictly serial (``run_first_night`` / ``run_other_night``);
    each day is a full ``run_day``.  Win is re-evaluated at every checkpoint —
    after the opening night, after each day, and after each subsequent night
    (a night kill can end the game at the final two).  ``night_number`` is bumped
    here before each non-opening night (the phase functions don't own the clock).
    ``max_days`` is a safety cap so a pathological all-passing game still halts.
    Returns the final :func:`public_summary`.
    """
    night_agent = night_agent or AutoNightAgent()
    day_agent = day_agent or AutoDayAgent()

    await run_first_night(game, night_agent, on_info=on_info, on_system=on_system)
    game.evaluate_win()

    days = 0
    while not game.state.game_over and days < max_days:
        days += 1
        await run_day(game, day_agent, whisper_rounds=whisper_rounds, discussion_turns=discussion_turns,
                      on_public=on_public, on_system=on_system, on_whisper=on_whisper)
        if game.state.game_over:
            break
        game.state.night_number += 1
        await run_other_night(game, night_agent, on_info=on_info, on_system=on_system)
        game.evaluate_win()

    if not game.state.game_over:
        # Reached the day cap without a decision: award evil, who win any stall.
        game.declare_winner(ALIGNMENT_EVIL, "day_cap_reached")
    return public_summary(game)
