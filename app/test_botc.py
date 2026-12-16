from __future__ import annotations

import asyncio
import json

from app.botc import (
    ALIGNMENT_EVIL,
    ALIGNMENT_GOOD,
    CHARACTERS,
    DISTRIBUTION,
    EVIL_TEAMS,
    PHASE_NIGHT,
    TEAM_DEMON,
    TEAM_MINION,
    TEAM_OUTSIDER,
    TEAM_TOWNSFOLK,
    BotcGame,
    ScriptedDayAgent,
    ScriptedNightAgent,
    TownSquare,
    open_day,
    public_summary,
    resolve_execution,
    run_botc_game,
    run_day,
    run_first_night,
    run_nominations,
    run_other_night,
    run_whisper_round,
    tally_nomination,
    team_of,
)


def _seat_of(game, character):
    return next(p.player_id for p in game.state.players if p.character == character)


def _info_for(game, recipient, kind):
    return [e for e in game.state.night_info_log if e["recipient"] == recipient and e["kind"] == kind]


SEATS_10 = ["o3", "GPT-5.4", "Flash", "Pro", "Haiku", "Sonnet", "Opus", "Grok", "Kimi", "DeepSeek"]

# A pinned Baron board for 10 players: 5 TF / 2 OUT (incl. Drunk) / 2 MIN (incl. Baron) / 1 DEM.
BARON_DRUNK_BOARD = [
    "washerwoman", "empath", "chef", "monk", "soldier",   # 5 townsfolk
    "saint", "drunk",                                       # 2 outsiders
    "baron", "poisoner",                                    # 2 minions
    "imp",                                                  # demon
]


def _counts(game):
    counts = {TEAM_TOWNSFOLK: 0, TEAM_OUTSIDER: 0, TEAM_MINION: 0, TEAM_DEMON: 0}
    for p in game.state.players:
        counts[p.team] += 1
    return counts


def test_default_distribution_10() -> None:
    game = BotcGame(SEATS_10)
    assert game.state.current_phase == PHASE_NIGHT
    assert game.state.night_number == 1
    counts = _counts(game)
    # 10 players with no Baron rolled -> base 7/0/2/1; with a Baron -> 5/2/2/1.
    assert counts[TEAM_DEMON] == 1
    assert counts[TEAM_MINION] == 2
    has_baron = any(p.character == "baron" for p in game.state.players)
    if has_baron:
        assert counts[TEAM_TOWNSFOLK] == 5 and counts[TEAM_OUTSIDER] == 2
    else:
        assert counts[TEAM_TOWNSFOLK] == 7 and counts[TEAM_OUTSIDER] == 0


def test_every_player_count_setup_is_legal() -> None:
    for n in DISTRIBUTION:
        seats = [f"P{i}" for i in range(n)]
        for _ in range(8):  # exercise Baron / Drunk branches across seeds
            game = BotcGame(seats)
            counts = _counts(game)
            assert sum(counts.values()) == n
            assert counts[TEAM_DEMON] == 1
            # in-play characters are unique
            chars = game.characters_in_play()
            assert len(set(chars)) == len(chars)


def test_baron_modifies_outsider_count() -> None:
    game = BotcGame(SEATS_10, force_characters=BARON_DRUNK_BOARD)
    counts = _counts(game)
    assert counts == {TEAM_TOWNSFOLK: 5, TEAM_OUTSIDER: 2, TEAM_MINION: 2, TEAM_DEMON: 1}


def test_drunk_believes_a_townsfolk_and_hides_truth() -> None:
    game = BotcGame(SEATS_10, force_characters=BARON_DRUNK_BOARD)
    drunk = next(p for p in game.state.players if p.character == "drunk")
    # The Drunk is truly an Outsider...
    assert drunk.team == TEAM_OUTSIDER
    assert drunk.alignment == ALIGNMENT_GOOD
    # ...but believes it is some Townsfolk that is NOT actually in play.
    assert team_of(drunk.believed_character) == TEAM_TOWNSFOLK
    assert drunk.believed_character not in game.characters_in_play()
    # Its own observation never reveals the truth: it sees a good Townsfolk.
    obs = game.build_observation(drunk.player_id)
    assert obs["self_character"] == drunk.believed_character
    assert obs["self_character"] != "drunk"
    assert obs["self_team"] == TEAM_TOWNSFOLK
    assert obs["self_alignment"] == ALIGNMENT_GOOD
    assert "known_evil" not in obs  # the Drunk is not evil
    # The Grimoire still records the truth.
    assert game.state.grimoire.drunk_seat == drunk.player_id


def test_evil_team_knows_each_other_and_demon_gets_bluffs() -> None:
    game = BotcGame(SEATS_10, force_characters=BARON_DRUNK_BOARD)
    demon = next(p for p in game.state.players if p.team == TEAM_DEMON)
    minion = next(p for p in game.state.players if p.team == TEAM_MINION)

    demon_obs = game.build_observation(demon.player_id)
    minion_obs = game.build_observation(minion.player_id)

    # Each evil player sees the other two evil seats.
    assert len(demon_obs["known_evil"]) == 2
    assert len(minion_obs["known_evil"]) == 2
    # The Demon knows who its Minions are, not which Minion each one is.
    assert all("character" not in e for e in demon_obs["known_evil"] + minion_obs["known_evil"])
    assert demon_obs["demon_player_id"] == demon.player_id
    assert minion_obs["demon_player_id"] == demon.player_id

    # Only the demon receives bluffs: 3 good characters not in play.
    assert len(demon_obs["bluffs"]) == 3
    assert "bluffs" not in minion_obs
    in_play = set(game.characters_in_play())
    for bluff in demon_obs["bluffs"]:
        assert bluff not in in_play
        assert CHARACTERS[bluff].team in (TEAM_TOWNSFOLK, TEAM_OUTSIDER)


def test_fortune_teller_red_herring_is_a_good_player() -> None:
    board = [
        "fortuneteller", "washerwoman", "empath", "chef", "monk", "soldier", "mayor",  # 7 TF
        "poisoner", "spy",                                                              # 2 MIN
        "imp",                                                                          # demon
    ]
    game = BotcGame(SEATS_10, force_characters=board)
    rh = game.state.grimoire.red_herring_seat
    assert rh is not None
    assert game.player(rh).team in (TEAM_TOWNSFOLK, TEAM_OUTSIDER)


def test_first_night_order_is_correct() -> None:
    # Legal Baron board (5 TF / 2 OUT / 2 MIN / 1 DEM) that includes Butler.
    board = [
        "washerwoman", "librarian", "investigator", "chef", "empath",  # 5 townsfolk
        "butler", "saint",                                             # 2 outsiders
        "poisoner", "baron",                                          # 2 minions
        "imp",                                                        # demon
    ]
    game = BotcGame(SEATS_10, force_characters=board)
    steps = game.first_night_order()
    kinds = [k for k, _ in steps]
    # Meta steps come first.
    assert kinds[0] == "minion_info"
    assert kinds[1] == "demon_info"

    # Map remaining character steps back to their character ids, in order.
    char_seq = [game.player(seat).character for kind, seat in steps if kind == "character"]
    # Poisoner first, Butler last; info roles in between; Imp has no first-night action.
    assert char_seq[0] == "poisoner"
    assert char_seq[-1] == "butler"
    assert "imp" not in char_seq
    assert char_seq.index("poisoner") < char_seq.index("washerwoman")
    assert char_seq.index("chef") < char_seq.index("butler")


def test_other_night_order_monk_before_imp_before_empath() -> None:
    board = [
        "empath", "monk", "undertaker", "ravenkeeper", "soldier", "mayor", "virgin",
        "poisoner", "spy",
        "imp",
    ]
    game = BotcGame(SEATS_10, force_characters=board)
    seq = [game.player(seat).character for _kind, seat in game.other_night_order()]
    assert seq[0] == "poisoner"
    assert seq.index("monk") < seq.index("imp")
    assert seq.index("imp") < seq.index("empath")
    # First-night-only info roles do not wake on later nights.
    assert "undertaker" in seq  # each-night-except-first DOES wake


def test_win_good_when_demon_dead() -> None:
    game = BotcGame(SEATS_10, force_characters=BARON_DRUNK_BOARD)
    demon = next(p for p in game.state.players if p.team == TEAM_DEMON)
    demon.alive = False
    assert game.check_win() == ALIGNMENT_GOOD


def test_win_evil_when_two_alive() -> None:
    game = BotcGame(SEATS_10, force_characters=BARON_DRUNK_BOARD)
    # Kill everyone except the demon and one other -> 2 alive, demon still up.
    demon = next(p for p in game.state.players if p.team == TEAM_DEMON)
    survivors = {demon.player_id, next(p.player_id for p in game.state.players if p.player_id != demon.player_id)}
    for p in game.state.players:
        if p.player_id not in survivors:
            p.alive = False
    assert game.check_win() == ALIGNMENT_EVIL


def test_illegal_forced_setup_rejected() -> None:
    bad = ["imp", "poisoner", "spy"] + ["washerwoman"] * 7  # duplicates + wrong counts
    try:
        BotcGame(SEATS_10, force_characters=bad)
    except Exception as exc:
        assert "Illegal" in str(exc) or "Duplicate" in str(exc)
    else:
        raise AssertionError("expected an illegal-setup error")


# --------------------------------------------------------------------------
# Milestone 2 — serial night engine
# --------------------------------------------------------------------------
INFO_BOARD = [  # legal Baron board with all first-night info roles
    "washerwoman", "librarian", "investigator", "chef", "empath",  # 5 TF
    "butler", "saint",                                             # 2 OUT
    "poisoner", "baron",                                           # 2 MIN
    "imp",                                                         # demon
]


def test_minion_and_demon_info_first_night() -> None:
    game = BotcGame(SEATS_10, force_characters=INFO_BOARD)
    asyncio.run(run_first_night(game))
    demon = _seat_of(game, "imp")
    minion_seats = {p.player_id for p in game.state.players if p.team == TEAM_MINION}

    for ms in minion_seats:
        info = _info_for(game, ms, "minion_info")[0]["payload"]
        assert info["demon"] == demon
        assert set(info["fellow_minions"]) == minion_seats - {ms}

    demon_info = _info_for(game, demon, "demon_info")[0]["payload"]
    assert set(demon_info["minions"]) == minion_seats
    assert len(demon_info["bluffs"]) == 3


