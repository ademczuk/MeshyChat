"""One chunk the embedder refuses must not freeze the transcript index (ctxjob: EMBED_MAX_BYTES, ChunkRefused).

22 Nov 2026: manifest seq 23828 held 1,500-character chunks that are mostly non-ASCII. embeddinggemma's context is 2,048
tokens, llama-server answered HTTP 500 "input is too large" for the sub-batch holding one of them, and the job read that as an
outage: no dead letter, no stuck_seq, the same tick 79 times, 1,640 manifests waiting. The text below is SYNTHETIC (a repeated
CJK sentence, emoji, and accented Latin); no transcript text is used. No database: providers.embed_in_space is replaced by a
fake that behaves like the server (refuses any input over the byte limit with an EmbedUnavailable, admits canary-only calls).
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from apps.meshsem import ctxjob, graphtext, providers, spaces  # noqa: E402

T0 = "2026-11-22T08:00:00.000Z"
SPACE = spaces.EMBEDDINGGEMMA_300M
#: What the real server refuses: more than this many UTF-8 bytes in ONE input (a token is at least a byte, so this is
#: stricter than 2,048 tokens and still looser than EMBED_MAX_BYTES, which must keep every chunk under it).
SERVER_LIMIT_BYTES = 2000


def _item(ordinal, kind, text):
    return {"ordinal": ordinal, "item": kind, "text": text, "time": T0}


CJK = "これは合成テキストです。漢字とかなが続きます。" * 120          # 1,440+ characters, 3 bytes each
EMOJI = "🙂👍🏽🚀" * 400                                            # 4 bytes per code point
ACCENTS = "Café naïve façade Привет мир ภาษาไทย. " * 80


@pytest.mark.parametrize("text", [CJK, EMOJI, ACCENTS], ids=["cjk", "emoji", "accents"])
def test_no_chunk_exceeds_the_embedders_context_whatever_the_script(text):
    """The exact shape that froze the index: a long item of non-ASCII text. On main its chunks are 1,500 characters, over
    4,000 bytes for CJK and 6,000 for emoji; every one must now fit, and the spans must still round trip."""
    items = [_item(0, "user_text", "q"), _item(1, "tool_exchange", text)]
    chunks = ctxjob.turn_chunks(items)
    turn = "[user_text]\nq\n\n[tool_exchange]\n" + text
    assert chunks and all(len(c.text.encode("utf-8")) <= SERVER_LIMIT_BYTES for c in chunks), \
        "a chunk the embedder cannot take"
    assert all(turn[c.char_start:c.char_end] == c.text for c in chunks), "provenance spans must stay exact"
    assert chunks[0].char_start == 0 and chunks[-1].char_end == len(turn), "the whole turn must stay covered"
    for a, b in zip(chunks, chunks[1:]):
        assert b.char_start < a.char_end, "neighbouring chunks must still overlap, or a sentence could be lost"


def test_the_cap_sits_under_what_the_server_refuses():
    assert ctxjob.EMBED_MAX_BYTES < SERVER_LIMIT_BYTES


def test_the_fixed_text_would_have_been_refused_before_the_split():
    """Control for the test above: cut only by characters, as main did, these chunks are over the server's limit."""
    text = CJK
    turn = "[user_text]\nq\n\n[tool_exchange]\n" + text
    plain = [turn[a:b] for a, b in graphtext.chunk_spans(turn, max_chars=ctxjob.CHUNK_CHARS, overlap=ctxjob.CHUNK_OVERLAP)]
    assert any(len(p.encode("utf-8")) > SERVER_LIMIT_BYTES for p in plain)


def test_ascii_chunks_are_not_touched_so_no_digest_changes():
    """ASCII text of 1,500 characters is 1,500 bytes: the split must leave it exactly as graphtext cuts it, or every
    existing chunk would be re-embedded."""
    text = "\n\n".join(f"Paragraph {i}. " + "The quick brown fox jumps over the lazy dog. " * 12 for i in range(8))
    items = [_item(0, "user_text", "q"), _item(1, "assistant_text", text)]
    turn = "[user_text]\nq\n\n[assistant_text]\n" + text
    expected = graphtext.chunk_spans(turn, max_chars=ctxjob.CHUNK_CHARS, overlap=ctxjob.CHUNK_OVERLAP)
    assert [(c.char_start, c.char_end) for c in ctxjob.turn_chunks(items)] == expected


