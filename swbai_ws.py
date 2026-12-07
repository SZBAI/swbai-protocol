"""SWBAI 0.3 WebSocket transport and RiichiLab-style multi-room Arena server.

Endpoints:
  ws://<host>:<port>/ws/play?format=rotation|unlimited
      Pair two remote bots inside the chosen format room (optional: &seat=0|1).
  ws://<host>:<port>/ws/validate?format=rotation|unlimited
      Run a validation match against a built-in bot and return validation_result.
  ws://<host>:<port>/ws/spectate[?format=rotation|unlimited]
      Subscribe to strictly public live game updates.

Authentication (optional):
  When --token is set, /ws/play and /ws/validate require either
  `Authorization: Bearer <token>` or `?token=<token>`.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import http
import json
import os
import queue
import secrets
import sys
import urllib.parse
from pathlib import Path
from time import perf_counter
from typing import Any

from websockets.asyncio import server as ws_server
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response
from websockets.protocol import State

from swbai_referee import (
    DEFAULT_ROTATION_EXPANSIONS,
    MAX_LINE,
    PROFILE,
    SUPPORTED_FORMATS,
    VERSION,
    BotError,
    Core,
    FormatSpec,
    TimeControl,
    canonical,
    parse_json_object,
    run_match,
    run_series,
    shutdown_bots,
    verify,
)


# ---------------------------------------------------------------- transport

class WebSocketBot:
    """Sync facade over an asyncio WebSocket connection with decoupled reader/writer.

    A background asyncio task continuously reads incoming JSON frames into a
    thread-safe queue so non-reply writes (action_ack, end_game) never block on
    incoming traffic, and late replies from timed-out fallback requests are
    discarded cleanly without corrupting subsequent requests.
    """

    def __init__(
        self,
        ws: ws_server.ServerConnection,
        loop: asyncio.AbstractEventLoop,
        seat: int,
        timeout_ms: int = 5000,
    ):
        self.ws = ws
        self.loop = loop
        self.seat = seat
        self.timeout_ms = timeout_ms
        self._inbox: queue.Queue = queue.Queue()
        self._discard_ids: set[tuple[str, int]] = set()
        self._reader_task = loop.create_task(self._reader())

    async def _reader(self) -> None:
        try:
            async for raw in self.ws:
                if not isinstance(raw, str):
                    self._inbox.put(ValueError("expected a UTF-8 JSON text frame"))
                    return
                if len(raw.encode("utf-8")) > MAX_LINE:
                    self._inbox.put(ValueError("WebSocket frame exceeds MAX_LINE byte limit"))
                    return
                try:
                    obj = parse_json_object(raw)
                except (ValueError, RecursionError) as err:
                    self._inbox.put(err)
                    return
                self._inbox.put(obj)
            self._inbox.put(EOFError("bot closed WebSocket"))
        except (ConnectionClosed, OSError, EOFError) as err:
            self._inbox.put(err)
        except asyncio.CancelledError:
            pass

    def mark_timed_out(self, match_id: str, request_id: int) -> None:
        self._discard_ids.add((match_id, request_id))

    def send(self, message: dict, *, reply: bool = False, timeout_ms: int | None = None) -> dict | None:
        raw_bytes = canonical(message)
        if len(raw_bytes) > MAX_LINE:
            raise ValueError(f"referee message exceeds frame limit ({len(raw_bytes)} > {MAX_LINE})")
        text = raw_bytes.decode("utf-8")
        wait_ms = self.timeout_ms if timeout_ms is None else timeout_ms
        write_wait = max(0.2, wait_ms / 1000.0)
        send_fut = asyncio.run_coroutine_threadsafe(
            asyncio.wait_for(self.ws.send(text), timeout=write_wait),
            self.loop,
        )
        try:
            send_fut.result(timeout=write_wait + 0.5)
        except (TimeoutError, asyncio.TimeoutError) as error:
            send_fut.cancel()
            raise BotError(self.seat, "io", f"websocket write timed out: {message['type']}") from error
        except (ConnectionClosed, OSError, EOFError) as error:
            raise BotError(self.seat, "io", str(error)) from error

        if not reply:
            return None

        deadline = perf_counter() + wait_ms / 1000.0
        while True:
            remaining = deadline - perf_counter()
            if remaining <= 0:
                raise BotError(self.seat, "timeout", message["type"])
            try:
                value = self._inbox.get(timeout=remaining)
            except queue.Empty as error:
                raise BotError(self.seat, "timeout", message["type"]) from error
            if isinstance(value, (ConnectionClosed, OSError, EOFError)):
                raise BotError(self.seat, "io", str(value)) from value
            if isinstance(value, (ValueError, RecursionError)):
                raise BotError(self.seat, "invalid_frame", str(value)) from value
            if isinstance(value, dict) and value.get("type") == "action":
                key = (value.get("match_id"), value.get("request_id"))
                if key in self._discard_ids:
                    self._discard_ids.discard(key)
                    continue
            return value

    def close(self) -> None:
        if self.loop.is_closed():
            return
        try:
            self.loop.call_soon_threadsafe(self._reader_task.cancel)
        except Exception:
            pass
        try:
            fut = asyncio.run_coroutine_threadsafe(self.ws.close(), self.loop)
            fut.result(timeout=1.0)
        except Exception:
            pass


# ---------------------------------------------------------------- built-in opponent

class BuiltinRuleBot:
    """In-process rule bot used as the server-side opponent for /ws/validate."""

    def __init__(self, seat: int = 1, timeout_ms: int = 5000):
        self.seat = seat
        self.timeout_ms = timeout_ms

    def _choose(self, message: dict) -> dict:
        options = message["options"]
        phase = message["phase"]
        view = message["view"]
        if phase == "mulligan":
            replace = [c["slot"] for c in view["hand"] if (c.get("cost") or 0) > 3]
            for opt in options:
                if opt.get("replace") == replace:
                    return opt
            return options[0]
        if phase == "awaiting_choice":
            for opt in options:
                target = opt.get("target")
                if target and target.get("zone") == "leader" and target.get("seat") != self.seat:
                    return opt
            return options[0]
        for opt in options:
            if opt["kind"] == "attack" and opt["target"]["zone"] == "leader":
                return opt
        plays = [o for o in options if o["kind"] == "play_card"]
        if plays:
            def cost(o: dict) -> int:
                if o.get("mode_cost") is not None:
                    return int(o["mode_cost"])
                slot = o["source"]["slot"]
                return int(view["hand"][slot].get("cost") or 0) if slot < len(view["hand"]) else 0

            plays.sort(key=cost, reverse=True)
            return plays[0]
        for opt in options:
            if opt["kind"] == "attack":
                return opt
        for opt in options:
            if opt["kind"] == "end_turn":
                return opt
        return options[0]

    def send(self, message: dict, *, reply: bool = False, timeout_ms: int | None = None) -> dict | None:
        kind = message["type"]
        if kind == "hello":
            ready = {"type": "ready", "version": message["version"], "profile": message["profile"]}
            if "format" in message:
                ready["format"] = message["format"]
            return ready
        if kind == "start_game":
            self.seat = message["seat"]
            return None
        if kind == "request_action":
            choice = self._choose(message)
            return {
                "type": "action",
                "match_id": message["match_id"],
                "request_id": message["request_id"],
                "option_id": choice["id"],
            }
        return None

    def close(self) -> None:
        pass


# ---------------------------------------------------------------- arena server

class ArenaServer:
    """Async WebSocket arena with per-format rooms (rotation / unlimited)."""

    def __init__(
        self,
        core: Core,
        decks: list[dict] | None = None,
        *,
        decks_by_format: dict[str, list[dict]] | None = None,
        formats: dict[str, FormatSpec] | None = None,
        default_format: str = "unlimited",
        time_control: TimeControl | None = None,
        games: int = 1,
        swap_seats: bool = False,
        seed: int | None = None,
        allow_fixed_seed: bool = False,
        first_seat: int = 0,
        token: str | None = None,
        verify_traces: bool = False,
    ):
        if seed is not None and not allow_fixed_seed:
            raise ValueError("fixed seed is disallowed on ArenaServer unless allow_fixed_seed=True (testing only)")
        self.core = core
        self.formats: dict[str, FormatSpec] = dict(formats) if formats is not None else {
            "rotation": core.format_spec("rotation"),
            "unlimited": core.format_spec("unlimited"),
        }
        if default_format not in self.formats:
            raise ValueError(f"default_format {default_format!r} is not in enabled formats {sorted(self.formats)}")
        self.default_format = default_format

        self.decks_by_format: dict[str, list[dict]] = {}
        if decks_by_format is not None:
            for fname, fdecks in decks_by_format.items():
                if fname not in self.formats:
                    raise ValueError(f"decks_by_format contains disabled format {fname!r}")
                if len(fdecks) != 2:
                    raise ValueError(f"decks_by_format[{fname!r}] must contain exactly 2 decks")
                for d in fdecks:
                    core.validate_deck(d, self.formats[fname])
                self.decks_by_format[fname] = fdecks
        if decks is not None and default_format not in self.decks_by_format:
            if len(decks) != 2:
                raise ValueError("decks must contain exactly 2 decks")
            for d in decks:
                core.validate_deck(d, self.formats[default_format])
            self.decks_by_format[default_format] = decks
        for fname, fspec in self.formats.items():
            if fname not in self.decks_by_format:
                if fname == "unlimited":
                    fixtures = core.fixture_decks()
                    self.decks_by_format[fname] = [fixtures[0], fixtures[1]]
                else:
                    self.decks_by_format[fname] = core.sample_format_decks(fspec)

        self.time_control = time_control or TimeControl()
        self.games = games
        self.swap_seats = swap_seats
        self.seed = seed
        self.first_seat = first_seat
        self.token = token
        self.verify_traces = verify_traces

        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: ws_server.Server | None = None
        self._spectators: dict[ws_server.ServerConnection, str | None] = {}
        self._waiting: dict[str, list[tuple[int | None, ws_server.ServerConnection, asyncio.Future]]] = {
            fname: [] for fname in self.formats
        }
        self._match_lock = asyncio.Lock()
        self._match_seq = 0
        self.completed_traces: list[dict] = []

    def _next_seed(self) -> int:
        if self.seed is None:
            return secrets.randbits(63)
        self._match_seq += 1
        digest = hashlib.sha256(f"swbai-arena:{self.seed}:{self._match_seq}".encode("utf-8")).digest()
        return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)

    @property
    def port(self) -> int:
        if self._server is None or not self._server.sockets:
            raise RuntimeError("server not started")
        return int(self._server.sockets[0].getsockname()[1])

    def _check_auth(self, connection: ws_server.ServerConnection, request: Any) -> Response | None:
        if not self.token:
            return None
        parsed = urllib.parse.urlsplit(request.path)
        if parsed.path == "/ws/spectate":
            return None
        auth = request.headers.get("Authorization", "")
        query = urllib.parse.parse_qs(parsed.query)
        q_token = query.get("token", [None])[0]
        if auth == f"Bearer {self.token}" or q_token == self.token:
            return None
        return connection.respond(http.HTTPStatus.UNAUTHORIZED, "Unauthorized: valid Bearer token required\n")

    def _broadcast_spectate(self, payload: dict, fmt_name: str | None = None) -> None:
        if not self._spectators or self._loop is None or self._loop.is_closed():
            return
        text = canonical(payload).decode("utf-8")

        async def _send_all() -> None:
            dead = []
            for ws, wanted in list(self._spectators.items()):
                if wanted is not None and fmt_name is not None and wanted != fmt_name:
                    continue
                try:
                    await ws.send(text)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self._spectators.pop(ws, None)

        asyncio.run_coroutine_threadsafe(_send_all(), self._loop)

    async def _handle_spectate(self, ws: ws_server.ServerConnection, fmt_filter: str | None) -> None:
        self._spectators[ws] = fmt_filter
        try:
            await ws.send(canonical({
                "type": "spectate_hello",
                "protocol": "swbai",
                "version": VERSION,
                "profile": PROFILE,
                "ruleset_id": self.core.ruleset["ruleset_id"],
                "formats": {k: v.to_wire() for k, v in self.formats.items()},
                "filter_format": fmt_filter,
            }).decode("utf-8"))
            async for _ in ws:
                pass
        except ConnectionClosed:
            pass
        finally:
            self._spectators.pop(ws, None)

    async def _handle_validate(self, ws: ws_server.ServerConnection, fmt_name: str) -> None:
        assert self._loop is not None
        fspec = self.formats[fmt_name]
        fdecks = self.decks_by_format[fmt_name]
        candidate = WebSocketBot(ws, self._loop, seat=0, timeout_ms=self.time_control.grace_ms + self.time_control.bank_ms)
        opponent = BuiltinRuleBot(seat=1, timeout_ms=self.time_control.grace_ms + self.time_control.bank_ms)
        val_seed = self._next_seed()
        verdict: dict[str, Any]
        try:
            trace = await asyncio.to_thread(
                run_match,
                self.core,
                [candidate, opponent],
                fdecks,
                val_seed,
                self.first_seat,
                format_spec=fspec,
                time_control=self.time_control,
                on_spectate=lambda p: self._broadcast_spectate(p, fmt_name),
            )
            if self.verify_traces:
                verify(self.core, trace)
            self.completed_traces.append(trace)
            passed = trace["result"]["status"] == "finished" and trace["turn_passes_by_seat"][0] == 0
            verdict = {
                "type": "validation_result",
                "passed": passed,
                "format": fmt_name,
                "match_id": trace["match_id"],
                "result": trace["result"],
                "requests": trace["requests_by_seat"][0],
                "turn_passes": trace["turn_passes_by_seat"][0],
                "fallbacks": trace["turn_passes_by_seat"][0],
                "max_latency_ms": trace["max_latency_ms_by_seat"][0],
            }
        except BotError as err:
            verdict = {
                "type": "validation_result",
                "passed": False,
                "format": fmt_name,
                "error_seat": err.seat,
                "error_code": err.code,
                "detail": str(err),
            }
        except Exception as err:
            verdict = {
                "type": "validation_result",
                "passed": False,
                "format": fmt_name,
                "error_code": "engine_error",
                "detail": str(err),
            }
        try:
            await ws.send(canonical(verdict).decode("utf-8"))
            await ws.send(canonical({"type": "shutdown"}).decode("utf-8"))
        except Exception:
            pass
        finally:
            candidate._reader_task.cancel()

    async def _handle_play(self, ws: ws_server.ServerConnection, fmt_name: str, preferred_seat: int | None) -> None:
        assert self._loop is not None
        fspec = self.formats[fmt_name]
        fdecks = self.decks_by_format[fmt_name]
        done_fut: asyncio.Future = self._loop.create_future()
        pair: tuple[ws_server.ServerConnection, ws_server.ServerConnection, asyncio.Future, asyncio.Future] | None = None

        async with self._match_lock:
            queue_room = [
                (s, w, f) for (s, w, f) in self._waiting[fmt_name]
                if not f.done() and w.state is State.OPEN
            ]
            self._waiting[fmt_name] = queue_room
            matched_idx = None
            for idx, (other_seat, _, _) in enumerate(queue_room):
                if preferred_seat is None or other_seat is None or preferred_seat != other_seat:
                    matched_idx = idx
                    break
            if matched_idx is not None:
                other_seat, other_ws, other_fut = queue_room.pop(matched_idx)
                if preferred_seat == 0 or other_seat == 1:
                    pair = (ws, other_ws, done_fut, other_fut)
                else:
                    pair = (other_ws, ws, other_fut, done_fut)
            else:
                queue_room.append((preferred_seat, ws, done_fut))

        if pair is None:
            closed_task = asyncio.create_task(ws.wait_closed())
            try:
                await asyncio.wait({done_fut, closed_task}, return_when=asyncio.FIRST_COMPLETED)
                if not done_fut.done():
                    async with self._match_lock:
                        self._waiting[fmt_name] = [
                            (s, w, f) for (s, w, f) in self._waiting[fmt_name] if f is not done_fut
                        ]
            except asyncio.CancelledError:
                async with self._match_lock:
                    self._waiting[fmt_name] = [
                        (s, w, f) for (s, w, f) in self._waiting[fmt_name] if f is not done_fut
                    ]
            finally:
                if not closed_task.done():
                    closed_task.cancel()
            return

        ws0, ws1, fut0, fut1 = pair
        b0 = WebSocketBot(ws0, self._loop, seat=0, timeout_ms=self.time_control.grace_ms + self.time_control.bank_ms)
        b1 = WebSocketBot(ws1, self._loop, seat=1, timeout_ms=self.time_control.grace_ms + self.time_control.bank_ms)
        try:
            if self.games == 1 and not self.swap_seats:
                trace = await asyncio.to_thread(
                    run_match,
                    self.core,
                    [b0, b1],
                    fdecks,
                    self._next_seed(),
                    self.first_seat,
                    format_spec=fspec,
                    time_control=self.time_control,
                    on_spectate=lambda p: self._broadcast_spectate(p, fmt_name),
                )
                await asyncio.to_thread(shutdown_bots, [b0, b1])
                if self.verify_traces:
                    verify(self.core, trace)
                self.completed_traces.append(trace)
            else:
                series_base = None if self.seed is None else self._next_seed()
                series = await asyncio.to_thread(
                    run_series,
                    self.core,
                    [b0, b1],
                    fdecks,
                    format_spec=fspec,
                    games=self.games,
                    base_seed=series_base,
                    first_seat=self.first_seat,
                    swap_seats=self.swap_seats,
                    time_control=self.time_control,
                    on_spectate=lambda p: self._broadcast_spectate(p, fmt_name),
                )
                for trace in series["traces"]:
                    if self.verify_traces:
                        verify(self.core, trace)
                    self.completed_traces.append(trace)
        except BotError as err:
            print(f"match ended with bot_error: {err}", file=sys.stderr)
        except Exception as err:
            print(f"match ended with engine_error: {err}", file=sys.stderr)
        finally:
            b0._reader_task.cancel()
            b1._reader_task.cancel()
            for f in (fut0, fut1):
                if not f.done():
                    f.set_result(None)

    async def _handler(self, ws: ws_server.ServerConnection) -> None:
        parsed = urllib.parse.urlsplit(ws.request.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        fmt_param = query.get("format", [None])[0]
        if path == "/ws/spectate":
            if fmt_param is not None and fmt_param not in self.formats:
                await ws.close(code=1008, reason=f"unsupported format: {fmt_param}")
                return
            await self._handle_spectate(ws, fmt_param)
        elif path in ("/ws/validate", "/ws/play"):
            fmt_name = fmt_param or self.default_format
            if fmt_name not in self.formats:
                await ws.close(code=1008, reason=f"unsupported format: {fmt_name}")
                return
            if path == "/ws/validate":
                await self._handle_validate(ws, fmt_name)
            else:
                seat_raw = query.get("seat", [None])[0]
                preferred = int(seat_raw) if seat_raw in ("0", "1") else None
                await self._handle_play(ws, fmt_name, preferred)
        else:
            await ws.close(code=1008, reason=f"unknown endpoint: {path}")

    async def start(self, host: str = "127.0.0.1", port: int = 8765) -> None:
        self._loop = asyncio.get_running_loop()
        self._server = await ws_server.serve(
            self._handler,
            host,
            port,
            process_request=self._check_auth,
            max_size=MAX_LINE,
            ping_interval=20,
            ping_timeout=20,
        )

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


# ---------------------------------------------------------------- cli

async def _run_cli(args: argparse.Namespace) -> None:
    core = Core(args.core)
    fixtures = core.fixture_decks()
    enabled = list(SUPPORTED_FORMATS) if args.format == "both" else [args.format]
    formats = {
        fname: core.format_spec(fname, rotation_expansions=args.rotation_expansions)
        for fname in enabled
    }
    decks_by_format: dict[str, list[dict]] = {}
    custom_decks = json.loads(args.decks_file.read_text(encoding="utf-8")) if args.decks_file else None
    for fname, fspec in formats.items():
        if custom_decks is not None:
            decks_by_format[fname] = [custom_decks[args.deck_0], custom_decks[args.deck_1]]
        elif fname == "unlimited":
            decks_by_format[fname] = [fixtures[args.deck_0], fixtures[args.deck_1]]
        else:
            decks_by_format[fname] = core.sample_format_decks(fspec)
    default_fmt = "rotation" if "rotation" in formats and args.format == "rotation" else enabled[0]
    tc = TimeControl(
        grace_ms=args.grace_ms,
        bank_ms=args.bank_ms,
        bank_refill_ms=args.bank_refill_ms,
        on_timeout=args.on_timeout,
    )
    arena = ArenaServer(
        core,
        decks_by_format=decks_by_format,
        formats=formats,
        default_format=default_fmt,
        time_control=tc,
        games=args.games,
        swap_seats=args.swap_seats,
        seed=args.seed,
        allow_fixed_seed=args.allow_fixed_seed,
        first_seat=args.first_seat,
        token=args.token,
        verify_traces=args.verify_traces,
    )
    await arena.start(args.host, args.port)
    print(json.dumps({
        "status": "listening",
        "rooms": {
            fname: {
                "play": f"ws://{args.host}:{arena.port}/ws/play?format={fname}",
                "validate": f"ws://{args.host}:{arena.port}/ws/validate?format={fname}",
                "card_pool_sha256": fspec.card_pool_sha256,
                "allowed_sets": list(fspec.allowed_sets),
            }
            for fname, fspec in formats.items()
        },
        "spectate": f"ws://{args.host}:{arena.port}/ws/spectate",
        "version": VERSION,
        "profile": PROFILE,
        "auth_required": bool(args.token),
    }), flush=True)
    try:
        await asyncio.Future()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await arena.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent
    parser.add_argument(
        "--core", type=Path, default=Path(os.environ.get("SWB_CORE", here.parent / "swb-core")),
        help="swb-core checkout with a built python/ module (default: $SWB_CORE or ../swb-core)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--format", choices=("both", *SUPPORTED_FORMATS), default="both",
                        help="enabled format rooms: both (rotation + unlimited), rotation, or unlimited")
    parser.add_argument("--rotation-expansions", type=int, default=DEFAULT_ROTATION_EXPANSIONS)
    parser.add_argument("--deck-0", type=int, default=0)
    parser.add_argument("--deck-1", type=int, default=1)
    parser.add_argument("--decks-file", type=Path, help="optional JSON list of custom {class_id, card_ids} decks")
    parser.add_argument("--games", type=int, default=1)
    parser.add_argument("--swap-seats", action="store_true")
    parser.add_argument("--seed", type=int, help="testing-only deterministic seed root (requires --allow-fixed-seed)")
    parser.add_argument("--allow-fixed-seed", action="store_true", help="explicitly permit --seed for offline debugging/tests")
    parser.add_argument("--first-seat", type=int, choices=(0, 1), default=0)
    parser.add_argument("--grace-ms", type=int, default=3000)
    parser.add_argument("--bank-ms", type=int, default=15000)
    parser.add_argument("--bank-refill-ms", type=int, default=0)
    parser.add_argument("--on-timeout", choices=("forfeit", "pass_turn", "fallback"), default="forfeit")
    parser.add_argument("--token", help="optional Bearer token for /ws/play and /ws/validate")
    parser.add_argument("--verify-traces", action="store_true", help="replay-verify every completed game")
    args = parser.parse_args()
    asyncio.run(_run_cli(args))


if __name__ == "__main__":
    main()
