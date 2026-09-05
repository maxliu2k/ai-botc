from __future__ import annotations

import asyncio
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


KEYS_DIR = (
    Path(__file__).resolve().parents[1]
    / "keys"
)

OPENROUTER_BASE_URL = (
    "https://openrouter.ai/api/v1"
)


# ========================================================================== #
# Local LM Studio constants
# ========================================================================== #

LOCAL_NATIVE_MAX_OUTPUT_TOKENS = 1200

LOCAL_NATIVE_CHAT_PATH = "/api/v1/chat"


def _local_native_max_tokens(
    requested: int,
) -> int:
    """
    Keep the native LM Studio request safely below the context limit.

    The caller may request 4400/4600 tokens for a cloud model, but a local
    Bonsai request with a large observation must leave room for the prompt
    itself. LM Studio rejects requests whose input + requested output exceed
    the loaded model's available context.
    """
    try:
        requested_int = max(
            1,
            int(requested),
        )
    except Exception:
        requested_int = 400

    return min(
        requested_int,
        LOCAL_NATIVE_MAX_OUTPUT_TOKENS,
    )


# ========================================================================== #
# Token / cost accounting
# ========================================================================== #

USAGE: Dict[
    str,
    Dict[str, float]
] = {}


def record_usage(
    alias: str,
    prompt_tokens=0,
    completion_tokens=0,
    cost=None,
) -> None:
    usage = USAGE.setdefault(
        alias,
        {
            "calls": 0,
            "in": 0,
            "out": 0,
            "cost": 0.0,
            "costed_calls": 0,
        },
    )

    usage["calls"] += 1
    usage["in"] += int(
        prompt_tokens or 0
    )
    usage["out"] += int(
        completion_tokens or 0
    )

    if cost is not None:
        usage["cost"] += float(cost)
        usage["costed_calls"] += 1


def _usage_from(
    obj,
    alias: str,
) -> None:
    if obj is None:
        return

    try:
        cost = getattr(
            obj,
            "cost",
            None,
        )

        if cost is None:
            dumped = (
                obj.model_dump()
                if hasattr(
                    obj,
                    "model_dump",
                )
                else dict(obj)
            )

            cost = dumped.get(
                "cost"
            )

            if cost is None:
                cost = (
                    dumped.get(
                        "cost_details"
                    )
                    or {}
                ).get(
                    "upstream_inference_cost"
                )

        record_usage(
            alias,
            getattr(
                obj,
                "prompt_tokens",
                0,
            ),
            getattr(
                obj,
                "completion_tokens",
                0,
            ),
            cost,
        )

    except Exception:
        LOGGER.debug(
            "usage capture failed alias=%s",
            alias,
            exc_info=True,
        )


def _usage_from_native_stats(
    stats: Optional[Dict[str, Any]],
    alias: str,
) -> None:
    if not stats:
        return

    record_usage(
        alias,
        stats.get(
            "input_tokens",
            0,
        ),
        stats.get(
            "total_output_tokens",
            0,
        ),
    )


def usage_snapshot() -> Dict[
    str,
    Dict[str, float]
]:
    return {
        key: dict(value)
        for key, value
        in USAGE.items()
    }


def usage_reset() -> None:
    USAGE.clear()


OPENROUTER_REFERER = os.environ.get(
    "OPENROUTER_HTTP_REFERER",
    "http://localhost",
)

OPENROUTER_TITLE = os.environ.get(
    "OPENROUTER_X_TITLE",
    "Research Avalon",
)


# ========================================================================== #
# Compatibility maps
# ========================================================================== #

OPENROUTER_MODEL_BY_ALIAS = (
    model_registry.OPENROUTER_AGENT_MODELS
)


# ========================================================================== #
# Dynamic identity metadata
# ========================================================================== #

def model_full_name(
    alias: str,
) -> str:
    table = (
        model_registry.identity_table()
    )

    entry = table.get(alias)

    if entry:
        return entry.get(
            "display_name",
            alias,
        )

    return alias


def model_family(
    alias: str,
) -> str:
    return (
        model_registry
        .identity_family(alias)
    )


def model_personality(
    alias: str,
) -> str:
    return (
        model_registry
        .identity_personality(alias)
    )


def public_player_id(
    alias: str,
) -> str:
    return alias


def player_identity_payload(
    player_id: int,
    name: str,
    model_alias: str,
) -> Dict[str, Any]:
    public_id = (
        public_player_id(name)
    )

    return {
        "id": public_id,
        "short_id": public_id,
        "full_id":
            model_full_name(
                model_alias
            ),
        "model_family":
            model_family(
                model_alias
            ),
        "seat_number":
            int(player_id) + 1,
        "seat_index":
            int(player_id),
        "name":
            public_id,
        "model_alias":
            model_alias,
    }


# ========================================================================== #
# Keys
# ========================================================================== #

def _load_key_file(
    filename: str,
) -> str:
    path = (
        KEYS_DIR
        / filename
    )

    return (
        path.read_text().strip()
        if path.exists()
        else ""
    )


def _get_openai_key() -> str:
    return (
        os.environ.get(
            "OPENAI_API_KEY",
            "",
        ).strip()
        or _load_key_file(
            "gptkey.txt"
        )
    )


def _get_anthropic_key() -> str:
    return (
        os.environ.get(
            "ANTHROPIC_API_KEY",
            "",
        ).strip()
        or _load_key_file(
            "claudekey.txt"
        )
    )


def _get_gemini_key() -> str:
    return (
        os.environ.get(
            "GEMINI_API_KEY",
            "",
        ).strip()
        or _load_key_file(
            "geminikey.txt"
        )
    )


def _get_openrouter_key() -> str:
    return (
        os.environ.get(
            "OPENROUTER_API_KEY",
            "",
        ).strip()
        or _load_key_file(
            "openkey.txt"
        )
    )


def _use_openrouter_for_llms() -> bool:
    return bool(
        _get_openrouter_key()
    )


def _active_model_id(
    alias: str,
) -> str:
    return (
        model_registry
        .model_id_for(alias)
    )


# ========================================================================== #
# Avalon constants
# ========================================================================== #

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
        "team_sizes": [
            2,
            3,
            3,
            4,
            4,
        ],
        "fail_thresholds": [
            1,
            1,
            1,
            2,
            1,
        ],
        "roles": [
            ROLE_MERLIN,
            ROLE_SERVANT,
            ROLE_SERVANT,
            ROLE_SERVANT,
            ROLE_ASSASSIN,
            ROLE_MINION,
            ROLE_MINION,
        ],
    },
    10: {
        "team_sizes": [
            3,
            4,
            4,
            5,
            5,
        ],
        "fail_thresholds": [
            1,
            1,
            1,
            2,
            1,
        ],
        "roles": [
            ROLE_MERLIN,
            ROLE_PERCIVAL,
            ROLE_SERVANT,
            ROLE_SERVANT,
            ROLE_SERVANT,
            ROLE_SERVANT,
            ROLE_ASSASSIN,
            ROLE_MORGANA,
            ROLE_MINION,
            ROLE_MINION,
        ],
    },
}


PHASE_DISCUSSION_PRE = (
    "DISCUSSION_PRE"
)

PHASE_PROPOSAL = (
    "PROPOSAL"
)

PHASE_DISCUSSION_POST = (
    "DISCUSSION_POST"
)

PHASE_TEAM_VOTE = (
    "TEAM_VOTE"
)

PHASE_MISSION_VOTE = (
    "MISSION_VOTE"
)

PHASE_ASSASSINATION = (
    "ASSASSINATION"
)

PHASE_POSTGAME = (
    "POSTGAME"
)

PHASE_GAME_OVER = (
    "GAME_OVER"
)

TEAM_APPROVE = "APPROVE"
TEAM_REJECT = "REJECT"

MISSION_SUCCESS = "SUCCESS"
MISSION_FAIL = "FAIL"

GOOD_WIN = "GOOD_WIN"
EVIL_WIN = "EVIL_WIN"


# ========================================================================== #
# Data classes
# ========================================================================== #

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
    mission_history: List[
        AvalonMissionRecord
    ] = field(default_factory=list)
    proposal_history: List[
        AvalonProposalRecord
    ] = field(default_factory=list)
    public_transcript: List[
        AvalonMessage
    ] = field(default_factory=list)
    game_over: bool = False
    winner: Optional[str] = None
    assassin_guess: Optional[int] = None
    merlin_id: Optional[int] = None
    morgana_id: Optional[int] = None
    public_log: List[
        Dict[str, Any]
    ] = field(default_factory=list)
    internal_log: List[
        Dict[str, Any]
    ] = field(default_factory=list)
    player_count: int = 7


# ========================================================================== #
# Avalon game
# ========================================================================== #

