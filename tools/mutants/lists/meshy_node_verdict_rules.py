"""Mutants of the independence and evidence rules in tools/meshy_node/verdicts.py and `gate-check`.

Run: python tools/mutants/run.py --list meshy_node_verdict_rules
"""

V = "tools/meshy_node/verdicts.py"
T = ["tests/test_meshy_node_verdicts.py"]

MUTANTS = [
    ("vr:I1 a same-family rejection is dropped again", V, "            if not not_independent:\n                continue\n",
     "            continue\n", T),
    ("vr:I2 a same-family GO counts", V, 'status = "NOT_INDEPENDENT_GO" if not_independent else "VERIFIED_GO"',
     'status = "VERIFIED_GO"', T),
    ("vr:I3 a same-family GO answers for no required seat", V,
     '        seat_latest[s.casefold()]["status"] in ("VERIFIED_GO", "NOT_INDEPENDENT_GO") for s in req_seats\n',
     '        seat_latest[s.casefold()]["status"] == "VERIFIED_GO" for s in req_seats\n', T),
    ("vr:I4 a same-family GO spoils the quorum of others", V,
     '        info["status"] in ("VERIFIED_GO", "NOT_INDEPENDENT_GO", "STALE_GO", "STALE_FIX_FIRST")\n',
     '        info["status"] in ("VERIFIED_GO", "STALE_GO", "STALE_FIX_FIRST")\n', T),
    ("vr:I5 prose does not take a same-family GO back", V,
     'and seat_latest[folded]["status"] in ("VERIFIED_GO", "NOT_INDEPENDENT_GO")\n',
     'and seat_latest[folded]["status"] == "VERIFIED_GO"\n', T),
    ("vr:E1 nothing read is not said", V, '    if not fields.get("READ") and not says(_READ_LINE_RE):\n',
     "    if False:\n", T),
    ("vr:E2 nothing unread is not said", V,
     '    if not (fields.get("NOT_READ") or fields.get("NOT READ")) and not says(_NOT_READ_LINE_RE):\n', "    if False:\n", T),
    ("vr:E5 quoted lines count as the reviewer's own", V, "    own = [line for line in _unquoted_unfenced_lines(body) if line.strip()]\n",
     '    own = [line.lstrip("> ") for line in body.splitlines()]\n', T),
    ("vr:E7 an empty heading is enough", V, '            if m and (line[m.end():].strip(" \\t:*_") or ', "            if m and (True or ", T),
    ("vr:E8 an unfilled form is enough", V,
     "                    and not any(p.match(below) for p in (_READ_LINE_RE, _NOT_READ_LINE_RE, _ACCEPTED_LINE_RE)))):\n",
     "                    )):\n", T),
    ("vr:I8 a signed GO with a wrong header is skipped", V,
     "not_independent and decision in POSITIVE_DECISIONS and not (sig_ok and signer_ok):",
     "not_independent and decision in POSITIVE_DECISIONS and (problems or not (sig_ok and signer_ok)):", T),
    ("vr:E6 the field may not be written with a space", V, ' or fields.get("NOT READ"))', ")", T),
    ("vr:I6 a wrong family field hides a rejection", V,
     "            if decision in POSITIVE_DECISIONS:            # a wrong family", "            if True:            # a wrong family", T),
    ("vr:I7 an unsigned same-family GO spoils the quorum", V,
     "        if not_independent and decision in POSITIVE_DECISIONS and not (sig_ok and signer_ok):\n",
     "        if False:\n", T),
    ("vr:E3 an open P2 is not said", V, "and p2 > 0 and not (\n", "and p2 > 9 and not (\n", T),
    ("vr:E4 a rejection is asked too", V, '    if parsed.get("decision") not in POSITIVE_DECISIONS:\n        return []\n',
     "", T),
]
