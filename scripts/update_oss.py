#!/usr/bin/env python3
"""Refresh the open source sections of the profile README from the GitHub API.

What it rewrites in README.md:
  * the contribution table between  <!-- OSS:START -->  and  <!-- OSS:END -->
  * the one-line summary between    <!-- OSS_SUMMARY:START --> and <!-- OSS_SUMMARY:END -->
  * the merged-PR count inside the typing-animation URL in the header

Source of truth is the public search API: every pull request authored by the
profile owner in a repository the owner does not own. Merged and open pull
requests are counted; closed-without-merge ones are ignored. Because only the
workflow's default token is used, private repositories never show up.

Curated names and descriptions live in oss.config.json. A repository without an
entry there still gets a row: its description is built from the pull request
titles.

Standard library only, so the workflow needs no install step.

    python3 scripts/update_oss.py            # rewrite README.md
    python3 scripts/update_oss.py --check    # print the result, write nothing
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CONFIG = ROOT / "oss.config.json"
API = "https://api.github.com"

TABLE_RE = re.compile(r"(<!-- OSS:START -->\n).*?(\n<!-- OSS:END -->)", re.S)
SUMMARY_RE = re.compile(r"(<!-- OSS_SUMMARY:START -->).*?(<!-- OSS_SUMMARY:END -->)", re.S)
TYPING_RE = re.compile(r"\d+(\+merged\+PRs\+in\+upstream\+open\+source)")
PREFIX_RE = re.compile(r"^[a-z]{2,10}(\([^)]*\))?!?:\s+")


class ApiError(RuntimeError):
    pass


def api_get(path: str, token: str | None) -> dict:
    request = urllib.request.Request(
        f"{API}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "profile-readme-oss-updater",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise ApiError(f"GET {path} -> HTTP {error.code}") from error
    except urllib.error.URLError as error:
        raise ApiError(f"GET {path} -> {error.reason}") from error


def fetch_pull_requests(user: str, token: str | None) -> list[dict]:
    """All pull requests by `user` outside the user's own repositories."""
    query = urllib.parse.quote(f"type:pr author:{user} -user:{user}")
    items: list[dict] = []
    for page in range(1, 11):  # the search API stops at 1000 results
        data = api_get(f"/search/issues?q={query}&per_page=100&page={page}", token)
        if data.get("incomplete_results"):
            raise ApiError("search returned incomplete results")
        items.extend(data["items"])
        if len(items) >= data["total_count"] or not data["items"]:
            break
    return items


def fetch_repo(full_name: str, token: str | None) -> dict:
    try:
        data = api_get(f"/repos/{full_name}", token)
    except ApiError:
        return {"full_name": full_name, "name": full_name.split("/")[1], "stars": 0}
    return {
        "full_name": data["full_name"],
        "name": data["name"],
        "stars": data["stargazers_count"],
    }


def group_by_repo(items: list[dict]) -> dict[str, dict]:
    repos: dict[str, dict] = {}
    for item in items:
        full_name = item["repository_url"].split("/repos/", 1)[1]
        merged_at = (item.get("pull_request") or {}).get("merged_at")
        if merged_at:
            bucket = "merged"
        elif item["state"] == "open":
            bucket = "open"
        else:
            continue  # closed without merge
        repo = repos.setdefault(full_name.lower(), {"full_name": full_name, "merged": [], "open": []})
        repo[bucket].append(item)
    for repo in repos.values():
        repo["merged"].sort(key=lambda pr: pr["pull_request"]["merged_at"], reverse=True)
        repo["open"].sort(key=lambda pr: pr["created_at"], reverse=True)
    return repos


def clean_title(title: str) -> str:
    """'fix(api): cache the favicon' -> 'Cache the favicon', safe inside a table cell."""
    text = PREFIX_RE.sub("", title.strip())
    text = text[:1].upper() + text[1:]
    text = re.sub(r"(?<![`\w])@(\w[\w-]*)", r"`@\1`", text)  # never ping an account
    return text.replace("|", "\\|")


def title_rank(title: str) -> int:
    """Features and fixes say more about a contribution than chores do."""
    kind = re.match(r"[a-z]+", title.strip())
    return {"feat": 0, "perf": 0, "fix": 1, "refactor": 2}.get(kind.group(0) if kind else "", 3 if PREFIX_RE.match(title.strip()) else 1)


def auto_note(repo: dict) -> str:
    pulls = repo["merged"] or repo["open"]
    pulls = sorted(pulls, key=lambda pr: title_rank(pr["title"]))  # stable: newest first within a rank
    titles = [clean_title(pr["title"]) for pr in pulls[:3]]
    # One sentence-like line: only the first item keeps its capital, unless it is a name such as "ESLint".
    titles[1:] = [t[:1].lower() + t[1:] if t[1:2].islower() else t for t in titles[1:]]
    note = "; ".join(titles)
    if len(pulls) > 3:
        note += f" (+{len(pulls) - 3} more)"
    return note


