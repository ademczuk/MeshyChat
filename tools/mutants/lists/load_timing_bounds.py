"""Controls for the three timing tests re-based on 19 Nov after loaded HQB gates failed them outside their PRs' files.

- tests/test_livez.py::test_livez_needs_no_credential_and_ignores_a_bad_one now stubs the database probe (its real
  probe overran the 2 s deadline on PR 667's gate and gave 503). L1 makes the route read the credential: the stubbed
  test must still fail on it.
- tests/test_call_bridge.py::test_a_beat_and_an_insert_stuck_on_a_locked_peer_row_give_up_within_their_bound now holds
  the row 9 s, not 7 (the 5 s insert bound used all 1.6 s of margin on PR 667's gate). B1 takes the bound away (an
  insert that waits a minute): the longer hold must still find the connect waiting.

- tests/test_mesh_wait_nudge.py's stalled-LISTEN test is now timed from the row (PR 668's gate failed "took < 6.0" at
  6.0024 s). D1 makes a deaf LISTEN never found: the waiter then answers 204 at its 12 s deadline, the original bug.
  D2 wakes the waiter on expiry but keeps the deaf LISTEN alive. A 200 can pass the first
  bound under D2, so the test also requires the observed drop within the waiter's budget,
  after synchronizing the row write with a started probe. W5 in mesh_wait_bounds.py
  ("no waiter polls") still passes this test: wake_all in _lost wakes the waiter without
  a poll (pxx).
"""
URLS = "meshychat/urls.py"
NOTIFY = "apps/wsgw/call_notify.py"
WAKE = "apps/mesh/wake.py"
T_STALL = ["tests/test_mesh_wait_nudge.py::test_a_listen_connection_that_stalls_without_closing_is_found_and_waiters_poll"]
T_LIVEZ = ["tests/test_livez.py::test_livez_needs_no_credential_and_ignores_a_bad_one"]
T_BRIDGE = ["tests/test_call_bridge.py::test_a_beat_and_an_insert_stuck_on_a_locked_peer_row_give_up_within_their_bound"]
MUTANTS = [
    ("load-timing:L1 livez reads the credential", URLS,
     "    ok = _LIVEZ.check()\n",
     "    ok = _LIVEZ.check() and \"HTTP_AUTHORIZATION\" not in request.META\n",
     T_LIVEZ),
    ("load-timing:B1 the insert's statement has no 5 s bound", NOTIFY,
     "STATEMENT_TIMEOUT_MS = 5000\n",
     "STATEMENT_TIMEOUT_MS = 60000\n",
     T_BRIDGE),
    ("load-timing:D1 a deaf LISTEN is never found", WAKE,
     "            if now - self._probe_sent > PROBE_TIMEOUT_SECS:\n",
     "            if False:\n",
     T_STALL),
    ("load-timing:D2 an expired probe wakes the waiter but leaves LISTEN live", WAKE,
     '                raise ListenDeaf(f"probe not heard back within {PROBE_TIMEOUT_SECS:.1f}s")\n',
     "                self.registry.wake_all()\n                return\n",
     T_STALL),
]