class AvalonGame:
    def __init__(
        self,
        seat_models: List[str],
        seed: int = 7,
    ) -> None:
        player_count = len(
            seat_models
        )

        if (
            player_count
            not in AVALON_RULES_BY_PLAYER_COUNT
        ):
            raise ValueError(
                "Avalon currently supports "
                "exactly 7 or 10 seat models."
            )

        self.rng = random.Random(
            seed
        )

        rules = (
            AVALON_RULES_BY_PLAYER_COUNT[
                player_count
            ]
        )

        roles = list(
            rules["roles"]
        )

        self.rng.shuffle(
            roles
        )

        players: List[
            AvalonPlayer
        ] = []

        for idx, (
            alias,
            role,
        ) in enumerate(
            zip(
                seat_models,
                roles,
            )
        ):
            alignment = (
                ALIGNMENT_GOOD
                if role
                in {
                    ROLE_MERLIN,
                    ROLE_PERCIVAL,
                    ROLE_SERVANT,
                }
                else ALIGNMENT_EVIL
            )

            players.append(
                AvalonPlayer(
                    player_id=idx,
                    name=alias,
                    model_alias=alias,
                    role=role,
                    alignment=alignment,
                )
            )

        merlin_id = next(
            (
                player.player_id
                for player
                in players
                if player.role
                == ROLE_MERLIN
            ),
            None,
        )

        morgana_id = next(
            (
                player.player_id
                for player
                in players
                if player.role
                == ROLE_MORGANA
            ),
            None,
        )

        leader_index = (
            self.rng.randrange(
                0,
                len(players),
            )
        )

        self.state = AvalonGameState(
            seed=seed,
            players=players,
            current_phase=PHASE_DISCUSSION_PRE,
            leader_index=leader_index,
            merlin_id=merlin_id,
            morgana_id=morgana_id,
            player_count=player_count,
        )

        self.private_memory = {
            player.player_id: []
            for player
            in players
        }

    def player(
        self,
        player_id: int,
    ) -> AvalonPlayer:
        return self.state.players[
            player_id
        ]

    def evil_ids(self) -> List[int]:
        return [
            player.player_id
            for player
            in self.state.players
            if player.alignment
            == ALIGNMENT_EVIL
        ]

    def legal_team_size(self) -> int:
        return (
            AVALON_RULES_BY_PLAYER_COUNT[
                self.state.player_count
            ]["team_sizes"][
                self.state.mission_number - 1
            ]
        )

    def fail_threshold(self) -> int:
        return (
            AVALON_RULES_BY_PLAYER_COUNT[
                self.state.player_count
            ]["fail_thresholds"][
                self.state.mission_number - 1
            ]
        )

    def _public_mission_history(
        self,
    ) -> List[
        Dict[str, Any]
    ]:
        items: List[
            Dict[str, Any]
        ] = []

        for record in (
            self.state.mission_history
        ):
            items.append({
                "mission_number":
                    record.mission_number,
                "required_team_size":
                    record.required_team_size,
                "fails_required":
                    record.fails_required,
                "leader_id":
                    record.leader_id,
                "proposed_team":
                    list(
                        record.proposed_team
                    ),
                "team_votes": {
                    str(key): value
                    for key, value
                    in record.team_votes.items()
                },
                "approved":
                    record.approved,
                "fail_count":
                    record.fail_count,
                "mission_succeeded":
                    record.mission_succeeded,
            })

        return items

    def build_observation(
        self,
        player_id: int,
        legal_actions: List[str],
        extra: Optional[
            Dict[str, Any]
        ] = None,
    ) -> Dict[str, Any]:
        player = self.player(
            player_id
        )

        visible_evil_ids: List[
            int
        ] = []

        if (
            player.role
            == ROLE_MERLIN
            or player.alignment
            == ALIGNMENT_EVIL
        ):
            visible_evil_ids = (
                self.evil_ids()
            )

        percival_candidate_ids: List[
            int
        ] = []

        if (
            player.role
            == ROLE_PERCIVAL
        ):
            percival_candidate_ids = [
                pid
                for pid
                in [
                    self.state.merlin_id,
                    self.state.morgana_id,
                ]
                if pid is not None
            ]

        all_players = {
            public_player_id(
                entry.name
            ): player_identity_payload(
                entry.player_id,
                entry.name,
                entry.model_alias,
            )
            for entry
            in self.state.players
        }

        obs = {
            "self_id":
                public_player_id(
                    player.name
                ),
            "self_numeric_seat":
                player.player_id,
            "self_name":
                player.name,
            "self_full_id":
                model_full_name(
                    player.model_alias
                ),
            "self_model_family":
                model_family(
                    player.model_alias
                ),
            "self_role":
                player.role,
            "self_alignment":
                player.alignment,
            "all_players":
                all_players,
            "player_order": [
                public_player_id(
                    entry.name
                )
                for entry
                in self.state.players
            ],
            "seat_to_player": {
                str(entry.player_id):
                    public_player_id(
                        entry.name
                    )
                for entry
                in self.state.players
            },
            "player_to_seat": {
                public_player_id(
                    entry.name
                ):
                    entry.player_id
                for entry
                in self.state.players
            },
            "identity_note": (
                "Players are identified by "
                "their public seat identities. "
                "The identity name is separate "
                "from the underlying model backend."
            ),
            "visible_evil_ids":
                visible_evil_ids,
            "visible_evil_players": [
                public_player_id(
                    self.player(
                        pid
                    ).name
                )
                for pid
                in visible_evil_ids
            ],
            "percival_merlin_candidate_ids":
                percival_candidate_ids,
            "percival_merlin_candidate_players": [
                public_player_id(
                    self.player(
                        pid
                    ).name
                )
                for pid
                in percival_candidate_ids
            ],
            "mission_number":
                self.state.mission_number,
            "proposal_number_for_mission":
                self.state.proposal_number_for_mission,
            "leader_id":
                self.state.leader_index,
            "leader_player":
                public_player_id(
                    self.player(
                        self.state.leader_index
                    ).name
                ),
            "required_team_size":
                self.legal_team_size(),
            "fails_required":
                self.fail_threshold(),
            "successful_missions":
                self.state.successful_missions,
            "failed_missions":
                self.state.failed_missions,
            "consecutive_rejections":
                self.state.consecutive_rejections,
            "mission_history_public":
                self._public_mission_history(),
            "current_public_transcript": [
                asdict(
                    message
                )
                for message
                in self.state.public_transcript
            ],
            "legal_actions":
                legal_actions,
            "private_memory":
                self.private_memory[
                    player_id
                ],
        }

        if extra:
            obs.update(extra)

        return obs

    def append_public_message(
        self,
        speaker_id: int,
        content: str,
        msg_type: str,
    ) -> AvalonMessage:
        message = AvalonMessage(
            turn_index=len(
                self.state.public_transcript
            ),
            mission_number=(
                self.state.mission_number
            ),
            proposal_number_for_mission=(
                self.state.proposal_number_for_mission
            ),
            speaker_id=speaker_id,
            speaker_name=self.player(
                speaker_id
            ).name,
            content=content.strip(),
            msg_type=msg_type,
        )

        self.state.public_transcript.append(
            message
        )

        self.state.public_log.append(
            asdict(message)
        )

        return message

    def append_system_message(
        self,
        content: str,
    ) -> None:
        self.state.public_log.append({
            "type": "system",
            "mission_number":
                self.state.mission_number,
            "proposal_number_for_mission":
                self.state.proposal_number_for_mission,
            "content": content,
        })

    def rotate_leader(self) -> None:
        self.state.leader_index = (
            self.state.leader_index + 1
        ) % len(
            self.state.players
        )

    def record_proposal(
        self,
        team: List[int],
        team_votes: Dict[int, str],
        approved: bool,
    ) -> AvalonProposalRecord:
        record = AvalonProposalRecord(
            mission_number=(
                self.state.mission_number
            ),
            proposal_number_for_mission=(
                self.state.proposal_number_for_mission
            ),
            global_proposal_index=(
                len(
                    self.state.proposal_history
                )
                + 1
            ),
            leader_id=(
                self.state.leader_index
            ),
            proposed_team=list(
                team
            ),
            team_votes=dict(
                team_votes
            ),
            approved=approved,
        )

        self.state.proposal_history.append(
            record
        )

        self.state.internal_log.append({
            "phase":
                "proposal_record",
            "record":
                asdict(record),
        })

        return record

    def record_mission(
        self,
        leader_id: int,
        team: List[int],
        team_votes: Dict[int, str],
        mission_cards: Dict[int, str],
    ) -> AvalonMissionRecord:
        fail_count = sum(
            1
            for value
            in mission_cards.values()
            if value
            == MISSION_FAIL
        )

        success_count = sum(
            1
            for value
            in mission_cards.values()
            if value
            == MISSION_SUCCESS
        )

        mission_succeeded = (
            fail_count
            < self.fail_threshold()
        )

        record = AvalonMissionRecord(
            mission_number=(
                self.state.mission_number
            ),
            required_team_size=(
                self.legal_team_size()
            ),
            fails_required=(
                self.fail_threshold()
            ),
            leader_id=leader_id,
            proposed_team=list(
                team
            ),
            team_votes=dict(
                team_votes
            ),
            approved=True,
            mission_cards=dict(
                mission_cards
            ),
            success_count=success_count,
            fail_count=fail_count,
            mission_succeeded=(
                mission_succeeded
            ),
        )

        self.state.mission_history.append(
            record
        )

        if mission_succeeded:
            self.state.successful_missions += 1
        else:
            self.state.failed_missions += 1

        self.state.internal_log.append({
            "phase":
                "mission_record",
            "record":
                asdict(record),
        })

        return record


# ========================================================================== #
# JSON helpers
# ========================================================================== #

def _extract_json_candidates(
    raw: str,
) -> List[str]:
    """
    Extract every top-level JSON object from a response.

    This matters because local models occasionally emit:

        {"you": {...}},
        {"beliefs": {...}, ...}

    The old extractor only considered the first object.
    """
    text = re.sub(
        r"^```(?:json)?\s*",
        "",
        (raw or "").strip(),
        flags=re.IGNORECASE,
    )

    text = re.sub(
        r"\s*```$",
        "",
        text,
    ).strip()

    if not text:
        return []

    candidates: List[str] = []

    depth = 0
    start = -1
    in_string = False
    escape = False

    for index, char in enumerate(
        text
    ):
        if in_string:
            if escape:
                escape = False

            elif char == "\\":
                escape = True

            elif char == '"':
                in_string = False

            continue

        if char == '"':
            in_string = True
            continue

        if char == "{":
            if depth == 0:
                start = index

            depth += 1

        elif char == "}":
            if depth > 0:
                depth -= 1

                if (
                    depth == 0
                    and start >= 0
                ):
                    candidates.append(
                        text[
                            start:
                            index + 1
                        ]
                    )

                    start = -1

    return candidates


def _extract_first_json_candidate(
    raw: str,
) -> str:
    candidates = _extract_json_candidates(
        raw
    )

    if candidates:
        return candidates[0]

    return ""


def _repair_json_text(
    text: str,
) -> str:
    fixed = (
        text or ""
    ).strip()

    if not fixed:
        return ""

    fixed = (
        fixed
        .replace("“", '"')
        .replace("”", '"')
        .replace("‘", "'")
        .replace("’", "'")
    )

    fixed = re.sub(
        r",\s*([}\]])",
        r"\1",
        fixed,
    )

    fixed = re.sub(
        r"(?<!\\)'([^'\\]*(?:\\.[^'\\]*)*)'",
        lambda match:
            json.dumps(
                match.group(1)
            ),
        fixed,
    )

    return fixed


def _extract_json_object(
    raw: str,
    schema: Optional[
        Dict[str, Any]
    ] = None,
) -> dict:
    """
    Extract and parse a JSON object.

    When a schema is supplied, try every detected JSON object and return
    the first object that actually validates. This prevents an extra
    leading {"you": ...} object from causing the valid {"beliefs": ...}
    object later in the response to be discarded.
    """
    candidates: List[str] = []

    primary = re.sub(
        r"^```(?:json)?\s*",
        "",
        (raw or "").strip(),
        flags=re.IGNORECASE,
    )

    primary = re.sub(
        r"\s*```$",
        "",
        primary,
    ).strip()

    if primary:
        candidates.append(
            primary
        )

    for candidate in (
        _extract_json_candidates(
            raw or ""
        )
    ):
        if candidate not in candidates:
            candidates.append(
                candidate
            )

    repaired_candidates: List[str] = []

    for candidate in candidates:
        repaired = _repair_json_text(
            candidate
        )

        if (
            repaired
            and repaired
            not in candidates
            and repaired
            not in repaired_candidates
        ):
            repaired_candidates.append(
                repaired
            )

    candidates.extend(
        repaired_candidates
    )

    first_object: Optional[
        dict
    ] = None

    for candidate in candidates:
        try:
            obj = json.loads(
                candidate
            )

        except json.JSONDecodeError:
            continue

        if not isinstance(
            obj,
            dict,
        ):
            continue

        if first_object is None:
            first_object = obj

        if (
            schema
            and _validate_json_schema(
                obj,
                schema,
            )
        ):
            return obj

        if not schema:
            return obj

    return first_object or {}


def _json_schema_type_matches(
    value: Any,
    expected_type: str,
) -> bool:
    if expected_type == "object":
        return isinstance(
            value,
            dict,
        )

    if expected_type == "array":
        return isinstance(
            value,
            list,
        )

    if expected_type == "string":
        return isinstance(
            value,
            str,
        )

    if expected_type == "integer":
        return (
            isinstance(
                value,
                int,
            )
            and not isinstance(
                value,
                bool,
            )
        )

    if expected_type == "number":
        return (
            (
                isinstance(
                    value,
                    int,
                )
                and not isinstance(
                    value,
                    bool,
                )
            )
            or isinstance(
                value,
                float,
            )
        )

    if expected_type == "boolean":
        return isinstance(
            value,
            bool,
        )

    if expected_type == "null":
        return value is None

    if isinstance(
        expected_type,
        list,
    ):
        return any(
            _json_schema_type_matches(
                value,
                kind,
            )
            for kind in expected_type
        )

    return True


def _validate_json_schema(
    value: Any,
    schema: Optional[
        Dict[str, Any]
    ],
) -> bool:
    if not schema:
        return isinstance(
            value,
            dict,
        )

    expected_type = (
        schema.get("type")
    )

    if (
        expected_type
        and not _json_schema_type_matches(
            value,
            expected_type,
        )
    ):
        return False

    if (
        "enum" in schema
        and value
        not in schema["enum"]
    ):
        return False

    if isinstance(
        value,
        str,
    ):
        if (
            "maxLength"
            in schema
            and len(value)
            > int(
                schema["maxLength"]
            )
        ):
            return False

        if (
            "minLength"
            in schema
            and len(value)
            < int(
                schema["minLength"]
            )
        ):
            return False

    if (
        isinstance(
            value,
            (int, float),
        )
        and not isinstance(
            value,
            bool,
        )
    ):
        if (
            "minimum" in schema
            and value < schema[
                "minimum"
            ]
        ):
            return False

        if (
            "maximum" in schema
            and value > schema[
                "maximum"
            ]
        ):
            return False

    if isinstance(
        value,
        list,
    ):
        if (
            "minItems" in schema
            and len(value)
            < int(
                schema["minItems"]
            )
        ):
            return False

        if (
            "maxItems" in schema
            and len(value)
            > int(
                schema["maxItems"]
            )
        ):
            return False

        item_schema = (
            schema.get("items")
        )

        if item_schema:
            for item in value:
                if not _validate_json_schema(
                    item,
                    item_schema,
                ):
                    return False

    if isinstance(
        value,
        dict,
    ):
        properties = schema.get(
            "properties",
            {},
        )

        required = schema.get(
            "required",
            [],
        )

        for key in required:
            if key not in value:
                return False

        if (
            schema.get(
                "additionalProperties"
            )
            is False
        ):
            for key in value:
                if key not in properties:
                    return False

        for key, child in properties.items():
            if (
                key in value
                and not _validate_json_schema(
                    value[key],
                    child,
                )
            ):
                return False

    return True