def test_a_short_non_ascii_chunk_that_already_fits_is_kept_whole():
    items = [_item(0, "user_text", "q"), _item(1, "assistant_text", "Café naïve façade. " * 20)]
    chunks = ctxjob.turn_chunks(items)
    assert len(chunks) == 1 and len(chunks[0].text.encode("utf-8")) <= ctxjob.EMBED_MAX_BYTES


# ------------------------------------------------------------------ a refused chunk is isolated, not retried for ever

class _Server:
    """Stands in for providers.embed_in_space: canaries-only calls pass unless `down`; a call holding an input over the
    byte limit, or the word POISONED, is refused the way llama-server refuses (the whole request)."""

    def __init__(self, down=False, reason="HTTP 500", ruled_out=(), too_large=True, backup=None, probe_provider=None):
        self.down, self.calls, self.reason, self.ruled_out = down, [], reason, list(ruled_out)
        self.too_large, self.backup = too_large, backup      # backup: a second provider's attempt dict
        self.probe_provider = probe_provider                 # the id that answers canary-only calls, when not the refuser
        self.cutoffs = []                                    # (has texts, opted in, cutoff) of every call

    def __call__(self, space, texts, reference, *, budget_s=20.0, record_if_unreferenced=False, inspect_refusal=False,
                 cutoff=None):
        self.calls.append(list(texts))
        self.cutoffs.append((bool(texts), inspect_refusal, cutoff))
        attempt = self.ruled_out + [{"id": "embed-hqb-5090", "verdict": "failed", "reason": self.reason,
                                     **({"too_large": True} if self.too_large else {})}]
        if self.backup:
            attempt.append(self.backup)
        if self.down:
            raise providers.EmbedUnavailable("no provider was admitted to space", attempt)
        if any(len(t.encode("utf-8")) > SERVER_LIMIT_BYTES or "POISONED" in t for t in texts):
            raise providers.EmbedUnavailable("no provider was admitted to space", attempt)
        n = len(texts)
        who = self.probe_provider if (not texts and self.probe_provider) else "embed-hqb-5090"
        return providers.Embedded(vectors=np.ones((n, space.dims), dtype=np.float32), provider_id=who,
                                  canary_min_cosine=1.0, canary_vectors=np.ones((5, space.dims), dtype=np.float32),
                                  attempts=[])


def _todo(*texts):
    return [(t, f"digest-{i}") for i, t in enumerate(texts)]


def test_one_refused_chunk_in_a_sub_batch_raises_chunk_refused_and_names_no_text(monkeypatch):
    server = _Server()
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", server)
    todo = _todo(*[f"fine {i}" for i in range(31)], "SECRETWORD POISONED")
    with pytest.raises(Exception) as caught:
        ctxjob._embed(SPACE, todo, np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ == "ChunkRefused", f"a refused chunk must not read as an outage: {caught.value!r}"
    assert isinstance(caught.value, ctxjob.Unreadable), "it must take the dead-letter path"
    message = str(caught.value)
    assert "SECRETWORD" not in message and "POISONED" not in message, "the message must carry no chunk text"
    assert "HTTP 500" in message and "characters" in message
    assert len(server.calls) < 2 * len(todo), "the search must be a bisection, not one call per chunk plus more"


def test_a_provider_for_another_space_does_not_hide_a_refusal(monkeypatch):
    """Codex on #679 P2: content_providers() records a provider declared for another space as space_mismatch in every
    failure's attempts. It was never sent the request, so the eligible provider's HTTP 500 alone decides."""
    other = [{"id": "embed-other", "verdict": "space_mismatch", "reason": "declares another space"}]
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(ruled_out=other))
    with pytest.raises(Exception) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ == "ChunkRefused", repr(caught.value)
    # Control: when the ELIGIBLE provider timed out, the ruled-out one changes nothing and it stays transient.
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(reason="transport: TimeoutError", ruled_out=other))
    with pytest.raises((providers.EmbedUnavailable, ctxjob._Deadline)) as again:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(again.value).__name__ != "ChunkRefused"


def test_a_bare_http_500_is_not_a_refusal_of_the_content(monkeypatch):
    """Nxxxxx on #679 P2: a 500 whose body did not say 'too large' may be a server fault; it must not dead-letter a manifest."""
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(too_large=False))
    with pytest.raises((providers.EmbedUnavailable, ctxjob._Deadline)) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ != "ChunkRefused"


