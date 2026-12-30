#!/usr/bin/env python3
"""Create at most one bounded documentation drift audit issue per cycle."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REPO = "Muneer320/klicky"
API_ROOT = "https://api.github.com"
AUDIT_MARKER = "<!-- docs-drift-audit -->"
AUDIT_LABELS = ["documentation", "planning"]
MAX_PAGES = 20
REQUEST_TIMEOUT_SECONDS = 30

REVIEWED_SURFACES = [
    ("README.md", "Project overview, platform support, and quickstart commands"),
    ("docs/CLI.md", "CLI subcommands, flags, and exit behavior"),
    ("docs/CONFIGURATION.md", "Configuration file keys, defaults, and environment overrides"),
    ("docs/INSTALLATION.md", "Linux and macOS installation steps and prerequisites"),
    ("docs/WINDOWS.md", "Windows installation, installer paths, and service guidance"),
    ("docs/TROUBLESHOOTING.md", "Common diagnostics, permissions, and recovery commands"),
    ("docs/WEBSITE.md", "Website field guide claims and asset/export instructions"),
    ("CHANGELOG.md", "Released tags vs Unreleased notes"),
]


class AuditError(RuntimeError):
    """Raised when the audit cannot safely inspect repository state."""


@dataclass(frozen=True)
class AuditContext:
    repo: str
    default_branch: str
    reviewed_revision: str
    latest_stable_tag: str
    audit_date: str
    pre_baseline: bool = True
    baseline_issue: int = 219


def _parse_next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        segments = [segment.strip() for segment in part.split(";")]
        if len(segments) >= 2 and 'rel="next"' in segments[1:]:
            target = segments[0]
            if target.startswith("<") and target.endswith(">"):
                return target[1:-1]
    return None


class GitHubAuditClient:
    """Minimal authenticated GitHub REST client that fails closed on errors."""

    def __init__(self, repo: str, token: str | None) -> None:
        self.repo = repo
        self.token = (token or "").strip()

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "klicky-docs-drift-audit",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        payload: dict[str, object] | None = None,
    ) -> tuple[object, dict[str, str]]:
        body_bytes = None
        headers = self._headers()
        if payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw) if raw else {}
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return parsed, resp_headers
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise AuditError(f"GitHub API request failed ({method} {url}): {exc}") from exc

    def fetch_repository(self) -> dict[str, object]:
        data, _ = self._request_json(f"{API_ROOT}/repos/{self.repo}")
        if not isinstance(data, dict):
            raise AuditError("Unexpected repository metadata payload")
        return data

    def fetch_latest_release_tag(self) -> str:
        url = f"{API_ROOT}/repos/{self.repo}/releases?per_page=20&page=1"
        data, _ = self._request_json(url)
        if not isinstance(data, list):
            raise AuditError("Unexpected releases payload")
        for release in data:
            if not isinstance(release, dict):
                continue
            if release.get("draft") or release.get("prerelease"):
                continue
            tag = str(release.get("tag_name") or "").strip()
            if tag:
                return tag
        return "unreleased"

    def fetch_open_documentation_issues(self) -> list[dict[str, object]]:
        query = urllib.parse.urlencode(
            {
                "state": "open",
                "labels": "documentation",
                "per_page": "100",
                "page": "1",
            }
        )
        next_url: str | None = f"{API_ROOT}/repos/{self.repo}/issues?{query}"
        issues: list[dict[str, object]] = []
        seen_numbers: set[int] = set()
        pages = 0

        while next_url is not None:
            pages += 1
            if pages > MAX_PAGES:
                raise AuditError("Exceeded maximum pagination depth while listing open issues")
            page_data, headers = self._request_json(next_url)
            if not isinstance(page_data, list):
                raise AuditError("Unexpected issues list payload")
            for item in page_data:
                if not isinstance(item, dict) or "pull_request" in item:
                    continue
                number = item.get("number")
                if not isinstance(number, int) or number in seen_numbers:
                    raise AuditError("Duplicate or invalid issue number encountered during pagination")
                seen_numbers.add(number)
                issues.append(item)
            next_url = _parse_next_link(headers.get("link", ""))

        return issues

    def create_issue(self, title: str, body: str, labels: list[str]) -> dict[str, object]:
        if not self.token:
            raise AuditError("GH_TOKEN is required to publish an audit issue")
        data, _ = self._request_json(
            f"{API_ROOT}/repos/{self.repo}/issues",
            method="POST",
            payload={"title": title, "body": body, "labels": labels},
        )
        if not isinstance(data, dict):
            raise AuditError("Unexpected create-issue response payload")
        return data


def find_existing_audit_issue(issues: list[dict[str, object]]) -> dict[str, object] | None:
    """Match any open audit issue by hidden body marker regardless of title edits."""
    for issue in issues:
        if "pull_request" in issue:
            continue
        body = str(issue.get("body") or "")
        if AUDIT_MARKER in body:
            return issue
    return None


def resolve_local_revision(repo_root: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def render_audit_issue_title(ctx: AuditContext) -> str:
    prefix = "[Pre-baseline] " if ctx.pre_baseline else ""
    return f"{prefix}Documentation drift and release-alignment audit ({ctx.audit_date})"


def render_audit_issue_body(
    ctx: AuditContext,
    *,
    repo_root: Path | None = None,
    sample_mode: bool = False,
) -> str:
    status_line = (
        f"Pre-baseline manual audit (issue #{ctx.baseline_issue} baseline reconciliation is still open)."
        if ctx.pre_baseline
        else f"Post-baseline audit (after issue #{ctx.baseline_issue} baseline reconciliation)."
    )

    surface_rows: list[str] = []
    for rel_path, description in REVIEWED_SURFACES:
        present = (repo_root / rel_path).is_file() if repo_root is not None else True
        state = "Present" if present else "Missing on reviewed revision"
        surface_rows.append(f"| `{rel_path}` | {description} | {state} |")

    if sample_mode:
        claims_block = (
            "- **Shipped in `{tag}`:** Core CLI playback, sound packs, and documented config keys verified against tag `{tag}`.\n"
            "- **Unreleased / source-only on `{branch}` (`{rev}`):** Behavior added after `{tag}` must be labeled unreleased/source-only until tagged.\n"
            "- **Unverified platform claims:** Any OS or desktop-environment behavior not backed by CI or recorded test evidence must be marked unverified."
        ).format(tag=ctx.latest_stable_tag, branch=ctx.default_branch, rev=ctx.reviewed_revision)
        drift_block = (
            "- [ ] Sample finding: Verify whether `CHANGELOG.md` Unreleased entries match commits since `{tag}` (link bounded follow-up issue if drift is confirmed)."
        ).format(tag=ctx.latest_stable_tag)
    else:
        claims_block = (
            "- **Shipped in `{tag}`:** Record commands, flags, and platform support verified in release `{tag}`.\n"
            "- **Unreleased / source-only on `{branch}` (`{rev}`):** Record default-branch changes not yet shipped in `{tag}`.\n"
            "- **Unverified platform claims:** Record any platform or desktop integration claim lacking current verification evidence."
        ).format(tag=ctx.latest_stable_tag, branch=ctx.default_branch, rev=ctx.reviewed_revision)
        drift_block = (
            "- [ ] Record confirmed documentation drift items below and link bounded follow-up issues or same-PR fixes."
        )

    lines = [
        AUDIT_MARKER,
        "",
        "## Audit metadata",
        "",
        f"- **Status:** {status_line}",
        f"- **Audit date (UTC):** {ctx.audit_date}",
        f"- **Reviewed default branch:** `{ctx.default_branch}` (`{ctx.reviewed_revision}`)",
        f"- **Latest stable release tag:** `{ctx.latest_stable_tag}`",
        "",
        "## Surface review checklist",
        "",
        "| Surface | Scope | Status |",
        "| --- | --- | --- |",
        *surface_rows,
        "- [ ] Wiki navigation and external field guide links checked against current docs and release notes.",
        "",
        "## Release-alignment classification",
        "",
        claims_block,
        "",
        "## Drift findings and bounded follow-up issues",
        "",
        drift_block,
        "",
        "## Triage and closure rules",
        "",
        "- Keep this checklist bounded to documentation and release-alignment triage.",
        "- Open separate focused issues or small PRs for confirmed drift; never edit docs or wiki pages automatically from this workflow.",
        "- Close this audit issue once triage is complete and follow-up issues are linked.",
    ]
    return "\n".join(lines) + "\n"


def run_audit(
    *,
    client: GitHubAuditClient,
    repo_root: Path,
    publish: bool,
    now: datetime | None = None,
    pre_baseline: bool = True,
) -> tuple[int, str]:
    current_time = now or datetime.now(timezone.utc)
    audit_date = current_time.strftime("%Y-%m-%d")

    repo_meta = client.fetch_repository()
    if bool(repo_meta.get("archived")) or bool(repo_meta.get("disabled")):
        return 0, f"Skipped audit: repository {client.repo} is archived or inactive."

    default_branch = str(repo_meta.get("default_branch") or "master").strip() or "master"
    open_issues = client.fetch_open_documentation_issues()
    existing = find_existing_audit_issue(open_issues)
    if existing is not None:
        number = existing.get("number")
        title = existing.get("title", "")
        return 0, f"Skipped audit: existing audit issue #{number} is already open ({title})."

    latest_tag = client.fetch_latest_release_tag()
    reviewed_revision = resolve_local_revision(repo_root)
    ctx = AuditContext(
        repo=client.repo,
        default_branch=default_branch,
        reviewed_revision=reviewed_revision,
        latest_stable_tag=latest_tag,
        audit_date=audit_date,
        pre_baseline=pre_baseline,
    )
    title = render_audit_issue_title(ctx)
    body = render_audit_issue_body(ctx, repo_root=repo_root, sample_mode=False)

    if not publish:
        return 0, f"Dry run (no issue created):\nTitle: {title}\n\n{body}"

    created = client.create_issue(title, body, AUDIT_LABELS)
    created_num = created.get("number")
    return 0, f"Created documentation drift audit issue #{created_num}: {title}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.getenv("GITHUB_REPOSITORY", DEFAULT_REPO))
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Create the GitHub issue when no open audit issue exists (default is dry-run).",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Print a deterministic sample checklist without making network calls.",
    )
    parser.add_argument(
        "--post-baseline",
        action="store_true",
        help="Omit pre-baseline warning after #219 baseline reconciliation closes.",
    )
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent

    if args.sample:
        ctx = AuditContext(
            repo=args.repo,
            default_branch="master",
            reviewed_revision=resolve_local_revision(repo_root),
            latest_stable_tag="v0.9.0",
            audit_date="2026-12-30",
            pre_baseline=not args.post_baseline,
        )
        print(f"Title: {render_audit_issue_title(ctx)}\n")
        print(render_audit_issue_body(ctx, repo_root=repo_root, sample_mode=True))
        return 0

    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
    client = GitHubAuditClient(repo=args.repo, token=token)
    try:
        code, message = run_audit(
            client=client,
            repo_root=repo_root,
            publish=args.publish,
            pre_baseline=not args.post_baseline,
        )
    except AuditError as exc:
        print(f"Audit aborted (fail-closed): {exc}", file=sys.stderr)
        return 1

    print(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
