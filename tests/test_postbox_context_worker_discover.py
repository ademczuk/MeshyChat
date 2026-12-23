"""context.discover in the postbox context worker (goal 27 Oct, item 1): new session files are enrolled on their own.

Every new Claude or Codex session writes a NEW transcript file. A fixed context.pins list therefore stops uploading
at the seat's next session, silently, as oxxxxxx's card feed did when its --files list missed a session for four
days. These tests pin the discovery rules; tools/mutants/lists/postbox_context_worker_discover.py breaks each one.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PB_DIR = ROOT / "tools" / "postbox"
if str(PB_DIR) not in sys.path:
    sys.path.insert(0, str(PB_DIR))


def _load(name: str):
    spec = importlib.util.spec_from_file_location("pb_ctx_disc_" + name, PB_DIR / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cw = _load("context_worker")
NOW = 1_800_000_000.0                      # the wall clock the tests hand the worker


def _touch(path: Path, age_h: float = 0.0, text: str = '{"type":"user"}\n') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (NOW - age_h * 3600, NOW - age_h * 3600))
    return path


def _codex_meta(path: Path, *, originator="codex-tui", cwd="C:/a/b", source="cli", age_h=0.0) -> Path:
    return _touch(path, age_h=age_h, text=json.dumps({"type": "session_meta", "payload": {
        "originator": originator, "cwd": cwd, "source": source}}) + "\n")


def _ident(tmp_path: Path, name: str = "kxxx", discover=None, allowed=None) -> dict:
    root = tmp_path / "projects"
    root.mkdir(exist_ok=True)
    state = tmp_path / (name + "-state.json")
    state.write_text("{}", encoding="utf-8")
    client = tmp_path / "client"
    client.mkdir(exist_ok=True)
    ctx = {"enabled": True, "seat": name, "dialect": "claude", "app_root": str(ROOT),
           "allowed_roots": [str(allowed or root)], "pins": [], "namespace": "shared/transcript-context"}
    if discover is not False:
        ctx["discover"] = discover if discover is not None else [
            {"root": str(root), "pattern": "*.jsonl", "recursive": True, "max_age_h": 48}]
    return {"name": name, "cli": "claude", "enabled": True, "python": sys.executable, "client": str(client),
            "state": str(state), "base_url": "http://127.0.0.1:6310", "context": ctx}


class Run:
    """One worker identity driven pass by pass, with a fake upload child and a controllable monotonic clock."""

    def __init__(self, tmp_path: Path, ident: dict, box=None):
        self.ident, self.box = ident, box if box is not None else {}
        self.store = str(tmp_path / "ctx_store" / ident["name"])
        self.mono, self.state, self.status, self.quarantined = 1000.0, {}, {}, set()
        self.notes: list[str] = []
        self.argvs: list[list[str]] = []
        self.ctrl = cw.RateController(
            probe_fn=lambda _u: True, mono_fn=lambda: self.mono,
            now_fn=lambda: datetime.datetime(2026, 10, 27, 12, 0, tzinfo=datetime.timezone.utc))

    def pass_(self, advance_s: float = 0.0, wall_s: float = NOW, extra: dict | None = None, **kw):
        self.mono += advance_s
        drained = json.dumps({"status": "drained", "context_held": [], "items_committed": 0, "batches_committed": 0,
                              "accounting": {"emitted": 0, "excluded": {}, "pending": 0, "failed": {}},
                              "conflicts": [], **(extra or {})})
        return cw.run_seat_pass(
            self.ident, store_dir=self.store, rate_controller=self.ctrl, box_enrolled_inodes=self.box,
            quarantined_seats=self.quarantined, missing_driver_logged=set(),
            set_status=lambda name, **kw: self.status.setdefault(name, {}).update(kw), note=self.notes.append,
            runner=lambda _argv, _cwd, _t: (self.argvs.append(list(_argv)) or (0, drained, "")),
            mono_fn=lambda: self.mono,
            discover_state=self.state, wall_fn=lambda: wall_s, **kw)

    def enrolled(self):
        return sorted(Path(e["path"]).name for e in cw.read_ledger(os.path.join(self.store, "enrollment.json"))
                      ["files"].values())


def test_candidates_are_new_matching_recent_files_live_ones_newest_first_then_oldest_first(tmp_path):
    root = tmp_path / "projects"
    _touch(root / "a" / "old-but-in-window.jsonl", age_h=40)
    _touch(root / "a" / "fresh.jsonl", age_h=1)
    _touch(root / "b" / "deep" / "subagent.jsonl", age_h=2)
    _touch(root / "a" / "too-old.jsonl", age_h=49)
    _touch(root / "a" / "notes.txt", age_h=1)
    known_path = _touch(root / "a" / "known.jsonl", age_h=1)
    spec = [{"root": str(root), "pattern": "*.jsonl", "recursive": True, "max_age_h": 48}]
    got = cw.discover_candidates(spec, known={os.path.normcase(str(known_path))}, known_inodes=set(), now_s=NOW)
    assert [Path(p).name for p in got] == ["fresh.jsonl", "subagent.jsonl", "old-but-in-window.jsonl"]
    flat = cw.discover_candidates([dict(spec[0], recursive=False)], known=set(), known_inodes=set(), now_s=NOW)
    assert flat == [], "not recursive: only files directly under the root"


def test_a_new_session_file_is_enrolled_at_the_next_discovery_and_not_before(tmp_path):
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    root = tmp_path / "projects"
    _touch(root / "proj" / "session-1.jsonl")
    run.pass_()
    assert run.enrolled() == ["session-1.jsonl"] and run.status["kxxx"]["context_discovered"] == 1
    _touch(root / "proj" / "session-2.jsonl")
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S - 1)
    assert run.enrolled() == ["session-1.jsonl"], "roots are walked at most every DISCOVER_INTERVAL_S"
    run.pass_(advance_s=1)
    assert run.enrolled() == ["session-1.jsonl", "session-2.jsonl"]


def test_at_most_eight_new_files_are_enrolled_per_discovery_oldest_first(tmp_path):
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    for n in range(10):
        _touch(tmp_path / "projects" / "p" / ("s%02d.jsonl" % n), age_h=20 - n)    # all past DISCOVER_LIVE_FIRST_H
    run.pass_()
    assert run.enrolled() == ["s%02d.jsonl" % n for n in range(cw.DISCOVER_MAX_PER_ROUND)]
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert len(run.enrolled()) == 10


def test_a_root_outside_allowed_roots_enrolls_nothing_and_does_not_quarantine(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    _touch(elsewhere / "x.jsonl")
    ident = _ident(tmp_path, discover=[{"root": str(elsewhere), "recursive": True}])
    run = Run(tmp_path, ident)
    run.pass_()
    assert run.enrolled() == [] and "kxxx" not in run.quarantined


def test_another_seats_file_under_a_shared_root_is_skipped_not_quarantined(tmp_path):
    theirs = _touch(tmp_path / "projects" / "p" / "theirs.jsonl")
    mine = _touch(tmp_path / "projects" / "p" / "mine.jsonl")
    st = os.stat(theirs)
    run = Run(tmp_path, _ident(tmp_path), box={(int(st.st_dev), int(st.st_ino)): "someone-else"})
    run.pass_()
    assert run.enrolled() == [mine.name] and "kxxx" not in run.quarantined


def test_an_identity_without_discover_behaves_as_before(tmp_path):
    _touch(tmp_path / "projects" / "p" / "s.jsonl")
    run = Run(tmp_path, _ident(tmp_path, discover=False))
    run.pass_()
    assert run.enrolled() == [] and "context_discovered" not in run.status.get("kxxx", {})


def test_exclude_globs_match_the_path_relative_to_the_root(tmp_path):
    root = tmp_path / "projects"
    _touch(root / "proj" / "main.jsonl")
    _touch(root / "proj" / "sess" / "subagents" / "agent-1.jsonl")
    spec = [{"root": str(root), "recursive": True, "exclude_globs": ["*/subagents/*"]}]
    got = cw.discover_candidates(spec, known=set(), known_inodes=set(), now_s=NOW)
    assert [Path(p).name for p in got] == ["main.jsonl"]


def test_a_renamed_file_already_enrolled_by_inode_is_not_enrolled_twice(tmp_path):
    run = Run(tmp_path, _ident(tmp_path))
    first = _touch(tmp_path / "projects" / "p" / "a.jsonl")
    run.pass_()
    moved = first.with_name("a-renamed.jsonl")
    os.replace(first, moved)
    os.utime(moved, (NOW, NOW))
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.enrolled() == ["a.jsonl"], "same (dev, ino): one source, never two"


def test_the_walk_stops_at_its_entry_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "DISCOVER_MAX_ENTRIES", 3)
    for n in range(6):
        _touch(tmp_path / "projects" / ("f%d.jsonl" % n))
    spec = [{"root": str(tmp_path / "projects"), "recursive": True}]
    assert len(cw.discover_candidates(spec, known=set(), known_inodes=set(), now_s=NOW)) == 3


def test_the_walk_never_descends_through_a_junction(tmp_path):
    import subprocess
    outside = tmp_path / "outside"
    _touch(outside / "secret-session.jsonl")
    root = tmp_path / "projects"
    root.mkdir()
    link = root / "jump"
    made = None
    if os.name == "nt":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
    if made is None or made.returncode != 0:
        import pytest
        pytest.skip("cannot create a junction here")
    spec = [{"root": str(root), "recursive": True}]
    assert cw.discover_candidates(spec, known=set(), known_inodes=set(), now_s=NOW) == []



def test_a_later_identitys_pin_under_an_earlier_identitys_root_is_never_discovered_by_the_earlier(tmp_path):
    # GitHub Codex on #431 (context_worker.py:1049, P1): kxxx's discovery ran first over a shared root holding
    # other's not-yet-enrolled pin, enrolled it as kxxx's, and other was quarantined (duplicate_inode_across_seats).
    root = tmp_path / "projects"
    theirs = root / "p" / "theirs.jsonl"
    theirs.parent.mkdir(parents=True)
    theirs.write_text('{"type":"user"}\n', encoding="utf-8")         # recent by the real clock the loop uses
    mine = root / "p" / "mine.jsonl"
    mine.write_text('{"type":"user"}\n', encoding="utf-8")
    kxxx = _ident(tmp_path, "kxxx")
    other = _ident(tmp_path, "other", discover=False)
    other["context"]["pins"] = [str(theirs)]
    status = {}
    drained = json.dumps({"status": "drained", "context_held": [], "items_committed": 0, "batches_committed": 0,
                          "accounting": {"emitted": 0, "excluded": {}, "pending": 0, "failed": {}}, "conflicts": []})
    cw.run_context_worker(
        [kxxx, other], store_root=str(tmp_path / "stores"),
        set_status=lambda name, **kw: status.setdefault(name, {}).update(kw), note=lambda _m: None,
        rate_controller=cw.RateController(probe_fn=lambda _u: True),
        runner=lambda _argv, _cwd, _t: (0, drained, ""), sleep_fn=lambda _s: None, max_rounds=1)

    def enrolled(name):
        led = cw.read_ledger(os.path.join(str(tmp_path / "stores"), name, "enrollment.json"))
        return sorted(Path(e["path"]).name for e in led["files"].values())
    assert enrolled("kxxx") == ["mine.jsonl"], "kxxx discovered another identity's pin"
    assert enrolled("other") == ["theirs.jsonl"]
    assert status.get("other", {}).get("context_error") is None, status.get("other")


def test_the_walk_reads_a_large_directory_only_up_to_its_cap_and_closes_it(tmp_path, monkeypatch):
    # GitHub Codex on #431 (context_worker.py:432, P2): list(os.scandir(...)) read the whole directory before the cap.
    root = tmp_path / "big"
    root.mkdir()
    for n in range(50):
        (root / ("f%02d.jsonl" % n)).write_text("{}\n", encoding="utf-8")
    real, consumed, closed = os.scandir, [], []

    class Counting:
        def __init__(self, path):
            self.it = real(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            closed.append(True)
            self.it.close()
            return False

        def __iter__(self):
            for entry in self.it:
                consumed.append(entry.name)
                yield entry

    monkeypatch.setattr(cw.os, "scandir", Counting)
    got = list(cw._bounded_walk(str(root), True, 3))
    assert len(got) == 3 and len(consumed) <= 4, (len(got), len(consumed))
    assert closed, "the directory iterator was left open"


def test_a_pin_reached_by_another_path_is_reserved_by_its_inode(tmp_path):
    # The same file under two names (a hard link): kxxx's discovery sees the original name, other pins the link.
    root = tmp_path / "projects"
    theirs = root / "p" / "theirs.jsonl"
    theirs.parent.mkdir(parents=True)
    theirs.write_text('{"type":"user"}\n', encoding="utf-8")
    alias = root / "q" / "alias.jsonl"
    alias.parent.mkdir(parents=True)
    os.link(theirs, alias)
    kxxx = _ident(tmp_path, "kxxx", discover=[{"root": str(root / "p"), "pattern": "*.jsonl", "max_age_h": 48}])
    other = _ident(tmp_path, "other", discover=False)
    other["context"]["pins"] = [str(alias)]
    status = {}
    drained = json.dumps({"status": "drained", "context_held": [], "items_committed": 0, "batches_committed": 0,
                          "accounting": {"emitted": 0, "excluded": {}, "pending": 0, "failed": {}}, "conflicts": []})
    cw.run_context_worker(
        [kxxx, other], store_root=str(tmp_path / "stores"),
        set_status=lambda name, **kw: status.setdefault(name, {}).update(kw), note=lambda _m: None,
        rate_controller=cw.RateController(probe_fn=lambda _u: True),
        runner=lambda _argv, _cwd, _t: (0, drained, ""), sleep_fn=lambda _s: None, max_rounds=1)
    led = cw.read_ledger(os.path.join(str(tmp_path / "stores"), "kxxx", "enrollment.json"))
    assert led["files"] == {}, "kxxx discovered the pinned file under its other name"
    assert status.get("other", {}).get("context_error") is None, status.get("other")


def test_an_antigravity_pin_reserves_the_full_transcript_its_enrollment_takes(tmp_path):
    session = tmp_path / "brain" / "s1" / ".system_generated" / "logs"
    session.mkdir(parents=True)
    compact = session / "transcript.jsonl"
    compact.write_text("{}\n", encoding="utf-8")
    (session / "transcript_full.jsonl").write_text("{}\n", encoding="utf-8")
    ident = {"name": "ag", "cli": "antigravity", "context": {"dialect": "antigravity", "pins": [str(compact)]}}
    got = {os.path.normcase(p) for p in cw._box_pin_paths([ident])}
    assert os.path.normcase(os.path.abspath(str(session / "transcript_full.jsonl"))) in got, got
    assert os.path.normcase(os.path.abspath(str(compact))) in got


def test_an_antigravity_pin_reserves_its_full_transcript_before_it_exists(tmp_path):
    # a reviewer f414df: _box_pin_paths runs once at startup; a transcript_full.jsonl created later must already be
    # reserved, or an earlier seat's discovery takes it and antigravity is quarantined.
    session = tmp_path / "brain" / "s2" / ".system_generated" / "logs"
    session.mkdir(parents=True)
    compact = session / "transcript.jsonl"
    compact.write_text("{}\n", encoding="utf-8")
    ident = {"name": "ag", "cli": "antigravity", "context": {"dialect": "antigravity", "pins": [str(compact)]}}
    got = {os.path.normcase(p) for p in cw._box_pin_paths([ident])}
    assert not (session / "transcript_full.jsonl").exists(), "control: the full transcript does not exist yet"
    assert os.path.normcase(os.path.abspath(str(session / "transcript_full.jsonl"))) in got, got


def test_a_full_transcript_appearing_between_rounds_is_not_discovered_by_another_seat(tmp_path):
    # The same race through run_context_worker: round 1 sees only the compact pin; the full transcript appears; round 2
    # runs kxxx's discovery again (the monotonic clock jumps past DISCOVER_INTERVAL_S) and must not take it.
    root = tmp_path / "projects"
    session = root / "brain" / "s3" / ".system_generated" / "logs"
    session.mkdir(parents=True)
    compact = session / "transcript.jsonl"
    compact.write_text('{"type":"user"}\n', encoding="utf-8")
    full = session / "transcript_full.jsonl"
    kxxx = _ident(tmp_path, "kxxx")
    ag = _ident(tmp_path, "ag", discover=False)
    ag["cli"] = "antigravity"
    ag["context"].update(dialect="antigravity", pins=[str(compact)])
    clock = [1000.0]

    def mono():
        clock[0] += 400.0
        return clock[0]
    calls = []
    drained = json.dumps({"status": "drained", "context_held": [], "items_committed": 0, "batches_committed": 0,
                          "accounting": {"emitted": 0, "excluded": {}, "pending": 0, "failed": {}}, "conflicts": []})

    def runner(_argv, _cwd, _t):
        calls.append(1)
        if not full.exists():
            full.write_text('{"type":"user"}\n', encoding="utf-8")         # appears after the first pass
            (root / "late.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")   # the control, for kxxx
        return 0, drained, ""
    cw.run_context_worker(
        [kxxx, ag], store_root=str(tmp_path / "stores"), set_status=lambda name, **kw: None, note=lambda _m: None,
        rate_controller=cw.RateController(probe_fn=lambda _u: True, mono_fn=mono), runner=runner, mono_fn=mono,
        sleep_fn=lambda _s: None, max_rounds=3)
    assert full.exists() and calls, "control: the full transcript appeared during the run"
    led = cw.read_ledger(os.path.join(str(tmp_path / "stores"), "kxxx", "enrollment.json"))
    names = sorted(Path(e["path"]).name for e in led["files"].values())
    assert "late.jsonl" in names, ("control: kxxx's discovery ran after the file appeared", names)
    assert not any(n.startswith("transcript") for n in names), names


# ---- seat_marker, the stall hint and the visited line (seat-handover item 1, 2 Nov 2026) -------------------------
# On HQB one Claude project folder holds more than one seat's sessions, so memory-bxxxxx pinned one named file, and at
# its 2 Nov cut-over the new session was not uploaded until a hand edit. seat_marker lets discovery take only files
# whose start names one of this seat's identities in a meshy channel_open record, as every channel session's does.

def _chan(identity: str, kind: str = "channel_open", source: str = "plugin:meshy:meshy", rtype: str = "user") -> str:
    tag = ('<channel source="%s" kind="%s" identity="%s">\n[CHANNEL] MeshyChat channel open for %s (x). New mail '
           'arrives here as events.\n</channel>' % (source, kind, identity, identity))
    return json.dumps({"type": rtype, "message": {"role": rtype, "content": tag}}) + "\n"


def _session(path: Path, *lines: str, age_h: float = 0.0, pad: int = 0) -> Path:
    head = json.dumps({"type": "user", "message": {"role": "user", "content": "x" * pad}}) + "\n" if pad else ""
    return _touch(path, age_h=age_h, text=head + "".join(lines) + '{"type":"assistant"}\n')


def _marker_spec(root: Path, marker=True) -> list[dict]:
    return [{"root": str(root), "pattern": "*.jsonl", "recursive": False, "max_age_h": 48, "seat_marker": marker}]


def test_the_seat_marker_reads_the_channel_open_record_the_channel_writes(tmp_path):
    p = _session(tmp_path / "s.jsonl", _chan("kxxx-prod"))
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"})
    assert not cw.seat_marker_in_prefix(str(p), {"kxxx"}), "another identity's name"
    assert not cw.seat_marker_in_prefix(str(p), set()), "no names match nothing"
    listed = tmp_path / "l.jsonl"
    rec = json.loads(_chan("kxxx-prod"))
    rec["message"]["content"] = [{"type": "text", "text": rec["message"]["content"]}]
    _touch(listed, text=json.dumps(rec) + "\n")
    assert cw.seat_marker_in_prefix(str(listed), {"kxxx-prod"}), "a content list of text blocks"
    event = json.loads(_chan("kxxx-prod", kind="message"))
    event["message"]["content"] += "\nA peer quoting your channel_open line."     # past the byte prefilter
    assert not cw.seat_marker_in_prefix(str(_touch(tmp_path / "k.jsonl", text=json.dumps(event) + "\n")),
                                        {"kxxx-prod"}), "a message event is not a channel_open, even one naming it"
    assert not cw.seat_marker_in_prefix(str(_session(tmp_path / "o.jsonl", _chan("kxxx-prod", source="slack"))),
                                        {"kxxx-prod"}), "only a meshy channel"
    assert not cw.seat_marker_in_prefix(str(_session(tmp_path / "a.jsonl", _chan("kxxx-prod", rtype="assistant"))),
                                        {"kxxx-prod"}), "the seat quoting the tag in its own text"
    quoted = json.loads(_chan("kxxx-prod"))
    quoted["message"]["content"] = "look at this: " + quoted["message"]["content"]
    assert not cw.seat_marker_in_prefix(str(_touch(tmp_path / "q.jsonl", text=json.dumps(quoted) + "\n")),
                                        {"kxxx-prod"}), "a prompt that only mentions the tag"


def test_the_seat_marker_reads_its_prefix_and_the_line_the_limit_cuts(tmp_path, monkeypatch):
    late = _session(tmp_path / "late.jsonl", _chan("kxxx-prod"), pad=cw.SEAT_MARKER_PREFIX_BYTES)
    assert not cw.seat_marker_in_prefix(str(late), {"kxxx-prod"}, reach=cw.SEAT_MARKER_PREFIX_BYTES), "past the prefix"
    assert cw.seat_marker_in_prefix(str(late), {"kxxx-prod"}), "found further on, inside the reach (#729)"
    line = _chan("kxxx-prod")
    edge = tmp_path / "edge.jsonl"
    edge.write_bytes(b"x" * (cw.SEAT_MARKER_PREFIX_BYTES - len(line) // 2) + b"\n" + line.encode())
    assert cw.seat_marker_in_prefix(str(edge), {"kxxx-prod"}), "the line the limit cuts is read on to its newline"
    monkeypatch.setattr(cw, "SEAT_MARKER_LINE_REST_BYTES", 10)
    assert not cw.seat_marker_in_prefix(str(edge), {"kxxx-prod"}), "a line longer than the rest limit does not parse"
    assert cw.seat_marker_in_prefix(str(edge), {"kxxx-prod"}, limit=cw.SEAT_MARKER_PREFIX_BYTES * 2)


def test_seat_marker_discovery_takes_only_this_seats_sessions_from_a_shared_root(tmp_path):
    root = tmp_path / "projects"
    _session(root / "mine.jsonl", _chan("kxxx"), _chan("kxxx-prod"), age_h=2)
    _session(root / "theirs.jsonl", _chan("nxxxxx-prod"), age_h=1)
    _session(root / "plain.jsonl", age_h=1)
    got = cw.discover_candidates(_marker_spec(root), known=set(), known_inodes=set(), now_s=NOW,
                                 seat_names={"kxxx-prod"})
    assert [Path(p).name for p in got] == ["mine.jsonl"]
    listed = cw.discover_candidates(_marker_spec(root, ["nxxxxx-prod"]), known=set(), known_inodes=set(), now_s=NOW,
                                    seat_names={"kxxx-prod"})
    assert [Path(p).name for p in listed] == ["theirs.jsonl"], "a list names the identities itself"
    for bad in ("yes", [], [""], 1):
        assert cw.discover_candidates(_marker_spec(root, bad), known=set(), known_inodes=set(), now_s=NOW,
                                      seat_names={"kxxx-prod"}) == [], bad
    unmarked = [dict(_marker_spec(root)[0], seat_marker=False)]
    assert len(cw.discover_candidates(unmarked, known=set(), known_inodes=set(), now_s=NOW)) == 3


def test_a_session_whose_marker_arrives_later_is_enrolled_a_round_later(tmp_path):
    root = tmp_path / "projects"
    ident = _ident(tmp_path, discover=_marker_spec(root))
    run = Run(tmp_path, ident)
    young = _session(root / "young.jsonl")
    run.pass_()
    assert run.enrolled() == [], "no channel_open yet"
    _session(young, _chan("kxxx"))
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.enrolled() == ["young.jsonl"], "a miss is not remembered"


def test_seat_marker_on_a_dialect_without_channel_records_is_a_config_error(tmp_path):
    ident = _ident(tmp_path, discover=_marker_spec(tmp_path / "projects"))
    ident["context"]["dialect"] = "codex"
    run = Run(tmp_path, ident)
    assert run.pass_()["outcome"] == "config_error"
    assert run.status["kxxx"]["context_error"] == "seat_marker_needs_claude"


def test_seat_identity_names_groups_configured_identities_by_their_seat():
    idents = [{"name": "bxxxxx-prod", "context": {"seat": "memory-bxxxxx"}},
              {"name": "bxxxxx-test", "seat": "memory-bxxxxx"},
              {"name": "uxxx-prod", "context": {"seat": "uxxx"}},
              {"name": "no-seat"}, {"context": {"seat": "x"}}, "junk"]
    assert cw.seat_identity_names(idents) == {"memory-bxxxxx": frozenset({"bxxxxx-prod", "bxxxxx-test"}),
                                              "uxxx": frozenset({"uxxx-prod"})}


def test_the_worker_accepts_a_channel_open_from_any_identity_of_the_seat(tmp_path):
    root = tmp_path / "projects"
    _session(root / "mine.jsonl", _chan("kxxx-test"))
    ident = _ident(tmp_path, discover=_marker_spec(root))
    other = {"name": "kxxx-test", "enabled": False, "context": {"seat": "kxxx"}}
    status: dict = {}
    drained = json.dumps({"status": "drained", "context_held": [], "items_committed": 0, "conflicts": []})
    cw.run_context_worker(
        [ident], all_identities=[ident, other], store_root=str(tmp_path / "ctx_store"),
        set_status=lambda name, **kw: status.setdefault(name, {}).update(kw), note=lambda _m: None,
        rate_controller=cw.RateController(probe_fn=lambda _u: True),
        runner=lambda _argv, _cwd, _t: (0, drained, ""), sleep_fn=lambda _s: None, max_rounds=1)
    ledger = cw.read_ledger(str(tmp_path / "ctx_store" / "kxxx" / "enrollment.json"))
    assert [Path(e["path"]).name for e in ledger["files"].values()] == ["mine.jsonl"]


# ---- a fork of this seat's own session (11 Dec 2026) ------------------------------------------------------------------
# A forked session's file starts with records copied from the parent, marked by a top-level "forkedFrom" (memory-bxxxxx
# 70dbbb, the keys of b228a308 on HQB). Its channel opened in the PARENT, so its prefix holds no channel_open, and under
# seat_marker it was never discovered: memory-bxxxxx's live session went 10 h without an upload on 11 Dec.

PARENT = "a9a9d484-4151-42b5-8bee-f74a03a76a5b"
OTHER = "11111111-2222-4333-8444-555555555555"                          # a session this seat never enrolled


def _fork_lines(parent: str = PARENT, *, quoted: bool = False) -> list[str]:
    """The first records of a forked transcript, in the order and shape read on HQB: two records without the key, then
    the compact boundary and carried-over records with a top-level forkedFrom. `quoted` puts the same text only inside
    a prompt, which must never count."""
    ff = {"sessionId": parent, "messageUuid": "5b45b980-506e-4c43-81c9-0c1744e08462"}
    lines = [{"type": "session-owner", "sessionId": "b228a308-3515-4759-9107-2421017fd146"},
             {"type": "api-request-route", "sessionId": "b228a308-3515-4759-9107-2421017fd146"}]
    if quoted:
        lines.append({"type": "user", "message": {"role": "user", "content": json.dumps({"forkedFrom": ff})}})
    else:
        lines += [{"type": "system", "subtype": "compact_boundary", "forkedFrom": ff},
                  {"type": "user", "isCompactSummary": True, "forkedFrom": ff, "message": {"role": "user", "content": "x"}}]
    return [json.dumps(r) + "\n" for r in lines]


def test_the_fork_record_is_read_from_the_top_level_key_only(tmp_path):
    fork = _session(tmp_path / "f.jsonl", *_fork_lines())
    assert cw.forked_from_in_prefix(str(fork)) == PARENT
    assert cw.forked_from_in_prefix(str(_session(tmp_path / "q.jsonl", *_fork_lines(quoted=True)))) is None, (
        "a prompt that quotes a forkedFrom object is not a fork")
    bad = json.loads(_fork_lines()[2]); bad["forkedFrom"]["sessionId"] = "not-a-session"
    assert cw.forked_from_in_prefix(str(_touch(tmp_path / "b.jsonl", text=json.dumps(bad) + "\n"))) is None
    late = _session(tmp_path / "late.jsonl", *_fork_lines(), pad=cw.SEAT_MARKER_PREFIX_BYTES)
    assert cw.forked_from_in_prefix(str(late)) is None, "past the prefix, as for the marker"
    assert cw.forked_from_in_prefix(str(tmp_path / "missing.jsonl")) is None


def _parents(folder: Path, sid: str = PARENT) -> dict:
    """fork_parents as the worker builds it: `sid` enrolled from a file in `folder`."""
    return {sid: frozenset({cw._folder_key(str(folder / ("%s.jsonl" % sid)))})}


def test_enrolled_session_dirs_are_the_seats_own_transcript_names_and_folders(tmp_path):
    a, b = tmp_path / "proj", tmp_path / "other"
    files = {"k1": {"path": str(a / ("%s.jsonl" % PARENT.upper()))}, "k2": {"path": str(a / "notes.jsonl")},
             "k3": {"path": "/x/agent-abc.jsonl"}, "k4": {}, "k5": None, "k6": {"path": str(b / ("%s.jsonl" % PARENT))}}
    assert cw.enrolled_session_dirs(files) == {PARENT: frozenset({cw._folder_key(str(a / "x")),
                                                                   cw._folder_key(str(b / "x"))})}
    assert cw.enrolled_session_dirs({}) == {} and cw.enrolled_session_dirs(None) == {}


def test_a_fork_of_this_seats_enrolled_session_is_discovered_without_a_marker(tmp_path):
    root = tmp_path / "projects"
    _session(root / "fork.jsonl", *_fork_lines(), age_h=1)
    _session(root / "theirs.jsonl", *_fork_lines(OTHER), age_h=1)
    _session(root / "quoted.jsonl", *_fork_lines(quoted=True), age_h=1)
    _session(root / "plain.jsonl", age_h=1)
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod"})
    got = cw.discover_candidates(_marker_spec(root), fork_parents=_parents(root), **kw)
    assert [Path(p).name for p in got] == ["fork.jsonl"], got
    assert cw.discover_candidates(_marker_spec(root), **kw) == [], "control: without the seat's sessions, no fork qualifies"
    assert cw.discover_candidates(_marker_spec(root), fork_parents={}, **kw) == []
    unmarked = [dict(_marker_spec(root)[0], seat_marker=False)]
    assert len(cw.discover_candidates(unmarked, fork_parents=_parents(root), **kw)) == 4, (
        "without seat_marker nothing changes: every file qualifies as before")


def test_the_worker_enrolls_a_fork_of_its_own_enrolled_session_in_one_round(tmp_path):
    root = tmp_path / "projects"
    ident = _ident(tmp_path, discover=_marker_spec(root))
    run = Run(tmp_path, ident)
    _session(root / ("%s.jsonl" % PARENT), _chan("kxxx"), age_h=3)
    run.pass_()
    assert run.enrolled() == ["%s.jsonl" % PARENT], "control: the parent is this seat's by its marker"
    _session(root / "b228a308-3515-4759-9107-2421017fd146.jsonl", *_fork_lines(), age_h=0)
    _session(root / "c3c3c3c3-1111-4222-8333-444444444444.jsonl", *_fork_lines(OTHER), age_h=0)
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.enrolled() == ["%s.jsonl" % PARENT, "b228a308-3515-4759-9107-2421017fd146.jsonl"], (
        "the fork joins at the next walk; a fork of a session this seat never enrolled does not")


def test_a_fork_naming_another_seats_identity_or_held_by_another_seat_is_refused(tmp_path):
    """Codex on #740 (P1): a parent id in this seat's ledger proves only that the PARENT was ours. A fork with the same
    parent qualifies only when no channel_open in its prefix names any identity, and no other seat holds its inode."""
    root = tmp_path / "projects"
    mine = _session(root / "mine.jsonl", *_fork_lines(), age_h=1)
    _session(root / "theirs.jsonl", *_fork_lines(), _chan("nxxxxx-prod"), age_h=1)        # same parent, another seat
    _session(root / "own-other-name.jsonl", *_fork_lines(), _chan("kxxx-test"), age_h=1)  # this seat's other identity
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod", "kxxx-test"},
              fork_parents=_parents(root))
    got = cw.discover_candidates(_marker_spec(root), **kw)
    assert sorted(Path(p).name for p in got) == ["mine.jsonl", "own-other-name.jsonl"], got
    st = os.stat(mine)
    held = cw.discover_candidates(_marker_spec(root), foreign_inodes={(int(st.st_dev), int(st.st_ino))}, **kw)
    assert sorted(Path(p).name for p in held) == ["own-other-name.jsonl"], (
        "another seat holds the fork's inode: refused; a file with this seat's own marker is not a fork case")


def test_a_markerless_fork_must_sit_in_its_enrolled_parents_folder(tmp_path):
    """oxxxxxx 41a0dd (R5): a markerless fork carries no identity of its own; WHERE it lives is the attribution left.
    Claude writes a fork beside its parent, so it qualifies only in the folder the parent was enrolled from."""
    root = tmp_path / "projects"
    _session(root / "fork.jsonl", *_fork_lines(), age_h=1)
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod"})
    assert [Path(p).name for p in cw.discover_candidates(_marker_spec(root), fork_parents=_parents(root), **kw)] == [
        "fork.jsonl"], "control: beside its parent"
    assert cw.discover_candidates(_marker_spec(root), fork_parents=_parents(tmp_path / "elsewhere"), **kw) == [], (
        "the parent was enrolled from another folder: the fork is not attributed to this seat")
    both = {PARENT: _parents(tmp_path / "elsewhere")[PARENT] | _parents(root)[PARENT]}
    assert len(cw.discover_candidates(_marker_spec(root), fork_parents=both, **kw)) == 1, "any folder of the parent"


def test_the_worker_does_not_enroll_a_fork_outside_its_parents_folder(tmp_path):
    home, away = tmp_path / "projects" / "proj-a", tmp_path / "projects" / "proj-b"
    away.mkdir(parents=True)
    run = Run(tmp_path, _ident(tmp_path, discover=_marker_spec(home) + _marker_spec(away)))
    _session(home / ("%s.jsonl" % PARENT), _chan("kxxx"), age_h=3)
    run.pass_()
    assert run.enrolled() == ["%s.jsonl" % PARENT]
    _session(away / "b228a308-3515-4759-9107-2421017fd146.jsonl", *_fork_lines(), age_h=0)
    _session(home / "d4d4d4d4-1111-4222-8333-444444444444.jsonl", *_fork_lines(), age_h=0)
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.enrolled() == ["%s.jsonl" % PARENT, "d4d4d4d4-1111-4222-8333-444444444444.jsonl"], (
        "the fork beside the parent joins; the one in another project folder does not")


def _tag_line(attrs: str) -> str:
    rec = json.loads(_chan("kxxx-prod"))
    rec["message"]["content"] = "<channel %s>" % attrs
    return json.dumps(rec) + "\n"


def test_a_malformed_tag_is_parsed_in_linear_time_and_a_tag_past_the_cap_is_not_read(tmp_path):
    """Codex on #740 r2: a long run of name characters with no '=' made the attribute scan quadratic (32 KiB took
    11 s on HQD). A full prefix of such tags, one per record, now parses in well under a second."""
    import time
    lines = [_chan("kxxx-prod")] + [_tag_line('kind="channel_open" source="plugin:meshy:meshy" ' + "a" * 4000)] * 250
    p = _session(tmp_path / "m.jsonl", *lines)
    t0 = time.perf_counter()
    assert cw.forked_from_in_prefix(str(p)) is None
    assert cw.channel_open_identities(p.read_bytes()[:cw.SEAT_MARKER_PREFIX_BYTES]) == frozenset({"kxxx-prod"})
    assert time.perf_counter() - t0 < 5.0, "quadratic attribute scan"
    pad = " x" * (cw._TAG_ATTR_SCAN_MAX // 2)
    late = _session(tmp_path / "late.jsonl",
                    _tag_line('kind="channel_open" source="plugin:meshy:meshy"' + pad + ' identity="kxxx-prod"'))
    early = _session(tmp_path / "early.jsonl", _tag_line(
        'kind="channel_open" source="plugin:meshy:meshy" identity="kxxx-prod" note="%s"' % ("x" * cw._TAG_ATTR_SCAN_MAX)))
    assert not cw.seat_marker_in_prefix(str(late), {"kxxx-prod"}), "an identity past the cap is not read"
    assert not cw.seat_marker_in_prefix(str(early), {"kxxx-prod"}), (
        "a tag past the cap is not read at all, even with the identity first (it is doubt, never a marker)")
    short = _session(tmp_path / "short.jsonl",
                     _tag_line('kind="channel_open" source="plugin:meshy:meshy" identity="kxxx-prod" note="' + "x" * 200 + '"'))
    assert cw.seat_marker_in_prefix(str(short), {"kxxx-prod"}), "control: the same tag under the cap"


def test_a_markerless_fork_fails_closed_when_any_channel_open_tag_was_not_read_completely(tmp_path):
    """oxxxxxx bc14ba (Codex on #740 r3): the fork branch fails closed on any doubt. A channel tag the reader started
    and could not finish (past the attribute cap, a quote never closed), a meshy channel_open with no identity, or a
    line holding channel_open that does not parse may hide another seat's identity: the fork does not qualify."""
    root = tmp_path / "projects"
    meshy = 'kind="channel_open" source="plugin:meshy:meshy"'
    note = ' note="%s"' % ("x" * (cw._TAG_ATTR_SCAN_MAX - len(meshy) - len(' note=""') - len(' identity="nxxxxx-prod"') + 1))
    padded = _tag_line(meshy + note + ' identity="nxxxxx-prod"')
    assert len(json.loads(padded)["message"]["content"]) - len("<channel >") == cw._TAG_ATTR_SCAN_MAX + 1
    _session(root / "padded-note.jsonl", *_fork_lines(), padded, age_h=1)   # the review's fixture: closes at 4097
    _session(root / "open-quote.jsonl", *_fork_lines(), _tag_line(meshy + ' identity="nxxxxx-prod'), age_h=1)
    _session(root / "no-identity.jsonl", *_fork_lines(), _tag_line(meshy), age_h=1)
    _session(root / "kind-unread.jsonl", *_fork_lines(),          # "kind" not a complete attribute: kind may be hidden
             _tag_line('kind ="channel_open" source="plugin:meshy:meshy" identity="nxxxxx-prod"'), age_h=1)
    _session(root / "cut-record.jsonl", *_fork_lines(), _tag_line(meshy + ' identity="nxxxxx-prod"')[:-30] + "\n",
             age_h=1)
    _session(root / "mine.jsonl", *_fork_lines(), _tag_line('kind="message" source="plugin:meshy:meshy" identity="x"'),
             age_h=1)
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod"}, fork_parents=_parents(root))
    assert [Path(p).name for p in cw.discover_candidates(_marker_spec(root), **kw)] == ["mine.jsonl"], (
        "only the fork whose every channel tag was read completely, naming no channel_open identity")
    full = _session(tmp_path / "full.jsonl", _tag_line(meshy + note[:-2] + '" identity="kxxx-prod"'))
    assert cw.seat_marker_in_prefix(str(full), {"kxxx-prod"}), "control: a tag of exactly the cap is read"
    assert cw.channel_open_identities(full.read_bytes()) == frozenset({"kxxx-prod"})


def test_a_fork_whose_prefix_limit_falls_inside_a_record_quoting_channel_open_is_discovered(tmp_path):
    """15 Dec 2026, memory-bxxxxx 0c46f5: the 1 MiB limit fell inside a long record of the seat's own that quotes the
    word. The cut half did not parse, counted as another seat's marker, and the live session was never enrolled. The
    line is read on to its newline; a fork whose cut record IS another seat's channel_open is still refused."""
    root = tmp_path / "projects"
    head = "".join(_fork_lines())
    def cut(name, record):                      # the limit falls in the middle of `record`
        half = len(record) // 2
        pad = json.dumps({"type": "progress", "pad": ""}) + "\n"
        fill = cw.SEAT_MARKER_PREFIX_BYTES - half - len(head) - len(pad)
        text = head + pad.replace('""', '"%s"' % ("p" * fill)) + record + "\n"
        assert text[:cw.SEAT_MARKER_PREFIX_BYTES].endswith(record[:half]), "control: the limit cuts the record"
        return _touch(root / name, text=text, age_h=1)
    said = json.dumps({"type": "assistant", "message": {"content": "the old note says channel_open " + "w" * 4000}})
    ours = cut("ours.jsonl", said)
    cut("theirs.jsonl", _chan("nxxxxx-prod"))
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod"}, fork_parents=_parents(root))
    problems: list = []
    got = cw.discover_candidates(_marker_spec(root), problems=problems, **kw)
    assert got == [str(ours)]
    assert [(Path(p["path"]).name, p["code"]) for p in problems] == [("theirs.jsonl", "fork_names_another_identity")]


def test_a_record_longer_than_the_rest_limit_stays_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "SEAT_MARKER_LINE_REST_BYTES", 50)
    p = tmp_path / "long.jsonl"
    p.write_bytes(b"a" * 100 + b"\n" + b"b" * 200 + b"\n" + b"c\n")
    assert cw._read_prefix(str(p), 120) == b"a" * 100 + b"\n" + b"b" * 69
    assert cw._read_prefix(str(p), 101) == b"a" * 100 + b"\n", "a limit at a line's end reads nothing more"
    assert cw._read_prefix(str(p), 270) == b"a" * 100 + b"\n" + b"b" * 200 + b"\n", "to the newline and no further"