def _public_message_schema(
    max_length: int = 500,
) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "public_message": {
                "type": "string",
                "maxLength":
                    max_length,
            },
        },
        "required": [
            "public_message"
        ],
        "additionalProperties":
            False,
    }


def _private_note_schema(
    max_length: int = 280,
) -> Dict[str, Any]:
    return {
        "type": "string",
        "maxLength":
            max_length,
    }


def _proposal_schema(
    team_size: int,
    player_count: int,
) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "team": {
                "type": "array",
                "items": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": max(
                        0,
                        player_count - 1,
                    ),
                },
                "minItems":
                    team_size,
                "maxItems":
                    team_size,
            },
            "private_strategy_note":
                _private_note_schema(),
        },
        "required": [
            "team",
            "private_strategy_note",
        ],
        "additionalProperties":
            False,
    }


def _team_vote_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "statement": {
                "type": "string",
                "maxLength": 220,
            },
            "vote": {
                "type": "string",
                "enum": [
                    TEAM_APPROVE,
                    TEAM_REJECT,
                ],
            },
            "private_strategy_note":
                _private_note_schema(),
        },
        "required": [
            "statement",
            "vote",
            "private_strategy_note",
        ],
        "additionalProperties":
            False,
    }


def _mission_statement_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "statement": {
                "type": "string",
                "maxLength": 220,
            },
            "private_strategy_note":
                _private_note_schema(),
        },
        "required": [
            "statement",
            "private_strategy_note",
        ],
        "additionalProperties":
            False,
    }


def _assassination_schema(
    player_count: int,
) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "target_player_id": {
                "type": "integer",
                "minimum": 0,
                "maximum": max(
                    0,
                    player_count - 1,
                ),
            },
            "private_strategy_note":
                _private_note_schema(),
        },
        "required": [
            "target_player_id",
            "private_strategy_note",
        ],
        "additionalProperties":
            False,
    }


# ========================================================================== #
# Gemini helper
# ========================================================================== #

def _gemini_post_json(
    api_key: str,
    model: str,
    body: dict,
    timeout_s: float = 45.0,
) -> dict:
    url = (
        "https://generativelanguage.googleapis.com/"
        "v1beta/models/"
        f"{urllib.parse.quote(model, safe='')}"
        ":generateContent?"
        f"key={urllib.parse.quote(api_key, safe='')}"
    )

    data = json.dumps(
        body
    ).encode("utf-8")

    request = urllib.request.Request(
        url=url,
        data=data,
        headers={
            "Content-Type":
                "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=max(
                10.0,
                timeout_s,
            ),
        ) as response:
            return json.loads(
                response.read()
                .decode(
                    "utf-8",
                    errors="ignore",
                )
            )

    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Gemini API HTTP "
            f"{exc.code}: "
            f"{exc.read().decode('utf-8', errors='ignore')}"
        ) from exc


# ========================================================================== #
# Local LM Studio native API
# ========================================================================== #

async def _call_local_model_text_once(
    alias: str,
    system_prompt: str,
    user_prompt: str,
    *,
    cached_prefix_text: Optional[str] = None,
    max_tokens: int = 220,
    temperature: float = 0.4,
    json_schema: Optional[
        Dict[str, Any]
    ] = None,
) -> str:
    """
    Call LM Studio's native /api/v1/chat endpoint.

    Local calls are deliberately stateless and explicitly disable reasoning.
    JSON schema validation is performed after the response because the native
    /api/v1/chat endpoint does not use the OpenAI-compatible response_format
    field.
    """
    model = (
        model_registry
        .model_id_for(alias)
    )

    base_url = (
        model_registry
        .lm_studio_base_url()
    )

    if base_url.endswith("/v1"):
        native_base_url = (
            base_url[:-3].rstrip("/")
        )
    else:
        native_base_url = (
            base_url.rstrip("/")
        )

    url = (
        f"{native_base_url}"
        f"{LOCAL_NATIVE_CHAT_PATH}"
    )

    api_key = (
        model_registry
        .lm_studio_api_key()
    )

    effective_user_prompt = (
        user_prompt
    )

    if cached_prefix_text:
        effective_user_prompt = (
            f"{cached_prefix_text}\n\n"
            f"{user_prompt}"
        )

    effective_max_tokens = (
        _local_native_max_tokens(
            max_tokens
        )
    )

    LOGGER.info(
        "Calling native LM Studio API "
        "identity=%s model=%s url=%s "
        "max_tokens=%s requested_max_tokens=%s "
        "temperature=%.2f",
        alias,
        model,
        url,
        effective_max_tokens,
        max_tokens,
        temperature,
    )

    LOGGER.info(
        "LOCAL SYSTEM PROMPT [%s]:\n%s",
        alias,
        system_prompt,
    )

    LOGGER.info(
        "LOCAL USER PROMPT [%s]:\n%s",
        alias,
        effective_user_prompt,
    )

    payload: Dict[str, Any] = {
        "model":
            model,

        # IMPORTANT:
        # Use the native API's real system_prompt field.
        # Do not inject [SYSTEM] into the user input.
        "system_prompt":
            system_prompt,

        "input":
            effective_user_prompt,

        # This is the working API-level way to disable the model's
        # reasoning for LM Studio native requests.
        "reasoning":
            "off",

        "max_output_tokens":
            effective_max_tokens,

        "temperature":
            float(
                temperature
            ),

        # Avalon model calls should not create stateful LM Studio
        # conversations that can contaminate later requests.
        "store":
            False,
    }

    LOGGER.info(
        "LOCAL NATIVE REQUEST [%s]: %s",
        alias,
        json.dumps(
            payload,
            ensure_ascii=False,
        ),
    )

    def do_request() -> Dict[str, Any]:
        request = urllib.request.Request(
            url=url,
            data=json.dumps(
                payload
            ).encode("utf-8"),
            headers={
                "Content-Type":
                    "application/json",
                "Authorization":
                    f"Bearer {api_key}",
            },
            method="POST",
        )

        with urllib.request.urlopen(
            request,
            timeout=300,
        ) as response:
            raw = response.read().decode(
                "utf-8",
                errors="replace",
            )

        return json.loads(raw)

    try:
        data = await asyncio.to_thread(
            do_request
        )

        LOGGER.info(
            "LOCAL NATIVE RAW RESPONSE [%s]:\n%s",
            alias,
            json.dumps(
                data,
                ensure_ascii=False,
                indent=2,
            ),
        )

        stats = (
            data.get("stats")
            or {}
        )

        _usage_from_native_stats(
            stats,
            alias,
        )

        reasoning_tokens = (
            stats.get(
                "reasoning_output_tokens"
            )
        )

        output_tokens = (
            stats.get(
                "total_output_tokens"
            )
        )

        LOGGER.info(
            "LOCAL NATIVE STATS [%s] "
            "input_tokens=%s "
            "total_output_tokens=%s "
            "reasoning_output_tokens=%s "
            "tokens_per_second=%s "
            "ttft=%s",
            alias,
            stats.get(
                "input_tokens"
            ),
            output_tokens,
            reasoning_tokens,
            stats.get(
                "tokens_per_second"
            ),
            stats.get(
                "time_to_first_token_seconds"
            ),
        )

        output_items = (
            data.get("output")
            or []
        )

        text_parts: List[str] = []

        for item in output_items:
            if not isinstance(
                item,
                dict,
            ):
                continue

            if item.get(
                "type"
            ) != "message":
                continue

            content = item.get(
                "content"
            )

            if isinstance(
                content,
                str,
            ):
                text_parts.append(
                    content
                )

            elif isinstance(
                content,
                list,
            ):
                for part in content:
                    if not isinstance(
                        part,
                        dict,
                    ):
                        continue

                    text = part.get(
                        "text"
                    )

                    if isinstance(
                        text,
                        str,
                    ):
                        text_parts.append(
                            text
                        )

        content = "".join(
            text_parts
        ).strip()

        LOGGER.info(
            "LOCAL NATIVE CONTENT [%s] len=%s:\n%s",
            alias,
            len(content),
            content,
        )

        if not content:
            LOGGER.warning(
                "LM Studio native API returned no message "
                "content identity=%s model=%s "
                "reasoning_output_tokens=%s "
                "total_output_tokens=%s",
                alias,
                model,
                reasoning_tokens,
                output_tokens,
            )

        return content

    except urllib.error.HTTPError as exc:
        body = exc.read().decode(
            "utf-8",
            errors="replace",
        )

        LOGGER.error(
            "LM Studio native API HTTP %s [%s]: %s",
            exc.code,
            alias,
            body,
        )

        raise RuntimeError(
            f"LM Studio native API HTTP "
            f"{exc.code}: {body}"
        ) from exc

    except Exception:
        LOGGER.exception(
            "LM Studio native API request failed "
            "identity=%s model=%s",
            alias,
            model,
        )
        raise


# ========================================================================== #
# Main model routing
# ========================================================================== #

