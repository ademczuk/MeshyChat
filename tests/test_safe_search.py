"""POST /v1/mesh/safe-search (apps/meshsem/safesearch.py, docs/DIVERGENCES.md 114) through the REAL urlconf, with a real
peer bearer and a real database, on SYNTHETIC rows only. No model host: the route is lexical only, and each test builds
the in-process lexical index from its own rows (the route never loads it).

uxxx's pass bar (SAFE-SEARCH-DESIGN-r1, part 5) and oxxxxxx's acceptance (e5b087), test by test:
  (a) / G1 no response field carries text: test_a_mail_answer_is_pointers_only_and_quotes_no_body,
      test_a_transcript_answer_is_pointers_only
  (b) / G2 only the asker's own mail: test_only_the_askers_own_mail_is_returned
      G2 only the asker's own transcript entries: test_only_the_askers_own_transcript_chunks_are_returned
  (c) no excluded key or thread: test_excluded_keys_and_threads_never_come_back
  (d) / G4 the canary query is nowhere: test_the_query_is_never_logged_echoed_or_stored
  (e) / G3 busy, low memory, memory unknown, not warmed and the caps refuse: test_each_refusal_fires_when_forced
  (f) / G3 a Codex seat and a seat without an allow entry are refused: test_codex_seats_and_unlisted_seats_are_refused
  (g) no full index load from a safe search: test_a_safe_search_never_loads_or_refreshes_the_index
  off switch: test_the_off_switch_and_a_removed_allow_entry_refuse_the_next_request

Run:  pytest tests/test_safe_search.py -q -p no:cacheprovider
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import sys
import time
import uuid
from pathlib import Path

import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DSN = os.environ.get("MESHY_TEST_DSN",
                     "postgresql://meshychat_owner:change-me@127.0.0.1:5434/meshy_django")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meshychat.settings")
os.environ.setdefault("MESHY_ALLOWED_HOSTS", "testserver,127.0.0.1,localhost")

ISSUER = "meshy-safe-search-test-issuer"
_key = ed25519.Ed25519PrivateKey.generate()
PRIV = _key.private_bytes(encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8,
                          encryption_algorithm=serialization.NoEncryption())
PUB = _key.public_key().public_bytes(encoding=serialization.Encoding.PEM,
                                     format=serialization.PublicFormat.SubjectPublicKeyInfo)

import django  # noqa: E402
from django.conf import settings as dj_settings  # noqa: E402

if not dj_settings.configured:  # pragma: no cover
    django.setup()

import jwt as pyjwt  # noqa: E402
from django.test import Client, override_settings  # noqa: E402

from apps.memoryskills import handlers as memory_handlers  # noqa: E402
from apps.mesh import projection as mesh_projection  # noqa: E402
from apps.meshsem import fullload, lexical, safesearch, search, spaces  # noqa: E402
from tests.fixtures import meshsem_db as db  # noqa: E402
from tests.fixtures import signed_rows as sr  # noqa: E402

AUDIT_KEY = "ab" * 32
URL = "/v1/mesh/safe-search"


def _bearer(peer_id) -> dict:
    now = int(_dt.datetime.now(_dt.timezone.utc).timestamp())
    claims = {"sub": str(peer_id), "iss": ISSUER, "iat": now, "exp": now + 300, "aud": "peer", "scopes": []}
    return {"HTTP_AUTHORIZATION": "Bearer " + pyjwt.encode(claims, PRIV, algorithm="EdDSA")}


def _internal(conn):
    """A transaction with app.server_internal set, for the audit table's RLS (sql_meshychat/064)."""
    tx = conn.transaction()
    tx.__enter__()
    conn.execute("SELECT set_config('app.server_internal', '1', true)")
    return tx


