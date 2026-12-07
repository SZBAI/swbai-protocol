"""SWBAI 0.2 reference referee on top of swb-core.

Runs two bots (local processes speaking JSONL on stdin/stdout) against each
other, with swb-core as the only rules authority. Every message a bot gets is
projected for its seat: see SPEC.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter
from uuid import uuid4

VERSION = "0.2"
PROFILE = "constructed-closed-v2"
MAX_LINE = 65536

# action-112-v2 layout (swb-core src/env.rs).
GRAVEYARD_PREV_PAGE = 61
GRAVEYARD_NEXT_PAGE = 62
GRAVEYARD_SLOTS = range(63, 79)


# ---------------------------------------------------------------- core

class Core:
    """A loaded swb-core build plus the identifiers of its rule data."""

    def __init__(self, root: Path):
        root = Path(root).resolve()
        sys.path.insert(0, str(root / "python"))
        import swb_core  # noqa: PLC0415

        self.m = swb_core
        self.root = root
        _, _, digest = swb_core.load_bundle(str(root / "data" / "bundle.json"))

        def file_hash(path: Path) -> str:
            with path.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()

        commit = "unknown"
        try:
            commit = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                                    text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            pass
        self.ruleset = {
            "ruleset_id": f"swb-core@{commit}",
            "bundle_sha256": file_hash(root / "data" / "bundle.json"),
            "bundle_digest": digest,
            "card_catalog_sha256": file_hash(root / "data" / "catalog.json"),
        }

    def fixture_decks(self) -> list[dict]:
        with (self.root / "data" / "decks" / "fixtures.json").open(encoding="utf-8") as f:
            return json.load(f)

    def new_game(self, decks: list[dict], seed: int, first_seat: int):
        a, b = decks
        return self.m.new_game(a["card_ids"], a["class_id"], b["card_ids"], b["class_id"], seed, first_seat)

    def describe(self, game, action: int) -> dict:
        return json.loads(self.m.describe_action(game, action))

    def live_view(self, game, seat: int) -> dict:
        return json.loads(self.m.live_view(game, seat, 0))


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def state_hash(game) -> str:
    return hashlib.sha256(game.fingerprint().encode("utf-8")).hexdigest()


def seed_commitment(match_id: str, seed: int) -> str:
    return hashlib.sha256(f"swbai-{VERSION}:{match_id}:{seed}".encode()).hexdigest()


# ---------------------------------------------------------------- projection

def enumerate_actions(core: Core, game) -> list[tuple[list[int], dict]]:
    """Logical actions as (a112 steps, describe_action) pairs; graveyard pages unfolded."""
    legal = game.legal_actions()
    if GRAVEYARD_NEXT_PAGE in legal or any(a in GRAVEYARD_SLOTS for a in legal):
        if GRAVEYARD_PREV_PAGE in legal:
            raise RuntimeError("graveyard choice did not start on its first page")
        out, prefix, probe = [], [], game.clone_game()
        while True:
            page = probe.legal_actions()
            out += [(prefix + [a], core.describe(probe, a)) for a in page if a in GRAVEYARD_SLOTS]
            if GRAVEYARD_NEXT_PAGE not in page:
                return out
            probe.step(GRAVEYARD_NEXT_PAGE)
            prefix = prefix + [GRAVEYARD_NEXT_PAGE]
    return [([a], core.describe(game, a)) for a in legal]


def ref(target: dict, actor: int) -> dict:
    """describe_action target (owner relative to the actor) -> seat-based reference."""
    out = {"zone": target["zone"], "seat": actor if target["owner"] == "self" else 1 - actor}
    if "slot" in target:
        out["slot"] = target["slot"]
    return out


def is_mulligan(desc: dict) -> bool:
    return desc["type"] == "choose" and str(desc["option"]["option_id"]).startswith("mulligan:")


def own_action(desc: dict, actor: int, hand_size: int) -> dict:
    """The acting seat's own view of an action (options and its own history)."""
    t = desc["type"]
    if t == "choose":
        if is_mulligan(desc):
            mask = int(desc["option"]["option_id"].split(":", 1)[1])
            return {"kind": "mulligan", "replace": [i for i in range(hand_size) if mask & (1 << i)]}
        out = {"kind": "choose", "choice_kind": desc["choice_kind"], "index": desc["option_index"],
               "count": desc["option_count"]}
        target = desc["option"].get("target")
        if target:
            out["target"] = ref(target, actor)
        # The label names the option; it is withheld when it points into the opponent's hand.
        if not (target and target["zone"] == "hand" and target["owner"] == "opponent"):
            out["label"] = desc["option"]["label"]
        return out
    if t in ("end_turn", "use_extra_pp"):
        return {"kind": t}
    if t in ("play", "play_special"):
        mode = "normal" if t == "play" else f"special:{desc['special_index']}"
        return {"kind": "play_card", "source": {"zone": "hand", "seat": actor, "slot": desc["hand_slot"]},
                "mode": mode, "card_id": desc["card"]}
    if t == "attack":
        return {"kind": "attack", "source": {"zone": "board", "seat": actor, "slot": desc["attacker_slot"]},
                "target": ref(desc["target"], actor), "card_id": desc["attacker"]}
    if t in ("evolve", "super_evolve", "activate"):
        kind = "activate_amulet" if t == "activate" else t
        return {"kind": kind, "source": {"zone": "board", "seat": actor, "slot": desc["board_slot"]},
                "card_id": desc["card"]}
    raise RuntimeError(f"unmapped action description: {desc}")


