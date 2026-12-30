#!/usr/bin/env python3
"""Offline unit tests for scripts/docs_drift_audit.py."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import docs_drift_audit as audit  # noqa: E402


class FakeAuditClient(audit.GitHubAuditClient):
    """Deterministic non-publishing test double for GitHub API calls."""

    def __init__(
        self,
        *,
        repo_meta: dict[str, object] | None = None,
        open_issues: list[dict[str, object]] | None = None,
        latest_tag: str = "v0.9.0",
        fail_on: str | None = None,
    ) -> None:
        super().__init__(repo="Muneer320/klicky", token="fake-token")
        self.repo_meta = repo_meta or {"default_branch": "master", "archived": False}
        self.open_issues = open_issues or []
        self.latest_tag = latest_tag
        self.fail_on = fail_on
        self.created_issues: list[dict[str, object]] = []

    def fetch_repository(self) -> dict[str, object]:
        if self.fail_on == "repo":
            raise audit.AuditError("simulated repository API outage")
        return self.repo_meta

    def fetch_open_documentation_issues(self) -> list[dict[str, object]]:
        if self.fail_on == "issues":
            raise audit.AuditError("simulated issues pagination outage")
        return self.open_issues

    def fetch_latest_release_tag(self) -> str:
        if self.fail_on == "releases":
            raise audit.AuditError("simulated releases API outage")
        return self.latest_tag

    def create_issue(self, title: str, body: str, labels: list[str]) -> dict[str, object]:
        if self.fail_on == "create":
            raise audit.AuditError("simulated create-issue outage")
        record = {"number": 999, "title": title, "body": body, "labels": labels}
        self.created_issues.append(record)
        return record


class DocsDriftAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parent.parent
        self.fixed_now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)

    def test_suppresses_duplicate_when_open_issue_was_renamed(self) -> None:
        renamed_issue = {
            "number": 612,
            "title": "Maintainer renamed this monthly audit issue",
            "body": f"Header\n{audit.AUDIT_MARKER}\nChecklist",
        }
        client = FakeAuditClient(open_issues=[renamed_issue])
        code, msg = audit.run_audit(
            client=client,
            repo_root=self.repo_root,
            publish=True,
            now=self.fixed_now,
        )
        self.assertEqual(code, 0)
        self.assertIn("#612", msg)
        self.assertEqual(client.created_issues, [])

    def test_pagination_collects_multiple_pages_and_detects_marker_on_page_two(self) -> None:
        class PaginatedClient(audit.GitHubAuditClient):
            def __init__(self) -> None:
                super().__init__(repo="Muneer320/klicky", token="fake")
                self.calls: list[str] = []

            def _request_json(self, url: str, *, method: str = "GET", payload=None):
                self.calls.append(url)
                if "page=1" in url:
                    return (
                        [{"number": 101, "title": "Other doc issue", "body": "no marker"}],
                        {"link": '<https://api.github.com/repos/Muneer320/klicky/issues?page=2>; rel="next"'},
                    )
                return (
                    [{"number": 202, "title": "Page 2 audit", "body": audit.AUDIT_MARKER}],
                    {},
                )

        client = PaginatedClient()
        issues = client.fetch_open_documentation_issues()
        self.assertEqual([item["number"] for item in issues], [101, 202])
        self.assertEqual(len(client.calls), 2)
        existing = audit.find_existing_audit_issue(issues)
        self.assertIsNotNone(existing)
        assert existing is not None
        self.assertEqual(existing["number"], 202)

    def test_skips_archived_repository_without_creating_issue(self) -> None:
        client = FakeAuditClient(repo_meta={"default_branch": "master", "archived": True})
        code, msg = audit.run_audit(
            client=client,
            repo_root=self.repo_root,
            publish=True,
            now=self.fixed_now,
        )
        self.assertEqual(code, 0)
        self.assertIn("archived", msg.lower())
        self.assertEqual(client.created_issues, [])

    def test_api_failures_fail_closed_without_publishing(self) -> None:
        for stage in ("repo", "issues", "releases"):
            client = FakeAuditClient(fail_on=stage)
            with self.assertRaises(audit.AuditError):
                audit.run_audit(
                    client=client,
                    repo_root=self.repo_root,
                    publish=True,
                    now=self.fixed_now,
                )
            self.assertEqual(client.created_issues, [])

    def test_sample_checklist_marks_pre_baseline_and_distinguishes_claims(self) -> None:
        ctx = audit.AuditContext(
            repo="Muneer320/klicky",
            default_branch="master",
            reviewed_revision="abc1234def56",
            latest_stable_tag="v0.9.0",
            audit_date="2026-12-30",
            pre_baseline=True,
        )
        title = audit.render_audit_issue_title(ctx)
        body = audit.render_audit_issue_body(ctx, repo_root=self.repo_root, sample_mode=True)

        self.assertTrue(title.startswith("[Pre-baseline] "))
        self.assertIn(audit.AUDIT_MARKER, body)
        self.assertIn("Shipped in `v0.9.0`", body)
        self.assertIn("Unreleased / source-only on `master`", body)
        self.assertIn("Unverified platform claims", body)
        self.assertIn("#219", body)

    def test_publish_creates_single_bounded_issue_when_none_open(self) -> None:
        client = FakeAuditClient(open_issues=[], latest_tag="v0.9.0")
        code, msg = audit.run_audit(
            client=client,
            repo_root=self.repo_root,
            publish=True,
            now=self.fixed_now,
        )
        self.assertEqual(code, 0)
        self.assertIn("#999", msg)
        self.assertEqual(len(client.created_issues), 1)
        created = client.created_issues[0]
        self.assertEqual(created["labels"], ["documentation", "planning"])
        self.assertIn(audit.AUDIT_MARKER, str(created["body"]))


if __name__ == "__main__":
    unittest.main()

