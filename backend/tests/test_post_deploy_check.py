"""The after-deploy check's reading of /health, with a fake server."""
import os

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

import httpx

from scripts.post_deploy_check import check, problems

HEALTHY = {"status": "ok", "db": True, "redis": True, "llm_mode": "live", "ingest_mode": "sp_api",
           "commit": "72563a79b60145853c40f52bcca34bc075238a4b"}


def _client(*answers):
    """Answers each GET with the next item: a dict (200 JSON), an int (that status) or an exception."""
    seq = list(answers)

    def handler(request):
        assert request.method == "GET" and request.url.path == "/health"
        a = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(a, Exception):
            raise a
        if isinstance(a, int):
            return httpx.Response(a)
        return httpx.Response(200, json=a)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_healthy_answer_has_no_problems():
    assert problems(HEALTHY, "72563a7", {"llm_mode": "live"}) == []
    assert problems(HEALTHY, None, {}) == []


def test_problems_are_named():
    bad = dict(HEALTHY, status="degraded", db=False, db_error="OperationalError", commit="0512498")
    found = problems(bad, "72563a79b601", {"ingest_mode": "manual"})
    assert "status is 'degraded'" in found
    assert "db not reachable (OperationalError)" in found
    assert "serving commit 0512498, expected 72563a7" in found
    assert "ingest_mode is 'sp_api', expected 'manual'" in found


def test_waits_for_the_new_commit():
    old = dict(HEALTHY, commit="0512498")
    ok, msg, body = check("https://x.test", "72563a7", {}, wait_s=60, client=_client(503, old, HEALTHY),
                          sleep=lambda s: None)
    assert ok and msg == "healthy" and body["commit"].startswith("72563a7")


def test_gives_up_with_the_last_reason():
    ok, msg, _ = check("https://x.test", None, {}, wait_s=0, client=_client(httpx.ConnectError("refused")),
                       sleep=lambda s: None)
    assert not ok and "ConnectError" in msg
    ok, msg, _ = check("https://x.test", None, {}, wait_s=0, client=_client(dict(HEALTHY, redis=False)),
                       sleep=lambda s: None)
    assert not ok and msg == "redis not reachable"


def test_app_without_a_commit_field_still_passes_with_a_note():
    no_commit = {k: v for k, v in HEALTHY.items() if k != "commit"}
    ok, msg, _ = check("https://x.test", "72563a7", {}, wait_s=0, client=_client(no_commit),
                       sleep=lambda s: None)
    assert ok and "doesn't report its commit" in msg