class World:
    """One test's seats, rows, settings and in-process lexical index."""

    def __init__(self, owner, tmp_path, monkeypatch):
        self.owner, self.tmp = owner, tmp_path
        self.tag = uuid.uuid4().hex[:8]
        self.space = db.make_space("safe" + self.tag)
        monkeypatch.setitem(spaces.SPACES, self.space.name, self.space)
        self.ctx_ns = f"shared/safe-ctx-{self.tag}"
        self.exclude = tmp_path / "exclude.json"
        self.exclude.write_text(json.dumps({"keys": [], "threads": []}))
        self.seats = {}
        for name in ("asker", "other", "third", "codex"):
            p = db.peer(owner, f"{name}-{self.tag}")
            p["label"] = f"{name}-{self.tag}" if name != "codex" else f"codex-{self.tag}"
            db.grant(owner, p, "read")
            self.seats[name] = p
        self.roster_before = memory_handlers.roster_labels()
        memory_handlers.set_roster_labels({str(p["peer_id"]): p["label"] for p in self.seats.values()})
        self.allow = [self.entry("asker", scopes=["mail", "transcript"])]
        self.free = 8 * 1024 ** 3
        monkeypatch.setattr(safesearch, "read_free_memory", lambda: self.free)
        self._ctx = None
        self.configure()
        search.forget()

    def entry(self, name, *, runtime="claude", scopes=("mail",), label=None) -> dict:
        p = self.seats[name]
        return {"peer_id": str(p["peer_id"]), "label": label or p["label"], "runtime": runtime, "scopes": list(scopes)}

    def configure(self, **over):
        if self._ctx is not None:
            self._ctx.disable()
        conf = dict(ROOT_URLCONF="meshychat.urls", ALLOWED_HOSTS=["*"], MESHY_DSN=DSN, MESHY_JWT_PUBLIC_KEY_PEM=PUB,
                    MESHY_JWT_ISSUER=ISSUER, MESHY_DPOP_ENFORCE=False, MESHY_SEMANTIC_SPACE=self.space.name,
                    MESHY_EMBED_FORBIDDEN_ROWS=True, MESHY_CONTEXT_NAMESPACE=self.ctx_ns, MESHY_SAFE_SEARCH=True,
                    MESHY_SAFE_SEARCH_ALLOW=json.dumps(self.allow), MESHY_SAFE_SEARCH_AUDIT_KEY=AUDIT_KEY,
                    MESHY_SAFE_SEARCH_EXCLUDE_FILE=str(self.exclude), MESHY_MODEL_PROVIDERS=[])
        conf.update(over)
        self._ctx = override_settings(**conf)
        self._ctx.enable()

    def close(self):
        if self._ctx is not None:
            self._ctx.disable()
        memory_handlers.set_roster_labels(self.roster_before)
        search.forget()

    # -------------------------------------------------------------- mail
    def mail(self, author: str, body: str, *, to=(), cc=(), thread=None) -> dict:
        value = {"body": body, "from": self.seats[author]["label"], "to": list(to), "type": "info"}
        if cc:
            value["cc"] = list(cc)
        if thread:
            value["thread_id"] = thread
        return db.row(self.owner, self.seats[author], value, embed_policy="allowed")

    def warm(self, rows: list[dict], bodies: list[str], *, project: bool = True, index: bool = True) -> None:
        """Write each row's lexical row (mesh_lexical, as the embed job would) and build the in-process index from the
        same terms, as a refresh would; mark it loaded. project=False leaves the edge projection behind."""
        if project:
            for _ in range(200):
                if not mesh_projection.catch_up(self.owner).more:
                    break
        lex = search.lexical_index_for(self.space)
        with self.owner.transaction():
            self.owner.execute("SELECT set_config('app.server_internal', '1', true), "
                               "set_config('app.projection_writer', '1', true)")
            for r, body in zip(rows, bodies):
                lexemes, tfs = lexical.terms(body)
                sha = hashlib.sha256(body.encode()).hexdigest()
                self.owner.execute("INSERT INTO mesh_lexical (src_id, src_key, src_version, space, derivation, "
                                   "text_sha256, lexemes, tfs, recorded_at) VALUES (%s,%s,1,%s,%s,%s,%s,%s,now()) "
                                   "ON CONFLICT (src_id, space) DO NOTHING",
                                   (r["id"], r["key"], self.space.name, lexical.DERIVATION, sha, lexemes, tfs))
                if index:
                    lex.put(str(r["id"]), sha, lexemes, tfs)
        lex.loaded_mono = time.monotonic()

    # -------------------------------------------------------------- transcripts
    def namespace_for_ctx(self):
        holder = db.ensure_namespace(self.owner)
        self.owner.execute("INSERT INTO shared_memory_namespace (namespace, owner_peer_id, owner_owner_id, "
                           "claimant_plane, ephemeral, retention_policy) VALUES (%s,%s,%s,'dev',FALSE,'keep_all') "
                           "ON CONFLICT DO NOTHING", (self.ctx_ns, holder[0], holder[1]))

    def chunk(self, writer: str, seat_label: str, words: str, *, src="s1", gen=1, batch=1, first=0,
              item_writer: str | None = None, item_policy: str | None = None,
              manifest_policy: str | None = None) -> str:
        """One manifest row WRITTEN BY writer's peer, its item row (written by item_writer, else the same peer), and one
        indexed chunk of it filed under seat_label."""
        p = self.seats[writer]
        ip = self.seats[item_writer or writer]
        ikey = f"ctx/{seat_label}/{src}/{gen:04d}/{batch:06d}/{first:010d}"
        sr.insert(self.owner, sr.row(ip["peer_id"], ip["owner_id"], self.ctx_ns, ikey,
                                     {"schema": "context.v1", "kind": "item", "seat": seat_label, "src": src,
                                      "gen": gen, "batch": batch, "ord": first, "item": "user_text"},
                                     **({"embed_policy": item_policy} if item_policy else {})))
        key = f"ctxm/{seat_label}/{src}/{gen:04d}/{batch:06d}"
        rid = uuid.uuid4()
        value = {"schema": "context.v1", "kind": "manifest", "seat": seat_label, "src": src, "gen": gen,
                 "batch": batch, "first": first, "last": first, "items": [[first, "0" * 64]],
                 "counts": {"written": 1, "omitted_secret": 0, "omitted_client_name": 0, "omitted_too_large": 0}}
        sr.insert(self.owner, sr.row(p["peer_id"], p["owner_id"], self.ctx_ns, key, value, rid=rid,
                                     **({"embed_policy": manifest_policy} if manifest_policy else {})))
        sha = hashlib.sha256(words.encode() + rid.bytes).hexdigest()
        lexemes, tfs = lexical.terms(words)
        now = _dt.datetime.now(_dt.timezone.utc)
        self.owner.execute("INSERT INTO mesh_ctx_lexical (space, text_sha256, derivation, lexemes, tfs) "
                           "VALUES (%s,%s,%s,%s,%s)", (self.space.name, sha, lexical.DERIVATION, lexemes, tfs))
        self.owner.execute("INSERT INTO mesh_ctx_chunks (src_id, space, namespace, chunk_no, seat, src, gen, batch, "
                           "project, first_ord, last_ord, char_start, char_end, time_first, time_last, text_sha256, "
                           "current) VALUES (%s,%s,%s,0,%s,%s,%s,%s,NULL,%s,%s,0,10,%s,%s,%s,TRUE)",
                           (rid, self.space.name, self.ctx_ns, seat_label, src, gen, batch, first, first, now, now,
                            sha))
        return key

    # -------------------------------------------------------------- requests and the audit
    def ask(self, client, who: str, q: str, **body):
        payload = {"q": q, **body}
        return client.post(URL, data=json.dumps(payload), content_type="application/json",
                           **_bearer(self.seats[who]["peer_id"]))

    def audit_rows(self, who: str) -> list[dict]:
        with psycopg.connect(DSN, autocommit=True) as c:
            with c.transaction():
                c.execute("SELECT set_config('app.server_internal', '1', true)")
                cur = c.execute("SELECT row_to_json(a)::text FROM safe_search_audit a WHERE peer_id = %s ORDER BY id",
                                (str(self.seats[who]["peer_id"]),))
                return [json.loads(r[0]) for r in cur.fetchall()]


@pytest.fixture()
def owner():
    with psycopg.connect(DSN, autocommit=True) as c:
        db.ensure_namespace(c)
        yield c


@pytest.fixture()
def world(owner, tmp_path, monkeypatch):
    w = World(owner, tmp_path, monkeypatch)
    yield w
    w.close()


@pytest.fixture()
def client():
    return Client()


def _keys(resp) -> list[str]:
    assert resp.status_code == 200, resp.content[:300]
    return [h["key"] for h in resp.json()["hits"]]


# ======================================================================= (a) pointers only

TOP_MAIL = {"scope", "k", "hits", "truncated"}
TOP_TRANSCRIPT = {"scope", "k", "hits", "truncated"}