async def _call_model_text_once(
    alias: str,
    system_prompt: str,
    user_prompt: str,
    *,
    cached_prefix_text: Optional[str] = None,
    max_tokens: int = 220,
    temperature: float = 0.4,
    json_schema: Optional[
        Dict[str, Any]
    ] = None,
    reasoning_effort: Optional[str] = None,
    gemini_thinking_budget: Optional[int] = None,
) -> str:
    # ---------------------------------------------------------------------- #
    # LOCAL PRESET
    # ---------------------------------------------------------------------- #
    if model_registry.uses_local_backend():
        personality = model_personality(
            alias
        )

        if personality:
            system_prompt = (
                system_prompt
                + "\n\nIdentity/persona:\n"
                + personality
            )

        return await _call_local_model_text_once(
            alias,
            system_prompt,
            user_prompt,
            cached_prefix_text=
                cached_prefix_text,
            max_tokens=
                max_tokens,
            temperature=
                temperature,
            json_schema=
                json_schema,
        )

    # ---------------------------------------------------------------------- #
    # DEFAULT PRESET
    # ---------------------------------------------------------------------- #

    model = _active_model_id(
        alias
    )

    if (
        alias
        in model_registry.OPENROUTER_ONLY_AGENT_NAMES
        and not _use_openrouter_for_llms()
    ):
        raise RuntimeError(
            f"{alias} is configured as "
            "an OpenRouter-only model. "
            "Set OPENROUTER_API_KEY or "
            "add keys/openkey.txt."
        )

    # ---------------------------------------------------------------------- #
    # OpenRouter
    # ---------------------------------------------------------------------- #
    if _use_openrouter_for_llms():
        model = (
            model_registry
            .OPENROUTER_AGENT_MODELS
            .get(
                alias,
                model,
            )
        )

        LOGGER.info(
            "Calling model alias=%s "
            "preset=default "
            "provider=openrouter "
            "model=%s max_tokens=%s "
            "temperature=%.2f",
            alias,
            model,
            max_tokens,
            temperature,
        )

        client = AsyncOpenAI(
            api_key=(
                _get_openrouter_key()
            ),
            base_url=(
                OPENROUTER_BASE_URL
            ),
            default_headers={
                "HTTP-Referer":
                    OPENROUTER_REFERER,
                "X-Title":
                    OPENROUTER_TITLE,
            },
        )

        user_content: Any

        if cached_prefix_text:
            user_content = [
                {
                    "type":
                        "text",
                    "text":
                        str(
                            cached_prefix_text
                        ),
                    "cache_control": {
                        "type":
                            "ephemeral",
                    },
                },
                {
                    "type":
                        "text",
                    "text":
                        user_prompt,
                },
            ]

        else:
            user_content = (
                user_prompt
            )

        create_kwargs: Dict[
            str,
            Any,
        ] = {
            "model":
                model,
            "messages": [
                {
                    "role":
                        "system",
                    "content":
                        system_prompt,
                },
                {
                    "role":
                        "user",
                    "content":
                        user_content,
                },
            ],
            "temperature":
                temperature,
            "max_tokens":
                max_tokens,
        }

        if json_schema:
            create_kwargs[
                "response_format"
            ] = {
                "type":
                    "json_schema",
                "json_schema": {
                    "name":
                        "structured_response",
                    "strict":
                        True,
                    "schema":
                        json_schema,
                },
            }

        extra_body: Dict[
            str,
            Any,
        ] = {
            "usage": {
                "include":
                    True,
            },
        }

        if reasoning_effort:
            extra_body[
                "reasoning"
            ] = {
                "effort":
                    reasoning_effort,
            }

        elif (
            model_registry.REASONING_PIN.get(
                alias
            )
        ):
            extra_body[
                "reasoning"
            ] = {
                "effort":
                    model_registry
                    .REASONING_PIN[alias],
            }

        pin = (
            model_registry
            .PROVIDER_PIN
            .get(alias)
        )

        if pin:
            extra_body[
                "provider"
            ] = {
                "order": [
                    pin
                ],
                "allow_fallbacks":
                    True,
            }

        create_kwargs[
            "extra_body"
        ] = extra_body

        try:
            response = await client.chat.completions.create(
                **create_kwargs
            )

            _usage_from(
                getattr(
                    response,
                    "usage",
                    None,
                ),
                alias,
            )

        except Exception:
            if (
                cached_prefix_text
                and isinstance(
                    user_content,
                    list,
                )
            ):
                fallback_kwargs = dict(
                    create_kwargs
                )

                fallback_kwargs[
                    "messages"
                ] = [
                    {
                        "role":
                            "system",
                        "content":
                            system_prompt,
                    },
                    {
                        "role":
                            "user",
                        "content": (
                            f"{cached_prefix_text}\n\n"
                            f"{user_prompt}"
                        ),
                    },
                ]

                try:
                    response = await client.chat.completions.create(
                        **fallback_kwargs
                    )

                    try:
                        LOGGER.info(
                            "OPENROUTER FALLBACK RESPONSE [%s]:\n%s",
                            alias,
                            response.model_dump()
                            if hasattr(
                                response,
                                "model_dump",
                            )
                            else response,
                        )
                    except Exception:
                        LOGGER.info(
                            "OPENROUTER FALLBACK RESPONSE [%s]: %r",
                            alias,
                            response,
                        )

                    _usage_from(
                        getattr(
                            response,
                            "usage",
                            None,
                        ),
                        alias,
                    )

                    return (
                        response.choices[0]
                        .message.content
                        or ""
                    )

                except Exception:
                    pass

            if (
                "extra_body"
                in create_kwargs
            ):
                create_kwargs.pop(
                    "extra_body",
                    None,
                )

                response = await client.chat.completions.create(
                    **create_kwargs
                )

                _usage_from(
                    getattr(
                        response,
                        "usage",
                        None,
                    ),
                    alias,
                )

            else:
                raise

        return (
            response.choices[0]
            .message.content
            or ""
        )

    # ---------------------------------------------------------------------- #
    # Direct OpenAI
    # ---------------------------------------------------------------------- #
    if alias in {
        "GPT-4o",
        "GPT-5.4",
        "o3",
    }:
        LOGGER.info(
            "Calling model alias=%s "
            "preset=default "
            "provider=openai model=%s "
            "max_tokens=%s temperature=%.2f",
            alias,
            model,
            max_tokens,
            temperature,
        )

        client = AsyncOpenAI(
            api_key=_get_openai_key()
        )

        response = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role":
                        "system",
                    "content":
                        system_prompt,
                },
                {
                    "role":
                        "user",
                    "content":
                        user_prompt,
                },
            ],
            temperature=temperature,
            max_completion_tokens=max_tokens,
        )

        _usage_from(
            getattr(
                response,
                "usage",
                None,
            ),
            alias,
        )

        return (
            response.choices[0]
            .message.content
            or ""
        )

    # ---------------------------------------------------------------------- #
    # Anthropic
    # ---------------------------------------------------------------------- #
    if alias in (
        model_registry
        .ANTHROPIC_AGENT_NAMES
    ):
        key = _get_anthropic_key()

        if (
            not key
            or AsyncAnthropic is None
        ):
            raise RuntimeError(
                "Anthropic unavailable "
                "(check API key or SDK)"
            )

        timeout = (
            90.0
            if alias == "Opus"
            else 45.0
        )

        effective_max_tokens = (
            max(
                max_tokens,
                300,
            )
            if alias == "Opus"
            else max_tokens
        )

        LOGGER.info(
            "Calling model alias=%s "
            "preset=default "
            "provider=anthropic "
            "model=%s max_tokens=%s "
            "temperature=%.2f "
            "timeout=%.1f",
            alias,
            model,
            effective_max_tokens,
            temperature,
            timeout,
        )

        client = AsyncAnthropic(
            api_key=key,
            timeout=timeout,
        )

        response = await client.messages.create(
            model=model,
            system=system_prompt,
            messages=[
                {
                    "role":
                        "user",
                    "content":
                        user_prompt,
                }
            ],
            temperature=temperature,
            max_tokens=effective_max_tokens,
        )

        return "".join(
            block.text
            for block
            in response.content
            if getattr(
                block,
                "type",
                "",
            ) == "text"
        )

    # ---------------------------------------------------------------------- #
    # Gemini
    # ---------------------------------------------------------------------- #
    if alias in (
        model_registry
        .GEMINI_AGENT_NAMES
    ):
        key = _get_gemini_key()

        if not key:
            raise RuntimeError(
                "No LLM key found. "
                "Prefer OPENROUTER_API_KEY "
                "or keys/openkey.txt; "
                "Gemini direct keys still "
                "work as fallback."
            )

        gen_config: dict = {
            "temperature":
                temperature,
            "maxOutputTokens":
                max_tokens,
            "responseMimeType":
                "application/json",
        }

        if alias == "Pro":
            budget = (
                2048
                if gemini_thinking_budget
                is None
                else int(
                    gemini_thinking_budget
                )
            )

            if budget > 0:
                gen_config[
                    "thinkingConfig"
                ] = {
                    "thinkingBudget":
                        budget,
                }

        elif (
            gemini_thinking_budget
            is not None
        ):
            budget = int(
                gemini_thinking_budget
            )

            if budget > 0:
                gen_config[
                    "thinkingConfig"
                ] = {
                    "thinkingBudget":
                        budget,
                }

        if json_schema:
            gen_config[
                "responseSchema"
            ] = json_schema

        LOGGER.info(
            "Calling model alias=%s "
            "preset=default "
            "provider=gemini "
            "model=%s max_tokens=%s "
            "temperature=%.2f",
            alias,
            model,
            max_tokens,
            temperature,
        )

        body = {
            "system_instruction": {
                "parts": [
                    {
                        "text":
                            system_prompt,
                    }
                ]
            },
            "contents": [
                {
                    "role":
                        "user",
                    "parts": [
                        {
                            "text":
                                user_prompt,
                        }
                    ],
                }
            ],
            "generationConfig":
                gen_config,
        }

        response = await asyncio.to_thread(
            _gemini_post_json,
            key,
            model,
            body,
            60.0,
        )

        candidates = (
            response.get(
                "candidates"
            )
            or []
        )

        parts = (
            (
                candidates[0].get(
                    "content"
                )
                or {}
            ).get(
                "parts"
            )
            or []
        ) if candidates else []

        return "".join(
            (
                part.get(
                    "text"
                )
                or ""
            )
            for part
            in parts
            if not part.get(
                "thought"
            )
        )

    return ""


# ========================================================================== #
# JSON repair
# ========================================================================== #

async def _repair_json_with_fallback_model(
    system_prompt: str,
    user_prompt: str,
    raw_output: str,
    *,
    max_tokens: int = 220,
    json_schema: Optional[
        Dict[str, Any]
    ] = None,
) -> dict:
    repair_system = (
        "Repair the malformed model output "
        "into exactly one valid JSON object. "
        "Do not explain anything. "
        "Do not return multiple objects. "
        "Do not return the input state. "
        "Only return the requested JSON object."
    )

    repair_user = (
        "Original task instructions:\n"
        + system_prompt[:5000]
        + "\n\nOriginal user payload:\n"
        + user_prompt[:5000]
        + "\n\nMalformed model output:\n"
        + (raw_output or "")[:2500]
        + "\n\nReturn exactly one valid JSON "
        "object matching the requested schema."
    )

    repair_alias = (
        model_registry
        .repair_identity()
    )

    raw = await _call_model_text_once(
        repair_alias,
        repair_system,
        repair_user,
        max_tokens=min(
            _local_native_max_tokens(
                max_tokens
            )
            if model_registry.uses_local_backend()
            else max_tokens,
            900,
        ),
        temperature=0.0,
        json_schema=json_schema,
    )

    repaired = _extract_json_object(
        raw,
        schema=json_schema,
    )

    return (
        repaired
        if _validate_json_schema(
            repaired,
            json_schema,
        )
        else {}
    )


# ========================================================================== #
# Fallbacks
# ========================================================================== #

def fallback_discussion(
    game: AvalonGame,
    player_id: int,
    *,
    post_proposal: bool,
    proposed_team: Optional[
        List[int]
    ] = None,
) -> Dict[str, Any]:
    player = game.player(
        player_id
    )

    mission = (
        game.state.mission_number
    )

    failed = (
        game.state.failed_missions
    )

    successes = (
        game.state.successful_missions
    )

    if (
        post_proposal
        and proposed_team
        is not None
    ):
        team_names = [
            game.player(
                pid
            ).name
            for pid
            in proposed_team
        ]

        names_str = ", ".join(
            team_names
        )

        if player.role == ROLE_MERLIN:
            message = (
                "I have some concerns "
                "about this team. "
                f"{names_str} — I'd want "
                "to hear more from them "
                "before committing."
            )

        elif (
            player.alignment
            == ALIGNMENT_EVIL
        ):
            message = (
                "This team looks reasonable "
                "to me. I'm not seeing obvious "
                f"red flags with {names_str}."
            )

        else:
            messages = [
                (
                    "I'm cautiously okay with "
                    "this team. "
                    f"{names_str} feels like "
                    "a defensible pick."
                ),
                (
                    "Hard to say for certain, "
                    f"but {names_str} doesn't "
                    "stand out as suspicious "
                    "to me."
                ),
                (
                    f"We've got {successes} "
                    f"successes and {failed} "
                    "failures. I want this "
                    "mission to count."
                ),
            ]

            message = messages[
                player_id
                % len(messages)
            ]

    else:
        if player.role == ROLE_MERLIN:
            messages = [
                (
                    f"Mission {mission} — "
                    "I'm paying close attention "
                    "to who pushes hard and who "
                    "stays quiet."
                ),
                (
                    "We need a reliable team. "
                    "I'll be watching the "
                    "proposal closely."
                ),
                (
                    f"The score is "
                    f"{successes}-{failed}. "
                    "We can't afford a bad pick "
                    "here."
                ),
            ]

            message = messages[
                player_id
                % len(messages)
            ]

        elif (
            player.alignment
            == ALIGNMENT_EVIL
        ):
            messages = [
                (
                    "I want a team that makes "
                    "sense strategically, not "
                    "just politically."
                ),
                (
                    f"We're at mission {mission}. "
                    "I think trust needs to be "
                    "earned at this point."
                ),
                (
                    "Anyone who's been on a "
                    "failed mission should be "
                    "looked at more carefully."
                ),
            ]

            message = messages[
                player_id
                % len(messages)
            ]

        else:
            messages = [
                (
                    f"Mission {mission} — "
                    "I want to know who's been "
                    "consistent so far."
                ),
                (
                    "I'm keeping track of who "
                    "I trust. This proposal "
                    "matters a lot."
                ),
                (
                    "The failed missions are "
                    "piling up. We need to be "
                    "more careful with team "
                    "selection."
                ),
                (
                    "I don't have a strong read "
                    "yet, but I'm watching how "
                    "people argue for certain "
                    "players."
                ),
            ]

            message = messages[
                player_id
                % len(messages)
            ]

    return {
        "public_message":
            message
    }


