"""`meshy_node board-claim-windows`: one JSON line per claim interval, the claim side of a cost report's join of
sessions to claims.

The tracing report matches a contributor's session to the claim it belongs to by PERSON plus TIME SPAN: the session's
span inside claimed_at..ended_at of a claim whose holder is that person. A seat holder never matches a person's session.
This file only says who held which item when; it reads no transcript and prices nothing.

READ ONLY. Each item is read through board_claim's own `show` with expire=False (the queue view's dry-run read, pxx
23fa5f P2-1): it writes nothing, not even the lazy expiry. One claim document per item; the line describes the CURRENT
holding of that document (its latest generation). EARLIER GENERATIONS ARE NOT LISTED (the document keeps only the
latest; a gap the report must state when a person took the same item twice).

A line (schema claim-window/1):
  item, generation, state, claim_schema,
  taker_kind  "seat" | "person" | null,
  holder      "seat:<name>" | "person:<board user id>" | null,
  claimed_at, claimed_at_basis   "board_revision" (the first board revision of this holding) | "record" (the claim's
                                 own firstClaimedAt) | null,
  ended_at, ended_at_basis       "released_at" | "handed_back_at" | "expired_at" | "document_updated" (the claim
                                 document's last write, for done and other ended states without their own time) | null
                                 (still held),
  history     "current_only" (the line covers the document's current holding only, see EARLIER GENERATIONS),
  read_at     always present; the report uses it as the provisional end of a holding still open (txxxx).
All times are UTC ISO 8601 with a Z; a time without a zone is dropped (null), never guessed.
An item whose claim cannot be read is one line with "unreadable" and its reason, never dropped.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Iterable

from . import board_claim as bc

SCHEMA = "claim-window/1"
#: Every line says what part of the item's claim history it covers (txxxx): only the current holding of the
#: claim document. A session inside an EARLIER holding finds no window; the report shows it as unmatched because of
#: history, not as "no claim".
HISTORY = "current_only"
#: Reads of one claim before its line is given up as changing (see _one).
READ_TRIES = 3
#: States in which the holding is over.
ENDED = frozenset({"released", "done", "handed_back", "expired"})


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) and v.strip() else None


def _utc(v: Any) -> str | None:
    """A time from the board or a claim as UTC ISO 8601 with a Z (txxxx: session times are UTC with Z, so a
    naive or offset time would shift a window). None when it is missing or not a time with a zone."""
    if not _text(v):
        return None
    try:
        t = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        return None
    try:
        return _iso(t.timestamp())
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("claim timestamp is outside the supported UTC range") from exc


def _holder(rec: dict) -> tuple[str | None, str | None]:
    """(taker_kind, "seat:<name>" | "person:<uid>") from the record, whatever its schema."""
    wire = _text(rec.get("wire_holder"))
    if wire and (wire.startswith("seat:") or wire.startswith("person:")):
        return wire.split(":", 1)[0], wire
    kind = _text(rec.get("taker_kind"))
    if kind == "person" and _text(rec.get("board_user_id")):
        return "person", "person:%s" % rec["board_user_id"]
    holder = _text(rec.get("holder")) or _text(rec.get("seat_name"))
    if rec.get("schema") == bc.SKILL_SCHEMA:
        return ("person", "person:%s" % holder) if holder else ("person", None)
    return ("seat", "seat:%s" % holder) if holder else (kind, None)


def window(item: str, rep: dict, doc: dict | None, read_at: float) -> dict:
    """One claim-window/1 line from board_claim's `show` report and the claim document it read."""
    rec = rep.get("record") or {}
    kind, holder = _holder(rec)
    state = _text(rec.get("state"))
    if rep.get("person_claim"):
        state = "claimed" if rep.get("person_claim_live") else ("released" if rec.get("person_released_at")
                                                                 else "expired")
    claimed_at, c_basis = _utc(rep.get("claimed_at")), "board_revision"
    if claimed_at is None:
        claimed_at, c_basis = _utc(rec.get("first_claimed_at")), "record"
    if claimed_at is None:
        c_basis = None
    ended_at, e_basis = None, None
    if state in ENDED:
        for field, basis in (("released_at", "released_at"), ("person_released_at", "released_at"),
                             ("handed_back_at", "handed_back_at")):
            if _utc(rec.get(field)):
                ended_at, e_basis = _utc(rec[field]), basis
                break
        if ended_at is None and state == "expired":
            at = _utc(rec.get("expires_at")) or _utc(rec.get("person_expires_at"))
            if at:
                ended_at, e_basis = at, "expired_at"
        if ended_at is None and _utc((doc or {}).get("updatedAt")):
            ended_at, e_basis = _utc(doc["updatedAt"]), "document_updated"
    gen = rec.get("generation")
    return {"schema": SCHEMA, "item": item, "generation": gen if type(gen) is int else None, "state": state,
            "claim_schema": _text(rec.get("schema")), "taker_kind": kind, "holder": holder,
            "claimed_at": claimed_at, "claimed_at_basis": c_basis, "ended_at": ended_at, "ended_at_basis": e_basis,
            "history": HISTORY, "read_at": _iso(read_at)}