def test_a_mail_answer_is_pointers_only_and_quotes_no_body(client, world):
    w = world
    bodies = [f"zqplant{w.tag} secret held name planted-body-one {w.tag}",
              f"zqplant{w.tag} another planted body two with words {w.tag}"]
    rows = [w.mail("other", bodies[0], to=[w.seats["asker"]["label"]], thread=f"t-{w.tag}"),
            w.mail("asker", bodies[1], to=[w.seats["other"]["label"]])]
    w.warm(rows, bodies)
    r = w.ask(client, "asker", f"zqplant{w.tag}")
    assert r.status_code == 200, r.content[:300]
    body = r.json()
    assert set(body) == TOP_MAIL
    assert body["hits"], "control: both rows are the asker's own and match"
    for h in body["hits"]:
        assert tuple(h) == safesearch.MAIL_HIT_FIELDS, h
    raw = r.content.decode()
    for b in bodies:
        for word in ("planted-body-one", "planted body two", "secret held name", b):
            assert word not in raw, word
    assert f"zqplant{w.tag}" not in raw, "the query is never echoed"
    assert {h["key"] for h in body["hits"]} == {rows[0]["key"], rows[1]["key"]}


# ======================================================================= (b) own mail only

def test_only_the_askers_own_mail_is_returned(client, world):
    w = world
    me, other, third = (w.seats[n]["label"] for n in ("asker", "other", "third"))
    term = f"zqown{w.tag}"
    spec = {
        "sent by me": ("asker", dict(to=[other])),
        "to me": ("other", dict(to=[me])),
        "cc me": ("other", dict(to=[third], cc=[me])),
        "to all": ("other", dict(to=["all"])),
        "to me, upper case": ("other", dict(to=[me.upper()])),
        "not mine: to third": ("other", dict(to=[third])),
        "not mine: cc third": ("other", dict(to=[other], cc=[third])),
        "not mine: my name only in the body": ("third", dict(to=[other])),
    }
    rows, bodies, keys = [], [], {}
    for name, (author, kw) in spec.items():
        text = f"{term} {name} {me}"
        r = w.mail(author, text, **kw)
        rows.append(r)
        bodies.append(text)
        keys[name] = r["key"]
    w.warm(rows, bodies)
    got = set(_keys(w.ask(client, "asker", term)))
    mine = {keys[n] for n in spec if not n.startswith("not mine")}
    assert got == mine, {n for n, k in keys.items() if k in got ^ mine}


def test_a_peers_free_text_name_does_not_widen_whose_mail_it_is(client, world):
    """Only the ROSTER label counts: a peers.name spelled like another seat's label reaches none of its mail."""
    w = world
    third = w.seats["third"]["label"]
    w.owner.execute("UPDATE peers SET name = %s WHERE id = %s", (third, w.seats["asker"]["peer_id"]))
    term = f"zqname{w.tag}"
    r1 = w.mail("other", f"{term} for third", to=[third])
    w.warm([r1], [f"{term} for third"])
    assert _keys(w.ask(client, "asker", term)) == []


# ======================================================================= (c) exclusions

def test_excluded_keys_and_threads_never_come_back(client, world):
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqexcl{w.tag}"
    texts = [f"{term} one", f"{term} two", f"{term} three"]
    keep = w.mail("other", texts[0], to=[me])
    by_key = w.mail("other", texts[1], to=[me])
    by_thread = w.mail("other", texts[2], to=[me], thread=f"held-thread-{w.tag}")
    w.warm([keep, by_key, by_thread], texts)
    assert set(_keys(w.ask(client, "asker", term))) == {keep["key"], by_key["key"], by_thread["key"]}, "control"
    w.exclude.write_text(json.dumps({"keys": [by_key["key"]], "threads": [f"held-thread-{w.tag}"]}))
    safesearch._exclusions_cache["entry"] = None
    assert _keys(w.ask(client, "asker", term)) == [keep["key"]]
    audit = w.audit_rows("asker")[-1]
    assert by_key["key"] not in audit["result_keys"] and by_thread["key"] not in audit["result_keys"]


def test_a_missing_or_broken_exclusion_list_refuses(client, world):
    w = world
    w.exclude.write_text("not json")
    safesearch._exclusions_cache["entry"] = None
    r = w.ask(client, "asker", "anything")
    assert r.status_code == 503 and r.json()["error"] == "E_SAFE_SEARCH_MISCONFIGURED"
    w.configure(MESHY_SAFE_SEARCH_EXCLUDE_FILE=None)
    assert w.ask(client, "asker", "anything").json()["error"] == "E_SAFE_SEARCH_MISCONFIGURED"
    w.configure(MESHY_SAFE_SEARCH_AUDIT_KEY="ab" * 8)          # 8 bytes: too short
    assert w.ask(client, "asker", "anything").json()["error"] == "E_SAFE_SEARCH_MISCONFIGURED"


# ======================================================================= (d) the canary query

def test_the_query_is_never_logged_echoed_or_stored(client, world, caplog, capfd):
    w = world
    canary = f"CANARY{w.tag}zz held-name-canary"
    me = w.seats["asker"]["label"]
    text = f"{canary} in a planted body"
    row = w.mail("other", text, to=[me])
    w.warm([row], [text])
    caplog.set_level(logging.DEBUG)
    outcomes = []
    for body in ({"q": canary}, {"q": canary, "k": 11}, {"q": canary, "scope": "transcript"},
                 {"q": canary + "x" * 300}):
        r = w.ask(client, "asker", **body)
        outcomes.append(r.status_code)
        assert canary.split()[0] not in r.content.decode(), body
    assert outcomes[0] == 200 and outcomes[1] == 422 and outcomes[3] == 422, outcomes
    out, err = capfd.readouterr()
    for place, text_ in (("log", caplog.text), ("stdout", out), ("stderr", err)):
        assert canary.split()[0] not in text_ and "held-name-canary" not in text_, place
    rows = w.audit_rows("asker")
    assert len(rows) == 4
    for a in rows:
        dumped = json.dumps(a)
        assert canary.split()[0] not in dumped and "held-name-canary" not in dumped
    assert rows[0]["query_hmac"] == safesearch.query_digest(bytes.fromhex(AUDIT_KEY), canary)
    assert rows[0]["outcome"] == "ok" and rows[0]["result_keys"] == [row["key"]]


# ======================================================================= (e) refusals