def test_a_refused_fork_of_the_seats_own_session_shows_in_the_status_and_once_a_day_in_the_log(tmp_path):
    """Nothing said that memory-bxxxxx's fork was left out: context_worker ok, context_discovered 0, no problem."""
    root = tmp_path / "projects"
    ident = _ident(tmp_path, discover=_marker_spec(root))
    run = Run(tmp_path, ident)
    _session(root / ("%s.jsonl" % PARENT), _chan("kxxx"), age_h=3)
    run.pass_()
    assert run.status["kxxx"]["context_discover_problems"] is None, "control: nothing refused yet"
    fork = _session(root / "b228a308-3515-4759-9107-2421017fd146.jsonl", *_fork_lines(),
                    _tag_line('kind="channel_open" source="plugin:meshy:meshy"'), age_h=0)
    _session(root / "c3c3c3c3-1111-4222-8333-444444444444.jsonl", *_fork_lines(OTHER), _chan("nxxxxx-prod"), age_h=0)
    seen: dict = {}                             # seat_notes, which the worker keeps across rounds
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S, seat_notes=seen)
    assert run.status["kxxx"]["context_discover_problems"] == [
        {"spec_index": 0, "key": "seat_marker", "path": str(fork), "code": "fork_with_unread_channel_open"}], (
        "this seat's own fork is named; a fork of a session it never enrolled is not its business")
    second = _session(root / "d4d4d4d4-1111-4222-8333-444444444444.jsonl", *_fork_lines(),
                      _tag_line('kind="channel_open" source="plugin:meshy:meshy"'), age_h=0)
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S, seat_notes=seen)
    assert [sum("left out" in n and f.name in n for n in run.notes) for f in (fork, second)] == [1, 1], run.notes


