"""SWBAI 0.3 conformance & end-to-end tests (swb-core + stdio + WebSocket arena).

Needs a built swb-core: set SWB_CORE to its checkout (default ../../swb-core).
Run: python -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
import re
import sys
import time
import unittest
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from swbai_referee import (  # noqa: E402
    GRAVEYARD_NEXT_PAGE,
    GRAVEYARD_SLOTS,
    MAX_LINE,
    PROFILE,
    PUBLIC_EVENT_KINDS,
    VERSION,
    BotError,
    Core,
    StdioBot,
    TimeControl,
    canonical,
    enumerate_actions,
    own_action,
    player_view,
    project_event,
    read_object,
    run_match,
    run_series,
    seed_commitment,
    verify,
)
from swbai_ws import ArenaServer  # noqa: E402
from bots.ws_bot import make_policy, run_ws_bot  # noqa: E402
from bots.ws_bridge import bridge as ws_bridge  # noqa: E402

CORE = Core(Path(os.environ.get("SWB_CORE", HERE.parent.parent / "swb-core")))
FIXTURES = CORE.fixture_decks()


class FuncBot:
    """In-process bot: same message path as stdio/WebSocket, minus the pipe."""

    def __init__(self, seat: int, policy, timeout_ms: int = 1000, delay_s: float = 0.0):
        self.seat = seat
        self.policy = policy
        self.timeout_ms = timeout_ms
        self.delay_s = delay_s
        self.inbox: list[dict] = []

    def send(self, message: dict, *, reply: bool = False, timeout_ms: int | None = None):
        data = canonical(message) + b"\n"
        assert len(data) <= MAX_LINE, f"frame too long: {len(data)}"
        message = json.loads(data)
        self.inbox.append(message)
        if message["type"] == "hello":
            ready = {"type": "ready", "version": message["version"], "profile": message["profile"]}
            if "format" in message:
                ready["format"] = message["format"]
            return ready
        if message["type"] == "request_action":
            if self.delay_s > 0:
                limit = (timeout_ms / 1000.0) if timeout_ms is not None else (self.timeout_ms / 1000.0)
                if self.delay_s > limit:
                    time.sleep(limit)
                    raise BotError(self.seat, "timeout", "request_action")
                time.sleep(self.delay_s)
            choice = self.policy(message)
            return {
                "type": "action",
                "match_id": message["match_id"],
                "request_id": message["request_id"],
                "option_id": choice["id"],
            }
        return None


def random_policy(seed: int):
    rng = random.Random(seed)
    return lambda m: rng.choice(m["options"])


def passive(m: dict) -> dict:
    """Keep the opening hand, never play anything."""
    for o in m["options"]:
        if o["kind"] == "end_turn" or (o["kind"] == "mulligan" and o["replace"] == []):
            return o
    return m["options"][0]


def replace_all(m: dict) -> dict:
    if m["phase"] == "mulligan":
        return max(m["options"], key=lambda o: len(o["replace"]))
    return passive(m)


def play(decks, seed, first_seat, policies, match_id="test", *, time_control: TimeControl | None = None):
    bots = [FuncBot(s, p) for s, p in enumerate(policies)]
    trace = run_match(CORE, bots, decks, seed, first_seat, match_id=match_id, time_control=time_control)
    return trace, bots


def substituted(deck: dict) -> dict:
    """Same class and size, legal 40-card trainable deck sharing zero card IDs with the original deck."""
    orig = set(deck["card_ids"])
    cls = deck["class_id"]
    pool = sorted(
        cid
        for cid in CORE.trainable_ids
        if cid in CORE.cards and CORE.cards[cid]["class_id"] in (0, cls) and cid not in orig
    )
    cards: list[int] = []
    for cid in pool:
        cards.extend([cid] * min(3, len(deck["card_ids"]) - len(cards)))
        if len(cards) >= len(deck["card_ids"]):
            break
    return {**deck, "card_ids": cards}


def strip_volatile_timing(messages: list[dict]) -> list[dict]:
    """Strip wall-clock elapsed_ms from action_ack so deterministic message streams compare byte-for-byte."""
    out = []
    for m in messages:
        if m["type"] == "action_ack":
            m = {k: v for k, v in m.items() if k != "elapsed_ms"}
        out.append(m)
    return out


def keys(value) -> set:
    if isinstance(value, dict):
        return set(value) | set().union(*(keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(v) for v in value)) if value else set()
    return set()


# ---------------------------------------------------------------- hidden info

class HiddenInformation(unittest.TestCase):
    def test_opponent_hidden_cards_never_change_what_a_seat_sees(self):
        """Opponent plays nothing; swapping/reordering its deck must not change one byte (including events & known_hand)."""
        cases = 0
        for i, j, k in [(0, 1, 2), (3, 4, 5), (6, 2, 0), (1, 5, 3)]:
            deck_p, deck_o = FIXTURES[i], FIXTURES[j]
            variants = [
                deck_o,
                substituted(deck_o),
                {**deck_o, "card_ids": deck_o["card_ids"][::-1]},
            ]
            for seed in range(4):
                for p_seat in (0, 1):
                    for first in (0, 1):
                        streams = []
                        for opp in variants:
                            decks = [deck_p, opp] if p_seat == 0 else [opp, deck_p]
                            policies = [None, None]
                            policies[p_seat] = random_policy(seed)
                            policies[1 - p_seat] = passive
                            _, bots = play(decks, seed, first, policies)
                            streams.append(strip_volatile_timing(bots[p_seat].inbox))
                        with self.subTest(decks=(i, j, k), seed=seed, seat=p_seat, first=first):
                            self.assertGreater(len(streams[0]), 5)
                            self.assertEqual(streams[0], streams[1])
                            self.assertEqual(streams[0], streams[2])
                        cases += 1
        self.assertEqual(cases, 64)

    def test_second_mulligan_does_not_depend_on_the_first(self):
        for seed in range(10):
            for first in (0, 1):
                seen = []
                for first_policy in (passive, replace_all):
                    policies = [passive, passive]
                    policies[first] = first_policy
                    _, bots = play([FIXTURES[0], FIXTURES[1]], seed, first, policies)
                    inbox = bots[1 - first].inbox
                    seen.append(next(m for m in inbox if m["type"] == "request_action"))
                with self.subTest(seed=seed, first=first):
                    self.assertEqual(seen[0]["phase"], "mulligan")
                    self.assertEqual(seen[0], seen[1])

    def test_messages_carry_no_engine_internals(self):
        forbidden_keys = {"seed", "entity_id", "hand_hidden", "revealed", "deck_order", "card_public"}
        internal = re.compile(r'"(?:entity|mulligan|choose_one|opt):[^"]*"')
        for n in range(12):
            decks = [FIXTURES[n % 7], FIXTURES[(n + 3) % 7]]
            _, bots = play(decks, 100 + n, n % 2, [random_policy(n), random_policy(n + 50)])
            for bot in bots:
                for m in bot.inbox:
                    text = canonical(m).decode("utf-8")
                    with self.subTest(game=n, type=m["type"]):
                        self.assertIsNone(internal.search(text), text[:200])
                        if m["type"] != "end_game":
                            self.assertFalse(forbidden_keys & keys(m), sorted(forbidden_keys & keys(m)))
                        if m["type"] not in ("action_ack",):
                            self.assertNotIn("option_id", keys(m))
                        if m["type"] == "request_action":
                            opp = m["view"]["players"][1 - bot.seat]
                            self.assertNotIn("hand", opp)
                            for h in m["history"]:
                                if h["seat"] != bot.seat:
                                    self.assertNotIn("replace", h["action"])
                                    self.assertNotIn("label", h["action"])
                                    self.assertNotIn("index", h["action"])
                        if m["type"] in ("request_action", "end_game"):
                            for ev in m["events"]:
                                self.assertIn(ev["kind"], PUBLIC_EVENT_KINDS)
                                if ev["seat"] != bot.seat and ev["kind"] in ("card_drawn", "card_burned", "card_fused"):
                                    self.assertNotIn("card_id", ev)

    def test_public_known_hand_exposes_add_and_bounce_but_hides_unrevealed_copy(self):
        # 1) Public ADD_CARD (10111310 妖精召集令) -> opponent sees added Fairies in known_hand & event
        spec = {
            "seed": 1,
            "turn": 4,
            "me": {"class_id": 1, "pp": 5, "hand": [10111310]},
            "opp": {"class_id": 2, "pp": 5, "hand": [10111310]},
        }
        g = CORE.m.scenario(json.dumps(spec))
        g.set_record_events(True)
        g.drain_events()
        # Before playing, initial deck hand cards are NOT public_known
        v_opp_before = player_view(CORE, g, 1)
        self.assertEqual(v_opp_before["players"][0]["known_hand"], [])
        play_act = next(a for a in g.legal_actions() if CORE.describe(g, a).get("type") == "play")
        g.step(play_act)
        raw_evs = json.loads(g.drain_events())
        v_me = player_view(CORE, g, 0)
        v_opp = player_view(CORE, g, 1)
        self.assertGreater(len(v_opp["players"][0]["known_hand"]), 0)
        self.assertTrue(all(h["public_known"] for h in v_me["hand"]))
        added_for_opp = [p for r in raw_evs if (p := project_event(r, 1)) and p["kind"] == "card_added_to_hand"]
        self.assertTrue(added_for_opp and all("card_id" in e for e in added_for_opp))
        # Verify swb_core.live_view opp.hand stays strictly consistent with opp.known_hand
        raw_live_opp = CORE.live_view(g, 1)["opp"]
        self.assertEqual(raw_live_opp["hand"], [k["card"] for k in raw_live_opp["known_hand"]])

        # 2) Bounce from board (10012310 昆虫的忠告 returns an allied follower to hand -> public_known=True)
        bounce_spec = {
            "seed": 2,
            "turn": 4,
            "me": {
                "class_id": 1, "pp": 5, "hand": [10012310],
                "board": [{"card": 10011110, "atk": 1, "hp": 1}],
            },
            "opp": {
                "class_id": 2, "pp": 5,
                "board": [{"card": 10021110, "atk": 2, "hp": 2}],
            },
        }
        gb = CORE.m.scenario(json.dumps(bounce_spec))
        gb.set_record_events(True)
        gb.drain_events()
        play_bounce = next(a for a in gb.legal_actions() if CORE.describe(gb, a).get("type") == "play")
        gb.step(play_bounce)
        # Resolve target choices (own follower to bounce, then enemy follower if prompted)
        while any(CORE.describe(gb, a).get("type") == "choose" for a in gb.legal_actions()):
            gb.step(gb.legal_actions()[0])
        b_evs = json.loads(gb.drain_events())
        vb_opp = player_view(CORE, gb, 1)
        self.assertTrue(any(k["card_id"] == 10011110 for k in vb_opp["players"][0]["known_hand"]))
        ret_evs = [p for r in b_evs if (p := project_event(r, 1)) and p["kind"] == "card_returned_to_hand"]
        self.assertTrue(ret_evs and ret_evs[0].get("card_id") == 10011110)

        # 3) Unrevealed copy_to_hand (10802310 copies random_enemy_hand with revealed=false) -> hidden from opponent!
        copy_spec = {
            "seed": 3,
            "turn": 5,
            "me": {"class_id": 1, "pp": 5, "hand": [10802310]},
            "opp": {"class_id": 2, "pp": 5, "hand": [10021110]},
        }
        gc = CORE.m.scenario(json.dumps(copy_spec))
        gc.set_record_events(True)
        gc.drain_events()
        play_copy = next(a for a in gc.legal_actions() if CORE.describe(gc, a).get("type") == "play")
        gc.step(play_copy)
        while any(CORE.describe(gc, a).get("type") == "choose" for a in gc.legal_actions()):
            gc.step(gc.legal_actions()[0])
        c_evs = json.loads(gc.drain_events())
        vc_opp = player_view(CORE, gc, 1)
        self.assertEqual(vc_opp["players"][0]["known_hand"], [])
        opp_copy_evs = [p for r in c_evs if (p := project_event(r, 1)) and p["kind"] == "card_added_to_hand"]
        for ev in opp_copy_evs:
            self.assertNotIn("card_id", ev)
        me_copy_evs = [p for r in c_evs if (p := project_event(r, 0)) and p["kind"] == "card_added_to_hand"]
        self.assertTrue(me_copy_evs and all("card_id" in e for e in me_copy_evs))
        raw_copy_live_opp = CORE.live_view(gc, 1)["opp"]
        self.assertEqual(raw_copy_live_opp["hand"], [])
        self.assertEqual(raw_copy_live_opp.get("known_hand", []), [])

    def test_deck_banish_does_not_leak_card_ids_to_opponent(self):
        """Deck banish (10303210 试炼的石板) must never reveal banished deck card_ids to opponent or spectators."""
        opp_streams = []
        for dup_card in (10011110, 10021110):
            spec = {
                "seed": 31,
                "turn": 4,
                "me": {
                    "class_id": 1, "pp": 5, "hand": [10303210],
                    "deck": [dup_card, dup_card, dup_card, 10031110, 10031110],
                },
                "opp": {"class_id": 2, "pp": 5},
            }
            g = CORE.m.scenario(json.dumps(spec))
            g.set_record_events(True)
            g.drain_events()
            play_act = next(a for a in g.legal_actions() if CORE.describe(g, a).get("type") == "play")
            g.step(play_act)
            raw_evs = json.loads(g.drain_events())
            me_banished = [p for r in raw_evs if (p := project_event(r, 0)) and p["kind"] == "card_banished"]
            opp_banished = [p for r in raw_evs if (p := project_event(r, 1)) and p["kind"] == "card_banished"]
            spec_banished = [p for r in raw_evs if (p := project_event(r, None)) and p["kind"] == "card_banished"]
            self.assertGreaterEqual(len(me_banished), 2)
            self.assertTrue(all("card_id" in e and e.get("cause") == "deck" for e in me_banished))
            self.assertEqual(len(opp_banished), len(me_banished))
            self.assertTrue(all("card_id" not in e and e.get("cause") == "deck" for e in opp_banished))
            self.assertTrue(all("card_id" not in e for e in spec_banished))
            opp_streams.append(opp_banished)
        self.assertEqual(opp_streams[0], opp_streams[1])


# ---------------------------------------------------------------- swb-core semantics

class CoreSemantics(unittest.TestCase):
    def test_special_play_modes_and_fusion_semantics(self):
        # Enhance (10632120 cost 3 / enhance_6 cost 6), Accelerate (10844120 cost 8 / accelerate_3 cost 3),
        # Fusion (90071220 过往核心 + 90071210 未来核心) at pp=6; Crystallize (10661110 cost 5 / crystallize_2 cost 2) at pp=4.
        spec = {
            "seed": 10,
            "turn": 8,
            "me": {"class_id": 7, "pp": 6, "hand": [10632120, 10844120, 90071220, 90071210]},
            "opp": {"class_id": 2, "pp": 6},
        }
        g = CORE.m.scenario(json.dumps(spec))
        actions = [own_action(desc, 0, 4) for _, desc in enumerate_actions(CORE, g)]
        enhance = [a for a in actions if a["kind"] == "play_card" and a["card_id"] == 10632120 and a["mode"] != "normal"]
        accel = [a for a in actions if a["kind"] == "play_card" and a["card_id"] == 10844120 and a["mode"] != "normal"]
        fusion = [a for a in actions if a["kind"] == "begin_fusion"]

        self.assertEqual(len(enhance), 1)
        self.assertEqual((enhance[0]["mode"], enhance[0]["mode_type"], enhance[0]["mode_cost"]), ("enhance_6", "enhance", 6))
        self.assertEqual(len(accel), 1)
        self.assertEqual((accel[0]["mode"], accel[0]["mode_type"], accel[0]["mode_cost"]), ("accelerate_3", "accelerate", 3))
        self.assertGreaterEqual(len(fusion), 1)
        self.assertIn(fusion[0]["card_id"], (90071220, 90071210))

        cryst_spec = {
            "seed": 11,
            "turn": 4,
            "me": {"class_id": 6, "pp": 4, "hand": [10661110]},
            "opp": {"class_id": 2, "pp": 4},
        }
        gc = CORE.m.scenario(json.dumps(cryst_spec))
        c_actions = [own_action(desc, 0, 1) for _, desc in enumerate_actions(CORE, gc)]
        cryst = [a for a in c_actions if a["kind"] == "play_card" and a["card_id"] == 10661110 and a["mode"] != "normal"]
        self.assertEqual(len(cryst), 1)
        self.assertEqual((cryst[0]["mode"], cryst[0]["mode_type"], cryst[0]["mode_cost"]), ("crystallize_2", "crystallize", 2))

    def test_graveyard_pagination_unfolding_and_card_ids(self):
        """Unit-test transparent multi-page graveyard unfolding (>16 options) and graveyard card_id projection."""
        class FakeGraveGame:
            def __init__(self, page: int = 0):
                self.page = page

            def clone_game(self):
                return FakeGraveGame(self.page)

            def legal_actions(self):
                if self.page == 0:
                    return list(GRAVEYARD_SLOTS) + [GRAVEYARD_NEXT_PAGE]
                return list(GRAVEYARD_SLOTS)[:4]  # 20 total cards across 2 pages

            def step(self, action: int):
                if action == GRAVEYARD_NEXT_PAGE:
                    self.page += 1

        class FakeCore:
            def describe(self, game: FakeGraveGame, action: int) -> dict:
                idx = game.page * 16 + (action - GRAVEYARD_SLOTS.start)
                return {
                    "type": "choose",
                    "choice_kind": "graveyard",
                    "prompt": "select graveyard",
                    "option_index": idx,
                    "option_count": 20,
                    "option": {
                        "option_id": f"entity:{1000 + idx}",
                        "label": f"Card {idx}",
                        "target": {"zone": "graveyard", "owner": "self", "slot": idx, "card": 10011110 + idx},
                    },
                }

        choices = enumerate_actions(FakeCore(), FakeGraveGame())
        self.assertEqual(len(choices), 20)
        # First 16 options take 1 step; options 16..19 prepend GRAVEYARD_NEXT_PAGE.
        self.assertEqual(choices[0][0], [GRAVEYARD_SLOTS.start])
        self.assertEqual(choices[17][0], [GRAVEYARD_NEXT_PAGE, GRAVEYARD_SLOTS.start + 1])
        opt17 = own_action(choices[17][1], actor=0, hand_size=4)
        self.assertEqual(opt17["kind"], "choose")
        self.assertEqual(opt17["choice_kind"], "graveyard")
        self.assertEqual(opt17["card_id"], 10011110 + 17)
        self.assertEqual(opt17["target"], {"zone": "graveyard", "seat": 0, "slot": 17})

    def test_event_stream_completeness_and_monotonic_seq(self):
        _, bots = play([FIXTURES[0], FIXTURES[1]], 42, 0, [random_policy(1), random_policy(2)])
        seen_kinds = Counter()
        for bot in bots:
            seqs = []
            for m in bot.inbox:
                if m["type"] in ("request_action", "end_game"):
                    for ev in m["events"]:
                        seqs.append(ev["seq"])
                        seen_kinds[ev["kind"]] += 1
            self.assertTrue(seqs)
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(seqs), len(set(seqs)))
        for expected in ("turn_started", "card_drawn", "card_played", "attack_declared", "damage_applied", "game_ended"):
            self.assertGreater(seen_kinds[expected], 0, f"missing event kind: {expected}")


# ---------------------------------------------------------------- referee & time control

class Referee(unittest.TestCase):
    def test_random_games_finish_and_replay(self):
        kinds, phases, statuses = Counter(), Counter(), Counter()
        for n in range(40):
            decks = [FIXTURES[n % 7], FIXTURES[(n * 3 + 1) % 7]]
            trace, bots = play(decks, 1000 + n, n % 2, [random_policy(n), random_policy(~n)], match_id=f"m{n}")
            verify(CORE, trace)
            statuses[trace["result"]["status"]] += 1
            for bot in bots:
                start = next(m for m in bot.inbox if m["type"] == "start_game")
                end = bot.inbox[-1]
                self.assertEqual(end["type"], "end_game")
                self.assertEqual(seed_commitment(start["match_id"], end["seed"]), start["seed_sha256"])
                expected_id = 1
                acks = 0
                for m in bot.inbox:
                    if m["type"] == "request_action":
                        self.assertEqual(m["request_id"], expected_id)
                        self.assertIn("time", m)
                        self.assertIn("events", m)
                        expected_id += 1
                        self.assertTrue(m["options"])
                        self.assertEqual([o["id"] for o in m["options"]], [f"a{i}" for i in range(len(m["options"]))])
                        phases[m["phase"]] += 1
                        kinds.update(o["kind"] for o in m["options"])
                    elif m["type"] == "action_ack":
                        acks += 1
                        self.assertEqual(m["status"], "ok")
                self.assertEqual(acks, expected_id - 1)
        self.assertEqual(statuses["finished"] + statuses["truncated"], 40)
        for kind in ("mulligan", "play_card", "attack", "evolve", "super_evolve", "choose", "end_turn"):
            self.assertIn(kind, kinds)
        print(f"\n  phases={dict(phases)} kinds={dict(kinds)} statuses={dict(statuses)}", file=sys.stderr)

    def test_replay_detects_tampering(self):
        trace, _ = play([FIXTURES[0], FIXTURES[1]], 5, 0, [random_policy(1), random_policy(2)])
        verify(CORE, trace)
        bad = {**trace, "seed": trace["seed"] + 1}
        with self.assertRaises((SystemExit, Exception)):
            verify(CORE, bad)

    def test_time_bank_deduction_and_action_ack(self):
        tc = TimeControl(grace_ms=20, bank_ms=1000, on_timeout="forfeit")
        slow_bot = FuncBot(0, passive, delay_s=0.06)
        fast_bot = FuncBot(1, random_policy(9), delay_s=0.0)
        trace = run_match(CORE, [slow_bot, fast_bot], [FIXTURES[0], FIXTURES[1]], 17, 0, time_control=tc)
        verify(CORE, trace)
        slow_acks = [m for m in slow_bot.inbox if m["type"] == "action_ack"]
        fast_acks = [m for m in fast_bot.inbox if m["type"] == "action_ack"]
        self.assertTrue(slow_acks and fast_acks)
        # Slow bot exceeded grace_ms (20ms) so its bank decreased; fast bot kept full bank.
        self.assertLess(slow_acks[-1]["bank_ms"], 1000)
        self.assertEqual(fast_acks[-1]["bank_ms"], 1000)

    def test_timeout_pass_turn_mode(self):
        tc = TimeControl(grace_ms=20, bank_ms=0, on_timeout="pass_turn")
        stalling = FuncBot(0, passive, delay_s=0.5)  # always times out -> passes turn
        fast = FuncBot(1, random_policy(7), delay_s=0.0)
        trace = run_match(CORE, [stalling, fast], [FIXTURES[0], FIXTURES[1]], 19, 0, time_control=tc)
        verify(CORE, trace)
        self.assertGreater(trace["turn_passes_by_seat"][0], 0)
        self.assertEqual(trace["turn_passes_by_seat"][1], 0)
        fb_acks = [m for m in stalling.inbox if m["type"] == "action_ack"]
        self.assertTrue(fb_acks and all(a["status"] == "timeout_pass" for a in fb_acks))

    def test_timeout_pass_turn_skips_rest_of_turn_after_choice_timeout(self):
        """Timing out mid-turn during awaiting_choice resolves the choice and immediately auto-ends that turn."""
        tc = TimeControl(grace_ms=20, bank_ms=0, on_timeout="pass_turn")
        timed_out_once = {"done": False, "turn": None}

        class ChoiceTimeoutBot(FuncBot):
            def send(self, message, *, reply=False, timeout_ms=None):
                if message["type"] == "request_action" and message["phase"] == "awaiting_choice" and not timed_out_once["done"]:
                    timed_out_once["done"] = True
                    timed_out_once["turn"] = message["turn"]
                    self.inbox.append(message)
                    raise BotError(self.seat, "timeout", "request_action")
                return super().send(message, reply=reply, timeout_ms=timeout_ms)

        # Pick a seed/deck pair where seat 0 triggers an awaiting_choice early; try a few seeds deterministically.
        triggered = False
        for s in range(1, 20):
            timed_out_once["done"] = False
            timed_out_once["turn"] = None
            b0 = ChoiceTimeoutBot(0, random_policy(s))
            b1 = FuncBot(1, random_policy(s + 100))
            trace = run_match(CORE, [b0, b1], [FIXTURES[0], FIXTURES[1]], s, 0, time_control=tc)
            verify(CORE, trace)
            if timed_out_once["done"]:
                triggered = True
                t_out = timed_out_once["turn"]
                # After timing out on turn t_out, seat 0 must NOT receive any more request_action on that same turn!
                reqs_same_turn = [
                    m for m in b0.inbox
                    if m["type"] == "request_action" and m["turn"] == t_out and m["phase"] != "mulligan"
                ]
                # The last request on t_out must be the awaiting_choice that timed out (no follow-up main request).
                self.assertEqual(reqs_same_turn[-1]["phase"], "awaiting_choice")
                break
        self.assertTrue(triggered, "expected at least one seed to hit awaiting_choice")

    def test_series_seeds_are_independent_by_default_and_disclosed_on_shutdown(self):
        b0 = FuncBot(0, random_policy(1))
        b1 = FuncBot(1, random_policy(2))
        series = run_series(
            CORE, [b0, b1], [FIXTURES[0], FIXTURES[1]],
            games=3, base_seed=None, first_seat=0, swap_seats=True,
            time_control=TimeControl(grace_ms=2000, bank_ms=5000),
        )
        self.assertEqual(series["games"], 6)
        all_seeds = [t["seed"] for t in series["traces"]]
        # Default swap_seats MUST give every game an independent CSPRNG seed (no duplicate deal leak!)
        self.assertEqual(len(set(all_seeds)), 6)
        for t in series["traces"]:
            self.assertEqual(t["decks"], [FIXTURES[0], FIXTURES[1]])

        # Every end_game during the series must withhold `seed` (seed_deferred=True);
        # `shutdown` discloses all seeds and every seed matches its start_game commitment.
        for bot in (b0, b1):
            starts = {m["match_id"]: m for m in bot.inbox if m["type"] == "start_game"}
            ends = [m for m in bot.inbox if m["type"] == "end_game"]
            self.assertEqual(len(ends), 6)
            for end in ends:
                self.assertNotIn("seed", end)
                self.assertTrue(end.get("seed_deferred"))
            own_decks = {tuple(m["own_deck"]) for m in starts.values()}
            self.assertEqual(len(own_decks), 2)
            shutdown = bot.inbox[-1]
            self.assertEqual(shutdown["type"], "shutdown")
            disclosed = {entry["match_id"]: entry["seed"] for entry in shutdown["seeds"]}
            self.assertEqual(set(disclosed), set(starts))
            for mid, s in disclosed.items():
                self.assertEqual(seed_commitment(mid, s), starts[mid]["seed_sha256"])

        # Explicit opt-in duplicate_seeds=True (trusted offline benchmark only) pairs same seed across mirror games.
        b2 = FuncBot(0, random_policy(3))
        b3 = FuncBot(1, random_policy(4))
        dup = run_series(
            CORE, [b2, b3], [FIXTURES[0], FIXTURES[1]],
            games=2, base_seed=1234, first_seat=0, swap_seats=True, duplicate_seeds=True,
            time_control=TimeControl(grace_ms=2000, bank_ms=5000),
        )
        self.assertEqual(dup["traces"][0]["seed"], dup["traces"][1]["seed"])
        self.assertEqual(dup["traces"][2]["seed"], dup["traces"][3]["seed"])
        self.assertNotEqual(dup["traces"][0]["seed"], dup["traces"][2]["seed"])

    def test_series_discloses_seed_even_when_game_errors_mid_series(self):
        """If a bot errors on game 2 of a series, shutdown.seeds must still disclose game 2's seed."""
        def fail_on_second_game(m: dict) -> dict:
            if m["match_id"].startswith("g1-"):
                return {"id": "a999"}  # illegal_action on game 2
            return random_policy(1)(m)

        b0 = FuncBot(0, fail_on_second_game)
        b1 = FuncBot(1, random_policy(2))
        with self.assertRaises(BotError) as raised:
            run_series(
                CORE, [b0, b1], [FIXTURES[0], FIXTURES[1]],
                games=2, first_seat=0, swap_seats=False,
                time_control=TimeControl(grace_ms=2000, bank_ms=5000),
            )
        self.assertEqual(raised.exception.code, "illegal_action")
        # Surviving bot (b1) must receive seeds for BOTH g0 and errored g1 in shutdown.seeds.
        starts = {m["match_id"]: m for m in b1.inbox if m["type"] == "start_game"}
        self.assertEqual(len(starts), 2)
        shutdown = b1.inbox[-1]
        self.assertEqual(shutdown["type"], "shutdown")
        disclosed = {entry["match_id"]: entry["seed"] for entry in shutdown["seeds"]}
        self.assertEqual(set(disclosed), set(starts))
        for mid, s in disclosed.items():
            self.assertEqual(seed_commitment(mid, s), starts[mid]["seed_sha256"])


