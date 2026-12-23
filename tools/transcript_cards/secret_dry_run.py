"""A counts-only dry run of a seat's upload policy over transcript files (secret_policy.py): what WOULD be omitted and
what WOULD be held, per detector class. It opens no store, makes no checkpoint, freezes nothing, sends nothing and
writes nothing; its output is numbers and class names, never text, a path or a key. Each item the parser passes is also
read as it will be stored, as the uploader reads it before a freeze; "stored_form_only" counts the items only that
reading flags.

    python secret_dry_run.py --seat SEAT --dialect DIALECT [--max-backfill-h H] [--f3] FILE [FILE ...]
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (HERE, ROOT):                 # ROOT: the stored-form reading asks apps.context.validation, as the uploader does
    if _p not in sys.path:
        sys.path.insert(0, _p)

import context_parser as cp  # noqa: E402
import secret_policy  # noqa: E402
from screened_outbox import policy_texts  # noqa: E402


def _as_stored(item):
    """(hold, omit) classes the STORED form of one item shows: the reading the uploader makes of every item before a
    freeze (context_upload.SourcePass._screen_as_stored). A tool exchange is stored as JSON, where a line break is two
    characters, and a detector can then see a value the transcript never held (7 of 1,904 items of one real session).
    The uploader writes such an item as an omission, and a HOLD class holds its batch, so the dry run counts it so."""
    return secret_policy.classify(policy_texts(json.loads(cp.serialize(item))))


def dry_run(paths, seat, dialect, *, max_backfill_h=0.0, f3=False, now=None, policy=secret_policy.POLICY):
    """Counts over `paths`, each read whole and parsed in memory with the policy on. Nothing else happens."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    out = {"policy": policy, "files": 0, "files_unreadable": 0, "records": 0, "items": 0, "items_written": 0,
           "omitted_secret": 0, "omitted_other": 0, "skipped": {}, "batches_held": 0, "hold_classes": {},
           "screen_unavailable": 0, "stored_form_only": 0}
    skipped, hold_classes = collections.Counter(), collections.Counter()
    for path in paths:
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            out["files_unreadable"] += 1
            continue
        out["files"] += 1
        parser = cp.ContextParser(seat, dialect, namespace=cp.UNSCREENED_NAMESPACE, source_path=os.path.abspath(path),
                                  f3=f3, secret_policy_name=policy)
        if max_backfill_h > 0:
            parser.raise_floor((now - datetime.timedelta(hours=max_backfill_h)).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        for line in raw.decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                skipped["unreadable_line"] += 1
                continue
            out["records"] += 1
            try:
                parser.feed(record)
            except secret_policy.ScreenUnavailable:
                out["screen_unavailable"] += 1
            except Exception:                                  # noqa: BLE001 - a record the parser refuses is counted
                skipped["parser_refused"] += 1
        # The end of the file: a tool call still waiting for its result goes out as the uploader would send it once
        # it is due (result missing), and is screened then. Without this a key in a call with no result counted as
        # nothing, and the dry run called the transcript clear (GitHub Codex on #766, secret_dry_run.py:58).
        try:
            parser.flush_pending(everything=True)
        except secret_policy.ScreenUnavailable:
            out["screen_unavailable"] += 1
        held = {batch for batch, _classes in parser.secret_holds}
        for item in parser.items:
            out["items"] += 1
            if item.get("item") == "omitted":
                out["omitted_secret" if item.get("omitted_reason") == "secret" else "omitted_other"] += 1
                continue
            # What the parser passed is read once more as it will be stored (issue #768 item 6): without this the dry
            # run called an item written that the upload omits, and missed the hold a HOLD class there puts on its batch.
            try:
                hold, omit = _as_stored(item) if item.get("kind") == "item" else ((), ())
            except Exception:                                  # noqa: BLE001 - whatever failed, the screen did not run
                out["screen_unavailable"] += 1
                hold, omit = (), ()
            if not (hold or omit):
                out["items_written"] += 1
                continue
            # One part of a longer exchange is not rewritten by the uploader: the screen before the freeze refuses it,
            # which holds the batch whatever the class. Counted as not written either way.
            out["stored_form_only"] += 1
            out["omitted_secret"] += 1
            if hold or item.get("parts", 1) != 1:
                held.add(item.get("batch"))
                hold_classes.update(hold or omit)
        for reason, _ref in parser.skipped:
            skipped[str(reason)] += 1
        out["batches_held"] += len(held)
        for _batch, classes in parser.secret_holds:
            hold_classes.update(classes)
    out["skipped"], out["hold_classes"] = dict(sorted(skipped.items())), dict(sorted(hold_classes.items()))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="+")
    ap.add_argument("--seat", required=True)
    ap.add_argument("--dialect", required=True, choices=cp.DIALECTS)
    ap.add_argument("--max-backfill-h", type=float, default=0.0)
    ap.add_argument("--f3", action="store_true")
    a = ap.parse_args(argv)
    print(json.dumps(dry_run(a.files, a.seat, a.dialect, max_backfill_h=a.max_backfill_h, f3=a.f3), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
