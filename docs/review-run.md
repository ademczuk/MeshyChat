# An AI review of one commit, by one command

`review-receipt` says whether a clean AI review of a pull request's head exists. `review-run` makes one when GitHub's
Codex cannot: when its quota is out, when it does not answer, or when you want an opinion before you ask others.

## Run it

Your own pull request, before you ask anybody else (about 2 minutes, a fresh Claude that knows nothing of your work):

    python -m tools.meshy_node review-run --repo OWNER/REPO --pr 123 --reader claude --advisory --reviewer fresh-claude --checkout . --out NEW_FOLDER

Somebody else's, for a receipt (about 4 minutes, Codex):

    python -m tools.meshy_node review-run --repo OWNER/REPO --pr 123 --reviewer YOUR-CODEX-HELPER --checkout . --out NEW_FOLDER

**A receipt needs two tables of your own.** `tools/meshy_node/review_receipt.py` holds the roster of the deployment
this code came from, under placeholder names: `HELPERS` (each Codex helper's label, the session that runs it and that
session's peer id) and `BRANCH_SEATS` (the first path part of a pull request's head branch, and the session that
wrote it). Until you put your own helper and your own sessions there, the second command is refused: a helper that
is not in `HELPERS` is not a reviewer, and the author of a pull request is known only from a branch prefix in
`BRANCH_SEATS` or from an "author seat:" line in its text that names an entry of these tables. The first command
needs neither table: with `--advisory` neither check is made.

**On macOS and Linux, read "Limits" below before you review somebody else's pull request.** There the Codex sandbox
stops writes outside the review folder, not reads. Text planted in a diff could have the reader copy a local file (a
sign-in, a key) into its report, and nothing in the tool refuses or warns when it runs.

It prints the report. Exit 0: CLEAN. 1: findings, or BLOCKED. 2: refused, or no review that counts.

- `--reviewer` is the Codex helper of your computer (`review_receipt.HELPERS`). Its own author's pull request needs `--advisory`: an opinion, never a receipt.
- `--reader claude` is always advisory, because `review-receipt` knows Codex helpers only.
- `--out` is a new folder outside the checkout. On Windows it must be one the Codex sandbox users may be given.
- `--codex PATH` names the Codex program itself. On Windows a script in front of it (`.cmd`, `.bat`, `.ps1`) is refused, because it can add switches of its own: on 20 Dec 2026 one that was first on PATH lifted the sandbox. Behind npm's own shim the program is found without the option.

## What it does

1. Codex only: reads the live quota. At 90 % or more, or when it cannot be read, nothing starts. So no review starts on credits; one that crosses 100 % while it runs can still use some.
2. Exports the head commit's files, the whole diff of the pull request and the messages of its commits into a new folder: no .git, no keys, nothing from your working tree. Links are written as text.
3. Starts one turn that can only read: no writing, no web, no plugins, hooks or MCP servers. Codex runs in its read-only sandbox. Claude has the tools Read, Glob and Grep, and is refused outside the folder (tried with a canary file, 17 Dec 2026).
4. Refuses an answer that contradicts itself: CLEAN beside a P1 or P2, findings without a file and line that exist in the commit, or a review that does not say what it read.
5. Writes `report.md` and `result.json`, removes the exported code, and reads the pull request's head again. If it moved, there is no receipt.

## What you do

Read the report and check every finding in the code: a reviewer states a guess as firmly as a fact. Then, if you got a receipt line:

1. send a message from the session that runs the helper, with the receipt as its FIRST line and the report below it (the report begins with REVIEW and the reader's own words in it are quoted with `> `, so a gate reads no line of it as your verdict; a report that still holds such a line is not written);
2. post the same line as a comment on the pull request;
3. whoever merges runs `review-receipt --message-key ... --report ...`.

The command itself posts nothing and merges nothing.

## What the test showed (16 and 17 Dec 2026)

18 old versions of this repository: 13 with 19 known, later fixed faults, 5 without a known one. The rules were written before the first run. Scored without names by two Claude readers and Codex.

| | Codex, brief by hand | Codex, `review-run` | fresh Claude, `review-run` |
|---|---|---|---|
| Known faults found, of 19 (second round) | 12 (15) | 14 (15) | 12 |
| Further faults that all three judges call real | 10 | 12 | 32 |
| of these P1 or P2 | 8 | 11 | 22 |
| Answers a program could check | 18 of 18 | 18 of 18 | 18 of 18 |
| Minutes per review, middle value (second round) | 3.7 (3.6) | 2.8 (3.6) | 1.9 |

- The fixed form does not find more faults than the brief by hand: a difference of 1 or 2 was called "no difference" beforehand. It needs 28 to 45 % less input, checks itself and can be repeated by anybody.
- A second, fresh reader is what helps. Codex and a fresh Claude together found 16 of the 19. So did Codex twice.
- Limits: 15 of the 19 were first found by Codex, which favours Codex. Judges favour their own family a little. The brief by hand was not tried with Claude. 18 cases are few. After the test one line of the instructions changed: the reader now gets the messages of all commits, not only the last.

## Limits

- The reviewer cannot run tests. It says so under NOT READ.
- On macOS and Linux the sandbox stops writing, not reading outside the folder. There only the instructions keep the reader inside it, so planted text in a diff could have it read a local file into its report. A script in front of `codex` is not recognised there either.
- Parts come from chaseai-yt/council (MIT): see `tools/meshy_node/THIRD-PARTY-NOTICES.md`.