def test_each_refusal_fires_when_forced(client, world):
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqref{w.tag}"
    row = w.mail("other", f"{term} body", to=[me])

    w.warm([row], [f"{term} body"])
    assert _keys(w.ask(client, "asker", term)) == [row["key"]], "control: answers once warmed"

    # busy: another safe search holds the process-wide lock; refused at once, not queued
    assert safesearch._lock.acquire(blocking=False)
    try:
        t = time.monotonic()
        r = w.ask(client, "asker", term)
        assert time.monotonic() - t < 2.0
        assert r.status_code == 503 and r.json()["error"] == "E_SAFE_SEARCH_BUSY" and r["Retry-After"] == "5"
    finally:
        safesearch._lock.release()

    # low memory, then memory that cannot be read
    w.free = 900 * 1024 * 1024
    r = w.ask(client, "asker", term)
    assert r.status_code == 503 and r.json()["error"] == "E_SAFE_SEARCH_LOW_MEMORY"
    w.free = None
    assert w.ask(client, "asker", term).json()["error"] == "E_SAFE_SEARCH_MEMORY_UNKNOWN"
    w.free = 2 * 1024 ** 3
    w.configure(MESHY_SAFE_SEARCH_MIN_FREE_MB=4096)
    assert w.ask(client, "asker", term).json()["error"] == "E_SAFE_SEARCH_LOW_MEMORY", "the floor is a setting"
    w.configure()

    # caps: the query length and k
    r = w.ask(client, "asker", "q" * 201)
    assert r.status_code == 422 and r.json()["error"] == "E_SAFE_SEARCH_CAP"
    r = w.ask(client, "asker", term, k=11)
    assert r.status_code == 422 and r.json()["error"] == "E_SAFE_SEARCH_CAP"
    assert w.ask(client, "asker", "q" * 200, k=10).status_code == 200, "control: at the caps it answers"

    # the daily cap: 20 answered searches in 24 hours
    answered = sum(1 for a in w.audit_rows("asker") if a["outcome"] == "ok")
    with w.owner.transaction():
        w.owner.execute("SELECT set_config('app.server_internal', '1', true)")
        for _ in range(safesearch.DAILY_LIMIT - answered):
            w.owner.execute("INSERT INTO safe_search_audit (peer_id, scope, n_results, outcome, duration_ms) "
                            "VALUES (%s, 'mail', 0, 'ok', 1)", (str(w.seats["asker"]["peer_id"]),))
    r = w.ask(client, "asker", term)
    assert r.status_code == 429 and r.json()["error"] == "E_SAFE_SEARCH_DAILY_CAP"

    outcomes = [a["outcome"] for a in w.audit_rows("asker")]
    for o in ("busy", "low_memory", "memory_unknown", "capped", "ok"):
        assert o in outcomes, (o, outcomes)


# ======================================================================= (f) who may ask

def test_codex_seats_and_unlisted_seats_are_refused(client, world):
    w = world
    term = f"zqwho{w.tag}"
    row = w.mail("other", f"{term} x", to=["all"])
    w.warm([row], [f"{term} x"])
    assert w.ask(client, "asker", term).status_code == 200, "control"

    r = w.ask(client, "third", term)                                     # no allow entry
    assert r.status_code == 403 and r.json()["error"] == "E_SAFE_SEARCH_NOT_ALLOWED"

    w.allow = [w.entry("asker"), w.entry("codex")]                       # a Codex seat, even when listed
    w.configure()
    r = w.ask(client, "codex", term)
    assert r.status_code == 403 and r.json()["error"] == "E_SAFE_SEARCH_CODEX_REFUSED"

    w.allow = [w.entry("asker"), w.entry("third", runtime="codex")]     # a listed seat whose runtime is not Claude
    w.configure()
    assert w.ask(client, "third", term).json()["error"] == "E_SAFE_SEARCH_CODEX_REFUSED"

    w.allow = [w.entry("asker"), w.entry("third", label=w.seats["other"]["label"])]   # an entry naming another label
    w.configure()
    assert w.ask(client, "third", term).json()["error"] == "E_SAFE_SEARCH_NOT_ALLOWED"

    w.allow = [w.entry("asker", scopes=["mail"])]                       # transcripts need their own scope
    w.configure()
    assert w.ask(client, "asker", term, scope="transcript").json()["error"] == "E_SAFE_SEARCH_NOT_ALLOWED"
    assert [a["outcome"] for a in w.audit_rows("codex")] == ["codex"]


def test_mail_scope_still_needs_the_namespace_read_grant(client, world):
    w = world
    with w.owner.cursor() as cur:
        cur.execute("UPDATE shared_memory_grant SET revoked = TRUE, revoked_at = now() WHERE grantee_peer_id = %s",
                    (w.seats["asker"]["peer_id"],))
    r = w.ask(client, "asker", "anything")
    assert r.status_code == 403 and r.json()["error"] == "E_PERMISSION_DENIED"


# ======================================================================= off switch

def test_the_off_switch_and_a_removed_allow_entry_refuse_the_next_request(client, world):
    w = world
    term = f"zqoff{w.tag}"
    row = w.mail("other", f"{term} y", to=[w.seats["asker"]["label"]])
    w.warm([row], [f"{term} y"])
    assert w.ask(client, "asker", term).status_code == 200, "control"
    w.configure(MESHY_SAFE_SEARCH=False)
    r = w.ask(client, "asker", term)
    assert r.status_code == 403 and r.json()["error"] == "E_SAFE_SEARCH_OFF"
    w.configure(MESHY_SAFE_SEARCH=None)                                   # unset is off
    assert w.ask(client, "asker", term).json()["error"] == "E_SAFE_SEARCH_OFF"
    w.configure()
    assert w.ask(client, "asker", term).status_code == 200, "control: back on"
    w.allow = []
    w.configure()
    r = w.ask(client, "asker", term)
    assert r.status_code == 403 and r.json()["error"] == "E_SAFE_SEARCH_NOT_ALLOWED"


# ======================================================================= (g) no load

def test_a_safe_search_never_loads_or_refreshes_the_index(client, world, monkeypatch):
    """(g), and Codex R2 P2-1: the route never touches the in-process index at all; it scores the asker's eligible rows
    from their stored lexical terms. An own row the index does not hold is still found."""
    w = world
    calls = []
    monkeypatch.setattr(fullload, "fetch_all", lambda *a, **k: calls.append("fullload") or [])
    monkeypatch.setattr(lexical.LexicalIndex, "refresh", lambda *a, **k: calls.append("lex.refresh"))
    monkeypatch.setattr(search.VectorIndex, "refresh", lambda *a, **k: calls.append("vec.refresh"))
    term = f"zqload{w.tag}"
    row = w.mail("other", f"{term} z", to=[w.seats["asker"]["label"]])
    w.warm([row], [f"{term} z"], index=False)                       # stored terms only; nothing in process
    monkeypatch.setattr(search, "lexical_index_for", lambda *a, **k: calls.append("lexical_index_for"))
    monkeypatch.setattr(search, "index_for", lambda *a, **k: calls.append("index_for"))
    assert _keys(w.ask(client, "asker", term)) == [row["key"]]
    assert calls == []