def test_a_fork_held_by_another_seat_is_named_and_the_list_is_capped(tmp_path):
    root = tmp_path / "projects"
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod"}, fork_parents=_parents(root))
    st = os.stat(_session(root / "held.jsonl", *_fork_lines(), age_h=1))
    problems: list = []
    assert cw.discover_candidates(_marker_spec(root), foreign_inodes={(int(st.st_dev), int(st.st_ino))},
                                  problems=problems, **kw) == []
    assert [p["code"] for p in problems] == ["fork_held_by_another_seat"]
    for n in range(cw.FORK_PROBLEMS_MAX + 3):
        _session(root / ("t%02d.jsonl" % n), *_fork_lines(), _chan("nxxxxx-prod"), age_h=1)
    problems = []
    cw.discover_candidates(_marker_spec(root), problems=problems, **kw)
    assert len(problems) == cw.FORK_PROBLEMS_MAX


def test_the_real_forks_near_misses_are_not_doubt(tmp_path):
    """memory-bxxxxx 4ea4bf, read-only on HQB's real fork: its compact summary mentions channel_open in prose, two
    attachments carry '<channel source=...' inside instruction text, and the 1 MB limit cuts a last line that holds
    '<channel source=...' text but no channel_open. None is a tag the reader started: the fork still qualifies."""
    root = tmp_path / "projects"
    prose = json.dumps({"type": "user", "isCompactSummary": True, "message": {"role": "user", "content":
                        "Summary: the meshy channel_open event was received for bxxxxx and bxxxxx-prod."}}) + "\n"
    attach = json.dumps({"type": "attachment", "content": 'Mail arrives as <channel source="meshy" kind=...> events.'})
    cut = json.dumps({"type": "attachment", "content": 'Read <channel source="plugin:meshy:meshy"> ' + "y" * (
        cw.SEAT_MARKER_PREFIX_BYTES)})
    _session(root / "real-shape.jsonl", *_fork_lines(), prose, attach + "\n", attach + "\n", cut + "\n", age_h=1)
    kw = dict(known=set(), known_inodes=set(), now_s=NOW, seat_names={"kxxx-prod"}, fork_parents=_parents(root))
    assert [Path(p).name for p in cw.discover_candidates(_marker_spec(root), **kw)] == ["real-shape.jsonl"]