def test_a_backup_provider_that_was_not_admitted_does_not_veto_the_refusal(monkeypatch):
    """Nxxxxx on #679 P1: provider A refuses the chunk (500, too large), provider B answers but its canaries miss. Only
    providers that errored vote, so the refusal stands and the manifest can dead-letter instead of freezing."""
    backup = {"id": "embed-backup", "verdict": "not_admitted", "reason": "canary cosine 0.99", "min_cosine": 0.99}
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(backup=backup))
    with pytest.raises(Exception) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ == "ChunkRefused", repr(caught.value)


class _Wire:
    """A real HTTPError over a loopback socket pair (no network): the standard CPython shape, so the socket under the body
    is reachable the way production reaches it. `sent` is what the fake server wrote after the headers."""

    def __init__(self, code, body, declared=None, send=True, close_after=False, framing="length", head_lines=None):
        import http.client
        import socket
        import urllib.error
        self.a, self.b = socket.socketpair()
        declared = len(body) if declared is None else declared
        if framing == "chunked":
            head, wire = "Transfer-Encoding: chunked", b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"
        elif framing == "none":
            head, wire = "X-No-Length: 1", body
        else:
            head, wire = f"Content-Length: {declared}", body
        if head_lines is not None:
            head = "\r\n".join(head_lines)
        self.b.sendall(f"HTTP/1.1 {code} X\r\n{head}\r\n\r\n".encode() + (wire if send else b""))
        if close_after:
            self.b.close()
        self.resp = http.client.HTTPResponse(self.a)
        self.resp.begin()
        self.a.close()          # as in production: the connection lets go of the socket, the response is its only owner, so it
                                # is really closed the moment the response closes itself after its last byte (pxx's finding)
        self.untouched = self.resp.length
        self.exc = urllib.error.HTTPError("u", code, "x", self.resp.msg, self.resp)

    def read_anything(self):
        return self.resp.length != self.untouched

    def close(self):
        for s in (self.a, self.b):
            try:
                s.close()
            except OSError:
                pass


_BIG = b'{"error":{"code":500,"message":"input (3565 tokens) is too large to process"}}'


def _says(body, **kw):
    import time
    w = _Wire(500, body, **kw)
    try:
        return providers._says_too_large(w.exc, time.monotonic() + 5.0)
    finally:
        w.close()


def test_the_provider_layer_marks_only_a_too_large_body():
    assert _says(_BIG) is True
    assert _says(b'{"error":{"code":500,"message":"input is too large"}}') is True
    assert _says(b'{"error":{"code":500,"message":"internal error"}}') is False
    assert _says(b'{"error":{"code":500,"message":"response is too large to encode"}}') is False, \
        "an OUTPUT-side 'too large' is not an input refusal (second-model read, #679)"


def test_the_error_message_and_flag_through_open_json(monkeypatch):
    req = providers.urllib.request.Request("http://127.0.0.1:9/v1/embeddings", data=b"{}")
    wires = []

    def opener(code, body):
        class _O:
            def open(self, req, timeout=None):
                w = _Wire(code, body)
                wires.append(w)
                raise w.exc
        return _O()

    try:
        monkeypatch.setattr(providers, "_OPENER", opener(500, _BIG))
        with pytest.raises(providers.ProviderError) as big:
            providers._open_json(req, 1.0, inspect_refusal=True)
        assert str(big.value) == "HTTP 500" and big.value.too_large is True, "message unchanged (send_hints compares it)"
        assert "3565" not in str(big.value), "the body is not kept"
        # Codex on #679, P2 1: the body is read only when the caller asks, and only for an HTTP 500.
        for code, flag in ((500, False), (503, True), (429, True)):
            monkeypatch.setattr(providers, "_OPENER", opener(code, _BIG))
            with pytest.raises(providers.ProviderError) as quiet:
                providers._open_json(req, 1.0, inspect_refusal=flag)
            assert not wires[-1].read_anything() and quiet.value.too_large is False, (code, flag, "no body I/O")
            assert str(quiet.value) == f"HTTP {code}"
    finally:
        for w in wires:
            w.close()


def test_only_the_single_receive_shape_is_read():
    """P2 (round 4): a chunked response (framing and trailers walk several receives under one timeout), a response with no
    Content-Length, and one longer than the 2 KB cap are NOT read at all: transient, with a spy proving no read1 call.
    Control: the Content-Length shape of the same body IS read and is a refusal."""
    import time
    for kw in ({"framing": "chunked"}, {"framing": "none"}, {"declared": 3000}):
        w = _Wire(500, _BIG, **kw)
        try:
            calls = []
            w.resp.read1 = lambda n, calls=calls: calls.append(n) or b""
            assert providers._says_too_large(w.exc, time.monotonic() + 5.0) is False, kw
            assert calls == [], (kw, "no receive was attempted")
        finally:
            w.close()
    assert _says(_BIG) is True, "control: the Content-Length shape is read"