def test_washerwoman_info_is_truthful() -> None:
    game = BotcGame(SEATS_10, force_characters=INFO_BOARD)
    asyncio.run(run_first_night(game))
    ww = _seat_of(game, "washerwoman")
    payload = _info_for(game, ww, "washerwoman")[0]["payload"]
    shown_char, shown_players = payload["character"], payload["players"]
    # Exactly one of the two shown players really holds the named Townsfolk character.
    matches = [pid for pid in shown_players if game.player(pid).character == shown_char]
    assert len(matches) == 1
    assert CHARACTERS[shown_char].team == TEAM_TOWNSFOLK
    assert ww not in shown_players


def test_chef_and_empath_counts_match_grimoire() -> None:
    game = BotcGame(SEATS_10, force_characters=INFO_BOARD)
    asyncio.run(run_first_night(game))
    # Recompute Chef pairs independently from the true seating.
    players = game.state.players
    n = len(players)
    expected_pairs = sum(
        1 for i in range(n)
        if players[i].team in EVIL_TEAMS and players[(i + 1) % n].team in EVIL_TEAMS
    )
    chef = _seat_of(game, "chef")
    assert _info_for(game, chef, "chef")[0]["payload"]["count"] == expected_pairs

    empath = _seat_of(game, "empath")
    left, right = game.living_neighbors(empath)
    expected_emp = sum(1 for nb in (left, right) if nb is not None and players[nb].team in EVIL_TEAMS)
    assert _info_for(game, empath, "empath")[0]["payload"]["count"] == expected_emp


def test_fortune_teller_detects_demon_and_red_herring() -> None:
    board = [
        "fortuneteller", "washerwoman", "empath", "chef", "monk", "soldier", "mayor",
        "poisoner", "spy",
        "imp",
    ]
    demon_pick = {}

    def script(game, pid, request):
        if request["action"] == "fortune_teller":
            return {"targets": demon_pick["targets"]}
        return {"targets": request["legal_targets"][: request["n_targets"]]}

    # Case A: FT picks the demon -> yes.
    game = BotcGame(SEATS_10, force_characters=board)
    ft, imp = _seat_of(game, "fortuneteller"), _seat_of(game, "imp")
    good_non_rh = next(
        p.player_id for p in game.state.players
        if p.team not in EVIL_TEAMS and p.player_id not in (ft, game.state.grimoire.red_herring_seat)
    )
    demon_pick["targets"] = [imp, good_non_rh]
    asyncio.run(run_first_night(game, ScriptedNightAgent(script)))
    assert _info_for(game, ft, "fortune_teller")[0]["payload"]["demon_present"] is True

    # Case B: FT picks the red herring (a good player) -> still yes.
    game = BotcGame(SEATS_10, force_characters=board)
    ft = _seat_of(game, "fortuneteller")
    rh = game.state.grimoire.red_herring_seat
    other_good = next(
        p.player_id for p in game.state.players
        if p.team not in EVIL_TEAMS and p.player_id not in (ft, rh)
    )
    demon_pick["targets"] = [rh, other_good]
    asyncio.run(run_first_night(game, ScriptedNightAgent(script)))
    assert _info_for(game, ft, "fortune_teller")[0]["payload"]["demon_present"] is True


def _kill_board():
    # 10p Baron board: Monk, Soldier, Ravenkeeper present; Poisoner + Baron minions; Imp.
    return [
        "monk", "soldier", "ravenkeeper", "empath", "chef",  # 5 TF
        "saint", "recluse",                                  # 2 OUT
        "poisoner", "baron",                                 # 2 MIN
        "imp",                                               # demon
    ]


def _run_night2_with_targets(game, *, imp_target=None, monk_target=None, poison_target=None,
                             ravenkeeper_target=None):
    def script(game, pid, request):
        action = request["action"]
        if action == "kill" and imp_target is not None:
            return {"targets": [imp_target]}
        if action == "protect" and monk_target is not None:
            return {"targets": [monk_target]}
        if action == "poison":
            # Default the Poisoner to the Baron: harmless to every scenario here,
            # so an unspecified poison never randomly hits the role under test.
            return {"targets": [poison_target if poison_target is not None else _seat_of(game, "baron")]}
        if action == "ravenkeeper" and ravenkeeper_target is not None:
            return {"targets": [ravenkeeper_target]}
        return {"targets": request["legal_targets"][: request["n_targets"]]}

    game.state.day_number = 1
    game.state.night_number = 2
    asyncio.run(run_other_night(game, ScriptedNightAgent(script)))


def test_imp_kill_succeeds_on_unprotected_target() -> None:
    game = BotcGame(SEATS_10, force_characters=_kill_board())
    victim = _seat_of(game, "empath")
    _run_night2_with_targets(game, imp_target=victim,
                             monk_target=_seat_of(game, "soldier"))  # Monk guards someone else
    assert game.player(victim).alive is False
    assert any(d["player_id"] == victim and d["cause"] == "demon" for d in game.state.deaths_history)


def test_monk_protection_blocks_kill() -> None:
    game = BotcGame(SEATS_10, force_characters=_kill_board())
    victim = _seat_of(game, "empath")
    _run_night2_with_targets(game, imp_target=victim, monk_target=victim)
    assert game.player(victim).alive is True
    assert not game.state.deaths_history


def test_soldier_is_immune() -> None:
    game = BotcGame(SEATS_10, force_characters=_kill_board())
    soldier = _seat_of(game, "soldier")
    _run_night2_with_targets(game, imp_target=soldier, monk_target=_seat_of(game, "empath"))
    assert game.player(soldier).alive is True


def test_poisoned_monk_protection_fails() -> None:
    game = BotcGame(SEATS_10, force_characters=_kill_board())
    victim = _seat_of(game, "empath")
    monk = _seat_of(game, "monk")
    # Poisoner (acts first) poisons the Monk; Monk then "protects" the victim but it fails.
    _run_night2_with_targets(game, imp_target=victim, monk_target=victim, poison_target=monk)
    assert game.player(victim).alive is False


def test_poisoned_imp_does_not_kill() -> None:
    game = BotcGame(SEATS_10, force_characters=_kill_board())
    victim = _seat_of(game, "empath")
    imp = _seat_of(game, "imp")
    _run_night2_with_targets(game, imp_target=victim, monk_target=_seat_of(game, "soldier"),
                             poison_target=imp)
    assert game.player(victim).alive is True


def test_ravenkeeper_wakes_on_death_and_learns_truth() -> None:
    game = BotcGame(SEATS_10, force_characters=_kill_board())
    rk = _seat_of(game, "ravenkeeper")
    learn_target = _seat_of(game, "poisoner")
    _run_night2_with_targets(game, imp_target=rk, monk_target=_seat_of(game, "empath"),
                             ravenkeeper_target=learn_target)
    assert game.player(rk).alive is False
    info = _info_for(game, rk, "ravenkeeper")
    assert info and info[0]["payload"]["learned_character"] == "poisoner"


def test_undertaker_learns_executed_character() -> None:
    board = [
        "undertaker", "monk", "soldier", "empath", "chef",  # 5 TF
        "saint", "recluse",                                 # 2 OUT
        "poisoner", "baron",                                # 2 MIN
        "imp",
    ]
    game = BotcGame(SEATS_10, force_characters=board)
    # Simulate yesterday's execution of the Recluse on day 1.
    game.state.day_number = 1
    game.record_execution(_seat_of(game, "recluse"))
    game.state.day_number = 1
    game.state.night_number = 2

    # Point the Imp at the (immune) Soldier so it never kills the Undertaker
    # before it wakes; poison the Baron so the Undertaker's info stays intact.
    def script(g, pid, req):
        if req["action"] == "kill":
            return {"targets": [_seat_of(g, "soldier")]}
        if req["action"] == "poison":
            return {"targets": [_seat_of(g, "baron")]}
        return {"targets": req["legal_targets"][: req["n_targets"]]}

    asyncio.run(run_other_night(game, ScriptedNightAgent(script)))
    ut = _seat_of(game, "undertaker")
    payload = _info_for(game, ut, "undertaker")[0]["payload"]
    assert payload["executed_character"] == "recluse"


# --------------------------------------------------------------------------
# Milestone 3 — day engine (voting math, nominations, execution, whispers)
# --------------------------------------------------------------------------
VOTE_BOARD = [
    "washerwoman", "librarian", "investigator", "chef", "empath", "monk", "mayor",  # 7 TF
    "poisoner", "spy",                                                              # 2 MIN
    "imp",                                                                          # demon
]


def _all_alive_game(board=None):
    game = BotcGame(SEATS_10, force_characters=board or VOTE_BOARD)
    game.state.day_number = 1  # pretend we are mid-day-1
    game.reset_for_new_day()
    return game


def test_voting_order_starts_left_of_nominee() -> None:
    game = _all_alive_game()
    order = game.voting_order(3)
    assert order == [4, 5, 6, 7, 8, 9, 0, 1, 2, 3]  # clockwise from nominee's left, nominee last


def test_threshold_exactly_met_puts_on_block() -> None:
    game = _all_alive_game()  # 10 alive -> threshold 5
    yes = {0, 1, 2, 3, 4}
    raw = {i: (i in yes) for i in game.voting_order(7)}
    rec = tally_nomination(game, 7, raw)
    assert rec["yes"] == 5 and rec["threshold"] == 5 and rec["on_block"] is True
    assert game.state.on_the_block == 7


def test_below_threshold_not_on_block() -> None:
    game = _all_alive_game()
    raw = {i: (i in {0, 1, 2, 3}) for i in game.voting_order(7)}  # 4 < 5
    rec = tally_nomination(game, 7, raw)
    assert rec["on_block"] is False and game.state.on_the_block is None


def test_tie_clears_block_but_count_to_beat_persists() -> None:
    game = _all_alive_game()  # threshold 5
    raw1 = {i: (i in {0, 1, 2, 3, 4}) for i in game.voting_order(7)}
    tally_nomination(game, 7, raw1)            # 5 -> on block
    assert game.state.on_the_block == 7
    raw2 = {i: (i in {0, 1, 2, 3, 5}) for i in game.voting_order(8)}
    rec2 = tally_nomination(game, 8, raw2)     # 5 -> ties -> no one on block
    assert rec2["tie"] is True and game.state.on_the_block is None
    assert game.state.on_the_block_tally == 5
    raw3 = {i: (i in {0, 1, 2, 3, 5, 6}) for i in game.voting_order(9)}
    rec3 = tally_nomination(game, 9, raw3)     # 6 > 5 -> on block
    assert rec3["on_block"] is True and game.state.on_the_block == 9