def public_action(own: dict) -> dict:
    """What the other seat learns about an action."""
    kind = own["kind"]
    if kind == "mulligan":
        return {"kind": "mulligan"}
    if kind == "choose":
        out = {"kind": "choose", "choice_kind": own["choice_kind"]}
        target = own.get("target")
        if target and target["zone"] in ("board", "leader"):
            out["target"] = target
        return out
    if kind == "play_card":
        return {"kind": kind, "mode": own["mode"], "card_id": own["card_id"]}
    return own


def side_view(side: dict, seat: int, mine: bool) -> dict:
    board = []
    for b in side["board"]:
        if b["kind"] == "unit":
            board.append({"kind": "follower", "card_id": b["card"], "attack": b["atk"], "defense": b["hp"],
                          "max_defense": b.get("max_hp"), "can_attack": b.get("can_attack"),
                          "leader_attack": b.get("leader_attack"), "attacked": b.get("attacked", False),
                          "summoned_this_turn": b.get("summoned_this_turn", False),
                          "evolved": b.get("evolved", False), "super_evolved": b.get("super_evolved", False),
                          "keywords": b.get("kw", []), "keywords_removed": b.get("kw_removed", []),
                          "barrier": b.get("barrier"), "ambush": b.get("ambush")})
        else:
            board.append({"kind": "amulet", "card_id": b["card"], "countdown": b.get("countdown"),
                          "activated": b.get("activated", False)})
    hand_count = len(side["hand"]) + (0 if mine else side.get("hand_hidden", 0))
    return {
        "seat": seat, "class_id": side["class_id"], "defense": side["hp"], "max_defense": side.get("max_hp"),
        "pp": side["pp"], "max_pp": side["max_pp"], "ep": side["evo"], "sep": side["super_evo"],
        "extra_pp_available": side.get("extra_pp_available"), "extra_pp_uses": side.get("extra_pp_uses"),
        "turns_started": side["turns_started"], "evolved_this_turn": side["evolved_this_turn"],
        "super_evolved_this_turn": side["super_evolved_this_turn"],
        "cards_played_this_turn": side["cards_played_this_turn"], "shadows": side["shadows"],
        "hand_count": hand_count, "deck_count": side["deck_count"], "graveyard_count": len(side["graveyard"]),
        "played": side.get("played", []), "entered": side.get("entered", []),
        "emblems": [{"id": e["id"], "countdown": e.get("countdown")} for e in side.get("emblems", [])],
        "board": board,
    }