# ======================================================================= transcripts

def test_only_the_askers_own_transcript_chunks_are_returned(client, world):
    w = world
    w.namespace_for_ctx()
    me, other = w.seats["asker"]["label"], w.seats["other"]["label"]
    term = f"zqctx{w.tag}"
    mine = w.chunk("asker", me, f"{term} my own turn", src="a")
    w.chunk("other", other, f"{term} another seat's turn", src="b")
    forged = w.chunk("other", me, f"{term} filed under my seat by another peer", src="c")
    got = _keys(w.ask(client, "asker", term, scope="transcript"))
    assert got == [mine], (got, forged)


def test_a_transcript_answer_is_pointers_only(client, world):
    w = world
    w.namespace_for_ctx()
    me = w.seats["asker"]["label"]
    term = f"zqctxp{w.tag}"
    w.chunk("asker", me, f"{term} words of a planted transcript turn", src="p")
    r = w.ask(client, "asker", term, scope="transcript")
    assert r.status_code == 200, r.content[:300]
    body = r.json()
    assert set(body) == TOP_TRANSCRIPT and len(body["hits"]) == 1
    assert tuple(body["hits"][0]) == safesearch.TRANSCRIPT_HIT_FIELDS
    raw = r.content.decode()
    assert "planted transcript turn" not in raw and term not in raw


# ======================================================================= the route

def test_a_manifest_over_another_peers_items_is_not_the_askers(client, world):
    """Codex P2-6: the asker wrote the manifest, but its item was written by another peer: not returned."""
    w = world
    w.namespace_for_ctx()
    me = w.seats["asker"]["label"]
    term = f"zqitem{w.tag}"
    mine = w.chunk("asker", me, f"{term} fully mine", src="m")
    w.chunk("asker", me, f"{term} items by another peer", src="n", item_writer="other")
    assert _keys(w.ask(client, "asker", term, scope="transcript")) == [mine]


def test_the_route_is_post_only_and_authenticated(client, world):
    assert client.get(URL + "?q=x").status_code == 405
    r = client.post(URL, data="{}", content_type="application/json")
    assert r.status_code == 401
    r = world.ask(client, "asker", "")
    assert r.status_code == 422


def test_with_dpop_enforced_a_post_without_a_proof_is_refused(client, world):
    world.configure(MESHY_DPOP_ENFORCE=True)
    r = world.ask(client, "asker", "anything")
    assert r.status_code == 403, r.content[:200]


# ======================================================================= review of 02c3200d

def test_other_seats_and_excluded_matches_change_no_response_field(client, world):
    """P2-1: the counts describe the asker's own rows only. Adding another seat's matching mail, or excluding a
    matching row, must not change any field of the answer."""
    w = world
    me, third = w.seats["asker"]["label"], w.seats["third"]["label"]
    term = f"zqleak{w.tag}"
    mine = w.mail("other", f"{term} mine", to=[me])
    w.warm([mine], [f"{term} mine"])
    base = w.ask(client, "asker", term).json()
    extra = [w.mail("other", f"{term} not mine {n}", to=[third]) for n in range(3)]
    hidden = w.mail("other", f"{term} hidden of mine", to=[me])
    w.warm(extra + [hidden], [f"{term} not mine {n}" for n in range(3)] + [f"{term} hidden of mine"])
    w.exclude.write_text(json.dumps({"keys": [hidden["key"]], "threads": []}))
    safesearch._exclusions_cache["entry"] = None
    after = w.ask(client, "asker", term).json()
    assert after == base, (base, after)
    assert base["truncated"] is False and len(base["hits"]) == 1


def test_an_own_match_ranked_below_everyone_elses_first_400_is_still_found(client, world, monkeypatch):
    """P2-3: the cut is over the asker's own matches, not over everyone's."""
    w = world
    monkeypatch.setattr(safesearch, "EXAMINE", 5)
    me, third = w.seats["asker"]["label"], w.seats["third"]["label"]
    term = f"zqcut{w.tag}"
    loud = " ".join([term] * 20)
    others = [w.mail("other", f"{loud} {n}", to=[third]) for n in range(8)]
    mine = w.mail("other", f"{term} and many other words that dilute the score of this one {me}", to=[me])
    w.warm(others + [mine], [f"{loud} {n}" for n in range(8)] + [f"{term} and many other words that dilute the score of this one {me}"])
    body = w.ask(client, "asker", term).json()
    assert [h["key"] for h in body["hits"]] == [mine["key"]] and body["truncated"] is False


def test_no_answer_leaves_without_its_audit_row(client, world, monkeypatch):
    """P2-2: a failed audit write is a 503 with no hits, and the daily cap never misses an answer."""
    w = world
    term = f"zqaud{w.tag}"
    row = w.mail("other", f"{term} q", to=[w.seats["asker"]["label"]])
    w.warm([row], [f"{term} q"])

    real, down = safesearch.write_audit, {"on": True}

    def flaky(*a, **k):
        if down["on"]:
            raise RuntimeError("audit store down")
        return real(*a, **k)
    monkeypatch.setattr(safesearch, "write_audit", flaky)
    r = w.ask(client, "asker", term)
    assert r.status_code == 503 and r.json() == {"error": "E_SAFE_SEARCH_AUDIT",
                                                 "message": "the audit row could not be written"}
    assert row["key"] not in r.content.decode()
    down["on"] = False
    assert _keys(w.ask(client, "asker", term)) == [row["key"]], "control: with the audit store up it answers"
    assert [a["outcome"] for a in w.audit_rows("asker")] == ["ok"], "only the answered search has an ok row"


def test_roster_labels_that_differ_only_by_case_are_refused(client, world):
    w = world
    roster = memory_handlers.roster_labels()
    roster[str(w.seats["third"]["peer_id"])] = w.seats["asker"]["label"].upper()
    memory_handlers.set_roster_labels(roster)
    r = w.ask(client, "asker", "anything")
    assert r.status_code == 403 and r.json()["error"] == "E_SAFE_SEARCH_NOT_ALLOWED"


def test_a_failed_retention_cleanup_never_withholds_the_answer(client, world, monkeypatch):
    """Review N-P3-2: the cleanup runs in its own savepoint; when it fails, the answer and its audit row stand."""
    w = world
    term = f"zqret{w.tag}"
    row = w.mail("other", f"{term} r", to=[w.seats["asker"]["label"]])
    w.warm([row], [f"{term} r"])
    monkeypatch.setattr(safesearch, "RETENTION_DAYS", "not a number")     # the DELETE fails inside its savepoint
    assert _keys(w.ask(client, "asker", term)) == [row["key"]]
    assert [a["outcome"] for a in w.audit_rows("asker")] == ["ok"]


