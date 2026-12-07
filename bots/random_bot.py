"""SWBAI 0.3 example bot: picks a uniformly random legal option.

Supports both single-game runs and persistent multi-game sessions (exits on
`shutdown` or stdin EOF).

Usage: python random_bot.py [seed]
"""

import json
import random
import sys

rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else None)
match_id = None
for line in sys.stdin:
    message = json.loads(line)
    kind = message["type"]
    if kind == "hello":
        if (message["protocol"], message["version"], message["profile"]) != ("swbai", "0.3", "constructed-closed-v3"):
            sys.exit("unsupported protocol or profile")
        reply = {"type": "ready", "version": message["version"], "profile": message["profile"]}
        if "format" in message:
            reply["format"] = message["format"]
    elif kind == "start_game":
        match_id = message["match_id"]
        continue
    elif kind == "request_action":
        reply = {
            "type": "action",
            "match_id": match_id,
            "request_id": message["request_id"],
            "option_id": rng.choice(message["options"])["id"],
        }
    elif kind == "shutdown":
        break
    else:
        continue
    print(json.dumps(reply), flush=True)