def player_view(core: Core, game, seat: int) -> dict:
    live = core.live_view(game, seat)
    me, opp = live["me"], live["opp"]
    sides = {seat: side_view(me, seat, True), 1 - seat: side_view(opp, 1 - seat, False)}
    hand = []
    for slot, card in enumerate(me["hand"]):
        info = me["hand_info"][slot] if slot < len(me.get("hand_info", [])) else {}
        hand.append({"slot": slot, "card_id": card, "cost": info.get("cost"),
                     "spellboost": info.get("spellboost", 0), "ub_bonus": info.get("ub_bonus", 0),
                     "fusion_used": info.get("fusion_used", False)})
    return {
        "turn": live["turn"], "first_seat": seat if live["first"] == 0 else 1 - seat,
        "players": [sides[0], sides[1]], "hand": hand,
        "deck": sorted(me["deck"]), "deck_list": sorted(me["deck_list"]), "graveyard": me["graveyard"],
    }


# ---------------------------------------------------------------- transport

class BotError(ValueError):
    def __init__(self, seat: int, code: str, detail: str):
        super().__init__(f"seat {seat} {code}: {detail}")
        self.seat = seat
        self.code = code


def read_object(stream) -> dict:
    def unique_keys(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate JSON key")
        return value

    def invalid_constant(value):
        raise ValueError(f"invalid JSON constant: {value}")

    data = stream.readline(MAX_LINE + 1)
    if not data:
        raise EOFError("bot closed stdout")
    if len(data) > MAX_LINE or not data.endswith(b"\n"):
        raise ValueError("invalid JSONL frame length or missing newline")
    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


class StdioBot:
    """One bot process; a worker thread does the blocking pipe I/O so replies can time out."""

    def __init__(self, command: list[str], seat: int, timeout_ms: int):
        self.seat = seat
        self.timeout_ms = timeout_ms
        self.requests: queue.Queue = queue.Queue()
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as error:
            raise BotError(seat, "io", str(error)) from error
        self.worker = threading.Thread(target=self.exchange, daemon=True)
        self.worker.start()

    def exchange(self) -> None:
        while (job := self.requests.get()) is not None:
            data, expect_reply, result = job
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
                result.put(read_object(self.process.stdout) if expect_reply else None)
            except (OSError, EOFError, ValueError, RecursionError) as error:
                result.put(error)
                return

    def send(self, message: dict, *, reply: bool = False) -> dict | None:
        data = canonical(message) + b"\n"
        if len(data) > MAX_LINE:
            raise ValueError("referee message exceeds JSONL frame limit")
        result: queue.Queue = queue.Queue(maxsize=1)
        self.requests.put((data, reply, result))
        try:
            value = result.get(timeout=self.timeout_ms / 1000)
        except queue.Empty as error:
            raise BotError(self.seat, "timeout", message["type"]) from error
        if isinstance(value, (OSError, EOFError)):
            raise BotError(self.seat, "io", str(value)) from value
        if isinstance(value, (ValueError, RecursionError)):
            raise BotError(self.seat, "invalid_frame", str(value)) from value
        return value

    def close(self) -> None:
        self.requests.put(None)
        try:
            self.process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.worker.join(timeout=1)
        self.process.stdin.close()
        self.process.stdout.close()


# ---------------------------------------------------------------- match

def run_match(core: Core, bots: list, decks: list[dict], seed: int, first_seat: int,
              match_id: str | None = None) -> dict:
    """Play one game. Raises BotError (after notifying the other seat) on a bot failure."""
    match_id = match_id or uuid4().hex
    started: list = []
    actions: list[int] = []
    log: list[tuple[int, int, dict]] = []      # (turn, actor, own-view action)
    cursor = [0, 0]
    requests = [0, 0]
    latency: list[list[float]] = [[], []]
    game = core.new_game(decks, seed, first_seat)

    def history(seat: int) -> list[dict]:
        out = [{"turn": turn, "seat": actor, "action": own if actor == seat else public_action(own)}
               for turn, actor, own in log[cursor[seat]:]]
        cursor[seat] = len(log)
        return out

    def finish(status: str, winner, error: BotError | None = None) -> None:
        for bot in started:
            if error is not None and bot.seat == error.seat:
                continue
            message = {"type": "end_game", "match_id": match_id, "status": status, "winner": winner,
                       "seed": seed, "history": history(bot.seat)}
            if error is not None:
                message.update(error_seat=error.seat, error_code=error.code)
            try:
                bot.send(message)
            except BotError as delivery_error:
                print(delivery_error, file=sys.stderr)

    try:
        for seat, bot in enumerate(bots):
            ready = bot.send({"type": "hello", "protocol": "swbai", "version": VERSION, "profile": PROFILE},
                             reply=True)
            if any(ready.get(k) != v for k, v in {"type": "ready", "version": VERSION, "profile": PROFILE}.items()):
                raise BotError(seat, "incompatible", "expected ready with the offered version and profile")
        for seat, bot in enumerate(bots):
            bot.send({"type": "start_game", "match_id": match_id, "seat": seat, "first_seat": first_seat,
                      **core.ruleset, "seed_sha256": seed_commitment(match_id, seed),
                      "own_deck": sorted(decks[seat]["card_ids"]),
                      "classes": [decks[0]["class_id"], decks[1]["class_id"]]})
            started.append(bot)

        while not (game.terminated or game.truncated):
            seat = game.decision_player
            bot = bots[seat]
            choices = enumerate_actions(core, game)
            hand_size = len(core.live_view(game, seat)["me"]["hand"])
            options, steps = [], []
            for i, (seq, desc) in enumerate(choices):
                opt = {"id": f"a{i}", **own_action(desc, seat, hand_size)}
                if len(seq) == 1:
                    opt["a112"] = seq[0]
                options.append(opt)
                steps.append(seq)
            kinds = {o["kind"] for o in options}
            phase = "mulligan" if "mulligan" in kinds else "awaiting_choice" if "choose" in kinds else "main"
            requests[seat] += 1
            message = {"type": "request_action", "match_id": match_id, "request_id": requests[seat],
                       "timeout_ms": bot.timeout_ms, "turn": game.turn,
                       "active_seat": core.m.summary(game)["active"], "phase": phase,
                       "view": player_view(core, game, seat), "history": history(seat), "options": options}
            if phase == "awaiting_choice":
                message["prompt"] = choices[0][1].get("prompt", "")
            start = perf_counter()
            reply = bot.send(message, reply=True)
            latency[seat].append((perf_counter() - start) * 1000)
            if (reply.get("type") != "action" or reply.get("match_id") != match_id
                    or type(reply.get("request_id")) is not int or reply["request_id"] != requests[seat]):
                raise BotError(seat, "invalid_reply", "action does not match the outstanding request")
            token = reply.get("option_id")
            index = int(token[1:]) if isinstance(token, str) and token[:1] == "a" and token[1:].isdigit() else -1
            if not 0 <= index < len(options) or token != options[index]["id"]:
                raise BotError(seat, "illegal_action", "option_id is not in the offered choices")
            chosen = {k: v for k, v in options[index].items() if k not in ("id", "a112")}
            turn = game.turn
            try:
                for a in steps[index]:
                    game.step(a)
            except Exception as error:  # an engine failure is the referee's fault, not the bot's
                raise RuntimeError(f"engine_error: {error}") from error
            actions += steps[index]
            log.append((turn, seat, chosen))
    except BotError as error:
        finish("bot_error", None, error)
        raise
    except Exception:
        finish("engine_error", None)
        raise

    status = "truncated" if game.truncated else "finished"
    winner = game.winner if status == "finished" else None
    finish(status, winner)
    return {
        "protocol": {"version": VERSION, "profile": PROFILE}, "match_id": match_id, **core.ruleset,
        "decks": decks, "first_seat": first_seat, "seed": seed, "actions": actions,
        "result": {"status": status, "winner": winner, "turn": game.turn, "fingerprint_sha256": state_hash(game)},
        "requests_by_seat": requests,
        "max_latency_ms_by_seat": [round(max(v, default=0), 3) for v in latency],
    }


def verify(core: Core, trace: dict) -> None:
    """Replay a trace from seed, decks and actions; raise if anything differs."""
    for key, value in core.ruleset.items():
        if key != "ruleset_id" and trace[key] != value:
            raise SystemExit(f"rule data differs: {key}")
    game = core.new_game(trace["decks"], trace["seed"], trace["first_seat"])
    for a in trace["actions"]:
        game.step(a)
    status = "truncated" if game.truncated else "finished" if game.terminated else "unfinished"
    got = {"status": status, "winner": game.winner if status == "finished" else None, "turn": game.turn,
           "fingerprint_sha256": state_hash(game)}
    if got != trace["result"]:
        raise SystemExit(f"replay mismatch: {got} != {trace['result']}")


# ---------------------------------------------------------------- cli

def command_array(text: str) -> list[str]:
    try:
        value = json.loads(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a JSON array of argv strings") from error
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        raise argparse.ArgumentTypeError("expected a non-empty JSON array of non-empty argv strings")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent
    parser.add_argument("--core", type=Path, default=Path(os.environ.get("SWB_CORE", here.parent / "swb-core")),
                        help="swb-core checkout with a built python/ module (default: $SWB_CORE or ../swb-core)")
    parser.add_argument("--bot-0", type=command_array,
                        default=[sys.executable, str(here / "bots" / "random_bot.py")])
    parser.add_argument("--bot-1", type=command_array,
                        default=["node", str(here / "bots" / "rule_bot.mjs")])
    parser.add_argument("--deck-0", type=int, default=0, help="index into data/decks/fixtures.json")
    parser.add_argument("--deck-1", type=int, default=1)
    parser.add_argument("--timeout-ms", type=int, default=5000)
    parser.add_argument("--seed", type=int, help="default: a fresh secret seed")
    parser.add_argument("--first-seat", type=int, choices=(0, 1), default=0)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", type=Path, help="replay a saved trace instead of playing")
    args = parser.parse_args()

    core = Core(args.core)
    if args.verify:
        verify(core, json.loads(args.verify.read_text(encoding="utf-8")))
        print("verified")
        return
    if args.timeout_ms <= 0:
        parser.error("--timeout-ms must be positive")
    if args.output and args.output.exists():
        parser.error("output path already exists")
    fixtures = core.fixture_decks()
    decks = [fixtures[args.deck_0], fixtures[args.deck_1]]
    seed = args.seed if args.seed is not None else secrets.randbits(63)
    try:
        with ExitStack() as scope:
            bots = []
            for seat, command in enumerate((args.bot_0, args.bot_1)):
                bot = StdioBot(command, seat, args.timeout_ms)
                scope.callback(bot.close)
                bots.append(bot)
            trace = run_match(core, bots, decks, seed, args.first_seat)
    except BotError as error:
        print(json.dumps({"status": "bot_error", "seat": error.seat, "code": error.code}))
        sys.exit(2)
    if args.output:
        with args.output.open("xb") as f:
            f.write(canonical(trace) + b"\n")
    print(json.dumps({k: trace[k] for k in ("match_id", "result", "requests_by_seat", "max_latency_ms_by_seat")}))


if __name__ == "__main__":
    main()