def test_past_the_own_row_bound_the_answer_says_truncated(client, world, monkeypatch):
    w = world
    monkeypatch.setattr(safesearch, "OWN_MAX", 1)
    me = w.seats["asker"]["label"]
    term = f"zqbound{w.tag}"
    rows = [w.mail("other", f"{term} {n}", to=[me]) for n in range(3)]
    w.warm(rows, [f"{term} {n}" for n in range(3)])
    body = w.ask(client, "asker", term).json()
    assert len(body["hits"]) == 1 and body["truncated"] is True


# ======================================================================= Codex review of 3480db3f

def test_other_seats_mail_never_changes_the_order_of_the_askers_hits(client, world):
    """P2-1: with document frequencies from the whole index, other seats' mail full of one term would reorder the
    asker's hits. Statistics come from the asker's eligible rows only, so the order is fixed."""
    w = world
    me, third = w.seats["asker"]["label"], w.seats["third"]["label"]
    x, y = f"zqx{w.tag}", f"zqy{w.tag}"
    a = w.mail("other", f"{x} alpha", to=[me])
    b = w.mail("other", f"{y} beta", to=[me])
    w.warm([a, b], [f"{x} alpha", f"{y} beta"])
    before = [h["key"] for h in w.ask(client, "asker", f"{x} {y}", k=1).json()["hits"]]
    noise = [w.mail("other", f"{x} noise {n}", to=[third]) for n in range(6)]
    w.warm(noise, [f"{x} noise {n}" for n in range(6)])
    after = [h["key"] for h in w.ask(client, "asker", f"{x} {y}", k=1).json()["hits"]]
    assert before == after and len(before) == 1


def test_a_row_without_its_current_lexical_row_is_not_found(client, world):
    """P2-2: redaction deletes the row's lexical derivative; a warm index may still hold the old terms. A row whose
    lexical row is gone, or whose index digest differs from it, is not scored."""
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqred{w.tag}"
    gone = w.mail("other", f"{term} withdrawn", to=[me])
    stale = w.mail("other", f"{term} stale", to=[me])
    keep = w.mail("other", f"{term} kept", to=[me])
    w.warm([gone, stale, keep], [f"{term} withdrawn", f"{term} stale", f"{term} kept"])
    with w.owner.transaction():
        w.owner.execute("SELECT set_config('app.server_internal', '1', true), "
                        "set_config('app.projection_writer', '1', true)")
        w.owner.execute("DELETE FROM mesh_lexical WHERE src_id = %s", (gone["id"],))
    assert set(_keys(w.ask(client, "asker", term))) == {stale["key"], keep["key"]}


def test_an_excluded_thread_holds_before_the_edge_projection_runs(client, world):
    """P2-3: the asker's own row in an excluded thread, before any in_thread edge exists, is not returned."""
    w = world
    term = f"zqlag{w.tag}"
    held = f"held-{w.tag}"
    w.exclude.write_text(json.dumps({"keys": [], "threads": [held]}))
    r = w.mail("asker", f"{term} in a held thread", to=[w.seats["other"]["label"]], thread=held)
    ok = w.mail("asker", f"{term} elsewhere", to=[w.seats["other"]["label"]], thread=f"open-{w.tag}")
    w.warm([r, ok], [f"{term} in a held thread", f"{term} elsewhere"], project=False)
    assert _keys(w.ask(client, "asker", term)) == [ok["key"]]


def test_a_free_text_thread_is_never_returned_as_a_pointer(client, world):
    """P2-5: a legacy thread field holding prose comes back as null; a well-formed one as itself."""
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqthr{w.tag}"
    prose = w.mail("other", f"{term} one", to=[me], thread="a sentence with spaces, and secrets")
    good = w.mail("other", f"{term} two", to=[me], thread=f"good-thread-{w.tag}")
    w.warm([prose, good], [f"{term} one", f"{term} two"])
    hits = {h["key"]: h["thread_id"] for h in w.ask(client, "asker", term).json()["hits"]}
    assert hits == {prose["key"]: None, good["key"]: f"good-thread-{w.tag}"}


def test_excluded_rows_take_no_slot_in_the_own_row_bound(client, world, monkeypatch):
    """P2-4: eligibility comes before every limit, so an excluded newer row cannot displace a visible one."""
    w = world
    monkeypatch.setattr(safesearch, "OWN_MAX", 1)
    me = w.seats["asker"]["label"]
    term = f"zqslot{w.tag}"
    visible = w.mail("other", f"{term} visible", to=[me])
    hidden = w.mail("other", f"{term} hidden", to=[me])
    w.warm([visible, hidden], [f"{term} visible", f"{term} hidden"])
    w.exclude.write_text(json.dumps({"keys": [hidden["key"]], "threads": []}))
    body = w.ask(client, "asker", term).json()
    assert [h["key"] for h in body["hits"]] == [visible["key"]] and body["truncated"] is False


def test_another_process_holding_the_server_wide_lock_means_busy(client, world):
    """P3-2: the single flight is a Postgres advisory lock, so a second serving process is refused too."""
    w = world
    term = f"zqadv{w.tag}"
    row = w.mail("other", f"{term} z", to=[w.seats["asker"]["label"]])
    w.warm([row], [f"{term} z"])
    with psycopg.connect(DSN, autocommit=True) as other_process:
        assert other_process.execute("SELECT pg_try_advisory_lock(%s)", (safesearch.ADVISORY_KEY,)).fetchone()[0]
        r = w.ask(client, "asker", term)
        assert r.status_code == 503 and r.json()["error"] == "E_SAFE_SEARCH_BUSY"
        other_process.execute("SELECT pg_advisory_unlock(%s)", (safesearch.ADVISORY_KEY,))
    assert _keys(w.ask(client, "asker", term)) == [row["key"]], "control: free again"


def test_an_exclusion_list_change_applies_at_once_even_with_the_same_size_and_time(client, world):
    """P2-7: no cache keyed on mtime and size."""
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqsame{w.tag}"
    a = w.mail("other", f"{term} a", to=[me])
    w.warm([a], [f"{term} a"])
    decoy = "msg/" + "9" * (len(a["key"]) - 4)                   # the same length as the real key
    w.exclude.write_text(json.dumps({"keys": [decoy], "threads": []}))
    st = os.stat(w.exclude)
    assert _keys(w.ask(client, "asker", term)) == [a["key"]], "control"
    w.exclude.write_text(json.dumps({"keys": [a["key"]], "threads": []}))      # same size
    os.utime(w.exclude, ns=(st.st_atime_ns, st.st_mtime_ns))                     # same mtime
    assert os.stat(w.exclude).st_size == st.st_size
    assert _keys(w.ask(client, "asker", term)) == []