def test_ambiguous_framing_is_transient_with_no_read():
    """P2 (round 5): the admission rule, in order. Each case gets a spy on read1: no call, transient. Controls: a clean
    Content-Length response IS read (see test_only_the_single_receive_shape_is_read)."""
    import time
    n = len(_BIG)
    cases = {
        "transfer-encoding list": [f"Content-Length: {n}", "Transfer-Encoding: gzip, chunked"],
        "transfer-encoding repeated": [f"Content-Length: {n}", "Transfer-Encoding: identity", "Transfer-Encoding: identity"],
        "transfer-encoding odd case": [f"Content-Length: {n}", "TRANSFER-ENCODING: Identity"],
        "two conflicting lengths": [f"Content-Length: {n}", f"Content-Length: {n + 1}"],
        "two equal lengths": [f"Content-Length: {n}", f"Content-Length: {n}"],
        "plus sign": ["Content-Length: +12"],
        "exponent": ["Content-Length: 1e2"],
        "zero": ["Content-Length: 0"],
        "leading zero": [f"Content-Length: 0{n}"],
        "5000 digits": ["Content-Length: " + "1" * 5000],
    }
    for name, lines in cases.items():
        w = _Wire(500, _BIG if name not in ("plus sign",) else b"x" * 12, head_lines=lines)
        try:
            calls = []
            w.resp.read1 = lambda k, calls=calls: calls.append(k) or b""
            assert providers._says_too_large(w.exc, time.monotonic() + 5.0) is False, name      # and no exception
            assert calls == [], (name, "no receive was attempted")
        finally:
            w.close()
    # A Content-Length that disagrees with the length HTTPResponse parsed (its remaining length) is not trusted either.
    w = _Wire(500, _BIG)
    try:
        calls = []
        w.resp.read1 = lambda k: calls.append(k) or b""
        w.resp.length = len(_BIG) - 1
        assert providers._says_too_large(w.exc, time.monotonic() + 5.0) is False
        assert calls == []
    finally:
        w.close()


def test_a_real_http_server_500_is_classified_through_the_real_opener():
    """pxx (round 7): everything above ran against socket pairs and mocks, and the read loop asked for one receive more
    after the last byte, on a socket the response had already closed: _says_too_large was False for every real server.
    Here a real http.server on 127.0.0.1 answers, and the real opener and _open_json classify it."""
    import http.server
    import threading
    import urllib.request

    bodies = {
        "/llama": (b'{"error":{"code":500,"message":"input (3565 tokens) is too large to process. increase the physical batch size","type":"server_error"}}', "length"),
        "/fault": (b'{"error":{"message":"boom"}}', "length"),
        "/output": (b'{"error":{"message":"response is too large to encode"}}', "length"),
        "/chunked": (_BIG, "chunked"),
        "/oversize": (b'{"error":{"message":"input is too large"}}' + b" " * 3000, "length"),
        "/text": (b"input is too large", "length"),
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body, framing = bodies[self.path]
            self.send_response(500)
            if framing == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n")
            else:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        results = {}
        for path in bodies:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}", data=b"{}", method="POST")
            with pytest.raises(providers.ProviderError) as caught:
                providers._open_json(req, 5.0, inspect_refusal=True)
            assert str(caught.value) == "HTTP 500"
            results[path] = caught.value.too_large
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert results == {"/llama": True, "/fault": False, "/output": False, "/chunked": False, "/oversize": False, "/text": False}, results


def test_a_header_block_with_a_parser_defect_is_not_trusted():
    """P2 1 (full read): a malformed header line makes the parser stop collecting fields and keep the valid ones before it,
    so 'no Transfer-Encoding seen' proves nothing. Valid-looking Content-Length, then a line with no colon: no read."""
    import time
    n = len(_BIG)
    w = _Wire(500, _BIG, head_lines=[f"Content-Length: {n}", "this line has no colon"])
    try:
        assert w.exc.headers.defects, "control: the parser did report a defect on this block"
        calls = []
        w.resp.read1 = lambda k: calls.append(k) or b""
        assert providers._says_too_large(w.exc, time.monotonic() + 5.0) is False
        assert calls == []
    finally:
        w.close()