def test_ghost_vote_is_single_use() -> None:
    game = _all_alive_game()
    ghost = 5
    game.player(ghost).alive = False
    game.player(ghost).is_ghost = True
    assert ghost in game.voting_order(0)                  # has a vote -> eligible
    raw = {i: (i == ghost) for i in game.voting_order(0)}
    tally_nomination(game, 0, raw)
    assert game.player(ghost).ghost_vote_available is False
    assert ghost not in game.voting_order(0)              # spent -> no longer eligible


def test_storyteller_recorded_vote_spends_ghost_votes() -> None:
    game = _all_alive_game()
    for ghost in (5, 6):
        game.player(ghost).alive = False
        game.player(ghost).is_ghost = True
    game.st_record_nomination(1, 0, voters=[2, 5], on_block=False)
    assert game.player(5).ghost_vote_available is False   # raised a hand: spent
    assert game.player(6).ghost_vote_available is True    # kept it down: still has it
    assert 5 not in game.voting_order(0) and 6 in game.voting_order(0)


def test_butler_vote_requires_master() -> None:
    board = [
        "washerwoman", "librarian", "investigator", "chef", "empath",  # 5 TF
        "butler", "saint",                                             # 2 OUT
        "poisoner", "baron",                                           # 2 MIN
        "imp",
    ]
    game = _all_alive_game(board=board)
    butler = _seat_of(game, "butler")
    master = next(i for i in game.living_ids() if i != butler)
    game.state.grimoire.reminder_tokens.append(
        __import__("app.botc", fromlist=["ReminderToken"]).ReminderToken(master, "Master", "butler")
    )
    # Butler votes yes but the master does not -> butler's yes is invalid.
    raw = {i: False for i in game.voting_order(0)}
    raw[butler] = True
    rec = tally_nomination(game, 0, raw)
    assert rec["yes"] == 0
    # Now master votes too -> butler's yes counts.
    game.reset_for_new_day()
    raw2 = {i: False for i in game.voting_order(0)}
    raw2[butler] = True
    raw2[master] = True
    rec2 = tally_nomination(game, 0, raw2)
    assert rec2["yes"] == 2


def test_virgin_executes_townsfolk_nominator() -> None:
    board = [
        "virgin", "washerwoman", "investigator", "chef", "empath", "monk", "mayor",
        "poisoner", "spy",
        "imp",
    ]
    game = _all_alive_game(board=board)
    virgin = _seat_of(game, "virgin")
    townsfolk_nominator = _seat_of(game, "chef")

    def script(g, pid, req):
        if req["kind"] == "nominate" and pid == townsfolk_nominator:
            return {"target": virgin, "statement": ""}
        if req["kind"] == "nominate":
            return {"target": None}
        return {"vote": False}

    # Run nominations only (seat-order pass reaches the Chef).
    asyncio.run(run_nominations(game, ScriptedDayAgent(script)))
    assert game.player(townsfolk_nominator).alive is False
    assert any(e["player_id"] == townsfolk_nominator for e in game.state.executions_history)


def test_virgin_does_not_trigger_on_evil_nominator() -> None:
    board = [
        "virgin", "washerwoman", "investigator", "chef", "empath", "monk", "mayor",
        "poisoner", "spy",
        "imp",
    ]
    game = _all_alive_game(board=board)
    virgin = _seat_of(game, "virgin")
    evil_nominator = _seat_of(game, "poisoner")

    def script(g, pid, req):
        if req["kind"] == "nominate" and pid == evil_nominator:
            return {"target": virgin}
        if req["kind"] == "nominate":
            return {"target": None}
        return {"vote": False}  # nobody votes -> virgin survives the vote too

    asyncio.run(run_nominations(game, ScriptedDayAgent(script)))
    assert game.player(evil_nominator).alive is True   # not executed
    assert game.player(virgin).used_oneshot.get("virgin") is True  # ability still consumed


def test_slayer_kills_demon_and_wins() -> None:
    board = [
        "slayer", "washerwoman", "investigator", "chef", "empath", "monk", "mayor",
        "poisoner", "spy",
        "imp",
    ]
    game = _all_alive_game(board=board)
    slayer, imp = _seat_of(game, "slayer"), _seat_of(game, "imp")

    def script(g, pid, req):
        if req["kind"] == "slayer" and pid == slayer:
            return {"target": imp}
        return {"target": None, "vote": False, "text": ""}

    asyncio.run(run_day(game, ScriptedDayAgent(script)))
    assert game.player(imp).alive is False
    assert game.state.winner == ALIGNMENT_GOOD


def test_poisoned_slayer_shot_does_nothing() -> None:
    board = [
        "slayer", "washerwoman", "investigator", "chef", "empath", "monk", "mayor",
        "poisoner", "spy",
        "imp",
    ]
    game = _all_alive_game(board=board)
    slayer, imp = _seat_of(game, "slayer"), _seat_of(game, "imp")
    game.player(slayer).poisoned = True

    def script(g, pid, req):
        if req["kind"] == "slayer" and pid == slayer:
            return {"target": imp}
        return {"target": None, "vote": False, "text": ""}

    asyncio.run(run_day(game, ScriptedDayAgent(script)))
    assert game.player(imp).alive is True
    assert game.state.winner is None


def test_execution_of_saint_loses_for_good() -> None:
    board = [
        "washerwoman", "librarian", "investigator", "chef", "empath",  # 5 TF
        "saint", "recluse",                                           # 2 OUT
        "poisoner", "baron",                                          # 2 MIN
        "imp",
    ]
    game = _all_alive_game(board=board)
    saint = _seat_of(game, "saint")
    game.state.on_the_block = saint
    game.state.on_the_block_tally = 5
    resolve_execution(game)
    assert game.player(saint).alive is False
    assert game.state.winner == ALIGNMENT_EVIL


def test_execution_of_demon_wins_for_good() -> None:
    game = _all_alive_game()
    imp = _seat_of(game, "imp")
    game.state.on_the_block = imp
    game.state.on_the_block_tally = 5
    resolve_execution(game)
    assert game.state.winner == ALIGNMENT_GOOD


def test_mayor_wins_at_three_with_no_execution() -> None:
    game = _all_alive_game()
    mayor = _seat_of(game, "mayor")
    imp = _seat_of(game, "imp")
    keep = {mayor, imp, _seat_of(game, "poisoner")}
    for p in game.state.players:
        if p.player_id not in keep:
            p.alive = False
    game.state.on_the_block = None
    resolve_execution(game)
    assert game.state.winner == ALIGNMENT_GOOD


def test_dawn_announces_night_death() -> None:
    game = BotcGame(SEATS_10, force_characters=VOTE_BOARD)
    victim = _seat_of(game, "chef")
    game.state.night_number = 1
    game.record_death(victim, cause="demon")
    open_day(game)
    assert game.player(victim).is_ghost is True
    assert any(e["kind"] == "dawn" and "dead" in e["text"] for e in game.state.public_log)


def test_whispers_reach_only_the_people_named() -> None:
    game = _all_alive_game()
    a, b, c, d = 0, 1, 2, 3

    def script(g, pid, req):
        assert req["kind"] == "whisper"
        return {"to": [b, c], "text": "meet me"} if pid == a else {"to": [], "text": ""}

    asyncio.run(run_whisper_round(game, ScriptedDayAgent(script)))
    assert len(game.state.whisper_log) == 1
    w = game.state.whisper_log[0]
    assert w["participants"] == [a, b, c] and w["speaker_id"] == a and w["text"] == "meet me"
    line = f"Whisper from {game.player(a).name} to {game.player(b).name} and {game.player(c).name}: meet me"
    for seat in (a, b, c):
        assert line in game.seat_log(seat)
        assert game.build_day_observation(seat)["my_whispers"]
    assert "meet me" not in game.seat_log(d)
    assert game.build_day_observation(d)["my_whispers"] == []


def test_whisper_needs_a_valid_recipient_and_words() -> None:
    game = _all_alive_game()
    replies = {0: {"to": [], "text": "to nobody"}, 1: {"to": [2], "text": "  "}, 2: {"to": [2], "text": "to myself"},
               3: {"to": [99, "x", None], "text": "bad seats"}, 4: {}}

    def script(g, pid, req):
        return replies.get(pid, {"to": [], "text": ""})

    asyncio.run(run_whisper_round(game, ScriptedDayAgent(script)))
    assert game.state.whisper_log == []


def test_whisper_goes_to_at_most_two_people() -> None:
    game = _all_alive_game()

    def script(g, pid, req):
        return {"to": [1, 1, 2, 3, 4], "text": "hi"} if pid == 0 else {"to": [], "text": ""}

    asyncio.run(run_whisper_round(game, ScriptedDayAgent(script)))
    assert game.state.whisper_log[0]["participants"] == [0, 1, 2]
    assert "hi" not in game.seat_log(3)


def test_dead_seats_whisper_and_can_be_whispered_to() -> None:
    game = _all_alive_game()
    game.player(1).alive = False
    asked = set()

    def script(g, pid, req):
        asked.add(pid)
        return {"to": [0], "text": "from beyond"} if pid == 1 else {"to": [1], "text": "hello ghost"} if pid == 2 else {}

    asyncio.run(run_whisper_round(game, ScriptedDayAgent(script)))
    assert asked == {p.player_id for p in game.state.players}
    assert "from beyond" in game.seat_log(0) and "hello ghost" in game.seat_log(1)


def test_a_round_is_one_group_by_default() -> None:
    game = _all_alive_game()
    waves = []

    async def on_wave(wave):
        waves.append(list(wave))

    asyncio.run(run_whisper_round(game, ScriptedDayAgent(lambda g, pid, req: {}), on_wave=on_wave))
    assert len(waves) == 1 and sorted(waves[0]) == [p.player_id for p in game.state.players]


