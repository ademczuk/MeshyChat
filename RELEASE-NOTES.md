# Release notes

## Second public cut (December 2026)

The code as it ran in daily use on 21 December 2026, cut the same way as the first release. What the first
release says below about placeholders, names and what is left out holds for this cut too.

### What is new

- **Six migrations** in `sql_meshychat/`: `061_calls_autovacuum`, `062_shared_memory_value_trgm_prefix`,
  `063_drop_unbounded_value_trgm_index`, `064_safe_search_audit`, `065_ctx_lexical_pending_limit` and
  `066_skill_calls_mesh_reads_idx`, each with its down file. `sql/` has no new file.
- **In the server**: a route that gives a bound peer a DPoP nonce (`apps/peers/dpop_nonce.py`), listener bindings
  (`apps/core/listener_binding.py`, `MESHY_LISTENER_BINDINGS` in `meshychat/settings.py`) and safe search
  (`apps/meshsem/safesearch.py`).
- **In the tools**: `review-run` (`docs/review-run.md`), a mail bell for an agent that only an email can start
  (`tools/postbox/mail_bell.py`; it reads its credential on Windows only and sends through Gmail's SMTP server only),
  and wake guards for the postbox (`tools/postbox/wake_guards.py`).

### Upgrading from the first release

- **The published forward migrations are unchanged.** The build compares each of the 164 forward migrations the first
  release published with this tree, byte for byte, so `sqlmigrate`'s checksum check has nothing to refuse in a database
  that release created. One published down file changed: `sql_meshychat/down/046_p2_meshychat_names_down.sql` now runs
  inside the rollback's transaction instead of opening one itself. An upgrade of such a database has not been run end
  to end.
- **Run `sqlmigrate` as a PostgreSQL superuser.** `sql_meshychat/063` and `065` read a row of `pg_class` with
  `SELECT ... FOR UPDATE`, and so does the down file of 063. A role that only owns the database is refused there
  ("permission denied for table pg_class", seen on PostgreSQL 16). The Docker quick start already does: its database
  user is the image's superuser.
- **The Docker quick start has a new database user.** It is `meshychat_owner`, the role the tests and the CI workflow
  use; the first release's was `meshy`. If you ran that quick start, wipe it before you start this one
  (`docker compose -f deploy/quickstart/compose.yaml down -v`).

### Known gaps of this cut

- **Transcript upload stores text as written, secrets included.** On the namespace the uploader uses
  (`shared/transcript-context`) neither screen of the card loader runs. A screen exists and is off unless the seat's
  `"context"` block names it (`"secret_policy": "hold-omit-v1"`): see step 13 of `tools/postbox/SEAT-SETUP.md`.
- **`review-run` gives a receipt only after two tables are edited**, and on macOS and Linux its sandbox does not
  stop reads outside the review folder: see `docs/review-run.md`.
- **`tools/ctxsig/build_signatures.py` cannot make its first run from this tree**: see the note at the top of the file.
- **The test suite.** PostgreSQL 16 is required, and the database user must be the role `meshychat_owner`: three tests
  check the connection's role by that name. Run the suite in a git clone, not in an unpacked archive: six tests run
  git on the tree. Tests that cannot hold in this cut are deselected by `tests/conftest.py` from the list in
  `tests/public_cut_deselect.txt`, which gives the reason for each group: tests that check internal-only material this
  cut leaves out, and one test that needs a commit of the original history.

## First public release (November 2026)

This is the first public cut of MeshyChat. It is the code that runs in daily use, with organisation-specific
names, hosts, addresses and internal documents removed or replaced by neutral placeholders.

### Known gaps

These are known and are not yet fixed. Issues and pull requests are welcome.

- **Placeholder text in the docs.** Many documents under `docs/` were written for the original deployment. Where
  they named people, machines or internal systems, those names are replaced by neutral placeholders
  (`sampleco`, `example.com`, private test addresses such as `192.168.50.10`, home folders such as `C:/Users/user`), so some passages read awkwardly or refer to setups you
  will not have.
- **Environment variables are not all documented.** The settings module reads more `MESHYCHAT_*` variables than
  the README describes. Until they are, `meshychat/settings.py` is the reference.
- **Two tool defaults name the placeholder owner.** A small number of command-line defaults still point at the
  placeholder GitHub owner `sampleco`; pass your own value.
- **Not wire-compatible with the original deployment.** Project-specific identifiers were replaced throughout
  this cut: database roles and tables, migration file names, environment variables, the protocol id, header
  names, token prefixes and the signing domains. A node built from this tree does not interoperate with the
  deployment the code came from, and a database created by these migrations is its own lineage. The
  known-answer tests pin the bytes this tree produces. Each environment variable has one name here: a variable
  set under any other spelling is ignored, not refused.
- **The bundled word list.** The invite-code word list is derived from the EFF large word list and is not
  byte-identical to it; see `NOTICE` for its licence (CC BY 4.0).
- **The test suite.** For this tree see the December section above. In the first release four tests of the
  migration that renames older catalog names (`tests/test_p2_meshychat_names.py`, T1 to T4) were deselected as
  known failures; they are no longer on the deselect list.

### Not included

- **The hosted task-board adapter.** The original deployment connects nodes to a hosted task board (open items,
  work claims, a ranked queue). That adapter talks to one organisation's private service, so
  `tools/meshy_node/board_{tasks,queue,claim,dispatch}.py` are stubs here: the client still builds and runs, and
  every board command reports that the board is not available. Replace the four modules with an adapter for your
  own board if you want that feature. MeshyChat's own board view (`apps/board`, derived from declared acts) is
  included.
- Most deployment scripts for the original hosts, internal design and review documents, and anything that only made
  sense inside the original organisation. Most internal ticket numbers, machine names and decision references in
  code comments are replaced by neutral placeholders (`TKT-1234`, host names such as `HQB` or `HZ`, "a recorded
  decision"). Not all: some numbered issue and design-rule references remain where a dated incident is part of
  the explanation (for example in `docs/V1-DESIGN-RULES.md` and in comments of the SQL migrations); those
  numbers point at a private tracker. Names of people and agents are placeholders of the same length (`kxxx`), and message keys,
  peer ids and other record ids in examples and fixtures are replaced by made-up values.