def test_only_the_supported_error_envelope_with_the_message_field_counts():
    """P2 2 (full read): a complete body is transport success, not evidence. The phrase outside error.message, in an
    unrecognised structure, in an HTML page or as a bare string is not a refusal; the supported envelope is (control)."""
    assert _says(b'{"detail":"input is too large"}') is False
    assert _says(b'{"error":{"message":"fine"},"note":"input is too large"}') is False
    assert _says(b'{"error":"input is too large"}') is False
    assert _says(b'{"error":{"code":500,"type":"input is too large"}}') is False
    assert _says(b'<html>input is too large</html>') is False
    assert _says(b'["input is too large"]') is False
    assert _says(b'\xff\xfe not utf-8') is False
    assert _says(_BIG) is True, "control: the supported envelope"


def test_the_error_response_is_closed_whatever_the_inspection_did():
    """P3 1 (full read): the HTTPError's response is closed on every path (inspected, not inspected, other status)."""
    req = providers.urllib.request.Request("http://127.0.0.1:9/v1/embeddings", data=b"{}")
    wires = []

    class _O:
        def __init__(self, code):
            self.code = code

        def open(self, req, timeout=None):
            w = _Wire(self.code, _BIG)
            wires.append(w)
            raise w.exc

    saved = providers._OPENER
    try:
        for code, flag in ((500, True), (500, False), (503, True)):
            providers._OPENER = _O(code)
            with pytest.raises(providers.ProviderError):
                providers._open_json(req, 1.0, inspect_refusal=flag)
            assert wires[-1].resp.isclosed(), (code, flag)
    finally:
        providers._OPENER = saved
        for w in wires:
            w.close()


def test_no_body_is_read_when_a_bounded_read_cannot_be_assured():
    """P2 (round 2): an error without the standard socket chain (no way to give the read the remaining time) is not read."""
    import io
    import time
    import urllib.error
    fp = io.BytesIO(_BIG)
    exc = urllib.error.HTTPError("u", 500, "x", {}, fp)
    assert providers._says_too_large(exc, time.monotonic() + 5.0) is False
    assert fp.tell() == 0, "the body was not touched"


def test_a_body_that_arrives_after_the_budget_is_not_evidence(monkeypatch):
    """P2 (round 2): the whole diagnostic is on the wire, but the clock passes `until` once the first receive is done: the
    deadline recheck refuses it (too_large False); control: the first receive DID happen."""
    import time
    from types import SimpleNamespace
    w = _Wire(500, _BIG)
    try:
        state = {"n": 0}

        def clock():
            state["n"] += 1
            return 0.0 if state["n"] <= 2 else 1e9             # time left for the first look and the first receive, then past it

        monkeypatch.setattr(providers, "time", SimpleNamespace(monotonic=clock))
        assert providers._says_too_large(w.exc, 5.0) is False
        assert w.read_anything(), "control: the body WAS read, so it is the recheck that refused it"
    finally:
        w.close()


def test_an_incomplete_body_is_not_evidence():
    """P2 (round 2): the server declared 400 bytes, sent the first part and closed: a cut diagnostic proves nothing."""
    assert _says(_BIG[:40], declared=400, close_after=True) is False


def test_successive_receives_cannot_extend_the_read_past_the_budget():
    """P2 (round 3): a server that drips one byte at a time, each inside any single idle timeout, would keep a plain read
    going for the whole declared length. The absolute deadline is rechecked before every receive, so the read ends with the
    budget (0.4 s here) and is not evidence."""
    import threading
    import time
    w = _Wire(500, b"x", declared=2000, send=False)
    stop = threading.Event()

    def drip():
        while not stop.is_set():
            try:
                w.b.sendall(b"x")
            except OSError:
                return
            time.sleep(0.1)

    t = threading.Thread(target=drip, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        assert providers._says_too_large(w.exc, time.monotonic() + 0.4) is False
        assert time.monotonic() - t0 < 1.5, "the read stopped with the budget, not after the 2 KB it could have kept reading"
    finally:
        stop.set()
        w.close()
        t.join(timeout=2)


def test_a_body_that_never_arrives_costs_the_remaining_budget_at_most():
    import time
    w = _Wire(500, _BIG, send=False)
    try:
        t0 = time.monotonic()
        assert providers._says_too_large(w.exc, time.monotonic() + 0.3) is False
        assert time.monotonic() - t0 < 2.0, "the read waited no longer than the call's remaining budget"
    finally:
        w.close()


def test_every_chunk_but_the_refused_one_embeds_when_it_is_taken_alone(monkeypatch):
    """Control: without the refused chunk the same sub-batch embeds whole, so the failure was the chunk."""
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server())
    todo = _todo(*[f"fine {i}" for i in range(32)])
    got = ctxjob._embed(SPACE, todo, np.ones((5, SPACE.dims)), None)
    assert set(got) == {d for _t, d in todo}