def test_later_waves_see_earlier_whispers_and_a_wave_acts_at_once() -> None:
    from app import botc as engine

    game = _all_alive_game()
    n = len(game.state.players)
    seen, waves = {}, []

    class Agent(ScriptedDayAgent):
        async def act(self, g, pid, req):
            seen[pid] = g.seat_log(pid)    # what a real prompt would be built from
            await asyncio.sleep(0)         # like the network call: the rest of the wave starts now
            return {"to": [(pid + 1) % n], "text": f"note{pid}"}

    async def on_wave(wave):
        waves.append(list(wave))

    default = engine.WHISPER_WAVES
    engine.WHISPER_WAVES = 3
    try:
        asyncio.run(run_whisper_round(game, Agent(None), on_wave=on_wave))
    finally:
        engine.WHISPER_WAVES = default
    assert len(waves) == 3 and sorted(s for w in waves for s in w) == list(range(n))
    wave_of = {s: i for i, w in enumerate(waves) for s in w}
    for pid in range(n):
        sender = (pid - 1) % n
        assert (f"note{sender}" in seen[pid]) == (wave_of[sender] < wave_of[pid])


def test_whisper_round_stops_when_told() -> None:
    game = _all_alive_game()
    asked = []

    def script(g, pid, req):
        asked.append(pid)
        return {}

    waves_run = []

    async def on_wave(wave):
        waves_run.append(wave)

    asyncio.run(run_whisper_round(game, ScriptedDayAgent(script), on_wave=on_wave, should_stop=lambda: len(waves_run) == 1))
    assert len(waves_run) == 1 and sorted(asked) == sorted(waves_run[0])


def test_llm_whisper_turns_board_seats_into_engine_seats() -> None:
    from app import botc_agents

    game = _all_alive_game()
    captured = {}

    class Agent(botc_agents.LLMDayAgent):
        async def _json(self, alias, system, user, schema, *, max_tokens):
            captured.update(user=user, schema=schema)
            return {"to": [3, 4], "text": "  psst  "}

    r = asyncio.run(Agent().act(game, 0, {"kind": "whisper", "round": 2, "rounds": 6}))
    assert r == {"to": [2, 3], "text": "psst"}
    assert "round 2 of 6" in captured["user"] and captured["schema"]["required"] == ["to", "text"]
    assert "contributes no new information, just stay quiet" in captured["user"]


def test_llm_nomination_and_slayer_targets_are_board_seats() -> None:
    from app import botc_agents

    game = _all_alive_game()
    replies = iter([{"target": 3, "statement": "why not"}, {"target": -1, "statement": ""},
                    {"target": 8}, {"target": -1}])

    class Agent(botc_agents.LLMDayAgent):
        async def _json(self, alias, system, user, schema, *, max_tokens):
            return next(replies)

    a = Agent()
    nominate = {"kind": "nominate", "legal_targets": list(range(len(game.state.players)))}
    assert asyncio.run(a.act(game, 0, nominate))["target"] == 2      # board seat 3 -> engine seat 2
    assert asyncio.run(a.act(game, 0, nominate))["target"] is None   # -1 is a pass
    assert asyncio.run(a.act(game, 0, {"kind": "slayer"}))["target"] == 7
    assert asyncio.run(a.act(game, 0, {"kind": "slayer"}))["target"] is None


def _square(seats=4, rounds=2):
    import random

    return TownSquare(list(range(seats)), random.Random(7), rounds=rounds)


def _drain(square):
    out = []
    while (s := square.next_seat()) is not None:
        out.append(s)
        square.spoke = True
    return out


def test_town_square_gives_everyone_a_turn_each_round() -> None:
    order = _drain(_square())
    assert len(order) == 8 and sorted(order[:4]) == [0, 1, 2, 3] and sorted(order[4:]) == [0, 1, 2, 3]


def test_town_square_ends_after_a_round_of_silence() -> None:
    square = _square()
    assert [square.next_seat() is not None for _ in range(4)] == [True] * 4
    assert square.next_seat() is None and square.round_no == 1


def test_town_square_named_seat_replies_next() -> None:
    square = _square()
    first = square.next_seat()
    a, b = square.queue[-1], square.queue[-2]
    names = {a: "Red", b: "Blue"}
    square.heard(first, "Blue flagged it, and Red's story is odd. red herring aside.", names)
    assert square.next_seat() == b and square.next_seat() == a


def test_town_square_named_seat_that_already_went_gets_one_reply_a_round() -> None:
    square = _square()
    first, second = square.next_seat(), square.next_seat()
    names = {first: "Red", second: "Blue"}
    square.heard(second, "Red, explain that.", names)
    assert square.next_seat() == first
    square.heard(first, "Blue, I already did.", names)
    assert square.next_seat() == second
    square.heard(second, "Red, no you didn't.", names)
    assert square.queue and square.queue[0] != first     # Red's one reply this round is used


def test_town_square_ignores_own_name_and_the_dead() -> None:
    square = _square()
    first = square.next_seat()
    before = list(square.queue)
    square.heard(first, "I am Red and Ghost was good.", {first: "Red"})   # Ghost isn't in the living names
    assert square.queue == before


def test_town_square_storyteller_pick_uses_that_seats_turn() -> None:
    square = _square()
    pick = square.queue[-1]
    square.give_floor(pick)
    assert pick not in square.queue and len(square.queue) == 3


def test_a_pass_is_held_back_but_real_words_are_not() -> None:
    from app.botc_agents import could_be_silent, is_silent

    assert all(could_be_silent(t) for t in ("", "P", "PAS", "PASS", "(pass.)"))
    assert not could_be_silent("Passing") and not could_be_silent("Red")
    assert is_silent("PASS") and is_silent(" pass. ") and is_silent("")
    assert not is_silent("Pass the salt") and not is_silent("Red is odd")


def test_town_square_prompt_offers_a_pass_and_allows_public_claims() -> None:
    from app import botc_agents

    game = _all_alive_game()
    _, system, user = botc_agents.LLMDayAgent().speak_prompt(game, 0, progress=(2, 2))
    assert "round 2 of 2" in user and "exactly: PASS" in user and "a claim if the timing is right" in user
    assert "those go in whispers" not in user and "nobody announces their role" not in system
    assert "contributes no new information, just stay quiet" in user
    assert "win at all costs, not to be nice" in system
    assert "no pet names" in system


def test_run_day_executes_voted_player() -> None:
    game = BotcGame(SEATS_10, force_characters=VOTE_BOARD)
    # Everyone nominates seat 0 won't work (one nominee/day); have one nominator, everyone votes yes.
    target = _seat_of(game, "poisoner")
    nominator = _seat_of(game, "washerwoman")

    def script(g, pid, req):
        kind = req["kind"]
        if kind == "nominate":
            return {"target": target} if pid == nominator else {"target": None}
        if kind == "vote":
            return {"vote": True}
        return {"target": None, "text": ""}

    asyncio.run(run_day(game, ScriptedDayAgent(script)))
    assert game.player(target).alive is False
    assert any(e["player_id"] == target for e in game.state.executions_history)


# --------------------------------------------------------------------------
# Milestone 4 — centralized win-condition checklist (incl. Scarlet Woman)
# --------------------------------------------------------------------------
SW_BOARD = [
    "washerwoman", "librarian", "investigator", "chef", "empath", "monk", "soldier",  # 7 TF
    "scarletwoman", "poisoner",                                                       # 2 MIN
    "imp",                                                                             # demon
]


def test_win_reason_is_recorded() -> None:
    game = BotcGame(SEATS_10, force_characters=VOTE_BOARD)
    imp = _seat_of(game, "imp")
    game.player(imp).alive = False
    assert game.evaluate_win() == ALIGNMENT_GOOD
    assert game.state.win_reason == "demon_dead"


def test_demon_death_beats_parity_in_precedence() -> None:
    # 3 alive incl. demon; executing the demon -> Good (demon dead), not Evil (parity).
    game = BotcGame(SEATS_10, force_characters=VOTE_BOARD)
    imp = _seat_of(game, "imp")
    keep = {imp, _seat_of(game, "chef"), _seat_of(game, "empath")}
    for p in game.state.players:
        if p.player_id not in keep:
            p.alive = False
    game.record_death(imp, cause="execution")
    assert game.evaluate_win() == ALIGNMENT_GOOD
    assert game.state.win_reason == "demon_dead"


def test_scarlet_woman_catches_on_demon_execution() -> None:
    game = BotcGame(SEATS_10, force_characters=SW_BOARD)  # 10 alive
    imp = _seat_of(game, "imp")
    sw = _seat_of(game, "scarletwoman")
    game.record_death(imp, cause="execution")
    # SW becomes the Demon; the game is NOT over.
    assert game.player(sw).team == TEAM_DEMON
    assert game.player(sw).character == "imp"
    assert game.demon_seat() == sw
    assert game.evaluate_win() is None and game.state.game_over is False


def test_scarlet_woman_catches_on_slayer_kill() -> None:
    board = [
        "slayer", "washerwoman", "investigator", "chef", "empath", "monk", "soldier",
        "scarletwoman", "poisoner",
        "imp",
    ]
    game = BotcGame(SEATS_10, force_characters=board)
    game.state.day_number = 1
    game.reset_for_new_day()
    slayer, imp, sw = _seat_of(game, "slayer"), _seat_of(game, "imp"), _seat_of(game, "scarletwoman")

    def script(g, pid, req):
        if req["kind"] == "slayer" and pid == slayer:
            return {"target": imp}
        return {"target": None, "vote": False, "text": ""}

    asyncio.run(run_day(game, ScriptedDayAgent(script)))
    assert game.player(sw).team == TEAM_DEMON  # caught
    assert game.state.winner is None           # game continues


def test_scarlet_woman_no_catch_below_five_alive() -> None:
    game = BotcGame(SEATS_10, force_characters=SW_BOARD)
    imp = _seat_of(game, "imp")
    sw = _seat_of(game, "scarletwoman")
    # Reduce to exactly 4 alive (incl. demon + SW) so the catch threshold fails.
    keep = {imp, sw, _seat_of(game, "chef"), _seat_of(game, "empath")}
    for p in game.state.players:
        if p.player_id not in keep:
            p.alive = False
    game.record_death(imp, cause="execution")  # 4 alive before death -> no catch
    assert game.player(sw).team == TEAM_MINION
    assert game.evaluate_win() == ALIGNMENT_GOOD