# ---------------------------------------------------------------- stdio & multi-game transport

BOT = """
import json, sys, time
behavior = sys.argv[1]
match_id = None
for line in sys.stdin:
    m = json.loads(line)
    t = m['type']
    if t == 'hello':
        version = '9.9' if behavior == 'version' else m['version']
        print(json.dumps({'type': 'ready', 'version': version, 'profile': m['profile']}), flush=True)
        if behavior == 'hang_no_read':
            time.sleep(60)
            break
    elif t == 'start_game':
        match_id = m['match_id']
    elif t == 'request_action':
        if behavior == 'timeout':
            time.sleep(30)
        if behavior == 'slow_once' and m['request_id'] == 1:
            time.sleep(1.2)
        if behavior == 'eof':
            break
        if behavior == 'garbage':
            print('not json', flush=True)
            continue
        print(json.dumps({
            'type': 'action',
            'match_id': 'other' if behavior == 'match' else match_id,
            'request_id': m['request_id'] - int(behavior == 'stale'),
            'option_id': 'a999' if behavior == 'illegal' else m['options'][0]['id'],
        }), flush=True)
    elif t == 'shutdown':
        break
"""


class Transport(unittest.TestCase):
    def assert_bot_error(self, behavior: str, code: str):
        bots = []
        for seat, mode in enumerate((behavior, "ok")):
            bot = StdioBot([sys.executable, "-u", "-c", BOT, mode], seat, 750)
            self.addCleanup(bot.close)
            bots.append(bot)
        with self.assertRaises(BotError) as raised:
            run_match(CORE, bots, [FIXTURES[0], FIXTURES[1]], 7, 0)
        self.assertEqual((raised.exception.seat, raised.exception.code), (0, code))

    def test_bad_version(self):
        self.assert_bot_error("version", "incompatible")

    def test_stale_request(self):
        self.assert_bot_error("stale", "invalid_reply")

    def test_wrong_match(self):
        self.assert_bot_error("match", "invalid_reply")

    def test_illegal_option(self):
        self.assert_bot_error("illegal", "illegal_action")

    def test_garbage_frame(self):
        self.assert_bot_error("garbage", "invalid_frame")

    def test_response_timeout(self):
        self.assert_bot_error("timeout", "timeout")

    def test_bot_exit(self):
        self.assert_bot_error("eof", "io")

    def test_stdio_game_completes(self):
        bots = []
        for seat in (0, 1):
            bot = StdioBot([sys.executable, "-u", "-c", BOT, "ok"], seat, 2000)
            self.addCleanup(bot.close)
            bots.append(bot)
        trace = run_match(CORE, bots, [FIXTURES[2], FIXTURES[3]], 11, 1)
        verify(CORE, trace)

    def test_stdio_pass_turn_survives_slow_late_reply(self):
        """A Stdio bot stalling 1.2s (> grace_ms) on request 1 must pass turn cleanly without ack timeout or invalid_reply."""
        b0 = StdioBot([sys.executable, "-u", "-c", BOT, "slow_once"], 0, 2000)
        b1 = StdioBot([sys.executable, "-u", "-c", BOT, "ok"], 1, 2000)
        self.addCleanup(b0.close)
        self.addCleanup(b1.close)
        tc = TimeControl(grace_ms=150, bank_ms=0, on_timeout="pass_turn")
        trace = run_match(CORE, [b0, b1], [FIXTURES[0], FIXTURES[1]], 23, 0, time_control=tc)
        verify(CORE, trace)
        self.assertGreaterEqual(trace["turn_passes_by_seat"][0], 1)
        self.assertEqual(trace["turn_passes_by_seat"][1], 0)

    def test_stdio_hung_bot_not_reading_stdin_never_deadlocks_referee(self):
        """Under pass_turn mode, a bot that stops reading stdin completely must fail fast via write timeout, never hang."""
        b0 = StdioBot([sys.executable, "-u", "-c", BOT, "hang_no_read"], 0, 500, write_timeout_ms=300)
        b1 = StdioBot([sys.executable, "-u", "-c", BOT, "ok"], 1, 500, write_timeout_ms=300)
        self.addCleanup(b0.close)
        self.addCleanup(b1.close)
        tc = TimeControl(grace_ms=40, bank_ms=0, on_timeout="pass_turn")
        t0 = time.perf_counter()
        with self.assertRaises(BotError) as raised:
            run_match(CORE, [b0, b1], [FIXTURES[0], FIXTURES[1]], 29, 0, time_control=tc)
        elapsed = time.perf_counter() - t0
        self.assertEqual((raised.exception.seat, raised.exception.code), (0, "io"))
        self.assertLess(elapsed, 5.0, f"referee hung for {elapsed:.2f}s on non-reading bot")

    def test_persistent_multi_game_series_with_seat_swap(self):
        """One pair of persistent Stdio processes (Python + Node.js) plays 4 games without restarting."""
        b0 = StdioBot([sys.executable, "-B", str(HERE.parent / "bots" / "random_bot.py"), "123"], 0, 3000)
        b1 = StdioBot(["node", str(HERE.parent / "bots" / "rule_bot.mjs")], 1, 3000)
        self.addCleanup(b0.close)
        self.addCleanup(b1.close)
        series = run_series(
            CORE, [b0, b1], [FIXTURES[0], FIXTURES[1]],
            games=2, base_seed=55, first_seat=0, swap_seats=True,
            time_control=TimeControl(grace_ms=3000, bank_ms=10000),
        )
        self.assertEqual(series["games"], 4)
        self.assertEqual(sum(series["wins_by_bot"]) + series["draws_or_truncated"], 4)
        for trace in series["traces"]:
            verify(CORE, trace)

    def test_frame_rules(self):
        self.assertEqual(read_object(io.BytesIO(b'{"type":"ready"}\r\n')), {"type": "ready"})
        for wire in (b'{}', b'[]\n', b'{"x":NaN}\n', b'{"x":0,"x":1}\n', b' ' * MAX_LINE + b'{}\n'):
            with self.subTest(wire=wire[:32]), self.assertRaises(ValueError):
                read_object(io.BytesIO(wire))