def test_an_outage_is_still_transient_not_a_refused_chunk(monkeypatch):
    """The embedder down (even canary-only calls fail): EmbedUnavailable, so the watermark waits and nothing is dead-lettered."""
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(down=True))
    with pytest.raises(providers.EmbedUnavailable):
        ctxjob._embed(SPACE, _todo("a", "b", "c"), np.ones((5, SPACE.dims)), None)


@pytest.mark.parametrize("reason", ["transport: TimeoutError", "unreachable: timed out", "HTTP 503", "HTTP 429",
                                    "response was not JSON"])
def test_a_singleton_that_fails_without_a_refusal_status_stays_transient(monkeypatch, reason):
    """Codex on #679 P2: a timeout on one chunk, with the canary probe answering, is not proof the input is bad; only a
    refusal status the server ANSWERED with (HTTP 400/413/422/500) dead-letters."""
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(reason=reason))
    with pytest.raises((providers.EmbedUnavailable, ctxjob._Deadline)) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ != "ChunkRefused"


def test_a_chunk_refused_by_a_dropped_embedder_is_transient(monkeypatch):
    """The embedder answers the first canary probe, then goes down while the search runs: not the chunk's fault."""
    state = {"probes": 0}
    real = _Server()

    def flaky(space, texts, reference, **kw):
        if not texts:
            state["probes"] += 1
            if state["probes"] > 1:
                raise providers.EmbedUnavailable("down", [{"id": "x", "verdict": "failed", "reason": "HTTP 500"}])
        return real(space, texts, reference, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", flaky)
    with pytest.raises(providers.EmbedUnavailable) as caught:
        ctxjob._embed(SPACE, _todo("POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ != "ChunkRefused"


def test_the_search_stops_at_the_tick_deadline_as_a_transient_failure(monkeypatch):
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server())
    clock = {"t": 100.0}
    monkeypatch.setattr(ctxjob, "_now", lambda: clock["t"])
    # The deadline is already past once the first (refused) call is made: no isolation, EmbedUnavailable stands.
    real = ctxjob.providers.embed_in_space

    def spend(space, texts, reference, **kw):
        clock["t"] += 100.0
        return real(space, texts, reference, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", spend)
    with pytest.raises((providers.EmbedUnavailable, ctxjob._Deadline)) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), 110.0)
    assert type(caught.value).__name__ != "ChunkRefused"


def test_halves_admitted_before_the_deadline_are_kept_not_dropped(monkeypatch):
    """Codex on #679, P2 2: the first half embeds, the clock runs out at the second half: the first half's vectors travel
    in _Deadline (the existing keep path), and the next tick resumes from them."""
    server = _Server()
    clock = {"t": 100.0}
    monkeypatch.setattr(ctxjob, "_now", lambda: clock["t"])

    def run_out_after_first_half(space, texts, reference, **kw):
        if texts and len(texts) == 2 and "POISONED" not in " ".join(texts):
            got = server(space, texts, reference, **kw)
            clock["t"] = 1000.0                           # the tick's budget is gone after the first half
            return got
        return server(space, texts, reference, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", run_out_after_first_half)
    todo = _todo("a", "b", "c", "POISONED")
    with pytest.raises(ctxjob._Deadline) as caught:
        ctxjob._embed(SPACE, todo, np.ones((5, SPACE.dims)), 200.0)
    assert set(caught.value.vectors) == {"digest-0", "digest-1"}, "the admitted half is carried, not dropped"


def test_a_probe_won_by_another_provider_does_not_confirm_the_refuser(monkeypatch):
    """P2 3 (full read): the refuser dropped out and a second provider answers the canary-only call. That health is not the
    refuser's: transient (the halves that passed are kept), never ChunkRefused."""
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(probe_provider="embed-backup"))
    with pytest.raises((providers.EmbedUnavailable, ctxjob._Deadline)) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ != "ChunkRefused"


def test_an_eligible_provider_skipped_for_budget_makes_the_evidence_incomplete(monkeypatch):
    """P2 3 (full read): a provider that was eligible but not tried (budget spent) may have answered differently, so the
    refusal is not conclusive: transient. Control: a provider that was tried and not admitted does not veto (see the
    backup test above)."""
    skipped = {"id": "embed-backup", "verdict": "not_tried", "reason": "budget spent"}
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", _Server(backup=skipped))
    with pytest.raises(providers.EmbedUnavailable) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), None)
    assert type(caught.value).__name__ != "ChunkRefused"