def test_a_failing_statement_never_carries_the_query_in_its_sql_text(client, world, monkeypatch):
    """kxxx f0f211: HQD logs the TEXT of a failing statement (log_min_error_statement = error); parameter values are
    not logged on error (log_parameter_max_length_on_error = 0). So the query, the labels and the ids must travel only
    as server-side bound parameters, never inside the SQL text, on every path, including one that fails. Each scope is
    forced to fail (a negative LIMIT), and every SQL text the route sent is checked."""
    w = world
    w.namespace_for_ctx()
    canary = f"zqcanarysql{w.tag}"
    me = w.seats["asker"]["label"]
    row = w.mail("other", f"{canary} body", to=[me])
    w.warm([row], [f"{canary} body"])
    w.chunk("asker", me, f"{canary} turn", src="sq")
    sent = []
    real = psycopg.Cursor.execute

    def recording(self, query, params=None, **kw):
        sent.append(query if isinstance(query, str) else repr(query))
        return real(self, query, params, **kw)
    monkeypatch.setattr(psycopg.Cursor, "execute", recording)
    assert _keys(w.ask(client, "asker", canary)) == [row["key"]], "control: the mail path answers"
    monkeypatch.setattr(safesearch, "OWN_MAX", -2)                     # LIMIT -1: the eligibility read fails
    r = w.ask(client, "asker", canary)
    assert r.status_code == 500 and r.json()["error"] == "E_SAFE_SEARCH_ERROR"
    monkeypatch.setattr(safesearch, "EXAMINE", -5)                     # LIMIT -4: the transcript read fails
    r = w.ask(client, "asker", canary, scope="transcript")
    assert r.status_code == 500
    assert len(sent) > 5, "control: the recorder saw the route's statements"
    for text in sent:
        assert canary not in text and me not in text and str(w.seats["asker"]["peer_id"]) not in text, text[:200]



# ======================================================================= Codex review of 43bd3662 (R2)

def test_a_hit_withdrawn_after_selection_is_dropped_before_the_answer(client, world, monkeypatch):
    """R2 P2-2: between the selection and the ok audit, a hit's lexical row disappears (as a redaction does); the
    recheck in the audit transaction drops it, and the answer says it is truncated."""
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqflight{w.tag}"
    a = w.mail("other", f"{term} {term} first", to=[me])
    b = w.mail("other", f"{term} second", to=[me])
    w.warm([a, b], [f"{term} {term} first", f"{term} second"])
    real = safesearch._mail

    def then_withdraw(*args, **kw):
        body, chosen = real(*args, **kw)
        with w.owner.transaction():
            w.owner.execute("SELECT set_config('app.server_internal', '1', true), "
                            "set_config('app.projection_writer', '1', true)")
            w.owner.execute("DELETE FROM mesh_lexical WHERE src_id = %s", (a["id"],))
        return body, chosen
    monkeypatch.setattr(safesearch, "_mail", then_withdraw)
    r = w.ask(client, "asker", term)
    # R3 P2-2: the whole result is discarded, uniformly: no hit, no count, nothing about the original match.
    assert r.status_code == 503 and r.json() == {"error": "E_SAFE_SEARCH_RETRY",
                                                 "message": "the mail changed during the search; retry"}
    last = w.audit_rows("asker")[-1]
    assert last["outcome"] == "changed" and last["result_keys"] == []
    assert not [a for a in w.audit_rows("asker") if a["outcome"] == "ok"], "no ok row for a discarded answer"


def test_thread_exclusion_uses_the_projectors_normalisation_and_holds_unknown_reply_threads(client, world):
    """R2 P2-3: a tab-padded thread field is the projector's excluded thread; a reply with no thread of its own and
    no edge yet is withheld while any thread is excluded."""
    w = world
    me, other = w.seats["asker"]["label"], w.seats["other"]["label"]
    term = f"zqnorm{w.tag}"
    held = f"held-{w.tag}"
    w.exclude.write_text(json.dumps({"keys": [], "threads": [held]}))
    tabbed = w.mail("asker", f"{term} tabbed", to=[other], thread="\t" + held + "\n")
    value = {"body": f"{term} reply", "from": me, "to": [other], "type": "info", "in_reply_to": tabbed["key"]}
    reply = db.row(w.owner, w.seats["asker"], value, embed_policy="allowed")
    fine = w.mail("asker", f"{term} fine", to=[other], thread=f"open-{w.tag}")
    w.warm([tabbed, reply, fine], [f"{term} tabbed", f"{term} reply", f"{term} fine"], project=False)
    assert _keys(w.ask(client, "asker", term)) == [fine["key"]]
    w.exclude.write_text(json.dumps({"keys": [], "threads": []}))
    assert set(_keys(w.ask(client, "asker", term))) == {tabbed["key"], reply["key"], fine["key"]}, "control"


def test_a_thread_pointer_is_the_canonical_shape_whole(client, world):
    """R2 P2-5: a trailing newline or a non-string is null; a valid 256-character id is kept; the canonical field wins
    and a blank one falls back to the legacy one."""
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqshape{w.tag}"
    long_id = "t" + "x" * 255

    def row(text, **fields):
        value = {"body": text, "from": w.seats["other"]["label"], "to": [me], "type": "info", **fields}
        return db.row(w.owner, w.seats["other"], value, embed_policy="allowed"), text
    cases = [row(f"{term} nl", thread_id="good-thread\n"), row(f"{term} num", thread_id=12345),
             row(f"{term} long", thread_id=long_id), row(f"{term} blank", thread_id="  ", thread="legacy-ok")]
    w.warm([c[0] for c in cases], [c[1] for c in cases])
    got = {h["key"]: h["thread_id"] for h in w.ask(client, "asker", term).json()["hits"]}
    assert got == {cases[0][0]["key"]: "good-thread", cases[1][0]["key"]: None, cases[2][0]["key"]: long_id,
                   cases[3][0]["key"]: "legacy-ok"}


