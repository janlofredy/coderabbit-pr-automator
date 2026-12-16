import os
import shutil
import tempfile
import unittest
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from config_manager import ConfigManager
from state_manager import StateManager
from github_client import GitHubClient
from web_dashboard import DashboardBackend

class TestDashboardBackend(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.test_dir, "config.json")
        self.state_path = os.path.join(self.test_dir, "automation_state.json")
        self.repos_dir = os.path.join(self.test_dir, "repos")

        self.cfg_mgr = ConfigManager(config_path=self.config_path, repos_base_dir=self.repos_dir)
        self.cfg_mgr.save_config({
            "repositories": [
                {"full_name": "owner/repo1", "enabled": True, "path": os.path.join(self.repos_dir, "owner/repo1")},
                {"full_name": "owner/repo2", "enabled": False, "path": os.path.join(self.repos_dir, "owner/repo2")}
            ],
            "poll_interval_seconds": 900,
            "max_files_limit": 100,
            "auto_approve": True,
            "service_enabled": True
        })

        self.state_mgr = StateManager(state_path=self.state_path)
        self.gh_client = MagicMock(spec=GitHubClient)
        self.gh_client.token = "test-token"
        self.gh_client.get_username.return_value = "my-test-bot"

        # Mock list_open_prs
        self.gh_client.list_open_prs.return_value = [
            {
                "number": 101,
                "title": "Add awesome feature",
                "user": {"login": "contributor_jane"},
                "base": {"ref": "main"},
                "head": {"ref": "feature-awesome", "sha": "abcdef1234567890"},
                "html_url": "https://github.com/owner/repo1/pull/101",
                "created_at": "2026-09-23T10:00:00Z",
                "updated_at": "2026-09-23T10:05:00Z"
            }
        ]
        self.gh_client.has_user_reviewed_sha.return_value = (False, None)
        self.gh_client.get_pr.return_value = {
            "number": 101,
            "title": "Add awesome feature",
            "state": "open",
            "user": {"login": "contributor_jane"},
            "base": {"ref": "main"},
            "head": {"ref": "feature-awesome", "sha": "abcdef1234567890"},
            "html_url": "https://github.com/owner/repo1/pull/101",
        }
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "has_user_reviewed": False,
            "user_review_state": None,
            "has_conflict": False,
            "mergeable_state": "clean",
        }

        self.backend = DashboardBackend(
            config_manager=self.cfg_mgr,
            state_manager=self.state_mgr,
            github_client=self.gh_client,
            auto_start_worker=False
        )

    def tearDown(self):
        self.backend._is_running = False
        self.backend._executor.shutdown(wait=True)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_annotated_status_overlay(self):
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()

        self.assertTrue(status["service_enabled"])
        self.assertEqual(len(status["repositories"]), 2)
        self.assertEqual(len(status["pull_requests"]), 1)

        pr = status["pull_requests"][0]
        self.assertEqual(pr["pr_key"], "owner/repo1#101")
        self.assertEqual(pr["author"], "contributor_jane")
        self.assertFalse(pr["is_own_pr"])
        self.assertEqual(pr["status_badge"], "PENDING_REVIEW")

    def test_status_badge_with_active_rate_limit(self):
        self.backend.refresh_pr_cache()
        pr_key = "owner/repo1#101"

        # Record a rate limit
        self.state_mgr.record_rate_limit(600, reason="Quota limit reached", pr_key=pr_key)
        self.state_mgr.record_pr_status(pr_key, {"status": "RATE_LIMITED", "attempt": 1})

        status = self.backend.get_annotated_status()
        self.assertTrue(status["rate_limited"])
        self.assertGreater(status["rate_limit_remaining_seconds"], 500)

        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "RATE_LIMITED")
        self.assertIn("Retrying in", pr["status_label"])

    def test_status_badge_approved_by_you(self):
        self.backend.refresh_pr_cache()
        pr_key = "owner/repo1#101"

        self.state_mgr.record_pr_status(pr_key, {
            "status": "COMPLETED",
            "review_outcome": "APPROVED",
            "report_file": "owner_repo1_pr101_abcdef.html"
        })

        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "APPROVED")
        self.assertEqual(pr["status_label"], "Auto Approved by You")
        self.assertEqual(pr["bot_review_outcome"], "APPROVED")
        self.assertEqual(pr["report_file"], "owner_repo1_pr101_abcdef.html")

    def test_bot_review_outcome_tracking(self):
        self.backend.refresh_pr_cache()
        pr_key = "owner/repo1#101"

        self.state_mgr.record_pr_status(pr_key, {
            "status": "COMPLETED",
            "review_outcome": "CHANGES_REQUESTED"
        })

        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["bot_review_outcome"], "CHANGES_REQUESTED")


    def test_status_badge_manually_approved(self):
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": True,
            "has_check_error": False,
            "failed_checks": [],
            "has_user_reviewed": False,
            "user_review_state": "APPROVED"
        }
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "MANUALLY_APPROVED")
        self.assertEqual(pr["status_label"], "Manually Approved by You")
        self.assertTrue(pr["has_user_manually_approved"])

    def test_status_badge_own_pr(self):
        # Configure PR where author is the bot
        self.gh_client.list_open_prs.return_value = [
            {
                "number": 102,
                "title": "Bot maintenance PR",
                "user": {"login": "my-test-bot"}, # Matches authenticated user
                "base": {"ref": "main"},
                "head": {"ref": "maint", "sha": "99998888"},
                "html_url": "https://github.com/owner/repo1/pull/102",
                "created_at": "2026-09-23T11:00:00Z",
                "updated_at": "2026-09-23T11:05:00Z"
            }
        ]
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertTrue(pr["is_own_pr"])
        self.assertEqual(pr["status_badge"], "PENDING_REVIEW")
        self.assertEqual(pr["status_label"], "Pending Review")

        # When reviewed and approved, own PR should have APPROVED status badge
        self.state_mgr.record_pr_status("owner/repo1#102", {
            "status": "COMPLETED",
            "review_outcome": "APPROVED",
            "is_own_pr": True,
            "head_sha": "99998888"
        })
        status_after_review = self.backend.get_annotated_status()
        pr_after = status_after_review["pull_requests"][0]
        self.assertTrue(pr_after["is_own_pr"])
        self.assertEqual(pr_after["status_badge"], "APPROVED")
        self.assertEqual(pr_after["bot_review_outcome"], "APPROVED")

    def test_status_badge_other_changes_requested(self):
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": True,
            "other_changes_requested_by": ["alice", "bob"],
            "other_approved_by": [],
            "has_user_reviewed": False,
            "user_review_state": None
        }
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "OTHER_CHANGES_REQUESTED")
        self.assertEqual(pr["status_label"], "Changes Requested by alice, bob")
        self.assertTrue(pr["has_other_changes_requested"])
        self.assertEqual(pr["other_changes_requested_by"], ["alice", "bob"])

    def test_other_approved_by_tracking(self):
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["reviewer1", "reviewer2"],
            "other_commented_by": ["reviewer3"],
            "has_other_commented": True,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "has_user_reviewed": False,
            "user_review_state": None
        }
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["other_approved_by"], ["reviewer1", "reviewer2"])
        self.assertEqual(pr["other_commented_by"], ["reviewer3"])
        self.assertTrue(pr["has_other_commented"])

    def test_http_endpoints(self):
        import web_dashboard
        import urllib.request
        from http.server import HTTPServer

        web_dashboard.backend = self.backend
        server = HTTPServer(("127.0.0.1", 0), web_dashboard.DashboardRequestHandler)
        port = server.server_port

        import threading
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        base_url = f"http://127.0.0.1:{port}"

        # 1. Test GET /
        with urllib.request.urlopen(f"{base_url}/") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(b"CodeRabbit PR Auto-Reviewer", resp.read())

        # 2. Test GET /api/status
        with urllib.request.urlopen(f"{base_url}/api/status") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode())
            self.assertIn("pull_requests", data)
            self.assertIn("rate_limited", data)

        # 3. Test GET /api/repos
        with urllib.request.urlopen(f"{base_url}/api/repos") as resp:
            self.assertEqual(resp.status, 200)
            repos = json.loads(resp.read().decode())
            self.assertEqual(len(repos), 2)

        # 4. Test POST /api/clear-rate-limit
        req = urllib.request.Request(f"{base_url}/api/clear-rate-limit", data=b"{}", method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            res = json.loads(resp.read().decode())
            self.assertEqual(res["status"], "cleared")

        # 5. Test POST /api/strict-approval/toggle
        req = urllib.request.Request(f"{base_url}/api/strict-approval/toggle", data=b"{}", method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            res = json.loads(resp.read().decode())
            self.assertIn("strict_approval", res)

        # 5b. Test POST /api/nitpick-mode/toggle
        req = urllib.request.Request(f"{base_url}/api/nitpick-mode/toggle", data=b"{}", method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            res = json.loads(resp.read().decode())
            self.assertIn("nitpick_mode", res)

        # 6. Test GET /api/config
        with urllib.request.urlopen(f"{base_url}/api/config") as resp:
            self.assertEqual(resp.status, 200)
            cfg_res = json.loads(resp.read().decode())
            self.assertIn("poll_interval_seconds", cfg_res)
            self.assertIn("max_files_limit", cfg_res)
            self.assertIn("auto_approve", cfg_res)
            self.assertIn("strict_approval", cfg_res)
            self.assertIn("nitpick_mode", cfg_res)

        # 8. Test GET /pr-details
        with urllib.request.urlopen(f"{base_url}/pr-details?pr_key=owner/repo1%23101") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(b"Pull Request Details & Logs", resp.read())

        # 9. Test GET /api/pr/details
        # First record a sample review log
        self.state_mgr.record_pr_log("owner/repo1#101", {
            "status": "COMPLETED",
            "review_outcome": "APPROVED",
            "retcode": 0,
            "stdout": "CodeRabbit finished review. 0 issues.",
            "stderr": "",
            "elapsed_seconds": 12.5,
            "findings": []
        })
        with urllib.request.urlopen(f"{base_url}/api/pr/details?pr_key=owner/repo1%23101") as resp:
            self.assertEqual(resp.status, 200)
            pr_data = json.loads(resp.read().decode())
            self.assertIn("pr", pr_data)
            self.assertIn("logs", pr_data)
            self.assertEqual(len(pr_data["logs"]), 1)
            self.assertEqual(pr_data["logs"][0]["stdout"], "CodeRabbit finished review. 0 issues.")

        server.shutdown()
        server.server_close()


    def test_status_badge_needs_work_minor_issues(self):
        self.backend.refresh_pr_cache()
        pr_key = "owner/repo1#101"

        self.state_mgr.record_pr_status(pr_key, {
            "status": "COMPLETED",
            "review_outcome": "NEEDS_WORK (Minor Issues Detected)",
            "minor_count": 2,
            "report_file": "report.html"
        })

        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "COMMENTS_POSTED")
        self.assertEqual(pr["status_label"], "Needs Work (Minor Issues)")

    def test_pr_sorting_base_branch_and_creation(self):
        self.gh_client.list_open_prs.return_value = [
            {"number": 1, "title": "Old Dev PR", "base": {"ref": "develop"}, "head": {"ref": "f1", "sha": "111"}, "created_at": "2026-09-20T10:00:00Z"},
            {"number": 2, "title": "New Dev PR", "base": {"ref": "develop"}, "head": {"ref": "f2", "sha": "222"}, "created_at": "2026-09-22T10:00:00Z"},
            {"number": 3, "title": "Staging PR", "base": {"ref": "staging"}, "head": {"ref": "f3", "sha": "333"}, "created_at": "2026-09-21T10:00:00Z"},
            {"number": 4, "title": "Main PR", "base": {"ref": "main"}, "head": {"ref": "f4", "sha": "444"}, "created_at": "2026-09-21T08:00:00Z"},
            {"number": 5, "title": "Feature base PR", "base": {"ref": "custom-feature"}, "head": {"ref": "f5", "sha": "555"}, "created_at": "2026-09-23T10:00:00Z"},
        ]
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr_nums = [p["number"] for p in status["pull_requests"]]
        # Expected: Main (4) -> Staging (3) -> New Dev (2) -> Old Dev (1) -> Custom (5)
        self.assertEqual(pr_nums, [4, 3, 2, 1, 5])

    def test_pr_merge_conflict(self):
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "has_conflict": True,
            "mergeable_state": "dirty",
            "has_user_reviewed": False,
            "user_review_state": None
        }
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertTrue(pr["has_conflict"])
        self.assertEqual(pr["mergeable_state"], "dirty")

    def test_queue_only_takes_when_no_rate_limit_or_forced(self):
        review_service = self.backend.review_service
        # Simulate active rate limit
        self.state_mgr.record_rate_limit(600, reason="Quota reached")

        # Enqueue non-forced PR
        review_service.enqueue_pr("owner/repo1#101", force=False)
        review_service._start_queue_worker_locked()

        queue_state = review_service.get_review_queue()
        # Should stay in pending queue and not be actively reviewing because of rate limit
        self.assertIsNone(queue_state["active"])
        self.assertEqual(len(queue_state["pending"]), 1)
        self.assertEqual(queue_state["pending"][0]["pr_key"], "owner/repo1#101")

        # Now enqueue or force a PR
        with unittest.mock.patch.object(self.backend.review_engine, "review_single_pr") as mock_review:
            mock_review.return_value = {"status": "COMPLETED"}
            review_service.enqueue_pr("owner/repo1#101", force=True)
            # Ensure background thread has finished or drain directly
            self.backend._executor.shutdown(wait=True)
            self.backend._executor = ThreadPoolExecutor(max_workers=5)
            self.backend.review_service._executor = self.backend._executor
            mock_review.assert_called_once()

    def test_rate_limited_pr_put_back_to_first_of_queue(self):
        review_service = self.backend.review_service
        # Add another PR to queue first
        review_service._review_queue.append({"pr_key": "owner/repo1#102", "force": False, "queued_at": "2026-09-23T10:00:00Z"})

        # Prepend item
        review_service._review_queue.appendleft({"pr_key": "owner/repo1#101", "force": False, "queued_at": "2026-09-23T10:01:00Z"})

        with unittest.mock.patch.object(self.backend.review_engine, "review_single_pr") as mock_review:
            # First PR gets rate limited when reviewed
            def side_effect(repo_info, pr, force=False):
                self.state_mgr.record_rate_limit(600, reason="Hit rate limit")
                return {"status": "RATE_LIMITED", "pr_key": "owner/repo1#101"}

            mock_review.side_effect = side_effect
            review_service._drain_review_queue()

        queue_state = review_service.get_review_queue()
        # Item owner/repo1#101 should be placed back at first (index 0) of the queue
        self.assertEqual(queue_state["pending"][0]["pr_key"], "owner/repo1#101")
        self.assertEqual(queue_state["pending"][1]["pr_key"], "owner/repo1#102")

    def test_scan_and_enqueue_pending(self):
        review_service = self.backend.review_service
        repo_service = self.backend.repository_service
        # Pause queue worker so item remains in pending queue to inspect
        with unittest.mock.patch.object(self.backend.review_engine, "review_single_pr"):
            with unittest.mock.patch.object(review_service, "_start_queue_worker_locked"):
                enqueued = repo_service.discover_and_enqueue_pending(self.state_mgr, force=False)
                self.assertEqual(enqueued, 1)
                review_service._init_queue_from_state()
                queue_state = review_service.get_review_queue()
                self.assertTrue(any(item["pr_key"] == "owner/repo1#101" for item in queue_state["pending"]))

    def test_scan_and_enqueue_pending_own_pr(self):
        """Verifies that self-authored PRs are automatically discovered and enqueued."""
        review_service = self.backend.review_service
        repo_service = self.backend.repository_service

        # Mock PR authored by the authenticated user
        self.gh_client.list_open_prs.return_value = [
            {
                "number": 105,
                "title": "My own PR",
                "user": {"login": "test_auth_user"},
                "base": {"ref": "main"},
                "head": {"ref": "feature-mine", "sha": "111122223333"},
                "html_url": "https://github.com/owner/repo1/pull/105",
                "created_at": "2026-09-23T10:00:00Z",
                "updated_at": "2026-09-23T10:05:00Z"
            }
        ]

        with unittest.mock.patch.object(self.backend.review_engine, "review_single_pr"):
            with unittest.mock.patch.object(review_service, "_start_queue_worker_locked"):
                enqueued = repo_service.discover_and_enqueue_pending(self.state_mgr, force=False)
                self.assertEqual(enqueued, 1)
                review_service._init_queue_from_state()
                queue_state = review_service.get_review_queue()
                self.assertTrue(any(item["pr_key"] == "owner/repo1#105" for item in queue_state["pending"]))

    def test_queue_sync_no_duplicates_or_memory_leak(self):
        """Repeated calls to _init_queue_from_state must not duplicate items or leak memory."""
        review_service = self.backend.review_service
        self.state_mgr.save_review_queue([
            {"pr_key": "owner/repo1#101", "force": False},
            {"pr_key": "owner/repo1#102", "force": False},
        ])
        # Call multiple times as background worker loop does every 10 seconds
        for _ in range(10):
            review_service._init_queue_from_state()

        queue_state = review_service.get_review_queue()
        self.assertEqual(len(queue_state["pending"]), 2)
        pr_keys = [item["pr_key"] for item in queue_state["pending"]]
        self.assertEqual(pr_keys, ["owner/repo1#101", "owner/repo1#102"])


    def test_move_queue_item_to_top(self):
        review_service = self.backend.review_service
        # Add 3 items to queue
        review_service._review_queue.append({"pr_key": "owner/repo1#101", "force": False, "queued_at": "2026-09-23T10:00:00Z"})
        review_service._review_queue.append({"pr_key": "owner/repo1#102", "force": False, "queued_at": "2026-09-23T10:01:00Z"})
        review_service._review_queue.append({"pr_key": "owner/repo1#103", "force": False, "queued_at": "2026-09-23T10:02:00Z"})

        with unittest.mock.patch.object(review_service, "_start_queue_worker_locked"):
            # Move last item to top
            success = review_service.move_queue_item_to_top("owner/repo1#103")
            self.assertTrue(success)

            queue = review_service.get_review_queue()
            self.assertEqual(queue["pending"][0]["pr_key"], "owner/repo1#103")
            self.assertEqual(queue["pending"][1]["pr_key"], "owner/repo1#101")
            self.assertEqual(queue["pending"][2]["pr_key"], "owner/repo1#102")

            # Moving non-existent item returns False
            self.assertFalse(review_service.move_queue_item_to_top("nonexistent#999"))

            # Moving already top item returns True
            self.assertTrue(review_service.move_queue_item_to_top("owner/repo1#103"))


    def test_coderabbit_accounts_status_and_testing(self):
        # Configure test accounts
        self.cfg_mgr.add_coderabbit_account({
            "name": "Account API",
            "type": "api_key",
            "api_key": "cr-testkey123",
            "region": "us"
        })

        status = self.backend.get_annotated_status()
        self.assertIn("coderabbit_accounts", status)
        self.assertEqual(len(status["coderabbit_accounts"]), 1)
        acc = status["coderabbit_accounts"][0]
        self.assertEqual(acc["name"], "Account API")
        self.assertIn("cr-t...y123", acc["api_key_masked"])

        # Test auth tester method
        with unittest.mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = unittest.mock.MagicMock(
                returncode=0,
                stdout='{"type":"status","phase":"auth","status":"authenticated","authenticated":true}'
            )
            res = self.backend.test_coderabbit_account_auth(acc)
            self.assertTrue(res["authenticated"])
            self.assertEqual(res["status"], "authenticated")

    def test_account_history_api_and_clear(self):
        import web_dashboard
        import urllib.request
        from http.server import HTTPServer

        acc = self.cfg_mgr.add_coderabbit_account({
            "name": "Account Hist Test",
            "type": "api_key",
            "api_key": "cr-hist-key",
            "region": "us"
        })
        acc_id = acc["id"]

        # Record history for this account
        self.state_mgr.record_account_log(acc_id, {
            "pr_key": "owner/repo1#101",
            "title": "PR 101",
            "status": "COMPLETED",
            "review_outcome": "APPROVE",
            "elapsed_seconds": 14.2
        })

        # Start temporary HTTP server to test endpoints
        web_dashboard.backend = self.backend
        server = HTTPServer(("127.0.0.1", 0), web_dashboard.DashboardRequestHandler)
        port = server.server_port
        import threading
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        base_url = f"http://127.0.0.1:{port}"

        try:
            # 1. GET /api/coderabbit-accounts: returns Default CLI + custom accounts
            with urllib.request.urlopen(f"{base_url}/api/coderabbit-accounts") as resp:
                self.assertEqual(resp.status, 200)
                accounts_res = json.loads(resp.read().decode())
                self.assertGreaterEqual(len(accounts_res), 2)
                # First account is Default (Global CLI)
                self.assertEqual(accounts_res[0]["id"], "default")
                self.assertTrue(accounts_res[0]["is_default"])
                # Custom account is present with review_count
                custom_acc = next((a for a in accounts_res if a["id"] == acc_id), None)
                self.assertIsNotNone(custom_acc)
                self.assertEqual(custom_acc["review_count"], 1)

            # 2. GET /api/coderabbit-accounts/history?account_id=...
            with urllib.request.urlopen(f"{base_url}/api/coderabbit-accounts/history?account_id={acc_id}") as resp:
                self.assertEqual(resp.status, 200)
                hist_res = json.loads(resp.read().decode())
                self.assertEqual(hist_res["account_id"], acc_id)
                self.assertEqual(hist_res["metrics"]["total_reviews"], 1)
                self.assertEqual(hist_res["metrics"]["approved_count"], 1)
                self.assertEqual(len(hist_res["logs"]), 1)
                self.assertEqual(hist_res["logs"][0]["pr_key"], "owner/repo1#101")

            # 3. POST /api/coderabbit-accounts/clear-history
            req = urllib.request.Request(
                f"{base_url}/api/coderabbit-accounts/clear-history",
                data=json.dumps({"id": acc_id}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST"
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                clear_res = json.loads(resp.read().decode())
                self.assertEqual(clear_res["status"], "history_cleared")

            # 4. GET history again: should now be empty
            with urllib.request.urlopen(f"{base_url}/api/coderabbit-accounts/history?account_id={acc_id}") as resp:
                self.assertEqual(resp.status, 200)
                hist_after = json.loads(resp.read().decode())
                self.assertEqual(hist_after["metrics"]["total_reviews"], 0)
                self.assertEqual(len(hist_after["logs"]), 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_decoupled_queue_review_execution(self):
        """Verify that ReviewManagementService drains the queue using only the queue job without repo service cache."""
        review_service = self.backend.review_service
        # Enqueue a self-contained PR job
        job = {
            "pr_key": "owner/repo1#101",
            "repo": "owner/repo1",
            "number": 101,
            "head_sha": "abcdef1234567890",
            "force": True,
            "queued_at": "2026-09-30T10:00:00Z"
        }
        self.state_mgr.enqueue_review_job(job)
        review_service._init_queue_from_state()

        # Clear repo cache completely to ensure consumer does not rely on it
        self.backend.repository_service._cached_prs = []

        with unittest.mock.patch.object(self.backend.review_engine, "review_single_pr") as mock_review:
            mock_review.return_value = {"status": "COMPLETED"}
            review_service._drain_review_queue()
            mock_review.assert_called_once()
            # Verify passed repo_info and full_pr
            call_repo_info, call_pr = mock_review.call_args[0][0], mock_review.call_args[0][1]
            self.assertEqual(call_repo_info["full_name"], "owner/repo1")
            self.assertEqual(call_pr["number"], 101)

    def test_status_badge_github_commented_review(self):
        """Verify that when GitHub has a COMMENT review by the bot, the badge reflects COMMENTS_POSTED instead of PENDING_REVIEW."""
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "has_user_reviewed": True,
            "user_review_state": "COMMENTED"
        }
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "COMMENTS_POSTED")
        self.assertEqual(pr["status_label"], "Comments Posted")

    def test_status_badge_queued(self):
        """Verify that when a PR is in the review queue, its badge shows QUEUED instead of PENDING_REVIEW."""
        self.state_mgr.enqueue_review_job({"pr_key": "owner/repo1#101", "force": False})
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "QUEUED")
        self.assertEqual(pr["status_label"], "Queued for Review")

    def test_delta_caching_skips_redundant_summary_fetch(self):
        """Verify that when a PR's SHA and updated_at have not changed, get_pr_review_summary is not re-invoked."""
        repo_service = self.backend.repository_service
        self.gh_client.get_pr_review_summary.reset_mock()

        # First refresh: caches the PR and calls get_pr_review_summary once
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

        # Second refresh: same SHA and updated_at, should reuse cache and NOT call get_pr_review_summary again
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

    def test_delta_caching_invalidates_on_new_sha_or_updated_at(self):
        """Verify that if head_sha or updated_at changes, get_pr_review_summary is called again."""
        repo_service = self.backend.repository_service
        self.gh_client.get_pr_review_summary.reset_mock()

        # First refresh
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

        # Simulate a new commit pushed to the PR
        self.gh_client.list_open_prs.return_value = [
            {
                "number": 101,
                "title": "Add awesome feature",
                "user": {"login": "contributor_jane"},
                "base": {"ref": "main"},
                "head": {"ref": "feature-awesome", "sha": "new_commit_sha_999"},
                "html_url": "https://github.com/owner/repo1/pull/101",
                "created_at": "2026-09-23T10:00:00Z",
                "updated_at": "2026-09-23T10:15:00Z"
            }
        ]

        # Second refresh: SHA and updated_at changed, must call get_pr_review_summary
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 2)

    def test_delta_caching_refreshes_when_checks_ongoing(self):
        """Verify that when checks are ONGOING, delta caching does not suppress refresh so check completion can be detected."""
        repo_service = self.backend.repository_service
        self.gh_client.get_pr_review_summary.reset_mock()
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "has_user_reviewed": False,
            "user_review_state": None,
            "checks_status": "ONGOING",
            "has_check_error": False,
            "failed_checks": []
        }

        # First refresh: caches PR with ONGOING checks
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

        # Second refresh with same SHA and updated_at: should re-fetch because checks were ONGOING
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 2)

    def test_checks_status_in_annotated_status(self):
        """Verify checks_status is populated and returned in get_annotated_status."""
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "has_user_reviewed": False,
            "user_review_state": None,
            "checks_status": "PASSED",
            "has_check_error": False,
            "failed_checks": []
        }
        self.backend.repository_service.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr.get("checks_status"), "PASSED")

    def test_github_client_check_runs_summary_states(self):
        """Test GitHubClient.get_check_runs_summary for PASSED, ONGOING, and FAILED states."""
        client = GitHubClient(token="dummy-token")
        
        # 1. Failed check runs
        client._request = MagicMock(return_value={
            "check_runs": [
                {"name": "build", "status": "completed", "conclusion": "failure"},
                {"name": "lint", "status": "completed", "conclusion": "success"}
            ]
        })
        res_failed = client.get_check_runs_summary("owner", "repo", "sha123")
        self.assertEqual(res_failed["checks_status"], "FAILED")
        self.assertTrue(res_failed["has_check_error"])
        self.assertIn("build", res_failed["failed_checks"])

        # 2. Ongoing check runs
        client._request = MagicMock(return_value={
            "check_runs": [
                {"name": "test", "status": "in_progress", "conclusion": None},
                {"name": "lint", "status": "completed", "conclusion": "success"}
            ]
        })
        res_ongoing = client.get_check_runs_summary("owner", "repo", "sha123")
        self.assertEqual(res_ongoing["checks_status"], "ONGOING")
        self.assertFalse(res_ongoing["has_check_error"])

        # 3. Passed check runs
        client._request = MagicMock(return_value={
            "check_runs": [
                {"name": "test", "status": "completed", "conclusion": "success"},
                {"name": "lint", "status": "completed", "conclusion": "success"}
            ]
        })
        res_passed = client.get_check_runs_summary("owner", "repo", "sha123")
        self.assertEqual(res_passed["checks_status"], "PASSED")
        self.assertFalse(res_passed["has_check_error"])

        # 4. Fallback to commit status API when no check runs
        def fake_request(method, endpoint):
            if "check-runs" in endpoint:
                return {"check_runs": []}
            if "status" in endpoint:
                return {"statuses": [{"context": "ci/circleci", "state": "success"}]}
            return {}

        client._request = MagicMock(side_effect=fake_request)
        res_status_passed = client.get_check_runs_summary("owner", "repo", "sha123")
        self.assertEqual(res_status_passed["checks_status"], "PASSED")

        # 5. No checks at all
        client._request = MagicMock(return_value={})
        res_none = client.get_check_runs_summary("owner", "repo", "sha123")
        self.assertIsNone(res_none["checks_status"])
        self.assertFalse(res_none["has_check_error"])

    def test_dashboard_and_pr_details_contain_checks_status_pills(self):
        """Verify dashboard.html and pr_details.html contain Checks Passed, Checks Ongoing, Checks Failed pill logic."""
        with open("dashboard.html", "r", encoding="utf-8") as f:
            dash_html = f.read()
        self.assertIn("Checks Passed", dash_html)
        self.assertIn("Checks Ongoing", dash_html)
        self.assertIn("Checks Failed", dash_html)

        with open("pr_details.html", "r", encoding="utf-8") as f:
            details_html = f.read()
        self.assertIn("Checks Passed", details_html)
        self.assertIn("Checks Ongoing", details_html)
        self.assertIn("Checks Failed", details_html)

    def test_ready_to_merge_calculation(self):
        """Verify ready_to_merge triggers when total_approvals >= 2 and all checks/conflicts are clear."""
        # Case 1: 2 approvals (bot auto approval + other reviewer), checks passed, no conflict -> READY TO MERGE
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["senior-bot2"],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": True,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "has_user_reviewed": True,
            "user_review_state": "APPROVED"
        }
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 2)
        self.assertTrue(pr["ready_to_merge"])

        # Case 2: Only 1 approval -> NOT ready to merge
        self.backend.repository_service._cached_prs = []
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["senior-bot2"],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "has_user_reviewed": False,
            "user_review_state": None
        }
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 1)
        self.assertFalse(pr["ready_to_merge"])

        # Case 3: 2 approvals but checks ONGOING -> NOT ready to merge
        self.backend.repository_service._cached_prs = []
        self.gh_client.get_pr_review_summary.return_value["has_user_auto_approved"] = True
        self.gh_client.get_pr_review_summary.return_value["checks_status"] = "ONGOING"
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 2)
        self.assertFalse(pr["ready_to_merge"])

        # Case 4: 2 approvals but merge conflict -> NOT ready to merge
        self.backend.repository_service._cached_prs = []
        self.gh_client.get_pr_review_summary.return_value["checks_status"] = "PASSED"
        self.gh_client.get_pr_review_summary.return_value["has_conflict"] = True
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertFalse(pr["ready_to_merge"])

        # Case 5: 2 approvals and changes requested -> STILL ready to merge
        self.backend.repository_service._cached_prs = []
        self.gh_client.get_pr_review_summary.return_value["has_conflict"] = False
        self.gh_client.get_pr_review_summary.return_value["has_other_changes_requested"] = True
        self.gh_client.get_pr_review_summary.return_value["other_changes_requested_by"] = ["tech-lead"]
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertTrue(pr["ready_to_merge"])

        # Case 5b: 2 other distinct approvals and bot outcome CHANGES_REQUESTED -> STILL ready to merge
        self.backend.repository_service._cached_prs = []
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["senior-bot2", "tech-lead"],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "has_user_reviewed": True,
            "user_review_state": "CHANGES_REQUESTED"
        }
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 2)
        self.assertTrue(pr["ready_to_merge"])

        # Case 6: Bot auto approved AND manually approved from same account -> 1 approval (user account is the bot)
        self.backend.repository_service._cached_prs = []
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": True,
            "has_user_manually_approved": True,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "has_user_reviewed": True,
            "user_review_state": "APPROVED"
        }
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 1)
        self.assertFalse(pr["ready_to_merge"])

    def test_ready_to_merge_with_stacked_prs(self):
        """Verify ready_to_merge blocks stacked PRs whose parent is still open."""
        self.backend.repository_service._cached_prs = [
            {
                "pr_key": "owner/repo#10",
                "repo": "owner/repo",
                "number": 10,
                "title": "Backend Base",
                "author": "alice",
                "base_ref": "main",
                "head_ref": "feat-backend",
                "has_conflict": False,
                "mergeable_state": "clean",
                "checks_status": "PASSED",
                "has_check_error": False,
                "has_other_changes_requested": False,
                "other_approved_by": ["reviewer1"],
                "has_user_auto_approved": True,
            },
            {
                "pr_key": "owner/repo#11",
                "repo": "owner/repo",
                "number": 11,
                "title": "Frontend (Stacked on Backend)",
                "author": "bob",
                "base_ref": "feat-backend",
                "head_ref": "feat-frontend",
                "has_conflict": False,
                "mergeable_state": "clean",
                "checks_status": "PASSED",
                "has_check_error": False,
                "has_other_changes_requested": False,
                "other_approved_by": ["reviewer2"],
                "has_user_auto_approved": True,
            }
        ]

        status = self.backend.get_annotated_status()
        prs = status["pull_requests"]
        p10 = next(p for p in prs if p["number"] == 10)
        p11 = next(p for p in prs if p["number"] == 11)

        # Parent PR 10: Root of stack, ready to merge
        self.assertTrue(p10["is_stacked"])
        self.assertTrue(p10["is_stack_root"])
        self.assertFalse(p10["is_stack_blocked"])
        self.assertTrue(p10["ready_to_merge"])
        self.assertEqual(p10["stack_mergeable_to"], 2)
        self.assertEqual(p10["stack_mergeable_label"], "Can be stacked merged to 2/2 stack")

        # Child PR 11: Stacked on #10, also ready in sequence!
        self.assertTrue(p11["is_stacked"])
        self.assertFalse(p11["is_stack_root"])
        self.assertFalse(p11["is_stack_blocked"])
        self.assertEqual(p11["stack_parent_number"], 10)
        self.assertTrue(p11["local_ready_to_merge"])
        self.assertTrue(p11["ready_to_merge"])
        self.assertFalse(p11["ready_to_merge_blocked_by_stack"])
        self.assertEqual(p11["stack_mergeable_to"], 2)
        self.assertEqual(p11["stack_mergeable_label"], "Can be stacked merged to 2/2 stack")

    def test_author_text_approval_detection(self):
        """Verify author in-text approval (LGTM, approved, etc.) counts as approval."""
        client = GitHubClient(token="fake")

        # Mock reviews
        client.get_reviews_for_pr = MagicMock(return_value=[])

        # Mock comments: author writes "LGTM, ready to merge!"
        client.get_comments_for_pr = MagicMock(return_value=[
            {
                "user": {"login": "dev_author"},
                "body": "Thanks for the review, LGTM ready to merge!"
            },
            {
                "user": {"login": "peer_reviewer"},
                "body": "Checking line 45"
            }
        ])
        client.get_check_runs_summary = MagicMock(return_value={"has_check_error": False, "failed_checks": [], "checks_status": "PASSED"})
        client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": False, "mergeable_state": "clean"})

        summary = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=1,
            commit_sha="sha123",
            auth_user="bot_account",
            pr_author="dev_author"
        )
        self.assertTrue(summary["author_approved_in_text"])
        self.assertIn("dev_author", summary["other_approved_by"])
        self.assertNotIn("dev_author", summary["other_commented_by"])
        self.assertIn("peer_reviewer", summary["other_commented_by"])

        # Non-approval comment from author
        client.get_comments_for_pr = MagicMock(return_value=[
            {
                "user": {"login": "dev_author"},
                "body": "I pushed an update to the styles."
            }
        ])
        summary_regular = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=1,
            commit_sha="sha123",
            auth_user="bot_account",
            pr_author="dev_author"
        )
        self.assertFalse(summary_regular["author_approved_in_text"])
        self.assertNotIn("dev_author", summary_regular["other_approved_by"])
        self.assertNotIn("dev_author", summary_regular["other_commented_by"])
        self.assertFalse(summary_regular["has_other_commented"])

    def test_developer_reply_to_comment_not_treated_as_review(self):
        """Verify that a developer's reply to a comment is not treated as a review or reviewer comment."""
        client = GitHubClient(token="fake")

        # Developer (author) replies to an inline comment thread; GitHub creates a COMMENTED review
        client.get_reviews_for_pr = MagicMock(return_value=[
            {
                "id": 201,
                "user": {"login": "developer_author"},
                "state": "COMMENTED",
                "body": "Fixed in latest commit, thanks!",
                "commit_id": "sha123"
            }
        ])
        # Developer also comments in PR conversation
        client.get_comments_for_pr = MagicMock(return_value=[
            {
                "user": {"login": "developer_author"},
                "body": "Updated the implementation as discussed."
            }
        ])
        client.get_check_runs_summary = MagicMock(return_value={"has_check_error": False, "failed_checks": [], "checks_status": "PASSED"})
        client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": False, "mergeable_state": "clean"})

        summary = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=10,
            commit_sha="sha123",
            auth_user="bot_account",
            pr_author="developer_author"
        )

        # Developer's replies must not be treated as a review or reviewer comment
        self.assertNotIn("developer_author", summary["other_commented_by"])
        self.assertNotIn("developer_author", summary["other_approved_by"])
        self.assertFalse(summary["has_other_commented"])
        self.assertFalse(summary["has_other_changes_requested"])
        self.assertFalse(summary["has_user_reviewed"])

    def test_manual_user_comment_reply_not_treated_as_coderabbit_review(self):
        """Verify that a manual reply from the authenticated bot account is not treated as an automated review."""
        client = GitHubClient(token="fake")

        # Authenticated account manually replies to an inline comment thread (no CodeRabbit signature)
        client.get_reviews_for_pr = MagicMock(return_value=[
            {
                "id": 202,
                "user": {"login": "bot_account"},
                "state": "COMMENTED",
                "body": "Good point, looks reasonable.",
                "commit_id": "sha123"
            }
        ])
        client.get_comments_for_pr = MagicMock(return_value=[])
        client.get_check_runs_summary = MagicMock(return_value={"has_check_error": False, "failed_checks": [], "checks_status": "PASSED"})
        client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": False, "mergeable_state": "clean"})

        summary = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=10,
            commit_sha="sha123",
            auth_user="bot_account",
            pr_author="developer_author"
        )

        self.assertFalse(summary["has_user_reviewed"])
        self.assertIsNone(summary["user_review_state"])
        self.assertFalse(summary["has_user_auto_approved"])

    def test_dashboard_and_pr_details_ready_to_merge_banner(self):
        """Verify dashboard.html and pr_details.html contain READY TO MERGE banner styles and elements."""
        with open("dashboard.html", "r", encoding="utf-8") as f:
            dash_html = f.read()
        self.assertIn("ready-to-merge-banner", dash_html)
        self.assertIn("READY TO MERGE", dash_html)

        with open("pr_details.html", "r", encoding="utf-8") as f:
            details_html = f.read()
        self.assertIn("ready-to-merge-banner", details_html)
        self.assertIn("ready-to-merge-container", details_html)
        self.assertIn("READY TO MERGE", details_html)

    def test_bot_approved_when_latest_history_approved_even_with_other_changes_requested(self):
        """Verify that when the latest review run approved, bot_review_outcome is APPROVED even if other reviewers requested changes."""
        pr_key = "owner/repo1#101"
        self.state_mgr.record_pr_log(pr_key, {
            "status": "COMPLETED",
            "review_outcome": "APPROVED",
            "head_sha": "abcdef1234567890"
        })
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": True,
            "other_changes_requested_by": ["lead-dev"],
            "other_approved_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": True,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "has_user_reviewed": True,
            "user_review_state": "APPROVED"
        }
        self.backend.repository_service._cached_prs = []
        self.backend.refresh_pr_cache()
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]

        # Bot review outcome must be APPROVED
        self.assertEqual(pr["bot_review_outcome"], "APPROVED")

        # HTML must not map OTHER_CHANGES_REQUESTED to Bot Changes Requested
        with open("dashboard.html", "r", encoding="utf-8") as f:
            dash_html = f.read()
        self.assertNotIn("pr.status_badge === 'OTHER_CHANGES_REQUESTED'", dash_html)

        with open("pr_details.html", "r", encoding="utf-8") as f:
            details_html = f.read()
        self.assertNotIn("pr.status_badge === 'OTHER_CHANGES_REQUESTED'", details_html)

    def test_outdated_review_tracking(self):
        """Verify reviews on older commit SHAs are identified in outdated_approvals_by and outdated_changes_requested_by."""
        client = GitHubClient(token="fake")

        # Mock reviews: reviewer1 approved old commit sha_old, reviewer2 approved sha_current, reviewer3 requested changes on sha_old
        client.get_reviews_for_pr = MagicMock(return_value=[
            {"user": {"login": "reviewer1"}, "state": "APPROVED", "commit_id": "sha_old_111", "body": "looks fine"},
            {"user": {"login": "reviewer2"}, "state": "APPROVED", "commit_id": "sha_current_222", "body": "great"},
            {"user": {"login": "reviewer3"}, "state": "CHANGES_REQUESTED", "commit_id": "sha_old_111", "body": "needs fix"}
        ])
        client.get_comments_for_pr = MagicMock(return_value=[])
        client.get_check_runs_summary = MagicMock(return_value={"has_check_error": False, "failed_checks": [], "checks_status": "PASSED"})
        client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": False, "mergeable_state": "clean"})

        summary = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=1,
            commit_sha="sha_current_222",
            auth_user="bot_account"
        )
        self.assertIn("reviewer1", summary["other_approved_by"])
        self.assertIn("reviewer2", summary["other_approved_by"])
        self.assertIn("reviewer1", summary["outdated_approvals_by"])
        self.assertNotIn("reviewer2", summary["outdated_approvals_by"])
        self.assertIn("reviewer3", summary["outdated_changes_requested_by"])

    def test_outdated_approvals_do_not_count_towards_ready_to_merge(self):
        """Verify that an outdated approval does NOT count towards the 2+ approvals threshold for READY TO MERGE."""
        # Bot auto approved + reviewer1 approved on current SHA -> 2 approvals -> READY TO MERGE
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["reviewer1"],
            "outdated_approvals_by": [],
            "outdated_changes_requested_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": True,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "has_user_reviewed": True,
            "user_review_state": "APPROVED"
        }
        self.backend.repository_service._cached_prs = []
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 2)
        self.assertTrue(pr["ready_to_merge"])

        # Now mark reviewer1's approval as outdated -> only 1 approval remains -> NOT ready to merge
        self.gh_client.get_pr_review_summary.return_value["outdated_approvals_by"] = ["reviewer1"]
        self.backend.repository_service._cached_prs = []
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 1)
        self.assertFalse(pr["ready_to_merge"])

    def test_html_contains_outdated_emoji_and_labels(self):
        """Verify dashboard.html and pr_details.html render the (⏳ Outdated) tag for outdated reviews."""
        with open("dashboard.html", "r", encoding="utf-8") as f:
            dash_html = f.read()
        self.assertIn("(⏳ Outdated)", dash_html)
        self.assertIn("outdated_approvals_by", dash_html)

        with open("pr_details.html", "r", encoding="utf-8") as f:
            details_html = f.read()
        self.assertIn("(⏳ Outdated)", details_html)
        self.assertIn("outdated_approvals_by", details_html)
        self.assertIn("isOutdated", details_html)

    @patch("time.sleep", return_value=None)
    def test_get_pr_mergeable_status_retries_on_unknown(self, mock_sleep):
        """GitHub computes mergeability asynchronously; verify client retries when mergeable is None."""
        client = GitHubClient(token="fake")
        client.get_pr = MagicMock(side_effect=[
            {"mergeable": None, "mergeable_state": "unknown"},
            {"mergeable": False, "mergeable_state": "dirty"}
        ])

        status = client.get_pr_mergeable_status("owner", "repo", 42, max_retries=2)
        self.assertTrue(status["has_conflict"])
        self.assertEqual(status["mergeable_state"], "dirty")
        self.assertEqual(client.get_pr.call_count, 2)
        self.assertTrue(mock_sleep.called)

    def test_delta_cache_invalidates_on_unknown_mergeable_state(self):
        """Verify delta caching re-checks GitHub when mergeable_state was 'unknown'."""
        repo_service = self.backend.repository_service
        self.gh_client.list_open_prs.return_value = [{
            "number": 1,
            "title": "PR 1",
            "user": {"login": "dev"},
            "head": {"sha": "sha_111", "ref": "feature"},
            "base": {"sha": "base_000", "ref": "main"},
            "updated_at": "2026-10-28T00:00:00Z"
        }]

        # First run: returns unknown mergeable state
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "outdated_approvals_by": [],
            "outdated_changes_requested_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "mergeable_state": "unknown",
            "has_user_reviewed": False,
            "user_review_state": None
        }
        repo_service._cached_prs = []
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

        # Second run: mergeable_state was unknown, so delta cache MUST NOT reuse stale entry
        self.gh_client.get_pr_review_summary.return_value["has_conflict"] = True
        self.gh_client.get_pr_review_summary.return_value["mergeable_state"] = "dirty"
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 2)

        cached = repo_service.get_cached_prs()[0]
        self.assertTrue(cached["has_conflict"])
        self.assertEqual(cached["mergeable_state"], "dirty")

    def test_delta_cache_invalidates_on_base_sha_change(self):
        """Verify delta caching re-checks GitHub when base branch advances (which can cause merge conflicts)."""
        repo_service = self.backend.repository_service
        self.gh_client.list_open_prs.return_value = [{
            "number": 1,
            "title": "PR 1",
            "user": {"login": "dev"},
            "head": {"sha": "sha_111", "ref": "feature"},
            "base": {"sha": "base_000", "ref": "main"},
            "updated_at": "2026-10-28T00:00:00Z"
        }]

        # First run: Clean PR against base_000
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "outdated_approvals_by": [],
            "outdated_changes_requested_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "mergeable_state": "clean",
            "has_user_reviewed": False,
            "user_review_state": None
        }
        repo_service._cached_prs = []
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

        # Base branch advances (main merged another commit, base_sha becomes base_111)
        self.gh_client.list_open_prs.return_value = [{
            "number": 1,
            "title": "PR 1",
            "user": {"login": "dev"},
            "head": {"sha": "sha_111", "ref": "feature"},
            "base": {"sha": "base_111", "ref": "main"},
            "updated_at": "2026-10-28T00:00:00Z"
        }]
        self.gh_client.get_pr_review_summary.return_value["has_conflict"] = True
        self.gh_client.get_pr_review_summary.return_value["mergeable_state"] = "dirty"
        repo_service.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 2)

        cached = repo_service.get_cached_prs()[0]
        self.assertTrue(cached["has_conflict"])
        self.assertEqual(cached["mergeable_state"], "dirty")

    def test_html_renders_merge_conflict_pill(self):
        """Verify dashboard.html and pr_details.html render the ⚠️ Merge Conflict badge."""
        with open("dashboard.html", "r", encoding="utf-8") as f:
            dash_html = f.read()
        self.assertIn("⚠️ Merge Conflict", dash_html)
        self.assertIn("pr.has_conflict", dash_html)
        self.assertIn("mergeState === 'dirty'", dash_html)
        self.assertIn("⏳ Checking Conflicts", dash_html)

        with open("pr_details.html", "r", encoding="utf-8") as f:
            details_html = f.read()
        self.assertIn("⚠️ Merge Conflict", details_html)
        self.assertIn("pr.has_conflict", details_html)
        self.assertIn("mergeState === 'dirty'", details_html)
        self.assertIn("⏳ Checking Conflicts", details_html)

    def test_github_client_get_branch(self):
        """Verify get_branch queries the proper GitHub API URL with URL encoding."""
        client = GitHubClient(token="fake")
        client._request = MagicMock(return_value={"commit": {"sha": "tip_sha_123"}})

        data = client.get_branch("owner", "repo", "feature/awesome")
        client._request.assert_called_with("GET", "/repos/owner/repo/branches/feature%2Fawesome")
        self.assertEqual(data["commit"]["sha"], "tip_sha_123")

    def test_merge_of_another_pr_invalidates_cache_via_base_tip(self):
        """When another PR is merged into main, main's tip advances.
        Verify other PRs (whose updated_at and base.sha did not change) have their cache invalidated,
        detecting the new merge conflict and removing READY TO MERGE.
        """
        repo_service = self.backend.repository_service

        # Base branch initially at tip commit base_tip_v1
        self.gh_client.get_branch.return_value = {"commit": {"sha": "base_tip_v1"}}
        self.gh_client.list_open_prs.return_value = [{
            "number": 1,
            "title": "PR 1 (Ready to Merge)",
            "user": {"login": "dev1"},
            "head": {"sha": "head_sha_1", "ref": "feature-1"},
            "base": {"sha": "base_snapshot_old", "ref": "main"},
            "updated_at": "2026-11-02T10:00:00Z"
        }]

        # PR 1 initially clean with 2 approvals -> READY TO MERGE
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["senior-bot2"],
            "outdated_approvals_by": [],
            "outdated_changes_requested_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": True,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "mergeable_state": "clean",
            "has_user_reviewed": True,
            "user_review_state": "APPROVED"
        }
        repo_service._cached_prs = []
        self.backend.refresh_pr_cache()
        pr = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertEqual(pr["total_approvals"], 2)
        self.assertFalse(pr["has_conflict"])
        self.assertTrue(pr["ready_to_merge"])
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 1)

        # Another PR is now merged into main!
        # Notice: GitHub API list_open_prs DOES NOT change PR 1's updated_at or base.sha!
        # But get_branch returns the NEW tip of main: base_tip_v2
        self.gh_client.get_branch.return_value = {"commit": {"sha": "base_tip_v2"}}
        # And GitHub now reports PR 1 has a merge conflict
        self.gh_client.get_pr_review_summary.return_value["has_conflict"] = True
        self.gh_client.get_pr_review_summary.return_value["mergeable_state"] = "dirty"

        self.backend.refresh_pr_cache()
        self.assertEqual(self.gh_client.get_pr_review_summary.call_count, 2)

        pr_after_merge = self.backend.get_annotated_status()["pull_requests"][0]
        self.assertTrue(pr_after_merge["has_conflict"])
        self.assertEqual(pr_after_merge["mergeable_state"], "dirty")
        # Ready to merge MUST BE FALSE when conflict occurs
        self.assertFalse(pr_after_merge["ready_to_merge"])

    def test_pr_details_live_refreshes_unknown_mergeable_state(self):
        """When get_pr_details is called on a PR with unknown mergeable state, it live-checks."""
        self.gh_client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": True, "mergeable_state": "dirty"})
        self.backend.repository_service._cached_prs = [{
            "pr_key": "owner/repo1#101",
            "repo": "owner/repo1",
            "number": 101,
            "title": "PR 101",
            "author": "author",
            "base_ref": "main",
            "head_ref": "feature",
            "head_sha": "sha123",
            "status_badge": "PENDING_REVIEW",
            "mergeable_state": "unknown",
            "has_conflict": False,
            "ready_to_merge": True
        }]

        details = self.backend.get_pr_details("owner/repo1#101")
        self.assertIsNotNone(details)
        pr = details["pr"]
        self.assertTrue(pr["has_conflict"])
        self.assertEqual(pr["mergeable_state"], "dirty")
        self.assertFalse(pr["ready_to_merge"])
        self.gh_client.get_pr_mergeable_status.assert_called_with("owner", "repo1", 101)

    def test_multi_repo_many_prs_does_not_deadlock(self):
        """Verify multiple enabled repos with many PRs execute concurrently without deadlocking."""
        self.cfg_mgr.save_config({
            "repositories": [
                {"full_name": "owner/repo1", "enabled": True},
                {"full_name": "owner/repo2", "enabled": True},
                {"full_name": "owner/repo3", "enabled": True},
            ],
            "service_enabled": True
        })

        def fake_list_prs(owner, repo):
            return [
                {
                    "number": i,
                    "title": f"PR {repo} #{i}",
                    "user": {"login": f"dev_{i}"},
                    "base": {"ref": "main", "sha": "base_sha"},
                    "head": {"ref": f"feat_{i}", "sha": f"head_{i}"},
                    "html_url": f"https://github.com/{owner}/{repo}/pull/{i}",
                    "created_at": "2026-11-01T00:00:00Z",
                    "updated_at": f"2026-11-01T00:{i:02d}:00Z"
                }
                for i in range(1, 11)
            ]

        self.gh_client.list_open_prs.side_effect = fake_list_prs
        self.gh_client.get_pr_review_summary.return_value = {
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": [],
            "outdated_approvals_by": [],
            "outdated_changes_requested_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": False,
            "mergeable_state": "clean",
            "has_user_reviewed": False,
            "user_review_state": None
        }

        self.backend.repository_service._cached_prs = []
        self.backend.refresh_pr_cache()

        status = self.backend.get_annotated_status()
        prs = status["pull_requests"]
        # 3 repos * 10 PRs = 30 PRs total
        self.assertEqual(len(prs), 30)
        repos_found = {p["repo"] for p in prs}
        self.assertEqual(repos_found, {"owner/repo1", "owner/repo2", "owner/repo3"})

    def test_cache_preserves_other_repo_when_one_repo_fails(self):
        """When one repository encounters an error (e.g. rate limit), other repos and previous cache are preserved."""
        self.cfg_mgr.save_config({
            "repositories": [
                {"full_name": "owner/repo1", "enabled": True},
                {"full_name": "owner/repo2", "enabled": True},
            ],
            "service_enabled": True
        })

        # Run 1: Both repos succeed
        def fake_list_prs_run1(owner, repo):
            count = 5 if repo == "repo1" else 3
            return [
                {
                    "number": i,
                    "title": f"PR {repo} #{i}",
                    "user": {"login": f"dev_{i}"},
                    "base": {"ref": "main", "sha": "base_sha"},
                    "head": {"ref": f"feat_{i}", "sha": f"head_{i}"},
                    "html_url": f"https://github.com/{owner}/{repo}/pull/{i}",
                    "created_at": "2026-11-01T00:00:00Z",
                    "updated_at": f"2026-11-01T00:{i:02d}:00Z"
                }
                for i in range(1, count + 1)
            ]

        self.gh_client.list_open_prs.side_effect = fake_list_prs_run1
        self.backend.repository_service._cached_prs = []
        self.backend.refresh_pr_cache()

        initial_prs = self.backend.get_annotated_status()["pull_requests"]
        self.assertEqual(len(initial_prs), 8)
        self.assertEqual({p["repo"] for p in initial_prs}, {"owner/repo1", "owner/repo2"})

        # Run 2: repo1 succeeds with 6 PRs, but repo2 throws secondary rate limit / exception
        from github_client import GitHubAPIException
        def fake_list_prs_run2(owner, repo):
            if repo == "repo2":
                raise GitHubAPIException(403, "You have exceeded a secondary rate limit", {})
            return [
                {
                    "number": i,
                    "title": f"PR {repo} #{i}",
                    "user": {"login": f"dev_{i}"},
                    "base": {"ref": "main", "sha": "base_sha"},
                    "head": {"ref": f"feat_{i}", "sha": f"head_{i}"},
                    "html_url": f"https://github.com/{owner}/{repo}/pull/{i}",
                    "created_at": "2026-11-01T00:00:00Z",
                    "updated_at": f"2026-11-01T00:{i:02d}:00Z"
                }
                for i in range(1, 7)
            ]

        self.gh_client.list_open_prs.side_effect = fake_list_prs_run2
        self.backend.refresh_pr_cache()

        updated_prs = self.backend.get_annotated_status()["pull_requests"]
        # repo1 has 6 new PRs, repo2's 3 previously cached PRs are retained -> 9 PRs total
        self.assertEqual(len(updated_prs), 9)
        self.assertEqual({p["repo"] for p in updated_prs}, {"owner/repo1", "owner/repo2"})

    def test_dashboard_html_contains_empty_repo_handling(self):
        """Verify dashboard.html pre-seeds enabled repositories and handles empty repo groups."""
        with open("dashboard.html", "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn("enabledRepos.forEach", html)
        self.assertIn("No open pull requests in this repository", html)
        self.assertIn("repo-pr-collapse-btn", html)
        self.assertIn("toggleRepoCollapse", html)
        self.assertIn("aria-expanded", html)

    def test_dashboard_html_contains_format_date_and_account_history(self):
        """Verify dashboard.html defines formatDate and includes account review history modal logic."""
        with open("dashboard.html", "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn("function formatDate(", html)
        self.assertIn("openAccountHistoryModal", html)
        self.assertIn("account-history-modal", html)
        self.assertIn("acc-history-logs-container", html)

    def test_github_client_retry_on_secondary_rate_limit(self):
        """Verify GitHubClient._request retries on secondary rate limit 403 before succeeding."""
        import urllib.error
        from io import BytesIO
        from unittest.mock import patch

        client = GitHubClient(token="fake-token")

        attempt = 0
        def fake_urlopen(req, timeout=30):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                fp = BytesIO(b'{"message": "You have exceeded a secondary rate limit. Please wait a few minutes."}')
                raise urllib.error.HTTPError(
                    url=req.full_url,
                    code=403,
                    msg="Forbidden",
                    hdrs={"Retry-After": "0"},
                    fp=fp
                )
            # Second attempt succeeds
            mock_resp = MagicMock()
            mock_resp.read.return_value = b'{"success": true}'
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = None
            return mock_resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = client._request("GET", "/test-endpoint")
            self.assertEqual(res, {"success": True})
            self.assertEqual(attempt, 2)

    def test_get_reviews_for_pr_pagination(self):
        """Verify get_reviews_for_pr paginates through multiple pages until all reviews are returned."""
        client = GitHubClient(token="fake-token")

        page1 = [{"id": i, "state": "COMMENTED"} for i in range(100)]
        page2 = [{"id": 100 + i, "state": "APPROVED"} for i in range(25)]

        def fake_request(method, endpoint):
            if endpoint.endswith("&page=1"):
                return page1
            elif endpoint.endswith("&page=2"):
                return page2
            return []

        client._request = MagicMock(side_effect=fake_request)
        reviews = client.get_reviews_for_pr("owner", "repo", 42)
        self.assertEqual(len(reviews), 125)
        self.assertEqual(client._request.call_count, 2)

    def test_newer_review_supersedes_outdated_approval(self):
        """Verify that when a reviewer previously approved an older commit, but subsequently
        submitted a review on a newer commit (e.g. COMMENTED or CHANGES_REQUESTED), the current
        review outcome is reported rather than the outdated approval."""
        client = GitHubClient(token="fake-token")

        # Reviewer1 approved sha_old, then commented on sha_current
        # Reviewer2 approved sha_old, and has no review on sha_current (remains outdated approval)
        # Reviewer3 approved sha_old, then requested changes on sha_current
        client.get_reviews_for_pr = MagicMock(return_value=[
            {"user": {"login": "reviewer1"}, "state": "APPROVED", "commit_id": "sha_old_111", "body": "looks fine"},
            {"user": {"login": "reviewer1"}, "state": "COMMENTED", "commit_id": "sha_current_222", "body": "found a new issue"},
            {"user": {"login": "reviewer2"}, "state": "APPROVED", "commit_id": "sha_old_111", "body": "great"},
            {"user": {"login": "reviewer3"}, "state": "APPROVED", "commit_id": "sha_old_111", "body": "initial lgtm"},
            {"user": {"login": "reviewer3"}, "state": "CHANGES_REQUESTED", "commit_id": "sha_current_222", "body": "must fix this"}
        ])
        client.get_comments_for_pr = MagicMock(return_value=[])
        client.get_check_runs_summary = MagicMock(return_value={"has_check_error": False, "failed_checks": [], "checks_status": "PASSED"})
        client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": False, "mergeable_state": "clean"})

        summary = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=10,
            commit_sha="sha_current_222",
            auth_user="bot_account"
        )

        # Reviewer1 should be in other_commented_by, NOT other_approved_by or outdated_approvals_by
        self.assertIn("reviewer1", summary["other_commented_by"])
        self.assertNotIn("reviewer1", summary["other_approved_by"])
        self.assertNotIn("reviewer1", summary["outdated_approvals_by"])

        # Reviewer2 should remain in other_approved_by and outdated_approvals_by
        self.assertIn("reviewer2", summary["other_approved_by"])
        self.assertIn("reviewer2", summary["outdated_approvals_by"])

        # Reviewer3 should be in other_changes_requested_by, NOT other_approved_by
        self.assertIn("reviewer3", summary["other_changes_requested_by"])
        self.assertNotIn("reviewer3", summary["other_approved_by"])
        self.assertNotIn("reviewer3", summary["outdated_approvals_by"])

    def test_decisive_review_prioritized_on_same_commit(self):
        """Verify that if a reviewer approved and commented on the SAME commit, the approval is preserved."""
        client = GitHubClient(token="fake-token")

        client.get_reviews_for_pr = MagicMock(return_value=[
            {"user": {"login": "reviewer1"}, "state": "APPROVED", "commit_id": "sha_current_222", "body": "approved"},
            {"user": {"login": "reviewer1"}, "state": "COMMENTED", "commit_id": "sha_current_222", "body": "nit on line 10"}
        ])
        client.get_comments_for_pr = MagicMock(return_value=[])
        client.get_check_runs_summary = MagicMock(return_value={"has_check_error": False, "failed_checks": [], "checks_status": "PASSED"})
        client.get_pr_mergeable_status = MagicMock(return_value={"has_conflict": False, "mergeable_state": "clean"})

        summary = client.get_pr_review_summary(
            owner="owner",
            repo="repo",
            pr_number=11,
            commit_sha="sha_current_222",
            auth_user="bot_account"
        )

        self.assertIn("reviewer1", summary["other_approved_by"])
        self.assertNotIn("reviewer1", summary["outdated_approvals_by"])

    def test_draft_pr_annotated_status_and_not_ready_to_merge(self):
        """Verify that draft PRs are identified with is_draft=True and not marked ready to merge."""
        self.backend.repository_service._cached_prs = [
            {
                "pr_key": "owner/repo#99",
                "repo": "owner/repo",
                "number": 99,
                "title": "Draft work in progress",
                "author": "alice",
                "is_draft": True,
                "has_conflict": False,
                "mergeable_state": "clean",
                "checks_status": "PASSED",
                "has_check_error": False,
                "has_other_changes_requested": False,
                "other_approved_by": ["reviewer1", "reviewer2"],
                "has_user_auto_approved": True,
            }
        ]
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertTrue(pr["is_draft"])
        # Even with 2 approvals and clean checks, draft cannot be ready to merge
        self.assertFalse(pr["ready_to_merge"])
        self.assertFalse(pr["local_ready_to_merge"])

        # Details endpoint also preserves is_draft
        details = self.backend.get_pr_details("owner/repo#99")
        self.assertIsNotNone(details)
        self.assertTrue(details["pr"]["is_draft"])

    def test_refresh_single_repo_bypasses_delta_cache_and_preserves_other_repos(self):
        """Verify refresh_single_repo force-refreshes target repo PRs and preserves other repos."""
        repo_svc = self.backend.repository_service
        repo_svc._cached_prs = [
            {
                "pr_key": "owner/repo1#1",
                "repo": "owner/repo1",
                "number": 1,
                "title": "Old title",
                "head_sha": "sha1",
                "base_sha": "base1",
                "base_tip_sha": "tip1",
                "updated_at": "2026-12-03T10:00:00Z",
                "checks_status": "PASSED",
                "mergeable_state": "clean",
                "has_conflict": False,
            },
            {
                "pr_key": "owner/repo2#2",
                "repo": "owner/repo2",
                "number": 2,
                "title": "Other repo PR",
                "updated_at": "2026-12-03T09:00:00Z",
            },
        ]
        initial_ver = repo_svc.get_cache_version()

        repo_svc.github_client.list_open_prs = MagicMock(return_value=[
            {
                "number": 1,
                "title": "Old title",
                "user": {"login": "alice"},
                "head": {"ref": "feat", "sha": "sha1"},
                "base": {"ref": "main", "sha": "base1"},
                "html_url": "https://github.com/owner/repo1/pull/1",
                "created_at": "2026-12-03T08:00:00Z",
                "updated_at": "2026-12-03T10:00:00Z",
            }
        ])
        repo_svc.github_client.get_username = MagicMock(return_value="bot_user")
        repo_svc.github_client.get_branch = MagicMock(return_value={"commit": {"sha": "tip1"}})
        repo_svc.github_client.get_pr_review_summary = MagicMock(return_value={
            "has_other_changes_requested": False,
            "other_changes_requested_by": [],
            "other_approved_by": ["rev1", "rev2"],
            "outdated_approvals_by": [],
            "outdated_changes_requested_by": [],
            "other_commented_by": [],
            "has_other_commented": False,
            "has_user_auto_approved": False,
            "has_user_manually_approved": False,
            "author_approved_in_text": False,
            "has_check_error": False,
            "failed_checks": [],
            "checks_status": "PASSED",
            "has_conflict": True,
            "mergeable_state": "dirty",
            "has_user_reviewed": False,
            "user_review_state": None,
        })

        refreshed = repo_svc.refresh_single_repo("owner/repo1", force_refresh=True)
        self.assertIsNotNone(refreshed)
        self.assertEqual(len(refreshed), 1)
        self.assertTrue(refreshed[0]["has_conflict"])
        # get_pr_review_summary was called despite identical SHAs/timestamps because force_refresh=True
        repo_svc.github_client.get_pr_review_summary.assert_called_once()
        self.assertEqual(repo_svc.get_cache_version(), initial_ver + 1)

        cached = repo_svc.get_cached_prs()
        keys = {p["pr_key"] for p in cached}
        self.assertEqual(keys, {"owner/repo1#1", "owner/repo2#2"})

    def test_refresh_single_pr_updates_open_and_removes_closed(self):
        """Verify refresh_single_pr updates an open PR and removes a closed/merged PR from cache."""
        repo_svc = self.backend.repository_service
        repo_svc._cached_prs = [
            {
                "pr_key": "owner/repo1#10",
                "repo": "owner/repo1",
                "number": 10,
                "title": "Stale title",
                "updated_at": "2026-12-03T08:00:00Z",
            }
        ]
        repo_svc.github_client.get_username = MagicMock(return_value="bot_user")
        repo_svc.github_client.get_branch = MagicMock(return_value={"commit": {"sha": "tip_main"}})
        repo_svc.github_client.get_pr = MagicMock(return_value={
            "number": 10,
            "state": "open",
            "title": "Updated title",
            "user": {"login": "alice"},
            "head": {"ref": "feat", "sha": "new_sha"},
            "base": {"ref": "main", "sha": "base_sha"},
            "html_url": "https://github.com/owner/repo1/pull/10",
            "created_at": "2026-12-03T07:00:00Z",
            "updated_at": "2026-12-03T11:00:00Z",
        })
        repo_svc.github_client.get_pr_review_summary = MagicMock(return_value={
            "has_check_error": True,
            "failed_checks": ["ci/test"],
            "checks_status": "FAILED",
            "has_conflict": False,
            "mergeable_state": "clean",
        })

        res_open = repo_svc.refresh_single_pr("owner/repo1#10")
        self.assertFalse(res_open["removed_from_open"])
        self.assertEqual(res_open["pr"]["title"], "Updated title")
        self.assertTrue(res_open["pr"]["has_check_error"])
        self.assertEqual(repo_svc.find_cached_pr("owner/repo1#10")["title"], "Updated title")

        # Now simulate PR merged on GitHub
        repo_svc.github_client.get_pr = MagicMock(return_value={
            "number": 10,
            "state": "closed",
            "merged": True,
        })
        res_closed = repo_svc.refresh_single_pr("owner/repo1#10")
        self.assertTrue(res_closed["removed_from_open"])
        self.assertTrue(res_closed["merged"])
        self.assertIsNone(repo_svc.find_cached_pr("owner/repo1#10"))

    def test_manual_refresh_endpoints(self):
        """Verify POST /api/repos/refresh and POST /api/pr/refresh status codes and responses."""
        from io import BytesIO
        import web_dashboard

        mock_backend = MagicMock()
        mock_backend.refresh_repo_status.return_value = [{"pr_key": "owner/repo#1"}]
        mock_backend.refresh_pr_status.return_value = {
            "pr_key": "owner/repo#1",
            "state": "open",
            "merged": False,
            "removed_from_open": False,
            "pr": {"pr_key": "owner/repo#1"},
        }

        def _invoke_post(path_str, payload):
            body = json.dumps(payload).encode("utf-8")
            h = web_dashboard.DashboardRequestHandler.__new__(web_dashboard.DashboardRequestHandler)
            h.path = path_str
            h.command = "POST"
            h.headers = {"Content-Length": str(len(body))}
            h.rfile = BytesIO(body)
            h.wfile = BytesIO()
            h.send_response = MagicMock()
            h.send_header = MagicMock()
            h.end_headers = MagicMock()
            h.do_POST()
            status_code = h.send_response.call_args[0][0]
            resp_json = json.loads(h.wfile.getvalue().decode("utf-8"))
            return status_code, resp_json

        with patch("web_dashboard.backend", mock_backend):
            # 200 repo refresh
            code, data = _invoke_post("/api/repos/refresh", {"full_name": "owner/repo"})
            self.assertEqual(code, 200)
            self.assertTrue(data["refreshed"])
            self.assertEqual(data["open_prs_count"], 1)

            # 400 invalid repo
            code, _ = _invoke_post("/api/repos/refresh", {"full_name": "invalid"})
            self.assertEqual(code, 400)

            # 502 repo refresh failure
            mock_backend.refresh_repo_status.return_value = None
            code, _ = _invoke_post("/api/repos/refresh", {"full_name": "owner/repo"})
            self.assertEqual(code, 502)

            # 200 PR refresh
            code, data = _invoke_post("/api/pr/refresh", {"pr_key": "owner/repo#1"})
            self.assertEqual(code, 200)
            self.assertTrue(data["refreshed"])
            self.assertEqual(data["pr_key"], "owner/repo#1")

            # 400 invalid pr_key
            code, _ = _invoke_post("/api/pr/refresh", {"pr_key": "bad-key"})
            self.assertEqual(code, 400)

    def test_discover_and_enqueue_pending_skips_draft_prs(self):
        """Verify discover_and_enqueue_pending skips draft PRs and enqueues once marked ready."""
        repo_service = self.backend.repository_service
        draft_pr = {
            "pr_key": "owner/repo#10",
            "repo": "owner/repo",
            "number": 10,
            "head_sha": "sha10",
            "base_ref": "main",
            "is_draft": True,
        }
        ready_pr = {
            "pr_key": "owner/repo#11",
            "repo": "owner/repo",
            "number": 11,
            "head_sha": "sha11",
            "base_ref": "main",
            "is_draft": False,
        }

        with unittest.mock.patch.object(repo_service, "refresh_pr_cache", return_value=[draft_pr, ready_pr]):
            enqueued = repo_service.discover_and_enqueue_pending(self.state_mgr, force=False)
            self.assertEqual(enqueued, 1)
            queue_keys = [j["pr_key"] for j in self.state_mgr.get_review_queue()]
            self.assertEqual(queue_keys, ["owner/repo#11"])

            # Even with force=True, bulk discovery skips drafts
            repo_service.discover_and_enqueue_pending(self.state_mgr, force=True)
            queue_keys = [j["pr_key"] for j in self.state_mgr.get_review_queue()]
            self.assertEqual(queue_keys, ["owner/repo#11"])

        # Simulate PR #10 having been recorded as SKIPPED_DRAFT, then marked ready for review
        self.state_mgr.record_pr_status("owner/repo#10", {"pr_key": "owner/repo#10", "status": "SKIPPED_DRAFT", "head_sha": "sha10"})
        draft_pr["is_draft"] = False
        with unittest.mock.patch.object(repo_service, "refresh_pr_cache", return_value=[draft_pr]):
            enqueued_after_ready = repo_service.discover_and_enqueue_pending(self.state_mgr, force=False)
            self.assertEqual(enqueued_after_ready, 1)
            queue_keys = [j["pr_key"] for j in self.state_mgr.get_review_queue()]
            self.assertIn("owner/repo#10", queue_keys)

    def test_draft_pr_unreviewed_shows_skipped_draft_badge(self):
        """Verify unreviewed draft PRs show SKIPPED_DRAFT and switch to PENDING_REVIEW when marked ready."""
        self.backend.repository_service._cached_prs = [
            {
                "pr_key": "owner/repo#201",
                "repo": "owner/repo",
                "number": 201,
                "title": "WIP draft PR",
                "author": "alice",
                "is_draft": True,
                "has_conflict": False,
                "mergeable_state": "clean",
                "checks_status": "PASSED",
                "has_check_error": False,
                "has_other_changes_requested": False,
                "other_approved_by": [],
                "has_user_auto_approved": False,
            }
        ]
        status = self.backend.get_annotated_status()
        pr = status["pull_requests"][0]
        self.assertEqual(pr["status_badge"], "SKIPPED_DRAFT")

        # When marked ready for review, it should become PENDING_REVIEW even if status_entry was SKIPPED_DRAFT
        self.state_mgr.record_pr_status("owner/repo#201", {"pr_key": "owner/repo#201", "status": "SKIPPED_DRAFT"})
        self.backend.repository_service._cached_prs[0]["is_draft"] = False
        status_ready = self.backend.get_annotated_status()
        self.assertEqual(status_ready["pull_requests"][0]["status_badge"], "PENDING_REVIEW")

    def test_review_queue_worker_skips_draft_pr(self):
        """Verify queued PRs that are drafts (force=False) are skipped without running CodeRabbit."""
        self.cfg_mgr.add_repo("owner/repo", enabled=True)
        review_service = self.backend.review_service
        review_service.enqueue_pr("owner/repo#301", force=False, repo="owner/repo", number=301, head_sha="sha301")

        full_draft_pr = {
            "number": 301,
            "state": "open",
            "draft": True,
            "title": "Queued PR turned draft",
            "user": {"login": "alice"},
            "base": {"ref": "main"},
            "head": {"ref": "feat-draft", "sha": "sha301"},
            "html_url": "https://github.com/owner/repo/pull/301",
        }
        self.gh_client.get_pr.return_value = full_draft_pr

        with unittest.mock.patch.object(self.backend.review_engine, "execute_coderabbit_cli") as mock_cli:
            review_service._drain_review_queue(_spawned=False)

        mock_cli.assert_not_called()
        saved_status = self.state_mgr.get_pr_status("owner/repo#301")
        self.assertIsNotNone(saved_status)
        self.assertEqual(saved_status["status"], "SKIPPED_DRAFT")

    def test_annotated_status_sorts_drafts_to_end(self):
        """Verify get_annotated_status places draft PRs after non-draft PRs regardless of base branch or age."""
        self.backend.repository_service._cached_prs = [
            {
                "pr_key": "owner/repo#401",
                "repo": "owner/repo",
                "number": 401,
                "title": "Newer draft targeting main",
                "author": "alice",
                "base_ref": "main",
                "created_at": "2026-12-15T12:00:00Z",
                "is_draft": True,
            },
            {
                "pr_key": "owner/repo#402",
                "repo": "owner/repo",
                "number": 402,
                "title": "Older ready PR targeting develop",
                "author": "bob",
                "base_ref": "develop",
                "created_at": "2026-12-10T12:00:00Z",
                "is_draft": False,
            },
        ]
        status = self.backend.get_annotated_status()
        numbers = [p["number"] for p in status["pull_requests"]]
        self.assertEqual(numbers, [402, 401])

    def test_get_pr_details_includes_db_resolved_threads(self):
        pr_key = "owner/repo#501"
        self.backend.state_manager.record_pr_status(pr_key, {
            "pr_key": pr_key,
            "status": "COMPLETED",
            "title": "PR with DB-resolved thread",
            "mergeable_state": "clean",
        })
        self.backend.state_manager.upsert_pr_thread_resolutions(pr_key, [
            {
                "thread_id": "THREAD_501",
                "comment_id": 5010,
                "file_path": "app/handler.py",
                "line": 45,
                "comment_url": "https://github.com/owner/repo/pull/501#discussion_r5010",
                "issue_summary": "Validate payload",
                "resolution_status": "resolved_in_db",
                "reason": "no changes",
                "human_reply_author": "jan",
                "human_reply_body": "No changes made, validated by middleware.",
                "github_resolved": False,
            }
        ])
        details = self.backend.get_pr_details(pr_key)
        self.assertIsNotNone(details)
        self.assertIn("db_resolved_threads", details)
        self.assertEqual(len(details["db_resolved_threads"]), 1)
        self.assertEqual(details["db_resolved_threads"][0]["thread_id"], "THREAD_501")
        self.assertEqual(details["db_resolved_threads"][0]["resolution_status"], "resolved_in_db")

if __name__ == "__main__":
    unittest.main()



