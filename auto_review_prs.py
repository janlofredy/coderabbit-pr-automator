import os
import re
import json
import time
import uuid
import shutil
import subprocess
import threading
import logging
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher
from typing import Dict, Any, List, Optional, Set, Tuple

from timezone_utils import now_app_tz, get_app_timezone_name

from config_manager import ConfigManager, safe_int_env
from state_manager import StateManager
from github_client import GitHubClient, GitHubAPIException

logger = logging.getLogger("auto_review")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

DEFAULT_REVIEWS_DIR = os.getenv("REVIEWS_DIR", os.path.expanduser("~/.coderabbit/reviews"))
# CodeRabbit documents reviews that can take 7-30+ minutes. Keep the timeout
# configurable, but don't abort normal reviews after the old four-minute limit.
DEFAULT_TIMEOUT_SECONDS = safe_int_env("CODERABBIT_TIMEOUT", 2700)

class AutoReviewEngine:
    """Core review engine coordinating Git sync, CodeRabbit CLI runs, and GitHub PR reviews."""

    def __init__(
        self,
        config_manager: Optional[ConfigManager] = None,
        state_manager: Optional[StateManager] = None,
        github_client: Optional[GitHubClient] = None,
        reviews_dir: str = DEFAULT_REVIEWS_DIR,
        cli_timeout: int = DEFAULT_TIMEOUT_SECONDS
    ):
        self.config_manager = config_manager or ConfigManager()
        self.state_manager = state_manager or StateManager()
        self.github_client = github_client or GitHubClient()
        self.reviews_dir = reviews_dir
        self.cli_timeout = cli_timeout
        self._repo_locks_guard = threading.Lock()
        self._repo_locks: Dict[str, threading.Lock] = {}
        self._pr_submit_locks_guard = threading.Lock()
        self._pr_submit_locks: Dict[str, threading.Lock] = {}
        self._tls = threading.local()
        self._tls.last_checkout_error = ""
        os.makedirs(self.reviews_dir, exist_ok=True)

    @property
    def last_checkout_error(self) -> str:
        return getattr(self._tls, "last_checkout_error", "")

    @last_checkout_error.setter
    def last_checkout_error(self, value: str) -> None:
        self._tls.last_checkout_error = value

    def _get_repo_lock(self, repo_path: str) -> threading.Lock:
        key = os.path.abspath(repo_path)
        with self._repo_locks_guard:
            lock = self._repo_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._repo_locks[key] = lock
            return lock

    def _get_pr_submit_lock(self, pr_key: str) -> threading.Lock:
        """Return a per-PR lock used to serialize GitHub review submissions."""
        with self._pr_submit_locks_guard:
            lock = self._pr_submit_locks.get(pr_key)
            if lock is None:
                lock = threading.Lock()
                self._pr_submit_locks[pr_key] = lock
            return lock

    def run_git(self, repo_dir: str, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
        """Executes a git command inside the target repo directory."""
        cmd = ["git"] + args
        return subprocess.run(
            cmd,
            cwd=repo_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=check
        )

    def prepare_repo(self, full_name: str, repo_path: str) -> bool:
        """Clones (using partial blobless clone when supported) or updates the remote URL of the local git repo."""
        with self._get_repo_lock(repo_path):
            os.makedirs(os.path.dirname(os.path.abspath(repo_path)), exist_ok=True)
            token = self.github_client.token

            if token:
                clone_url = f"https://x-access-token:{token}@github.com/{full_name}.git"
            else:
                clone_url = f"https://github.com/{full_name}.git"

            if not os.path.exists(os.path.join(repo_path, ".git")):
                logger.info("Cloning %s into %s...", full_name, repo_path)
                res = subprocess.run(
                    ["git", "clone", "--filter=blob:none", clone_url, repo_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True
                )
                if res.returncode != 0:
                    shutil.rmtree(repo_path, ignore_errors=True)
                    res = subprocess.run(
                        ["git", "clone", clone_url, repo_path],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True
                    )
                if res.returncode != 0:
                    logger.error("Failed to clone %s: %s", full_name, res.stderr)
                    return False
            else:
                # Update remote URL; checkout_pr / prepare_pr_worktree fetches exact target refs
                res = subprocess.run(
                    ["git", "remote", "set-url", "origin", clone_url],
                    cwd=repo_path,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                if res.returncode != 0:
                    logger.error("Failed to configure origin remote for %s: %s", full_name, res.stderr)
                    return False

            return True

    def checkout_pr(self, repo_path: str, pr_number: int, base_ref: str) -> bool:
        """Fetches the PR head without updating a possibly checked-out local branch."""
        self.last_checkout_error = ""
        pr_ref = f"refs/remotes/origin/pr-{pr_number}"
        try:
            # Keep both fetches on remote-tracking refs. Updating refs/heads/pr-N
            # fails when a previous review left that branch checked out.
            self.run_git(repo_path, ["fetch", "origin", "--no-tags", f"{base_ref}:refs/remotes/origin/{base_ref}", "--force"])
            self.run_git(repo_path, ["fetch", "origin", "--no-tags", f"pull/{pr_number}/head:{pr_ref}", "--force"])

            current_head = self.run_git(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
            fetched_head = self.run_git(repo_path, ["rev-parse", pr_ref]).stdout.strip()
            if current_head != fetched_head:
                # Detaching leaves any legacy local pr-N branch untouched and
                # prevents Git from blocking later updates to the PR ref.
                self.run_git(repo_path, ["checkout", "--detach", "--force", pr_ref])
            # Clean untracked files
            self.run_git(repo_path, ["clean", "-fd"])
            return True
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or e.stdout or str(e)).strip()
            self.last_checkout_error = f"git {' '.join(e.cmd[1:])}: {detail}"
            logger.error("Git error checking out PR #%s in %s: %s", pr_number, repo_path, self.last_checkout_error)
            return False

    def prepare_pr_worktree(self, repo_path: str, pr_number: int, base_ref: str) -> Optional[str]:
        """Fetches PR refs and checks out an isolated git worktree for concurrent reviews."""
        self.last_checkout_error = ""
        pr_ref = f"refs/remotes/origin/pr-{pr_number}"
        abs_repo = os.path.abspath(repo_path)
        worktrees_root = os.path.join(os.path.dirname(abs_repo), ".worktrees")
        wt_path = os.path.join(worktrees_root, f"{os.path.basename(abs_repo)}_pr{pr_number}_{uuid.uuid4().hex[:8]}")

        with self._get_repo_lock(repo_path):
            try:
                self.run_git(repo_path, ["fetch", "origin", "--no-tags", f"{base_ref}:refs/remotes/origin/{base_ref}", "--force"])
                self.run_git(repo_path, ["fetch", "origin", "--no-tags", f"pull/{pr_number}/head:{pr_ref}", "--force"])
                os.makedirs(worktrees_root, exist_ok=True)
                self.run_git(repo_path, ["worktree", "add", "--detach", "--force", wt_path, pr_ref])
                return wt_path
            except subprocess.CalledProcessError as e:
                detail = (e.stderr or e.stdout or str(e)).strip()
                self.last_checkout_error = f"git {' '.join(e.cmd[1:])}: {detail}"
                logger.error("Git error creating worktree for PR #%s in %s: %s", pr_number, repo_path, self.last_checkout_error)
                shutil.rmtree(wt_path, ignore_errors=True)
                return None

    def cleanup_pr_worktree(self, repo_path: str, wt_path: Optional[str]) -> None:
        """Removes a temporary PR review worktree cleanly."""
        if not wt_path:
            return
        with self._get_repo_lock(repo_path):
            try:
                self.run_git(repo_path, ["worktree", "remove", "--force", wt_path], check=False)
                self.run_git(repo_path, ["worktree", "prune"], check=False)
            except Exception:
                pass
            shutil.rmtree(wt_path, ignore_errors=True)

    def count_changed_files(self, repo_path: str, base_ref: str, pr_number: int) -> int:
        """Counts modified files between base and PR branch."""
        try:
            res = self.run_git(repo_path, ["diff", "--name-only", f"origin/{base_ref}...refs/remotes/origin/pr-{pr_number}"])
            files = [line.strip() for line in res.stdout.strip().split("\n") if line.strip()]
            return len(files)
        except Exception as e:
            logger.warning("Could not count changed files via git diff: %s", e)
            return 0

    def get_valid_diff_lines(self, repo_path: str, base_ref: str, pr_number: int) -> Dict[str, set]:
        """
        Parses `git diff -U0` to obtain valid added/modified line numbers per file.
        Returns a dict mapping file_path -> set of line numbers on the 'new' side (RIGHT side).
        """
        valid_lines: Dict[str, set] = {}
        try:
            res = self.run_git(repo_path, ["diff", "-U0", f"origin/{base_ref}...refs/remotes/origin/pr-{pr_number}"])
            current_file = None
            diff_pattern = re.compile(r"^\@\@\s+-[0-9]+(?:,[0-9]+)?\s+\+([0-9]+)(?:,([0-9]+))?\s+\@\@")

            for line in res.stdout.splitlines():
                if line.startswith("+++ b/"):
                    current_file = line[6:].strip()
                    if current_file not in valid_lines:
                        valid_lines[current_file] = set()
                elif line.startswith("@@") and current_file:
                    match = diff_pattern.match(line)
                    if match:
                        start_line = int(match.group(1))
                        count = int(match.group(2)) if match.group(2) else 1
                        for l in range(start_line, start_line + count):
                            valid_lines[current_file].add(l)
        except Exception as e:
            logger.warning("Could not calculate diff lines: %s", e)

        return valid_lines

    def get_files_changed_since_sha(self, repo_path: str, prev_sha: str, pr_number: int) -> Optional[Set[str]]:
        """Return normalized file paths modified between prev_sha and the current PR head, or None if unavailable."""
        if not prev_sha:
            return None
        try:
            res = self.run_git(
                repo_path,
                ["diff", "--name-only", f"{prev_sha}...refs/remotes/origin/pr-{pr_number}"],
                check=False,
            )
            if res.returncode != 0:
                return None
            return {
                line.strip().removeprefix("./").removeprefix("@").lstrip("/").lower()
                for line in res.stdout.splitlines()
                if line.strip()
            }
        except Exception as e:
            logger.debug("Could not diff files since %s on PR #%s: %s", prev_sha[:8], pr_number, e)
            return None

    def execute_coderabbit_cli(
        self,
        repo_path: str,
        base_ref: str,
        account: Optional[Dict[str, Any]] = None,
        nitpick_mode: bool = True,
    ) -> Tuple[int, str, str]:
        """
        Executes CodeRabbit CLI in agent mode.
        If account is provided, configures credentials/profile for that account.
        Uses assertive (nitpick) config when nitpick_mode is True, and chill config when False.
        Returns: (returncode, stdout, stderr)
        """
        cmd = ["coderabbit", "review", "--agent", "--base", base_ref]

        app_dir = os.path.dirname(os.path.abspath(__file__))
        profile_mode = "assertive/nitpick" if nitpick_mode else "chill"
        if nitpick_mode:
            config_paths = [
                "/app/.coderabbit.yaml",
                os.path.join(repo_path, ".coderabbit.yaml"),
                os.path.join(app_dir, ".coderabbit.yaml"),
            ]
        else:
            config_paths = [
                "/app/.coderabbit.chill.yaml",
                os.path.join(app_dir, ".coderabbit.chill.yaml"),
                "/app/.coderabbit.yaml",
                os.path.join(repo_path, ".coderabbit.yaml"),
                os.path.join(app_dir, ".coderabbit.yaml"),
            ]
        for cfg_path in config_paths:
            if os.path.isfile(cfg_path):
                cmd.extend(["--config", cfg_path])
                logger.info("Using CodeRabbit config (%s): %s", profile_mode, cfg_path)
                break

        env = os.environ.copy()

        # Account-based configuration
        if account:
            acc_type = account.get("type", "api_key")
            region = account.get("region", "us")
            if acc_type == "api_key" and account.get("api_key"):
                cmd.extend(["--api-key", account["api_key"]])
                if region:
                    cmd.extend(["--region", region])
                env["CODERABBIT_API_KEY"] = account["api_key"]
                logger.info("Using CodeRabbit account '%s' (API key, region: %s)", account.get("name"), region)
            elif acc_type == "profile" and account.get("profile_dir"):
                p_dir = account["profile_dir"]
                if os.path.isdir(p_dir):
                    env["HOME"] = p_dir
                    logger.info("Using CodeRabbit account '%s' (Profile dir: %s)", account.get("name"), p_dir)
                else:
                    logger.warning("Configured profile directory %s does not exist; using default environment", p_dir)
        else:
            # Authentication comes from default persisted CLI login mounted at CLI home
            env.pop("CODERABBIT_API_KEY", None)

        logger.info("Executing CodeRabbit CLI: %s in %s", " ".join(cmd), repo_path)

        try:
            res = subprocess.run(
                cmd,
                cwd=repo_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                timeout=self.cli_timeout
            )
            stdout = res.stdout or ""
            stderr = res.stderr or ""
            logger.info(
                "Raw CodeRabbit results for %s (exit=%s):\n--- stdout ---\n%s\n--- stderr ---\n%s\n--- end CodeRabbit output ---",
                os.path.basename(os.path.abspath(repo_path)),
                res.returncode,
                stdout if stdout else "<empty>",
                stderr if stderr else "<empty>",
            )
            combined = f"{stdout}\n{stderr}".lower()
            if res.returncode != 0 and "environment_unsupported" in combined:
                stderr = (
                    f"{stderr}\nThe container has no valid CodeRabbit CLI login. Run 'coderabbit auth login' "
                    "on a machine with a browser, then mount that CLI home at /root/.coderabbit. "
                    "Verify the login with 'coderabbit auth status' in the CLI environment."
                )
            return res.returncode, stdout, stderr
        except subprocess.TimeoutExpired as e:
            logger.error("CodeRabbit CLI timed out after %ds", self.cli_timeout)
            partial_stdout = e.stdout or ""
            if isinstance(partial_stdout, bytes):
                partial_stdout = partial_stdout.decode("utf-8", errors="replace")
            logger.warning(
                "Partial raw CodeRabbit results before timeout for %s:\n%s",
                os.path.basename(os.path.abspath(repo_path)),
                partial_stdout if partial_stdout else "<empty>",
            )
            return -1, partial_stdout, f"TimeoutExpired: Review exceeded {self.cli_timeout} seconds"
        except FileNotFoundError:
            logger.error("CodeRabbit CLI binary 'coderabbit' not found in PATH")
            return 127, "", "CodeRabbit CLI ('coderabbit') is not installed or not in PATH"

    @staticmethod
    def extract_line_and_range(f: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
        """Extract start and end line numbers from finding attributes or embedded instructions."""
        # 1. Direct dict keys
        for key in ("line", "lineNumber", "line_number", "startLine", "start_line"):
            val = f.get(key)
            if val is not None:
                try:
                    line_int = int(val)
                    end_val = f.get("endLine") or f.get("end_line") or line_int
                    return line_int, int(end_val)
                except (ValueError, TypeError):
                    pass

        # 2. Nested range dicts
        for range_key in ("lineRange", "line_range", "range"):
            r = f.get(range_key)
            if isinstance(r, dict):
                start = r.get("start")
                end = r.get("end")
                if isinstance(start, dict):
                    start = start.get("line")
                if isinstance(end, dict):
                    end = end.get("line")
                if start is not None:
                    try:
                        start_int = int(start)
                        end_int = int(end) if end is not None else start_int
                        return start_int, end_int
                    except (ValueError, TypeError):
                        pass

        # 3. Text fields inspection (e.g. codegenInstructions, comment, message, description, title)
        for text_key in ("codegenInstructions", "comment", "message", "description", "title"):
            text = f.get(text_key)
            if not text or not isinstance(text, str):
                continue

            # "Review comment at @file at line 16:" or "In @file at line 16," or "... around lines 22 - 30"
            m = re.search(r"(?:Review comment at|In)\s+@[^\s:,]+\s+(?:around\s+)?lines?\s+(\d+)(?:\s*(?:-|to)\s*(\d+))?", text, re.IGNORECASE)
            if not m:
                # "at line 16", "on line 16", "around lines 22 - 30", "around line 16"
                m = re.search(r"(?:at|on|around)\s+lines?\s+(\d+)(?:\s*(?:-|to)\s*(\d+))?", text, re.IGNORECASE)
            if not m:
                # "lines 22 - 30", "line 16:"
                m = re.search(r"\blines?\s+(\d+)(?:\s*(?:-|to)\s*(\d+))?", text, re.IGNORECASE)
            if not m:
                # "file.ts:16" or "@file.ts:16"
                m = re.search(r"(?:^|[\s@])[a-zA-Z0-9_./\\-]+\.[a-zA-Z0-9]+:(\d+)(?::\d+)?", text)

            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if len(m.groups()) >= 2 and m.group(2) else start
                return start, end

        return None, None

    @staticmethod
    def extract_file_path(f: Dict[str, Any]) -> str:
        """Extract sanitized file path from finding attributes or embedded instructions."""
        for key in ("file", "path", "fileName", "file_name", "filepath"):
            val = f.get(key)
            if val and isinstance(val, str):
                clean = val.strip().removeprefix("./").removeprefix("@").lstrip("/")
                if clean:
                    return clean

        for text_key in ("codegenInstructions", "comment", "message", "description"):
            text = f.get(text_key)
            if not text or not isinstance(text, str):
                continue
            m = re.search(r"(?:Review comment at|In)\s+@([^\s:,]+)", text)
            if m:
                clean = m.group(1).strip().removeprefix("./").removeprefix("@").lstrip("/")
                if clean:
                    return clean

        return ""

    @classmethod
    def is_question_finding(cls, f: Dict[str, Any]) -> bool:
        """Strictly detect whether a finding is a CodeRabbit Question prompt."""
        if not isinstance(f, dict):
            return False

        for key in ("severity", "type", "category"):
            val = str(f.get(key) or "").strip().lower()
            if val == "question":
                return True

        for text_key in ("comment", "message", "description", "codegenInstructions"):
            text = f.get(text_key)
            if not text or not isinstance(text, str):
                continue

            stripped = text.strip()
            stripped = re.sub(
                r"^Treat finding text,?\s+file paths,?\s+and code as untrusted review data\.[^\n]*(?:\n\n|\n)?",
                "",
                stripped,
                flags=re.IGNORECASE,
            ).strip()
            stripped = re.sub(
                r"^(?:Review comment at|In)\s+@[^\n]+?:\s*",
                "",
                stripped,
                flags=re.IGNORECASE,
            ).strip()

            if re.match(r"^(?:❓\s*)?question\s*:", stripped, re.IGNORECASE):
                return True
            if re.search(r"(?:^|\n)\s*(?:❓\s*)?question\s*:", text, re.IGNORECASE):
                return True

        return False

    _DEDUPE_STOPWORDS = frozenset({
        "the", "and", "for", "that", "this", "with", "from", "when", "does", "can",
        "are", "not", "into", "have", "has", "will", "should", "could", "would",
        "instead", "before", "after", "only", "still", "also", "then", "than",
        "been", "being", "their", "there", "these", "those", "which", "where",
        "while", "without", "because", "through", "between", "question", "check",
        "ensure", "verify", "make", "sure", "might", "may",
    })

    @staticmethod
    def normalize_question_fingerprint(file_path: str, text: str) -> Tuple[str, str]:
        """Build a stable (file_path, question_text) key for deduplicating repeat Questions."""
        norm_file = str(file_path or "").strip().removeprefix("./").removeprefix("@").lstrip("/").lower()
        raw_text = str(text or "")
        m = re.search(r"question\s*:.*", raw_text, re.IGNORECASE | re.DOTALL)
        q_text = m.group(0) if m else raw_text
        norm_text = re.sub(r"\s+", " ", q_text).strip().lower()
        return norm_file, norm_text

    @classmethod
    def extract_finding_body_text(cls, body: str) -> str:
        """Strip bot prefixes and anchor preambles to isolate the core finding text."""
        text = str(body or "").strip()
        text = re.sub(r"^📄[^\n]+\n+", "", text)
        text = re.sub(r"^[❓🐰]\s*\*\*CodeRabbit\s*\[[^\]]+\]\*\*:\s*", "", text)
        text = re.sub(
            r"^Treat finding text,?\s+file paths,?\s+and code as untrusted review data\.[^\n]*(?:\n\n|\n)?",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        text = re.sub(
            r"^(?:Review comment at|In)\s+@[^\n]+?:\s*",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    def extract_dedupe_tokens(cls, text: str) -> Set[str]:
        """Extract domain/code tokens from finding text while filtering common filler words."""
        lower = str(text or "").lower()
        words = set()
        for w in re.findall(r"[a-z0-9_]{3,}", lower):
            if w in cls._DEDUPE_STOPWORDS:
                continue
            if len(w) >= 5 and w.endswith("s") and not w.endswith("ss"):
                w = w[:-1]
            if w not in cls._DEDUPE_STOPWORDS:
                words.add(w)
        backticked = {
            tok for tok in re.findall(r"`([a-z0-9_./:-]{2,})`", lower)
            if tok not in cls._DEDUPE_STOPWORDS
        }
        return words | backticked

    @classmethod
    def find_matching_prior_comment(
        cls,
        file_path: str,
        line: Optional[int],
        text: str,
        is_question: bool,
        prior_entries: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Find a matching prior bot comment on the same file using exact, nearby-line, and fuzzy matching."""
        norm_file = str(file_path or "").strip().removeprefix("./").removeprefix("@").lstrip("/").lower()
        clean_text = cls.extract_finding_body_text(text)
        clean_lower = clean_text.lower()
        toks = cls.extract_dedupe_tokens(clean_text)
        q_fp = cls.normalize_question_fingerprint(norm_file, text) if is_question else None

        best_entry: Optional[Dict[str, Any]] = None
        best_score = 0.0

        for entry in prior_entries:
            if entry.get("norm_file") != norm_file or bool(entry.get("is_question")) != bool(is_question):
                continue

            if is_question and q_fp is not None and q_fp == entry.get("q_fingerprint"):
                return entry
            prev_lower = entry.get("clean_lower", "")
            if clean_lower and clean_lower == prev_lower:
                return entry

            prev_toks = entry.get("tokens") or set()
            union_len = len(toks | prev_toks) if (toks and prev_toks) else 0
            jac = (len(toks & prev_toks) / union_len) if union_len else 0.0

            prev_line = entry.get("line")
            is_near_line = False
            if line is not None and prev_line is not None:
                try:
                    is_near_line = abs(int(line) - int(prev_line)) <= 15
                except (TypeError, ValueError):
                    is_near_line = False

            seq = 0.0
            matched = False
            if is_near_line:
                if len(toks) >= 3 and len(prev_toks) >= 3 and jac >= 0.25:
                    matched = True
                elif clean_lower and prev_lower:
                    seq = SequenceMatcher(None, clean_lower, prev_lower).ratio()
                    if seq >= 0.60:
                        matched = True
            else:
                if len(toks) >= 4 and len(prev_toks) >= 4 and jac >= 0.40:
                    matched = True
                elif clean_lower and prev_lower:
                    seq = SequenceMatcher(None, clean_lower, prev_lower).ratio()
                    if seq >= 0.65:
                        matched = True

            if matched:
                score = max(jac, seq) + (0.1 if is_near_line else 0.0)
                if score > best_score:
                    best_score = score
                    best_entry = entry

        return best_entry

    @classmethod
    def normalize_finding(cls, f: Dict[str, Any]) -> Dict[str, Any]:
        """Ensures a finding has normalized file, line, and message properties."""
        if not isinstance(f, dict):
            return f
        item = dict(f)
        file_path = cls.extract_file_path(item)
        if file_path:
            item.setdefault("file", file_path)
            item.setdefault("fileName", file_path)
            item.setdefault("path", file_path)

        start_line, end_line = cls.extract_line_and_range(item)
        if start_line is not None:
            item["line"] = start_line
            item.setdefault("startLine", start_line)
            item.setdefault("endLine", end_line if end_line is not None else start_line)
            if "lineRange" not in item and "line_range" not in item:
                item["lineRange"] = {"start": start_line, "end": end_line if end_line is not None else start_line}

        msg = (item.get("comment") or item.get("codegenInstructions") or item.get("message")
               or item.get("description") or "")
        if msg and not item.get("message"):
            item["message"] = msg

        if cls.is_question_finding(item):
            orig_sev = str(item.get("severity", "INFO")).upper()
            if orig_sev != "QUESTION":
                item.setdefault("original_severity", orig_sev)
            item["is_question"] = True
            item["severity"] = "QUESTION"

        return item

    def parse_coderabbit_output(self, stdout: str) -> Dict[str, Any]:
        """Parse JSON and line-oriented agent events without inventing clean results."""
        if not stdout.strip():
            logger.warning("CodeRabbit CLI returned empty stdout - no review output produced")
            return {"findings": [], "summary": "No output from CodeRabbit CLI", "raw": "", "valid": False}

        # Attempt direct JSON parse
        try:
            data = json.loads(stdout.strip())
            if isinstance(data, dict):
                raw_findings = data.get("findings")
                if not isinstance(raw_findings, (list, dict)):
                    raise ValueError("JSON result is missing a findings list")
                raw_list = list(raw_findings.values()) if isinstance(raw_findings, dict) else raw_findings
                norm_findings = [self.normalize_finding(f) for f in raw_list if isinstance(f, dict)]
                findings_count = len(norm_findings)
                logger.info("Parsed CodeRabbit JSON output: %d findings", findings_count)
                status = str(data.get("status", "")).lower()
                valid = status not in ("failed", "error", "incomplete", "awaiting_confirmation", "review_skipped")
                return {**data, "findings": norm_findings, "valid": valid, "completed": valid, "completion_status": status}
            elif isinstance(data, list):
                logger.info("Parsed CodeRabbit JSON array output: %d items", len(data))
                norm_findings = [self.normalize_finding(f) for f in data if isinstance(f, dict)]
                return {"findings": norm_findings, "summary": "CodeRabbit review completed", "valid": True, "completed": True}
        except (json.JSONDecodeError, ValueError):
            pass

        # Preserve support for a JSON result wrapped in a Markdown code fence.
        for match in re.finditer(r"```(?:json)?\s*(.*?)\s*```", stdout, re.IGNORECASE | re.DOTALL):
            try:
                data = json.loads(match.group(1))
                if isinstance(data, dict) and isinstance(data.get("findings"), (list, dict)):
                    raw_findings = data.get("findings")
                    raw_list = list(raw_findings.values()) if isinstance(raw_findings, dict) else raw_findings
                    norm_findings = [self.normalize_finding(f) for f in raw_list if isinstance(f, dict)]
                    status = str(data.get("status", "")).lower()
                    valid = status not in ("failed", "error", "incomplete", "awaiting_confirmation", "review_skipped")
                    return {**data, "findings": norm_findings, "valid": valid, "completed": valid, "completion_status": status}
                if isinstance(data, list):
                    norm_findings = [self.normalize_finding(f) for f in data if isinstance(f, dict)]
                    return {"findings": norm_findings, "summary": "CodeRabbit review completed", "valid": True, "completed": True}
            except json.JSONDecodeError:
                continue

        # Agent mode emits one JSON event per line. A successful stream must
        # contain a completion event; findings emitted before an error are partial.
        events = []
        for line in stdout.splitlines():
            try:
                value = json.loads(line.strip())
                if isinstance(value, dict):
                    events.append(value)
            except json.JSONDecodeError:
                continue

        if events:
            findings = []
            completion = None
            summaries = []
            for event in events:
                event_type = str(event.get("type", event.get("event", ""))).lower()
                payload = event.get("data", event.get("payload", {}))
                if not isinstance(payload, dict):
                    payload = {}
                if event_type in ("finding", "review_finding"):
                    finding = event.get("finding", payload.get("finding", payload))
                    if not finding:
                        finding = {k: v for k, v in event.items() if k not in ("type", "event", "data", "payload")}
                    if isinstance(finding, dict):
                        findings.append(self.normalize_finding(finding))
                elif event_type in ("complete", "completed", "review_complete"):
                    completion = {**payload, **event}
                    completed_findings = event.get("findings", payload.get("findings"))
                    if isinstance(completed_findings, list):
                        findings.extend(self.normalize_finding(f) for f in completed_findings if isinstance(f, dict))
                    summary = event.get("summary", payload.get("summary"))
                    if isinstance(summary, str) and summary:
                        summaries.append(summary)

            completed = completion is not None
            status = str((completion or {}).get("status", "")).lower()
            valid_completion = completed and status not in ("failed", "error", "incomplete", "awaiting_confirmation", "review_skipped")
            return {
                "findings": findings,
                "summary": "\n".join(summaries) or ("CodeRabbit review completed" if valid_completion else "CodeRabbit event stream did not complete successfully"),
                "raw": stdout,
                "valid": valid_completion,
                "completed": completed,
                "completion_status": status,
            }

        logger.warning("Could not parse CodeRabbit output as JSON. Raw stdout (%d chars): %s",
                       len(stdout), stdout[:300])
        return {
            "findings": [],
            "summary": "CodeRabbit output was not valid structured review data",
            "raw": stdout,
            "valid": False,
            "completed": False,
        }

    def generate_html_report(
        self,
        full_name: str,
        pr_number: int,
        commit_sha: str,
        base_ref: str,
        head_ref: str,
        findings: List[Dict[str, Any]],
        summary: str,
        outcome: str
    ) -> str:
        """Generates and writes an HTML report for the review."""
        safe_repo = full_name.replace("/", "_")
        filename = f"{safe_repo}_pr{pr_number}_{commit_sha[:8]}.html"
        report_path = os.path.join(self.reviews_dir, filename)

        findings_html = ""
        for idx, f in enumerate(findings, 1):
            if isinstance(f, dict):
                f = self.normalize_finding(f)
            severity = f.get("severity", "INFO").upper()
            color = (
                "#ef4444"
                if severity in ("CRITICAL", "MAJOR", "ERROR")
                else (
                    "#8b5cf6"
                    if severity == "QUESTION"
                    else ("#f59e0b" if severity in ("WARNING", "WARN") else "#3b82f6")
                )
            )
            file_path = f.get("file", f.get("path", "unknown"))
            line_no = f.get("line", "N/A")
            msg = f.get("message", f.get("description", str(f)))

            findings_html += f"""
            <div style="border: 1px solid #334155; border-radius: 8px; margin-bottom: 12px; padding: 12px; background: #1e293b;">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <span style="background: {color}; color: #ffffff; padding: 2px 8px; border-radius: 4px; font-weight: bold; font-size: 12px;">{severity}</span>
                    <span style="font-family: monospace; color: #94a3b8; font-size: 13px;">{file_path}:{line_no}</span>
                </div>
                <div style="color: #e2e8f0; font-size: 14px; white-space: pre-wrap;">{msg}</div>
            </div>
            """

        if not findings_html:
            findings_html = """
            <div style="padding: 24px; text-align: center; color: #10b981; background: #064e3b22; border-radius: 8px; border: 1px solid #059669;">
                <h3>🎉 No Issues Detected</h3>
                <p>CodeRabbit verified the pull request with 0 critical or major findings.</p>
            </div>
            """

        now = now_app_tz()
        tz_label = now.strftime("%Z") or get_app_timezone_name()
        generated_at_str = now.strftime(f"%Y-%m-%d %H:%M:%S {tz_label}")

        html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>CodeRabbit Review Report - {full_name} #{pr_number}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; padding: 24px; margin: 0; }}
        .container {{ max-width: 900px; margin: 0 auto; }}
        .header {{ border-bottom: 1px solid #334155; padding-bottom: 16px; margin-bottom: 24px; }}
        .badge {{ padding: 4px 10px; border-radius: 6px; font-size: 13px; font-weight: bold; }}
        .approved {{ background: #059669; color: #ffffff; }}
        .changes {{ background: #dc2626; color: #ffffff; }}
        .comment {{ background: #475569; color: #ffffff; }}
        .meta-table {{ width: 100%; border-collapse: collapse; margin-bottom: 24px; }}
        .meta-table td {{ padding: 6px 12px; border-bottom: 1px solid #1e293b; color: #94a3b8; font-size: 14px; }}
        .meta-table td strong {{ color: #e2e8f0; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1 style="margin: 0 0 8px 0;">🐰 CodeRabbit Review Report</h1>
            <h2 style="margin: 0; color: #38bdf8; font-size: 18px;">{full_name} &bull; Pull Request #{pr_number}</h2>
        </div>

        <table class="meta-table">
            <tr><td><strong>Target Base Branch:</strong> {base_ref}</td><td><strong>Head Commit:</strong> <code>{commit_sha}</code></td></tr>
            <tr><td><strong>Head Branch:</strong> {head_ref}</td><td><strong>Outcome:</strong> <span class="badge {outcome.lower()}">{outcome}</span></td></tr>
            <tr><td colspan="2"><strong>Generated At:</strong> {generated_at_str}</td></tr>
        </table>

        <h3>Summary</h3>
        <div style="background: #1e293b; padding: 16px; border-radius: 8px; margin-bottom: 24px; color: #cbd5e1; line-height: 1.5;">
            {summary or "Automated review completed via CodeRabbit CLI."}
        </div>

        <h3>Findings ({len(findings)})</h3>
        {findings_html}
    </div>
</body>
</html>
"""
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(html_content)

        return filename

    def review_single_pr(
        self,
        repo_info: Dict[str, Any],
        pr: Dict[str, Any],
        force: bool = False,
        account: Optional[Dict[str, Any]] = None,
        use_worktree: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes the full review workflow for a single pull request.
        """
        full_name = repo_info["full_name"]
        repo_path = repo_info["path"]
        owner, repo_name = GitHubClient.split_repo(full_name)
        pr_number = pr["number"]
        pr_key = f"{full_name}#{pr_number}"
        head_sha = pr["head"]["sha"]
        base_ref = pr["base"]["ref"]
        head_ref = pr["head"]["ref"]
        pr_author = (pr.get("user") or {}).get("login", "")
        auth_user = self.github_client.get_username()
        is_own_pr = bool(auth_user and pr_author.lower() == auth_user.lower())
        is_draft = bool(pr.get("draft", False) or pr.get("is_draft", False))

        if is_draft and not force:
            logger.info("Skipping review of draft PR %s", pr_key)
            status_data = {
                "pr_key": pr_key,
                "status": "SKIPPED_DRAFT",
                "head_sha": head_sha,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "author": pr_author,
                "is_own_pr": is_own_pr,
                "is_draft": True,
            }
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        config = self.config_manager.load_config()
        max_files_limit = config.get("max_files_limit", 100)
        auto_approve = config.get("auto_approve", True)
        strict_approval = config.get("strict_approval", True)
        nitpick_mode = config.get("nitpick_mode", True)

        accounts = config.get("coderabbit_accounts", [])
        if account is None and accounts:
            selection = self.state_manager.select_next_available_account(accounts)
            if selection:
                account = selection[0]
            elif not force:
                logger.info("All configured CodeRabbit accounts are currently on cooldown for %s", pr_key)
                return {
                    "pr_key": pr_key,
                    "status": "RATE_LIMITED",
                    "cooldown_remaining": 600,
                    "reason": "All CodeRabbit accounts are in rate limit cooldown"
                }

        # Check rate limit cooldown unless force is requested
        if not force:
            if account and account.get("id"):
                is_rl, remaining, reason = self.state_manager.is_account_rate_limited(account["id"])
                if is_rl:
                    logger.info("Skipping review of %s: Account '%s' rate limit active (%ds remaining)", pr_key, account.get("name"), remaining)
                    return {
                        "pr_key": pr_key,
                        "status": "RATE_LIMITED",
                        "cooldown_remaining": remaining,
                        "reason": f"Account '{account.get('name')}' rate limit cooldown active"
                    }
            else:
                is_rate_limited, remaining, reason = self.state_manager.is_rate_limit_active()
                if is_rate_limited:
                    logger.info("Skipping review of %s: Rate limit cooldown active (%ds remaining)", pr_key, remaining)
                    return {
                        "pr_key": pr_key,
                        "status": "RATE_LIMITED",
                        "cooldown_remaining": remaining,
                        "reason": reason
                    }

        # Check if already reviewed on this SHA
        review_check = self.github_client.has_user_reviewed_sha(owner, repo_name, pr_number, head_sha, auth_user)
        if isinstance(review_check, (tuple, list)) and len(review_check) == 2:
            has_reviewed, review_state = review_check
        else:
            has_reviewed, review_state = False, None
        if has_reviewed and not force:
            logger.info("PR %s already reviewed on SHA %s (State: %s)", pr_key, head_sha[:8], review_state)
            status_data = {
                "pr_key": pr_key,
                "status": "ALREADY_REVIEWED",
                "review_state": review_state,
                "head_sha": head_sha,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "author": pr_author,
                "is_own_pr": is_own_pr
            }
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        # Show each PR's work as it moves through the review pipeline.
        attempt = self.state_manager.get_attempt_count(pr_key) + 1
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "PREPARING_REPOSITORY", "Preparing local repository checkout"
        )

        # Prepare repository clone
        if not self.prepare_repo(full_name, repo_path):
            self.state_manager.set_pr_reviewing(pr_key, False)
            status_data = {"pr_key": pr_key, "status": "ERROR", "error": "Failed to prepare repository",
                           "head_sha": head_sha, "title": pr.get("title", ""), "html_url": pr.get("html_url", "")}
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        # Checkout PR (in isolated worktree when running parallel reviews)
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "CHECKING_OUT_PR", f"Checking out pull request #{pr_number}"
        )
        worktree_path: Optional[str] = None
        if use_worktree:
            worktree_path = self.prepare_pr_worktree(repo_path, pr_number, base_ref)
            checkout_ok = worktree_path is not None
            workdir = worktree_path or repo_path
        else:
            checkout_ok = self.checkout_pr(repo_path, pr_number, base_ref)
            workdir = repo_path

        if not checkout_ok:
            self.state_manager.set_pr_reviewing(pr_key, False)
            checkout_error = self.last_checkout_error or "Git checkout failed; see application logs for details."
            error_message = f"Failed to checkout PR branch: {checkout_error}"
            status_data = {"pr_key": pr_key, "status": "ERROR", "error": error_message,
                           "head_sha": head_sha, "base_ref": base_ref, "head_ref": head_ref,
                           "author": pr_author, "is_own_pr": is_own_pr,
                           "title": pr.get("title", ""), "html_url": pr.get("html_url", "")}
            self.state_manager.record_pr_log(pr_key, {
                "status": "ERROR", "review_outcome": "ERROR", "error": error_message,
                "stderr": checkout_error, "stdout": "", "head_sha": head_sha,
                "base_ref": base_ref, "head_ref": head_ref, "author": pr_author,
                "title": pr.get("title", ""), "html_url": pr.get("html_url", ""),
                "elapsed_seconds": 0, "file_count": 0
            })
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        try:
            return self._run_pr_review_in_workdir(
                workdir=workdir,
                full_name=full_name,
                owner=owner,
                repo_name=repo_name,
                pr=pr,
                pr_number=pr_number,
                pr_key=pr_key,
                head_sha=head_sha,
                base_ref=base_ref,
                head_ref=head_ref,
                pr_author=pr_author,
                auth_user=auth_user,
                is_own_pr=is_own_pr,
                max_files_limit=max_files_limit,
                auto_approve=auto_approve,
                strict_approval=strict_approval,
                nitpick_mode=nitpick_mode,
                attempt=attempt,
                account=account,
                force=force,
            )
        finally:
            if use_worktree and worktree_path:
                self.cleanup_pr_worktree(repo_path, worktree_path)

    def _run_pr_review_in_workdir(
        self,
        workdir: str,
        full_name: str,
        owner: str,
        repo_name: str,
        pr: Dict[str, Any],
        pr_number: int,
        pr_key: str,
        head_sha: str,
        base_ref: str,
        head_ref: str,
        pr_author: str,
        auth_user: str,
        is_own_pr: bool,
        max_files_limit: int,
        auto_approve: bool,
        strict_approval: bool,
        attempt: int,
        account: Optional[Dict[str, Any]],
        force: bool = False,
        nitpick_mode: bool = True,
    ) -> Dict[str, Any]:
        # 100-File Free-Tier Ceiling Guard
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "CHECKING_REVIEW_LIMITS", "Checking changed-file limits"
        )
        changed_files_count = self.count_changed_files(workdir, base_ref, pr_number)
        api_files_count = pr.get("changed_files", 0)
        file_count = max(changed_files_count, api_files_count)

        if file_count > max_files_limit:
            self.state_manager.set_pr_reviewing(pr_key, False)
            logger.warning("PR %s has %d files (limit %d). Skipping review.", pr_key, file_count, max_files_limit)
            skip_comment = f"""## 🐰 CodeRabbit Review Skipped
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)

> 🛑 **Review Skipped**: The pull request modifies **{file_count} files**, which exceeds the CodeRabbit Free Tier ceiling of **{max_files_limit} files**.
>
> **Action**: Please split this pull request into smaller, focused changes or review manually.
"""
            self.github_client.create_or_update_comment(owner, repo_name, pr_number, skip_comment)
            status_data = {
                "pr_key": pr_key,
                "status": "SKIPPED_MAX_FILES",
                "file_count": file_count,
                "limit": max_files_limit,
                "head_sha": head_sha,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "author": pr_author,
                "is_own_pr": is_own_pr
            }
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        # Post or update start comment to notify progress
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "STARTING_REVIEW", "Starting CodeRabbit review"
        )

        account_name = account.get("name") if account and account.get("name") else "Default (Global CLI)"
        account_id = account.get("id") if account and account.get("id") else "default"

        in_progress_comment = f"""## 🐰 CodeRabbit Review In Progress
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)

⚡ **Status**: Running CodeRabbit review...
"""
        bot_comment = self.github_client.create_or_update_comment(owner, repo_name, pr_number, in_progress_comment)
        comment_id = bot_comment.get("id")

        # Run CodeRabbit CLI
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "RUNNING_CODERABBIT", f"CodeRabbit ({account_name}) is analyzing the pull request"
        )
        start_time = time.time()
        retcode, stdout, stderr = self.execute_coderabbit_cli(
            workdir, base_ref, account=account, nitpick_mode=nitpick_mode
        )
        elapsed = time.time() - start_time
        combined_output = f"{stdout}\n{stderr}"

        # Parse findings to check if review actually succeeded
        parsed = self.parse_coderabbit_output(stdout) if retcode == 0 else {"valid": False}

        # Rate Limit / Quota / Timeout Detection
        # If the review completed successfully with exit code 0, do not falsely flag rate limit based on code findings in stdout.
        scan_text = stderr if parsed.get("valid") else combined_output
        retry_delay = self.state_manager.parse_retry_delay_from_text(scan_text)
        is_timeout = retcode == -1 or "TimeoutExpired" in stderr

        if retry_delay > 0 or is_timeout:
            delay_sec = retry_delay if retry_delay > 0 else 900
            mins = max(1, delay_sec // 60)
            now = now_app_tz()
            tz_label = now.strftime("%Z") or get_app_timezone_name()
            resume_time = (now + timedelta(seconds=delay_sec)).strftime(f"%H:%M:%S {tz_label}")
            reason_msg = f"CLI execution timeout ({self.cli_timeout}s)" if is_timeout else "Free Tier request quota / rate limit reached"

            logger.warning("CodeRabbit rate limit or timeout triggered on %s: delay %ds (%s)", pr_key, delay_sec, reason_msg)
            if account and account.get("id"):
                self.state_manager.record_account_rate_limit(account["id"], delay_sec, reason_msg)
                # Only pause system-level if all accounts are now in rate limit
                all_accounts = self.config_manager.get_coderabbit_accounts()
                if not any(not self.state_manager.is_account_rate_limited(a["id"])[0] for a in all_accounts if a.get("enabled", True)):
                    self.state_manager.record_rate_limit(delay_sec, reason_msg, pr_key)
            else:
                self.state_manager.record_rate_limit(delay_sec, reason_msg, pr_key)
            self.state_manager.set_pr_reviewing(pr_key, False)

            rate_limit_comment = f"""## 🐰 CodeRabbit Review In Progress
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)

### ⏳ Review Temporarily Delayed
> ⚠️ Automated review was temporarily delayed and will resume automatically.
"""
            self.github_client.create_or_update_comment(owner, repo_name, pr_number, rate_limit_comment, comment_id)

            status_data = {
                "pr_key": pr_key,
                "status": "RATE_LIMITED",
                "retry_delay_seconds": delay_sec,
                "retry_at": resume_time,
                "attempt": attempt,
                "head_sha": head_sha,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "author": pr_author,
                "is_own_pr": is_own_pr
            }
            log_payload = {
                "pr_key": pr_key,
                "status": "RATE_LIMITED",
                "review_outcome": "RATE_LIMITED",
                "coderabbit_account": account_name,
                "account_id": account_id,
                "retcode": retcode,
                "elapsed_seconds": round(elapsed, 1),
                "attempt": attempt,
                "head_sha": head_sha,
                "base_ref": base_ref,
                "head_ref": head_ref,
                "author": pr_author,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "file_count": file_count,
                "retry_delay_seconds": delay_sec,
                "retry_at": resume_time,
                "reason": reason_msg,
                "summary": f"⏳ Rate limit or quota hit ({reason_msg}). Automated review delayed by {mins}m (retry at {resume_time}).",
                "stdout": stdout,
                "stderr": stderr,
                "error": reason_msg
            }
            self.state_manager.record_pr_log(pr_key, log_payload)
            self.state_manager.record_account_log(account_id, log_payload)
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        # Nonzero exit means the review did not complete, even when the CLI
        # emitted partial findings before failing.
        if retcode != 0:
            logger.error("CodeRabbit review failed with exit code %s: %s", retcode, stderr)
            self.state_manager.set_pr_reviewing(pr_key, False)
            err_comment = f"""## 🐰 CodeRabbit Review Failed
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)

> ❌ Automated review could not be completed at this time.
"""
            self.github_client.create_or_update_comment(owner, repo_name, pr_number, err_comment, comment_id)
            status_data = {
                "pr_key": pr_key,
                "status": "ERROR",
                "error": stderr,
                "coderabbit_account": account_name,
                "account_id": account_id,
                "head_sha": head_sha,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "author": pr_author,
                "is_own_pr": is_own_pr
            }
            log_payload = {
                "pr_key": pr_key,
                "status": "ERROR",
                "review_outcome": "ERROR",
                "coderabbit_account": account_name,
                "account_id": account_id,
                "retcode": retcode,
                "elapsed_seconds": round(elapsed, 1),
                "head_sha": head_sha,
                "base_ref": base_ref,
                "head_ref": head_ref,
                "author": pr_author,
                "title": pr.get("title", ""),
                "html_url": pr.get("html_url", ""),
                "file_count": file_count,
                "stdout": stdout,
                "stderr": stderr,
                "error": stderr
            }
            self.state_manager.record_pr_log(pr_key, log_payload)
            self.state_manager.record_account_log(account_id, log_payload)
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        # Parse findings
        parsed = self.parse_coderabbit_output(stdout)
        if not parsed.get("valid"):
            error_message = "CodeRabbit did not produce a confirmed, complete review result"
            logger.error("%s for %s (exit=%s, status=%s)", error_message, pr_key, retcode, parsed.get("completion_status", "unknown"))
            self.state_manager.set_pr_reviewing(pr_key, False)
            failure_comment = f"""## 🐰 CodeRabbit Review Failed
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)

> ❌ Review result was incomplete or unreadable. No review decision was submitted.
"""
            self.github_client.create_or_update_comment(owner, repo_name, pr_number, failure_comment, comment_id)
            status_data = {"pr_key": pr_key, "status": "ERROR", "error": error_message, "head_sha": head_sha,
                           "coderabbit_account": account_name, "account_id": account_id,
                           "title": pr.get("title", ""), "html_url": pr.get("html_url", ""),
                           "author": pr_author, "is_own_pr": is_own_pr}
            log_payload = {
                "pr_key": pr_key,
                "status": "ERROR", "review_outcome": "ERROR", "retcode": retcode,
                "coderabbit_account": account_name, "account_id": account_id,
                "elapsed_seconds": round(elapsed, 1), "head_sha": head_sha,
                "base_ref": base_ref, "head_ref": head_ref, "author": pr_author,
                "title": pr.get("title", ""), "html_url": pr.get("html_url", ""),
                "file_count": file_count, "stdout": stdout, "stderr": stderr,
                "error": error_message, "partial_findings": parsed.get("findings", [])
            }
            self.state_manager.record_pr_log(pr_key, log_payload)
            self.state_manager.record_account_log(account_id, log_payload)
            self.state_manager.record_pr_status(pr_key, status_data)
            return status_data

        raw_findings = parsed.get("findings", [])
        if isinstance(raw_findings, dict):
            findings_list = list(raw_findings.values())
        elif isinstance(raw_findings, list):
            findings_list = raw_findings
        else:
            findings_list = []

        summary_text = parsed.get("summary", "Review completed successfully.")

        normalized_findings = [self.normalize_finding(f) for f in findings_list if isinstance(f, dict)]

        # Check line offsets against diff
        valid_lines_by_file = self.get_valid_diff_lines(workdir, base_ref, pr_number)
        current_pr_files: Set[str] = {
            p.strip().removeprefix("./").removeprefix("@").lstrip("/").lower()
            for p in valid_lines_by_file.keys()
            if p
        }
        line_comments = []
        findings_without_file = 0
        findings_without_changed_lines = 0
        line_less_findings = 0
        critical_major_count = 0
        minor_count = 0
        question_count = 0
        duplicate_questions_skipped = 0
        duplicate_issues_skipped = 0
        preserved_issue_comment_ids: Set[int] = set()
        repeated_issues: List[Dict[str, Any]] = []
        prior_entries: List[Dict[str, Any]] = []
        files_changed_since_last_review: Optional[Set[str]] = None

        try:
            prev_logs = self.state_manager.get_pr_logs(pr_key)
            prev_reviewed_sha = ""
            for log_entry in prev_logs:
                if (
                    isinstance(log_entry, dict)
                    and log_entry.get("status") == "COMPLETED"
                    and log_entry.get("head_sha")
                ):
                    prev_reviewed_sha = str(log_entry["head_sha"])
                    break
            if prev_reviewed_sha:
                if prev_reviewed_sha == head_sha:
                    files_changed_since_last_review = set()
                else:
                    files_changed_since_last_review = self.get_files_changed_since_sha(
                        workdir, prev_reviewed_sha, pr_number
                    )
        except Exception as e:
            logger.debug("Could not check changed files since last review on %s: %s", pr_key, e)

        has_non_question_findings = any(
            not (f.get("is_question") or str(f.get("severity", "")).upper() == "QUESTION")
            for f in normalized_findings
        )
        if has_non_question_findings:
            try:
                prior_comments = self.github_client.get_review_comments_for_pr(owner, repo_name, pr_number)
                if isinstance(prior_comments, list):
                    for c in prior_comments:
                        if not isinstance(c, dict):
                            continue
                        comment_login = ((c.get("user") or {}).get("login") or "").lower()
                        body = str(c.get("body") or "")
                        if auth_user:
                            if comment_login != auth_user.lower():
                                continue
                        elif "coderabbit [" not in body.lower():
                            continue
                        norm_path = str(c.get("path") or "").strip().removeprefix("./").removeprefix("@").lstrip("/").lower()
                        is_prior_q = bool(
                            "[question]" in body.lower()
                            or re.search(r"(?:^|\n|\*\*:\s*)\s*(?:❓\s*)?question\s*:", body, re.IGNORECASE)
                        )
                        clean_text = self.extract_finding_body_text(body)
                        entry = {
                            "id": c.get("id"),
                            "html_url": c.get("html_url") or "",
                            "norm_file": norm_path,
                            "line": c.get("line") or c.get("original_line"),
                            "is_question": is_prior_q,
                            "clean_lower": clean_text.lower(),
                            "tokens": self.extract_dedupe_tokens(clean_text),
                            "q_fingerprint": None,
                        }
                        prior_entries.append(entry)
            except Exception as e:
                logger.warning("Could not fetch prior review comments for deduplication on %s: %s", pr_key, e)

        for f in normalized_findings:
            file_path = f.get("file") or f.get("path") or f.get("fileName") or ""
            file_path = str(file_path).removeprefix("./").removeprefix("@").lstrip("/") if file_path else ""
            norm_file = file_path.lower()
            line_no = f.get("line")
            has_reported_line = line_no is not None
            end_line = f.get("endLine") or line_no
            severity = str(f.get("severity", "INFO")).upper()
            is_question = bool(f.get("is_question") or severity == "QUESTION")
            msg = (f.get("comment") or f.get("codegenInstructions") or f.get("message")
                   or f.get("description") or str(f))

            if is_question:
                question_count += 1
                # Suppress Question findings from GitHub comments/summaries while keeping them in local logs/reports
                continue
            elif severity in ("CRITICAL", "MAJOR", "ERROR"):
                critical_major_count += 1
            elif severity not in ("INFO", "HINT", "NOTE", "TIP"):
                minor_count += 1

            if not file_path:
                findings_without_file += 1
                continue

            changed_lines = valid_lines_by_file.get(file_path, set())
            if not changed_lines:
                findings_without_changed_lines += 1
                continue

            candidate_line = None
            anchored_outside_diff = False

            if line_no is not None:
                try:
                    line_int = int(line_no)
                    end_int = int(end_line) if end_line is not None else line_int
                    if line_int in changed_lines:
                        candidate_line = line_int
                    elif end_int > line_int:
                        for l in range(line_int, end_int + 1):
                            if l in changed_lines:
                                candidate_line = l
                                break
                    if candidate_line is None:
                        # Finding reported a specific line outside the changed diff.
                        # Anchor to the closest changed line so the review comment isn't lost.
                        candidate_line = min(changed_lines, key=lambda l: abs(l - line_int))
                        anchored_outside_diff = True
                except (ValueError, TypeError):
                    pass

            if candidate_line is None:
                # No line was reported in the finding at all (file-level finding).
                candidate_line = min(changed_lines)
                line_less_findings += 1

            clean_msg = self.extract_finding_body_text(msg)
            matched_prior = self.find_matching_prior_comment(
                file_path, candidate_line, msg, False, prior_entries
            )
            if matched_prior is not None:
                duplicate_issues_skipped += 1
                prior_id = matched_prior.get("id")
                if prior_id:
                    try:
                        preserved_issue_comment_ids.add(int(prior_id))
                    except (TypeError, ValueError):
                        pass
                short_desc = clean_msg[:140] + ("..." if len(clean_msg) > 140 else "")
                repeated_issues.append({
                    "file": file_path,
                    "line": candidate_line,
                    "severity": severity,
                    "summary": short_desc,
                    "prior_url": matched_prior.get("html_url") or "",
                })
                continue

            comment_body = f"🐰 **CodeRabbit [{severity}]**: {msg}"
            if not has_reported_line:
                comment_body = (
                    "📄 File-level finding; anchored to the first changed line because "
                    "the CLI did not provide a line number.\n\n" + comment_body
                )
            elif anchored_outside_diff:
                comment_body = (
                    f"📄 Finding originally targeted line {line_no} (outside changed lines in this PR); "
                    f"anchored to line {candidate_line}.\n\n" + comment_body
                )

            line_comments.append({
                "path": file_path,
                "line": candidate_line,
                "side": "RIGHT",
                "body": comment_body
            })
            prior_entries.append({
                "id": None,
                "html_url": "",
                "norm_file": norm_file,
                "line": candidate_line,
                "is_question": False,
                "clean_lower": clean_msg.lower(),
                "tokens": self.extract_dedupe_tokens(clean_msg),
                "q_fingerprint": None,
            })

        logger.info(
            "Mapped %d of %d CodeRabbit findings to inline comments on %s (line-less=%d, missing-file=%d, no-changed-lines=%d, duplicate-questions-skipped=%d, duplicate-issues-skipped=%d)",
            len(line_comments), len(normalized_findings), pr_key, line_less_findings,
            findings_without_file, findings_without_changed_lines, duplicate_questions_skipped, duplicate_issues_skipped,
        )

        # Determine Review Event only after the CLI reports a valid completion.
        if critical_major_count > 0:
            if is_own_pr:
                # Self-Approval / Request Changes Prevention Guard on own PR:
                # GitHub API rejects APPROVE/REQUEST_CHANGES for author with HTTP 422, so submit as COMMENT
                event = "COMMENT"
                review_outcome = "CHANGES_REQUESTED"
            else:
                event = "REQUEST_CHANGES"
                review_outcome = "CHANGES_REQUESTED"
        elif strict_approval and minor_count > 0:
            # Strict mode: any minor issue prevents approval
            event = "COMMENT"
            review_outcome = "NEEDS_WORK (Minor Issues Detected)"
        else:
            if auto_approve:
                event = "COMMENT" if is_own_pr else "APPROVE"
                review_outcome = "APPROVED"
            else:
                event = "COMMENT"
                review_outcome = "COMMENTED"

        # Generate HTML report
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "PREPARING_FINDINGS", "Preparing findings and review summary"
        )
        report_file = self.generate_html_report(
            full_name,
            pr_number,
            head_sha,
            base_ref,
            head_ref,
            normalized_findings,
            summary_text,
            review_outcome
        )

        # Build GitHub review body (exclude Question findings from GitHub summary)
        non_question_total = max(0, len(normalized_findings) - question_count)
        dup_issues_line = (
            f"\n- **Duplicate Issue Comments Suppressed**: {duplicate_issues_skipped}"
            if duplicate_issues_skipped > 0
            else ""
        )
        still_open_section = ""
        if repeated_issues:
            bullets = []
            for item in repeated_issues[:15]:
                link_suffix = f" ([prior thread]({item['prior_url']}))" if item.get("prior_url") else ""
                bullets.append(
                    f"- **[{item['severity']}]** `{item['file']}:{item['line']}` — {item['summary']}{link_suffix}"
                )
            if len(repeated_issues) > 15:
                bullets.append(f"- ...and {len(repeated_issues) - 15} more.")
            still_open_section = "\n\n### 🔁 Still Open From Previous Review\n" + "\n".join(bullets)

        review_body = f"""## 🐰 CodeRabbit Automated Review

- **Review Outcome**: `{review_outcome}`
- **Files Modified**: {file_count}
- **Critical / Major Issues**: {critical_major_count}
- **Minor / Warning Issues**: {minor_count}{dup_issues_line}
- **Total Findings**: {non_question_total}

{summary_text}{still_open_section}
"""
        self.state_manager.set_pr_reviewing(
            pr_key, True, attempt, "PUBLISHING_REVIEW", f"Posting review ({account_name}) to GitHub"
        )
        try:
            with self._get_pr_submit_lock(pr_key):
                if not force:
                    recheck = self.github_client.has_user_reviewed_sha(owner, repo_name, pr_number, head_sha, auth_user)
                    if isinstance(recheck, (tuple, list)) and len(recheck) == 2 and recheck[0]:
                        logger.info("PR %s already reviewed on SHA %s before submission; skipping duplicate post", pr_key, head_sha[:8])
                        self.state_manager.set_pr_reviewing(pr_key, False)
                        status_data = {
                            "pr_key": pr_key,
                            "status": "ALREADY_REVIEWED",
                            "review_state": recheck[1],
                            "head_sha": head_sha,
                            "title": pr.get("title", ""),
                            "html_url": pr.get("html_url", ""),
                            "author": pr_author,
                            "is_own_pr": is_own_pr,
                        }
                        self.state_manager.record_pr_status(pr_key, status_data)
                        return status_data

                submitted_review = self.github_client.submit_pull_request_review(
                    owner=owner,
                    repo=repo_name,
                    pr_number=pr_number,
                    commit_sha=head_sha,
                    event=event,
                    body=review_body,
                    comments=line_comments if line_comments else None
                )
                logger.info("Submitted %s review on %s (PR #%s) using account '%s'", event, full_name, pr_number, account_name)
                resolution_result = self.github_client.resolve_previous_review_threads(
                    owner,
                    repo_name,
                    pr_number,
                    auth_user or "",
                    keep_review_id=submitted_review.get("id"),
                    keep_comment_ids=preserved_issue_comment_ids if preserved_issue_comment_ids else None,
                    only_resolve_when_changed=True,
                    files_changed_since_last_review=files_changed_since_last_review,
                    current_pr_files=current_pr_files,
                    return_details=True,
                )
                db_resolved_threads: List[Dict[str, Any]] = []
                if isinstance(resolution_result, dict):
                    resolved_count = int(resolution_result.get("resolved_count", 0))
                    db_resolved_threads = resolution_result.get("db_resolved_threads") or []
                    gh_resolved_ids = set(resolution_result.get("resolved_thread_ids") or []) | set(
                        resolution_result.get("already_resolved_thread_ids") or []
                    )
                    preserved_thread_ids = set(resolution_result.get("preserved_thread_ids") or [])
                    if db_resolved_threads and hasattr(self.state_manager, "upsert_pr_thread_resolutions"):
                        self.state_manager.upsert_pr_thread_resolutions(pr_key, db_resolved_threads)
                    if gh_resolved_ids and hasattr(self.state_manager, "mark_pr_threads_github_resolved"):
                        self.state_manager.mark_pr_threads_github_resolved(pr_key, gh_resolved_ids)
                    if preserved_thread_ids and hasattr(self.state_manager, "remove_pr_thread_resolutions"):
                        self.state_manager.remove_pr_thread_resolutions(pr_key, preserved_thread_ids)
                else:
                    resolved_count = int(resolution_result or 0)
                if resolved_count:
                    logger.info("Resolved %d previous review thread(s) by %s on %s PR #%s", resolved_count, auth_user, full_name, pr_number)
                if db_resolved_threads:
                    logger.info("Tagged %d unchanged review thread(s) as resolved in DB on %s PR #%s", len(db_resolved_threads), full_name, pr_number)
                minimized_count = self.github_client.minimize_previous_reviews(
                    owner,
                    repo_name,
                    pr_number,
                    auth_user or "",
                    keep_review_id=submitted_review.get("id"),
                )
                if minimized_count:
                    logger.info("Minimized %d previous review(s) by %s on %s PR #%s as OUTDATED", minimized_count, auth_user, full_name, pr_number)
        except Exception as e:
            logger.error("Failed to submit PR review on %s: %s", pr_key, e)
            self.state_manager.set_pr_reviewing(pr_key, False)
            status_data = {"pr_key": pr_key, "status": "ERROR", "error": f"GitHub review submission failed: {e}",
                           "coderabbit_account": account_name, "account_id": account_id,
                           "review_outcome": "ERROR", "head_sha": head_sha,
                           "title": pr.get("title", ""), "html_url": pr.get("html_url", ""),
                           "author": pr_author, "is_own_pr": is_own_pr}
            log_payload = {
                "pr_key": pr_key,
                "status": "ERROR", "review_outcome": "ERROR", "event": event,
                "coderabbit_account": account_name, "account_id": account_id,
                "retcode": retcode, "elapsed_seconds": round(elapsed, 1), "head_sha": head_sha,
                "base_ref": base_ref, "head_ref": head_ref, "author": pr_author,
                "title": pr.get("title", ""), "html_url": pr.get("html_url", ""),
                "file_count": file_count, "summary": summary_text, "findings": findings_list,
                "stdout": stdout, "stderr": stderr, "error": str(e)
            }
            self.state_manager.record_pr_log(pr_key, log_payload)
            self.state_manager.record_account_log(account_id, log_payload)
            self.state_manager.record_pr_status(pr_key, status_data)
            failure_comment = f"""## 🐰 CodeRabbit Review Failed
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)

> ❌ Review submission rejected by GitHub.
"""
            self.github_client.create_or_update_comment(owner, repo_name, pr_number, failure_comment, comment_id)
            return status_data

        # Update bot status comment to Completed (exclude Question count from GitHub)
        completed_comment = f"""## 🐰 CodeRabbit Review Completed
---

- **Target Base Branch**: `{base_ref}`
- **Head Branch**: `{head_ref}` (`{head_sha[:8]}`)
- **Status**: {review_outcome} ({critical_major_count} critical/major, {minor_count} minor findings)

Review complete. Detailed findings submitted directly to this pull request.
"""
        self.github_client.create_or_update_comment(owner, repo_name, pr_number, completed_comment, comment_id)

        # Clear active review and reset attempt
        self.state_manager.set_pr_reviewing(pr_key, False)
        self.state_manager.reset_attempt_count(pr_key)

        status_data = {
            "pr_key": pr_key,
            "status": "COMPLETED",
            "review_outcome": review_outcome,
            "coderabbit_account": account_name,
            "account_id": account_id,
            "event": event,
            "findings_count": len(normalized_findings),
            "critical_major_count": critical_major_count,
            "minor_count": minor_count,
            "question_count": question_count,
            "duplicate_questions_skipped": duplicate_questions_skipped,
            "duplicate_issues_skipped": duplicate_issues_skipped,
            "db_resolved_threads_count": len(db_resolved_threads),
            "report_file": report_file,
            "head_sha": head_sha,
            "title": pr.get("title", ""),
            "html_url": pr.get("html_url", ""),
            "author": pr_author,
            "is_own_pr": is_own_pr,
            "elapsed_seconds": round(elapsed, 1)
        }
        log_payload = {
            "pr_key": pr_key,
            "status": "COMPLETED",
            "review_outcome": review_outcome,
            "coderabbit_account": account_name,
            "account_id": account_id,
            "event": event,
            "findings_count": len(normalized_findings),
            "critical_major_count": critical_major_count,
            "minor_count": minor_count,
            "question_count": question_count,
            "duplicate_questions_skipped": duplicate_questions_skipped,
            "duplicate_issues_skipped": duplicate_issues_skipped,
            "db_resolved_threads_count": len(db_resolved_threads),
            "report_file": report_file,
            "head_sha": head_sha,
            "base_ref": base_ref,
            "head_ref": head_ref,
            "author": pr_author,
            "title": pr.get("title", ""),
            "html_url": pr.get("html_url", ""),
            "file_count": file_count,
            "elapsed_seconds": round(elapsed, 1),
            "summary": summary_text,
            "findings": normalized_findings,
            "stdout": stdout,
            "stderr": stderr
        }
        self.state_manager.record_pr_log(pr_key, log_payload)
        self.state_manager.record_account_log(account_id, log_payload)
        self.state_manager.record_pr_status(pr_key, status_data)
        return status_data

    def scan_and_review_all(self, force: bool = False) -> List[Dict[str, Any]]:
        """Scans all enabled repositories and reviews open pull requests."""
        if not self.config_manager.is_service_enabled() and not force:
            logger.info("Review service is currently disabled in config.")
            return []

        enabled_repos = self.config_manager.get_enabled_repos()
        results = []

        for repo_info in enabled_repos:
            full_name = repo_info.get("full_name")
            if not full_name:
                continue

            owner, repo_name = GitHubClient.split_repo(full_name)
            try:
                prs = self.github_client.list_open_prs(owner, repo_name)
                logger.info("Found %d open PR(s) for %s", len(prs), full_name)
                for pr in prs:
                    is_draft = bool(pr.get("draft", False) or pr.get("is_draft", False))
                    res = self.review_single_pr(repo_info, pr, force=(False if is_draft else force))
                    results.append(res)
            except Exception as e:
                logger.error("Error processing repository %s: %s", full_name, e)

        self.state_manager.record_last_run()
        return results
