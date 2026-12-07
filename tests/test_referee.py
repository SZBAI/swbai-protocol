"""SWBAI 0.2 conformance tests for the reference referee.

Needs a built swb-core: set SWB_CORE to its checkout (default ../../swb-core).
Run: python -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import os
import random
import re
import sys
import unittest
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from swbai_referee import (  # noqa: E402
    MAX_LINE, BotError, Core, StdioBot, canonical, read_object, run_match, seed_commitment, verify,
)

CORE = Core(Path(os.environ.get("SWB_CORE", HERE.parent.parent / "swb-core")))
FIXTURES = CORE.fixture_decks()


class FuncBot:
    """In-process bot: same message path as a stdio bot, minus the pipe."""

    def __init__(self, seat: int, policy, timeout_ms: int = 1000):
        self.seat = seat
        self.policy = policy
        self.timeout_ms = timeout_ms
        self.inbox: list[dict] = []

    def send(self, message: dict, *, reply: bool = False):
        data = canonical(message) + b"\n"
        assert len(data) <= MAX_LINE, "frame too long"
        message = json.loads(data)
        self.inbox.append(message)
        if message["type"] == "hello":
            return {"type": "ready", "version": message["version"], "profile": message["profile"]}
        if message["type"] == "request_action":
            choice = self.policy(message)
            return {"type": "action", "match_id": message["match_id"], "request_id": message["request_id"],
                    "option_id": choice["id"]}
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


def play(decks, seed, first_seat, policies, match_id="test"):
    bots = [FuncBot(s, p) for s, p in enumerate(policies)]
    trace = run_match(CORE, bots, decks, seed, first_seat, match_id=match_id)
    return trace, bots


def substituted(deck: dict, donor: dict) -> dict:
    """Same class and size, every card swapped for a card the original deck does not contain."""
    pool = [c for c in donor["card_ids"] if c not in set(deck["card_ids"])]
    return {**deck, "card_ids": [pool[i % len(pool)] for i in range(len(deck["card_ids"]))]}


class HiddenInformation(unittest.TestCase):
    def test_opponent_hidden_cards_never_change_what_a_seat_sees(self):
        """Opponent plays nothing; swapping or reordering its whole deck must not change one byte for the other seat."""
        cases = 0
        for i, j, k in [(0, 1, 2), (3, 4, 5), (6, 2, 0), (1, 5, 3)]:
            deck_p, deck_o = FIXTURES[i], FIXTURES[j]
            variants = [deck_o, substituted(deck_o, FIXTURES[k]),
                        {**deck_o, "card_ids": deck_o["card_ids"][::-1]}]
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
                            streams.append(bots[p_seat].inbox)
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
        forbidden_keys = {"seed", "entity_id", "option_id", "hand_hidden", "revealed", "deck_order"}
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
                        if m["type"] == "request_action":
                            opp = m["view"]["players"][1 - bot.seat]
                            self.assertNotIn("hand", opp)
                            for h in m["history"]:
                                if h["seat"] != bot.seat:
                                    self.assertNotIn("replace", h["action"])
                                    self.assertNotIn("label", h["action"])
                                    self.assertNotIn("index", h["action"])


def keys(value) -> set:
    if isinstance(value, dict):
        return set(value) | set().union(*(keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(v) for v in value)) if value else set()
    return set()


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
                for m in bot.inbox:
                    if m["type"] != "request_action":
                        continue
                    self.assertEqual(m["request_id"], expected_id)
                    expected_id += 1
                    self.assertTrue(m["options"])
                    self.assertEqual([o["id"] for o in m["options"]], [f"a{i}" for i in range(len(m["options"]))])
                    phases[m["phase"]] += 1
                    kinds.update(o["kind"] for o in m["options"])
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


BOT = """
import json, sys, time
behavior = sys.argv[1]
match_id = None
for line in sys.stdin:
    m = json.loads(line)
    if m['type'] == 'hello':
        version = '9.9' if behavior == 'version' else m['version']
        print(json.dumps({'type': 'ready', 'version': version, 'profile': m['profile']}), flush=True)
    elif m['type'] == 'start_game':
        match_id = m['match_id']
    elif m['type'] == 'request_action':
        if behavior == 'timeout':
            time.sleep(30)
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
    elif m['type'] == 'end_game':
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

    def test_frame_rules(self):
        self.assertEqual(read_object(io.BytesIO(b'{"type":"ready"}\r\n')), {"type": "ready"})
        for wire in (b'{}', b'[]\n', b'{"x":NaN}\n', b'{"x":0,"x":1}\n', b' ' * MAX_LINE + b'{}\n'):
            with self.subTest(wire=wire[:32]), self.assertRaises(ValueError):
                read_object(io.BytesIO(wire))


if __name__ == "__main__":
    unittest.main()