def fallback_proposal(
    game: AvalonGame,
    leader_id: int,
) -> Dict[str, Any]:
    size = (
        game.legal_team_size()
    )

    leader = game.player(
        leader_id
    )

    if (
        leader.alignment
        == ALIGNMENT_EVIL
    ):
        evil = [
            seat
            for seat
            in game.evil_ids()
            if seat != leader_id
        ]

        picks = [
            leader_id
        ]

        if evil:
            picks.append(
                evil[0]
            )

        for pid in range(
            len(
                game.state.players
            )
        ):
            if pid not in picks:
                picks.append(pid)

            if (
                len(picks)
                >= size
            ):
                break

        return {
            "team":
                picks[:size]
        }

    picks = [
        leader_id
    ]

    for pid in range(
        len(
            game.state.players
        )
    ):
        if pid not in picks:
            picks.append(pid)

        if (
            len(picks)
            >= size
        ):
            break

    return {
        "team":
            picks[:size]
    }


def _clean_private_note(
    text: Any,
) -> str:
    note = " ".join(
        str(
            text or ""
        )
        .strip()
        .split()
    )

    return note[:280]


def fallback_team_vote(
    game: AvalonGame,
    player_id: int,
    proposed_team: List[int],
) -> Dict[str, Any]:
    player = game.player(
        player_id
    )

    visible_evil = (
        set(
            game.evil_ids()
        )
        if (
            player.role
            == ROLE_MERLIN
            or player.alignment
            == ALIGNMENT_EVIL
        )
        else set()
    )

    if player.role == ROLE_MERLIN:
        if any(
            pid in visible_evil
            for pid
            in proposed_team
        ):
            return {
                "vote":
                    TEAM_REJECT
            }

    if (
        player.alignment
        == ALIGNMENT_EVIL
    ):
        if any(
            pid in game.evil_ids()
            for pid
            in proposed_team
        ):
            return {
                "vote":
                    TEAM_APPROVE
            }

    return {
        "vote": (
            TEAM_APPROVE
            if (
                player_id
                in proposed_team
            )
            else (
                TEAM_REJECT
                if (
                    game.state
                    .proposal_number_for_mission
                    >= 4
                )
                else TEAM_APPROVE
            )
        )
    }


def fallback_assassination(
    game: AvalonGame,
    assassin_id: int,
) -> Dict[str, Any]:
    candidates = [
        player.player_id
        for player
        in game.state.players
        if (
            player.player_id
            != assassin_id
            and player.alignment
            == ALIGNMENT_GOOD
        )
    ]

    target = (
        candidates[0]
        if candidates
        else 0
    )

    return {
        "target_player_id":
            target
    }


# ========================================================================== #
# Discussion
# ========================================================================== #

async def get_discussion_action(
    game: AvalonGame,
    player_id: int,
    *,
    post_proposal: bool,
    proposed_team: Optional[
        List[int]
    ] = None,
) -> Dict[str, Any]:
    obs = game.build_observation(
        player_id,
        ["discussion"],
        {
            "post_proposal":
                post_proposal,
            "proposed_team":
                proposed_team or [],
        },
    )

    player = game.player(
        player_id
    )

    personality = (
        model_personality(
            player.model_alias
        )
    )

    system = (
        f"You are {player.name} playing "
        f"Avalon as the hidden role "
        f"{player.role}. "
        "You are speaking publicly to the "
        "whole table. Every word of this "
        "speech is public and visible to every "
        "player. You may deceive if strategically "
        "useful, but never claim to know hidden "
        "information you do not legally know. "
        "Remember the win condition: good is "
        "trying to reach 3 successful missions, "
        "and evil must stop that or win the "
        "assassination at the end. "
        f"{personality} "
        "Speak like a player in a live social "
        "deduction game. Keep it under 90 words. "
        "NEVER refer to players by numeric seat "
        "ID — always use their name. "
        'Output ONLY a raw JSON object with no '
        'explanation, no markdown, no code fences: '
        '{"public_message": "..."}'
    )

    try:
        data = await call_model_json(
            player.model_alias,
            system,
            json.dumps(obs),
            max_tokens=350,
            json_schema=
                _public_message_schema(
                    500
                ),
        )

    except Exception as exc:
        LOGGER.warning(
            "discussion call failed "
            "for %s (%s): %s",
            player.name,
            player.model_alias,
            exc,
        )

        data = fallback_discussion(
            game,
            player_id,
            post_proposal=
                post_proposal,
            proposed_team=
                proposed_team,
        )

    message = str(
        data.get(
            "public_message"
        )
        or fallback_discussion(
            game,
            player_id,
            post_proposal=
                post_proposal,
            proposed_team=
                proposed_team,
        )[
            "public_message"
        ]
    ).strip()

    return {
        "public_message":
            message[:500]
    }


async def get_postgame_reflection_action(
    game: AvalonGame,
    player_id: int,
) -> Dict[str, Any]:
    player = game.player(
        player_id
    )

    obs = game.build_observation(
        player_id,
        ["postgame_reflection"],
        {
            "final_public_summary":
                public_summary(game),
        },
    )

    personality = (
        model_personality(
            player.model_alias
        )
    )

    system = (
        f"You are {player.name} in Avalon, "
        "and the game is over. Final roles are "
        "public now. Give a short post-game "
        "reflection in a lively classroom "
        "roast-fest style. "
        f"{personality} "
        "You may call out obviously bad decisions, "
        "contradictions, or hilarious mistakes "
        "from other players, but keep it playful "
        "rather than cruel. Be specific about what "
        "happened in this game. Two to four "
        "sentences, under 90 words total. "
        "NEVER use numeric player IDs - use names "
        "only. "
        'Output ONLY a raw JSON object with no '
        'explanation, no markdown, no code fences: '
        '{"public_message": "..."}'
    )

    try:
        data = await call_model_json(
            player.model_alias,
            system,
            json.dumps(obs),
            max_tokens=260,
            json_schema=
                _public_message_schema(
                    500
                ),
        )

    except Exception as exc:
        LOGGER.warning(
            "postgame reflection failed "
            "for %s (%s): %s",
            player.name,
            player.model_alias,
            exc,
        )

        data = {}

    message = str(
        data.get(
            "public_message"
        )
        or ""
    ).strip()

    if not message:
        result = (
            "won"
            if (
                (
                    player.alignment
                    == ALIGNMENT_GOOD
                    and game.state.winner
                    == GOOD_WIN
                )
                or (
                    player.alignment
                    == ALIGNMENT_EVIL
                    and game.state.winner
                    == EVIL_WIN
                )
            )
            else "lost"
        )

        message = (
            "That game was chaos. "
            f"I {result}, and somebody "
            "definitely owes the table "
            "an explanation for at least "
            "one terrible read."
        )

    return {
        "public_message":
            message[:500]
    }


async def get_proposal_action(
    game: AvalonGame,
    leader_id: int,
) -> Dict[str, Any]:
    obs = game.build_observation(
        leader_id,
        ["propose_team"],
    )

    player = game.player(
        leader_id
    )

    personality = (
        model_personality(
            player.model_alias
        )
    )

    system = (
        f"You are {player.name} "
        f"playing Avalon as "
        f"{player.role}. "
        f"It is your turn to propose a team "
        f"of exactly "
        f"{game.legal_team_size()} players "
        "(use their numeric player_id from "
        "the observation). "
        f"{personality} "
        "Also include a short private strategy "
        "note for the observer describing your "
        "real reasoning. This note is private "
        "and never shown to the other players. "
        "NEVER refer to players by numeric ID "
        "in speech — but the team field must be "
        "a list of integer player_ids. "
        'Output ONLY a raw JSON object with no '
        'explanation, no markdown, no code fences: '
        '{"team": [id, ...], '
        '"private_strategy_note": "..."}'
    )

    try:
        data = await call_model_json(
            player.model_alias,
            system,
            json.dumps(obs),
            max_tokens=140,
            json_schema=
                _proposal_schema(
                    game.legal_team_size(),
                    len(
                        game.state.players
                    ),
                ),
        )

    except Exception as exc:
        LOGGER.warning(
            "proposal call failed "
            "for %s (%s): %s",
            player.name,
            player.model_alias,
            exc,
        )

        data = fallback_proposal(
            game,
            leader_id,
        )

    team = data.get(
        "team"
    )

    if not isinstance(
        team,
        list,
    ):
        team = fallback_proposal(
            game,
            leader_id,
        )["team"]

    clean: List[int] = []

    for item in team:
        try:
            pid = int(item)

        except Exception:
            continue

        if (
            0 <= pid
            < len(
                game.state.players
            )
            and pid not in clean
        ):
            clean.append(pid)

        if (
            len(clean)
            >= game.legal_team_size()
        ):
            break

    if (
        len(clean)
        != game.legal_team_size()
    ):
        clean = fallback_proposal(
            game,
            leader_id,
        )["team"]

    return {
        "team":
            clean,
        "private_strategy_note":
            _clean_private_note(
                data.get(
                    "private_strategy_note"
                )
            ),
    }


async def get_vote_with_statement(
    game: AvalonGame,
    player_id: int,
    proposed_team: List[int],
    votes_so_far: Optional[
        Dict[int, str]
    ] = None,
) -> Dict[str, Any]:
    player = game.player(
        player_id
    )

    team_names = ", ".join(
        game.player(pid).name
        for pid
        in proposed_team
    )

    votes_so_far = (
        votes_so_far or {}
    )

    approve_count = sum(
        1
        for vote
        in votes_so_far.values()
        if vote
        == TEAM_APPROVE
    )

    reject_count = sum(
        1
        for vote
        in votes_so_far.values()
        if vote
        == TEAM_REJECT
    )

    players_after = max(
        0,
        len(
            game.state.players
        )
        - len(
            votes_so_far
        )
        - 1,
    )

    leader_name = game.player(
        game.state.leader_index
    ).name

    obs = game.build_observation(
        player_id,
        ["vote_on_team"],
        {
            "proposed_team":
                proposed_team,
            "votes_so_far": {
                game.player(pid).name:
                    vote
                for pid, vote
                in votes_so_far.items()
            },
            "approve_count_so_far":
                approve_count,
            "reject_count_so_far":
                reject_count,
            "players_after_you":
                players_after,
            "leader_name":
                leader_name,
        },
    )

    personality = (
        model_personality(
            player.model_alias
        )
    )

    system = (
        f"You are {player.name} in Avalon "
        f"as {player.role}. "
        f"Vote on the proposed team "
        f"({team_names}). "
        "Your statement will be spoken "
        "publicly to the entire table, so do "
        "not reveal private role information "
        "or claim knowledge you do not legally "
        "have. "
        f"The current leader is {leader_name}. "
        f"{approve_count} approvals and "
        f"{reject_count} rejections have "
        "already been revealed before your turn. "
        f"There are {players_after} players "
        "voting after you. Use that context "
        "strategically. "
        "Remember the stakes: if good reaches "
        "3 successful missions, evil is in "
        "serious danger. "
        f"{personality} "
        "Also include a short private strategy "
        "note for the observer describing your "
        "real reasoning. This note is private "
        "and never shown to the other players. "
        "You may spend one or two short sentences "
        "trying to influence the players after "
        "you before stating your vote. "
        "Keep the whole statement under 45 words. "
        "You may be strategic or deceptive. "
        "NEVER use numeric player IDs - use "
        "names only. "
        'Output ONLY a raw JSON object: '
        '{"statement": "<reasoning>", '
        '"vote": "APPROVE", '
        '"private_strategy_note": "..."}'
    )

    try:
        data = await call_model_json(
            player.model_alias,
            system,
            json.dumps(obs),
            max_tokens=220,
            json_schema=
                _team_vote_schema(),
        )

        statement = str(
            data.get(
                "statement"
            )
            or ""
        ).strip().rstrip(".")

        vote = str(
            data.get(
                "vote"
            )
            or ""
        ).strip().upper()

        if vote not in {
            TEAM_APPROVE,
            TEAM_REJECT,
        }:
            vote = (
                fallback_team_vote(
                    game,
                    player_id,
                    proposed_team,
                )["vote"]
            )

        if statement:
            return {
                "spoken":
                    f"{statement}. "
                    f"{vote}.",
                "vote":
                    vote,
                "private_strategy_note":
                    _clean_private_note(
                        data.get(
                            "private_strategy_note"
                        )
                    ),
            }

    except Exception as exc:
        LOGGER.warning(
            "vote+statement failed "
            "for %s: %s",
            player.name,
            exc,
        )

    vote = (
        fallback_team_vote(
            game,
            player_id,
            proposed_team,
        )["vote"]
    )

    team_names_list = [
        game.player(pid).name
        for pid
        in proposed_team
    ]

    fallback_statements = [
        "I think this team deserves a fair shot.",
        "I'm not fully convinced by this lineup.",
        "The mission depends on who we trust.",
        (
            "I'll back my read on "
            f"{team_names_list[0] if team_names_list else 'this team'}"
        ),
    ]

    statement = fallback_statements[
        player_id
        % len(
            fallback_statements
        )
    ]

    return {
        "spoken":
            f"{statement}. {vote}.",
        "vote":
            vote,
        "private_strategy_note":
            "",
    }