def test_transcript_search_refuses_when_the_database_logs_statements(client, world, monkeypatch):
    """R2 P2-8: the transcript read carries the query's terms as bind values, so it refuses unless statement logging
    is off. Control: the local test database has it off."""
    w = world
    w.namespace_for_ctx()
    with psycopg.connect(DSN, autocommit=True) as c:
        with c.cursor() as cur:
            assert safesearch.statement_logging_off(cur), "control: this database logs no statements"
    monkeypatch.setattr(safesearch, "statement_logging_off", lambda cur: False)
    r = w.ask(client, "asker", "anything", scope="transcript")
    assert r.status_code == 503 and r.json()["error"] == "E_SAFE_SEARCH_LOGGING"


def test_with_the_gate_closed_a_forbidden_item_disqualifies_its_chunk(client, world):
    """R2 additional P2: the manifest is allowed, one contributing item is forbidden; with the gate closed the chunk
    is not returned."""
    w = world
    w.namespace_for_ctx()
    me = w.seats["asker"]["label"]
    term = f"zqpol{w.tag}"
    ok = w.chunk("asker", me, f"{term} allowed", src="pa", item_policy="allowed", manifest_policy="allowed")
    w.chunk("asker", me, f"{term} forbidden item", src="pb", item_policy="forbidden", manifest_policy="allowed")
    w.configure(MESHY_EMBED_FORBIDDEN_ROWS=False)
    assert _keys(w.ask(client, "asker", term, scope="transcript")) == [ok]



# ======================================================================= Codex review of 75f1f818 (R3)

def test_the_sql_trim_is_exactly_pythons_whitespace():
    """R3 P2-3: the projector trims with str.strip; the SQL trims exactly the same set."""
    py = tuple(c for c in range(0x10000) if chr(c).isspace())
    assert safesearch.WHITESPACE_CODEPOINTS == py


def test_a_no_break_space_padded_thread_is_excluded_before_projection(client, world):
    w = world
    term = f"zqnbsp{w.tag}"
    held = f"held-{w.tag}"
    w.exclude.write_text(json.dumps({"keys": [], "threads": [held]}))
    padded = w.mail("asker", f"{term} padded", to=[w.seats["other"]["label"]], thread=" " + held + "　")
    fine = w.mail("asker", f"{term} fine", to=[w.seats["other"]["label"]], thread=f"open-{w.tag}")
    w.warm([padded, fine], [f"{term} padded", f"{term} fine"], project=False)
    assert _keys(w.ask(client, "asker", term)) == [fine["key"]]


class _FakeCur:
    def __init__(self, row):
        self.row = row
        import contextlib
        self.connection = type("C", (), {"transaction": staticmethod(contextlib.nullcontext)})()

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return self.row


def test_transaction_sampling_counts_as_statement_logging():
    """R3 P2-8: log_transaction_sample_rate above 0 logs whole transactions with their statements."""
    off = {"ls": "none", "md": "-1", "ms": "-1", "ae": None, "ts": "0"}
    assert safesearch.statement_logging_off(_FakeCur(off))
    assert not safesearch.statement_logging_off(_FakeCur({**off, "ts": "0.01"}))
    assert not safesearch.statement_logging_off(_FakeCur({**off, "ls": "mod"}))
    assert not safesearch.statement_logging_off(_FakeCur({**off, "ae": "0"}))


def test_an_empty_query_term_set_reads_nothing(client, world, monkeypatch):
    """R3 P3-1: a query with no terms (only punctuation) answers empty without the eligible read."""
    w = world
    sent = []
    real = psycopg.Cursor.execute

    def recording(self, query, params=None, **kw):
        sent.append(query if isinstance(query, str) else repr(query))
        return real(self, query, params, **kw)
    monkeypatch.setattr(psycopg.Cursor, "execute", recording)
    body = w.ask(client, "asker", "!!! ??").json()
    assert body["hits"] == [] and body["truncated"] is False
    assert not [s for s in sent if "mesh_lexical" in s]



def test_the_recheck_holds_the_message_row_until_the_audit_commits(client, world, monkeypatch):
    """R3 new P2: redaction and edit rewrite the message row; during the recheck a writer's row lock on a chosen hit
    must WAIT for the audit transaction (here: time out), and the answer stands."""
    w = world
    term = f"zqlock{w.tag}"
    row = w.mail("other", f"{term} locked", to=[w.seats["asker"]["label"]])
    w.warm([row], [f"{term} locked"])
    real = safesearch.write_audit
    seen = {}

    def audit_then_try_lock(*a, recheck=None, **kw):
        def wrapped(cur):
            keys = recheck(cur)
            with psycopg.connect(DSN, autocommit=False) as other:
                other.execute("SET lock_timeout = '300ms'")
                other.execute("SELECT set_config('app.server_internal', '1', true)")
                try:
                    other.execute("SELECT 1 FROM shared_memory WHERE id = %s FOR UPDATE", (row["id"],))
                    seen["locked"] = True
                except psycopg.errors.LockNotAvailable:
                    seen["waited"] = True
                other.rollback()
            return keys
        return real(*a, recheck=wrapped if recheck else None, **kw)
    monkeypatch.setattr(safesearch, "write_audit", audit_then_try_lock)
    assert _keys(w.ask(client, "asker", term)) == [row["key"]]
    assert seen == {"waited": True}, seen



# ======================================================================= Codex review of d3913fa0 (R4)

def test_a_withdrawal_just_past_the_answered_hits_is_also_caught(client, world, monkeypatch):
    """R4 P2-2: with k=1, the match ranked second decides "truncated"; if it is withdrawn before the audit, the whole
    result is discarded too, so no field describes a withdrawn row."""
    w = world
    me = w.seats["asker"]["label"]
    term = f"zqkplus{w.tag}"
    top = w.mail("other", f"{term} {term} {term} top", to=[me])
    second = w.mail("other", f"{term} second and longer text here", to=[me])
    w.warm([top, second], [f"{term} {term} {term} top", f"{term} second and longer text here"])
    first = w.ask(client, "asker", term, k=1).json()
    assert [h["key"] for h in first["hits"]] == [top["key"]] and first["truncated"] is True, "control"
    real = safesearch._mail

    def then_withdraw(*args, **kw):
        body, chosen = real(*args, **kw)
        with w.owner.transaction():
            w.owner.execute("SELECT set_config('app.server_internal', '1', true), "
                            "set_config('app.projection_writer', '1', true)")
            w.owner.execute("DELETE FROM mesh_lexical WHERE src_id = %s", (second["id"],))
        return body, chosen
    monkeypatch.setattr(safesearch, "_mail", then_withdraw)
    r = w.ask(client, "asker", term, k=1)
    assert r.status_code == 503 and r.json()["error"] == "E_SAFE_SEARCH_RETRY"
