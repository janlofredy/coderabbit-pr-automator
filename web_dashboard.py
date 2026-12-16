import os
import gzip
import json
import time
import hashlib
import threading
import logging
import subprocess
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import urlparse, parse_qs

from timezone_utils import now_app_tz, parse_iso_datetime, get_app_timezone_name

from config_manager import ConfigManager, safe_int_env
from state_manager import StateManager
from github_client import GitHubClient
from auto_review_prs import AutoReviewEngine, DEFAULT_REVIEWS_DIR
from repository_management import RepositoryManagementService
from review_management import ReviewManagementService
from daily_summary import generate_daily_summary, format_markdown_summary, format_html_summary
from pr_stacks import identify_pr_stacks

logger = logging.getLogger("dashboard")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

PORT = safe_int_env("PORT", 8765)
HOST = os.getenv("HOST", "0.0.0.0")

_STATIC_FILE_LOCK = threading.Lock()
_STATIC_FILE_CACHE: Dict[str, Tuple[int, bytes]] = {}


def _read_static_cached(file_path: str) -> bytes:
    """Reads a static file with mtime_ns caching to avoid repeated disk reads."""
    mtime_ns = os.stat(file_path).st_mtime_ns
    with _STATIC_FILE_LOCK:
        cached = _STATIC_FILE_CACHE.get(file_path)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]
    with open(file_path, "rb") as f:
        content = f.read()
    with _STATIC_FILE_LOCK:
        _STATIC_FILE_CACHE[file_path] = (mtime_ns, content)
    return content

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Multi-threaded HTTP Server for fast sub-millisecond responses."""
    daemon_threads = True

class DashboardBackend:
    """Coordinates in-memory cache, background polling, and review executions."""

    def __init__(
        self,
        config_manager: Optional[ConfigManager] = None,
        state_manager: Optional[StateManager] = None,
        github_client: Optional[GitHubClient] = None,
        review_engine: Optional[AutoReviewEngine] = None,
        auto_start_worker: bool = True
    ):
        self.config_manager = config_manager or ConfigManager()
        self.state_manager = state_manager or StateManager()
        self.github_client = github_client or GitHubClient(token=self.config_manager.get_github_token())
        self.review_engine = review_engine or AutoReviewEngine(
            config_manager=self.config_manager,
            state_manager=self.state_manager,
            github_client=self.github_client
        )

        # Shared executor for concurrent repository fetches and multi-account review workers
        self._executor = ThreadPoolExecutor(max_workers=8)
        self.repository_service = RepositoryManagementService(
            self.config_manager,
            self.github_client,
            executor=self._executor,
            state_manager=self.state_manager,
        )
        self.review_service = ReviewManagementService(
            self.config_manager,
            self.state_manager,
            self.github_client,
            self.review_engine,
            executor=self._executor,
        )
        self._is_running = True
        self._auth_lock = threading.Lock()
        self._auth_status_cache: Dict[str, Any] = {"status": "checking", "checked_at": 0}
        self._auth_refresh_in_flight = False
        self._daily_summary_lock = threading.Lock()
        self._daily_summary_cache: Dict[int, Tuple[float, int, int, Dict[str, Any]]] = {}

        # Start independent background worker threads
        self._repo_worker_thread = None
        self._review_worker_thread = None
        if auto_start_worker:
            self._repo_worker_thread = threading.Thread(target=self._repo_polling_loop, daemon=True)
            self._review_worker_thread = threading.Thread(target=self._review_worker_loop, daemon=True)
            self._repo_worker_thread.start()
            self._review_worker_thread.start()

    def fetch_repo_prs(self, repo_info: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Compatibility facade; repository discovery lives in its service."""
        res = self.repository_service.fetch_repo_prs(repo_info)
        return res if res is not None else []

    def stop(self) -> None:
        """Stops background workers and cleanly shuts down executors and DB connections."""
        self._is_running = False
        if hasattr(self.repository_service, "shutdown"):
            self.repository_service.shutdown(wait=False)
        self._executor.shutdown(wait=False)
        if hasattr(self.state_manager, "close"):
            self.state_manager.close()

    def refresh_pr_cache(self) -> None:
        """Compatibility facade; repository cache management lives in its service."""
        self.repository_service.refresh_pr_cache()

    def refresh_repo_status(self, full_name: str) -> Optional[List[Dict[str, Any]]]:
        """Refreshes a single repository's open PRs directly from GitHub and invalidates daily summary cache."""
        result = self.repository_service.refresh_single_repo(full_name, force_refresh=True)
        if result is not None:
            with self._daily_summary_lock:
                self._daily_summary_cache.clear()
        return result

    def refresh_pr_status(self, pr_key: str) -> Dict[str, Any]:
        """Refreshes a single PR's live status directly from GitHub and invalidates daily summary cache."""
        result = self.repository_service.refresh_single_pr(pr_key)
        with self._daily_summary_lock:
            self._daily_summary_cache.clear()
        return result

    def _repo_polling_loop(self) -> None:
        """Independent daemon polling repositories, refreshing PR cache, and enqueuing jobs."""
        logger.info("Repository polling daemon started.")
        # Initial refresh
        self.refresh_pr_cache()

        while self._is_running:
            interval = self.config_manager.get_repo_poll_interval()
            if self.config_manager.is_service_enabled():
                try:
                    self.repository_service.discover_and_enqueue_pending(self.state_manager, force=False)
                    # Notify review service to check queue
                    self.review_service._init_queue_from_state()
                    with self.review_service._scan_lock:
                        self.review_service._start_queue_worker_locked()
                except Exception as e:
                    logger.error("Error in repository polling loop: %s", e)

            # Sleep in short increments for responsive shutdown
            for _ in range(max(1, interval // 5)):
                if not self._is_running:
                    break
                self._check_daily_snapshot_schedule()
                time.sleep(5)

    def _review_worker_loop(self) -> None:
        """Independent daemon draining the review queue at review_poll_interval."""
        logger.info("Review queue consumer daemon started.")
        while self._is_running:
            interval = self.config_manager.get_review_poll_interval()
            if self.config_manager.is_service_enabled():
                try:
                    self.review_service._init_queue_from_state()
                    with self.review_service._scan_lock:
                        self.review_service._start_queue_worker_locked()
                except Exception as e:
                    logger.error("Error in review worker loop: %s", e)

            for _ in range(max(1, interval // 2)):
                if not self._is_running:
                    break
                time.sleep(2)

    def run_review_scan(self, force: bool = False, pr_key: Optional[str] = None) -> bool:
        """Compatibility facade; triggers PR review or repository scan."""
        if pr_key:
            return self.review_service.enqueue_pr(pr_key, force=force)

        # Trigger repo discovery & enqueue, then wake up review worker
        def task():
            try:
                self.repository_service.discover_and_enqueue_pending(self.state_manager, force=force)
            except Exception as e:
                logger.error("Error during manual repository scan: %s", e)
            finally:
                self.review_service._init_queue_from_state()
                with self.review_service._scan_lock:
                    self.review_service._start_queue_worker_locked()

        self._executor.submit(task)
        return True

    def test_coderabbit_account_auth(self, account: Dict[str, Any]) -> Dict[str, Any]:
        """Runs coderabbit auth status or a test review probe for a specific account."""
        acc_type = account.get("type", "api_key")
        env = os.environ.copy()
        cmd = ["coderabbit", "auth", "status", "--agent"]

        if acc_type == "api_key" and account.get("api_key"):
            env["CODERABBIT_API_KEY"] = account["api_key"]
            if account.get("region"):
                cmd.extend(["--region", account["region"]])
        elif acc_type == "profile" and account.get("profile_dir"):
            p_dir = account["profile_dir"]
            if os.path.isdir(p_dir):
                env["HOME"] = p_dir
            else:
                return {"authenticated": False, "status": "directory_not_found", "message": f"Directory not found: {p_dir}"}
        else:
            env.pop("CODERABBIT_API_KEY", None)

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=False,
            )
        except FileNotFoundError:
            return {"authenticated": False, "status": "unavailable", "message": "CodeRabbit CLI not installed"}
        except subprocess.TimeoutExpired:
            return {"authenticated": False, "status": "timeout", "message": "Authentication check timed out"}

        authenticated = False
        status = "needs_auth"
        user_info = None
        current_org = None
        orgs = []
        region = account.get("region", "us")
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(event, dict) and event.get("phase") == "auth":
                if event.get("authenticated") is True:
                    authenticated = True
                    status = "authenticated"
                    user_info = event.get("user")
                    current_org = event.get("currentOrg", {}).get("name") if isinstance(event.get("currentOrg"), dict) else None
                    orgs = [o.get("name") for o in event.get("organizations", []) if isinstance(o, dict) and o.get("name")]
                    if event.get("region"):
                        region = event.get("region")
                elif event.get("authenticated") is False:
                    authenticated = False
                    status = "needs_auth"
                break

        if authenticated and account.get("id"):
            u_name = (user_info.get("username") or user_info.get("name") or "") if isinstance(user_info, dict) else ""
            u_email = (user_info.get("email") or "") if isinstance(user_info, dict) else ""
            self.config_manager.update_coderabbit_account(
                account["id"],
                {
                    "verified_username": u_name,
                    "verified_email": u_email,
                    "verified_orgs": orgs,
                }
            )

        return {
            "authenticated": authenticated,
            "status": status,
            "user": user_info,
            "current_org": current_org,
            "organizations": orgs,
            "region": region,
            "output": result.stdout.strip()
        }

    def _run_coderabbit_auth_probe(self) -> Dict[str, Any]:
        try:
            result = subprocess.run(
                ["coderabbit", "auth", "status", "--agent"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except FileNotFoundError:
            return {"status": "unavailable", "message": "CodeRabbit CLI not installed"}
        except subprocess.TimeoutExpired:
            return {"status": "unavailable", "message": "Authentication check timed out"}
        else:
            status = "unavailable"
            user_info = None
            current_org = None
            orgs = []
            for line in result.stdout.splitlines():
                try:
                    event = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(event, dict) and event.get("phase") == "auth":
                    if event.get("authenticated") is True:
                        status = "authenticated"
                        user_info = event.get("user")
                        current_org = event.get("currentOrg", {}).get("name") if isinstance(event.get("currentOrg"), dict) else None
                        orgs = [o.get("name") for o in event.get("organizations", []) if isinstance(o, dict) and o.get("name")]
                    elif event.get("authenticated") is False:
                        status = "needs_auth"
                    break
            return {
                "status": status,
                "user": user_info,
                "current_org": current_org,
                "organizations": orgs,
            }

    def _refresh_coderabbit_auth_bg(self) -> None:
        try:
            status_data = self._run_coderabbit_auth_probe()
            with self._auth_lock:
                self._auth_status_cache = {**status_data, "checked_at": time.monotonic()}
        finally:
            with self._auth_lock:
                self._auth_refresh_in_flight = False

    def get_coderabbit_auth_status(self) -> Dict[str, Any]:
        """Return a sanitized, briefly cached status from the official CLI without blocking stale refreshes."""
        with self._auth_lock:
            cached = self._auth_status_cache
            age = time.monotonic() - cached.get("checked_at", 0)
            if cached.get("status") != "checking":
                if age < 30:
                    return {k: v for k, v in cached.items() if k != "checked_at"}
                if not self._auth_refresh_in_flight and self._is_running:
                    self._auth_refresh_in_flight = True
                    try:
                        self._executor.submit(self._refresh_coderabbit_auth_bg)
                    except Exception:
                        self._auth_refresh_in_flight = False
                return {k: v for k, v in cached.items() if k != "checked_at"}

        status_data = self._run_coderabbit_auth_probe()
        with self._auth_lock:
            self._auth_status_cache = {**status_data, "checked_at": time.monotonic()}
        return status_data

    def get_annotated_status(self) -> Dict[str, Any]:
        """Overlays single-pass SQLite state snapshot onto cached PR records for sub-millisecond response."""
        snap = self.state_manager.get_dashboard_snapshot()
        config = self.config_manager.load_config()
        token_configured = bool(self.config_manager.get_github_token())

        is_rate_limited = snap["rate_limited"]
        remaining = snap["rate_limit_remaining_seconds"]
        reason = snap["rate_limit_reason"]
        active_reviews = snap["active_reviews"]
        pr_statuses = snap["pr_statuses"]
        latest_pr_runs = snap["latest_pr_runs"]
        account_rate_limits = snap["account_rate_limits"]
        account_metrics = snap["account_metrics"]
        auth_user = self.github_client.get_username()

        annotated_prs = []
        cached_list = self.repository_service.get_cached_prs()
        review_queue_state = self.review_service.get_review_queue()
        queued_keys = {q.get("pr_key") for q in snap.get("review_queue", []) if isinstance(q, dict)}
        queued_keys.update(q.get("pr_key") for q in review_queue_state.get("pending", []) if isinstance(q, dict))

        for pr in cached_list:
            item = dict(pr)
            key = item["pr_key"]
            status_entry = pr_statuses.get(key, {})
            latest_log = latest_pr_runs.get(key, {})
            latest_log_outcome = (latest_log.get("review_outcome") or latest_log.get("status") or "").strip()

            has_other_changes = item.get("has_other_changes_requested", False)
            other_changers = item.get("other_changes_requested_by", [])
            changers_str = ", ".join(other_changers) if other_changers else "Reviewer"

            gh_review_state = item.get("user_review_state")
            has_gh_review = item.get("has_user_reviewed", False)

            is_auto_approved = (
                item.get("has_user_auto_approved", False)
                or latest_log_outcome.startswith("APPROVED")
                or (status_entry.get("review_outcome") or "").startswith("APPROVED")
                or (status_entry.get("review_state") == "APPROVED" and "CodeRabbit" in str(status_entry.get("review_body", "")))
                or ((gh_review_state or "").startswith("APPROVED") and item.get("has_user_auto_approved", False))
            )
            is_manual_approved = item.get("has_user_manually_approved", False)

            is_draft = bool(item.get("is_draft", False) or item.get("draft", False))
            item["is_draft"] = is_draft

            # Determine dynamic status badge
            if key in active_reviews:
                active = active_reviews[key]
                attempt = active.get("attempt", 1)
                phase = active.get("phase", "RUNNING_CODERABBIT")
                phase_labels = {
                    "PREPARING_REPOSITORY": "Preparing repository checkout",
                    "CHECKING_OUT_PR": "Checking out pull request",
                    "CHECKING_REVIEW_LIMITS": "Checking review limits",
                    "STARTING_REVIEW": "Starting CodeRabbit review",
                    "RUNNING_CODERABBIT": "CodeRabbit is analyzing this pull request",
                    "PREPARING_FINDINGS": "Preparing review findings",
                    "PUBLISHING_REVIEW": "Posting review to GitHub",
                }
                item["status_badge"] = "REVIEW_IN_PROGRESS"
                item["status_label"] = phase_labels.get(phase, "Review in progress")
                item["review_phase"] = phase
                item["review_message"] = active.get("message") or item["status_label"]
                item["status_description"] = item["review_message"]
                item["attempt"] = attempt
            elif status_entry.get("status") == "RATE_LIMITED":
                mins = max(1, remaining // 60) if is_rate_limited else 0
                item["status_badge"] = "RATE_LIMITED"
                item["status_label"] = f"Retrying in {mins}m" if is_rate_limited else "Retry queued"
                item["status_description"] = (
                    f"Shared CodeRabbit cooldown ({reason or 'request limit reached'}); retry in about {mins} minute(s). Use Force to retry early."
                    if is_rate_limited else "The cooldown has ended; the next scan will retry this pull request."
                )
                item["attempt"] = status_entry.get("attempt", 1)
                item["rate_limit_remaining_seconds"] = remaining
            elif status_entry.get("status") == "SKIPPED_MAX_FILES":
                item["status_badge"] = "SKIPPED_MAX_FILES"
                item["status_label"] = "Skipped: file limit exceeded"
                item["status_description"] = f"This PR changes {status_entry.get('file_count', 'too many')} files; the configured review limit is {status_entry.get('limit', config.get('max_files_limit', 100))}."
            elif status_entry.get("status") == "ERROR":
                item["status_badge"] = "REVIEW_FAILED"
                item["status_label"] = "Review failed"
                item["status_description"] = str(status_entry.get("error") or "The review could not be completed. Check Details & Logs for diagnostics.")
            elif has_other_changes:
                item["status_badge"] = "OTHER_CHANGES_REQUESTED"
                item["status_label"] = f"Changes Requested by {changers_str}"
                item["status_description"] = f"{changers_str} requested changes on this pull request."
            elif status_entry.get("status") == "ALREADY_REVIEWED":
                item["status_badge"] = "ALREADY_REVIEWED"
                item["status_label"] = "Already reviewed"
                item["status_description"] = f"This commit already has an automated review ({status_entry.get('review_state') or 'review submitted'}). A new review will run when the PR head changes or you force a review."
            elif is_auto_approved:
                item["status_badge"] = "APPROVED"
                item["status_label"] = "Auto Approved by You"
                item["status_description"] = "The automated review completed with no blocking findings and submitted an approval."
            elif is_manual_approved:
                item["status_badge"] = "MANUALLY_APPROVED"
                item["status_label"] = "Manually Approved by You"
                item["status_description"] = "You have approved this pull request manually."
            elif status_entry.get("review_outcome") == "NEEDS_WORK (Minor Issues Detected)" or gh_review_state == "NEEDS_WORK (Minor Issues Detected)":
                item["status_badge"] = "COMMENTS_POSTED"
                item["status_label"] = "Needs Work (Minor Issues)"
                item["status_description"] = "The review found minor issues and posted comments instead of approving."
            elif (
                status_entry.get("status") == "COMPLETED"
                or status_entry.get("review_state") == "CHANGES_REQUESTED"
                or gh_review_state in ("CHANGES_REQUESTED", "COMMENTED")
                or (has_gh_review and gh_review_state is not None)
            ):
                item["status_badge"] = "COMMENTS_POSTED"
                item["status_label"] = "Comments Posted"
                item["status_description"] = "The review completed and posted findings or comments to this pull request."
            elif key in queued_keys:
                item["status_badge"] = "QUEUED"
                item["status_label"] = "Queued for Review"
                item["status_description"] = "In the review queue. The review worker will process this pull request shortly."
            elif is_draft:
                item["status_badge"] = "SKIPPED_DRAFT"
                item["status_label"] = "Skipped: draft PR"
                item["status_description"] = "Draft pull requests are skipped for automated review until marked ready for review."
            else:
                item["status_badge"] = "PENDING_REVIEW"
                item["status_label"] = "Pending Review"
                item["status_description"] = "Waiting for the next review scan to check eligibility and start an automated review."

            # Track bot review outcome
            bot_outcome = latest_log_outcome or status_entry.get("review_outcome") or status_entry.get("review_state")
            if is_auto_approved:
                bot_outcome = "APPROVED"
            elif not bot_outcome and item.get("has_user_auto_approved"):
                bot_outcome = "APPROVED"
            item["bot_review_outcome"] = bot_outcome
            item["report_file"] = status_entry.get("report_file", "") or latest_log.get("report_file", "")

            # Calculate distinct approvals (excluding outdated approvals from threshold)
            # User account IS the bot - no need to separate them into two distinct approvals
            user_key = (auth_user or "bot").strip().lower()
            outdated_approvers = {u.strip().lower() for u in (item.get("outdated_approvals_by") or [])}
            distinct_approvers = set()
            for name in (item.get("other_approved_by") or []):
                cleaned = name.strip().lower()
                if cleaned and cleaned != user_key and cleaned not in outdated_approvers:
                    distinct_approvers.add(cleaned)

            if is_auto_approved or item.get("has_user_auto_approved") or is_manual_approved or item.get("has_user_manually_approved"):
                distinct_approvers.add(user_key)

            total_approvals = len(distinct_approvers)
            item["total_approvals"] = total_approvals

            # Ready to merge criteria:
            # 1. Total distinct approvals >= 2
            # 2. No merge conflict
            # 3. Checks passed (checks_status is PASSED / SUCCESS, not ongoing, not failed, has_check_error is False)
            checks_status = (item.get("checks_status") or "").strip().upper()
            has_failed_checks = item.get("has_check_error", False) or (checks_status in ("FAILED", "CHECKS FAILED"))
            has_ongoing_checks = checks_status in ("ONGOING", "CHECKS ONGOING", "PENDING")
            checks_passed = (checks_status in ("PASSED", "CHECKS PASSED", "SUCCESS") or (checks_status == "" and not item.get("has_check_error", False)))
            mergeable_state = (item.get("mergeable_state") or "").lower()
            if not mergeable_state:
                mergeable_state = "clean" if not item.get("has_conflict") else "dirty"
            has_conflict = bool(item.get("has_conflict", False) or mergeable_state in ("dirty", "conflicting"))
            item["has_conflict"] = has_conflict
            item["mergeable_state"] = mergeable_state

            is_ready_to_merge = bool(
                not is_draft
                and total_approvals >= 2
                and not has_conflict
                and mergeable_state not in ("dirty", "conflicting", "unknown")
                and not has_failed_checks
                and not has_ongoing_checks
                and checks_passed
            )
            item["ready_to_merge"] = is_ready_to_merge
            item["local_ready_to_merge"] = is_ready_to_merge
            annotated_prs.append(item)

        # Smart stack detection: identify stacked PRs and block downstream PRs until parent merges
        annotated_prs = identify_pr_stacks(annotated_prs)

        # Sort PRs: Main > Staging > Develop > others, then by stack position and creation date descending
        def get_bucket(p):
            b = (p.get("base_ref") or "").strip().lower()
            if b in ("main", "master"): return 0
            if b == "staging": return 1
            if b in ("develop", "dev"): return 2
            return 3

        def get_created_timestamp(p):
            created_str = p.get("created_at") or ""
            if not created_str:
                return 0.0
            try:
                ts = parse_iso_datetime(created_str)
                return ts.timestamp() if ts else 0.0
            except Exception:
                return 0.0

        annotated_prs.sort(key=lambda p: (
            bool(p.get("is_draft", False)),
            get_bucket(p),
            p.get("stack_position", 1),
            -get_created_timestamp(p)
        ))

        return {
            "config": self.config_manager.build_settings_dict(config, token_configured),
            "service_enabled": config.get("service_enabled", True),
            "strict_approval": config.get("strict_approval", True),
            "nitpick_mode": config.get("nitpick_mode", True),
            "last_run": snap["last_run_timestamp"],
            "timezone": get_app_timezone_name(),
            "total_reviews_count": snap["total_reviews_count"],
            "rate_limited": is_rate_limited,
            "rate_limit_expires_at": snap["rate_limit_expires_at"],
            "rate_limit_remaining_seconds": remaining,
            "rate_limit_reason": reason,
            "repositories": config.get("repositories", []),
            "pull_requests": annotated_prs,
            "authenticated_user": auth_user,
            "scan_in_progress": self.review_service.scan_in_progress,
            "scan_phase": self.review_service.scan_phase,
            "repository_status": self.repository_service.get_status(),
            "review_queue": review_queue_state,
            "coderabbit_accounts": [
                {
                    "id": a.get("id"),
                    "name": a.get("name"),
                    "type": a.get("type", "api_key"),
                    "region": a.get("region", "us"),
                    "enabled": a.get("enabled", True),
                    "profile_dir": a.get("profile_dir", ""),
                    "api_key_masked": f"{a.get('api_key')[:4]}...{a.get('api_key')[-4:]}" if a.get("api_key") and len(a.get("api_key")) > 8 else ("configured" if a.get("api_key") else ""),
                    "rate_limited": bool(account_rate_limits.get(a.get("id", ""))),
                    "cooldown_remaining": (account_rate_limits.get(a.get("id", "")) or {}).get("remaining_seconds", 0),
                    "verified_username": a.get("verified_username"),
                    "verified_email": a.get("verified_email"),
                    "verified_orgs": a.get("verified_orgs", []),
                    "review_count": (account_metrics.get(a.get("id", "")) or {}).get("total_reviews", 0),
                    "last_active": (account_metrics.get(a.get("id", "")) or {}).get("last_reviewed_at", ""),
                }
                for a in config.get("coderabbit_accounts", [])
            ],
            "default_account": {
                "id": "default",
                "name": "Default (Global CLI)",
                "type": "cli",
                "enabled": True,
                "is_default": True,
                "rate_limited": bool(account_rate_limits.get("default")),
                "cooldown_remaining": (account_rate_limits.get("default") or {}).get("remaining_seconds", 0),
                "review_count": (account_metrics.get("default") or {}).get("total_reviews", 0),
                "last_active": (account_metrics.get("default") or {}).get("last_reviewed_at", ""),
            },
            "account_rate_limits": account_rate_limits,
        }

    def get_pr_details(self, pr_key: str) -> Optional[Dict[str, Any]]:
        """Retrieves aggregated details, status, and execution logs for a specific PR."""
        annotated_data = self.get_annotated_status()
        target_pr = next((p for p in annotated_data["pull_requests"] if p["pr_key"] == pr_key), None)
        
        pr_status = self.state_manager.get_pr_status(pr_key) or {}
        logs = self.state_manager.get_pr_logs(pr_key)

        if not target_pr and not pr_status and not logs:
            return None

        # Build fallback PR metadata if PR is closed or missing from cache
        if not target_pr:
            repo = pr_key.split("#")[0] if "#" in pr_key else ""
            num = int(pr_key.split("#")[1]) if "#" in pr_key and pr_key.split("#")[1].isdigit() else 0
            target_pr = {
                "pr_key": pr_key,
                "repo": repo,
                "number": num,
                "title": pr_status.get("title", f"PR #{num}"),
                "author": pr_status.get("author", "Unknown"),
                "is_own_pr": pr_status.get("is_own_pr", False),
                "is_draft": bool(pr_status.get("is_draft", False)),
                "base_ref": pr_status.get("base_ref", "main"),
                "head_ref": pr_status.get("head_ref", ""),
                "head_sha": pr_status.get("head_sha", ""),
                "html_url": pr_status.get("html_url", ""),
                "status_badge": pr_status.get("status", "UNKNOWN"),
                "status_label": pr_status.get("status", "Unknown"),
                "report_file": pr_status.get("report_file", ""),
                "checks_status": pr_status.get("checks_status", None),
                "has_check_error": pr_status.get("has_check_error", False),
                "failed_checks": pr_status.get("failed_checks", []),
                "has_conflict": pr_status.get("has_conflict", False),
                "mergeable_state": pr_status.get("mergeable_state", "unknown"),
                "outdated_approvals_by": [],
                "outdated_changes_requested_by": [],
                "ready_to_merge": False,
                "total_approvals": 0
            }

        # If PR has unknown mergeable status, attempt a live check to resolve it
        if target_pr and target_pr.get("mergeable_state") in ("unknown", None, ""):
            try:
                owner, repo_name = GitHubClient.split_repo(target_pr.get("repo", ""))
                num = target_pr.get("number", 0)
                if owner and repo_name and num and hasattr(self.github_client, "get_pr_mergeable_status"):
                    conflict_summary = self.github_client.get_pr_mergeable_status(owner, repo_name, num)
                    if isinstance(conflict_summary, dict):
                        has_conflict = bool(conflict_summary.get("has_conflict", False))
                        m_state = str(conflict_summary.get("mergeable_state") or "unknown").lower()
                        target_pr["has_conflict"] = has_conflict
                        target_pr["mergeable_state"] = m_state
                        if has_conflict or m_state in ("dirty", "conflicting", "unknown"):
                            target_pr["ready_to_merge"] = False
            except Exception as e:
                logger.debug("Could not live-fetch mergeable status for PR #%s: %s", target_pr.get("number"), e)

        db_resolved_threads = []
        if hasattr(self.state_manager, "get_pr_thread_resolutions"):
            db_resolved_threads = self.state_manager.get_pr_thread_resolutions(
                pr_key, include_github_resolved=False
            )

        return {
            "pr": target_pr,
            "status": pr_status,
            "logs": logs,
            "total_logs": len(logs),
            "latest_log": logs[0] if logs else None,
            "db_resolved_threads": db_resolved_threads,
        }

    def get_daily_summary(self, hours: int = 24, bypass_cache: bool = False) -> Dict[str, Any]:
        """Calculates live daily summary with short TTL caching keyed by state and repo cache versions."""
        state_ver = self.state_manager.get_version() if hasattr(self.state_manager, "get_version") else 0
        repo_ver = self.repository_service.get_cache_version() if hasattr(self.repository_service, "get_cache_version") else 0
        now_mono = time.monotonic()

        if not bypass_cache:
            with self._daily_summary_lock:
                cached = self._daily_summary_cache.get(hours)
                if (
                    cached is not None
                    and (now_mono - cached[0]) < 30.0
                    and cached[1] == state_ver
                    and cached[2] == repo_ver
                ):
                    return cached[3]

        annotated_status = self.get_annotated_status()
        summary = generate_daily_summary(
            annotated_status=annotated_status,
            github_client=self.github_client,
            state_manager=self.state_manager,
            hours=hours
        )
        with self._daily_summary_lock:
            if len(self._daily_summary_cache) >= 16:
                self._daily_summary_cache.clear()
            self._daily_summary_cache[hours] = (time.monotonic(), state_ver, repo_ver, summary)
        return summary

    def create_daily_snapshot(self) -> Dict[str, Any]:
        """Generates a snapshot from live data and stores it in persistent state."""
        summary = self.get_daily_summary(hours=24, bypass_cache=True)
        snap_id = self.state_manager.save_daily_snapshot(summary)
        summary["id"] = snap_id
        return summary

    def _check_daily_snapshot_schedule(self) -> None:
        """Periodically checks if scheduled daily snapshot should run."""
        try:
            if not self.config_manager.is_daily_summary_enabled():
                return
            sched_time = self.config_manager.get_daily_summary_time()
            now = now_app_tz()
            current_time_str = now.strftime("%H:%M")
            today_date = now.strftime("%Y-%m-%d")

            if current_time_str == sched_time:
                existing = self.state_manager.get_daily_snapshot(today_date)
                if not existing:
                    logger.info("Triggering scheduled daily snapshot for %s at %s", today_date, sched_time)
                    self.create_daily_snapshot()
        except Exception as e:
            logger.error("Error evaluating scheduled daily snapshot: %s", e)



# Global backend instance
backend: Optional[DashboardBackend] = None

class DashboardRequestHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler implementing REST API and UI serving."""

    def _get_request_header(self, name: str, default: str = "") -> str:
        headers = getattr(self, "headers", None)
        if headers is None:
            return default
        val = headers.get(name)
        return str(val) if val is not None else default

    def _set_headers(self, status: int = 200, content_type: str = "application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match")
        self.send_header("Access-Control-Expose-Headers", "ETag")
        self.end_headers()

    def _send_bytes(
        self,
        content: bytes,
        status: int = 200,
        content_type: str = "application/json",
        extra_headers: Optional[Dict[str, str]] = None,
        enable_etag: bool = False,
    ) -> None:
        etag: Optional[str] = None
        if enable_etag and status == 200:
            etag = f'W/"{hashlib.blake2b(content, digest_size=8).hexdigest()}"'
            inm = self._get_request_header("If-None-Match").strip()
            if inm and (inm == "*" or etag in [t.strip() for t in inm.split(",")]):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match")
                self.send_header("Access-Control-Expose-Headers", "ETag")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        accept_enc = self._get_request_header("Accept-Encoding").lower()
        use_gzip = ("gzip" in accept_enc) and len(content) >= 1024
        payload = gzip.compress(content, compresslevel=5) if use_gzip else content

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match")
        self.send_header("Access-Control-Expose-Headers", "ETag")
        if etag:
            self.send_header("ETag", etag)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self):
        self._set_headers(204)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            # Serve dashboard.html
            html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
            try:
                content = _read_static_cached(html_path)
                self._send_bytes(content, 200, "text/html; charset=utf-8", enable_etag=True)
            except Exception as e:
                self._set_headers(500, "text/plain")
                self.wfile.write(f"Error loading dashboard: {e}".encode("utf-8"))
            return

        if path in ("/pr-details", "/pr-details.html"):
            # Serve pr_details.html
            html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pr_details.html")
            try:
                content = _read_static_cached(html_path)
                self._send_bytes(content, 200, "text/html; charset=utf-8", enable_etag=True)
            except Exception as e:
                self._set_headers(500, "text/plain")
                self.wfile.write(f"Error loading PR details page: {e}".encode("utf-8"))
            return


        if path in ("/favicon.ico", "/assets/favicon.ico"):
            ico_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "favicon.ico")
            if os.path.exists(ico_path):
                content = _read_static_cached(ico_path)
                self._send_bytes(content, 200, "image/x-icon", enable_etag=True)
                return

        if path in ("/favicon.png", "/assets/icon.png"):
            png_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icon.png")
            if os.path.exists(png_path):
                content = _read_static_cached(png_path)
                self._send_bytes(content, 200, "image/png", enable_etag=True)
                return

        if path.startswith("/assets/"):
            filename = os.path.basename(path)
            asset_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", filename)
            if os.path.exists(asset_path):
                mime = "image/png" if filename.endswith(".png") else "image/x-icon"
                content = _read_static_cached(asset_path)
                self._send_bytes(content, 200, mime, enable_etag=True)
                return

        if path == "/api/status":
            query_params = parse_qs(parsed.query)
            if query_params.get("force_refresh", [""])[0].lower() in ("true", "1", "yes"):
                backend.refresh_pr_cache()
            data = backend.get_annotated_status()
            self._send_bytes(json.dumps(data).encode("utf-8"), 200, enable_etag=True)
            return

        if path in ("/api/pr/details", "/api/pr/logs"):
            query_params = parse_qs(parsed.query)
            pr_key = query_params.get("pr_key", [""])[0].strip()
            if not pr_key:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Missing 'pr_key' query parameter"}).encode("utf-8"))
                return
            details = backend.get_pr_details(pr_key)
            if details is None:
                self._set_headers(404)
                self.wfile.write(json.dumps({"error": f"Pull request '{pr_key}' not found"}).encode("utf-8"))
                return
            self._send_bytes(json.dumps(details).encode("utf-8"), 200, enable_etag=True)
            return

        if path == "/api/config":
            cfg_data = backend.config_manager.get_settings()
            self._send_bytes(json.dumps(cfg_data).encode("utf-8"), 200, enable_etag=True)
            return

        if path == "/api/coderabbit-auth":
            self._send_bytes(json.dumps(backend.get_coderabbit_auth_status()).encode("utf-8"), 200)
            return

        if path == "/api/coderabbit-accounts":
            accounts = backend.config_manager.get_coderabbit_accounts()
            acc_rate_limits = backend.state_manager.get_account_rate_limits()
            all_metrics = backend.state_manager.get_all_account_metrics()
            empty_metrics = {
                "total_reviews": 0,
                "approved_count": 0,
                "commented_count": 0,
                "error_count": 0,
                "avg_duration_seconds": 0.0,
                "last_reviewed_at": "",
            }
            safe_accounts = []

            def_rl = acc_rate_limits.get("default")
            def_metrics = all_metrics.get("default", empty_metrics)
            safe_accounts.append({
                "id": "default",
                "name": "Default (Global CLI)",
                "type": "cli",
                "region": "us",
                "enabled": True,
                "is_default": True,
                "profile_dir": os.path.expanduser("~/.coderabbit"),
                "api_key_masked": "",
                "has_key": False,
                "rate_limited": bool(def_rl),
                "cooldown_remaining": def_rl.get("remaining_seconds", 0) if def_rl else 0,
                "rate_limit_reason": def_rl.get("reason", "") if def_rl else "",
                "review_count": def_metrics.get("total_reviews", 0),
                "last_active": def_metrics.get("last_reviewed_at", ""),
                "metrics": def_metrics,
            })

            for a in accounts:
                acc_id = a.get("id", "")
                rl_info = acc_rate_limits.get(acc_id)
                acc_metrics = all_metrics.get(acc_id, empty_metrics)
                safe_accounts.append({
                    "id": acc_id,
                    "name": a.get("name"),
                    "type": a.get("type", "api_key"),
                    "region": a.get("region", "us"),
                    "enabled": a.get("enabled", True),
                    "is_default": False,
                    "profile_dir": a.get("profile_dir", ""),
                    "api_key_masked": f"{a.get('api_key')[:4]}...{a.get('api_key')[-4:]}" if a.get("api_key") and len(a.get("api_key")) > 8 else ("configured" if a.get("api_key") else ""),
                    "has_key": bool(a.get("api_key")),
                    "rate_limited": bool(rl_info),
                    "cooldown_remaining": rl_info.get("remaining_seconds", 0) if rl_info else 0,
                    "rate_limit_reason": rl_info.get("reason", "") if rl_info else "",
                    "verified_username": a.get("verified_username"),
                    "verified_email": a.get("verified_email"),
                    "verified_orgs": a.get("verified_orgs", []),
                    "review_count": acc_metrics.get("total_reviews", 0),
                    "last_active": acc_metrics.get("last_reviewed_at", ""),
                    "metrics": acc_metrics,
                })
            self._send_bytes(json.dumps(safe_accounts).encode("utf-8"), 200, enable_etag=True)
            return

        if path == "/api/coderabbit-accounts/history":
            query_params = parse_qs(parsed.query)
            acc_id = query_params.get("account_id", query_params.get("id", ["default"]))[0].strip() or "default"
            logs = backend.state_manager.get_account_logs(acc_id)
            metrics = backend.state_manager.get_account_metrics(acc_id)
            self._send_bytes(json.dumps({
                "account_id": acc_id,
                "metrics": metrics,
                "logs": logs
            }).encode("utf-8"), 200)
            return

        if path == "/api/review-history":
            query_params = parse_qs(parsed.query)
            limit = None
            if "limit" in query_params:
                try:
                    limit = int(query_params["limit"][0])
                except (ValueError, TypeError):
                    limit = None
            offset = 0
            if "offset" in query_params:
                try:
                    offset = max(0, int(query_params["offset"][0]))
                except (ValueError, TypeError):
                    offset = 0

            sort_order = query_params.get("sort_order", query_params.get("sort", ["desc"]))[0].strip() or "desc"
            sort_by = query_params.get("sort_by", ["time"])[0].strip() or "time"
            outcome = query_params.get("outcome", [None])[0]
            repo = query_params.get("repo", [None])[0]
            account_id = query_params.get("account_id", [None])[0]
            search = query_params.get("search", query_params.get("q", [None]))[0]
            time_range = query_params.get("time_range", [None])[0]

            history_data = backend.state_manager.get_all_review_history(
                limit=limit,
                offset=offset,
                sort_order=sort_order,
                sort_by=sort_by,
                outcome=outcome,
                repo=repo,
                account_id=account_id,
                search=search,
                time_range=time_range
            )
            self._send_bytes(json.dumps(history_data).encode("utf-8"), 200, enable_etag=True)
            return


        if path == "/api/repos":
            repos = backend.repository_service.get_repositories()
            self._send_bytes(json.dumps(repos).encode("utf-8"), 200, enable_etag=True)
            return

        if path.startswith("/reports/"):
            filename = os.path.basename(path)
            report_path = os.path.join(DEFAULT_REVIEWS_DIR, filename)
            if os.path.exists(report_path):
                content = _read_static_cached(report_path)
                self._send_bytes(content, 200, "text/html; charset=utf-8", enable_etag=True)
                return
            else:
                self._set_headers(404, "text/plain")
                self.wfile.write(b"Report not found")
                return

        if path == "/api/daily-summary":
            query_params = parse_qs(parsed.query)
            hours = 24
            if "hours" in query_params:
                try:
                    hours = max(1, min(168, int(query_params["hours"][0])))
                except (ValueError, TypeError):
                    hours = 24
            summary = backend.get_daily_summary(hours=hours)
            self._send_bytes(json.dumps(summary).encode("utf-8"), 200)
            return

        if path == "/api/daily-summary/snapshots":
            safe_snaps = backend.state_manager.get_daily_snapshot_summaries()
            self._send_bytes(json.dumps(safe_snaps).encode("utf-8"), 200)
            return

        if path.startswith("/api/daily-summary/snapshots/"):
            snap_id = path.replace("/api/daily-summary/snapshots/", "").strip()
            snap = backend.state_manager.get_daily_snapshot(snap_id)
            if snap:
                self._send_bytes(json.dumps(snap).encode("utf-8"), 200)
            else:
                self._set_headers(404)
                self.wfile.write(json.dumps({"error": f"Snapshot '{snap_id}' not found"}).encode("utf-8"))
            return

        if path == "/api/daily-summary/export":
            query_params = parse_qs(parsed.query)
            fmt = query_params.get("format", ["markdown"])[0].lower()
            snap_id = query_params.get("snapshot_id", [""])[0].strip()
            group = query_params.get("group", [""])[0].strip() or None
            author = query_params.get("author", [""])[0].strip() or None
            if snap_id:
                data = backend.state_manager.get_daily_snapshot(snap_id)
                if not data:
                    self._set_headers(404)
                    self.wfile.write(json.dumps({"error": "Snapshot not found"}).encode("utf-8"))
                    return
            else:
                data = backend.get_daily_summary()

            date_tag = data.get("date", now_app_tz().strftime("%Y-%m-%d"))
            if fmt == "html":
                rendered = format_html_summary(data).encode("utf-8")
                self._send_bytes(
                    rendered,
                    200,
                    "text/html; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="daily-summary-{date_tag}.html"'},
                )
                return
            else:
                rendered = format_markdown_summary(data, group=group, author=author).encode("utf-8")
                self._send_bytes(
                    rendered,
                    200,
                    "text/markdown; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="daily-summary-{date_tag}.md"'},
                )
                return

        self._set_headers(404, "text/plain")
        self.wfile.write(b"Not Found")

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            data = json.loads(body)
        except Exception:
            data = {}

        if path == "/api/trigger":
            force = data.get("force", False)
            pr_key = data.get("pr_key")
            accepted = backend.run_review_scan(force=force, pr_key=pr_key)
            self._set_headers(200 if accepted else 409)
            response_status = "queued" if accepted and pr_key else "triggered" if accepted else "already_queued_or_busy"
            self.wfile.write(json.dumps({"status": response_status, "force": force, "pr_key": pr_key}).encode("utf-8"))
            return

        if path == "/api/clear-rate-limit":
            backend.review_service.clear_rate_limit()
            self._set_headers(200)
            self.wfile.write(json.dumps({"status": "cleared"}).encode("utf-8"))
            return

        if path == "/api/queue/move-to-top":
            pr_key = data.get("pr_key")
            if not pr_key:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "pr_key is required"}).encode("utf-8"))
                return
            success = backend.review_service.move_queue_item_to_top(pr_key)
            self._set_headers(200 if success else 404)
            self.wfile.write(json.dumps({"success": success, "pr_key": pr_key}).encode("utf-8"))
            return

        if path == "/api/config" or path == "/api/settings":
            updated = backend.config_manager.update_settings(data)
            backend.github_client.set_token(backend.config_manager.get_github_token())
            self._set_headers(200)
            self.wfile.write(json.dumps(updated).encode("utf-8"))
            return

        if path == "/api/service/toggle":
            enabled = data.get("enabled", True)
            new_state = backend.config_manager.set_service_enabled(enabled)
            self._set_headers(200)
            self.wfile.write(json.dumps({"service_enabled": new_state}).encode("utf-8"))
            return

        if path == "/api/strict-approval/toggle":
            current = backend.config_manager.is_strict_approval()
            new_state = backend.config_manager.set_strict_approval(not current)
            self._set_headers(200)
            self.wfile.write(json.dumps({"strict_approval": new_state}).encode("utf-8"))
            return

        if path == "/api/strict-approval":
            enabled = data.get("strict", data.get("enabled", True))
            new_state = backend.config_manager.set_strict_approval(enabled)
            self._set_headers(200)
            self.wfile.write(json.dumps({"strict_approval": new_state}).encode("utf-8"))
            return

        if path == "/api/nitpick-mode/toggle":
            current = backend.config_manager.is_nitpick_mode()
            new_state = backend.config_manager.set_nitpick_mode(not current)
            self._set_headers(200)
            self.wfile.write(json.dumps({"nitpick_mode": new_state}).encode("utf-8"))
            return

        if path == "/api/nitpick-mode":
            enabled = data.get("enabled", data.get("nitpick_mode", True))
            new_state = backend.config_manager.set_nitpick_mode(enabled)
            self._set_headers(200)
            self.wfile.write(json.dumps({"nitpick_mode": new_state}).encode("utf-8"))
            return

        if path == "/api/repos/toggle":
            full_name = data.get("full_name")
            if not full_name:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Missing full_name"}).encode("utf-8"))
                return
            updated = backend.repository_service.toggle_repository(full_name, data.get("enabled"))
            self._set_headers(200)
            self.wfile.write(json.dumps(updated or {}).encode("utf-8"))
            return

        if path == "/api/repos/add":
            full_name = data.get("full_name", "").strip()
            if not full_name or "/" not in full_name:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Repository must be in 'owner/repo' format"}).encode("utf-8"))
                return

            # Instant GitHub API validation
            if not backend.repository_service.validate_repository(full_name):
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": f"Repository '{full_name}' not found or inaccessible with the configured GitHub token"}).encode("utf-8"))
                return

            repo_entry = backend.repository_service.add_repository(full_name)
            # Trigger immediate PR cache refresh
            backend.refresh_pr_cache()
            self._set_headers(200)
            self.wfile.write(json.dumps(repo_entry).encode("utf-8"))
            return

        if path == "/api/repos/remove":
            full_name = data.get("full_name", "").strip()
            removed = backend.repository_service.remove_repository(full_name)
            backend.refresh_pr_cache()
            self._set_headers(200)
            self.wfile.write(json.dumps({"removed": removed}).encode("utf-8"))
            return

        if path == "/api/repos/refresh":
            full_name = str(data.get("full_name") or "").strip()
            if not full_name or "/" not in full_name:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "Repository must be in 'owner/repo' format"}).encode("utf-8"))
                return
            try:
                prs = backend.refresh_repo_status(full_name)
            except ValueError as e:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
                return
            except Exception as e:
                self._set_headers(502)
                self.wfile.write(json.dumps({"error": f"Failed to refresh '{full_name}' from GitHub: {e}"}).encode("utf-8"))
                return
            if prs is None:
                self._set_headers(502)
                self.wfile.write(json.dumps({"error": f"Failed to refresh '{full_name}' from GitHub"}).encode("utf-8"))
                return
            self._set_headers(200)
            self.wfile.write(json.dumps({
                "full_name": full_name,
                "refreshed": True,
                "open_prs_count": len(prs),
            }).encode("utf-8"))
            return

        if path == "/api/pr/refresh":
            pr_key = str(data.get("pr_key") or "").strip()
            if not pr_key or "#" not in pr_key or "/" not in pr_key.split("#", 1)[0]:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "pr_key must be in 'owner/repo#number' format"}).encode("utf-8"))
                return
            try:
                result = backend.refresh_pr_status(pr_key)
            except ValueError as e:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
                return
            except Exception as e:
                self._set_headers(502)
                self.wfile.write(json.dumps({"error": f"Failed to refresh '{pr_key}' from GitHub: {e}"}).encode("utf-8"))
                return
            self._set_headers(200)
            self.wfile.write(json.dumps({**result, "refreshed": True}).encode("utf-8"))
            return

        if path == "/api/coderabbit-accounts/add":
            account = backend.config_manager.add_coderabbit_account(data)
            self._set_headers(200)
            self.wfile.write(json.dumps(account).encode("utf-8"))
            return

        if path == "/api/coderabbit-accounts/update":
            acc_id = data.get("id")
            if not acc_id:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "id is required"}).encode("utf-8"))
                return
            updated = backend.config_manager.update_coderabbit_account(acc_id, data)
            if not updated:
                self._set_headers(404)
                self.wfile.write(json.dumps({"error": "Account not found"}).encode("utf-8"))
                return
            self._set_headers(200)
            self.wfile.write(json.dumps(updated).encode("utf-8"))
            return

        if path == "/api/coderabbit-accounts/remove":
            acc_id = data.get("id")
            if not acc_id:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "id is required"}).encode("utf-8"))
                return
            removed = backend.config_manager.remove_coderabbit_account(acc_id)
            backend.state_manager.clear_rate_limit(acc_id)
            self._set_headers(200)
            self.wfile.write(json.dumps({"removed": removed, "id": acc_id}).encode("utf-8"))
            return

        if path == "/api/coderabbit-accounts/test":
            acc_id = data.get("id")
            target_account = None
            if acc_id == "default":
                target_account = {"id": "default", "name": "Default (Global CLI)", "type": "cli"}
            elif acc_id:
                target_account = next((a for a in backend.config_manager.get_coderabbit_accounts() if a.get("id") == acc_id), None)
            else:
                target_account = data

            if not target_account:
                self._set_headers(404)
                self.wfile.write(json.dumps({"error": "Account not found"}).encode("utf-8"))
                return

            result = backend.test_coderabbit_account_auth(target_account)
            self._set_headers(200)
            self.wfile.write(json.dumps(result).encode("utf-8"))
            return

        if path == "/api/coderabbit-accounts/clear-cooldown":
            acc_id = data.get("id")
            backend.state_manager.clear_rate_limit(acc_id)
            self._set_headers(200)
            self.wfile.write(json.dumps({"status": "cooldown_cleared", "id": acc_id}).encode("utf-8"))
            return

        if path == "/api/coderabbit-accounts/clear-history":
            acc_id = data.get("id") or data.get("account_id") or "default"
            backend.state_manager.clear_account_logs(acc_id)
            self._set_headers(200)
            self.wfile.write(json.dumps({"status": "history_cleared", "id": acc_id}).encode("utf-8"))
            return

        if path == "/api/review-history/clear":
            log_id = data.get("log_id") or data.get("id")
            if log_id:
                deleted = backend.state_manager.delete_review_history_entry(log_id)
                self._set_headers(200 if deleted else 404)
                self.wfile.write(json.dumps({"status": "deleted" if deleted else "not_found", "log_id": log_id}).encode("utf-8"))
            else:
                cleared_count = backend.state_manager.clear_all_review_history()
                self._set_headers(200)
                self.wfile.write(json.dumps({"status": "all_cleared", "count": cleared_count}).encode("utf-8"))
            return

        if path == "/api/daily-summary/snapshot":
            snap = backend.create_daily_snapshot()
            self._set_headers(200)
            self.wfile.write(json.dumps(snap).encode("utf-8"))
            return

        if path == "/api/daily-summary/snapshots/delete":
            snap_id = data.get("id") or data.get("snapshot_id")
            if not snap_id:
                self._set_headers(400)
                self.wfile.write(json.dumps({"error": "id is required"}).encode("utf-8"))
                return
            deleted = backend.state_manager.delete_daily_snapshot(snap_id)
            self._set_headers(200 if deleted else 404)
            self.wfile.write(json.dumps({"deleted": deleted, "id": snap_id}).encode("utf-8"))
            return

        self._set_headers(404, "text/plain")
        self.wfile.write(b"Not Found")


def run_server(host: str = HOST, port: int = PORT):
    global backend
    backend = DashboardBackend()
    server_address = (host, port)
    httpd = ThreadedHTTPServer(server_address, DashboardRequestHandler)
    logger.info("CodeRabbit Auto-Review Dashboard running on http://%s:%d", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down server...")
        httpd.shutdown()

if __name__ == "__main__":
    run_server()