def test_seat_marker_names_may_be_any_iterable(tmp_path):
    p = _session(tmp_path / "s.jsonl", _chan("nxxxxx-prod"), _chan("kxxx-prod"))
    assert cw.seat_marker_in_prefix(str(p), iter(["kxxx-prod"])), "a one-shot iterable is read once, not consumed"


def test_inodes_of_other_seats_are_read_from_the_box_map():
    box = {(1, 2): "kxxx", (1, 3): "nxxxxx", (1, 4): ("nxxxxx", "C:/x"), ("pair", "k"): ("uxxx", "C:/y"),
           (1, 5): None, (1, "6"): "uxxx"}
    assert cw._inodes_of_other_seats(box, "kxxx") == frozenset({(1, 3), (1, 4)})
    assert cw._inodes_of_other_seats(None, "kxxx") == frozenset()


def test_the_worker_does_not_enroll_a_fork_another_seat_holds(tmp_path):
    root = tmp_path / "projects"
    box: dict = {}
    run = Run(tmp_path, _ident(tmp_path, discover=_marker_spec(root)), box=box)
    _session(root / ("%s.jsonl" % PARENT), _chan("kxxx"), age_h=3)
    run.pass_()
    assert run.enrolled() == ["%s.jsonl" % PARENT]
    fork = _session(root / "b228a308-3515-4759-9107-2421017fd146.jsonl", *_fork_lines(), age_h=0)
    st = os.stat(fork)
    box[(int(st.st_dev), int(st.st_ino))] = "nxxxxx"
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.enrolled() == ["%s.jsonl" % PARENT], "the fork's inode is another seat's: it is not this seat's fork"


def test_deep_nesting_in_the_prefix_is_skipped_not_raised(tmp_path):
    deep = '{"forkedFrom": {"sessionId": "%s"}, "channel_open": %s%s}\n' % (PARENT, "[" * 200_000, "]" * 200_000)
    p = _session(tmp_path / "deep.jsonl", deep, _chan("kxxx-prod"), *_fork_lines(OTHER))
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}), "the deep line is skipped, the next record still read"
    assert cw.forked_from_in_prefix(str(p)) == OTHER, "the deep line is skipped, the next fork record still read"
    only = _touch(tmp_path / "only.jsonl", text=deep)
    assert cw.forked_from_in_prefix(str(only)) is None and not cw.seat_marker_in_prefix(str(only), {"kxxx-prod"})
    assert cw.discover_candidates(_marker_spec(tmp_path), known=set(), known_inodes=set(), now_s=NOW,
                                  seat_names={"kxxx-prod"}, fork_parents=_parents(tmp_path)) == [
        str(p)], "discovery goes on past a file it cannot parse"


def test_both_prefix_readers_open_through_the_regular_file_helper(tmp_path, monkeypatch):
    """Codex on #740 (P2): a FIFO or symlink swapped in after the walk's lstat is refused by open_regular_read
    (O_NOFOLLOW, O_NONBLOCK, fstat), never followed or waited on. Both readers go through it."""
    p = _session(tmp_path / "f.jsonl", _chan("kxxx-prod"), *_fork_lines())
    calls = []
    real = cw.postbox_os.open_regular_read

    def spy(path, **kw):
        calls.append(os.path.basename(path))
        return real(path, **kw)
    monkeypatch.setattr(cw.postbox_os, "open_regular_read", spy)
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}) and cw.forked_from_in_prefix(str(p)) == PARENT
    assert calls == ["f.jsonl", "f.jsonl"]

    def refuse(path, **kw):
        raise ValueError("not a regular file")
    monkeypatch.setattr(cw.postbox_os, "open_regular_read", refuse)
    assert not cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}) and cw.forked_from_in_prefix(str(p)) is None
    monkeypatch.setattr(cw.postbox_os, "open_regular_read", real)
    assert cw.forked_from_in_prefix(str(tmp_path)) is None, "a folder is not a regular file"


def test_a_stalled_upload_is_noted_once_a_day_while_a_newer_unenrolled_file_grows(tmp_path):
    root = tmp_path / "projects"
    ident = _ident(tmp_path, discover=_marker_spec(root))
    run = Run(tmp_path, ident)
    notes: dict = {}
    _session(root / "old.jsonl", _chan("kxxx"), age_h=7)
    run.pass_(seat_notes=notes)
    assert run.enrolled() == ["old.jsonl"] and run.status["kxxx"]["context_stall"] is None
    _session(root / "new.jsonl", age_h=0.5)              # this seat's new session, its marker not written yet
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S, seat_notes=notes)
    stall = run.status["kxxx"]["context_stall"]
    assert Path(stall["enrolled"]).name == "old.jsonl" and Path(stall["newer"]).name == "new.jsonl"
    assert stall["idle_h"] == 7.0 and stall["newer_age_min"] == 30.0
    stalled = lambda: [n for n in run.notes if "may have stopped following" in n]  # noqa: E731
    assert len(stalled()) == 1 and "old.jsonl" in stalled()[0] and "new.jsonl" in stalled()[0]
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S, seat_notes=notes)
    assert len(stalled()) == 1, "once per file per day"
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S, wall_s=NOW + 86400 - 2 * 3600, seat_notes=notes)
    assert len(stalled()) == 1, "next day, but the newer file is now idle 22 h itself: no hint"
    _session(root / "new.jsonl", _chan("kxxx"), age_h=0.0)
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S, seat_notes=notes)
    assert "new.jsonl" in run.enrolled() and run.status["kxxx"]["context_stall"] is None, "cleared once enrolled"


