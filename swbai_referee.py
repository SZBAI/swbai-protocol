"""SWBAI 0.3 reference referee on top of swb-core.

Runs two bots (local stdio processes, remote WebSocket clients, or mixed)
against each other, with swb-core as the single rules authority. Every message
a bot receives is projected for its seat (snapshot + public action history +
whitelisted public event stream): see SPEC.md.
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
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Callable
from uuid import uuid4

VERSION = "0.3"
PROFILE = "constructed-closed-v3"
MAX_LINE = 131072

# action-112-v2 layout (swb-core src/env.rs).
GRAVEYARD_PREV_PAGE = 61
GRAVEYARD_NEXT_PAGE = 62
GRAVEYARD_SLOTS = range(63, 79)

# Strict whitelist of event kinds allowed out of swb-core into SWBAI streams.
# New engine event types are withheld by default until explicitly audited.
PUBLIC_EVENT_KINDS = frozenset({
    "turn_started",
    "turn_ended",
    "card_drawn",
    "card_played",
    "follower_summoned",
    "amulet_entered",
    "spell_resolved",
    "follower_evolved",
    "follower_super_evolved",
    "attack_declared",
    "damage_applied",
    "leader_healed",
    "drain_healed",
    "barrier_consumed",
    "follower_destroyed",
    "amulet_destroyed",
    "card_banished",
    "card_discarded",
    "card_returned_to_hand",
    "card_added_to_hand",
    "card_fused",
    "card_burned",
    "amulet_activated",
    "extra_pp_used",
    "game_ended",
})


SUPPORTED_FORMATS = ("rotation", "unlimited")
DEFAULT_ROTATION_EXPANSIONS = 6
BASIC_SET_ID = 10000


@dataclass(frozen=True)
class FormatSpec:
    """Deck-legality and card-pool rules for a Shadowverse constructed format."""

    format: str                                      # "rotation" | "unlimited"
    allowed_sets: tuple[int, ...]
    extra_allowed_cards: tuple[int, ...] = ()        # e.g., reprinted/promoted cards
    restricted_cards: tuple[tuple[int, int], ...] = ()  # (card_id, max_copies); 0 = banned
    exclude_unruled: bool = True                     # enforce catalog.json trainable exclusions
    deck_size: int = 40
    max_copies: int = 3
    card_pool_sha256: str = ""

    def restricted_map(self) -> dict[int, int]:
        return dict(self.restricted_cards)

    def to_wire(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "allowed_sets": list(self.allowed_sets),
            "extra_allowed_cards": list(self.extra_allowed_cards),
            "restricted_cards": {str(cid): lim for cid, lim in self.restricted_cards},
            "exclude_unruled": self.exclude_unruled,
            "deck_size": self.deck_size,
            "max_copies": self.max_copies,
            "card_pool_sha256": self.card_pool_sha256,
        }


# ---------------------------------------------------------------- core

class Core:
    """A loaded swb-core build plus the identifiers of its rule data."""

    def __init__(self, root: Path):
        root = Path(root).resolve()
        py_dir = str(root / "python")
        if py_dir not in sys.path:
            sys.path.insert(0, py_dir)
        import swb_core  # noqa: PLC0415

        self.m = swb_core
        self.root = root
        if not hasattr(swb_core.Game, "set_record_events") or not hasattr(swb_core.Game, "drain_events"):
            raise RuntimeError(
                "SWBAI 0.3 requires a swb-core build with Game.set_record_events()/drain_events() "
                "(rebuild swb-core from the matching commit before running SWBAI 0.3)"
            )
        bundle_path = root / "data" / "bundle.json"
        catalog_path = root / "data" / "catalog.json"
        _, _, digest = swb_core.load_bundle(str(bundle_path))

        with bundle_path.open(encoding="utf-8") as f:
            bundle_meta = json.load(f)
        with catalog_path.open(encoding="utf-8") as f:
            catalog_meta = json.load(f)

        self.cards: dict[int, dict[str, Any]] = {
            int(c["card_id"]): {
                "card_id": int(c["card_id"]),
                "card_set_id": int(c.get("card_set_id", 0)),
                "class_id": int(c.get("class_id", 0)),
                "is_collectible": bool(c.get("is_collectible", False)),
                "name": str(c.get("name", "")),
            }
            for c in bundle_meta.get("cards", [])
        }
        self.collectible_ids: frozenset[int] = frozenset(int(c) for c in catalog_meta.get("collectible", []))
        self.trainable_ids: frozenset[int] = frozenset(int(c) for c in catalog_meta.get("trainable", []))
        self.excluded_cards: dict[int, dict[str, Any]] = {
            int(e["card_id"]): {
                "card_name": str(e.get("card_name", "")),
                "ruling_ids": list(e.get("ruling_ids", [])),
                "reason": str(e.get("reason", "")),
            }
            for e in catalog_meta.get("exclusions", [])
        }
        self.collectible_sets: tuple[int, ...] = tuple(sorted({
            self.cards[cid]["card_set_id"] for cid in self.collectible_ids if cid in self.cards
        }))

        def file_hash(path: Path) -> str:
            with path.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()

        commit = "unknown"
        try:
            commit = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            pass
        self.ruleset = {
            "ruleset_id": f"swb-core@{commit}",
            "bundle_sha256": file_hash(bundle_path),
            "bundle_digest": digest,
            "card_catalog_sha256": file_hash(catalog_path),
        }

    def format_spec(
        self,
        fmt: str = "unlimited",
        *,
        allowed_sets: list[int] | tuple[int, ...] | None = None,
        rotation_expansions: int = DEFAULT_ROTATION_EXPANSIONS,
        extra_allowed_cards: list[int] | tuple[int, ...] = (),
        restricted_cards: dict[int, int] | None = None,
        exclude_unruled: bool = True,
        deck_size: int = 40,
        max_copies: int = 3,
    ) -> FormatSpec:
        """Build a canonical FormatSpec ('rotation' or 'unlimited') with exact card_pool_sha256.

        When `exclude_unruled=True` (the default), cards listed in `catalog.json`
        exclusions (outside the `trainable` pool due to unresolved official rulings)
        are automatically banned (`max_copies = 0`) and reflected in `restricted_cards`
        and `card_pool_sha256`. Pass `exclude_unruled=False` only for historical replay
        or explicit ruling-audit fixtures.
        """
        if fmt not in SUPPORTED_FORMATS:
            raise ValueError(f"unsupported format {fmt!r}; expected one of {SUPPORTED_FORMATS}")
        if type(deck_size) is not int or deck_size <= 0:
            raise ValueError(f"deck_size must be a positive int (got {deck_size!r})")
        if type(max_copies) is not int or max_copies <= 0:
            raise ValueError(f"max_copies must be a positive int (got {max_copies!r})")
        if allowed_sets is not None:
            if not all(type(s) is int for s in allowed_sets):
                raise ValueError("allowed_sets must contain integers")
            sets = tuple(sorted(set(allowed_sets)))
        elif fmt == "unlimited":
            sets = self.collectible_sets
        else:
            expansions = [s for s in self.collectible_sets if s != BASIC_SET_ID]
            chosen = expansions[-rotation_expansions:] if rotation_expansions > 0 else []
            sets = tuple(sorted(([BASIC_SET_ID] if BASIC_SET_ID in self.collectible_sets else []) + chosen))

        extra_list: list[int] = []
        for cid in extra_allowed_cards:
            if type(cid) is not int or cid not in self.cards or cid not in self.collectible_ids:
                raise ValueError(f"extra_allowed_cards contains unknown or non-collectible card_id {cid!r}")
            extra_list.append(cid)
        extra = tuple(sorted(set(extra_list)))

        merged_restricted: dict[int, int] = {}
        for cid, lim in (restricted_cards or {}).items():
            if type(cid) is not int or cid not in self.cards:
                raise ValueError(f"restricted_cards contains unknown card_id {cid!r}")
            if type(lim) is not int or lim < 0 or lim > max_copies:
                raise ValueError(f"restricted_cards limit for {cid} must be in 0..={max_copies} (got {lim!r})")
            merged_restricted[cid] = lim
        if exclude_unruled:
            for cid in self.excluded_cards:
                merged_restricted[cid] = 0
        restricted = tuple(sorted(merged_restricted.items()))

        admitted_base = self.trainable_ids if exclude_unruled else self.collectible_ids
        pool_ids = sorted(
            cid
            for cid in admitted_base
            if cid in self.cards
            and (self.cards[cid]["card_set_id"] in sets or cid in extra)
            and merged_restricted.get(cid, max_copies) > 0
        )
        pool_payload = {
            "format": fmt,
            "allowed_sets": list(sets),
            "extra_allowed_cards": list(extra),
            "restricted_cards": {str(k): v for k, v in restricted},
            "exclude_unruled": exclude_unruled,
            "deck_size": deck_size,
            "max_copies": max_copies,
            "pool_ids": pool_ids,
        }
        pool_hash = hashlib.sha256(canonical(pool_payload)).hexdigest()
        return FormatSpec(
            format=fmt,
            allowed_sets=sets,
            extra_allowed_cards=extra,
            restricted_cards=restricted,
            exclude_unruled=exclude_unruled,
            deck_size=deck_size,
            max_copies=max_copies,
            card_pool_sha256=pool_hash,
        )

    def validate_deck(self, deck: dict, spec: FormatSpec) -> None:
        """Raise ValueError if `deck` violates `spec` (size, class, catalog/set legality, copy limits)."""
        if not isinstance(deck, dict):
            raise ValueError("deck must be a dict with class_id and card_ids")
        card_ids = deck.get("card_ids")
        class_id = deck.get("class_id")
        if not isinstance(card_ids, list) or len(card_ids) != spec.deck_size:
            raise ValueError(
                f"deck must contain exactly {spec.deck_size} cards "
                f"(got {len(card_ids) if isinstance(card_ids, list) else type(card_ids).__name__})"
            )
        if type(class_id) is not int or class_id < 1 or class_id > 7:
            raise ValueError(f"invalid deck class_id: {class_id!r}")
        counts: dict[int, int] = {}
        allowed_sets = set(spec.allowed_sets)
        extra_allowed = set(spec.extra_allowed_cards)
        restricted = spec.restricted_map()
        for cid in card_ids:
            if type(cid) is not int:
                raise ValueError(f"card_id must be an int (got {cid!r})")
            info = self.cards.get(cid)
            if info is None:
                raise ValueError(f"unknown card_id {cid} in deck")
            if cid not in self.collectible_ids or not info["is_collectible"]:
                raise ValueError(f"non-collectible card {cid} ({info['name']}) is not allowed in constructed decks")
            if spec.exclude_unruled and cid not in self.trainable_ids:
                excl = self.excluded_cards.get(cid)
                rulings = ", ".join(excl["ruling_ids"]) if excl and excl["ruling_ids"] else "catalog exclusion"
                raise ValueError(
                    f"card {cid} ({info['name']}) is excluded from the playable pool ({rulings})"
                )
            if info["class_id"] not in (0, class_id):
                raise ValueError(f"card {cid} ({info['name']}) belongs to class {info['class_id']}, not deck class {class_id}")
            if info["card_set_id"] not in allowed_sets and cid not in extra_allowed:
                raise ValueError(
                    f"card {cid} ({info['name']}, set {info['card_set_id']}) is not legal in format '{spec.format}'"
                )
            counts[cid] = counts.get(cid, 0) + 1
            limit = restricted.get(cid, spec.max_copies)
            if counts[cid] > limit:
                raise ValueError(
                    f"card {cid} ({info['name']}) appears {counts[cid]} times, exceeding limit {limit} in format '{spec.format}'"
                )

    def sample_format_decks(self, spec: FormatSpec, classes: tuple[int, int] = (4, 1)) -> list[dict]:
        """Build deterministic legal sample decks for `spec` from its legal playable pool."""
        allowed_sets = set(spec.allowed_sets)
        extra_allowed = set(spec.extra_allowed_cards)
        restricted = spec.restricted_map()
        admitted_base = self.trainable_ids if spec.exclude_unruled else self.collectible_ids
        decks: list[dict] = []
        for cls in classes:
            candidates = sorted(
                cid
                for cid in admitted_base
                if cid in self.cards
                and self.cards[cid]["class_id"] in (0, cls)
                and (self.cards[cid]["card_set_id"] in allowed_sets or cid in extra_allowed)
                and restricted.get(cid, spec.max_copies) > 0
            )
            card_ids: list[int] = []
            for cid in candidates:
                lim = min(spec.max_copies, restricted.get(cid, spec.max_copies))
                take = min(lim, spec.deck_size - len(card_ids))
                card_ids.extend([cid] * take)
                if len(card_ids) >= spec.deck_size:
                    break
            if len(card_ids) != spec.deck_size:
                raise ValueError(f"not enough legal cards in format '{spec.format}' for class {cls}")
            deck = {"name": f"sample_{spec.format}_class{cls}", "class_id": cls, "card_ids": card_ids}
            self.validate_deck(deck, spec)
            decks.append(deck)
        return decks

    def fixture_decks(self) -> list[dict]:
        with (self.root / "data" / "decks" / "fixtures.json").open(encoding="utf-8") as f:
            return json.load(f)

    def new_game(self, decks: list[dict], seed: int, first_seat: int, *, record_events: bool = True):
        a, b = decks
        game = self.m.new_game(a["card_ids"], a["class_id"], b["card_ids"], b["class_id"], seed, first_seat)
        if record_events and hasattr(game, "set_record_events"):
            game.set_record_events(True)
        return game

    def drain_events(self, game) -> list[dict]:
        if hasattr(game, "drain_events"):
            return json.loads(game.drain_events())
        return []

    def describe(self, game, action: int) -> dict:
        return json.loads(self.m.describe_action(game, action))

    def live_view(self, game, seat: int) -> dict:
        return json.loads(self.m.live_view(game, seat, 0))


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def state_hash(game) -> str:
    return hashlib.sha256(game.fingerprint().encode("utf-8")).hexdigest()


def seed_commitment(match_id: str, seed: int) -> str:
    return hashlib.sha256(f"swbai-{VERSION}:{match_id}:{seed}".encode()).hexdigest()


def derive_series_seeds(count: int, base_seed: int | None = None) -> list[int]:
    """Independent CSPRNG seeds by default; SHA-256 derived when base_seed is given for offline replay."""
    if base_seed is None:
        return [secrets.randbits(63) for _ in range(count)]
    out: list[int] = []
    for i in range(count):
        digest = hashlib.sha256(f"swbai-{VERSION}-series:{base_seed}:{i}".encode("utf-8")).digest()
        out.append(int.from_bytes(digest[:8], "big") & ((1 << 63) - 1))
    return out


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
        out: dict[str, Any] = {
            "kind": "choose",
            "choice_kind": desc["choice_kind"],
            "index": desc["option_index"],
            "count": desc["option_count"],
        }
        target = desc["option"].get("target")
        opp_hand = bool(target and target["zone"] == "hand" and target["owner"] == "opponent")
        opp_grave = bool(target and target["zone"] == "graveyard" and target["owner"] == "opponent")
        if target:
            out["target"] = ref(target, actor)
            if not opp_hand and not opp_grave and target.get("card") is not None:
                out["card_id"] = target["card"]
        # Withhold label when it points into an opponent's hidden zone.
        if not opp_hand and not opp_grave:
            out["label"] = desc["option"]["label"]
        return out
    if t in ("end_turn", "use_extra_pp"):
        return {"kind": t}
    if t == "begin_fusion":
        return {
            "kind": "begin_fusion",
            "source": {"zone": "hand", "seat": actor, "slot": desc["hand_slot"]},
            "card_id": desc["card"],
        }
    if t in ("play", "play_special"):
        if t == "play":
            mode = "normal"
            mode_type = "normal"
        else:
            mode = desc.get("mode") or f"special:{desc['special_index']}"
            mode_type = desc.get("mode_type") or "special"
        out = {
            "kind": "play_card",
            "source": {"zone": "hand", "seat": actor, "slot": desc["hand_slot"]},
            "mode": mode,
            "mode_type": mode_type,
            "card_id": desc["card"],
        }
        if desc.get("mode_cost") is not None:
            out["mode_cost"] = desc["mode_cost"]
        return out
    if t == "attack":
        return {
            "kind": "attack",
            "source": {"zone": "board", "seat": actor, "slot": desc["attacker_slot"]},
            "target": ref(desc["target"], actor),
            "card_id": desc["attacker"],
        }
    if t in ("evolve", "super_evolve", "activate"):
        kind = "activate_amulet" if t == "activate" else t
        return {
            "kind": kind,
            "source": {"zone": "board", "seat": actor, "slot": desc["board_slot"]},
            "card_id": desc["card"],
        }
    raise RuntimeError(f"unmapped action description: {desc}")


def public_action(own: dict) -> dict:
    """What the other seat (and public spectators) learn about an action."""
    kind = own["kind"]
    if kind == "mulligan":
        return {"kind": "mulligan"}
    if kind == "begin_fusion":
        return {"kind": "begin_fusion"}
    if kind == "choose":
        out: dict[str, Any] = {"kind": "choose", "choice_kind": own["choice_kind"]}
        target = own.get("target")
        if target and target["zone"] in ("board", "leader"):
            out["target"] = target
        return out
    if kind == "play_card":
        out = {
            "kind": kind,
            "mode": own["mode"],
            "mode_type": own["mode_type"],
            "card_id": own["card_id"],
        }
        if "mode_cost" in own:
            out["mode_cost"] = own["mode_cost"]
        return out
    return own


def project_event(raw: dict, viewer: int | None) -> dict | None:
    """Whitelist projection of one engine RecordedEvent for `viewer` (or public spectator if None)."""
    kind = raw.get("kind")
    if kind not in PUBLIC_EVENT_KINDS:
        return None
    seat = raw["seat"]
    out: dict[str, Any] = {
        "seq": raw["seq"],
        "turn": raw["turn"],
        "kind": kind,
        "seat": seat,
    }
    card_id = raw.get("card_id")
    if card_id is not None and (raw.get("card_public", False) or (viewer is not None and seat == viewer)):
        out["card_id"] = card_id
    for key in ("target_seat", "target_zone", "target_card_id", "amount", "mode", "cause"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    return out


def side_view(side: dict, seat: int, mine: bool) -> dict:
    board = []
    for b in side["board"]:
        if b["kind"] == "unit":
            board.append({
                "kind": "follower",
                "card_id": b["card"],
                "attack": b["atk"],
                "defense": b["hp"],
                "max_defense": b.get("max_hp"),
                "can_attack": b.get("can_attack"),
                "leader_attack": b.get("leader_attack"),
                "attacked": b.get("attacked", False),
                "summoned_this_turn": b.get("summoned_this_turn", False),
                "evolved": b.get("evolved", False),
                "super_evolved": b.get("super_evolved", False),
                "keywords": b.get("kw", []),
                "keywords_removed": b.get("kw_removed", []),
                "barrier": b.get("barrier"),
                "ambush": b.get("ambush"),
            })
        else:
            board.append({
                "kind": "amulet",
                "card_id": b["card"],
                "countdown": b.get("countdown"),
                "activated": b.get("activated", False),
            })
    hand_count = len(side["hand"]) + (0 if mine else side.get("hand_hidden", 0))
    known_hand = [
        {"slot": item["slot"], "card_id": item["card"]}
        for item in side.get("known_hand", [])
    ]
    return {
        "seat": seat,
        "class_id": side["class_id"],
        "defense": side["hp"],
        "max_defense": side.get("max_hp"),
        "pp": side["pp"],
        "max_pp": side["max_pp"],
        "ep": side["evo"],
        "sep": side["super_evo"],
        "extra_pp_available": side.get("extra_pp_available"),
        "extra_pp_uses": side.get("extra_pp_uses"),
        "turns_started": side["turns_started"],
        "evolved_this_turn": side["evolved_this_turn"],
        "super_evolved_this_turn": side["super_evolved_this_turn"],
        "cards_played_this_turn": side["cards_played_this_turn"],
        "shadows": side["shadows"],
        "hand_count": hand_count,
        "known_hand": known_hand,
        "deck_count": side["deck_count"],
        "graveyard_count": len(side["graveyard"]),
        "played": side.get("played", []),
        "entered": side.get("entered", []),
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
        hand.append({
            "slot": slot,
            "card_id": card,
            "cost": info.get("cost"),
            "spellboost": info.get("spellboost", 0),
            "ub_bonus": info.get("ub_bonus", 0),
            "fusion_used": info.get("fusion_used", False),
            "public_known": info.get("public_known", False),
        })
    return {
        "turn": live["turn"],
        "first_seat": seat if live["first"] == 0 else 1 - seat,
        "players": [sides[0], sides[1]],
        "hand": hand,
        "deck": sorted(me["deck"]),
        "deck_list": sorted(me["deck_list"]),
        "graveyard": me["graveyard"],
    }


def spectator_view(core: Core, game) -> dict:
    """Strictly public spectator view (no hidden hands, no decks, no graveyards)."""
    live = core.live_view(game, 0)
    s0 = side_view(live["me"], 0, True)
    s1 = side_view(live["opp"], 1, False)
    return {
        "turn": live["turn"],
        "first_seat": 0 if live["first"] == 0 else 1,
        "active_seat": core.m.summary(game)["active"],
        "players": [s0, s1],
    }


# ---------------------------------------------------------------- time control

@dataclass(frozen=True)
class TimeControl:
    """RiichiLab-style hybrid time budget + Shadowverse-native turn pass on timeout.

    on_timeout:
      - "forfeit":   strict competitive mode (timeout immediately forfeits the match).
      - "pass_turn": Shadowverse-native mode (timeout keeps opening hand in mulligan,
                     or resolves any forced choice and immediately ends the rest of the
                     current turn, equivalent to passing the turn).
      - "fallback":  accepted alias for "pass_turn".
    """

    grace_ms: int = 3000
    bank_ms: int = 15000
    bank_refill_ms: int = 0
    max_bank_ms: int | None = None
    on_timeout: str = "forfeit"  # "forfeit" | "pass_turn" (alias: "fallback")

    def __post_init__(self) -> None:
        if self.grace_ms < 0 or self.bank_ms < 0 or self.bank_refill_ms < 0:
            raise ValueError("time control values must be non-negative")
        if self.grace_ms == 0 and self.bank_ms == 0:
            raise ValueError("grace_ms + bank_ms must be positive")
        if self.on_timeout == "fallback":
            object.__setattr__(self, "on_timeout", "pass_turn")
        if self.on_timeout not in ("forfeit", "pass_turn"):
            raise ValueError("on_timeout must be 'forfeit' or 'pass_turn'")


class SeatClock:
    def __init__(self, tc: TimeControl):
        self.tc = tc
        self.bank_ms: int = tc.bank_ms
        self.cap_ms: int = tc.max_bank_ms if tc.max_bank_ms is not None else tc.bank_ms
        self._last_turn_refilled: int = -1

    def maybe_refill_turn(self, turn: int) -> None:
        if self.tc.bank_refill_ms > 0 and turn > self._last_turn_refilled:
            if self._last_turn_refilled >= 0:
                self.bank_ms = min(self.cap_ms, self.bank_ms + self.tc.bank_refill_ms)
            self._last_turn_refilled = turn

    def budget(self) -> dict[str, int]:
        deadline = max(1, self.tc.grace_ms + self.bank_ms)
        return {
            "grace_ms": self.tc.grace_ms,
            "bank_ms": self.bank_ms,
            "deadline_ms": deadline,
        }

    def consume(self, elapsed_ms: float) -> int:
        over = max(0, int(round(elapsed_ms)) - self.tc.grace_ms)
        self.bank_ms = max(0, self.bank_ms - over)
        return self.bank_ms


def pick_pass_option(options: list[dict]) -> int:
    """Shadowverse-native timeout action: keep-all in mulligan, end_turn in main, safe default in choice."""
    for i, opt in enumerate(options):
        if opt["kind"] == "mulligan" and opt.get("replace") == []:
            return i
    for i, opt in enumerate(options):
        if opt["kind"] == "end_turn":
            return i
    for i, opt in enumerate(options):
        if opt["kind"] == "choose" and opt.get("choice_kind") == "confirm":
            return i
    return 0


# ---------------------------------------------------------------- transport

class BotError(ValueError):
    def __init__(self, seat: int, code: str, detail: str):
        super().__init__(f"seat {seat} {code}: {detail}")
        self.seat = seat
        self.code = code


def parse_json_object(raw: bytes | str) -> dict:
    def unique_keys(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate JSON key")
        return value

    def invalid_constant(value):
        raise ValueError(f"invalid JSON constant: {value}")

    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    value = json.loads(text, object_pairs_hook=unique_keys, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def read_object(stream) -> dict:
    data = stream.readline(MAX_LINE + 1)
    if not data:
        raise EOFError("bot closed stdout")
    if len(data) > MAX_LINE or not data.endswith(b"\n"):
        raise ValueError("invalid JSONL frame length or missing newline")
    return parse_json_object(data)


class StdioBot:
    """One local bot process with dedicated background writer and reader threads.

    - Writing runs on a dedicated writer thread with a bounded timeout so a hung
      bot that stops reading stdin cannot fill the OS pipe and stall the referee.
    - Reading runs on a dedicated reader thread so non-reply sends (action_ack,
      end_game) never block behind a slow reply, and late replies from timed-out
      pass_turn requests are discarded cleanly.
    """

    def __init__(self, command: list[str], seat: int, timeout_ms: int = 5000, *, write_timeout_ms: int = 2000):
        self.seat = seat
        self.timeout_ms = timeout_ms
        self.write_timeout_ms = write_timeout_ms
        self._write_q: queue.Queue = queue.Queue()
        self._write_dead = False
        self._inbox: queue.Queue = queue.Queue()
        self._discard_ids: set[tuple[str, int]] = set()
        self._closed = False
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as error:
            raise BotError(seat, "io", str(error)) from error
        self._writer_thread = threading.Thread(target=self._writer, daemon=True)
        self._reader_thread = threading.Thread(target=self._reader, daemon=True)
        self._writer_thread.start()
        self._reader_thread.start()

    def _writer(self) -> None:
        assert self.process.stdin is not None
        while True:
            job = self._write_q.get()
            if job is None:
                return
            data, done_ev, err_box = job
            if self._write_dead:
                err_box[0] = OSError("stdin writer already closed")
                done_ev.set()
                continue
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except OSError as error:
                self._write_dead = True
                err_box[0] = error
            finally:
                done_ev.set()

    def _reader(self) -> None:
        assert self.process.stdout is not None
        while not self._closed:
            try:
                obj = read_object(self.process.stdout)
                self._inbox.put(obj)
            except (OSError, EOFError, ValueError, RecursionError) as error:
                self._inbox.put(error)
                return

    def mark_timed_out(self, match_id: str, request_id: int) -> None:
        self._discard_ids.add((match_id, request_id))

    def send(self, message: dict, *, reply: bool = False, timeout_ms: int | None = None) -> dict | None:
        data = canonical(message) + b"\n"
        if len(data) > MAX_LINE:
            raise ValueError(f"referee message exceeds JSONL frame limit ({len(data)} > {MAX_LINE})")
        if self._write_dead:
            raise BotError(self.seat, "io", "stdin pipe closed or stalled")

        wait_ms = self.timeout_ms if timeout_ms is None else timeout_ms
        write_timeout_s = max(self.write_timeout_ms, wait_ms) / 1000.0
        done_ev = threading.Event()
        err_box: list[BaseException | None] = [None]
        self._write_q.put((data, done_ev, err_box))
        if not done_ev.wait(timeout=write_timeout_s):
            self._write_dead = True
            try:
                self.process.kill()
            except OSError:
                pass
            raise BotError(self.seat, "io", "stdin write timed out (bot stopped reading)")
        if err_box[0] is not None:
            raise BotError(self.seat, "io", str(err_box[0])) from err_box[0]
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
            if isinstance(value, (OSError, EOFError)):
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
        self._closed = True
        self._write_dead = True
        self._write_q.put(None)
        try:
            self.process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        try:
            if self.process.stdin:
                self.process.stdin.close()
        except OSError:
            pass
        try:
            if self.process.stdout:
                self.process.stdout.close()
        except OSError:
            pass
        self._writer_thread.join(timeout=1)
        self._reader_thread.join(timeout=1)


# ---------------------------------------------------------------- session & match

def _bot_send(bot: Any, message: dict, *, reply: bool = False, timeout_ms: int | None = None) -> dict | None:
    """Invoke bot.send, passing timeout_ms when supported (backward-compatible with simple FuncBots)."""
    if timeout_ms is None:
        return bot.send(message, reply=reply)
    try:
        return bot.send(message, reply=reply, timeout_ms=timeout_ms)
    except TypeError:
        return bot.send(message, reply=reply)


def handshake_bots(
    bots: list[Any],
    *,
    timeout_ms: int = 5000,
    format_spec: FormatSpec | None = None,
) -> None:
    """Run hello/ready handshake once for a session (reusable across multiple matches)."""
    hello: dict[str, Any] = {"type": "hello", "protocol": "swbai", "version": VERSION, "profile": PROFILE}
    if format_spec is not None:
        hello["format"] = format_spec.format
        hello["card_pool_sha256"] = format_spec.card_pool_sha256
    for seat, bot in enumerate(bots):
        bot.seat = seat
        ready = _bot_send(bot, hello, reply=True, timeout_ms=timeout_ms)
        if not isinstance(ready, dict) or any(
            ready.get(k) != v for k, v in {"type": "ready", "version": VERSION, "profile": PROFILE}.items()
        ):
            raise BotError(seat, "incompatible", "expected ready with the offered version and profile")
        if format_spec is not None and "format" in ready and ready["format"] != format_spec.format:
            raise BotError(seat, "incompatible", f"bot requested format {ready['format']!r}, arena offered {format_spec.format!r}")
        if format_spec is not None and "card_pool_sha256" in ready and ready["card_pool_sha256"] != format_spec.card_pool_sha256:
            raise BotError(seat, "incompatible", "bot card_pool_sha256 does not match the offered format")


def shutdown_bots(bots: list[Any], *, seeds: list[dict[str, Any]] | None = None) -> None:
    """Politely notify persistent session bots that no more games will follow.

    When a multi-game series deferred seed disclosure, `seeds` reveals every
    match's seed here so bots can verify all prior `seed_sha256` commitments.
    """
    msg: dict[str, Any] = {"type": "shutdown"}
    if seeds is not None:
        msg["seeds"] = seeds
    for bot in bots:
        try:
            _bot_send(bot, msg, reply=False, timeout_ms=500)
        except BotError:
            pass


def run_match(
    core: Core,
    bots: list[Any],
    decks: list[dict],
    seed: int,
    first_seat: int,
    match_id: str | None = None,
    *,
    format_spec: FormatSpec | None = None,
    time_control: TimeControl | None = None,
    handshaked: bool = False,
    reveal_seed: bool = True,
    on_spectate: Callable[[dict], None] | None = None,
) -> dict:
    """Play one game. Raises BotError (after notifying the other seat) on a bot failure."""
    match_id = match_id or uuid4().hex
    if len(bots) != 2 or len(decks) != 2:
        raise ValueError(f"expected exactly 2 bots and 2 decks (got {len(bots)} bots, {len(decks)} decks)")
    fmt = format_spec or core.format_spec("unlimited")
    for seat, deck in enumerate(decks):
        try:
            core.validate_deck(deck, fmt)
        except ValueError as err:
            raise ValueError(f"seat {seat} deck illegal for format '{fmt.format}': {err}") from err
    started: list[Any] = []
    actions: list[int] = []
    log: list[tuple[int, int, dict]] = []          # (turn, actor, own-view action)
    event_log: list[dict] = []                     # raw RecordedEvent dicts from swb-core
    action_cursor = [0, 0]
    event_cursor = [0, 0]
    requests = [0, 0]
    turn_passes = [0, 0]
    timed_out_turn: list[int | None] = [None, None]
    latency: list[list[float]] = [[], []]

    if time_control is None:
        base_ms = getattr(bots[0], "timeout_ms", 5000)
        time_control = TimeControl(grace_ms=base_ms, bank_ms=0, on_timeout="forfeit")
    clocks = [SeatClock(time_control), SeatClock(time_control)]

    game = core.new_game(decks, seed, first_seat, record_events=True)
    event_log.extend(core.drain_events(game))

    def history_for(seat: int) -> list[dict]:
        out = [
            {"turn": turn, "seat": actor, "action": own if actor == seat else public_action(own)}
            for turn, actor, own in log[action_cursor[seat]:]
        ]
        action_cursor[seat] = len(log)
        return out

    def events_for(seat: int) -> list[dict]:
        out = []
        for raw in event_log[event_cursor[seat]:]:
            proj = project_event(raw, seat)
            if proj is not None:
                out.append(proj)
        event_cursor[seat] = len(event_log)
        return out

    def emit_spectate(payload: dict) -> None:
        if on_spectate is not None:
            on_spectate(payload)

    def finish(status: str, winner: int | None, error: BotError | None = None) -> None:
        for bot in started:
            if error is not None and bot.seat == error.seat:
                continue
            message: dict[str, Any] = {
                "type": "end_game",
                "match_id": match_id,
                "status": status,
                "winner": winner,
                "history": history_for(bot.seat),
                "events": events_for(bot.seat),
            }
            if reveal_seed:
                message["seed"] = seed
            else:
                message["seed_deferred"] = True
            if error is not None:
                message.update(error_seat=error.seat, error_code=error.code)
            try:
                _bot_send(bot, message, reply=False, timeout_ms=max(1000, time_control.grace_ms))
            except BotError as delivery_error:
                print(delivery_error, file=sys.stderr)
        spec_end: dict[str, Any] = {
            "type": "spectate_end",
            "match_id": match_id,
            "status": status,
            "winner": winner,
            "turn": game.turn,
            "view": spectator_view(core, game),
        }
        if error is not None:
            spec_end.update(error_seat=error.seat, error_code=error.code)
        emit_spectate(spec_end)

    try:
        for seat, bot in enumerate(bots):
            bot.seat = seat
        if not handshaked:
            handshake_bots(bots, timeout_ms=max(1000, time_control.grace_ms + time_control.bank_ms), format_spec=fmt)
        for seat, bot in enumerate(bots):
            _bot_send(
                bot,
                {
                    "type": "start_game",
                    "match_id": match_id,
                    "format": fmt.format,
                    "format_spec": fmt.to_wire(),
                    "seat": seat,
                    "first_seat": first_seat,
                    **core.ruleset,
                    "seed_sha256": seed_commitment(match_id, seed),
                    "own_deck": sorted(decks[seat]["card_ids"]),
                    "classes": [decks[0]["class_id"], decks[1]["class_id"]],
                    "time_control": {
                        "grace_ms": time_control.grace_ms,
                        "bank_ms": time_control.bank_ms,
                        "bank_refill_ms": time_control.bank_refill_ms,
                        "on_timeout": time_control.on_timeout,
                    },
                },
                reply=False,
                timeout_ms=max(1000, time_control.grace_ms + time_control.bank_ms),
            )
            started.append(bot)

        emit_spectate({
            "type": "spectate_start",
            "match_id": match_id,
            "format": fmt.format,
            "format_spec": fmt.to_wire(),
            "first_seat": first_seat,
            "classes": [decks[0]["class_id"], decks[1]["class_id"]],
            "ruleset_id": core.ruleset["ruleset_id"],
            "view": spectator_view(core, game),
        })

        while not (game.terminated or game.truncated):
            seat = game.decision_player
            bot = bots[seat]
            clock = clocks[seat]
            clock.maybe_refill_turn(game.turn)
            budget = clock.budget()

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

            # Shadowverse-native turn pass: if this seat already timed out earlier in
            # this same turn (e.g., during an awaiting_choice), automatically finish
            # resolving any remaining forced choices and end the turn without waiting again.
            if time_control.on_timeout == "pass_turn" and phase != "mulligan" and timed_out_turn[seat] == game.turn:
                index = pick_pass_option(options)
            else:
                if timed_out_turn[seat] is not None and timed_out_turn[seat] != game.turn:
                    timed_out_turn[seat] = None
                requests[seat] += 1
                message: dict[str, Any] = {
                    "type": "request_action",
                    "match_id": match_id,
                    "request_id": requests[seat],
                    "timeout_ms": budget["deadline_ms"],
                    "time": budget,
                    "turn": game.turn,
                    "active_seat": core.m.summary(game)["active"],
                    "phase": phase,
                    "view": player_view(core, game, seat),
                    "history": history_for(seat),
                    "events": events_for(seat),
                    "options": options,
                }
                if phase == "awaiting_choice":
                    message["prompt"] = choices[0][1].get("prompt", "")

                start = perf_counter()
                ack_status = "ok"
                try:
                    reply = _bot_send(bot, message, reply=True, timeout_ms=budget["deadline_ms"])
                    elapsed_ms = (perf_counter() - start) * 1000
                    latency[seat].append(elapsed_ms)
                    remaining_bank = clock.consume(elapsed_ms)
                    if (
                        not isinstance(reply, dict)
                        or reply.get("type") != "action"
                        or reply.get("match_id") != match_id
                        or type(reply.get("request_id")) is not int
                        or reply["request_id"] != requests[seat]
                    ):
                        raise BotError(seat, "invalid_reply", "action does not match the outstanding request")
                    token = reply.get("option_id")
                    index = int(token[1:]) if isinstance(token, str) and token[:1] == "a" and token[1:].isdigit() else -1
                    if not 0 <= index < len(options) or token != options[index]["id"]:
                        raise BotError(seat, "illegal_action", "option_id is not in the offered choices")
                except BotError as err:
                    if err.code == "timeout" and time_control.on_timeout == "pass_turn":
                        elapsed_ms = (perf_counter() - start) * 1000
                        latency[seat].append(elapsed_ms)
                        remaining_bank = clock.consume(elapsed_ms)
                        if hasattr(bot, "mark_timed_out"):
                            bot.mark_timed_out(match_id, requests[seat])
                        index = pick_pass_option(options)
                        turn_passes[seat] += 1
                        if phase != "mulligan":
                            timed_out_turn[seat] = game.turn
                        ack_status = "timeout_pass"
                    else:
                        raise

                ack_msg = {
                    "type": "action_ack",
                    "match_id": match_id,
                    "request_id": requests[seat],
                    "option_id": options[index]["id"],
                    "status": ack_status,
                    "elapsed_ms": round(elapsed_ms, 3),
                    "bank_ms": remaining_bank,
                }
                _bot_send(bot, ack_msg, reply=False, timeout_ms=max(1000, time_control.grace_ms))

            chosen = {k: v for k, v in options[index].items() if k not in ("id", "a112")}
            turn = game.turn
            try:
                for a in steps[index]:
                    game.step(a)
            except Exception as error:  # an engine failure is the referee's fault, not the bot's
                raise RuntimeError(f"engine_error: {error}") from error
            step_events = core.drain_events(game)
            event_log.extend(step_events)
            actions += steps[index]
            log.append((turn, seat, chosen))

            if on_spectate is not None:
                pub_events = [p for raw in step_events if (p := project_event(raw, None)) is not None]
                emit_spectate({
                    "type": "spectate_update",
                    "match_id": match_id,
                    "turn": turn,
                    "seat": seat,
                    "action": public_action(chosen),
                    "events": pub_events,
                    "view": spectator_view(core, game),
                })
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
        "protocol": {"version": VERSION, "profile": PROFILE},
        "format": fmt.format,
        "format_spec": fmt.to_wire(),
        "match_id": match_id,
        **core.ruleset,
        "decks": decks,
        "first_seat": first_seat,
        "seed": seed,
        "actions": actions,
        "result": {
            "status": status,
            "winner": winner,
            "turn": game.turn,
            "fingerprint_sha256": state_hash(game),
        },
        "requests_by_seat": requests,
        "fallbacks_by_seat": turn_passes,
        "turn_passes_by_seat": turn_passes,
        "max_latency_ms_by_seat": [round(max(v, default=0), 3) for v in latency],
        "p50_latency_ms_by_seat": [round(percentile(v, 50), 3) for v in latency],
        "p95_latency_ms_by_seat": [round(percentile(v, 95), 3) for v in latency],
    }


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def run_series(
    core: Core,
    bots: list[Any],
    decks: list[dict],
    *,
    format_spec: FormatSpec | None = None,
    games: int = 1,
    base_seed: int | None = None,
    first_seat: int = 0,
    swap_seats: bool = False,
    duplicate_seeds: bool = False,
    time_control: TimeControl | None = None,
    on_spectate: Callable[[dict], None] | None = None,
) -> dict:
    """Run multiple games on the same persistent bot session.

    Anti-cheat & fairness guarantees:
    - By default (`duplicate_seeds=False`), EVERY game — including both halves of
      a seat-swapped pair — receives its own independent CSPRNG seed (or SHA-256
      derived seed when `base_seed` is supplied for offline reproducibility).
      This prevents a persistent bot from memorizing its game-1 draw order to
      read the opponent's hand/deck in game 2.
    - `duplicate_seeds=True` reuses the same seed across the two seat-swapped
      games of a pair (duplicate bridge style) to reduce variance in *trusted
      offline benchmarks only*; never enable it for untrusted or public matches.
    - Seeds are withheld from `end_game` during the series and disclosed together
      in `shutdown.seeds` (including any match that ended in an error so every
      `seed_sha256` commitment remains verifiable).
    - When `swap_seats=True`, bots swap seats while `decks` stay fixed to seat
      (0, 1), so each bot plays both decks and both turn orders.
    """
    if len(bots) != 2 or len(decks) != 2:
        raise ValueError(f"expected exactly 2 bots and 2 decks (got {len(bots)} bots, {len(decks)} decks)")
    fmt = format_spec or core.format_spec("unlimited")
    for seat, deck in enumerate(decks):
        core.validate_deck(deck, fmt)
    tc = time_control or TimeControl()
    handshake_bots(bots, timeout_ms=max(1000, tc.grace_ms + tc.bank_ms), format_spec=fmt)
    traces: list[dict] = []
    disclosed_seeds: list[dict[str, Any]] = []
    wins_by_bot = [0, 0]
    wins_by_seat = [0, 0]
    draws_or_truncated = 0

    schedule: list[tuple[int, int, bool]] = []
    if duplicate_seeds:
        pair_seeds = derive_series_seeds(games, base_seed)
        for s in pair_seeds:
            schedule.append((s, first_seat, False))
            if swap_seats:
                schedule.append((s, first_seat, True))
    else:
        total_games = games * (2 if swap_seats else 1)
        all_seeds = derive_series_seeds(total_games, base_seed)
        idx = 0
        for _ in range(games):
            schedule.append((all_seeds[idx], first_seat, False))
            idx += 1
            if swap_seats:
                schedule.append((all_seeds[idx], first_seat, True))
                idx += 1

    try:
        for game_idx, (seed, first, swapped) in enumerate(schedule):
            pair_bots = [bots[1], bots[0]] if swapped else [bots[0], bots[1]]
            pair_decks = [decks[0], decks[1]]
            match_id = f"g{game_idx}-{uuid4().hex[:8]}"
            # Record before run_match so even an errored game's seed commitment is
            # disclosed to the surviving bot in shutdown.seeds.
            disclosed_seeds.append({"match_id": match_id, "seed": seed})
            trace = run_match(
                core,
                pair_bots,
                pair_decks,
                seed,
                first,
                match_id=match_id,
                format_spec=fmt,
                time_control=tc,
                handshaked=True,
                reveal_seed=False,
                on_spectate=on_spectate,
            )
            trace["swapped"] = swapped
            traces.append(trace)
            winner = trace["result"]["winner"]
            if winner is None:
                draws_or_truncated += 1
            else:
                wins_by_seat[winner] += 1
                orig_bot = (1 - winner) if swapped else winner
                wins_by_bot[orig_bot] += 1
    finally:
        shutdown_bots(bots, seeds=disclosed_seeds)

    total = len(traces)
    return {
        "format": fmt.format,
        "format_spec": fmt.to_wire(),
        "games": total,
        "wins_by_bot": wins_by_bot,
        "win_rate_by_bot": [round(w / total, 4) if total else 0.0 for w in wins_by_bot],
        "wins_by_seat": wins_by_seat,
        "draws_or_truncated": draws_or_truncated,
        "traces": traces,
    }


def verify(core: Core, trace: dict) -> None:
    """Replay a trace from seed, decks and actions; raise if anything differs."""
    for key, value in core.ruleset.items():
        if key != "ruleset_id" and trace[key] != value:
            raise SystemExit(f"rule data differs: {key}")
    if "format_spec" in trace:
        fs = trace["format_spec"]
        if "format" in trace and trace["format"] != fs["format"]:
            raise SystemExit(f"format mismatch: {trace['format']!r} != {fs['format']!r}")
        spec = core.format_spec(
            fs["format"],
            allowed_sets=fs["allowed_sets"],
            extra_allowed_cards=fs.get("extra_allowed_cards", []),
            restricted_cards={int(k): int(v) for k, v in fs.get("restricted_cards", {}).items()},
            exclude_unruled=fs.get("exclude_unruled", True),
            deck_size=fs.get("deck_size", 40),
            max_copies=fs.get("max_copies", 3),
        )
        if spec.to_wire() != fs:
            raise SystemExit("format_spec mismatch")
        if len(trace["decks"]) != 2:
            raise SystemExit("trace must contain exactly 2 decks")
        for deck in trace["decks"]:
            core.validate_deck(deck, spec)
    game = core.new_game(trace["decks"], trace["seed"], trace["first_seat"], record_events=False)
    for a in trace["actions"]:
        game.step(a)
    status = "truncated" if game.truncated else "finished" if game.terminated else "unfinished"
    got = {
        "status": status,
        "winner": game.winner if status == "finished" else None,
        "turn": game.turn,
        "fingerprint_sha256": state_hash(game),
    }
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
    parser.add_argument(
        "--core", type=Path, default=Path(os.environ.get("SWB_CORE", here.parent / "swb-core")),
        help="swb-core checkout with a built python/ module (default: $SWB_CORE or ../swb-core)",
    )
    parser.add_argument("--bot-0", type=command_array, default=[sys.executable, str(here / "bots" / "random_bot.py")])
    parser.add_argument("--bot-1", type=command_array, default=["node", str(here / "bots" / "rule_bot.mjs")])
    parser.add_argument("--format", choices=SUPPORTED_FORMATS, default="unlimited",
                        help="constructed format: 'rotation' (指定) or 'unlimited' (无限)")
    parser.add_argument("--rotation-expansions", type=int, default=DEFAULT_ROTATION_EXPANSIONS,
                        help="number of latest expansion sets in rotation alongside basic set 10000")
    parser.add_argument("--deck-0", type=int, default=0, help="index into data/decks/fixtures.json (unlimited) or sample decks")
    parser.add_argument("--deck-1", type=int, default=1)
    parser.add_argument("--decks-file", type=Path, help="optional JSON list of custom {class_id, card_ids} decks")
    parser.add_argument("--grace-ms", type=int, default=3000, help="free time per request (ms)")
    parser.add_argument("--bank-ms", type=int, default=15000, help="shared time bank (ms)")
    parser.add_argument("--bank-refill-ms", type=int, default=0, help="per-turn bank refill (ms)")
    parser.add_argument("--timeout-ms", type=int, help="shorthand for fixed per-request timeout (grace_ms=timeout_ms, bank_ms=0)")
    parser.add_argument("--on-timeout", choices=("forfeit", "pass_turn", "fallback"), default="forfeit",
                        help="forfeit: immediate loss; pass_turn: Shadowverse-native turn pass (fallback is an alias)")
    parser.add_argument("--games", type=int, default=1, help="number of rounds to play on the persistent session")
    parser.add_argument("--swap-seats", action="store_true", help="play each round twice with bots swapped across seats/decks (independent seeds by default)")
    parser.add_argument("--duplicate-seeds", action="store_true",
                        help="trusted offline benchmark ONLY: reuse the same seed across a swapped-seat pair (NEVER use with untrusted bots)")
    parser.add_argument("--seed", type=int, help="default: a fresh secret seed")
    parser.add_argument("--first-seat", type=int, choices=(0, 1), default=0)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", type=Path, help="replay a saved trace instead of playing")
    args = parser.parse_args()

    core = Core(args.core)
    if args.verify:
        payload = json.loads(args.verify.read_text(encoding="utf-8"))
        if "traces" in payload:
            for trace in payload["traces"]:
                verify(core, trace)
            print(f"verified ({len(payload['traces'])} games)")
        else:
            verify(core, payload)
            print("verified")
        return

    if args.timeout_ms is not None:
        if args.timeout_ms <= 0:
            parser.error("--timeout-ms must be positive")
        tc = TimeControl(grace_ms=args.timeout_ms, bank_ms=0, on_timeout=args.on_timeout)
    else:
        tc = TimeControl(
            grace_ms=args.grace_ms,
            bank_ms=args.bank_ms,
            bank_refill_ms=args.bank_refill_ms,
            on_timeout=args.on_timeout,
        )

    if args.games <= 0:
        parser.error("--games must be positive")
    if args.output and args.output.exists():
        parser.error("output path already exists")

    fmt_spec = core.format_spec(args.format, rotation_expansions=args.rotation_expansions)
    if args.decks_file:
        pool = json.loads(args.decks_file.read_text(encoding="utf-8"))
        decks = [pool[args.deck_0], pool[args.deck_1]]
    elif args.format == "rotation":
        decks = core.sample_format_decks(fmt_spec)
    else:
        fixtures = core.fixture_decks()
        decks = [fixtures[args.deck_0], fixtures[args.deck_1]]
    try:
        with ExitStack() as scope:
            bots = []
            for seat, command in enumerate((args.bot_0, args.bot_1)):
                bot = StdioBot(command, seat, tc.grace_ms + tc.bank_ms)
                scope.callback(bot.close)
                bots.append(bot)
            if args.games == 1 and not args.swap_seats:
                seed = args.seed if args.seed is not None else secrets.randbits(63)
                trace = run_match(core, bots, decks, seed, args.first_seat, format_spec=fmt_spec, time_control=tc)
                shutdown_bots(bots)
                result_out: dict[str, Any] = trace
                summary_keys = ("match_id", "format", "result", "requests_by_seat", "turn_passes_by_seat", "max_latency_ms_by_seat")
                summary = {k: trace[k] for k in summary_keys}
            else:
                series = run_series(
                    core, bots, decks, format_spec=fmt_spec, games=args.games, base_seed=args.seed,
                    first_seat=args.first_seat, swap_seats=args.swap_seats,
                    duplicate_seeds=args.duplicate_seeds, time_control=tc,
                )
                result_out = series
                summary = {
                    k: series[k]
                    for k in ("format", "games", "wins_by_bot", "win_rate_by_bot", "wins_by_seat", "draws_or_truncated")
                }
    except BotError as error:
        print(json.dumps({"status": "bot_error", "seat": error.seat, "code": error.code}))
        sys.exit(2)

    if args.output:
        with args.output.open("xb") as f:
            f.write(canonical(result_out) + b"\n")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