def test_poisoned_scarlet_woman_does_not_catch() -> None:
    game = BotcGame(SEATS_10, force_characters=SW_BOARD)
    imp = _seat_of(game, "imp")
    sw = _seat_of(game, "scarletwoman")
    game.player(sw).poisoned = True
    game.record_death(imp, cause="execution")
    assert game.player(sw).team == TEAM_MINION
    assert game.evaluate_win() == ALIGNMENT_GOOD


def test_saint_precedence_locks_evil_win() -> None:
    board = [
        "washerwoman", "librarian", "investigator", "chef", "empath",
        "saint", "recluse",
        "poisoner", "baron",
        "imp",
    ]
    game = BotcGame(SEATS_10, force_characters=board)
    game.state.day_number = 1
    game.reset_for_new_day()
    saint = _seat_of(game, "saint")
    game.state.on_the_block = saint
    game.state.on_the_block_tally = 5
    resolve_execution(game)
    assert game.state.winner == ALIGNMENT_EVIL and game.state.win_reason == "saint_executed"
    # A later evaluate_win cannot overturn the locked result.
    assert game.evaluate_win() == ALIGNMENT_EVIL


# --------------------------------------------------------------------------
# Full-game orchestrator (headless, deterministic Auto agents)
# --------------------------------------------------------------------------
def test_run_botc_game_reaches_a_decided_winner() -> None:
    game = BotcGame(SEATS_10)
    summary = asyncio.run(run_botc_game(game))
    assert game.state.game_over is True
    assert summary["winner"] in (ALIGNMENT_GOOD, ALIGNMENT_EVIL)
    assert summary["win_reason"]
    # Once the game is over, the public summary reveals true characters/teams.
    assert all("character" in p and "team" in p for p in summary["players"])


def test_run_botc_game_streams_events_to_callbacks() -> None:
    game = BotcGame(SEATS_10, force_characters=BARON_DRUNK_BOARD)
    seen = {"info": 0, "public": 0}
    asyncio.run(run_botc_game(
        game,
        on_info=lambda e: seen.__setitem__("info", seen["info"] + 1),
        on_public=lambda e: seen.__setitem__("public", seen["public"] + 1),
    ))
    assert seen["info"] > 0   # night info was delivered (minion/demon info at least)
    assert seen["public"] > 0  # day announcements/discussion were emitted


def test_llm_agent_crashes_on_model_failure_no_fallback() -> None:
    """A model outage must propagate and crash the game — never a heuristic in disguise."""
    from app import avalon, botc_agents
    orig = avalon.call_model_json

    async def _boom(*a, **k):
        raise RuntimeError("simulated model outage")

    avalon.call_model_json = _boom
    try:
        game = BotcGame(SEATS_10, force_characters=INFO_BOARD)  # Poisoner acts night 1
        raised = False
        try:
            asyncio.run(run_first_night(game, botc_agents.LLMNightAgent()))
        except RuntimeError as exc:
            raised = "simulated model outage" in str(exc)
        assert raised, "LLM failure must crash, not fall back to a deterministic pick"
    finally:
        avalon.call_model_json = orig


def test_llm_agent_crashes_on_illegal_target() -> None:
    """A valid JSON reply naming an illegal seat must raise, not be silently coerced."""
    from app import avalon, botc, botc_agents
    orig = avalon.call_model_json

    async def _illegal(*a, **k):
        return {"targets": [999], "reason": "out of range"}

    avalon.call_model_json = _illegal
    try:
        game = BotcGame(SEATS_10, force_characters=INFO_BOARD)
        crashed = False
        try:
            asyncio.run(run_first_night(game, botc_agents.LLMNightAgent()))
        except botc.BotcAgentError:
            crashed = True
        assert crashed, "an illegal target must raise BotcAgentError, not be masked as a legal pick"
    finally:
        avalon.call_model_json = orig


def test_public_summary_hides_roles_until_game_over() -> None:
    game = BotcGame(SEATS_10)
    live = public_summary(game)
    assert live["game_over"] is False
    assert all("character" not in p for p in live["players"])  # hidden mid-game
    # Short identity fields are always present.
    assert all("player_id" in p and "seat_index" in p for p in live["players"])


def test_feed_is_private_and_append_only() -> None:
    game = BotcGame(SEATS_10)
    game.append_public(0, "Hello table", "speak")
    before = game.seat_log(1)
    game.feed("Storyteller, privately to you: you are the Chef", to=[1])
    game.feed("Private talk between two others", to=[2, 3])
    game.append_public(-1, "Nominations are open.", "st")
    log = game.seat_log(1)
    assert "Nominations are open." in log
    assert log.startswith(before), "a seat's log may only grow at its end, or the cache breaks"
    assert "you are the Chef" in log and "Private talk" not in log
    assert "you are the Chef" not in game.seat_log(0)
    assert BotcGame.from_snapshot(game.to_snapshot()).seat_log(1) == log


def test_votes_go_round_the_table_one_at_a_time() -> None:
    from app import botc

    game = BotcGame(SEATS_10)
    for p in game.state.players:   # a Butler would wait for its Master (tested on its own)
        if p.believed_character == "butler":
            game.st_set_character(p.player_id, "recluse")
    in_flight, peak, seen = [0], [0], []

    class Voter(botc.DayAgent):
        async def act(self, g, seat, request):
            seen.append((seat, list(request["votes_so_far"]), list(request["still_to_vote"])))
            assert request["voted_before"] == game.voting_order(3)[:len(seen) - 1]
            in_flight[0] += 1; peak[0] = max(peak[0], in_flight[0])
            await asyncio.sleep(0.01)
            in_flight[0] -= 1
            return {"vote": seat % 2 == 0}

    votes = asyncio.run(botc._collect_votes(game, Voter(), 3))
    order = game.voting_order(3)
    assert set(votes) == set(order) and order[0] == 4 and order[-1] == 3
    assert peak[0] == 1, "one seat decides at a time"
    assert [s for s, _, _ in seen] == order, "clockwise from the nominee's left, ending on the nominee"
    for i, (seat, up, later) in enumerate(seen):
        assert up == [s for s in order[:i] if s % 2 == 0], "each seat sees the hands already up"
        assert later == order[i + 1:]
    assert sum(votes.values()) == sum(1 for s in order if s % 2 == 0)


def test_the_butler_votes_after_their_master_or_not_at_all() -> None:
    """Votes go round one at a time, so a Butler sitting before their Master was asked before the
    Master had voted, and in Storyteller games their hand counted whatever the Master did."""
    from app import botc, botc_agents, avalon
    butler, nominee = 1, 0                        # clockwise from the nominee: 1, 2, ... 7, 0

    def board(master):
        game = _shot_game(("chef", "butler", "recluse", "mayor", "empath", "poisoner", "scarletwoman", "imp"))
        if master is not None:
            game.st_add_reminder(master, "Master", "butler")
        return game

    def vote(game, hands):
        asked = []

        class Voter(botc.DayAgent):
            async def act(self, g, seat, request):
                asked.append((seat, request["master"], list(request["votes_so_far"])))
                return {"vote": seat in hands}
        return asyncio.run(botc._collect_votes(game, Voter(), nominee)), asked

    # The Master votes later: the Butler waits, then is asked knowing the Master's hand is up.
    votes, asked = vote(board(4), {butler, 4})
    assert [s for s, _, _ in asked] == [2, 3, 4, 1, 5, 6, 7, 0]
    assert asked[3] == (butler, 4, [4]) and votes[butler] is True
    assert all(m is None for s, m, _ in asked if s != butler)
    # The Master keeps their hand down: the Butler isn't asked, and learns why. Nobody else does.
    game = board(4)
    votes, asked = vote(game, {butler, 2})
    assert butler not in [s for s, _, _ in asked] and votes[butler] is False
    assert game.state.feed[-1]["to"] == [butler] and "your Master, Flash, kept their hand down" in game.state.feed[-1]["text"]
    # The Master already voted: the Butler keeps its own place. (Nominee 3: 4, 5, 6, 7, 0, 1, ...)
    game = board(7)
    assert game.vote_turns(3) == game.voting_order(3)
    # Their Master is dead with no vote left: never asked. With a ghost vote, they still can be.
    game = board(4); game.st_set_alive(4, False)
    assert vote(game, {butler, 4})[0][butler] is True
    game.st_set_ghost_vote(4, False)
    votes, asked = vote(game, {butler, 4})
    assert votes[butler] is False and "has no vote left" in game.state.feed[-1]["text"]
    # A dead Butler has no ability: the ghost vote is theirs to spend.
    game = board(4); game.st_set_alive(butler, False)
    votes, asked = vote(game, {butler})
    assert votes[butler] is True and asked[0][0] == butler and tally_nomination(game, nominee, votes)["yes"] == 1

    # What the Butler reads, and that the choice ends at dusk.
    game = board(4)
    assert botc_agents._seat_status(game, butler)["your_master_today"].startswith("Flash.")
    assert "your_master_today" not in botc_agents._seat_status(game, 4)
    captured, real = {}, avalon.call_model_json

    async def fake_json(alias, system, user, **kw):
        captured["user"] = user
        return {"vote": True, "statement": "ok"}
    avalon.call_model_json = fake_json
    try:
        asyncio.run(botc_agents.LLMDayAgent().act(game, butler, {"kind": "vote", "nominee": 0, "votes_so_far": [4],
                                                                  "voted_before": [2, 3, 4], "master": 4}))
    finally:
        avalon.call_model_json = real
    assert "your Master, Flash, has their hand up, so you may vote too" in captured["user"]
    game.clear_master()
    assert game.butler_master() is None


