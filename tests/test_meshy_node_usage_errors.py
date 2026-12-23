"""A wrong option is answered by the route it was typed on: what is wrong, the nearest right name, what the route takes, and a
line that works (lesson-20261214-01). No database, no server.

Run:  .venv/Scripts/python.exe -m pytest tests/test_meshy_node_usage_errors.py -q -p no:cacheprovider
"""
from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.meshy_node import cli, usage_errors  # noqa: E402

COMMON = ["--base-url", "http://127.0.0.1:1", "--state-file", "state.json"]


def _refused(capsys, *argv) -> str:
    with pytest.raises(SystemExit) as exc:
        cli.main([argv[0], *COMMON, *argv[1:]])
    out = capsys.readouterr()
    assert exc.value.code == 2 and out.out == "", "argparse's exit status, and nothing on stdout"
    return out.err


@pytest.mark.parametrize("argv,wrong,right", [
    (["search", "--q", "x", "--limit", "5"], "--limit", "--k"),
    (["transcript-search", "--query", "x"], "--query", "--q"),
    (["thread", "--thread", "t-1"], "--thread", "--id"),
    (["board-queue", "show", "--label", "kxxx"], "--label", "--seat"),
    (["transcript-search", "--q", "x", "--sinse", "2026-12-01"], "--sinse", "--since"),
], ids=["limit", "query", "thread", "label", "spelling"])
def test_the_right_name_is_offered_for_a_wrong_one(capsys, argv, wrong, right):
    """All but the last are calls the fleet really typed (Monday's tally; kxxx, 16 Dec 2026)."""
    err = _refused(capsys, *argv)
    assert ("meshy_node %s: error: " % argv[0]) in err, "the route answers, not the whole client"
    assert "instead of %s: %s" % (wrong, right) in err, err
    assert right in err.split("this route takes:")[1].split("\n")[0], err
    assert len(err) < 2500 and err.count("\n") <= 5, "short enough to be read"


def test_an_option_the_route_does_not_know_is_named_and_the_values_are_not_repeated(capsys):
    err = _refused(capsys, "thread", "--id", "t-1", "--json", "--token", "zq-secret-value", "stray-secret", "--pin=zq-also")
    assert "unrecognized arguments: --json, --token, --pin" in err
    assert "secret" not in err and "zq-" not in err
    err = _refused(capsys, "thread", "--id", "t-1", "stray-secret")
    assert "1 value with no option" in err and "secret" not in err


def test_a_missing_option_alone_suggests_nothing(capsys):
    err = _refused(capsys, "search")
    assert "the following arguments are required: --q" in err and "instead of" not in err
    err = _refused(capsys, "grant", "--namespace", "n", "--grantee", "g")
    assert "example: " in err and "--permission read" in err, "one of a required either-or pair is in the example"


def test_a_wrong_route_names_the_nearest(capsys):
    err = _refused(capsys, "serach", "--q", "x")
    assert "'serach' is no route" in err and "search" in err.split("nearest: ")[1]


def test_the_words_the_mail_plugin_knows_an_older_client_by_stay(capsys):
    """tools/postbox/mod/meshy-mod/hooks/meshy.js tests stderr for them to fall back on a client without a route or option."""
    import re
    hook = (Path(__file__).resolve().parent.parent / "tools/postbox/mod/meshy-mod/hooks/meshy.js").read_text(encoding="utf-8")
    assert "invalid choice|unrecognized arguments" in hook, "control: the hook still looks for them"
    known = re.compile("invalid choice|unrecognized arguments")
    assert known.search(_refused(capsys, "no-such-route")) and known.search(_refused(capsys, "brief", "--no-such-option"))


def test_a_nested_route_answers_for_itself(capsys):
    with pytest.raises(SystemExit):
        cli.main(["card", "search", *COMMON, "--query", "x", "--q", "y"])
    err = capsys.readouterr().err
    assert "meshy_node card search: error: " in err and "instead of --query: --q" in err


def _routes(parser, prefix=()):
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for name, sub in a.choices.items():
                yield from _routes(sub, (*prefix, name))
            return
    yield prefix, parser


def test_every_routes_example_holds_each_required_option_and_parses():
    """The example is built from the parser, so it must itself be accepted, with a value put in for each <placeholder>."""
    top = cli.build_parser()
    seen = 0
    for path, parser in _routes(top):
        line = usage_errors.example(parser)
        assert line.startswith("python -m tools.meshy_node " + " ".join(path)), line
        words = ["1" if w.startswith("<") else w for w in shlex.split(line)[3:]]
        missing = [usage_errors._name(a) for a in parser._actions if a.option_strings and a.required
                   and usage_errors._name(a) not in words]
        assert missing == [], (path, missing)
        try:
            top.parse_args(words)
        except SystemExit as exc:                 # a typed value (a time, a uuid) may refuse "1"; a missing option may not
            pytest.fail("%s: the example does not parse (%s): %s" % (" ".join(path), exc, line))
        seen += 1
    assert seen > 40, "control: the walk found the routes"


def test_no_suggestion_names_an_option_the_route_lacks():
    for path, parser in _routes(cli.build_parser()):
        known = [usage_errors._name(a) for a in usage_errors._options(parser)]
        for asked in sorted(set().union(*usage_errors._SAME)) + ["--zzz", "--thred", "--boddy"]:
            assert set(usage_errors.nearest(asked, known)) <= set(known), (path, asked)


def test_a_right_call_still_parses(capsys):
    args = cli.build_parser().parse_args(["search", *COMMON, "--q", "x", "--k", "3"])
    assert (args.cmd, args.q, args.k) == ("search", "x", 3)