def test_a_canary_that_returns_after_the_tick_deadline_cannot_admit_a_refusal(monkeypatch):
    """P2 4 (full read): the follow-up canary is admitted, but only after the tick's cutoff: the deadline is rechecked
    before ChunkRefused is raised, and the search ends transient."""
    real = _Server()
    clock = {"t": 100.0, "probes": 0}
    monkeypatch.setattr(ctxjob, "_now", lambda: clock["t"])

    def slow_second_probe(space, texts, reference, **kw):
        if not texts:
            clock["probes"] += 1
            if clock["probes"] == 2:
                clock["t"] = 1000.0                       # the follow-up canary returns after the cutoff
        return real(space, texts, reference, **kw)

    monkeypatch.setattr(ctxjob.providers, "embed_in_space", slow_second_probe)
    with pytest.raises(providers.EmbedUnavailable) as caught:
        ctxjob._embed(SPACE, _todo("POISONED"), np.ones((5, SPACE.dims)), 200.0)
    assert type(caught.value).__name__ != "ChunkRefused"
    assert clock["probes"] == 2, "control: the follow-up canary DID run"


def test_a_call_that_cannot_fit_in_what_is_left_of_the_tick_is_not_started(monkeypatch):
    """P2 4 (full read): 0.1 s left is below the smallest diagnostic call: only the first call ran, no probe, no retry."""
    server = _Server()
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", server)
    monkeypatch.setattr(ctxjob, "_now", lambda: 100.0)
    with pytest.raises(providers.EmbedUnavailable) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), 100.1)
    assert type(caught.value).__name__ != "ChunkRefused"
    assert len(server.calls) == 1, server.calls


def test_a_transient_answer_from_the_diagnostic_retry_does_not_split_the_batch(monkeypatch):
    """P3 2 (full read): the opted-in retry of the whole batch is answered 503 (a healthy canary, a busy server): no
    bisection, no further content calls this tick. Before the fix every failing multi-input call was split."""
    server = _Server(reason="HTTP 503")
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", server)
    n = ctxjob.SUB_BATCH
    todo = _todo(*[f"fine {i}" for i in range(n - 1)], "POISONED")
    with pytest.raises((providers.EmbedUnavailable, ctxjob._Deadline)):
        ctxjob._embed(SPACE, todo, np.ones((5, SPACE.dims)), None)
    assert [len(c) for c in server.calls if c] == [n, n], "the first call and the opted-in retry of the whole batch, nothing else"


def test_the_tick_cutoff_travels_with_every_isolation_call_but_not_the_first(monkeypatch):
    """Round 6 (Codex on #679, P2 4): the absolute tick deadline is passed as `cutoff` to every canary and diagnostic call of
    the isolation, so the provider layer can bound failover, the transport and the HTTP 500 body loop by it. The first,
    ordinary call keeps its own budget."""
    import time
    server = _Server()
    monkeypatch.setattr(ctxjob.providers, "embed_in_space", server)
    deadline = time.monotonic() + 500.0
    with pytest.raises(Exception) as caught:
        ctxjob._embed(SPACE, _todo("fine", "POISONED"), np.ones((5, SPACE.dims)), deadline)
    assert type(caught.value).__name__ == "ChunkRefused"
    assert server.cutoffs[0] == (True, False, None), "the first, ordinary call"
    assert len(server.cutoffs) > 3
    assert all(c == deadline for _t, _o, c in server.cutoffs[1:]), server.cutoffs
    assert all(o for t, o, _c in server.cutoffs[1:] if t), "every content call of the isolation is opted in"


def _two_providers(monkeypatch, opener):
    from types import SimpleNamespace
    two = [SimpleNamespace(id=name, base_url=f"http://{name}.invalid", model=None, kind="embed", space=SPACE.name)
           for name in ("slow-first", "second")]
    monkeypatch.setattr(providers, "content_providers", lambda kind, space=None: (two, []))
    monkeypatch.setattr(providers, "require_content_ok", lambda provider: None)
    monkeypatch.setattr(providers, "_OPENER", opener)


