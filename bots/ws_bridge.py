"""Universal SWBAI Stdio <-> WebSocket bridge.

Lets any local stdio bot (Python, Node.js, Rust, C++, Go, etc.) connect to a
remote SWBAI WebSocket arena (/ws/play or /ws/validate) with zero changes to
the bot itself.

Usage:
  python -B bots/ws_bridge.py --url ws://127.0.0.1:8765/ws/validate -- node bots/rule_bot.mjs
  python -B bots/ws_bridge.py --url ws://127.0.0.1:8765/ws/play --token SECRET -- python bots/random_bot.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from websockets.asyncio import client as ws_client
from websockets.exceptions import ConnectionClosed


async def bridge(url: str, command: list[str], *, token: str | None = None) -> list[dict]:
    headers = {"Authorization": f"Bearer {token}"} if token else None
    proc = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    summary: list[dict] = []

    async def ws_to_stdio(ws) -> None:
        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind in ("end_game", "validation_result"):
                    summary.append(msg)
                if kind == "validation_result":
                    continue
                proc.stdin.write((raw.rstrip("\r\n") + "\n").encode("utf-8"))
                await proc.stdin.drain()
                if kind == "shutdown":
                    break
        except ConnectionClosed:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    async def stdio_to_ws(ws) -> None:
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8").strip()
                if text:
                    await ws.send(text)
        except ConnectionClosed:
            pass

    try:
        async with ws_client.connect(url, additional_headers=headers) as ws:
            t1 = asyncio.create_task(ws_to_stdio(ws))
            t2 = asyncio.create_task(stdio_to_ws(ws))
            await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in (t1, t2):
                if not t.done():
                    t.cancel()
    finally:
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="WebSocket arena URL (e.g. ws://127.0.0.1:8765/ws/play)")
    parser.add_argument("--token", help="optional Bearer token")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="local stdio bot argv (prefix with --)")
    args = parser.parse_args()
    cmd = args.command[1:] if args.command and args.command[0] == "--" else args.command
    if not cmd:
        parser.error("missing bot command after --")
    summary = asyncio.run(bridge(args.url, cmd, token=args.token))
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