def test_no_stall_while_the_seat_writes_or_when_the_newer_file_is_another_seats(tmp_path):
    root = tmp_path / "projects"
    _session(root / "mine.jsonl", _chan("kxxx"), age_h=5)
    _session(root / "other.jsonl", age_h=0.2)
    run = Run(tmp_path, _ident(tmp_path, discover=_marker_spec(root)))
    run.pass_()
    assert run.status["kxxx"]["context_stall"] is None, "5 h idle is under DISCOVER_STALL_H"
    _session(root / "mine.jsonl", _chan("kxxx"), age_h=8)
    st = os.stat(root / "other.jsonl")
    run.box[(int(st.st_dev), int(st.st_ino))] = "nxxxxx"
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.status["kxxx"]["context_stall"] is None, "a newer file another seat enrolled is not this seat's stall"
    del run.box[(int(st.st_dev), int(st.st_ino))]
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert Path(run.status["kxxx"]["context_stall"]["newer"]).name == "other.jsonl", "control: unenrolled, it is"


def test_the_sources_visited_line_is_written_when_the_sending_sources_change(tmp_path):
    root = tmp_path / "projects"
    _session(root / "a.jsonl", _chan("kxxx"), age_h=3)
    _session(root / "b.jsonl", _chan("kxxx"), age_h=1)
    run = Run(tmp_path, _ident(tmp_path, discover=_marker_spec(root)))
    notes: dict = {}
    run.pass_(extra={"visited": [{"source_index": 1, "batches": 4}, {"source_index": 0, "batches": 0}]},
              seat_notes=notes)
    visited = lambda: [n for n in run.notes if "context pass visited" in n]  # noqa: E731
    assert visited() == ["kxxx: context pass visited 2 sources, sent from b.jsonl (4 batches)"]
    run.pass_(extra={"visited": [{"source_index": 1, "batches": 2}, {"source_index": 0, "batches": 0}]},
              seat_notes=notes)
    assert len(visited()) == 1, "the same source sending again: no line"
    run.pass_(extra={"visited": [{"source_index": 1, "batches": 0}, {"source_index": 0, "batches": 3},
                                 {"source_index": 9, "batches": 1}, {"source_index": "0", "batches": 1}]},
              seat_notes=notes)
    assert visited()[-1] == "kxxx: context pass visited 2 sources, sent from a.jsonl (3 batches)", \
        "out-of-range and malformed rows are dropped"
    before = len(visited())
    for order in ([{"source_index": 0, "batches": 0}, {"source_index": 1, "batches": 0}],
                  [{"source_index": 1, "batches": 0}, {"source_index": 0, "batches": 0}]):
        run.pass_(extra={"visited": order}, seat_notes=notes)
    assert len(visited()) == before, "a pass that sent nothing writes no line, whatever the order it visited in"
    run.pass_(extra={"visited": [{"source_index": 0, "batches": 1}, {"source_index": 1, "batches": 0}]},
              seat_notes=notes)
    assert len(visited()) == before, "after idle passes, the same source sending again is still no new line"
    run.pass_(extra={"visited": [{"source_index": 0, "batches": 0}]}, seat_notes=None)
    assert len(visited()) == before, "without seat_notes too: nothing sent, nothing written"
    run.pass_(extra={"visited": [{"source_index": 1, "batches": 5}]}, seat_notes=None)
    assert visited()[-1] == "kxxx: context pass visited 1 source, sent from b.jsonl (5 batches)"
    run.pass_(extra={"visited": [{"source_index": 0, "batches": 1}, {"source_index": 1, "batches": 2}]},
              seat_notes=notes)
    before = len(visited())
    run.pass_(extra={"visited": [{"source_index": 1, "batches": 1}, {"source_index": 0, "batches": 1}]},
              seat_notes=notes)
    assert len(visited()) == before, "the same two senders in the other order: no new line (Codex on #741)"


class _RefusingNotes(list):
    """A note sink whose first N appends are refused, as a saturated postbox.err.log refuses them."""

    def __init__(self, refuse: int):
        super().__init__()
        self.refuse = refuse

    def append(self, item):
        if self.refuse > 0:
            self.refuse -= 1
            return False
        super().append(item)
        return True


def test_a_visited_line_the_log_refused_is_written_at_the_next_send(tmp_path):
    root = tmp_path / "projects"
    _session(root / "a.jsonl", _chan("kxxx"), age_h=3)
    run = Run(tmp_path, _ident(tmp_path, discover=_marker_spec(root)))
    run.notes = _RefusingNotes(refuse=1)
    notes: dict = {}
    run.pass_(extra={"visited": [{"source_index": 0, "batches": 2}]}, seat_notes=notes)
    assert [n for n in run.notes if "context pass visited" in n] == [], "control: the first append was refused"
    run.pass_(extra={"visited": [{"source_index": 0, "batches": 1}]}, seat_notes=notes)
    assert [n for n in run.notes if "context pass visited" in n] == [
        "kxxx: context pass visited 1 source, sent from a.jsonl (1 batches)"], "the refused line is not remembered"


# ---- where the channel_open sits, by box (kxxx's P1 on #486) ------------------------------------------------------
# HQB (Claude Code 2.1.296, 2 Nov): a queue-operation record with the tag as its top-level `content`, then a user
# record, both within the first 26 KB. HQD (kxxx's 218956a8): first one at byte 498,395, in queue-operation,
# api-request-blob and attachment records, behind SessionStart hook output.

def _tag(identity: str) -> str:
    return json.loads(_chan(identity))["message"]["content"]


def test_a_queue_operation_record_carries_the_marker_as_hqb_writes_it(tmp_path):
    rec = {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-11-02T09:45:31.000Z",
           "sessionId": "1cba694e", "content": _tag("kxxx-prod")}
    p = _touch(tmp_path / "q.jsonl", text=json.dumps(rec) + "\n")
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"})


def test_an_attachment_or_request_blob_record_carries_the_marker_at_any_shallow_depth(tmp_path):
    att = {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [_tag("kxxx-prod")]}}
    blob = {"type": "api-request-blob", "request": {"messages": [{"role": "user", "content": [
        {"type": "text", "text": _tag("kxxx-prod")}]}]}}
    for i, rec in enumerate((att, blob)):
        p = _touch(tmp_path / ("r%d.jsonl" % i), text=json.dumps(rec) + "\n")
        assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}), rec["type"]
    deep: dict = {"type": "attachment"}
    node = deep
    for _ in range(cw._MARKER_WALK_DEPTH + 1):
        node["x"] = {}
        node = node["x"]
    node["content"] = _tag("kxxx-prod")
    p = _touch(tmp_path / "deep.jsonl", text=json.dumps(deep) + "\n")
    assert not cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}), "deeper than _MARKER_WALK_DEPTH is not read"


def test_a_tool_result_that_quotes_a_channel_open_is_not_a_marker(tmp_path):
    rec = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": _tag("kxxx-prod")},
        {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": _tag("kxxx-prod")}]}]}}
    p = _touch(tmp_path / "t.jsonl", text=json.dumps(rec) + "\n")
    assert not cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}), "tool output can quote another seat's transcript"


def test_a_marker_past_64_kb_but_inside_the_prefix_is_found_as_on_hqd(tmp_path):
    hooks = "".join(json.dumps({"type": "attachment", "attachment": {"content": "h" * 4000}}) + "\n"
                    for _ in range(125))                                     # about 500 KB of hook output first
    rec = {"type": "queue-operation", "operation": "enqueue", "content": _tag("kxxx-prod")}
    p = _touch(tmp_path / "hqd.jsonl", text=hooks + json.dumps(rec) + "\n")
    assert 498_000 < hooks.encode().__len__() < cw.SEAT_MARKER_PREFIX_BYTES
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"})


# ---- Codex session_meta filters and visible discover-spec problems --------------------------------------------

def test_session_meta_originator_enrolls_only_the_interactive_rollout(tmp_path):
    root = tmp_path / "projects"
    _codex_meta(root / "interactive.jsonl", age_h=2)
    _codex_meta(root / "review.jsonl", originator="codex_exec", source="exec", age_h=1)
    ident = _ident(tmp_path, discover=[{"root": str(root), "session_meta": {"originator": "codex-tui"}}])
    ident["context"]["dialect"] = "codex"
    run = Run(tmp_path, ident)
    run.pass_()
    assert run.enrolled() == ["interactive.jsonl"]
    assert run.status["kxxx"]["context_discover_problems"] is None


def test_without_session_meta_filter_both_codex_rollouts_are_still_enrolled(tmp_path):
    root = tmp_path / "projects"
    _codex_meta(root / "interactive.jsonl", age_h=2)
    _codex_meta(root / "review.jsonl", originator="codex_exec", source="exec", age_h=1)
    ident = _ident(tmp_path)
    ident["context"]["dialect"] = "codex"
    run = Run(tmp_path, ident)
    run.pass_()
    assert run.enrolled() == ["interactive.jsonl", "review.jsonl"]


@pytest.mark.parametrize("prefix,cwd,matches", [
    ("a/b", "a/b", True),
    ("a/b", "a/b/src", True),
    ("a/b", r"a\b\src", True),
    (r"a\b", "a/b/../b/src", True),
    ("a/b", "a/bc", False),
    ("a/b", r"a\bc\src", False),
    ("a/b", "elsewhere/b", False),
    ("A/B", "a/b", os.path.normcase("A") == os.path.normcase("a")),
])
def test_session_meta_cwd_prefix_is_normalized_and_respects_path_boundaries(tmp_path, prefix, cwd, matches):
    root = tmp_path / "projects"
    # Native absolute roots keep this test valid on Windows and on the Mac/Linux review hosts.
    prefix, cwd = str(tmp_path) + "/" + prefix, str(tmp_path) + "/" + cwd
    _codex_meta(root / "rollout.jsonl", cwd=cwd)
    spec = [{"root": str(root), "session_meta": {"cwd_prefix": prefix}}]
    got = cw.discover_candidates(spec, known=set(), known_inodes=set(), now_s=NOW)
    assert bool(got) is matches


def test_session_meta_requires_every_configured_field_and_missing_fields_fail_closed(tmp_path):
    root = tmp_path / "projects"
    prefix = str(tmp_path / "workspace" / "a" / "b")
    _codex_meta(root / "match.jsonl", cwd=prefix)
    _codex_meta(root / "wrong-originator.jsonl", originator="codex_exec", source="exec", cwd=prefix)
    _codex_meta(root / "wrong-cwd.jsonl", cwd=prefix + "c")
    _touch(root / "missing-cwd.jsonl", text=json.dumps({
        "type": "session_meta", "payload": {"originator": "codex-tui"}}) + "\n")
    _touch(root / "missing-originator.jsonl", text=json.dumps({
        "type": "session_meta", "payload": {"cwd": prefix}}) + "\n")
    spec = [{"root": str(root), "session_meta": {"originator": "codex-tui", "cwd_prefix": prefix}}]
    got = cw.discover_candidates(spec, known=set(), known_inodes=set(), now_s=NOW)
    assert [Path(p).name for p in got] == ["match.jsonl"]


@pytest.mark.parametrize("relative", ["workspace", "./workspace", "../workspace", "C:workspace"])
def test_relative_cwd_prefix_is_refused_visibly_instead_of_using_the_worker_cwd(tmp_path, relative):
    root = tmp_path / "projects"
    _codex_meta(root / "rollout.jsonl", cwd=os.path.abspath(relative))
    problems = []
    got = cw.discover_candidates([{"root": str(root), "session_meta": {"cwd_prefix": relative}}],
                                 known=set(), known_inodes=set(), now_s=NOW, problems=problems)
    assert got == []
    assert problems == [{"spec_index": 0, "key": "session_meta.cwd_prefix",
                         "code": "invalid_session_meta_filter"}]


@pytest.mark.skipif(os.name != "nt", reason="Windows drive semantics")
def test_session_meta_cwd_prefix_refuses_a_different_windows_drive(tmp_path):
    path = _codex_meta(tmp_path / "rollout.jsonl", cwd="D:/a/b")
    assert not cw.session_meta_matches(str(path), {"cwd_prefix": "C:/a/b"})


@pytest.mark.parametrize("first", [
    '{"type":"event_msg","payload":{}}\n',
    "not json\n",
    "[]\n",
    '{"type":"session_meta","payload":[]}\n',
    '{"type":"session_meta","payload":{"originator":"codex-tui"}}',  # incomplete JSONL record
])
def test_session_meta_rejects_bad_or_incomplete_first_record_even_with_a_later_match(tmp_path, first):
    root = tmp_path / "projects"
    valid = '{"type":"session_meta","payload":{"originator":"codex-tui"}}\n'
    # The no-newline case remains incomplete instead of being joined to a second record.
    text = first + valid if first.endswith("\n") else first
    _touch(root / "rollout.jsonl", text=text)
    got = cw.discover_candidates([{"root": str(root), "session_meta": {"originator": "codex-tui"}}],
                                 known=set(), known_inodes=set(), now_s=NOW)
    assert got == []


def test_session_meta_rejects_an_oversize_first_line_and_accepts_the_same_file_without_filter(tmp_path):
    root = tmp_path / "projects"
    _touch(root / "rollout.jsonl", text=json.dumps({"type": "session_meta", "payload": {
        "originator": "codex-tui", "padding": "x" * cw.SESSION_META_MAX_LINE_BYTES}}) + "\n")
    spec = {"root": str(root), "session_meta": {"originator": "codex-tui"}}
    assert cw.discover_candidates([spec], known=set(), known_inodes=set(), now_s=NOW) == []
    assert len(cw.discover_candidates([{"root": str(root)}], known=set(), known_inodes=set(), now_s=NOW)) == 1