def test_the_cutoff_reaches_a_later_failover_attempt_and_its_500_body_read(monkeypatch):
    """Round 6 (Codex on #679, gap list): two providers, the first fails slowly, so the second attempt gets only what is
    left of the tick cutoff, and the HTTP 500 body loop of that attempt ends by the SAME cutoff (its body never arrives)."""
    import time
    import urllib.error
    wires, opened = [], []

    class _Opener:
        def open(self, req, timeout=None):
            opened.append((req.full_url, timeout, time.monotonic()))
            if "slow-first" in req.full_url:
                time.sleep(0.5)
                raise urllib.error.URLError("slow")
            w = _Wire(500, _BIG, send=False)             # headers now, the body never
            wires.append(w)
            raise w.exc

    _two_providers(monkeypatch, _Opener())
    start = time.monotonic()
    cutoff = start + 1.0
    try:
        with pytest.raises(providers.EmbedUnavailable) as caught:
            providers.embed_in_space(SPACE, ["x"], np.ones((5, SPACE.dims)), budget_s=30.0, inspect_refusal=True, cutoff=cutoff)
        elapsed = time.monotonic() - start
    finally:
        for w in wires:
            w.close()
    assert [o[0].split("//")[1].split(".")[0] for o in opened] == ["slow-first", "second"]
    second_timeout = opened[1][1]
    assert second_timeout < 0.55, f"the second attempt got only the remainder of the cutoff, not its own 10 s: {second_timeout}"
    assert elapsed < 1.25, f"the whole call, 500 body wait included, ended by the cutoff: {elapsed}"
    verdicts = {a["id"]: a for a in caught.value.attempts}
    assert verdicts["second"]["reason"] == "HTTP 500" and "too_large" not in verdicts["second"]


def test_an_attempt_that_cannot_start_inside_the_cutoff_is_marked_skipped(monkeypatch):
    """Round 6: the first provider fails slowly and leaves under the minimum: the second is not opened, it is marked
    not_tried (which makes the isolation's evidence incomplete)."""
    import time
    import urllib.error
    opened = []

    class _Opener:
        def open(self, req, timeout=None):
            opened.append(req.full_url)
            time.sleep(0.5)
            raise urllib.error.URLError("slow")

    _two_providers(monkeypatch, _Opener())
    with pytest.raises(providers.EmbedUnavailable) as caught:
        providers.embed_in_space(SPACE, ["x"], np.ones((5, SPACE.dims)), budget_s=30.0, cutoff=time.monotonic() + 0.65)
    assert len(opened) == 1, "the second provider was never opened"
    assert [a["verdict"] for a in caught.value.attempts] == ["failed", "not_tried"]


# ------------------------------------------------------------------ search still rebuilds chunks indexed before the limit

class _Hit:
    def __init__(self, chunk_id, c):
        self.chunk_id, self.first_ord, self.last_ord, self.char_start, self.char_end = (
            chunk_id, c.first_ord, c.last_ord, c.char_start, c.char_end)


def _rebuild(text, hits):
    from types import SimpleNamespace

    from apps.meshsem import ctxsearch
    value = {"kind": "item", "ordinal": 0, "item": "assistant_text", "text": text, "time": T0}
    found = {"k0": {"value": value, "embed_policy": None}}
    out, kinds = {}, {}
    ctxsearch._rebuild_manifest_group(found, [("src", ["k0"])], {"src": hits}, out, kinds)
    return out, kinds, SimpleNamespace()


def test_a_chunk_indexed_before_the_limit_still_rebuilds_its_text_for_search():
    """Codex on #679 P2: 1,000 accented characters are 2,017 bytes, so the new rule cuts them in two, but that text fit the
    model's context and was indexed whole as ONE chunk under the old rule. A hit on the old span must still find its text,
    and a hit on a new span must too; a span nobody cut must still find nothing."""
    text = "é" * 1000
    item = [_item(0, "assistant_text", text)]
    old = ctxjob.turn_chunks(item, max_bytes=None)
    new = ctxjob.turn_chunks(item)
    assert len(old) == 1 and len(new) > 1, "control: the two rules cut this text differently"
    old_hit, new_hit = _Hit(1, old[0]), _Hit(2, new[1])
    stranger = _Hit(3, old[0])
    stranger.char_end -= 1
    out, kinds, _ = _rebuild(text, [old_hit, new_hit, stranger])
    assert out[1] == old[0].text and out[2] == new[1].text and out[3] is None
    assert kinds[1] == ["assistant_text"] and kinds[2] == ["assistant_text"] and kinds[3] is None