def human_join(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def select_rows(repos: dict[str, dict], config: dict, token: str | None, stars: dict | None) -> list[dict]:
    excluded = {name.lower() for name in config.get("exclude", [])}
    curated = {name.lower(): entry for name, entry in config.get("repos", {}).items()}
    min_stars = config.get("min_stars", 0)
    open_only_min_stars = config.get("open_only_min_stars", 100)

    rows = []
    for key, repo in repos.items():
        if key in excluded:
            continue
        if stars is not None:  # offline run from a fixture
            meta = {"full_name": repo["full_name"], "name": repo["full_name"].split("/")[1], "stars": stars.get(key, 0)}
        else:
            meta = fetch_repo(repo["full_name"], token)
        threshold = min_stars if repo["merged"] else max(min_stars, open_only_min_stars)
        if meta["stars"] < threshold:
            continue
        entry = curated.get(key, {})
        rows.append(
            {
                **repo,
                "full_name": meta["full_name"],
                "stars": meta["stars"],
                "label": entry.get("name") or meta["name"],
                "note": entry.get("note") or auto_note(repo),
            }
        )
    rows.sort(key=lambda row: (len(row["merged"]) == 0, -len(row["merged"]), -row["stars"]))
    return rows


def render_table(rows: list[dict], user: str) -> str:
    lines = ["| Project | Contribution | |", "|---|---|---|"]
    for row in rows:
        merged, opened = len(row["merged"]), len(row["open"])
        if merged + opened == 1:
            link = (row["merged"] or row["open"])[0]["html_url"]
        else:
            link = f"https://github.com/{row['full_name']}/pulls?q=is%3Apr+author%3A{user}"
        badge = (
            f"![](https://img.shields.io/github/stars/{row['full_name']}"
            "?style=flat-square&label=%E2%98%85&color=1f6feb)"
        )
        if merged:
            status = f"**{merged} merged**" + (f" · {opened} open" if opened else "")
        else:
            status = "open" if opened == 1 else f"{opened} open"
        lines.append(f"| **[{row['label']}]({link})** <br/> {badge} | {row['note']} | {status} |")
    return "\n".join(lines)


def render_summary(rows: list[dict]) -> tuple[str, int]:
    total = sum(len(row["merged"]) for row in rows)
    merged_names = [row["label"] for row in rows if row["merged"]]
    open_names = [row["label"] for row in rows if not row["merged"]][:3]
    shown = merged_names[:5]
    if len(merged_names) > 5:
        shown.append(f"{len(merged_names) - 5} more")
    plural = "s" if total != 1 else ""
    text = f"**{total} merged pull request{plural}** in upstream open source"
    if shown:
        text += f" — {human_join(shown)}"
    if open_names:
        text += f" — with open PRs at {human_join(open_names)}"
    return text, total


def update_readme(readme: str, rows: list[dict], user: str) -> str:
    for name, pattern in (("OSS", TABLE_RE), ("OSS_SUMMARY", SUMMARY_RE)):
        if not pattern.search(readme):
            raise SystemExit(f"README.md is missing the {name}:START / {name}:END markers")
    summary, total = render_summary(rows)
    table = render_table(rows, user)
    readme = TABLE_RE.sub(lambda m: m.group(1) + "\n" + table + "\n" + m.group(2), readme)
    readme = SUMMARY_RE.sub(lambda m: m.group(1) + summary + m.group(2), readme)
    return TYPING_RE.sub(lambda m: f"{total}{m.group(1)}", readme)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="print the new README, write nothing")
    parser.add_argument("--fixture", type=Path, help="JSON with 'items' and 'stars' instead of live API calls")
    args = parser.parse_args()

    user = os.environ.get("OSS_USER") or os.environ.get("GITHUB_REPOSITORY_OWNER") or "AlsoTheZv3n"
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    config = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}

    stars = None
    try:
        if args.fixture:
            fixture = json.loads(args.fixture.read_text(encoding="utf-8"))
            items = fixture["items"]
            stars = {name.lower(): count for name, count in fixture["stars"].items()}
        else:
            items = fetch_pull_requests(user, token)
        rows = select_rows(group_by_repo(items), config, token, stars)
    except ApiError as error:
        print(f"GitHub API problem, README left untouched: {error}", file=sys.stderr)
        return 1

    if not rows:
        # An empty result is far more likely an API hiccup than a wiped history.
        print("No contributions found, README left untouched.", file=sys.stderr)
        return 1

    old = README.read_text(encoding="utf-8")
    new = update_readme(old, rows, user)
    merged = sum(len(row["merged"]) for row in rows)
    print(f"{len(items)} pull requests found, {len(rows)} projects listed, {merged} merged.", file=sys.stderr)

    if args.check:
        sys.stdout.write(new)
    elif new != old:
        README.write_text(new, encoding="utf-8")
        print("README.md updated.", file=sys.stderr)
    else:
        print("README.md already up to date.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
