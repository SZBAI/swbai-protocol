"""SWBAI 0.3 reference WebSocket bot (connects to /ws/play or /ws/validate).

Usage:
  python -B bots/ws_bot.py --url ws://127.0.0.1:8765/ws/validate --policy rule
  python -B bots/ws_bot.py --url ws://127.0.0.1:8765/ws/play --token SECRET --policy random
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from typing import Callable

from websockets.asyncio import client as ws_client

VERSION = "0.3"
PROFILE = "constructed-closed-v3"


def make_policy(kind: str, seed: int | None = None) -> Callable[[dict, int], dict]:
    rng = random.Random(seed)
    if kind == "random":
        return lambda msg, _seat: rng.choice(msg["options"])

    def rule(msg: dict, seat: int) -> dict:
        options = msg["options"]
        phase = msg["phase"]
        view = msg["view"]
        if phase == "mulligan":
            replace = [c["slot"] for c in view["hand"] if (c.get("cost") or 0) > 3]
            return next((o for o in options if o.get("replace") == replace), options[0])
        if phase == "awaiting_choice":
            return next(
                (o for o in options if o.get("target", {}).get("zone") == "leader" and o["target"].get("seat") != seat),
                options[0],
            )
        face = next((o for o in options if o["kind"] == "attack" and o["target"]["zone"] == "leader"), None)
        if face is not None:
            return face
        plays = [o for o in options if o["kind"] == "play_card"]
        if plays:
            plays.sort(key=lambda o: o.get("mode_cost") or view["hand"][o["source"]["slot"]].get("cost") or 0, reverse=True)
            return plays[0]
        return next(
            (o for o in options if o["kind"] == "attack"),
            next((o for o in options if o["kind"] == "end_turn"), options[0]),
        )

    return rule


async def run_ws_bot(url: str, policy: Callable[[dict, int], dict], *, token: str | None = None) -> list[dict]:
    """Connect to a SWBAI WebSocket arena endpoint and play until shutdown/close."""
    headers = {"Authorization": f"Bearer {token}"} if token else None
    results: list[dict] = []
    match_id: str | None = None
    seat = 0
    async with ws_client.connect(url, additional_headers=headers) as ws:
        async for raw in ws:
            msg = json.loads(raw)
            kind = msg["type"]
            if kind == "hello":
                if (msg["protocol"], msg["version"], msg["profile"]) != ("swbai", VERSION, PROFILE):
                    raise RuntimeError(f"unsupported protocol/version/profile: {msg}")
                ready = {"type": "ready", "version": msg["version"], "profile": msg["profile"]}
                if "format" in msg:
                    ready["format"] = msg["format"]
                await ws.send(json.dumps(ready))
            elif kind == "start_game":
                match_id = msg["match_id"]
                seat = msg["seat"]
            elif kind == "request_action":
                choice = policy(msg, seat)
                await ws.send(json.dumps({
                    "type": "action",
                    "match_id": match_id,
                    "request_id": msg["request_id"],
                    "option_id": choice["id"],
                }))
            elif kind in ("end_game", "validation_result"):
                results.append(msg)
            elif kind == "shutdown":
                break
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="ws://127.0.0.1:8765/ws/play")
    parser.add_argument("--policy", choices=("rule", "random"), default="rule")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--token")
    args = parser.parse_args()
    results = asyncio.run(run_ws_bot(args.url, make_policy(args.policy, args.seed), token=args.token))
    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    main()
