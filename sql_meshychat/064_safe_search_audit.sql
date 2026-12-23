SET LOCAL lock_timeout = '5s';

-- The safe search's audit (docs/DIVERGENCES.md 114, apps/meshsem/safesearch.py). One row per request to
-- POST /v1/mesh/safe-search that got past authentication: who asked, in which scope, an HMAC-SHA256 of the query
-- (under MESHY_SAFE_SEARCH_AUDIT_KEY; the query text is never stored), the result KEYS (pointers, no text), the
-- outcome, the duration and the free memory read before the search. Rows older than 30 days are deleted by the route
-- on each write. Readable and writable only under app.server_internal, as shared_memory is (sql/028).

CREATE TABLE IF NOT EXISTS safe_search_audit (
    id           bigserial   PRIMARY KEY,
    at           timestamptz NOT NULL DEFAULT now(),
    peer_id      uuid        NOT NULL,
    label        text,
    scope        text        CHECK (scope IS NULL OR scope IN ('mail', 'transcript')),
    query_hmac   text        CHECK (query_hmac IS NULL OR query_hmac ~ '^[0-9a-f]{64}$'),
    result_keys  text[]      NOT NULL DEFAULT '{}',
    n_results    integer     NOT NULL CHECK (n_results >= 0),
    outcome      text        NOT NULL CHECK (outcome IN ('ok', 'off', 'denied', 'codex', 'busy', 'low_memory',
                                                         'memory_unknown', 'not_warmed', 'capped', 'invalid',
                                                         'misconfigured', 'error', 'changed')),
    duration_ms  integer     NOT NULL CHECK (duration_ms >= 0),
    free_bytes   bigint
);
CREATE INDEX IF NOT EXISTS safe_search_audit_at ON safe_search_audit (at);
CREATE INDEX IF NOT EXISTS safe_search_audit_peer_at ON safe_search_audit (peer_id, at) WHERE outcome = 'ok';

ALTER TABLE safe_search_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE safe_search_audit FORCE ROW LEVEL SECURITY;
CREATE POLICY safe_search_audit_read ON safe_search_audit
    FOR SELECT USING (current_setting('app.server_internal', true) = '1');
CREATE POLICY safe_search_audit_insert ON safe_search_audit
    FOR INSERT WITH CHECK (current_setting('app.server_internal', true) = '1');
CREATE POLICY safe_search_audit_delete ON safe_search_audit
    FOR DELETE USING (current_setting('app.server_internal', true) = '1');