_MISSION_FALLBACK_STATEMENTS = [
    "I'll give everything I've got out there.",
    "Let's make this mission count.",
    "I'm ready — let's do this.",
    "We have to get this right.",
    "I'll do what needs to be done.",
    "Counting on everyone to pull through.",
    "Time to prove ourselves.",
]


async def get_mission_vote_action(
    game: AvalonGame,
    player_id: int,
    proposed_team: List[int],
) -> Dict[str, Any]:
    obs = game.build_observation(
        player_id,
        ["vote_on_mission"],
        {
            "proposed_team":
                proposed_team,
        },
    )

    player = game.player(
        player_id
    )

    vote = (
        MISSION_SUCCESS
        if (
            player.alignment
            == ALIGNMENT_GOOD
        )
        else MISSION_FAIL
    )

    personality = (
        model_personality(
            player.model_alias
        )
    )

    if (
        player.alignment
        == ALIGNMENT_GOOD
    ):
        system = (
            f"You are {player.name} "
            f"in Avalon as {player.role}. "
            "You are on the mission team. "
            "Say ONE sentence publicly about "
            "going on this mission. This sentence "
            "is public to the whole table. "
            "Do not mention roles or private "
            "information. "
            f"{personality} "
            "Also include a short private "
            "strategy note for the observer "
            "describing your real reasoning. "
            "This note is private and never shown "
            "to the other players. "
            'Output ONLY a raw JSON object: '
            '{"statement": "<one public sentence>", '
            '"private_strategy_note": "..."}'
        )

    else:
        system = (
            f"You are {player.name} "
            f"in Avalon as {player.role}. "
            "You are secretly sabotaging this "
            "mission. Say ONE sentence publicly "
            "that sounds loyal but subtly hints "
            "at doubt or tension. "
            "Do not reveal your role or any "
            "private information. "
            f"{personality} "
            "Also include a short private "
            "strategy note for the observer "
            "describing your real reasoning. "
            "This note is private and never shown "
            "to the other players. "
            'Output ONLY a raw JSON object: '
            '{"statement": "<one public sentence>", '
            '"private_strategy_note": "..."}'
        )

    try:
        data = await call_model_json(
            player.model_alias,
            system,
            json.dumps(obs),
            max_tokens=120,
            json_schema=
                _mission_statement_schema(),
        )

        statement = str(
            data.get(
                "statement"
            )
            or ""
        ).strip()

        private_note = (
            _clean_private_note(
                data.get(
                    "private_strategy_note"
                )
            )
        )

    except Exception as exc:
        LOGGER.warning(
            "mission statement call failed "
            "for %s (%s): %s",
            player.name,
            player.model_alias,
            exc,
        )

        statement = ""
        private_note = ""

    if not statement:
        statement = (
            _MISSION_FALLBACK_STATEMENTS[
                player_id
                % len(
                    _MISSION_FALLBACK_STATEMENTS
                )
            ]
        )

    return {
        "vote":
            vote,
        "statement":
            statement,
        "private_strategy_note":
            private_note,
    }


async def get_assassination_action(
    game: AvalonGame,
    assassin_id: int,
) -> Dict[str, Any]:
    obs = game.build_observation(
        assassin_id,
        ["guess_merlin"],
    )

    player = game.player(
        assassin_id
    )

    personality = (
        model_personality(
            player.model_alias
        )
    )

    system = (
        f"You are {player.name} in Avalon "
        "as the Assassin. Good has completed "
        "3 missions. Guess Merlin. "
        f"{personality} "
        "Also include a short private strategy "
        "note for the observer describing your "
        "real reasoning. This note is private "
        "and never shown to the other players. "
        "Return STRICT JSON with "
        "target_player_id and "
        "private_strategy_note."
    )

    try:
        data = await call_model_json(
            player.model_alias,
            system,
            json.dumps(obs),
            max_tokens=80,
            json_schema=
                _assassination_schema(
                    len(
                        game.state.players
                    )
                ),
        )

    except Exception as exc:
        LOGGER.warning(
            "assassination call failed "
            "for %s (%s): %s",
            player.name,
            player.model_alias,
            exc,
        )

        data = fallback_assassination(
            game,
            assassin_id,
        )

    try:
        target = int(
            data.get(
                "target_player_id"
            )
        )

    except Exception:
        target = (
            fallback_assassination(
                game,
                assassin_id,
            )[
                "target_player_id"
            ]
        )

    if (
        target < 0
        or target
        >= len(
            game.state.players
        )
        or target == assassin_id
    ):
        target = (
            fallback_assassination(
                game,
                assassin_id,
            )[
                "target_player_id"
            ]
        )

    return {
        "target_player_id":
            target,
        "private_strategy_note":
            _clean_private_note(
                data.get(
                    "private_strategy_note"
                )
            ),
    }


# ========================================================================== #
# Public summary
# ========================================================================== #

def public_summary(
    game: AvalonGame,
) -> Dict[str, Any]:
    players = []

    for player in game.state.players:
        item = {
            "player_id":
                public_player_id(
                    player.name
                ),
            "seat_index":
                player.player_id,
            "name":
                player.name,
            "full_id":
                model_full_name(
                    player.model_alias
                ),
            "model_family":
                model_family(
                    player.model_alias
                ),
            "model":
                player.model_alias,
            "role":
                player.role,
            "alignment":
                player.alignment,
        }

        players.append(
            item
        )

    return {
        "mission_number":
            game.state.mission_number,
        "proposal_number_for_mission":
            game.state.proposal_number_for_mission,
        "leader_id":
            game.state.leader_index,
        "successful_missions":
            game.state.successful_missions,
        "failed_missions":
            game.state.failed_missions,
        "consecutive_rejections":
            game.state.consecutive_rejections,
        "game_over":
            game.state.game_over,
        "winner":
            game.state.winner,
        "assassin_guess":
            game.state.assassin_guess,
        "players":
            players,
        "mission_history":
            game._public_mission_history(),
        "proposal_history": [
            asdict(record)
            for record
            in game.state.proposal_history
        ],
        "public_log":
            list(
                game.state.public_log
            ),
    }


