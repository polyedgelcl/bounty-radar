#!/usr/bin/env python3
"""
bounty-radar: find real, currently-winnable open-source bounties and filter out
the synthetic / gamed ones, using patterns confirmed by manual investigation.

Most "open bounty" search results right now are noise:
  - self-referential clone farms ("this issue is limited only to the creator of
    this issue") that recursively spawn locked, unattemptable issues
  - batch-generated synthetic bounties (dozens of issues created within the same
    few-minute window, priced like real security bounties but never organic)
  - repos with an implausible issue-count-to-stars ratio (mass-generated, not a
    real project with a real backlog)

bounty-radar filters these out and ranks what's left by freshness + low
competition, so you're not re-discovering the same dead ends by hand.
"""

import argparse
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

import requests

API = "https://api.github.com"

# Phrases seen in confirmed clone-farm issues (SecureBananaLabs/bug-bounty, 2026-07-24).
CLONE_FARM_MARKERS = [
    "limited only to the creator of this issue",
    "only the issue author can attempt to solve this issue",
]

# Label text that means "not actually guaranteed to pay" (seen on StellarLend, 2026-07-24).
UNRELIABLE_LABELS = {"maybe rewarded"}


def get_token() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        return token
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except FileNotFoundError:
        pass
    sys.exit("No GitHub token found. Set GITHUB_TOKEN, or `gh auth login` first.")


def gh_get(session: requests.Session, url: str, params: dict | None = None) -> dict:
    for attempt in range(3):
        r = session.get(url, params=params, timeout=20)
        if r.status_code == 403 and "rate limit" in r.text.lower():
            reset = int(r.headers.get("X-RateLimit-Reset", time.time() + 30))
            wait = max(reset - time.time(), 1)
            print(f"  rate limited, waiting {wait:.0f}s...", file=sys.stderr)
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    sys.exit("GitHub API rate limit exceeded after retries.")


def search_bounty_issues(session: requests.Session, extra_query: str = "") -> list[dict]:
    query = f'is:open label:"💎 Bounty" {extra_query}'.strip()
    items, page = [], 1
    while True:
        data = gh_get(
            session,
            f"{API}/search/issues",
            {"q": query, "sort": "created", "order": "desc", "per_page": 100, "page": page},
        )
        batch = data.get("items", [])
        items.extend(batch)
        if len(batch) < 100 or page >= 5:  # search API caps at 1000 results anyway
            break
        page += 1
    return items


def repo_stats(session: requests.Session, full_name: str) -> dict:
    return gh_get(session, f"{API}/repos/{full_name}")


def looks_like_clone_farm(session: requests.Session, issue: dict) -> bool:
    body = (issue.get("body") or "").lower()
    return any(marker in body for marker in CLONE_FARM_MARKERS)


def has_unreliable_label(issue: dict) -> bool:
    labels = {l["name"].lower() for l in issue.get("labels", [])}
    return bool(labels & UNRELIABLE_LABELS)


def is_batch_generated(issues_in_repo: list[dict], issue: dict, window_seconds: int = 900) -> bool:
    """Flag if 5+ issues in the same repo were created within `window_seconds` of this one."""
    t = datetime.fromisoformat(issue["created_at"].replace("Z", "+00:00"))
    close = [
        i for i in issues_in_repo
        if abs((datetime.fromisoformat(i["created_at"].replace("Z", "+00:00")) - t).total_seconds()) < window_seconds
    ]
    return len(close) >= 5


def evaluate(session: requests.Session, issues: list[dict], max_comments: int, repo_cache: dict) -> list[dict]:
    by_repo = defaultdict(list)
    for i in issues:
        by_repo[i["repository_url"]].append(i)

    clean = []
    for issue in issues:
        if issue.get("comments", 0) > max_comments:
            continue
        if looks_like_clone_farm(session, issue):
            continue
        if has_unreliable_label(issue):
            continue
        if is_batch_generated(by_repo[issue["repository_url"]], issue):
            continue

        repo_full = issue["repository_url"].removeprefix(f"{API}/repos/")
        if repo_full not in repo_cache:
            try:
                repo_cache[repo_full] = repo_stats(session, repo_full)
            except requests.HTTPError:
                repo_cache[repo_full] = {}
        repo = repo_cache[repo_full]

        if repo.get("archived"):
            continue
        stars = repo.get("stargazers_count", 0)
        open_issues = repo.get("open_issues_count", 1) or 1
        if open_issues > 200 and stars < open_issues:
            # implausible issue-to-star ratio -> mass-generated shell, not a real backlog
            continue

        issue["_repo_full"] = repo_full
        issue["_stars"] = stars
        clean.append(issue)

    clean.sort(key=lambda i: i["created_at"], reverse=True)
    return clean


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", action="append", dest="repos", help="restrict to owner/repo (repeatable)")
    ap.add_argument("--max-comments", type=int, default=1, help="max comments = still basically unclaimed (default 1)")
    ap.add_argument("--limit", type=int, default=15, help="max results to print")
    args = ap.parse_args()

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {get_token()}",
        "Accept": "application/vnd.github+json",
    })

    extra = " ".join(f"repo:{r}" for r in args.repos) if args.repos else ""
    raw = search_bounty_issues(session, extra)
    print(f"raw results: {len(raw)}", file=sys.stderr)

    clean = evaluate(session, raw, args.max_comments, repo_cache={})
    print(f"after filtering gamed/synthetic noise: {len(clean)}\n", file=sys.stderr)

    for issue in clean[: args.limit]:
        print(f"[{issue['_stars']}★] {issue['_repo_full']}  {issue['title']}")
        print(f"    {issue['html_url']}  (comments={issue['comments']}, created={issue['created_at']})")


if __name__ == "__main__":
    main()