# ---------------------------------------------------------------- WebSocket arena e2e

class WebSocketArena(unittest.TestCase):
    def test_websocket_play_auth_series_and_spectate(self):
        from websockets.asyncio import client as ws_client
        from websockets.exceptions import InvalidStatus

        async def scenario():
            arena = ArenaServer(
                CORE,
                [FIXTURES[0], FIXTURES[2]],
                time_control=TimeControl(grace_ms=3000, bank_ms=10000),
                games=1,
                swap_seats=True,
                seed=77,
                allow_fixed_seed=True,
                token="secret-token",
                verify_traces=True,
            )
            await arena.start("127.0.0.1", 0)
            port = arena.port
            try:
                # 1) Unauthorized bot must be rejected with HTTP 401
                with self.assertRaises(InvalidStatus) as rejected:
                    async with ws_client.connect(f"ws://127.0.0.1:{port}/ws/play"):
                        pass
                self.assertEqual(rejected.exception.response.status_code, 401)

                # 2) Live spectator connects (public, no hidden hands/decks)
                spec_msgs: list[dict] = []

                async def watch():
                    async with ws_client.connect(f"ws://127.0.0.1:{port}/ws/spectate") as ws:
                        async for raw in ws:
                            msg = json.loads(raw)
                            spec_msgs.append(msg)
                            if sum(1 for x in spec_msgs if x["type"] == "spectate_end") >= 2:
                                break

                spec_task = asyncio.create_task(watch())
                await asyncio.sleep(0.05)

                # 3) Two remote WebSocket bots play a 2-game swapped-seat series
                r0, r1 = await asyncio.gather(
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?seat=0", make_policy("random", 1), token="secret-token"),
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?seat=1", make_policy("rule", 2), token="secret-token"),
                )
                await asyncio.wait_for(spec_task, timeout=5.0)
                return arena.completed_traces, r0, r1, spec_msgs
            finally:
                await arena.close()

        traces, r0, r1, spec_msgs = asyncio.run(scenario())
        self.assertEqual(len(traces), 2)
        self.assertEqual(len(r0), 2)
        self.assertEqual(len(r1), 2)
        self.assertEqual(spec_msgs[0]["type"], "spectate_hello")
        self.assertEqual(sum(1 for m in spec_msgs if m["type"] == "spectate_start"), 2)
        self.assertGreater(sum(1 for m in spec_msgs if m["type"] == "spectate_update"), 10)
        self.assertEqual(sum(1 for m in spec_msgs if m["type"] == "spectate_end"), 2)
        # Spectator view must NEVER contain hidden hand/deck/seed fields.
        for m in spec_msgs:
            self.assertFalse({"hand", "deck", "deck_list", "seed", "own_deck"} & keys(m))

    def test_websocket_validate_via_stdio_bridge(self):
        async def scenario():
            arena = ArenaServer(
                CORE,
                [FIXTURES[1], FIXTURES[3]],
                time_control=TimeControl(grace_ms=3000, bank_ms=10000),
                seed=88,
                allow_fixed_seed=True,
                token="val-token",
                verify_traces=True,
            )
            await arena.start("127.0.0.1", 0)
            port = arena.port
            try:
                summary = await ws_bridge(
                    f"ws://127.0.0.1:{port}/ws/validate",
                    ["node", str(HERE.parent / "bots" / "rule_bot.mjs")],
                    token="val-token",
                )
                return summary, arena.completed_traces
            finally:
                await arena.close()

        summary, traces = asyncio.run(scenario())
        self.assertEqual(len(traces), 1)
        verdict = next(m for m in summary if m["type"] == "validation_result")
        self.assertTrue(verdict["passed"], verdict)
        self.assertEqual(verdict["fallbacks"], 0)
        self.assertGreater(verdict["requests"], 0)

    def test_websocket_arena_forbids_fixed_seed_by_default(self):
        with self.assertRaises(ValueError):
            ArenaServer(CORE, [FIXTURES[0], FIXTURES[1]], seed=42)

    def test_websocket_fallback_discards_late_reply(self):
        """A WS bot replying 200ms past deadline on request 1 must have its late frame discarded cleanly."""
        from websockets.asyncio import client as ws_client

        async def slow_ws_bot(url: str) -> list[dict]:
            results = []
            match_id = None
            async with ws_client.connect(url) as ws:
                async for raw in ws:
                    m = json.loads(raw)
                    t = m["type"]
                    if t == "hello":
                        await ws.send(json.dumps({"type": "ready", "version": m["version"], "profile": m["profile"]}))
                    elif t == "start_game":
                        match_id = m["match_id"]
                    elif t == "request_action":
                        if m["request_id"] == 1:
                            await asyncio.sleep(0.35)  # 200ms past 150ms deadline, still sends stale reply!
                        await ws.send(json.dumps({
                            "type": "action",
                            "match_id": match_id,
                            "request_id": m["request_id"],
                            "option_id": m["options"][0]["id"],
                        }))
                    elif t == "end_game":
                        results.append(m)
                    elif t == "shutdown":
                        break
            return results

        async def scenario():
            arena = ArenaServer(
                CORE,
                [FIXTURES[0], FIXTURES[1]],
                time_control=TimeControl(grace_ms=150, bank_ms=0, on_timeout="fallback"),
                verify_traces=True,
            )
            await arena.start("127.0.0.1", 0)
            port = arena.port
            try:
                r0, r1 = await asyncio.gather(
                    slow_ws_bot(f"ws://127.0.0.1:{port}/ws/play?seat=0"),
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?seat=1", make_policy("rule", 1)),
                )
                return arena.completed_traces, r0, r1
            finally:
                await arena.close()

        traces, r0, r1 = asyncio.run(scenario())
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["result"]["status"], "finished")
        self.assertGreaterEqual(traces[0]["fallbacks_by_seat"][0], 1)
        self.assertEqual(len(r0), 1)
        self.assertEqual(len(r1), 1)

    def test_websocket_waiting_disconnect_is_evicted_from_queue(self):
        """A waiting bot that disconnects must be removed so the next two bots pair cleanly."""
        from websockets.asyncio import client as ws_client

        async def scenario():
            arena = ArenaServer(
                CORE,
                [FIXTURES[0], FIXTURES[1]],
                time_control=TimeControl(grace_ms=3000, bank_ms=10000),
                verify_traces=True,
            )
            await arena.start("127.0.0.1", 0)
            port = arena.port
            try:
                # Bot A connects and immediately drops while waiting
                async with ws_client.connect(f"ws://127.0.0.1:{port}/ws/play"):
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.05)

                # Bot B and Bot C connect and must pair with each other cleanly
                r0, r1 = await asyncio.gather(
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play", make_policy("random", 3)),
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play", make_policy("rule", 4)),
                )
                return arena.completed_traces, r0, r1
            finally:
                await arena.close()

        traces, r0, r1 = asyncio.run(scenario())
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["result"]["status"], "finished")
        self.assertEqual(len(r0), 1)
        self.assertEqual(len(r1), 1)