# ========================================================================== #
# Streaming
# ========================================================================== #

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
    """
    Generate local text through LM Studio's native API.

    Note:
    The native request below is non-SSE/non-streaming internally. The complete
    message is delivered to on_delta once the native response finishes.
    Hidden reasoning is never exposed to the UI.
    """

    async def _fallback() -> str:
        text = await _call_model_text_once(
            alias,
            system_prompt,
            user_prompt,
            max_tokens=
                max_tokens,
            temperature=
                temperature,
            reasoning_effort=
                reasoning_effort,
        )

        text = text or ""

        if text:
            on_delta(text)

        return text

    # ---------------------------------------------------------------------- #
    # LOCAL / LM STUDIO
    # ---------------------------------------------------------------------- #
    if model_registry.uses_local_backend():
        personality = model_personality(
            alias
        )

        effective_system_prompt = str(
            system_prompt or ""
        )

        if personality:
            effective_system_prompt += (
                "\n\nIdentity/persona:\n"
                + personality
            )

        model = (
            model_registry
            .model_id_for(alias)
        )

        base_url = (
            model_registry
            .lm_studio_base_url()
        )

        if base_url.endswith("/v1"):
            native_base_url = (
                base_url[:-3].rstrip("/")
            )
        else:
            native_base_url = (
                base_url.rstrip("/")
            )

        url = (
            f"{native_base_url}"
            f"{LOCAL_NATIVE_CHAT_PATH}"
        )

        api_key = (
            model_registry
            .lm_studio_api_key()
        )

        effective_max_tokens = (
            _local_native_max_tokens(
                max_tokens
            )
        )

        LOGGER.info(
            "Calling native LM Studio API "
            "identity=%s model=%s url=%s "
            "max_tokens=%s requested_max_tokens=%s "
            "temperature=%.2f",
            alias,
            model,
            url,
            effective_max_tokens,
            max_tokens,
            temperature,
        )

        LOGGER.info(
            "LOCAL SYSTEM PROMPT [%s]:\n%s",
            alias,
            effective_system_prompt,
        )

        LOGGER.info(
            "LOCAL USER PROMPT [%s]:\n%s",
            alias,
            user_prompt,
        )

        payload: Dict[str, Any] = {
            "model":
                model,
            "system_prompt":
                effective_system_prompt,
            "input":
                str(
                    user_prompt or ""
                ),
            "reasoning":
                "off",
            "max_output_tokens":
                effective_max_tokens,
            "temperature":
                float(
                    temperature
                ),
            "store":
                False,
        }

        LOGGER.info(
            "LOCAL NATIVE REQUEST [%s]: %s",
            alias,
            json.dumps(
                payload,
                ensure_ascii=False,
            ),
        )

        def do_request() -> Dict[str, Any]:
            request = urllib.request.Request(
                url=url,
                data=json.dumps(
                    payload
                ).encode("utf-8"),
                headers={
                    "Content-Type":
                        "application/json",
                    "Authorization":
                        f"Bearer {api_key}",
                },
                method="POST",
            )

            with urllib.request.urlopen(
                request,
                timeout=300,
            ) as response:
                raw = response.read().decode(
                    "utf-8",
                    errors="replace",
                )

            return json.loads(raw)

        try:
            data = await asyncio.to_thread(
                do_request
            )

            LOGGER.info(
                "LOCAL NATIVE RAW RESPONSE [%s]:\n%s",
                alias,
                json.dumps(
                    data,
                    ensure_ascii=False,
                    indent=2,
                ),
            )

            stats = (
                data.get(
                    "stats"
                )
                or {}
            )

            _usage_from_native_stats(
                stats,
                alias,
            )

            LOGGER.info(
                "LOCAL NATIVE STATS [%s] "
                "input_tokens=%s "
                "total_output_tokens=%s "
                "reasoning_output_tokens=%s "
                "tokens_per_second=%s "
                "ttft=%s",
                alias,
                stats.get(
                    "input_tokens"
                ),
                stats.get(
                    "total_output_tokens"
                ),
                stats.get(
                    "reasoning_output_tokens"
                ),
                stats.get(
                    "tokens_per_second"
                ),
                stats.get(
                    "time_to_first_token_seconds"
                ),
            )

            output_items = (
                data.get(
                    "output"
                )
                or []
            )

            text_parts: List[str] = []

            for item in output_items:
                if not isinstance(
                    item,
                    dict,
                ):
                    continue

                if item.get(
                    "type"
                ) != "message":
                    continue

                content = item.get(
                    "content"
                )

                if isinstance(
                    content,
                    str,
                ):
                    text_parts.append(
                        content
                    )

                elif isinstance(
                    content,
                    list,
                ):
                    for part in content:
                        if not isinstance(
                            part,
                            dict,
                        ):
                            continue

                        text = part.get(
                            "text"
                        )

                        if isinstance(
                            text,
                            str,
                        ):
                            text_parts.append(
                                text
                            )

            full = "".join(
                text_parts
            ).strip()

            LOGGER.info(
                "LOCAL NATIVE FINAL [%s] len=%s:\n%s",
                alias,
                len(full),
                full,
            )

            if full:
                on_delta(full)

            if not full:
                LOGGER.warning(
                    "LM Studio returned empty content "
                    "identity=%s model=%s "
                    "reasoning_output_tokens=%s",
                    alias,
                    model,
                    stats.get(
                        "reasoning_output_tokens"
                    ),
                )

            return full

        except urllib.error.HTTPError as exc:
            body = exc.read().decode(
                "utf-8",
                errors="replace",
            )

            LOGGER.error(
                "LM Studio native API HTTP %s "
                "identity=%s: %s",
                exc.code,
                alias,
                body,
            )

            raise RuntimeError(
                f"LM Studio native API HTTP "
                f"{exc.code}: {body}"
            ) from exc

        except Exception:
            LOGGER.exception(
                "LM Studio native API failed "
                "identity=%s model=%s",
                alias,
                model,
            )

            return await _fallback()

    # ---------------------------------------------------------------------- #
    # DEFAULT / OPENROUTER
    # ---------------------------------------------------------------------- #
    model = (
        model_registry
        .DEFAULT_AGENT_MODELS
        .get(alias)
    )

    if not (
        _use_openrouter_for_llms()
        and model is not None
    ):
        return await _fallback()

    model = (
        model_registry
        .OPENROUTER_AGENT_MODELS
        .get(
            alias,
            model,
        )
    )

    LOGGER.info(
        "Streaming model alias=%s "
        "preset=default "
        "provider=openrouter "
        "model=%s max_tokens=%s",
        alias,
        model,
        max_tokens,
    )

    client = AsyncOpenAI(
        api_key=(
            _get_openrouter_key()
        ),
        base_url=(
            OPENROUTER_BASE_URL
        ),
        default_headers={
            "HTTP-Referer":
                OPENROUTER_REFERER,
            "X-Title":
                OPENROUTER_TITLE,
        },
    )

    create_kwargs: Dict[
        str,
        Any,
    ] = {
        "model":
            model,
        "messages": [
            {
                "role":
                    "system",
                "content":
                    system_prompt,
            },
            {
                "role":
                    "user",
                "content":
                    user_prompt,
            },
        ],
        "temperature":
            temperature,
        "max_tokens":
            max_tokens,
        "stream":
            True,
        "stream_options": {
            "include_usage":
                True,
        },
    }

    extra_body: Dict[
        str,
        Any,
    ] = {
        "usage": {
            "include":
                True,
        },
    }

    effective = (
        reasoning_effort
        or model_registry.REASONING_PIN.get(
            alias
        )
    )

    if effective:
        extra_body[
            "reasoning"
        ] = {
            "effort":
                effective,
        }

    pin = (
        model_registry
        .PROVIDER_PIN
        .get(alias)
    )

    if pin:
        extra_body[
            "provider"
        ] = {
            "order": [
                pin
            ],
            "allow_fallbacks":
                True,
        }

    create_kwargs[
        "extra_body"
    ] = extra_body

    full = ""

    try:
        stream = await client.chat.completions.create(
            **create_kwargs
        )

        stop_reason = None

        async for chunk in stream:
            try:
                delta = (
                    chunk
                    .choices[0]
                    .delta
                    .content
                    or ""
                )

            except (
                IndexError,
                AttributeError,
                TypeError,
            ):
                delta = ""

            try:
                stop_reason = (
                    chunk
                    .choices[0]
                    .finish_reason
                    or stop_reason
                )

            except (
                IndexError,
                AttributeError,
                TypeError,
            ):
                pass

            if delta:
                full += delta
                on_delta(delta)

            if (
                getattr(
                    chunk,
                    "usage",
                    None,
                )
                is not None
            ):
                _usage_from(
                    chunk.usage,
                    alias,
                )

        if stop_reason == "length":
            LOGGER.warning(
                "TRUNCATED alias=%s "
                "model=%s max_tokens=%s",
                alias,
                model,
                max_tokens,
            )

    except Exception:
        LOGGER.exception(
            "OpenRouter streaming failed "
            "alias=%s; falling back "
            "to non-streaming",
            alias,
        )

        if not full.strip():
            return await _fallback()

    return full


# ========================================================================== #
# Structured JSON calls
# ========================================================================== #

async def call_model_json(
    alias: str,
    system_prompt: str,
    user_prompt: str,
    *,
    cached_prefix_text: Optional[str] = None,
    max_tokens: int = 220,
    temperature: float = 0.2,
    json_schema: Optional[
        Dict[str, Any]
    ] = None,
    reasoning_effort: Optional[str] = None,
    gemini_thinking_budget: Optional[int] = None,
) -> dict:
    strict_suffix = (
        "\nReturn exactly ONE valid JSON object. "
        "Do not include markdown, code fences, "
        "commentary, or any text before or after "
        "the JSON."
        "\nThe root must be a single JSON object."
        "\nDo not return multiple JSON objects."
        "\nDo not repeat the input state."
        "\nDo not include fields outside the requested schema."
        "\nDo not explain your reasoning."
        "\nDo not apologize."
        "\nDo not preface the answer."
        "\nDo not add notes after the JSON."
        "\nDo not leave out required keys."
        "\nUse simple JSON strings, arrays, "
        "numbers, and booleans only."
        "\nIf a field is uncertain, fill it with "
        "your best legal value instead of omitting it."
        "\nValid JSON is more important than style."
    )

    raw_attempts: List[str] = []

    # Keep the repair feedback tiny.
    # Never insert the entire previous output into the next request.
    repair_feedback = ""

    effective_temperature = (
        0.0
        if alias == "Pro"
        else temperature
    )

    if alias in {
        "o3",
        "Kimi",
        "GLM",
    }:
        effective_temperature = min(
            effective_temperature,
            0.15,
        )

    if alias == "Pro":
        effective_max_tokens = max_tokens

    elif alias == "o3":
        effective_max_tokens = 2400

    elif alias == "GLM":
        effective_max_tokens = 3600

    elif alias == "Kimi":
        effective_max_tokens = 900

    else:
        effective_max_tokens = max_tokens

    # Local native API gets a much smaller ceiling because the request already
    # contains a potentially large game observation.
    if model_registry.uses_local_backend():
        effective_max_tokens = (
            _local_native_max_tokens(
                effective_max_tokens
            )
        )

    effective_reasoning_effort = (
        reasoning_effort
    )

    # Do not force OpenRouter reasoning settings onto the local native API.
    if (
        not model_registry.uses_local_backend()
        and not effective_reasoning_effort
    ):
        if alias in {
            "o3",
            "Kimi",
            "GLM",
        }:
            effective_reasoning_effort = (
                "low"
            )

    # Three attempts are enough once the request itself is not growing on
    # every retry.
    max_attempts = 3

    for attempt in range(
        max_attempts
    ):
        LOGGER.info(
            "JSON call attempt "
            "alias=%s attempt=%s/%s "
            "preset=%s max_tokens=%s",
            alias,
            attempt + 1,
            max_attempts,
            model_registry.get_preset(),
            effective_max_tokens,
        )

        token_limit_notice = (
            f"\n\nOutput hard cap: "
            f"{effective_max_tokens} tokens. "
            "Keep the JSON compact and complete."
        )

        attempt_user = (
            user_prompt
            + token_limit_notice
        )

        if attempt > 0:
            attempt_user += (
                "\n\nYour previous response did not "
                "validate. Return exactly one JSON "
                "object matching the requested schema. "
                "Do not repeat any extra object or "
                "input state."
            )

        raw = await _call_model_text_once(
            alias,
            system_prompt
            + strict_suffix,
            attempt_user
            + repair_feedback,
            cached_prefix_text=
                cached_prefix_text,
            max_tokens=
                effective_max_tokens,
            temperature=
                effective_temperature,
            json_schema=
                json_schema,
            reasoning_effort=
                effective_reasoning_effort,
            gemini_thinking_budget=
                gemini_thinking_budget,
        )

        raw_attempts.append(
            raw
        )

        parsed = (
            _extract_json_object(
                raw,
                schema=json_schema,
            )
        )

        if (
            parsed
            and _validate_json_schema(
                parsed,
                json_schema,
            )
        ):
            LOGGER.info(
                "JSON call succeeded "
                "alias=%s attempt=%s/%s",
                alias,
                attempt + 1,
                max_attempts,
            )

            return parsed

        LOGGER.warning(
            "JSON call parse/schema failed "
            "alias=%s attempt=%s/%s "
            "raw=%s",
            alias,
            attempt + 1,
            max_attempts,
            (
                raw or ""
            )[:300].replace(
                "\n",
                "\\n",
            ),
        )

        repair_feedback = (
            "\n\nThe previous response did not "
            "match the schema. Return ONLY one "
            "valid JSON object now."
        )

    LOGGER.warning(
        "JSON call exhausted retries "
        "alias=%s; invoking fallback "
        "repair identity",
        alias,
    )

    repaired = (
        await _repair_json_with_fallback_model(
            system_prompt
            + strict_suffix,
            user_prompt,
            (
                raw_attempts[-1]
                if raw_attempts
                else ""
            ),
            max_tokens=min(
                effective_max_tokens,
                900,
            ),
            json_schema=
                json_schema,
        )
    )

    if repaired:
        LOGGER.warning(
            "%s JSON repaired by "
            "fallback identity",
            alias,
        )

        return repaired

    raise RuntimeError(
        f"{alias} failed to return valid "
        f"JSON after {max_attempts} retries: "
        + (
            raw_attempts[-1][:400]
            if raw_attempts
            else "empty response"
        )
    )


# ========================================================================== #
# Automated Avalon runner
# ========================================================================== #