def test_a_vote_waits_for_the_butlers_master_to_be_marked() -> None:
    """No Master token means the rule can't be applied, so the page is told to ask, with whoever
    the Butler named last night. Dusk takes yesterday's token off."""
    from app import botc, botc_server

    class _Req:
        def __init__(self, body): self._body = body
        async def json(self): return self._body

    saved = {k: botc_server.STATE.get(k) for k in ("game", "events", "dawn_pending", "dawn_by", "ai_busy")}
    persist, archive, seats = botc_server._persist, botc_server._archive, botc_server._VoteSeats
    botc_server._persist = botc_server._archive = lambda *a, **k: None   # never write a real save

    class Hands(botc.DayAgent):
        async def act(self, g, seat, request):
            return {"vote": seat in (1, 2, 3)}
    botc_server._VoteSeats = Hands
    try:
        game = _shot_game(("chef", "butler", "recluse", "mayor", "empath", "poisoner", "scarletwoman", "imp"))
        game.feed("=", to=None)
        game.st_set_phase(botc.PHASE_NIGHT, night=1)
        game.feed("Storyteller, privately to you: choose your master (not yourself).", to=[1])
        game.feed("You, privately to the Storyteller: Terra here. I'll serve Opus, not Grok.", to=[1])
        game.st_set_phase(botc.PHASE_DAY_DISCUSSION, day=1)
        botc_server.STATE.update(game=game, events=[], dawn_pending=set(), dawn_by={}, ai_busy=False)
        ask = lambda: asyncio.run(botc_server.st_ai_vote(_Req({"nominee": 0})))
        r = ask()
        assert r.status_code == 409 and json.loads(r.body)["need_master"] == {"butler": 1, "said": 3}
        op = lambda **b: asyncio.run(botc_server.st_op(_Req(b)))
        op(op="add_reminder", seat=3, token="Master", character="butler")
        r = json.loads(ask().body)
        assert r["yes"] == [1, 2, 3] and r["barred"] is None
        op(op="toggle_phase")                                       # dusk
        assert game.butler_master() is None
        op(op="add_reminder", seat=4, token="Master", character="butler")
        game.st_set_phase(botc.PHASE_DAY_DISCUSSION, day=2)
        r = json.loads(ask().body)
        assert r["yes"] == [2, 3] and r["barred"] == {"butler": 1, "master": 4}
    finally:
        botc_server._persist, botc_server._archive, botc_server._VoteSeats = persist, archive, seats
        botc_server.STATE.update(saved)


def test_vote_prompt_shows_the_running_count():
    from app import botc_agents
    game = BotcGame(["Sol", "Terra", "Sonnet", "Opus", "Flash"])
    for p in game.state.players:
        p.model_alias = p.name
    captured = {}

    async def fake_json(alias, system, user, **kw):
        captured["user"] = user
        return {"vote": True, "statement": "ok"}

    from app import avalon
    real = avalon.call_model_json
    avalon.call_model_json = fake_json
    try:
        asyncio.run(botc_agents.LLMDayAgent().act(game, 4, {"kind": "vote", "nominee": 2,
                                                             "votes_so_far": [3], "voted_before": [3],
                                                             "still_to_vote": [0, 1, 2]}))
        asyncio.run(botc_agents.LLMDayAgent().act(game, 1, {"kind": "vote", "nominee": 0,
                                                             "votes_so_far": [3], "voted_before": [2, 3, 4],
                                                             "still_to_vote": [0]}))
    finally:
        avalon.call_model_json = real
    u = captured["user"]
    assert "Up so far (1): Opus." in u and "Still to vote after you: Sol." in u
    assert "Kept their hands down: Sonnet, Flash." in u and "votes at once" not in u



