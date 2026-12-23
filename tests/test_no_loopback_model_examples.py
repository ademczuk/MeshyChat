"""No config example, README or help text suggests a loopback model provider that is not HQD's own.

WHY. From 2026-09-23 to 2026-12-14 HQD ran NO model servers by operator ruling, and every
provider was HQB's on the LAN (192.168.50.10:7875 embed, :7876 rerank, :7872 chat). Since
14 Dec 2026 HQD serves its own embedder on 127.0.0.1:7875 and declares its own reranker on
127.0.0.1:7876 (deploy/hqd/models/README.md), so exactly those two loopback entries are
real; every other loopback model port still names something that is not listening. In
September the repository told an operator otherwise in three places: apps/meshsem's
README declared this box's own embedder (127.0.0.1:8103) and reranker (127.0.0.1:8100) as
fallbacks, apps/modelhost/registry.py's docstring example declared a 127.0.0.1:8100
reranker, and `python -m apps.board derive --help` offered http://127.0.0.1:7872. A copied
example is how configuration gets written, so an example is configuration.

WHAT IS SCANNED: the operator-facing text, i.e. every .md and .py under apps/, tools/,
meshychat/ and docs/, and the top-level README. tests/ is NOT scanned: the fakes there
really do listen on 127.0.0.1, which is the point of a fake. docs/DIVERGENCES.md is not
scanned either: it is a dated record, and "measured against HQD at 127.0.0.1:8103 on
2026-09-23" is history, not advice. Two shapes are refused: a provider entry whose
base_url is loopback, and a help or doc example ("e.g. http://127.0.0.1:<model port>"),
each unless it is the IP literal 127.0.0.1 with port 7875 or 7876 (HQD_OWN). "localhost"
is refused on any port: a provider is named by IP literal (MUST-8).

Run:  pytest tests/test_no_loopback_model_examples.py -q      (no database needed)
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: A provider entry (JSON or a Python mapping) whose base_url is loopback.
LOOPBACK_BASE_URL = re.compile(
    r"""["']?base_url["']?\s*[:=]\s*["']https?://(?:127\.\d+\.\d+\.\d+|localhost|\[::1\])""")
#: An example in prose or help text pointing at a loopback MODEL port (7870-7899, 8090-8109).
LOOPBACK_EXAMPLE = re.compile(
    r"e\.g\.\s*`?https?://(?:127\.\d+\.\d+\.\d+|localhost):(?:78[7-9]\d|809\d|810\d)\b")

#: HQD's own two model servers, the only loopback providers that exist (since 14 Dec 2026).
#: The port must END the authority: a "/", a quote, white space, closing punctuation of prose (")", ",", ";", a full stop
#: before a space) or the end of the line. A word boundary is not enough:
#: "127.0.0.1:7875@evil.example" and "127.0.0.1:7875.evil.example" name another host (review of #752, Claude P1-2).
HQD_OWN = re.compile(r"""https?://127\.0\.0\.1:787[56](?=[/"'\s),;]|\.(?:\s|$)|$)""")
_LOOPBACK_URL = re.compile(r"""https?://(?:127\.\d+\.\d+\.\d+|localhost|\[::1\])[^/"'\s]*""")

EXCLUDED = {"docs/DIVERGENCES.md"}


def _operator_text():
    files = [ROOT / "README.md"]
    for sub in ("apps", "tools", "meshychat", "docs"):
        files += [p for p in (ROOT / sub).rglob("*") if p.suffix in (".md", ".py")
                  and "__pycache__" not in p.parts]
    for p in sorted(set(files)):
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        if rel not in EXCLUDED:
            yield rel, p.read_text(encoding="utf-8")


def _refused(ln: str) -> bool:
    if not (LOOPBACK_BASE_URL.search(ln) or LOOPBACK_EXAMPLE.search(ln)):
        return False
    # Refused unless EVERY loopback URL on the line is one of HQD's own two.
    return any(not HQD_OWN.match(ln, m.start()) for m in _LOOPBACK_URL.finditer(ln))


def _hits(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if _refused(ln)]


