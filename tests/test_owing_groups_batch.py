"""graph._owing_groups reads peers a bounded number of times, whatever the number of owing labels.

It used to call views.labels_for once per candidate peer, and each call scans every peers row
(apps/peers/names.py uncontested) to decide whether a name is contested: a seat owed by 20 labels
paid about 20 full scans of peers, 390-620 ms per /awaiting and /to-close call on production
(read-only A/B, 6 Dec 2026). It now resolves every candidate in one views.labels_for_peers call.

Two things are checked: the groups are exactly what the per-peer reading gives (roster labels, a
contested name, a name the roster gives another peer, the peer-<id8> fallback, an unknown label),
and the full scan of peers runs at most once. The second assertion is the one the old code fails.

Run:  pytest tests/test_owing_groups_batch.py -q     (needs no database)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from apps.memoryskills import handlers  # noqa: E402
from apps.mesh import graph, views  # noqa: E402

P_ROSTER = "11111111-1111-4111-8111-111111111111"    # roster "oxxxxxx", peers.name "hz-box"
P_NAMED = "22222222-2222-4222-8222-222222222222"     # peers.name "txxxx", uncontested
P_DUP1 = "33333333-3333-4333-8333-333333333333"      # peers.name "shared", also held by P_DUP2
P_DUP2 = "44444444-4444-4444-8444-444444444444"      # peers.name "Shared" (contested by case folding)
P_SHADOW = "55555555-5555-4555-8555-555555555555"    # peers.name "oxxxxxx": the roster gives it to P_ROSTER
P_FALLBACK = "66666666-6666-4666-8666-666666666666"  # blank name, reached only as peer-66666666
P_MANY = ["7777777%d-7777-4777-8777-777777777777" % i for i in range(10)]

ROWS = [(P_ROSTER, "hz-box"), (P_NAMED, "txxxx"), (P_DUP1, "shared"), (P_DUP2, "Shared"),
        (P_SHADOW, "oxxxxxx"), (P_FALLBACK, "  ")] + [(p, "seat-%d" % i) for i, p in enumerate(P_MANY)]
FULL_SCAN = "SELECT id, name FROM peers"


class _Cursor:
    def __init__(self, log):
        self.log, self.rows = log, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql)
        if sql == FULL_SCAN:
            self.rows = list(ROWS)
        elif sql == "SELECT id, name FROM peers WHERE name = ANY(%s)":
            self.rows = [(p, n) for p, n in ROWS if n in params[0]]
        elif sql == "SELECT id FROM peers WHERE substr(id::text, 1, 8) = ANY(%s)":
            self.rows = [(p,) for p, _ in ROWS if p[:8] in params[0]]
        elif sql == "SELECT id::text, name FROM peers WHERE id = ANY(%s::uuid[])":
            self.rows = [(p, n) for p, n in ROWS if p in params[0]]
        elif sql == "SELECT name FROM peers WHERE id = %s":
            self.rows = [(n,) for p, n in ROWS if p == params[0]]
        else:
            raise AssertionError("unexpected statement: " + sql)

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Conn:
    def __init__(self):
        self.log = []

    def cursor(self, **kw):
        return _Cursor(self.log)


def _per_peer(conn, owing_labels):
    """The reading _owing_groups gave before the batch: one labels_for per candidate peer."""
    candidates = {label: set() for label in owing_labels}
    fallback = {label[5:]: label for label in owing_labels if len(label) == 13 and label.startswith("peer-")}
    for p, n in ROWS:
        if n in candidates:
            candidates[n].add(p)
        if p[:8] in fallback:
            candidates[fallback[p[:8]]].add(p)
    for p, roster in handlers._ROSTER_LABELS.items():
        if roster in candidates:
            candidates[roster].add(p)
    groups = {}
    for label, ids in candidates.items():
        owners = [lab for lab in ([x["label"] for x in views.labels_for(conn, p)] for p in sorted(ids)) if label in lab]
        groups[label] = sorted(set(owners[0])) if len(owners) == 1 else [label]
    return groups


def test_owing_groups_match_the_per_peer_reading_in_one_scan_of_peers():
    before = dict(handlers._ROSTER_LABELS)
    try:
        handlers.prime_roster_labels(json.dumps({"peers": {P_ROSTER: "oxxxxxx"}}).encode())
        owing = (["oxxxxxx", "hz-box", "txxxx", "shared", "Shared", "peer-66666666", "nobody"]
                 + ["seat-%d" % i for i in range(10)])
        conn = _Conn()
        got = graph._owing_groups(conn, owing)
        assert got == _per_peer(_Conn(), owing)
        assert got["oxxxxxx"] == sorted(["oxxxxxx", "hz-box", "peer-11111111"])
        assert got["hz-box"] == got["oxxxxxx"]
        assert got["txxxx"] == sorted(["txxxx", "peer-22222222"])
        assert got["shared"] == ["shared"] and got["Shared"] == ["Shared"]     # contested: stands alone
        assert got["peer-66666666"] == ["peer-66666666"]
        assert got["nobody"] == ["nobody"]
        assert got["seat-3"] == sorted(["seat-3", "peer-77777773"])
        # 17 owing labels, 16 candidate peers: the old code scanned peers once per named candidate.
        assert conn.log.count(FULL_SCAN) <= 1, conn.log.count(FULL_SCAN)
        assert len(conn.log) <= 4, conn.log
    finally:
        handlers.prime_roster_labels(json.dumps({"peers": before}).encode())


def test_no_owing_labels_reads_nothing_beyond_the_candidate_lookups():
    conn = _Conn()
    assert graph._owing_groups(conn, []) == {}
    assert FULL_SCAN not in conn.log