def test_cache_breakpoints_rebuild_the_prompt_exactly():
    """Claude/Gemini prompts are cut into cacheable blocks; joined back they must be the same text,
    and the blocks before the cut must not change as the log grows (or the cache never hits)."""
    from app import avalon
    sys_p = "rules"
    def turn(n):
        log = "\n".join(f"line {i}" for i in range(n))
        return f"EVERYTHING YOU HAVE SEEN AND SAID THIS GAME:\n{log}{avalon.LOG_END_MARKER}\n{{}}\n\nask"
    prev = None
    for n in range(0, 47):
        msgs = avalon._chat_messages("Sonnet", sys_p, turn(n))
        assert msgs[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
        user = msgs[1]["content"]
        if isinstance(user, str):
            assert user == turn(n)
            continue
        assert "".join(b["text"] for b in user) == turn(n)
        marked = [i for i, b in enumerate(user) if "cache_control" in b]
        assert marked == [len(user) - 2]                      # last complete chunk, never the live tail
        if prev:                                              # earlier chunks are byte-identical turn to turn
            assert [b["text"] for b in user[:len(prev) - 1]] == [b["text"] for b in prev[:-1]]
        prev = user
    # A prompt with no log in it (the post-game comment) goes through whole. It used to crash.
    for alias in sorted(avalon.CACHE_HINT_ALIASES):
        assert avalon._chat_messages(alias, sys_p, "post-game banter")[1]["content"] == "post-game banter"
    plain = avalon._chat_messages("Grok", sys_p, turn(30))    # self-caching providers: untouched
    assert plain[1]["content"] == turn(30) and plain[0]["content"] == sys_p


def test_cost_rows_keep_each_concurrent_seats_label():
    """The cost panel groups calls by what they were for; seats run concurrently in a whisper
    round, so each task's label must stay its own."""
    from app import avalon

    class Usage:
        def __init__(self, cost): self.cost = cost
        def model_dump(self):
            return {"prompt_tokens": 1000, "completion_tokens": 50, "cost": self.cost,
                    "prompt_tokens_details": {"cached_tokens": 800, "cache_write_tokens": 0},
                    "completion_tokens_details": {"reasoning_tokens": 20}}

    async def seat(i, kind):
        tok = avalon.CALL_TAG.set({"k": kind, "p": "D2", "s": i})
        try:
            await asyncio.sleep(0.01 * (3 - i))   # finish in a different order than started
            avalon._usage_from(Usage(0.001 * (i + 1)), "Sonnet")
        finally:
            avalon.CALL_TAG.reset(tok)

    async def run():
        await asyncio.gather(seat(0, "whispers"), seat(1, "votes"), seat(2, "night"))

    saved_usage, saved_calls = dict(avalon.USAGE), list(avalon.CALLS)
    avalon.usage_reset()
    try:
        asyncio.run(run())
        got = {c["s"]: (c["k"], c["p"], c["usd"], c["c"], c["r"]) for c in avalon.CALLS}
        assert got == {0: ("whispers", "D2", 0.001, 800, 20), 1: ("votes", "D2", 0.002, 800, 20),
                       2: ("night", "D2", 0.003, 800, 20)}
        avalon._usage_from(Usage(0.004), "Opus")              # outside any tag: still recorded, unlabelled
        assert "k" not in avalon.CALLS[-1] and avalon.USAGE["Opus"]["calls"] == 1
    finally:
        avalon.USAGE.clear(); avalon.USAGE.update(saved_usage); avalon.CALLS[:] = saved_calls


def test_seats_read_one_short_name_per_player():
    """Day-3 game: the log said "Gemini 4 Neon", the vote lines said "Pro", and players shortened
    "Kimi K3.1 Pro" to "Pro" as well, so one name meant two people. Everything a seat reads now
    uses the model alias, with the seat number only when two seats share a model."""
    from app import botc_agents
    game = BotcGame(["Kimi K3.1 Pro", "Gemini 4 Neon", "Grok 4.7", "Grok 4.7", "Claude Opus 5.5"])
    for p, alias in zip(game.state.players, ["Kimi", "Pro", "Grok", "Grok", "Opus"]):
        p.model_alias = alias
    assert [game.call_name(i) for i in range(5)] == ["Kimi", "Pro", "Grok 3", "Grok 4", "Opus"]

    game.append_public(0, "I'm the Slayer.", "speak")
    game.feed("Whisper from x", to=[1])            # a private line still reaches only its seat
    log = game.seat_log(1)
    assert "Kimi: I'm the Slayer." in log and "Kimi K3.1 Pro" not in log
    _, system, user = botc_agents.LLMDayAgent().speak_prompt(game, 1)
    assert "You are Pro, seat 2." in system
    assert '"1": "Kimi"' in user and '"3": "Grok 3"' in user
    assert "Gemini 4 Neon" not in system + user and "Kimi K3.1 Pro" not in system + user


def test_a_tied_vote_empties_the_block():
    game = BotcGame(SEATS_10[:8])
    game.st_record_nomination(0, 1, [2, 3, 4, 5], on_block=True)
    assert game.state.on_the_block == 1 and game.state.on_the_block_tally == 4
    game.st_record_nomination(2, 3, [0, 4, 5], on_block=False)               # fewer: stays up
    assert game.state.on_the_block == 1
    game.st_record_nomination(4, 5, [0, 1, 2, 3], on_block=False, clear_block=True)   # tie
    # Nobody is up, but the tied 4 is still the count to beat, as in tally_vote.
    assert game.state.on_the_block is None and game.state.on_the_block_tally == 4
    rec = game.st_record_nomination(6, 7, [0, 1, 2, 3], on_block=False, clear_block=True)
    assert rec["threshold"] == 5                         # majority is 4; it takes 5 after the tie
    game.reset_for_new_day()
    assert game.state.on_the_block_tally == 0


def test_the_block_survives_a_page_reload() -> None:
    """The board's block comes from the server's snapshot (the page used to hold it alone, so a
    reload dropped it). An executed seat's block is spent; a dead seat put up is still up."""
    from app import botc_server

    game = BotcGame(SEATS_10[:8])
    game.st_record_nomination(0, 1, [2, 3, 4, 5], on_block=True)
    snap = botc_server._st_snapshot(game)
    assert (snap["on_the_block"], snap["on_the_block_tally"]) == (1, 4)
    game.st_record_nomination(2, 3, [0, 4, 5, 6], on_block=False, clear_block=True)   # tie
    snap = botc_server._st_snapshot(game)
    assert (snap["on_the_block"], snap["on_the_block_tally"]) == (None, 4)

    game.st_set_alive(6, False)                          # a dead player can be nominated and put up
    game.st_record_nomination(5, 6, [0, 1, 2, 3, 4], on_block=True)
    assert botc_server._st_snapshot(game)["on_the_block"] == 6
    game.st_set_alive(7, False); game.st_log_death(7, "day")
    assert botc_server._st_snapshot(game)["on_the_block"] == 6   # someone else's death changes nothing
    game.st_set_alive(6, True); game.st_set_alive(6, False); game.st_log_death(6, "execution")
    snap = botc_server._st_snapshot(game)
    assert (snap["on_the_block"], snap["on_the_block_tally"]) == (None, 0)   # executed: the skull went with them


def test_vote_prompt_counts_a_tie_left_on_an_empty_block() -> None:
    from app import botc_agents

    game = BotcGame(SEATS_10[:8])
    game.st_record_nomination(0, 1, [2, 3, 4, 5], on_block=True)
    game.st_record_nomination(2, 3, [0, 4, 5, 6], on_block=False, clear_block=True)   # tie at 4
    captured = {}

    class Agent(botc_agents.LLMDayAgent):
        async def _json(self, alias, system, user, schema, *, max_tokens):
            captured["user"] = user
            return {"vote": False, "statement": ""}

    asyncio.run(Agent().act(game, 0, {"kind": "vote", "nominee": 5}))
    assert "needs 5 hands to go on the block" in captured["user"]
    assert "empty after a tie at 4" in captured["user"]

def test_a_reconnecting_page_can_tell_its_game_and_place() -> None:
    """A dropped socket reconnects and gets the backlog again. The page used to run all of it a
    second time, so every log line showed twice and the tokens were re-dealt. It now runs only
    what it missed, which needs the backlog to name its deal (the setup event names it too) and
    each persistent event to sit at the index of its seq."""
    from app import botc_server

    saved = {k: botc_server.STATE.get(k) for k in ("game", "events", "started_at", "chats", "disc",
                                                   "dawn_pending", "running", "clients")}
    persist, archive = botc_server._persist, botc_server._archive
    botc_server._persist = botc_server._archive = lambda *a, **k: None   # never touch a real save

    class Req:
        async def json(self):
            return {"seats": SEATS_10[:5], "characters": ["chef", "empath", "monk", "spy", "imp"]}
    try:
        botc_server.STATE.update(running=False, clients=set())
        asyncio.run(botc_server.st_new(Req()))
        events = botc_server.STATE["events"]
        deal = botc_server.STATE["started_at"]
        assert events[0]["kind"] == "setup" and events[0]["game"] == deal
        botc_server.emit("public", text="Day 1 begins.")
        msg = botc_server._backlog_message()
        assert msg["kind"] == "backlog" and msg["game"] == deal
        persistent = [e for e in msg["events"] if e["seq"] >= 0]
        assert [e["seq"] for e in persistent] == list(range(len(persistent)))
        assert msg["events"][-1]["kind"] == "st_state" and msg["events"][-1]["seq"] == -1
        assert msg["events"] is not events and len(events) == len(persistent)   # snapshot not stored
    finally:
        botc_server._persist, botc_server._archive = persist, archive
        botc_server.STATE.update(saved)


def test_the_board_says_how_a_seat_died() -> None:
    """The page's log called every day death an execution, so a Slayer shot read "was executed".
    The snapshot now carries each dead seat's cause, through the real /st/op kill toggle."""
    from app import botc_server
    from app.botc import PHASE_DAY_DISCUSSION

    class _Req:
        def __init__(self, body): self._body = body
        async def json(self): return self._body

    game = BotcGame(SEATS_10[:8])
    game.st_set_phase(PHASE_DAY_DISCUSSION, day=1)
    saved = {k: botc_server.STATE.get(k) for k in ("game", "events", "dawn_pending")}
    persist, archive = botc_server._persist, botc_server._archive
    botc_server._persist = botc_server._archive = lambda *a, **k: None   # never write a real save
    try:
        botc_server.STATE.update(game=game, events=[], dawn_pending=set())
        op = lambda **b: asyncio.run(botc_server.st_op(_Req(b)))
        game.st_record_nomination(0, 1, [2, 3, 4, 5], on_block=True)
        op(op="toggle_alive", seat=6)                 # a Slayer shot: dead, but not the block
        op(op="toggle_alive", seat=1)                 # the seat on the block: the execution
        players = {p["seat"]: p for p in botc_server._st_snapshot(game)["players"]}
        assert (players[6]["death"], players[1]["death"], players[0]["death"]) == ("day", "execution", None)
        op(op="toggle_alive", seat=6)                 # revived (a misclick): no cause left over
        assert botc_server._st_snapshot(game)["players"][6]["death"] is None
        assert botc_server.STATE["events"][-1]["players"][1]["death"] == "execution"   # and it's what the page got
    finally:
        botc_server._persist, botc_server._archive = persist, archive
        botc_server.STATE.update(saved)


def test_seat_status_shows_the_count_to_beat_after_a_tie() -> None:
    """What a seat reads when deciding to nominate: after a tie the block is empty, but the
    tied count is still the number to beat. Before the tie, and with someone up, no extra keys."""
    from app import botc_agents

    game = BotcGame(SEATS_10[:8])
    assert "block_empty_after_tie_at" not in botc_agents._seat_status(game, 0)
    game.st_record_nomination(0, 1, [2, 3, 4, 5], on_block=True)
    status = botc_agents._seat_status(game, 0)
    assert status["on_the_block"]["votes"] == 4 and "block_empty_after_tie_at" not in status
    game.st_record_nomination(2, 3, [0, 4, 5, 6], on_block=False, clear_block=True)   # tie at 4
    status = botc_agents._seat_status(game, 0)
    assert status["on_the_block"] is None
    assert status["block_empty_after_tie_at"] == 4 and status["votes_to_put_someone_up"] == 5
    game.reset_for_new_day()
    assert "block_empty_after_tie_at" not in botc_agents._seat_status(game, 0)


def test_a_private_chat_is_saved_when_it_lands() -> None:
    """A chat emits no event, so it used to reach the save only with the next board change: a
    restart after the night's chats lost the info the seats had been given."""
    from app import botc_server

    class _Req:
        async def json(self): return {"seat": 2, "model": "Yellow", "message": "You learn 1."}

    async def fake_stream(*a, **k): return "Thanks."
    saved = {k: botc_server.STATE.get(k) for k in ("game", "events", "chats")}
    persist, stream = botc_server._persist, botc_server._stream_text
    writes = []
    botc_server._persist = lambda *a, **k: writes.append(1)   # never write a real save
    botc_server._stream_text = fake_stream                     # never call a model
    try:
        game = BotcGame(SEATS_10[:8])
        botc_server.STATE.update(game=game, events=[], chats={})
        asyncio.run(botc_server.st_chat(_Req()))
        assert writes, "the chat was not saved"
        assert botc_server.STATE["chats"][2][0]["text"] == "You learn 1."
    finally:
        botc_server._persist, botc_server._stream_text = persist, stream
        botc_server.STATE.update(saved)


def test_the_phase_waits_for_running_ai_turns() -> None:
    """Changing phase while whispers or dawn words run would land their lines in the wrong phase.
    And the end-of-day line says "were" for two executions."""
    from app import botc_server
    from app.botc import PHASE_DAY_DISCUSSION

    class _Req:
        def __init__(self, body): self._body = body
        async def json(self): return self._body

    saved = {k: botc_server.STATE.get(k) for k in ("game", "events", "ai_busy", "dawn_pending")}
    persist, archive = botc_server._persist, botc_server._archive
    botc_server._persist = botc_server._archive = lambda *a, **k: None   # never write a real save
    try:
        game = BotcGame(SEATS_10[:8])
        game.st_set_phase(PHASE_DAY_DISCUSSION, day=1)
        botc_server.STATE.update(game=game, events=[], ai_busy=True, dawn_pending=set())
        r = asyncio.run(botc_server.st_op(_Req({"op": "toggle_phase"})))
        assert r.status_code == 409 and game.state.current_phase == PHASE_DAY_DISCUSSION
        botc_server.STATE["ai_busy"] = False
        for s in (1, 2):   # two executions today (a Mayor-less edge case, but the line must read right)
            game.st_set_alive(s, False); game.st_log_death(s, "execution")
        r = asyncio.run(botc_server.st_op(_Req({"op": "toggle_phase"})))
        assert r.status_code == 200 and "NIGHT" in game.state.current_phase
        assert any("were executed." in line for line in game.seat_log(0).splitlines())
    finally:
        botc_server._persist, botc_server._archive = persist, archive
        botc_server.STATE.update(saved)


def test_the_storyteller_says_how_a_seat_died() -> None:
    """Marking a seat dead asks how. The Virgin's nominator is an execution (the Undertaker sees
    it); a Slayer shot is a day death; both are public, so the seats are told. What killed
    someone at night is held to dawn with the death, and the seats aren't told."""
    from app import botc_server, botc_agents
    from app.botc import PHASE_DAY_DISCUSSION

    class _Req:
        def __init__(self, body): self._body = body
        async def json(self): return self._body

    saved = {k: botc_server.STATE.get(k) for k in ("game", "events", "dawn_pending", "dawn_by", "ai_busy")}
    persist, archive = botc_server._persist, botc_server._archive
    botc_server._persist = botc_server._archive = lambda *a, **k: None   # never write a real save
    try:
        game = BotcGame(SEATS_10[:8])
        game.st_set_phase(PHASE_DAY_DISCUSSION, day=1)
        botc_server.STATE.update(game=game, events=[], dawn_pending=set(), dawn_by={}, ai_busy=False)
        op = lambda **b: asyncio.run(botc_server.st_op(_Req(b)))
        op(op="toggle_alive", seat=1, by="virgin")
        op(op="toggle_alive", seat=2, by="slayer")
        deaths = {d["player_id"]: d for d in game.state.deaths_history}
        assert (deaths[1]["cause"], deaths[1]["by"]) == ("execution", "virgin")
        assert (deaths[2]["cause"], deaths[2]["by"]) == ("day", "slayer")
        assert [e["player_id"] for e in game.state.executions_history] == [1]
        players = {p["seat"]: p for p in botc_server._st_snapshot(game)["players"]}
        assert (players[1]["death_by"], players[2]["death_by"]) == ("virgin", "slayer")
        hows = {d["seat"]: d.get("how") for d in botc_agents._seat_status(game, 0)["deaths"]}
        assert hows == {2: "executed for nominating the Virgin", 3: "shot by the Slayer"}

        op(op="toggle_phase")                          # night falls
        op(op="toggle_alive", seat=3, by="demon")      # held until dawn
        assert botc_server.STATE["dawn_by"] == {3: "demon"}
        op(op="toggle_alive", seat=3)                  # undo the held kill...
        assert 3 not in botc_server.STATE["dawn_by"]
        op(op="toggle_alive", seat=3, by="demon")      # ...and redo it
        # The dawn's final words would call a model: stand them in with a no-op.
        botc_server._run_dawn_words, real = (lambda *a, **k: asyncio.sleep(0)), botc_server._run_dawn_words
        try:
            op(op="toggle_phase")                      # dawn: the death lands with its cause
        finally:
            botc_server._run_dawn_words = real
        d = game.state.deaths_history[-1]
        assert (d["player_id"], d["cause"], d["by"]) == (3, "night", "demon")
        assert all("how" not in x for x in botc_agents._seat_status(game, 0)["deaths"] if x["seat"] == 4)
        assert botc_server.STATE["dawn_by"] == {}
    finally:
        botc_server._persist, botc_server._archive = persist, archive
        botc_server.STATE.update(saved)


def test_the_save_packs_board_snapshots_and_restores_them_exactly() -> None:
    """Each st_state is the whole board, one per click, so most of a save was repeated copies.
    On disk they keep only what changed; loading rebuilds them exactly, and a save written before
    packing loads unchanged."""
    from app import botc_server as b
    g0 = {"true_characters": {"0": "imp"}, "reminder_tokens": [], "demon_bluffs": ["chef"]}
    events = [
        {"seq": 0, "kind": "setup", "seats": [0, 1]},
        {"seq": 1, "kind": "st_state", "grimoire": g0, "phase": "NIGHT", "tokens": ["x"] * 50, "players": [1, 2]},
        {"seq": 2, "kind": "public", "entry": {"text": "hi"}},
        {"seq": 3, "kind": "st_state", "grimoire": {**g0, "reminder_tokens": [{"seat": 1}]}, "phase": "NIGHT",
         "tokens": ["x"] * 50, "players": [1, 2]},
        {"seq": 4, "kind": "st_state", "grimoire": {"true_characters": {"0": "imp"}, "reminder_tokens": []},
         "phase": "DAY", "tokens": ["x"] * 50, "players": [1, 3], "on_the_block": 1},
        {"seq": 5, "kind": "st_state", "grimoire": {"true_characters": {"0": "imp"}, "reminder_tokens": []},
         "phase": "DAY", "tokens": ["x"] * 50, "players": [1, 3]},
    ]
    packed = b._pack_events(events)
    assert packed[3].get("_delta") and "tokens" not in packed[3] and "phase" not in packed[3]
    assert packed[4]["grimoire"]["_gone"] == ["demon_bluffs"]      # a grimoire key that went away
    assert packed[5]["_gone"] == ["on_the_block"]                   # a top-level key that went away
    assert b._unpack_events(packed) == events
    assert b._unpack_events(events) == events                       # an old, unpacked save
    assert len(str(packed)) < len(str(events))


def _shot_game(chars=("slayer", "washerwoman", "recluse", "chef", "empath", "poisoner", "scarletwoman", "imp")):
    """A daytime Storyteller game with a known seating: seat i holds chars[i], on real model names."""
    from app import botc_server
    from app.botc import PHASE_DAY_DISCUSSION
    names = ["GPT-6.2 Sol", "GPT-6.1 Terra", "Claude Sonnet 5.5", "Claude Opus 5.5",
             "Gemini 3.8 Flash", "Gemini 3.1 Pro (Preview)", "Kimi K3.1 Pro", "Grok 4.7"]
    game = BotcGame(names)
    botc_server._normalize_aliases(game)
    for seat, cid in enumerate(chars):
        game.st_set_character(seat, cid)
    game.state.grimoire.reminder_tokens = []   # the random deal's own (a Drunk, a red herring)
    game.st_set_phase(PHASE_DAY_DISCUSSION, day=1)
    return game


def test_a_slayer_shot_is_heard_from_anyone_and_talk_about_shooting_is_not() -> None:
    """Any living seat may claim Slayer and shoot, the Slayer or not; ifs, plans and someone else's
    shot aren't shots. One shot each, and the dead can't."""
    from app.botc import heard_slayer_shot
    game = _shot_game()
    minion, opus = 5, 3
    shots = ["I claim Slayer and shoot Opus.", "**I'm the Slayer.** Enough talk. I'm shooting Opus!",
             "Opus, I claim Slayer and I shoot you.", "I claim Slayer and shoot seat 4.", "Slayer shot: Opus.",
             "I'm not bluffing: I\u2019ll use my Slayer ability on Claude Opus 5.5.", "I claim Slayer and shoot... Opus."]
    for line in shots:
        assert heard_slayer_shot(game, minion, line) == opus, line
        assert heard_slayer_shot(game, 0, line) == opus, line
    for line in ["If I were the Slayer, I'd shoot Opus.", "The Slayer should shoot Opus.", "I want Kimi to shoot Opus.",
                 "Kimi's Slayer shot on Opus did nothing.", "I'm the Slayer and I'm saving my shot for Opus.",
                 "I'll shoot Opus tomorrow.", "I won't shoot Opus yet.", "Kimi claims Slayer and shoots Opus.",
                 "I think Opus is the Demon."]:
        assert heard_slayer_shot(game, minion, line) is None, line
    game.st_open_shot(minion, opus)
    game.st_rule_shot(False)
    assert heard_slayer_shot(game, minion, shots[0]) is None      # their one shot is gone
    game.st_set_alive(0, False)
    assert heard_slayer_shot(game, 0, shots[0]) is None           # the dead have no shot


def test_the_grimoire_reads_a_slayer_shot_for_the_storyteller() -> None:
    game = _shot_game()
    kills = lambda shooter, target: game.slayer_reading(shooter, target)["kills"]
    assert kills(0, 7) is True                                     # the Slayer, at the Imp
    assert kills(0, 3) is False and kills(5, 7) is False           # a miss; a bluffer, even at the Imp
    assert "a bluff" in game.slayer_reading(5, 7)["why"] and "Recluse" in game.slayer_reading(0, 2)["why"]
    game.st_add_reminder(6, "Is The Demon", "scarletwoman")
    assert kills(0, 6) is True                                     # she took over; her token isn't changed yet
    game.st_remove_reminder(0)
    game.st_add_reminder(0, "Poisoned", "poisoner")
    assert kills(0, 7) is False and "poisoned" in game.slayer_reading(0, 7)["why"]
    game.st_remove_reminder(0)
    game.st_set_character(0, "drunk", believed="slayer")
    assert kills(0, 7) is False and "Drunk" in game.slayer_reading(0, 7)["why"]


def test_slayer_shots_real_and_bluffed_end_to_end() -> None:
    """Spoken in the discussion, held for the Storyteller, and announced in the same words whoever
    fired. The floor and the phase wait for the ruling; a waiting shot survives a restart."""
    from app import botc_agents, botc_server

    class _Req:
        def __init__(self, body): self._body = body
        async def json(self): return self._body

    keys = ("game", "events", "dawn_pending", "dawn_by", "ai_busy", "disc")
    saved = {k: botc_server.STATE.get(k) for k in keys}
    persist, archive, stream = botc_server._persist, botc_server._archive, botc_server._stream_text
    botc_server._persist = botc_server._archive = lambda *a, **k: None   # never write a real save
    says = {}

    async def fake_stream(seat, *a, **k):   # no model call
        return says.pop(seat, "Nothing from me.")
    botc_server._stream_text = fake_stream
    body = lambda resp: json.loads(resp.body)
    try:
        game = _shot_game()
        botc_server.STATE.update(game=game, events=[], dawn_pending=set(), dawn_by={}, ai_busy=False, disc=None)
        op = lambda **b: asyncio.run(botc_server.st_op(_Req(b)))
        turn = lambda seat: asyncio.run(botc_server.st_ai_discussion_next(_Req({"seat": seat})))
        asyncio.run(botc_server.st_ai_discussion_start())
        status = lambda seat: botc_agents._seat_status(game, seat).get("your_slayer_shot")
        assert "Not used" in status(0) and status(5) is None       # only who believes they're the Slayer is reminded

        # A Minion bluffs the shot, at the real Demon: the board knows better, the table doesn't.
        says[5] = "I claim Slayer and shoot Grok."
        assert body(turn(5))["shot"] is True
        shot = botc_server.STATE["events"][-1]["shot"]
        assert (shot["shooter"], shot["target"], shot["kills"]) == (5, 7, False)
        assert turn(1).status_code == 409 and op(op="toggle_phase").status_code == 409   # both wait for the ruling
        assert BotcGame.from_snapshot(json.loads(json.dumps(game.to_snapshot()))).state.pending_shot == {"shooter": 5, "target": 7}
        op(op="rule_shot", dies=False)
        assert game.state.public_log[-1]["text"] == "Pro claims Slayer and shoots Grok. Nothing happens."
        assert game.player(7).alive and not game.state.grimoire.reminder_tokens       # a bluffer gets no token
        assert botc_server.STATE["events"][-1]["have_shot"] == [5]

        # "Not a shot": nothing is announced and the seat keeps its shot.
        op(op="open_shot", shooter=1, target=3)
        said = len(game.state.public_log)
        op(op="rule_shot", dies=None)
        assert len(game.state.public_log) == said and not game.has_shot(1)

        # The real Slayer, in a nomination speech, at the Demon.
        says[0] = "I claim Slayer and shoot Grok!"
        r = body(asyncio.run(botc_server.st_ai_speak(_Req({"seat": 0, "context": "Make your accusation."}))))
        assert r["shot"] is True and botc_server.STATE["events"][-1]["shot"]["kills"] is True
        op(op="rule_shot", dies=True)
        assert game.state.public_log[-1]["text"] == "Sol claims Slayer and shoots Grok. Grok dies."
        assert not game.player(7).alive
        assert (game.state.deaths_history[-1]["cause"], game.state.deaths_history[-1]["by"]) == ("day", "slayer")
        assert [(t.seat, t.token, t.character) for t in game.state.grimoire.reminder_tokens] == [(0, "No Ability", "slayer")]
        assert "Used" in status(0)
        assert op(op="open_shot", shooter=7, target=0).status_code == 400            # the dead can't shoot
        assert op(op="toggle_phase").status_code == 200                              # ruled on: the day can end
        assert op(op="open_shot", shooter=1, target=0).status_code == 400            # and not at night
    finally:
        botc_server._persist, botc_server._archive, botc_server._stream_text = persist, archive, stream
        botc_server.STATE.update(saved)


if __name__ == "__main__":
    test_default_distribution_10()
    test_every_player_count_setup_is_legal()
    test_baron_modifies_outsider_count()
    test_drunk_believes_a_townsfolk_and_hides_truth()
    test_evil_team_knows_each_other_and_demon_gets_bluffs()
    test_fortune_teller_red_herring_is_a_good_player()
    test_first_night_order_is_correct()
    test_other_night_order_monk_before_imp_before_empath()
    test_win_good_when_demon_dead()
    test_win_evil_when_two_alive()
    test_illegal_forced_setup_rejected()
    print("ok")