def windows(board: bc.ClaimBoard, items: Iterable[str], now: float) -> list[dict]:
    """A line per item that has a claim document (items without one are skipped), in the order given, each item once
    (pxx: a repeated item would put the same window in the report twice)."""
    me = bc.Me("claim-windows", "")
    out = []
    for item in dict.fromkeys(items):
        out.extend(_one(board, me, item, now))
    return out


def _unreadable(item: str, why: str, now: float) -> dict:
    return {"schema": SCHEMA, "item": item, "unreadable": why[:160], "history": HISTORY, "read_at": _iso(now)}


def _one(board: bc.ClaimBoard, me: bc.Me, item: str, now: float) -> list[dict]:
    """One item's line from ONE revision of its claim document (Codex on #668, pxx): the document is read,
    then `show`, then the document again; the line is made only when both document reads name the same revision, so
    the record and the end time it falls back on (the document's updatedAt) belong together. A claim that keeps
    changing while read is an `unreadable` line after READ_TRIES, never a line with a stale end time."""
    for _ in range(READ_TRIES):
        try:
            before = board.doc(item)
        except LookupError as exc:
            return [_unreadable(item, str(exc), now)]
        if before is None:
            return []
        try:
            rep = bc.run("show", item, board, me, now=now, expire=False)
            after = board.doc(item)
        except (bc.Refused, bc.Lost, LookupError, ValueError, TypeError, KeyError, AttributeError) as exc:
            return [_unreadable(item, "%s: %s" % (type(exc).__name__, str(exc)[:140]), now)]
        if after is not None and after.get("latestRevisionId") == before.get("latestRevisionId"):
            try:
                return [window(item, rep, after, now)]
            except (ValueError, OverflowError, OSError) as exc:
                return [_unreadable(item, "%s: %s" % (type(exc).__name__, str(exc)[:140]), now)]
    return [_unreadable(item, "the claim changed while it was read, %d times; the next run reads it again"
                        % READ_TRIES, now)]


def get_only(call):
    """`call` with every board request refused unless it is a GET (pxx P3): read-only by the transport, not
    only by the code path, since the board tool is a generic request tool."""
    def guarded(tool, args):
        if tool != "planboardApiRequest" or (args or {}).get("method") != "GET":
            raise ValueError("board-claim-windows reads only: refused %s %s" % (tool, (args or {}).get("method")))
        return call(tool, args)
    return guarded


def items_from_view(body: str | None) -> list[str]:
    """The items the queue view's machine data lists (board_queue.previous), in its order, each once. [] when the
    view has no readable machine data (the caller says so; it never means "no claims")."""
    from . import board_queue
    seen, out = set(), []
    for row in board_queue.previous(body).get("items") or []:
        item = row.get("item") if isinstance(row, dict) else None
        if isinstance(item, str) and board_queue.is_id(item) and item not in seen:
            seen.add(item)
            out.append(item)
    return out


__all__ = ["ENDED", "HISTORY", "SCHEMA", "get_only", "items_from_view", "window", "windows"]