def test_the_scanner_catches_each_shape_it_refuses():
    """Positive controls: planted lines of both shapes are caught, a LAN entry is not."""
    assert _hits('  {"id": "embed-local", "kind": "embed", "base_url": "http://127.0.0.1:8103",')
    assert _hits("base_url='http://localhost:8100'")
    assert _hits('help="... (e.g. http://127.0.0.1:7872). Omitted: rules only"')
    assert not _hits('  {"id": "embed-hqb-5090", "kind": "embed", '
                     '"base_url": "http://192.168.50.10:7875",')
    assert not _hits('help="the server, e.g. http://127.0.0.1:8765"'), (
        "the meshy_node --base-url example names the MESH server, not a model")


def test_only_hqds_own_two_loopback_providers_pass():
    """14 Dec 2026: 127.0.0.1:7875 and :7876 are real. Each control differs from a passing line in one thing."""
    own = '  {"id": "embed-hqd-1070",  "kind": "embed",  "base_url": "http://127.0.0.1:7875",'
    assert not _hits(own) and not _hits(own.replace("7875", "7876"))
    assert _hits(own.replace("7875", "7872")), "the chat port was never served from this box"
    assert _hits(own.replace("7875", "78750")), "a longer port is another port"
    assert _hits(own.replace("127.0.0.1", "localhost")), "a provider is named by IP literal"
    assert _hits(own.replace("127.0.0.1", "127.0.0.2")), "only the literal 127.0.0.1"
    assert _hits(own + ' "base_url": "http://127.0.0.1:8100"'), "one own entry does not excuse another on the line"
    assert _hits(own.replace(":7875", ":7875@evil.example:80")), "userinfo: the host is evil.example"
    assert _hits(own.replace(":7875", ":7875.evil.example")), "the port does not end the authority"
    assert not _hits(own.replace(':7875"', ':7875/v1"')), "a path after the port is still HQD's own"
    assert not _hits("the embedder (e.g. http://127.0.0.1:7875), then the reranker, e.g. http://127.0.0.1:7876. Then")
    assert _hits("e.g. http://127.0.0.1:7875.internal"), "a full stop followed by more host is another host"
    assert not _hits('help="... (e.g. http://127.0.0.1:7876). Omitted: rules only"')


def test_no_operator_facing_text_suggests_a_loopback_model_provider():
    scanned, found = 0, {}
    for rel, text in _operator_text():
        scanned += 1
        hits = _hits(text)
        if hits:
            found[rel] = hits
    assert scanned > 50, f"control: only {scanned} files scanned; the walk is broken"
    assert not found, (
        "HQD's own model servers are 127.0.0.1:7875 and :7876 only (since 14 Dec 2026); every other "
        f"provider is on the LAN. Other loopback model examples remain: {found}")


def test_the_documented_providers_are_hqds_first_then_hqbs():
    """The example an operator copies names HQD's own two first, then HQB's as the fallback, in that order."""
    readme = (ROOT / "apps" / "meshsem" / "README.md").read_text(encoding="utf-8")
    for port in ("7875", "7876", "7872"):
        assert f'"base_url": "http://192.168.50.10:{port}"' in readme, port
    for port in ("7875", "7876"):
        own, lan = f'"base_url": "http://127.0.0.1:{port}"', f'"base_url": "http://192.168.50.10:{port}"'
        assert own in readme, port
        assert readme.index(own) < readme.index(lan), f"{port}: order is preference order, HQD first"


def test_the_example_env_file_declares_what_the_readme_does():
    """deploy/hqd/prod/env.example.ps1 is what a deployment is made from: HQD's own two, no other provider."""
    line = next(ln for ln in (ROOT / "deploy" / "hqd" / "prod" / "env.example.ps1").read_text(encoding="utf-8").splitlines()
                if ln.startswith("$env:MESHY_MODEL_PROVIDERS"))
    import json
    listed = json.loads(line.split("=", 1)[1].strip().strip("'"))
    # The WHOLE ordered list, not its first two: a stale third provider on some other LAN machine would otherwise pass
    # (review of #752, Codex P2-3). Changing production's list means changing this list in the same commit.
    assert [(p["id"], p["kind"], p["base_url"]) for p in listed] == [
        ("embed-hqd-1070", "embed", "http://127.0.0.1:7875"),
        ("rerank-hqd-1070", "rerank", "http://127.0.0.1:7876"),
    ], "production lists HQD's own two and nothing else since 14 Dec 2026 20:27 Vienna (Bxxxxx: HQD only)"
    assert not _hits(line)