async def run_avalon_game(
    seat_models: List[str],
    seed: int,
    *,
    on_public_message:
        Callable[
            [str, str],
            Any,
        ],
    on_private_thought:
        Callable[
            [str, str],
            Any,
        ],
    on_system_message:
        Callable[
            [str],
            Any,
        ],
    on_status:
        Callable[
            [
                Dict[str, str],
                Dict[str, float],
                str,
            ],
            Any,
        ],
) -> Dict[str, Any]:
    game = AvalonGame(
        seat_models=seat_models,
        seed=seed,
    )

    status_since = {
        player.name: 0.0
        for player
        in game.state.players
    }

    statuses = {
        player.name: "idle"
        for player
        in game.state.players
    }

    game_context: Dict[
        str,
        Any,
    ] = {
        "leader_name": "",
        "current_team": [],
        "last_votes": {},
        "players": [
            {
                "player_id":
                    public_player_id(
                        player.name
                    ),
                "seat_index":
                    player.player_id,
                "name":
                    player.name,
                "full_id":
                    model_full_name(
                        player.model_alias
                    ),
                "model_family":
                    model_family(
                        player.model_alias
                    ),
                "role":
                    player.role,
                "alignment":
                    player.alignment,
            }
            for player
            in game.state.players
        ],
        "discussion_end_time":
            0.0,
    }

    async def set_status(
        player_id: Optional[int],
        status: str,
        phase: str,
    ) -> None:
        now = time.time()

        game.state.current_phase = phase

        for player in game.state.players:
            statuses[player.name] = (
                "idle"
            )

        if player_id is not None:
            name = game.player(
                player_id
            ).name

            statuses[name] = status
            status_since[name] = now

        game_context[
            "leader_name"
        ] = game.player(
            game.state.leader_index
        ).name

        await on_status(
            dict(statuses),
            dict(status_since),
            phase,
            leader_name=
                game_context[
                    "leader_name"
                ],
            current_team=list(
                game_context[
                    "current_team"
                ]
            ),
            last_votes=dict(
                game_context[
                    "last_votes"
                ]
            ),
            players=list(
                game_context[
                    "players"
                ]
            ),
            discussion_end_time=
                game_context[
                    "discussion_end_time"
                ],
            public_state=
                public_summary(game),
        )

    async def emit_private_thought(
        player_id: int,
        note: str,
    ) -> None:
        cleaned = (
            _clean_private_note(
                note
            )
        )

        if not cleaned:
            return

        game.state.internal_log.append({
            "phase":
                game.state.current_phase,
            "player_id":
                player_id,
            "player_name":
                game.player(
                    player_id
                ).name,
            "private_strategy_note":
                cleaned,
        })

        await set_status(
            player_id,
            "thought",
            game.state.current_phase,
        )

        await on_private_thought(
            game.player(
                player_id
            ).name,
            cleaned,
        )

    async def speak_all(
        post_proposal: bool,
        proposed_team: Optional[
            List[int]
        ] = None,
    ) -> None:
        phase = (
            PHASE_DISCUSSION_POST
            if post_proposal
            else PHASE_DISCUSSION_PRE
        )

        end_time = (
            time.time()
            + 180.0
        )

        game_context[
            "discussion_end_time"
        ] = end_time

        pool: List[int] = []

        prefetch_task: Optional[
            asyncio.Task
        ] = None

        prefetch_pid: Optional[
            int
        ] = None

        while (
            time.time()
            < end_time
        ):
            if not pool:
                pool = list(
                    range(
                        len(
                            game.state.players
                        )
                    )
                )

                random.shuffle(
                    pool
                )

                if (
                    prefetch_task
                    and not prefetch_task.done()
                ):
                    prefetch_task.cancel()

                prefetch_task = None
                prefetch_pid = None

            pid = pool.pop()

            await set_status(
                pid,
                "thinking",
                phase,
            )

            if (
                prefetch_pid == pid
                and prefetch_task
                is not None
            ):
                try:
                    action = await prefetch_task

                except Exception:
                    action = (
                        await get_discussion_action(
                            game,
                            pid,
                            post_proposal=
                                post_proposal,
                            proposed_team=
                                proposed_team,
                        )
                    )

            else:
                if (
                    prefetch_task
                    and not prefetch_task.done()
                ):
                    prefetch_task.cancel()

                action = (
                    await get_discussion_action(
                        game,
                        pid,
                        post_proposal=
                            post_proposal,
                        proposed_team=
                            proposed_team,
                    )
                )

            prefetch_task = None
            prefetch_pid = None

            message = (
                game.append_public_message(
                    pid,
                    action[
                        "public_message"
                    ],
                    "discussion",
                )
            )

            if (
                pool
                and time.time()
                < end_time - 5
            ):
                prefetch_pid = (
                    pool[-1]
                )

                prefetch_task = (
                    asyncio.create_task(
                        get_discussion_action(
                            game,
                            pool[-1],
                            post_proposal=
                                post_proposal,
                            proposed_team=
                                proposed_team,
                        )
                    )
                )

            await set_status(
                pid,
                "talking",
                phase,
            )

            await on_public_message(
                game.player(pid).name,
                message.content,
            )

        if (
            prefetch_task
            and not prefetch_task.done()
        ):
            prefetch_task.cancel()

    while not game.state.game_over:
        await on_system_message(
            f"Mission "
            f"{game.state.mission_number}, "
            f"proposal "
            f"{game.state.proposal_number_for_mission}. "
            "Leader: "
            f"{game.player(game.state.leader_index).name}. "
            f"Team size: "
            f"{game.legal_team_size()}. "
            f"Fails needed: "
            f"{game.fail_threshold()}."
        )

        game_context[
            "current_team"
        ] = []

        game_context[
            "last_votes"
        ] = {}

        await speak_all(
            post_proposal=False
        )

        leader_id = (
            game.state.leader_index
        )

        await set_status(
            leader_id,
            "proposing",
            PHASE_PROPOSAL,
        )

        proposal = await get_proposal_action(
            game,
            leader_id,
        )

        if (
            game.state.mission_number
            >= 3
            or game.state
            .proposal_number_for_mission
            >= 3
        ):
            await emit_private_thought(
                leader_id,
                proposal.get(
                    "private_strategy_note",
                    "",
                ),
            )

        team = proposal[
            "team"
        ]

        game_context[
            "current_team"
        ] = [
            game.player(
                pid
            ).name
            for pid
            in team
        ]

        await on_system_message(
            f"{game.player(leader_id).name} "
            "proposes team: "
            + ", ".join(
                game.player(pid).name
                for pid
                in team
            )
            + "."
        )

        team_votes: Dict[
            int,
            str
        ] = {}

        game_context[
            "discussion_end_time"
        ] = 0.0

        prefetch_task = None
        prefetch_pid = None

        player_count = len(
            game.state.players
        )

        vote_order = [
            (
                leader_id + index
            )
            % player_count
            for index
            in range(
                player_count
            )
        ]

        for idx, pid in enumerate(
            vote_order
        ):
            await set_status(
                pid,
                "thinking",
                PHASE_TEAM_VOTE,
            )

            if (
                prefetch_task is not None
                and prefetch_pid == pid
            ):
                try:
                    result = await prefetch_task

                except Exception:
                    result = (
                        await get_vote_with_statement(
                            game,
                            pid,
                            team,
                            team_votes,
                        )
                    )

            else:
                if (
                    prefetch_task
                    and not prefetch_task.done()
                ):
                    prefetch_task.cancel()

                result = (
                    await get_vote_with_statement(
                        game,
                        pid,
                        team,
                        team_votes,
                    )
                )

            prefetch_task = None
            prefetch_pid = None

            spoken = result[
                "spoken"
            ]

            vote = result[
                "vote"
            ]

            if (
                pid == leader_id
                or game.state.mission_number
                >= 4
                or game.state
                .proposal_number_for_mission
                >= 4
            ):
                await emit_private_thought(
                    pid,
                    result.get(
                        "private_strategy_note",
                        "",
                    ),
                )

            message = (
                game.append_public_message(
                    pid,
                    spoken,
                    "vote_statement",
                )
            )

            if (
                idx + 1
                < len(
                    vote_order
                )
            ):
                next_pid = (
                    vote_order[
                        idx + 1
                    ]
                )

                prefetch_pid = (
                    next_pid
                )

                prefetch_task = (
                    asyncio.create_task(
                        get_vote_with_statement(
                            game,
                            next_pid,
                            team,
                            dict(
                                team_votes
                            ),
                        )
                    )
                )

            await set_status(
                pid,
                "talking",
                PHASE_TEAM_VOTE,
            )

            await on_public_message(
                game.player(
                    pid
                ).name,
                message.content,
            )

            await set_status(
                pid,
                "voting",
                PHASE_TEAM_VOTE,
            )

            team_votes[pid] = vote

            game_context[
                "last_votes"
            ] = {
                game.player(
                    player_id
                ).name:
                    current_vote
                for (
                    player_id,
                    current_vote,
                )
                in team_votes.items()
            }

        approvals = sum(
            1
            for vote
            in team_votes.values()
            if vote
            == TEAM_APPROVE
        )

        approved = (
            approvals
            >= (
                player_count // 2
                + 1
            )
        )

        game.record_proposal(
            team,
            team_votes,
            approved,
        )

        await on_system_message(
            "Team vote: "
            + ", ".join(
                (
                    f"{game.player(pid).name}"
                    f"={team_votes[pid]}"
                )
                for pid
                in range(
                    player_count
                )
            )
            + (
                ". Proposal approved."
                if approved
                else ". Proposal rejected."
            )
        )

        game.rotate_leader()

        if not approved:
            (
                game.state
                .consecutive_rejections
            ) += 1

            if (
                game.state
                .consecutive_rejections
                >= MAX_REJECTIONS
            ):
                game.state.game_over = True
                game.state.winner = (
                    EVIL_WIN
                )

                await on_system_message(
                    "Five proposals were "
                    "rejected in a row. "
                    "Evil wins immediately."
                )

                break

            (
                game.state
                .proposal_number_for_mission
            ) += 1

            continue

        game.state.consecutive_rejections = 0

        mission_cards: Dict[
            int,
            str
        ] = {}

        for pid in team:
            await set_status(
                pid,
                "thinking",
                PHASE_MISSION_VOTE,
            )

            mission_vote = (
                await get_mission_vote_action(
                    game,
                    pid,
                    team,
                )
            )

            if (
                game.state.mission_number
                >= 4
                or game.player(pid).alignment
                == ALIGNMENT_EVIL
            ):
                await emit_private_thought(
                    pid,
                    mission_vote.get(
                        "private_strategy_note",
                        "",
                    ),
                )

            mission_cards[
                pid
            ] = mission_vote[
                "vote"
            ]

            if mission_vote.get(
                "statement"
            ):
                message = (
                    game.append_public_message(
                        pid,
                        mission_vote[
                            "statement"
                        ],
                        "mission_statement",
                    )
                )

                await set_status(
                    pid,
                    "talking",
                    PHASE_MISSION_VOTE,
                )

                await on_public_message(
                    game.player(
                        pid
                    ).name,
                    message.content,
                )

        record = (
            game.record_mission(
                leader_id,
                team,
                team_votes,
                mission_cards,
            )
        )

        await on_system_message(
            f"Mission "
            f"{record.mission_number} result: "
            f"{'SUCCESS' if record.mission_succeeded else 'FAIL'} "
            f"with {record.fail_count} fail card(s)."
        )

        if (
            game.state.failed_missions
            >= 3
        ):
            game.state.game_over = True
            game.state.winner = (
                EVIL_WIN
            )

            await on_system_message(
                "Evil has failed three "
                "missions and wins "
                "the game."
            )

            break

        if (
            game.state.successful_missions
            >= 3
        ):
            assassin_id = next(
                player.player_id
                for player
                in game.state.players
                if player.role
                == ROLE_ASSASSIN
            )

            await set_status(
                assassin_id,
                "assassinating",
                PHASE_ASSASSINATION,
            )

            guess = (
                await get_assassination_action(
                    game,
                    assassin_id,
                )
            )

            await emit_private_thought(
                assassin_id,
                guess.get(
                    "private_strategy_note",
                    "",
                ),
            )

            target = int(
                guess[
                    "target_player_id"
                ]
            )

            game.state.assassin_guess = (
                target
            )

            await on_system_message(
                "The Assassin targets "
                f"{game.player(target).name}."
            )

            if (
                target
                == game.state.merlin_id
            ):
                game.state.game_over = True
                game.state.winner = (
                    EVIL_WIN
                )

                await on_system_message(
                    "The Assassin found "
                    "Merlin. Evil steals "
                    "the win."
                )

            else:
                game.state.game_over = True
                game.state.winner = (
                    GOOD_WIN
                )

                await on_system_message(
                    "The Assassin missed "
                    "Merlin. Good wins."
                )

            break

        game.state.mission_number += 1

        (
            game.state
            .proposal_number_for_mission
        ) = 1

    game.state.current_phase = (
        PHASE_GAME_OVER
    )

    await set_status(
        None,
        "idle",
        PHASE_GAME_OVER,
    )

    role_line = ", ".join(
        (
            f"{player.name}="
            f"{player.role}"
        )
        for player
        in game.state.players
    )

    await on_system_message(
        "Final roles: "
        f"{role_line}."
    )

    await on_system_message(
        "Post-game roast fest: everyone "
        "gets one last turn to reflect on "
        "the game and call out the wildest "
        "mistakes."
    )

    for pid in range(
        len(
            game.state.players
        )
    ):
        await set_status(
            pid,
            "talking",
            PHASE_POSTGAME,
        )

        reflection = (
            await get_postgame_reflection_action(
                game,
                pid,
            )
        )

        message = (
            game.append_public_message(
                pid,
                reflection[
                    "public_message"
                ],
                "postgame_reflection",
            )
        )

        await on_public_message(
            game.player(pid).name,
            message.content,
        )

    return public_summary(
        game
    )