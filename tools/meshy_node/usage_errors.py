"""What a wrong option answers: what is wrong, the nearest right one, what the route takes, and a line that works.

Why (lesson-20261214-01, owner kxxx): wrong options were the fleet's most repeated mistake, at least 23 sessions of 11 seats in
two weeks. argparse answered an unknown option with the usage of the WHOLE client, fifty route names and not one option of the
route asked for, so the next try was a guess too. Everything here is read from the parser itself, so it cannot go out of date.

The text goes to stderr and the exit status stays 2, as argparse's. A stray VALUE is never repeated, only its option's name: what
was typed in the wrong place can be a message or a secret.
"""
from __future__ import annotations

import argparse
import difflib
import shlex
import sys

#: Words used for the same thing on different routes. Only a name the route really has is ever suggested.
_SAME = ({"--limit", "--k", "--max", "--count", "--rows", "--top"},
         {"--q", "--query", "--text", "--words"},
         {"--id", "--thread", "--thread-id", "--key", "--keys"},
         {"--seat", "--label", "--from", "--author", "--node"},
         {"--ns", "--namespace"},
         {"--since", "--after", "--from-time"},
         {"--body", "--body-file", "--message", "--text"},
         {"--in-reply-to", "--reply-to"})
#: On every route; named in the example, never in the list of what a route takes.
_COMMON = ("--base-url", "--state-file", "--help")
OPTIONS_SHOWN_MAX = 40


def _options(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    return [a for a in parser._actions if a.option_strings and a.help is not argparse.SUPPRESS]


def _name(action: argparse.Action) -> str:
    return next((s for s in action.option_strings if s.startswith("--")), action.option_strings[0])


def _shown(action: argparse.Action) -> str:
    if action.nargs == 0:
        return _name(action)
    if action.choices:
        return "%s %s" % (_name(action), "|".join(str(c) for c in action.choices))
    return "%s %s" % (_name(action), action.metavar if isinstance(action.metavar, str) else action.dest.upper())


def nearest(option: str, known: list[str]) -> list[str]:
    """The route's own names for what was asked: the same thing under another word first, then the closest spelling."""
    out = [k for group in _SAME if option in group for k in known if k in group and k != option]
    out += [k for k in difflib.get_close_matches(option, known, n=2, cutoff=0.72) if k not in out]
    return out[:2]


def example(parser: argparse.ArgumentParser) -> str:
    """One line with every required option of the route, each with a value of its kind."""
    words = [parser.prog]
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            words.append("<%s>" % "|".join(list(a.choices)[:3]))
        elif not a.option_strings and a.nargs not in ("?", "*"):
            words.append(str(next(iter(a.choices))) if a.choices else "<%s>" % a.dest)
        elif a.option_strings and a.required:
            words.append(_name(a))
            if a.nargs != 0:
                words.append(str(next(iter(a.choices))) if a.choices else "<%s>" % a.dest.replace("_", "-"))
    for group in parser._mutually_exclusive_groups:
        if group.required and group._group_actions:
            a = next((x for x in group._group_actions if x.option_strings), None)
            if a is not None:
                words += [_name(a)] if a.nargs == 0 else [_name(a), str(next(iter(a.choices))) if a.choices else "<%s>" % a.dest.replace("_", "-")]
    return " ".join([words[0], *(w if w.startswith("<") else shlex.quote(w) for w in words[1:])])


def _not_taken(parser: argparse.ArgumentParser, typed) -> list[str]:
    """The option names among `typed` that the route has neither in full nor as the start of one (argparse takes those)."""
    have = list(parser._option_string_actions)
    names = dict.fromkeys(t.split("=", 1)[0] for t in typed if t.startswith("--") and t != "--")
    return [n for n in names if not any(h.startswith(n) for h in have)]


def text(parser: argparse.ArgumentParser, message: str, unknown: list[str] = (), typed: list[str] = ()) -> str:
    """The whole answer. `unknown`: the tokens the parser did not take; only the names of options among them are repeated."""
    names = list(dict.fromkeys(t.split("=", 1)[0] for t in unknown if t.startswith("--")))
    stray = sum(1 for t in unknown if not t.startswith("--"))
    if unknown:
        message = "unrecognized arguments: " + (", ".join(names) if names else "%d value%s with no option" % (stray, "s" * (stray > 1)))
    lines = ["%s: error: %s" % (parser.prog, message)]
    known = [_name(a) for a in _options(parser)]
    for n in names or _not_taken(parser, typed):      # a missing option is often one typed under another name
        near = nearest(n, known)
        if near:
            lines.append("  instead of %s: %s" % (n, " or ".join(near)))
    takes = [_shown(a) for a in _options(parser) if _name(a) not in _COMMON]
    if takes:
        more = len(takes) - OPTIONS_SHOWN_MAX
        lines.append("  this route takes: " + ", ".join(takes[:OPTIONS_SHOWN_MAX]) + (", and %d more (--help)" % more if more > 0 else ""))
    elif not any(isinstance(a, argparse._SubParsersAction) for a in parser._actions):
        lines.append("  this route takes no option of its own")
    lines.append("  example: " + example(parser))
    return "\n".join(lines) + "\n"


class Parser(argparse.ArgumentParser):
    """An ArgumentParser, and through add_subparsers every route below it, that answers with `text`."""

    def error(self, message: str):
        sub = next((a for a in self._actions if isinstance(a, argparse._SubParsersAction)), None)
        if sub is not None and "invalid choice: " in message:
            wrong = message.split("invalid choice: ", 1)[1].split(" (choose", 1)[0].strip("'\"")
            near = difflib.get_close_matches(wrong, list(sub.choices), n=3, cutoff=0.5)
            # meshy-mod's hooks (meshy.js) know an older client by "invalid choice" or "unrecognized arguments": both stay.
            self.exit(2, "%s: error: invalid choice: %r is no route%s\n  --help lists the routes\n" % (
                self.prog, wrong[:60], "; nearest: " + ", ".join(near) if near else ""))
        self.exit(2, text(self, message, typed=getattr(self, "_typed", ())))

    def parse_known_args(self, args=None, namespace=None):
        self._typed = [str(a) for a in (sys.argv[1:] if args is None else args)]
        return super().parse_known_args(args, namespace)

    def parse_args(self, args=None, namespace=None):
        """argparse reports a route's unknown option from the TOP parser, which knows none of the route's options. Here the
        route itself answers."""
        got, unknown = self.parse_known_args(args, namespace)
        if unknown:
            parser = self
            while (sub := next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)) is not None:
                chosen = getattr(got, sub.dest, None)
                if chosen not in sub.choices:
                    break
                parser = sub.choices[chosen]
            parser.exit(2, text(parser, "", unknown))
        return got