def test_session_meta_first_line_read_never_exceeds_its_cap(tmp_path, monkeypatch):
    path = _codex_meta(tmp_path / "rollout.jsonl")
    raw = path.read_bytes()
    reads = []

    class HeaderOnly:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def readline(self, limit):
            reads.append(limit)
            return raw[:limit]

    monkeypatch.setattr(cw, "open", lambda *_args, **_kw: HeaderOnly(), raising=False)
    assert cw.session_meta_matches(str(path), {"originator": "codex-tui"}, limit=len(raw))
    assert not cw.session_meta_matches(str(path), {"originator": "codex-tui"}, limit=len(raw) - 1)
    assert reads == [len(raw), len(raw) - 1]


def test_session_meta_content_is_read_only_after_other_candidate_checks(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    good = _codex_meta(root / "good.jsonl")
    _codex_meta(root / "old.jsonl", age_h=49)
    _codex_meta(root / "excluded.jsonl")
    known = _codex_meta(root / "known.jsonl")
    claimed = _codex_meta(root / "claimed.jsonl")
    _codex_meta(root / "wrong-extension.txt")
    st = os.stat(claimed)
    reads = []
    real = cw.session_meta_matches

    def checked(path, wanted):
        reads.append(Path(path).name)
        return real(path, wanted)

    monkeypatch.setattr(cw, "session_meta_matches", checked)
    spec = [{"root": str(root), "exclude_globs": ["excluded.jsonl"],
             "session_meta": {"originator": "codex-tui"}}]
    got = cw.discover_candidates(spec, known={os.path.normcase(str(known))},
                                 known_inodes={(int(st.st_dev), int(st.st_ino))}, now_s=NOW)
    assert got == [str(good)]
    assert reads == ["good.jsonl"]


def test_unknown_discover_key_refuses_only_that_spec_and_is_visible_then_cleared(tmp_path):
    root = tmp_path / "projects"
    _codex_meta(root / "bad" / "refused.jsonl")
    _codex_meta(root / "good" / "accepted.jsonl")
    specs = [{"root": str(root / "bad"), "max_sources": 1}, {"root": str(root / "good")}]
    ident = _ident(tmp_path, discover=specs)
    run = Run(tmp_path, ident)
    run.pass_()
    assert run.enrolled() == ["accepted.jsonl"]
    assert run.status["kxxx"]["context_discover_problems"] == [
        {"spec_index": 0, "key": "max_sources", "code": "unknown_discover_key"}]
    assert any("spec 0" in n and "max_sources" in n for n in run.notes)
    assert "kxxx" not in run.quarantined
    del specs[0]["max_sources"]
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S)
    assert run.enrolled() == ["accepted.jsonl", "refused.jsonl"]
    assert run.status["kxxx"]["context_discover_problems"] is None


@pytest.mark.parametrize("meta,key", [
    (None, "session_meta"),
    ("codex-tui", "session_meta"),
    ({"originator": ""}, "session_meta.originator"),
    ({"originator": 1}, "session_meta.originator"),
    ({"cwd_prefix": " "}, "session_meta.cwd_prefix"),
    ({"cwd_prefix": "C:/a/\0"}, "session_meta.cwd_prefix"),
    ({"source": "exec"}, "session_meta.source"),
])
def test_invalid_session_meta_specs_enroll_nothing_and_report_the_field(tmp_path, meta, key):
    root = tmp_path / "projects"
    _codex_meta(root / "rollout.jsonl")
    problems = []
    got = cw.discover_candidates([{"root": str(root), "session_meta": meta}], known=set(),
                                 known_inodes=set(), now_s=NOW, problems=problems)
    assert got == [] and len(problems) == 1
    assert problems[0]["spec_index"] == 0 and problems[0]["key"] == key


def test_a_live_session_is_enrolled_at_the_first_walk_ahead_of_a_long_backfill(tmp_path):
    """oxxxxxx, 11 Dec 2026: max_age_h 1528 (a 64-day backfill) over a root full of old subagent files. Oldest first
    alone put the live main session, whose mtime is always the newest, behind the whole backlog, 8 files a walk, so
    nothing of the seat's current work reached the store for days. A file written within DISCOVER_LIVE_FIRST_H goes
    first; the backlog still drains oldest first."""
    root = tmp_path / "projects"
    ident = _ident(tmp_path, discover=[{"root": str(root), "pattern": "*.jsonl", "recursive": True, "max_age_h": 1528}])
    run = Run(tmp_path, ident)
    for n in range(20):
        _touch(root / "old" / "subagents" / ("agent-%02d.jsonl" % n), age_h=1500 - n * 70)
    _touch(root / "proj" / "live-main.jsonl", age_h=0.01)
    run.pass_()
    got = run.enrolled()
    assert "live-main.jsonl" in got, "the live session waited behind the backlog"
    assert len(got) == cw.DISCOVER_MAX_PER_ROUND
    assert sorted(got)[:cw.DISCOVER_MAX_PER_ROUND - 1] == ["agent-%02d.jsonl" % n for n in range(cw.DISCOVER_MAX_PER_ROUND - 1)], \
        "the rest of the walk still takes the backlog oldest first"


def _sources_of(argv) -> list[str]:
    """The file names an upload child was given: --source pairs, or the --sources-file's list."""
    if "--sources-file" in argv:
        listed = json.loads(Path(argv[argv.index("--sources-file") + 1]).read_text(encoding="utf-8"))["sources"]
    else:
        listed = [argv[i + 1] for i, a in enumerate(argv) if a == "--source"]
    return sorted(Path(p).name for p in listed)


def test_one_enrolled_file_replaced_on_disk_is_set_aside_and_the_rest_keeps_uploading(tmp_path):
    """11 Dec 2026, a Codex seat on HQB: a client reopened an old thread and rewrote its rollout (a new inode at an
    enrolled path), and file_identity_changed stopped EVERY upload of the seat, the live file's too, until someone
    noticed. The changed file is now left out and named; the seat is not quarantined and its other files go on."""
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    root = tmp_path / "projects"
    _touch(root / "p" / "live.jsonl")
    old = _touch(root / "p" / "old.jsonl", age_h=30)
    seat_notes: dict = {}
    day = {"now": "2026-10-27T12:00:00Z"}                   # the worker's UTC clock, controlled (Codex P3 on #736)
    clock = lambda: day["now"]                              # noqa: E731
    run.pass_(seat_notes=seat_notes, now_fn=clock)
    assert run.enrolled() == ["live.jsonl", "old.jsonl"] and _sources_of(run.argvs[-1]) == ["live.jsonl", "old.jsonl"]

    newer = _touch(root / "p" / "old.jsonl.new", text='{"type":"user","rewritten":true}\n')
    os.replace(newer, old)                                  # both existed, so the path now holds another inode
    out = run.pass_(advance_s=cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S, seat_notes=seat_notes, now_fn=clock)
    assert out["outcome"] != "conflict" and "kxxx" not in run.quarantined, (out, run.notes)
    assert _sources_of(run.argvs[-1]) == ["live.jsonl"], "the changed file is not uploaded, the live one is"
    assert run.status["kxxx"]["context_set_aside"] == [{"file": "old.jsonl", "reason": "file_identity_changed"}]
    said = [n for n in run.notes if "is set aside" in n and "old.jsonl" in n]
    assert len(said) == 1, run.notes
    assert "Do NOT delete its enrollment entries" in said[0] and "remove its entry" not in said[0], \
        "no advice that would re-send a kept session id under used wire keys (Codex P2-3 on #736)"
    assert "does not stop the seat's other files" in said[0]
    n_calls = len(run.argvs)
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S, seat_notes=seat_notes, now_fn=clock)
    assert len([n for n in run.notes if "is set aside" in n]) == 1, "once per file per day, not every pass"
    assert len(run.argvs) == n_calls + 1 and run.enrolled() == ["live.jsonl", "old.jsonl"], "never enrolled twice"
    day["now"] = "2026-10-28T00:00:05Z"
    run.pass_(advance_s=cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S, seat_notes=seat_notes, now_fn=clock)
    assert len([n for n in run.notes if "is set aside" in n]) == 2, "one more line after midnight UTC"


def _append(path: Path, text: str = '{"type":"assistant","more":true}\n') -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
    os.utime(path, (NOW, NOW))


def test_a_live_discovered_file_replaced_on_disk_still_stops_the_seat(tmp_path):
    """Codex P2-1 on #736: setting aside the file the seat is WRITING would drop its current work while it reports ok.
    A file this worker saw grow while its identity matched is live: its replacement is a conflict, as before."""
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    root = tmp_path / "projects"
    live = _touch(root / "p" / "live.jsonl")
    _touch(root / "p" / "other.jsonl", age_h=30)
    seat_notes: dict = {}
    step = cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S
    run.pass_(seat_notes=seat_notes)
    _append(live)
    run.pass_(advance_s=step, seat_notes=seat_notes)        # the growth is seen while the identity still matches
    n_calls = len(run.argvs)
    os.replace(_touch(root / "p" / "live.jsonl.new", text='{"type":"user","rotated":true}\n'), live)
    out = run.pass_(advance_s=step, seat_notes=seat_notes)
    assert out["outcome"] == "conflict" and "kxxx" in run.quarantined, (out, run.status)
    assert run.status["kxxx"]["context_error"] == "file_identity_changed" and len(run.argvs) == n_calls, "no child call"


def test_a_set_aside_replacement_that_starts_growing_stops_the_seat(tmp_path):
    """Codex P2-1 on #736, the other half: a replacement first seen quiet is set aside; once it grows, someone is writing
    there, so it is the seat's file after all and the seat stops instead of dropping those turns for good."""
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    root = tmp_path / "projects"
    _touch(root / "p" / "live.jsonl")
    old = _touch(root / "p" / "old.jsonl", age_h=30)
    seat_notes: dict = {}
    step = cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S
    run.pass_(seat_notes=seat_notes)
    os.replace(_touch(root / "p" / "old.jsonl.new", text='{"type":"user","rewritten":true}\n'), old)
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict"
    assert run.status["kxxx"]["context_set_aside"] == [{"file": "old.jsonl", "reason": "file_identity_changed"}]
    n_calls = len(run.argvs)
    _append(old)
    out = run.pass_(advance_s=step, seat_notes=seat_notes)
    assert out["outcome"] == "conflict" and "kxxx" in run.quarantined and len(run.argvs) == n_calls, (out, run.notes)


def test_a_replacement_holding_another_seats_inode_stops_the_seat_in_a_pass(tmp_path):
    """Codex P2-2 on #736: the set-aside ran before the cross-seat check, so a path that now resolves to an inode another
    seat holds was skipped quietly instead of stopping the seat."""
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    root = tmp_path / "projects"
    _touch(root / "p" / "live.jsonl")
    old = _touch(root / "p" / "old.jsonl", age_h=30)
    run.pass_(seat_notes={})
    n_calls = len(run.argvs)
    os.replace(_touch(root / "p" / "old.jsonl.new", text='{"type":"user","theirs":true}\n'), old)
    st = os.lstat(old)
    run.box[(int(st.st_dev), int(st.st_ino))] = "another-seat"
    out = run.pass_(advance_s=cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S, seat_notes={})
    assert out["outcome"] == "conflict" and run.status["kxxx"]["context_error"] == "duplicate_inode_across_seats"
    assert "kxxx" in run.quarantined and len(run.argvs) == n_calls, "zero uploader calls for the seat"


def test_at_start_a_replacement_holding_another_seats_inode_stops_that_seat_only(tmp_path):
    """Codex P2-2 on #736, at start: two ledgers hold distinct inodes, but seat A's path now resolves to seat B's file
    (a hard link moved over it). A stops with no upload; B uploads."""
    root = tmp_path / "projects"
    xa, yb = _touch(root / "a" / "x.jsonl", age_h=30), _touch(root / "b" / "y.jsonl", age_h=30)
    stores = tmp_path / "stores"
    idents = []
    for name, f in (("seat-a", xa), ("seat-b", yb)):
        (stores / name).mkdir(parents=True)
        ok, why, _ = cw.enroll_file(str(stores / name / "enrollment.json"), seat=name, dialect="claude",
                                    file_path=str(f), allowed_roots=[str(root)])
        assert ok, why
        idents.append(_ident(tmp_path, name, discover=False, allowed=root))
    link = root / "a" / "x.link"
    os.link(yb, link)
    os.replace(link, xa)                                    # seat A's enrolled path is now seat B's inode
    seats_called, statuses = [], {}
    cw.run_context_worker(
        idents, store_root=str(stores), set_status=lambda n, **kw: statuses.setdefault(n, {}).update(kw),
        note=lambda *_a: None, rate_controller=cw.RateController(probe_fn=lambda _u: True),
        runner=lambda argv, _c, _t: (seats_called.append(argv[argv.index("--seat") + 1]) or (
            0, json.dumps({"status": "drained", "batches_committed": 0, "items_committed": 0}), "")),
        sleep_fn=lambda _s: None, max_rounds=1)
    assert statuses["seat-a"]["context_worker"] == "conflict", statuses["seat-a"]
    assert statuses["seat-a"]["context_error"] == "duplicate_inode_across_seats"
    assert seats_called == ["seat-b"], "zero uploader calls for the seat whose path changed; the other seat runs"


