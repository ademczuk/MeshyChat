"""Mutants of the review reminder in tools/meshy_node/resume_brief.py.

Run: python tools/mutants/run.py --list resume_brief_review_note
"""

RB = "tools/meshy_node/resume_brief.py"
T = ["tests/test_resume_brief.py"]

MUTANTS = [
    ("rbn:N1 open findings read as clean", RB, '    if said["state"] == "clean":\n', '    if said["state"] in ("clean", "findings"):\n', T),
    ("rbn:N2 anybody's comment counts as the connector's", RB,
     '            rows.append({"user": {"login": login + "[bot]" if bot else login}',
     '            rows.append({"user": {"login": "chatgpt-codex-connector[bot]"}', T),
    ("rbn:N3 the connector is not known without [bot]", RB,
     '            rows.append({"user": {"login": login + "[bot]" if bot else login}',
     '            rows.append({"user": {"login": login}', T),
    ("rbn:N4 a receipt for an older head counts", RB, '.get("head") == head\n', '.get("head")\n', T),
    ("rbn:N5 a receipt hides open findings", RB, '    if said["state"] in ("findings", "ambiguous"):\n', "    if False:\n", T),
    ("rbn:N7 a PR of a thread is called unreviewed", RB, 'f"; AI review on GitHub: {reviews[n]}" if n in reviews else ""',
     'f"; AI review on GitHub: {reviews.get(n, \'MISSING\')}"', T),
    ("rbn:N8 anybody can post a receipt", RB, ' for r in rows if r["user"]["login"] in review_receipt.DEFAULT_POSTERS):\n',
     " for r in rows):\n", T),
    ("rbn:N9 a failed review of an older head counts", RB, ' and review_receipt.is_sha(sha) and status == "completed":\n',
     " and review_receipt.is_sha(sha):\n", T),
    ("rbn:N10 a cut list reads as missing", RB, '    if cut:\n        return f"not found', '    if False:\n        return f"not found', T),
    ("rbn:N11 a cut list reads as clean", RB, ' see the PR" if cut else "clean"\n', ' see the PR" if False else "clean"\n', T),
    ("rbn:N6 comments are not asked for", RB, '"number,headRefName,headRefOid,comments"])', '"number,headRefName,headRefOid"])', T),
]