# ---------------------------------------------------------------- rotation & unlimited formats

class Formats(unittest.TestCase):
    def test_rotation_and_unlimited_deck_validation_and_match(self):
        rot = CORE.format_spec("rotation")
        unl = CORE.format_spec("unlimited")
        self.assertEqual(rot.format, "rotation")
        self.assertEqual(unl.format, "unlimited")
        self.assertNotEqual(rot.card_pool_sha256, unl.card_pool_sha256)
        self.assertEqual(rot.allowed_sets, (10000, 10005, 10006, 10007, 10008, 10009, 10010))
        self.assertTrue(set(rot.allowed_sets).issubset(set(unl.allowed_sets)))

        # Fixture 0 uses older sets (10003/10004): valid in unlimited, rejected in rotation.
        CORE.validate_deck(FIXTURES[0], unl)
        with self.assertRaises(ValueError):
            CORE.validate_deck(FIXTURES[0], rot)

        # Sample rotation decks pass rotation validation and play a full verified rotation match.
        rot_decks = CORE.sample_format_decks(rot, classes=(4, 1))
        b0 = FuncBot(0, random_policy(11))
        b1 = FuncBot(1, random_policy(22))
        trace = run_match(CORE, [b0, b1], rot_decks, 303, 0, format_spec=rot)
        verify(CORE, trace)
        self.assertEqual(trace["format"], "rotation")
        self.assertEqual(trace["format_spec"]["card_pool_sha256"], rot.card_pool_sha256)
        self.assertEqual(b0.inbox[0]["format"], "rotation")
        self.assertEqual(b0.inbox[1]["format"], "rotation")

        # Extra allowed reprinted card (10131320 from set 10001) & restricted/banned cards.
        rot_reprint = CORE.format_spec("rotation", extra_allowed_cards=[10131320])
        rune_base = CORE.sample_format_decks(rot, classes=(3, 1))[0]
        with_reprint = {**rune_base, "card_ids": [10131320] + rune_base["card_ids"][1:]}
        with self.assertRaises(ValueError):
            CORE.validate_deck(with_reprint, rot)
        CORE.validate_deck(with_reprint, rot_reprint)

        limited_card = rot_decks[0]["card_ids"][0]
        rot_limited = CORE.format_spec("rotation", restricted_cards={limited_card: 1})
        with self.assertRaises(ValueError):
            CORE.validate_deck(rot_decks[0], rot_limited)

        # Wrong deck size, >3 copies, non-collectible token, and bool type spoofing rejected.
        with self.assertRaises(ValueError):
            CORE.validate_deck({**rot_decks[0], "card_ids": rot_decks[0]["card_ids"][:39]}, rot)
        with self.assertRaises(ValueError):
            CORE.validate_deck({**rot_decks[0], "card_ids": [limited_card] * 4 + rot_decks[0]["card_ids"][4:]}, rot)
        token_id = next(cid for cid, c in CORE.cards.items() if not c["is_collectible"])
        with self.assertRaises(ValueError):
            CORE.validate_deck({**rot_decks[0], "card_ids": [token_id] + rot_decks[0]["card_ids"][1:]}, unl)
        with self.assertRaises(ValueError):
            CORE.validate_deck({**rot_decks[0], "class_id": True}, rot)
        with self.assertRaises(ValueError):
            CORE.validate_deck({**rot_decks[0], "card_ids": [True] + rot_decks[0]["card_ids"][1:]}, rot)

    def test_catalog_unruled_exclusions_and_validation_hardening(self):
        """Unruled catalog exclusions (e.g. 10233310 帕梅拉的舞蹈) must be banned by default in all formats."""
        self.assertIn(10233310, CORE.excluded_cards)
        unl = CORE.format_spec("unlimited")
        rot = CORE.format_spec("rotation")
        self.assertEqual(unl.restricted_map().get(10233310), 0)
        self.assertEqual(rot.restricted_map().get(10233310), 0)

        # Even in unlimited (where set 10002 is otherwise legal) and even if passed in extra_allowed_cards
        # or overridden in restricted_cards, 10233310 stays rejected while exclude_unruled=True!
        rune_unl = CORE.sample_format_decks(unl, classes=(3, 1))[0]
        self.assertNotIn(10233310, rune_unl["card_ids"])
        with_pamela = {**rune_unl, "card_ids": [10233310] + rune_unl["card_ids"][1:]}
        with self.assertRaises(ValueError) as err:
            CORE.validate_deck(with_pamela, unl)
        self.assertIn("SWB-RULING-SET-STATS-TEMP-001", str(err.exception))

        unl_attempt_override = CORE.format_spec("unlimited", restricted_cards={10233310: 3}, extra_allowed_cards=[10233310])
        self.assertEqual(unl_attempt_override.restricted_map().get(10233310), 0)
        with self.assertRaises(ValueError):
            CORE.validate_deck(with_pamela, unl_attempt_override)

        # Explicit audit opt-out (`exclude_unruled=False`) still allows ruling-audit fixtures to load it.
        unl_audit = CORE.format_spec("unlimited", exclude_unruled=False)
        self.assertNotIn(10233310, unl_audit.restricted_map())
        CORE.validate_deck(with_pamela, unl_audit)

        # FormatSpec argument hardening: reject tokens in extra_allowed_cards & invalid restricted limits.
        token_id = next(cid for cid, c in CORE.cards.items() if not c["is_collectible"])
        with self.assertRaises(ValueError):
            CORE.format_spec("rotation", extra_allowed_cards=[token_id])
        with self.assertRaises(ValueError):
            CORE.format_spec("unlimited", restricted_cards={rune_unl["card_ids"][0]: -1})
        with self.assertRaises(ValueError):
            CORE.format_spec("unlimited", restricted_cards={rune_unl["card_ids"][0]: 4})

        # Tampering with trace format / format_spec must fail verify().
        trace, _ = play([FIXTURES[0], FIXTURES[1]], 15, 0, [random_policy(1), random_policy(2)])
        verify(CORE, trace)
        with self.assertRaises(SystemExit):
            verify(CORE, {**trace, "format": "rotation"})
        tampered_fs = {**trace["format_spec"], "restricted_cards": {}}
        with self.assertRaises(SystemExit):
            verify(CORE, {**trace, "format_spec": tampered_fs})

    def test_card_pool_hash_mismatch_rejected_at_handshake(self):
        class PinnedPoolBot(FuncBot):
            def send(self, message, *, reply=False, timeout_ms=None):
                if message["type"] == "hello":
                    return {
                        "type": "ready",
                        "version": message["version"],
                        "profile": message["profile"],
                        "format": message["format"],
                        "card_pool_sha256": "0" * 64,
                    }
                return super().send(message, reply=reply, timeout_ms=timeout_ms)

        with self.assertRaises(BotError) as raised:
            run_match(
                CORE,
                [PinnedPoolBot(0, random_policy(1)), FuncBot(1, random_policy(2))],
                [FIXTURES[0], FIXTURES[1]],
                7,
                0,
                format_spec=CORE.format_spec("unlimited"),
            )
        self.assertEqual((raised.exception.seat, raised.exception.code), (0, "incompatible"))

    def test_format_mismatch_rejected_at_handshake(self):
        class RotationOnlyBot(FuncBot):
            def send(self, message, *, reply=False, timeout_ms=None):
                if message["type"] == "hello":
                    return {"type": "ready", "version": message["version"], "profile": message["profile"], "format": "rotation"}
                return super().send(message, reply=reply, timeout_ms=timeout_ms)

        with self.assertRaises(BotError) as raised:
            run_match(
                CORE,
                [RotationOnlyBot(0, random_policy(1)), FuncBot(1, random_policy(2))],
                [FIXTURES[0], FIXTURES[1]],
                7,
                0,
                format_spec=CORE.format_spec("unlimited"),
            )
        self.assertEqual((raised.exception.seat, raised.exception.code), (0, "incompatible"))

    def test_websocket_rotation_and_unlimited_rooms_are_isolated(self):
        from websockets.asyncio import client as ws_client
        from websockets.exceptions import ConnectionClosedError

        async def scenario():
            arena = ArenaServer(
                CORE,
                time_control=TimeControl(grace_ms=3000, bank_ms=10000),
                verify_traces=True,
            )
            await arena.start("127.0.0.1", 0)
            port = arena.port
            try:
                # Invalid format room is rejected cleanly with close code 1008.
                with self.assertRaises(ConnectionClosedError) as closed:
                    async with ws_client.connect(f"ws://127.0.0.1:{port}/ws/play?format=legacy_bogus") as ws:
                        await ws.recv()
                self.assertEqual(closed.exception.rcvd.code, 1008)

                # Spectator subscribed ONLY to rotation must see rotation game and ZERO unlimited events.
                rot_spec_msgs: list[dict] = []

                async def watch_rot():
                    async with ws_client.connect(f"ws://127.0.0.1:{port}/ws/spectate?format=rotation") as ws:
                        async for raw in ws:
                            msg = json.loads(raw)
                            rot_spec_msgs.append(msg)
                            if msg["type"] == "spectate_end":
                                break

                spec_task = asyncio.create_task(watch_rot())
                await asyncio.sleep(0.05)

                # Launch 2 rotation bots + 2 unlimited bots simultaneously; rooms must stay strictly isolated.
                r_rot0, r_rot1, r_unl0, r_unl1 = await asyncio.gather(
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?format=rotation&seat=0", make_policy("random", 1)),
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?format=rotation&seat=1", make_policy("rule", 2)),
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?format=unlimited&seat=0", make_policy("random", 3)),
                    run_ws_bot(f"ws://127.0.0.1:{port}/ws/play?format=unlimited&seat=1", make_policy("rule", 4)),
                )
                await asyncio.wait_for(spec_task, timeout=5.0)
                return arena.completed_traces, rot_spec_msgs
            finally:
                await arena.close()

        traces, rot_spec_msgs = asyncio.run(scenario())
        self.assertEqual(len(traces), 2)
        formats_played = sorted(t["format"] for t in traces)
        self.assertEqual(formats_played, ["rotation", "unlimited"])
        starts = [m for m in rot_spec_msgs if m["type"] == "spectate_start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["format"], "rotation")


if __name__ == "__main__":
    unittest.main()