def test_a_replacement_that_grows_between_start_and_the_first_pass_stops_the_seat(tmp_path, monkeypatch):
    """Codex r2 on #736: the start-up check threw the replacement's first size away, so one that grew before the first
    seat pass was first seen there, taken for quiet and set aside while the seat reported ok: the live-file loss again.
    What the preload sees now reaches the passes."""
    root = tmp_path / "projects"
    other, old = _touch(root / "p" / "other.jsonl", age_h=30), _touch(root / "p" / "old.jsonl", age_h=30)
    stores = tmp_path / "stores"
    (stores / "kxxx").mkdir(parents=True)
    for f in (other, old):
        ok, why, _ = cw.enroll_file(str(stores / "kxxx" / "enrollment.json"), seat="kxxx", dialect="claude",
                                    file_path=str(f), allowed_roots=[str(root)])
        assert ok, why
    os.replace(_touch(root / "p" / "old.jsonl.new", text='{"type":"user","r":1}\n'), old)   # replaced before the start
    real_preload = cw._preload_box_inodes

    def preload_then_growth(*a, **kw):
        real_preload(*a, **kw)
        _append(old)                                        # the same replacement inode grows after the preload

    monkeypatch.setattr(cw, "_preload_box_inodes", preload_then_growth)
    calls, statuses = [], {}
    cw.run_context_worker(
        [_ident(tmp_path, "kxxx", discover=False, allowed=root)], store_root=str(stores),
        set_status=lambda n, **kw: statuses.setdefault(n, {}).update(kw), note=lambda *_a: None,
        rate_controller=cw.RateController(probe_fn=lambda _u: True),
        runner=lambda argv, _c, _t: (calls.append(list(argv)) or (
            0, json.dumps({"status": "drained", "batches_committed": 0, "items_committed": 0}), "")),
        sleep_fn=lambda _s: None, max_rounds=1)
    assert statuses["kxxx"]["context_worker"] == "conflict", statuses["kxxx"]
    assert statuses["kxxx"]["context_error"] == "file_identity_changed" and calls == [], "zero uploader calls"


def test_a_quiet_replacement_at_start_is_still_set_aside(tmp_path):
    """Control for the test above: the same start with no growth sets the file aside and uploads the other one."""
    root = tmp_path / "projects"
    other, old = _touch(root / "p" / "other.jsonl", age_h=30), _touch(root / "p" / "old.jsonl", age_h=30)
    stores = tmp_path / "stores"
    (stores / "kxxx").mkdir(parents=True)
    for f in (other, old):
        assert cw.enroll_file(str(stores / "kxxx" / "enrollment.json"), seat="kxxx", dialect="claude",
                              file_path=str(f), allowed_roots=[str(root)])[0]
    os.replace(_touch(root / "p" / "old.jsonl.new", text='{"type":"user","r":1}\n'), old)
    calls, statuses = [], {}
    cw.run_context_worker(
        [_ident(tmp_path, "kxxx", discover=False, allowed=root)], store_root=str(stores),
        set_status=lambda n, **kw: statuses.setdefault(n, {}).update(kw), note=lambda *_a: None,
        rate_controller=cw.RateController(probe_fn=lambda _u: True),
        runner=lambda argv, _c, _t: (calls.append(list(argv)) or (
            0, json.dumps({"status": "drained", "batches_committed": 0, "items_committed": 0}), "")),
        sleep_fn=lambda _s: None, max_rounds=1)
    assert statuses["kxxx"]["context_worker"] != "conflict" and len(calls) == 1 and _sources_of(calls[0]) == ["other.jsonl"]
    assert statuses["kxxx"]["context_set_aside"] == [{"file": "old.jsonl", "reason": "file_identity_changed"}]


def _enrolled_pair(tmp_path, *names):
    """A seat with live.jsonl and the named older files enrolled, the path of each older file, and the step to a pass."""
    run = Run(tmp_path, _ident(tmp_path))
    root = tmp_path / "projects"
    _touch(root / "p" / "live.jsonl")
    olds = [_touch(root / "p" / n, age_h=30) for n in names]
    run.pass_(seat_notes={})
    assert run.enrolled() == sorted(["live.jsonl", *names])
    return run, olds, cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S


def _save_whole(path: Path, text: str) -> None:
    """Another file at `path`, as a program that writes a copy and renames it leaves it."""
    os.replace(_touch(path.parent / (path.name + ".new"), text=text), path)


def test_a_replacement_that_shrinks_stops_the_seat(tmp_path):
    """Codex P1 on #736: 100, 10, 50 bytes. Only growth over the FIRST size counted, so a file that was cut and then
    written on stayed out of every upload while the worker said ok. The cut itself is already a write."""
    run, (old,), step = _enrolled_pair(tmp_path, "old.jsonl")
    seat_notes: dict = {}
    _save_whole(old, "x" * 100)
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict"
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict", "unchanged: still quiet"
    n_calls = len(run.argvs)
    with open(old, "r+b") as f:                             # the same file, cut to 10 bytes
        f.truncate(10)
    out = run.pass_(advance_s=step, seat_notes=seat_notes)
    assert out["outcome"] == "conflict" and "kxxx" in run.quarantined and len(run.argvs) == n_calls, (out, run.notes)


def test_a_replacement_saved_whole_again_stops_the_seat(tmp_path):
    """The read of #736 on 16 Dec 2026: a program that saves its file whole leaves a new inode each time, and each one
    was first seen and therefore quiet, for ever. The same size on purpose: only the inode tells them apart."""
    run, (old,), step = _enrolled_pair(tmp_path, "old.jsonl")
    seat_notes: dict = {}
    _save_whole(old, "x" * 100)
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict"
    n_calls = len(run.argvs)
    held = os.open(old, os.O_RDONLY) if os.name != "nt" else None       # POSIX may hand a freed inode out again at once
    try:
        _save_whole(old, "y" * 100)
        out = run.pass_(advance_s=step, seat_notes=seat_notes)
    finally:
        if held is not None:
            os.close(held)
    assert out["outcome"] == "conflict" and "kxxx" in run.quarantined and len(run.argvs) == n_calls, (out, run.notes)


def test_each_sample_of_a_replacement_is_compared_with_the_one_before():
    """(device, inode, size) as a whole, and the LAST sample, not the first: 100, 10, 10 bytes is quiet again."""
    def quiet(*samples):
        activity: dict = {}
        return [cw._replacement_is_quiet(activity, "/r/x.jsonl", s, NOW) for s in samples]

    assert quiet((1, 2, 100), (1, 2, 100)) == [True, True]
    assert quiet((1, 2, 100), (1, 2, 10), (1, 2, 50)) == [True, False, False]
    assert quiet((1, 2, 100), (1, 2, 10), (1, 2, 10)) == [True, False, True]
    assert quiet((1, 2, 100), (3, 2, 100)) == [True, False], "the same inode number on another device is another file"


def test_the_first_look_at_the_original_is_no_growth(tmp_path):
    """Codex P2 on #736: the worker started while a replacement stood there, the original came back, and its size was
    compared with a made-up 0. That counted as growth, so the same static replacement stopped the seat for 6 h."""
    run, (old,), step = _enrolled_pair(tmp_path, "old.jsonl")
    original, other = tmp_path / "original.kept", tmp_path / "other.kept"
    os.replace(old, original)
    _save_whole(old, "x" * 100)
    seat_notes: dict = {}                                   # a fresh start: nothing known of the original
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict"
    os.replace(old, other)
    os.replace(original, old)
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict"
    assert run.status["kxxx"]["context_set_aside"] is None, "the original is back"
    os.replace(old, original)
    os.replace(other, old)
    out = run.pass_(advance_s=step, seat_notes=seat_notes)
    assert out["outcome"] != "conflict" and "kxxx" not in run.quarantined, (out, run.notes)
    assert run.status["kxxx"]["context_set_aside"] == [{"file": "old.jsonl", "reason": "file_identity_changed"}]


def test_the_set_aside_line_claims_nothing_for_a_seat_that_stops(tmp_path):
    """Codex P2 on #736: one quiet replacement, and a second path that now holds another seat's file. The line for the
    first said the seat's other files go on, a moment before the same pass stopped the seat."""
    run, (a_old, b_old), step = _enrolled_pair(tmp_path, "a.jsonl", "b.jsonl")
    _save_whole(a_old, "x" * 100)
    _save_whole(b_old, "y" * 100)
    st = os.lstat(b_old)
    run.box[(int(st.st_dev), int(st.st_ino))] = "another-seat"
    out = run.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] == "conflict" and run.status["kxxx"]["context_error"] == "duplicate_inode_across_seats"
    said = [n for n in run.notes if "is set aside" in n]
    assert len(said) == 1 and "a.jsonl" in said[0], run.notes
    assert "the seat itself has stopped" in said[0] and "duplicate_inode_across_seats" in said[0]
    assert "does not stop the seat's other files" not in said[0]



# ---- #729: the seat marker is looked for up to 8 MiB, line by line, past a full prefix (rebased 18 Dec 2026) --------

def _pad(n: int) -> str:
    return json.dumps({"type": "progress", "pad": "x" * n}) + "\n"


def test_a_marker_behind_another_identitys_past_the_prefix_is_found_and_enrolled(tmp_path):
    """HQB, 10 Dec 2026: memory-bxxxxx's session opened a channel for identity "bxxxxx" first and its bxxxxx-prod channel
    at 1.065 MB, past the 1 MiB prefix, so discovery never enrolled it and the seat uploaded nothing for four days."""
    root = tmp_path / "projects"
    p = _touch(root / "late-but-in.jsonl", text=_chan("bxxxxx") + _pad(1024 * 1024 + 16 * 1024) + _chan("bxxxxx-prod"),
               age_h=1)
    assert cw.seat_marker_in_prefix(str(p), {"bxxxxx-prod"})
    assert not cw.seat_marker_in_prefix(str(p), {"bxxxxx-prod"}, reach=cw.SEAT_MARKER_PREFIX_BYTES), "the old reach"
    kw = dict(known=set(), known_inodes=set(), now_s=NOW)
    assert [Path(x).name for x in cw.discover_candidates(_marker_spec(root), seat_names={"bxxxxx-prod"}, **kw)] == [
        "late-but-in.jsonl"]
    assert cw.discover_candidates(_marker_spec(root), seat_names={"nxxxxx-prod"}, **kw) == [], "not another seat's"
    assert cw.SEAT_MARKER_REACH_BYTES == 8 * 1024 * 1024


def test_a_marker_past_the_reach_is_not_found(tmp_path):
    p = _touch(tmp_path / "far.jsonl", text=_pad(cw.SEAT_MARKER_REACH_BYTES + 10) + _chan("kxxx-prod"))
    assert not cw.seat_marker_in_prefix(str(p), {"kxxx-prod"})
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}, reach=cw.SEAT_MARKER_REACH_BYTES * 2), "control"


def test_the_search_past_the_prefix_stops_at_the_first_match(tmp_path, monkeypatch):
    p = _touch(tmp_path / "s.jsonl", text=_pad(cw.SEAT_MARKER_PREFIX_BYTES) + _chan("kxxx-prod") + _chan("nxxxxx-prod"))
    seen = []
    real = cw._channel_open_identity_iter

    def spy(data):
        seen.append(bytes(data))
        return real(data)
    monkeypatch.setattr(cw, "_channel_open_identity_iter", spy)
    opened = _count_opens(monkeypatch)
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"})
    assert opened == [str(p), str(p)], "both reads open through the regular-file helper (no symlink or FIFO followed)"
    assert any(b"kxxx-prod" in d for d in seen), "control: the matching line was parsed"
    assert not any(b"nxxxxx-prod" in d for d in seen), "the line after the match is never parsed"


def _count_opens(monkeypatch) -> list:
    opened = []
    real = cw.postbox_os.open_regular_read
    monkeypatch.setattr(cw.postbox_os, "open_regular_read", lambda path, *a, **kw: opened.append(path) or real(path, *a, **kw))
    return opened


def test_a_prefix_that_is_not_full_is_not_read_again(tmp_path, monkeypatch):
    """The search past the prefix runs only when the prefix was full: a short file without the marker is opened once,
    by seat_marker_in_prefix and by discovery alike."""
    root = tmp_path / "projects"
    short = _session(root / "short.jsonl", _chan("nxxxxx-prod"), age_h=1)
    opened = _count_opens(monkeypatch)
    assert not cw.seat_marker_in_prefix(str(short), {"kxxx-prod"})
    assert opened == [str(short)]
    opened.clear()
    assert cw.discover_candidates(_marker_spec(root), known=set(), known_inodes=set(), now_s=NOW,
                                  seat_names={"kxxx-prod"}) == []
    assert opened == [str(short)]


