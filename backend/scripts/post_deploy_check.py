"""After-deploy check: reads the web service's /health page until it serves the deployed
commit with the database and Redis reachable, or the wait runs out.

  python -m scripts.post_deploy_check --url https://api.example.com --sha <commit> [--wait 300]
  python -m scripts.post_deploy_check --url https://api.example.com --expect llm_mode=live

It only sends GET /health: no token, no writes. Exit 0 when healthy, 1 otherwise. Used by
.github/workflows/post-deploy.yml after each Railway deploy, and by CI against a local app.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import httpx


def problems(body: dict, sha: str | None, expect: dict[str, str]) -> list[str]:
    """What is wrong with one /health answer; an empty list means healthy."""
    out = []
    if body.get("status") != "ok":
        out.append(f"status is {body.get('status')!r}")
    for part in ("db", "redis"):
        if body.get(part) is not True:
            err = body.get(f"{part}_error")
            out.append(f"{part} not reachable" + (f" ({err})" if err else ""))
    commit = body.get("commit")
    if sha and commit and not (sha.startswith(commit) or commit.startswith(sha)):
        out.append(f"serving commit {commit[:7]}, expected {sha[:7]}")
    for key, want in expect.items():
        if str(body.get(key)) != want:
            out.append(f"{key} is {body.get(key)!r}, expected {want!r}")
    return out


def check(url: str, sha: str | None, expect: dict[str, str], wait_s: float, every_s: float = 15.0,
          client: httpx.Client | None = None, sleep=time.sleep) -> tuple[bool, str, dict | None]:
    """Polls /health. Returns (healthy, message, last answer)."""
    client = client or httpx.Client(timeout=20.0, follow_redirects=True)
    deadline, last, body = time.monotonic() + wait_s, "no answer yet", None
    while True:
        try:
            r = client.get(url.rstrip("/") + "/health")
            if r.status_code != 200:
                last, body = f"/health answered HTTP {r.status_code}", None
            else:
                body = r.json()
                found = problems(body, sha, expect)
                if not found:
                    note = "" if body.get("commit") or not sha else " (the app doesn't report its commit)"
                    return True, "healthy" + note, body
                last = "; ".join(found)
        except (httpx.HTTPError, ValueError) as e:
            last, body = f"{type(e).__name__}: {e}", None
        if time.monotonic() >= deadline:
            return False, last, body
        sleep(every_s)


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="the web service's base address")
    ap.add_argument("--sha", help="the deployed commit; the check waits until /health reports it")
    ap.add_argument("--wait", type=float, default=300.0, help="seconds to keep trying (default 300)")
    ap.add_argument("--every", type=float, default=15.0, help="seconds between tries (default 15)")
    ap.add_argument("--expect", action="append", default=[], metavar="KEY=VALUE",
                    help="a /health field that must have this value, e.g. llm_mode=live (repeatable)")
    args = ap.parse_args()
    expect = dict(e.split("=", 1) for e in args.expect if "=" in e)

    ok, message, body = check(args.url, args.sha, expect, args.wait, args.every)
    print(("HEALTHY: " if ok else "UNHEALTHY: ") + message)
    if body:
        print({k: body.get(k) for k in ("status", "db", "redis", "llm_mode", "ingest_mode", "commit")})
    _summary([f"### After-deploy check: {'healthy' if ok else 'UNHEALTHY'}", "",
              f"Commit {(args.sha or 'not given')[:7]}: {message}", ""])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