@pytest.mark.parametrize("limit", [0, -1], ids=["zero", "negative"])
def test_a_limit_of_zero_or_less_reads_nothing(tmp_path, monkeypatch, limit):
    """Review of #756: read(0) returns b"", the length of a limit of 0, so the whole first line was taken as the line the
    limit cuts and read. Nothing is opened now, by either reader."""
    p = _session(tmp_path / "s.jsonl", _chan("kxxx-prod"))
    opened = _count_opens(monkeypatch)
    assert cw._read_prefix(str(p), limit) == b""
    assert not cw._marker_further_on(str(p), {"kxxx-prod"}, 0, limit)
    assert not cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}, limit=limit, reach=limit)
    assert cw.forked_from_in_prefix(str(p), limit=limit) is None
    assert opened == [], "nothing was opened"
    assert cw.seat_marker_in_prefix(str(p), {"kxxx-prod"}), "control: the default limit reads it"


# ---- #736's restart gap: a live-file stop is written down and holds after a restart (18 Dec 2026) -------------------

def _stopped_live_file(tmp_path, keep_original: bool = False):
    """A seat whose live file (seen growing) was then replaced on disk, so the pass stopped it (#736). Returns the
    identity, the stopped run, the live path, the kept original (or None) and the step to a pass."""
    ident = _ident(tmp_path)
    run = Run(tmp_path, ident)
    root = tmp_path / "projects"
    live = _touch(root / "p" / "live.jsonl")
    _touch(root / "p" / "other.jsonl", age_h=30)
    seat_notes: dict = {}
    step = cw.DISCOVER_INTERVAL_S + cw.DEFAULT_DRAINED_BACKOFF_S
    run.pass_(seat_notes=seat_notes)
    _append(live)
    run.pass_(advance_s=step, seat_notes=seat_notes)        # the growth is seen while the identity still matches
    kept = None
    if keep_original:
        kept = tmp_path / "live.kept"                       # outside the root: never discovered
        os.replace(live, kept)
    _save_whole(live, '{"type":"user","rotated":true}\n')
    out = run.pass_(advance_s=step, seat_notes=seat_notes)
    assert out["outcome"] == "conflict" and run.status["kxxx"]["context_error"] == "file_identity_changed", out
    return ident, run, live, kept, step


def _ledger_of(run) -> str:
    return os.path.join(run.store, "enrollment.json")


def test_a_live_file_stop_survives_a_restart_of_the_worker(tmp_path):
    """The restart gap of #736 (Codex and a fresh Claude reader, 17 Dec 2026): what made the file live was held in
    memory only. After a restart the replacement, standing still, was first seen, taken for quiet and set aside, and
    the seat reported ok without its current work. The stop is now written beside the ledger and holds."""
    ident, run, live, _, step = _stopped_live_file(tmp_path)
    stops = cw.read_replacement_stops(_ledger_of(run))
    assert [os.path.basename(v["path"]) for v in stops.values()] == ["live.jsonl"]
    again = Run(tmp_path, ident)                            # a restart: no quarantine, no activity, the same store
    out = again.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] == "conflict" and again.status["kxxx"]["context_error"] == "file_identity_changed", out
    assert again.argvs == [], "nothing uploaded for the stopped seat"
    assert not again.status["kxxx"].get("context_set_aside"), "the live file is not quietly set aside"


def test_the_start_up_check_keeps_a_live_file_stop_and_without_it_sets_the_file_aside(tmp_path):
    """The same at the worker's start-up check. Control: with the stop file removed, the same start takes the standing
    replacement for quiet and sets it aside, which is the gap itself, so the file is what holds the stop."""
    ident, run, live, _, _ = _stopped_live_file(tmp_path)

    def start():
        calls, statuses = [], {}
        cw.run_context_worker(
            [ident], store_root=str(tmp_path / "ctx_store"),
            set_status=lambda n, **kw: statuses.setdefault(n, {}).update(kw), note=lambda *_a: None,
            rate_controller=cw.RateController(probe_fn=lambda _u: True),
            runner=lambda argv, _c, _t: (calls.append(list(argv)) or (
                0, json.dumps({"status": "drained", "batches_committed": 0, "items_committed": 0}), "")),
            sleep_fn=lambda _s: None, max_rounds=1)
        return calls, statuses["kxxx"]

    calls, st = start()
    assert st["context_worker"] == "conflict" and st["context_error"] == "file_identity_changed", st
    assert calls == [], "zero uploader calls"
    os.remove(os.path.join(run.store, cw.REPLACEMENT_STOPS))
    calls, st = start()
    assert st["context_worker"] != "conflict" and st["context_set_aside"] == [
        {"file": "live.jsonl", "reason": "file_identity_changed"}], st


def test_the_stop_is_lifted_when_the_original_file_is_back(tmp_path):
    """oxxxxxx (969db3): the stop must also be LIFTED after a restart, or the seat stays stopped for good. The enrolled
    file standing at its path again lifts it, and the file is removed."""
    ident, run, live, kept, step = _stopped_live_file(tmp_path, keep_original=True)
    os.replace(kept, live)                                  # the enrolled file stands at its path again
    again = Run(tmp_path, ident)
    out = again.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] != "conflict" and "kxxx" not in again.quarantined, (out, again.notes)
    assert _sources_of(again.argvs[-1]) == ["live.jsonl", "other.jsonl"]
    assert cw.read_replacement_stops(_ledger_of(again)) == {}
    assert not os.path.exists(os.path.join(again.store, cw.REPLACEMENT_STOPS)), "no file left behind"


def test_the_stop_is_lifted_when_the_replacement_is_taken_up_under_a_name_of_its_own(tmp_path):
    """The other proper way out: the new file moves to a name of its own, discovery enrolls it there, and nothing
    stands at the old path any more. The seat uploads again, the new file included."""
    ident, run, live, _, step = _stopped_live_file(tmp_path)
    os.replace(live, live.parent / "live-2.jsonl")
    again = Run(tmp_path, ident)
    out = again.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] != "conflict" and "kxxx" not in again.quarantined, (out, again.notes)
    assert "live-2.jsonl" in again.enrolled(), "discovery takes the new file up under its own name"
    assert cw.read_replacement_stops(_ledger_of(again)) == {}


def test_a_stop_written_against_another_identity_is_dropped(tmp_path):
    """A stop holds only while the ledger still names the identity it was written against. One that names another
    describes nothing that stands; it is dropped and the file is judged as #736 judges it (here: quiet, set aside)."""
    ident, run, live, _, step = _stopped_live_file(tmp_path)
    stops = cw.read_replacement_stops(_ledger_of(run))
    for rec in stops.values():
        rec["enrolled"] = [1, 2]
    cw._write_replacement_stops(_ledger_of(run), stops)
    again = Run(tmp_path, ident)
    out = again.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] != "conflict", (out, again.notes)
    assert again.status["kxxx"]["context_set_aside"] == [{"file": "live.jsonl", "reason": "file_identity_changed"}]
    assert cw.read_replacement_stops(_ledger_of(again)) == {}


@pytest.mark.parametrize("text", ["{", '{"stops": {"x": 1}}', '{"stops": []}', "[]", '{"stops": {"x": {}}}',
                                  '{"stops": {"x": {"path": "p", "enrolled": ["1", 2]}}}',
                                  '{"stops": {"x": {"path": "p", "enrolled": [1, 2, 3]}}}',
                                  '{"stops": {"x": {"path": "p", "enrolled": [true, 2]}}}',
                                  '{"stops": {"x": {"enrolled": [1, 2]}}}'],
                         ids=["truncated", "record-not-a-dict", "stops-a-list", "top-level-list", "empty-record",
                              "enrolled-text", "enrolled-three", "enrolled-bool", "no-path"])
def test_a_stops_file_that_cannot_be_read_stops_the_seat(tmp_path, text):
    """A stop nobody can read must not turn into no stop: the seat stops, named as a ledger fault. A record without
    the identity it was written against counts as unreadable too (Codex on #764): read as "the ledger moved on", it
    was dropped and the restart gap was open again."""
    run, _, step = _enrolled_pair(tmp_path, "old.jsonl")
    Path(run.store, cw.REPLACEMENT_STOPS).write_text(text, encoding="utf-8")
    n_calls = len(run.argvs)
    out = run.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] == "conflict" and run.status["kxxx"]["context_error"] == "corrupt_enrollment_ledger", out
    assert len(run.argvs) == n_calls


def test_a_quiet_replacement_writes_no_stop(tmp_path):
    """Control: a replacement that was never live is set aside as before, and nothing is written down for it."""
    run, (old,), step = _enrolled_pair(tmp_path, "old.jsonl")
    _save_whole(old, "x" * 100)
    out = run.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] != "conflict"
    assert run.status["kxxx"]["context_set_aside"] == [{"file": "old.jsonl", "reason": "file_identity_changed"}]
    assert not os.path.exists(os.path.join(run.store, cw.REPLACEMENT_STOPS))


def test_an_incomplete_stop_record_keeps_the_seat_stopped_after_a_restart(tmp_path):
    """Codex on #764, its reproduction: the stop record of the live file emptied to {}. It was read as obsolete, the
    replacement set aside and the stops file removed, so the restarted seat said ok. It stops now."""
    ident, run, live, _, step = _stopped_live_file(tmp_path)
    stops_file = Path(run.store, cw.REPLACEMENT_STOPS)
    data = json.loads(stops_file.read_text(encoding="utf-8"))
    for key in data["stops"]:
        data["stops"][key] = {}
    stops_file.write_text(json.dumps(data), encoding="utf-8")
    again = Run(tmp_path, ident)
    out = again.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] == "conflict" and again.status["kxxx"]["context_error"] == "corrupt_enrollment_ledger", out
    assert stops_file.exists(), "the stops file is kept for a person to read"


def test_a_stop_that_cannot_be_written_stops_the_seat_all_the_same(tmp_path):
    """Codex on #764 at 48371176: when the stop could not be written (a full disk, an unwritable temporary path) the
    OSError left the pass before the conflict was handled. The worker took it for a crash and tried again without
    stopping the seat, and the next pass, which had the new sample in memory by then, took the replacement for quiet
    and set it aside with no stop on record. A stop that cannot be written is a ledger fault: the seat stops."""
    run, (old,), step = _enrolled_pair(tmp_path, "old.jsonl")
    seat_notes: dict = {}
    _save_whole(old, "x" * 100)
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] != "conflict", "first seen and quiet: set aside"
    os.mkdir(os.path.join(run.store, cw.REPLACEMENT_STOPS + ".tmp"))      # the temporary name is taken by a folder
    _save_whole(old, "y" * 100)                                           # saved whole again: someone writes there
    n_calls = len(run.argvs)
    out = run.pass_(advance_s=step, seat_notes=seat_notes)
    assert out["outcome"] == "conflict" and run.status["kxxx"]["context_error"] == "corrupt_enrollment_ledger", (out, run.notes)
    assert "kxxx" in run.quarantined and len(run.argvs) == n_calls, "the seat is stopped and nothing was uploaded"
    assert any("replacement stops unwritable" in n for n in run.notes), run.notes
    assert run.pass_(advance_s=step, seat_notes=seat_notes)["outcome"] == "quarantined", "and it stays stopped"
    assert len(run.argvs) == n_calls
    assert not os.path.exists(os.path.join(run.store, cw.REPLACEMENT_STOPS)), "CONTROL: no stop reached the disk"


def test_a_lifted_stop_that_cannot_be_removed_is_tried_again_and_nothing_is_uploaded_meanwhile(tmp_path, monkeypatch):
    """The other half of the stop file's faults, left as it was on purpose: when a stop is LIFTED and its file cannot
    be removed, the error leaves the pass, nothing is uploaded, the stop stays on disk, and the next pass reads it and
    lifts it again. That is safe (unlike a stop that cannot be written) and it mends itself when the fault passes; as
    a ledger fault it would keep the seat stopped until the worker restarts."""
    ident, run, live, kept, step = _stopped_live_file(tmp_path, keep_original=True)
    os.replace(kept, live)                                  # the enrolled file stands at its path again
    again = Run(tmp_path, ident)
    stops_file = os.path.join(again.store, cw.REPLACEMENT_STOPS)
    real_remove = os.remove

    def refuse(path, *a, **kw):
        if os.path.normcase(os.fspath(path)) == os.path.normcase(stops_file):
            raise PermissionError(13, "in use", str(path))
        return real_remove(path, *a, **kw)

    monkeypatch.setattr(cw.os, "remove", refuse)
    with pytest.raises(PermissionError):
        again.pass_(advance_s=step, seat_notes={})
    assert again.argvs == [] and os.path.exists(stops_file), "nothing uploaded, the stop still on disk"
    monkeypatch.setattr(cw.os, "remove", real_remove)
    out = again.pass_(advance_s=step, seat_notes={})
    assert out["outcome"] != "conflict" and "kxxx" not in again.quarantined, (out, again.notes)
    assert _sources_of(again.argvs[-1]) == ["live.jsonl", "other.jsonl"] and not os.path.exists(stops_file)
