"""
Daily Summary Engine for CodeRabbit Auto-Reviewer.
Generates comprehensive daily digests of open PRs, recently merged PRs,
attention-required items, review activity, and per-repository health.
Provides Markdown and HTML formatting for sharing and downloads.
"""

import html
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional
from pr_stacks import identify_pr_stacks
from timezone_utils import (
    get_app_timezone,
    now_app_tz,
    to_app_tz,
    parse_iso_datetime,
    format_friendly_datetime,
    format_relative_time,
)

logger = logging.getLogger("daily_summary")


def compute_pr_summary_status(pr: Dict[str, Any]) -> str:
    """
    Computes one of the standardized daily summary statuses:
    - Draft
    - Merge Conflict
    - CI Failed
    - Needs Work
    - Ready to Merge
    - Not Reviewed
    """
    if pr.get("is_draft") or pr.get("draft"):
        return "Draft"

    has_conflict = bool(pr.get("has_conflict", False))
    mergeable_state = str(pr.get("mergeable_state") or "").lower()
    if has_conflict or mergeable_state in ("dirty", "conflicting"):
        return "Merge Conflict"

    has_check_error = bool(pr.get("has_check_error", False))
    checks_status = str(pr.get("checks_status") or "").upper()
    if has_check_error or checks_status in ("FAILED", "CHECKS FAILED", "FAILURE", "ACTION_REQUIRED"):
        return "CI Failed"

    # If blocked by stack parent, this PR cannot be merged yet
    if pr.get("is_stack_blocked"):
        return "Needs Work"

    ready_to_merge = bool(pr.get("ready_to_merge", False))

    # A PR is Ready to Merge if the actual overall status meets all merge criteria
    # (>=2 distinct approvals, checks passing, clean mergeable state, not blocked by stack)
    if ready_to_merge:
        return "Ready to Merge"

    status_badge = str(pr.get("status_badge") or "").upper()
    has_other_changes = bool(pr.get("has_other_changes_requested", False))
    other_changes = pr.get("other_changes_requested_by") or []
    has_other_commented = bool(pr.get("has_other_commented", False))
    other_commented = pr.get("other_commented_by") or []
    user_review_state = str(pr.get("user_review_state") or "").upper()
    bot_review_outcome = str(pr.get("bot_review_outcome") or "").upper()

    # If any reviewer requested changes, bot found issues, or status indicates changes requested: Needs Work
    if (
        status_badge in ("COMMENTS_POSTED", "CHANGES_REQUESTED", "OTHER_CHANGES_REQUESTED", "NEEDS_WORK")
        or has_other_changes
        or len(other_changes) > 0
        or user_review_state in ("CHANGES_REQUESTED", "NEEDS_WORK (MINOR ISSUES DETECTED)")
        or bot_review_outcome in ("CHANGES_REQUESTED", "NEEDS_WORK (MINOR ISSUES DETECTED)")
    ):
        return "Needs Work"

    # If other reviewers commented and PR is not ready to merge, it needs work/attention
    if (has_other_commented or len(other_commented) > 0) and not ready_to_merge:
        return "Needs Work"

    return "Not Reviewed"


def compute_pr_action_items(pr: Dict[str, Any]) -> List[str]:
    """
    Computes all applicable 'What needs to be done' action items for an open PR:
    - Merge conflict
    - Checks Failed
    - Review Feedback
    - Blocked by #<parent> / Blocked by stack parent
    - Draft
    Or fallback states when no blockers exist:
    - Ready to Merge
    - Not Reviewed
    """
    items: List[str] = []

    has_conflict = bool(pr.get("has_conflict", False))
    mergeable_state = str(pr.get("mergeable_state") or "").lower()
    if has_conflict or mergeable_state in ("dirty", "conflicting"):
        items.append("Merge conflict")

    has_check_error = bool(pr.get("has_check_error", False))
    checks_status = str(pr.get("checks_status") or "").upper()
    if has_check_error or checks_status in ("FAILED", "CHECKS FAILED", "FAILURE", "ACTION_REQUIRED"):
        items.append("Checks Failed")

    status_badge = str(pr.get("status_badge") or "").upper()
    has_other_changes = bool(pr.get("has_other_changes_requested", False))
    other_changes = pr.get("other_changes_requested_by") or []
    has_other_commented = bool(pr.get("has_other_commented", False))
    other_commented = pr.get("other_commented_by") or []
    user_review_state = str(pr.get("user_review_state") or "").upper()
    bot_review_outcome = str(pr.get("bot_review_outcome") or "").upper()
    ready_to_merge = bool(pr.get("ready_to_merge", False))
    summary_status = str(pr.get("summary_status") or "")
    is_stack_blocked = bool(pr.get("is_stack_blocked", False))

    if (
        status_badge in ("COMMENTS_POSTED", "CHANGES_REQUESTED", "OTHER_CHANGES_REQUESTED", "NEEDS_WORK")
        or has_other_changes
        or len(other_changes) > 0
        or user_review_state in ("CHANGES_REQUESTED", "NEEDS_WORK (MINOR ISSUES DETECTED)")
        or bot_review_outcome in ("CHANGES_REQUESTED", "NEEDS_WORK (MINOR ISSUES DETECTED)")
        or ((has_other_commented or len(other_commented) > 0) and not ready_to_merge)
        or (summary_status == "Needs Work" and not is_stack_blocked)
    ):
        items.append("Review Feedback")

    if is_stack_blocked:
        parent_num = pr.get("stack_unready_ancestor_number") or pr.get("stack_parent_number")
        items.append(f"Blocked by #{parent_num}" if parent_num else "Blocked by stack parent")

    if pr.get("is_draft") or pr.get("draft"):
        items.insert(0, "Draft")

    if not items:
        if ready_to_merge or summary_status == "Ready to Merge":
            return ["Ready to Merge"]
        return ["Not Reviewed"]

    return items


def shorten_pr_label(pr: Dict[str, Any], unique_short_repos: Optional[set] = None) -> str:
    """
    Returns a shortened PR link label like `repo#123`, falling back to `owner/repo#123`
    when multiple organizations share the same short repository name.
    """
    repo = str(pr.get("repo") or "").strip()
    num = pr.get("number", "")
    short_repo = repo.split("/")[-1] if "/" in repo else repo
    if short_repo and (unique_short_repos is None or short_repo in unique_short_repos):
        return f"{short_repo}#{num}"
    if repo:
        return f"{repo}#{num}"
    return f"#{num}"


def build_open_prs_by_author(open_prs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Groups open PRs by author with shortened PR link labels and concise action items.
    """
    short_to_full: Dict[str, set] = {}
    for pr in open_prs:
        if not isinstance(pr, dict):
            continue
        repo = str(pr.get("repo") or "").strip()
        if repo:
            short_repo = repo.split("/")[-1] if "/" in repo else repo
            short_to_full.setdefault(short_repo, set()).add(repo)
    unique_short_repos = {s for s, fulls in short_to_full.items() if len(fulls) == 1}

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for pr in open_prs:
        if not isinstance(pr, dict):
            continue
        author = str(pr.get("author") or "unknown").strip() or "unknown"
        existing_actions = pr.get("action_items")
        action_items = list(existing_actions) if existing_actions else compute_pr_action_items(pr)
        action_summary = " / ".join(action_items)
        needs_action = any(item not in ("Ready to Merge", "Not Reviewed", "Draft") for item in action_items)

        item = {
            "pr_key": pr.get("pr_key", ""),
            "repo": pr.get("repo", ""),
            "number": pr.get("number", 0),
            "title": pr.get("title", ""),
            "html_url": pr.get("html_url", ""),
            "short_link_label": shorten_pr_label(pr, unique_short_repos),
            "summary_status": pr.get("summary_status", "Not Reviewed"),
            "action_items": action_items,
            "action_summary": action_summary,
            "needs_action": needs_action,
            "has_conflict": bool(pr.get("has_conflict", False)),
            "has_check_error": bool(pr.get("has_check_error", False)),
            "is_draft": bool(pr.get("is_draft", False) or pr.get("draft", False)),
            "ready_to_merge": bool(pr.get("ready_to_merge", False)),
        }
        grouped.setdefault(author, []).append(item)

    result: List[Dict[str, Any]] = []
    for author, prs in grouped.items():
        prs.sort(
            key=lambda p: (
                p["is_draft"],
                not p["needs_action"],
                p["ready_to_merge"],
                -len(p["action_items"]),
                str(p.get("repo") or "").lower(),
                int(p.get("number") or 0),
            )
        )
        result.append({
            "author": author,
            "total_open_prs": len(prs),
            "needs_action_count": sum(1 for p in prs if p["needs_action"]),
            "ready_to_merge_count": sum(1 for p in prs if p["ready_to_merge"]),
            "prs": prs,
        })

    result.sort(
        key=lambda g: (
            -g["needs_action_count"],
            -g["total_open_prs"],
            g["author"].lower(),
        )
    )
    return result


def generate_daily_summary(
    annotated_status: Dict[str, Any],
    github_client: Any,
    state_manager: Any,
    hours: int = 24,
) -> Dict[str, Any]:
    """
    Generates a full daily summary data structure including:
    - High-level metrics
    - Open PRs breakdown (created, last updated, status)
    - Merged PRs on the day (created, merged_at, updated_at)
    - Needs attention triage
    - 24-hour automated review activity
    - Repository health breakdown
    """
    now = now_app_tz()
    cutoff = now - timedelta(hours=hours)
    cutoff_iso = cutoff.isoformat()
    today_date = now.strftime("%Y-%m-%d")

    raw_prs = annotated_status.get("pull_requests", [])
    if raw_prs and not any("is_stacked" in p for p in raw_prs if isinstance(p, dict)):
        raw_prs = identify_pr_stacks(raw_prs)

    open_prs: List[Dict[str, Any]] = []

    for pr in raw_prs:
        if not isinstance(pr, dict):
            continue
        created_at = pr.get("created_at", "")
        updated_at = pr.get("updated_at", "")
        status_badge = pr.get("status_badge", "PENDING_REVIEW")
        has_conflict = bool(pr.get("has_conflict", False))
        has_check_error = bool(pr.get("has_check_error", False))
        ready_to_merge = bool(pr.get("ready_to_merge", False))
        summary_status = compute_pr_summary_status(pr)
        action_items = compute_pr_action_items(pr)

        open_prs.append({
            "pr_key": pr.get("pr_key", ""),
            "repo": pr.get("repo", ""),
            "number": pr.get("number", 0),
            "title": pr.get("title", ""),
            "author": pr.get("author", "unknown"),
            "html_url": pr.get("html_url", ""),
            "created_at": created_at,
            "created_at_friendly": format_friendly_datetime(created_at),
            "created_at_relative": format_relative_time(created_at, now),
            "updated_at": updated_at,
            "updated_at_friendly": format_friendly_datetime(updated_at),
            "updated_at_relative": format_relative_time(updated_at, now),
            "status": summary_status,
            "summary_status": summary_status,
            "action_items": action_items,
            "action_summary": " / ".join(action_items),
            "status_badge": status_badge,
            "status_label": summary_status,
            "has_conflict": has_conflict,
            "mergeable_state": pr.get("mergeable_state", "unknown"),
            "has_check_error": has_check_error,
            "checks_status": pr.get("checks_status"),
            "failed_checks": pr.get("failed_checks", []),
            "ready_to_merge": (summary_status == "Ready to Merge"),
            "is_draft": bool(pr.get("is_draft", False) or pr.get("draft", False)),
            "is_stacked": bool(pr.get("is_stacked", False)),
            "is_stack_root": bool(pr.get("is_stack_root", False)),
            "is_stack_blocked": bool(pr.get("is_stack_blocked", False)),
            "stack_position": pr.get("stack_position", 1),
            "stack_total": pr.get("stack_total", 1),
            "stack_parent_number": pr.get("stack_parent_number"),
            "stack_unready_ancestor_number": pr.get("stack_unready_ancestor_number"),
            "stack_parent_title": pr.get("stack_parent_title", ""),
            "stack_children_numbers": pr.get("stack_children_numbers", []),
            "stack_label": pr.get("stack_label", ""),
            "stack_block_reason": pr.get("stack_block_reason", ""),
            "stack_mergeable_to": pr.get("stack_mergeable_to", 0),
            "can_be_stack_merged": bool(pr.get("can_be_stack_merged", False)),
            "stack_mergeable_label": pr.get("stack_mergeable_label", ""),
            "report_file": pr.get("report_file", ""),
            "is_own_pr": bool(pr.get("is_own_pr", False)),
            "has_other_changes_requested": bool(pr.get("has_other_changes_requested", False)),
            "other_changes_requested_by": pr.get("other_changes_requested_by", []),
            "has_other_commented": bool(pr.get("has_other_commented", False)),
            "other_commented_by": pr.get("other_commented_by", []),
            "other_approved_by": pr.get("other_approved_by", []),
            "total_approvals": pr.get("total_approvals", 0),
        })

    # Discover PRs merged on the day / in the window
    merged_prs: List[Dict[str, Any]] = []
    repositories = annotated_status.get("repositories", [])
    if github_client and hasattr(github_client, "list_recently_merged_prs"):
        repo_targets = []
        for repo_info in repositories:
            if not repo_info.get("enabled", True):
                continue
            full_name = repo_info.get("full_name", "")
            if not full_name:
                continue
            try:
                owner, repo_name = full_name.split("/", 1)
                repo_targets.append((full_name, owner, repo_name))
            except ValueError:
                continue

        def _fetch_repo_merged(target):
            full_name, owner, repo_name = target
            entries: List[Dict[str, Any]] = []
            try:
                repo_merged = github_client.list_recently_merged_prs(owner, repo_name, since_timestamp=cutoff_iso)
                for m_pr in repo_merged:
                    if not isinstance(m_pr, dict):
                        continue
                    num = m_pr.get("number", 0)
                    m_created = m_pr.get("created_at", "")
                    m_merged = m_pr.get("merged_at", "")
                    m_updated = m_pr.get("updated_at", "")
                    user_login = (m_pr.get("user") or {}).get("login", "unknown")
                    base_ref = (m_pr.get("base") or {}).get("ref", "main")

                    entries.append({
                        "pr_key": f"{full_name}#{num}",
                        "repo": full_name,
                        "number": num,
                        "title": m_pr.get("title", ""),
                        "author": user_login,
                        "html_url": m_pr.get("html_url", ""),
                        "created_at": m_created,
                        "created_at_friendly": format_friendly_datetime(m_created),
                        "created_at_relative": format_relative_time(m_created, now),
                        "merged_at": m_merged,
                        "merged_at_friendly": format_friendly_datetime(m_merged),
                        "merged_at_relative": format_relative_time(m_merged, now),
                        "updated_at": m_updated,
                        "base_ref": base_ref,
                        "status": "MERGED",
                        "status_badge": "MERGED",
                        "status_label": "Merged",
                    })
            except Exception as e:
                logger.warning("Could not fetch merged PRs for %s: %s", full_name, e)
            return entries

        if len(repo_targets) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(repo_targets))) as pool:
                for batch in pool.map(_fetch_repo_merged, repo_targets):
                    merged_prs.extend(batch)
        elif len(repo_targets) == 1:
            merged_prs.extend(_fetch_repo_merged(repo_targets[0]))

    # Sort open PRs and merged PRs (drafts always at the end)
    open_prs.sort(key=lambda p: p.get("updated_at", ""), reverse=True)
    open_prs.sort(key=lambda p: bool(p.get("is_draft", False)))
    merged_prs.sort(key=lambda p: p.get("merged_at", ""), reverse=True)
    open_prs_by_author = build_open_prs_by_author(open_prs)

    # Needs Attention Triage
    needs_attention: List[Dict[str, Any]] = []
    for pr in open_prs:
        reasons = []
        if pr.get("has_conflict"):
            reasons.append("Merge conflict with base branch")
        if pr.get("has_check_error"):
            failed = pr.get("failed_checks") or []
            failed_str = f" ({', '.join(failed[:3])})" if failed else ""
            reasons.append(f"CI checks failing{failed_str}")
        other_changers = pr.get("other_changes_requested_by") or []
        if pr.get("has_other_changes_requested") or other_changers:
            changers_str = f" by {', '.join(other_changers)}" if other_changers else ""
            reasons.append(f"Changes requested{changers_str}")
        elif pr.get("summary_status") == "Needs Work" and pr.get("is_stack_blocked"):
            unready_num = pr.get("stack_unready_ancestor_number") or pr.get("stack_parent_number")
            reasons.append(f"Blocked by upstream PR #{unready_num}")
        elif pr.get("summary_status") == "Needs Work":
            reasons.append("Review feedback requires attention")
        if pr.get("status_badge") in ("RATE_LIMITED", "ERROR"):
            reasons.append(f"Review issue: {pr.get('status_label')}")

        if reasons:
            item = dict(pr)
            item["reasons"] = reasons
            needs_attention.append(item)

    # Automated Review Activity in the last 24h
    recent_reviews: List[Dict[str, Any]] = []
    if state_manager and hasattr(state_manager, "get_all_recent_logs"):
        raw_logs = state_manager.get_all_recent_logs(hours=hours)
        for log in raw_logs:
            ts = log.get("timestamp", "")
            recent_reviews.append({
                "log_id": log.get("log_id", ""),
                "pr_key": log.get("pr_key", ""),
                "repo": log.get("repo", ""),
                "pr_number": log.get("pr_number", 0),
                "action": log.get("action", ""),
                "outcome": log.get("outcome", "REVIEWED"),
                "account_id": log.get("account_id", ""),
                "account_name": log.get("account_name", "Default"),
                "duration_seconds": log.get("duration_seconds", 0),
                "timestamp": ts,
                "timestamp_friendly": format_friendly_datetime(ts),
                "timestamp_relative": format_relative_time(ts, now),
                "report_file": log.get("report_file", ""),
                "summary": log.get("summary", ""),
            })

    # Per-repository breakdown
    repo_breakdown: List[Dict[str, Any]] = []
    for repo_info in repositories:
        full_name = repo_info.get("full_name", "")
        if not full_name:
            continue
        enabled = bool(repo_info.get("enabled", True))
        repo_open = [p for p in open_prs if p.get("repo") == full_name]
        repo_merged = [p for p in merged_prs if p.get("repo") == full_name]
        repo_attention = [p for p in needs_attention if p.get("repo") == full_name]
        repo_clean = [p for p in repo_open if p.get("ready_to_merge")]

        repo_breakdown.append({
            "repo": full_name,
            "enabled": enabled,
            "open_count": len(repo_open),
            "merged_count": len(repo_merged),
            "attention_count": len(repo_attention),
            "ready_to_merge_count": len(repo_clean),
        })

    # High-level Metrics
    metrics = {
        "total_open_prs": len(open_prs),
        "merged_today": len(merged_prs),
        "reviews_completed_24h": len(recent_reviews),
        "needs_attention_count": len(needs_attention),
        "ready_to_merge_count": sum(1 for p in open_prs if p.get("summary_status") == "Ready to Merge"),
        "draft_prs_count": sum(1 for p in open_prs if p.get("is_draft") or p.get("summary_status") == "Draft"),
        "needs_work_count": sum(1 for p in open_prs if p.get("summary_status") == "Needs Work"),
        "ci_failed_count": sum(1 for p in open_prs if p.get("summary_status") == "CI Failed"),
        "conflict_count": sum(1 for p in open_prs if p.get("summary_status") == "Merge Conflict"),
        "not_reviewed_count": sum(1 for p in open_prs if p.get("summary_status") == "Not Reviewed"),
        "auto_approved_count": sum(1 for p in open_prs if p.get("status_badge") == "APPROVED_BY_YOU"),
        "comments_count": sum(1 for p in open_prs if p.get("status_badge") == "COMMENTS_POSTED"),
        "check_error_count": sum(1 for p in open_prs if p.get("has_check_error")),
        "total_repositories": len([r for r in repositories if r.get("enabled", True)]),
    }

    return {
        "date": today_date,
        "generated_at": now.isoformat(),
        "generated_at_friendly": format_friendly_datetime(now.isoformat()),
        "window_hours": hours,
        "metrics": metrics,
        "open_prs": open_prs,
        "open_prs_by_author": open_prs_by_author,
        "merged_prs": merged_prs,
        "needs_attention": needs_attention,
        "recent_reviews": recent_reviews,
        "repository_breakdown": repo_breakdown,
    }


STATUS_EMOJIS = {
    "Ready to Merge": "✅ Ready to Merge",
    "Draft": "📝 Draft",
    "Needs Work": "💬 Needs Work",
    "CI Failed": "❌ CI Failed",
    "Merge Conflict": "⚠️ Merge Conflict",
    "Not Reviewed": "⏳ Not Reviewed",
}


def format_markdown_action_required(attention: List[Dict[str, Any]]) -> str:
    """Formats Action Required items into Markdown."""
    if not attention:
        return "## ⚠️ Action Required (0)\n\n*No action required at this time.*\n"
    lines = [f"## ⚠️ Action Required ({len(attention)})\n"]
    for item in attention:
        title = str(item.get("title", "")).replace("|", "\\|")
        url = item.get("html_url") or "#"
        key = item.get("pr_key", "")
        author = item.get("author", "unknown")
        reasons = "; ".join(item.get("reasons", []))
        lines.append(f"- [**{key}**: {title}]({url}) by @{author} — ⚠️ *{reasons}*")
    lines.append("")
    return "\n".join(lines)


def format_markdown_open_prs(open_prs: List[Dict[str, Any]]) -> str:
    """Formats Open Pull Requests table into Markdown."""
    lines = [f"## 📂 Open Pull Requests ({len(open_prs)})\n"]
    if open_prs:
        lines.append("| PR | Repository | Author | Created | Last Updated | Status |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for p in open_prs:
            title = str(p.get("title", "")).replace("|", "\\|")
            url = p.get("html_url") or "#"
            num = p.get("number")
            key = f"[#{num}]({url})"
            repo = p.get("repo", "")
            author = f"@{p.get('author', 'unknown')}"
            created = f"{p.get('created_at_relative', '')} <br><sub>`{p.get('created_at_friendly', '')}`</sub>"
            updated = f"{p.get('updated_at_relative', '')} <br><sub>`{p.get('updated_at_friendly', '')}`</sub>"
            raw_st = p.get("summary_status") or p.get("status_label") or "Not Reviewed"
            st_formatted = STATUS_EMOJIS.get(raw_st, f"`{raw_st}`")
            if p.get("is_draft"):
                title = f"{title} <br><sub>📝 Draft</sub>"
            if p.get("is_stacked"):
                if p.get("is_stack_root"):
                    stack_note = f" <br><sub>📚 Stack 1/{p.get('stack_total', 1)} (Root)</sub>"
                else:
                    stack_note = f" <br><sub>📚 Stack {p.get('stack_position', 1)}/{p.get('stack_total', 1)} (on #{p.get('stack_parent_number')})</sub>"
                if p.get("stack_mergeable_to", 0) > 0:
                    stack_note += f" <br><sub>🥞 Can be stacked merged to {p.get('stack_mergeable_to')}/{p.get('stack_total', 1)} stack</sub>"
                title = f"{title}{stack_note}"
            lines.append(f"| {key}: {title} | `{repo}` | {author} | {created} | {updated} | {st_formatted} |")
        lines.append("")
    else:
        lines.append("*No open pull requests across monitored repositories.*\n")
    return "\n".join(lines)


def format_markdown_merged_prs(merged_prs: List[Dict[str, Any]]) -> str:
    """Formats Merged Pull Requests table into Markdown."""
    lines = [f"## 🟣 Merged Pull Requests Today ({len(merged_prs)})\n"]
    if merged_prs:
        lines.append("| PR | Repository | Author | Created | Merged At | Branch |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for m in merged_prs:
            title = str(m.get("title", "")).replace("|", "\\|")
            url = m.get("html_url") or "#"
            num = m.get("number")
            key = f"[#{num}]({url})"
            repo = m.get("repo", "")
            author = f"@{m.get('author', 'unknown')}"
            created = f"{m.get('created_at_relative', '')} <br><sub>`{m.get('created_at_friendly', '')}`</sub>"
            merged = f"{m.get('merged_at_relative', '')} <br><sub>`{m.get('merged_at_friendly', '')}`</sub>"
            branch = f"`{m.get('base_ref', 'main')}`"
            lines.append(f"| {key}: {title} | `{repo}` | {author} | {created} | {merged} | {branch} |")
        lines.append("")
    else:
        lines.append("*No pull requests merged today in monitored repositories.*\n")
    return "\n".join(lines)


def format_markdown_review_activity(reviews: List[Dict[str, Any]]) -> str:
    """Formats 24-hour review activity into Markdown."""
    lines = [f"## ⚡ 24-Hour Review Activity ({len(reviews)})\n"]
    if reviews:
        lines.append("| Time | PR | Account | Outcome | Duration |")
        lines.append("| :--- | :--- | :--- | :--- | :---: |")
        for r in reviews[:20]:
            ts = r.get("timestamp_relative", "")
            pr_k = r.get("pr_key", "")
            acc = r.get("account_name", "Default")
            outcome = r.get("outcome", "REVIEWED")
            dur = f"{r.get('duration_seconds', 0)}s"
            lines.append(f"| {ts} | **{pr_k}** | {acc} | `{outcome}` | {dur} |")
        lines.append("")
    else:
        lines.append("*No automated reviews conducted in the last 24 hours.*\n")
    return "\n".join(lines)


def format_markdown_repositories(repos: List[Dict[str, Any]]) -> str:
    """Formats repository health breakdown into Markdown."""
    lines = ["## 📁 Monitored Repositories\n"]
    if repos:
        lines.append("| Repository | Open PRs | Merged Today | Needs Attention | Ready to Merge |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for rep in repos:
            name = rep.get("repo", "")
            lines.append(
                f"| `{name}` | {rep.get('open_count', 0)} | {rep.get('merged_count', 0)} | {rep.get('attention_count', 0)} | {rep.get('ready_to_merge_count', 0)} |"
            )
        lines.append("")
    else:
        lines.append("*No repositories configured.*\n")
    return "\n".join(lines)


def format_markdown_open_prs_by_author(by_author: List[Dict[str, Any]], author: Optional[str] = None) -> str:
    """Formats per-author Current Open PR summary into Markdown."""
    if author and author.strip():
        target_author = author.strip()
        matched = [g for g in by_author if str(g.get("author") or "").lower() == target_author.lower()]
        if not matched:
            return f"### @{target_author}\n\n*No open pull requests for @{target_author}.*\n"
        group_data = matched[0]
        lines = [f"### @{group_data.get('author', target_author)} ({group_data.get('total_open_prs', 0)})"]
        for p in group_data.get("prs", []):
            label = p.get("short_link_label") or f"#{p.get('number', '')}"
            url = p.get("html_url") or "#"
            action_summary = p.get("action_summary") or "Not Reviewed"
            lines.append(f"- [{label}]({url}) - {action_summary}")
        lines.append("")
        return "\n".join(lines)

    total_open = sum(int(g.get("total_open_prs") or 0) for g in by_author)
    lines = [f"## 👤 Open PRs by Author ({total_open})\n"]
    if not by_author:
        lines.append("*No open pull requests across monitored repositories.*\n")
        return "\n".join(lines)

    for group_data in by_author:
        author_name = group_data.get("author", "unknown")
        count = group_data.get("total_open_prs", 0)
        lines.append(f"### @{author_name} ({count})")
        for p in group_data.get("prs", []):
            label = p.get("short_link_label") or f"#{p.get('number', '')}"
            url = p.get("html_url") or "#"
            action_summary = p.get("action_summary") or "Not Reviewed"
            lines.append(f"- [{label}]({url}) - {action_summary}")
        lines.append("")
    return "\n".join(lines)


def format_markdown_summary(summary_data: Dict[str, Any], group: Optional[str] = None, author: Optional[str] = None) -> str:
    """
    Formats the daily summary into GitHub-Flavored Markdown.
    If group is specified, returns only the Markdown for that specific summary section:
    - 'attention' or 'action_required'
    - 'by_author', 'authors', or 'open_prs_by_author'
    - 'open_prs' or 'open'
    - 'merged' or 'merged_prs'
    - 'reviews' or 'activity'
    - 'repositories' or 'repos'
    """
    open_prs = summary_data.get("open_prs", [])
    by_author = summary_data.get("open_prs_by_author") or build_open_prs_by_author(open_prs)
    merged_prs = summary_data.get("merged_prs", [])
    attention = summary_data.get("needs_attention", [])
    reviews = summary_data.get("recent_reviews", [])
    repos = summary_data.get("repository_breakdown", [])

    if group in ("attention", "action_required"):
        return format_markdown_action_required(attention)
    elif group in ("by_author", "authors", "open_prs_by_author"):
        return format_markdown_open_prs_by_author(by_author, author=author)
    elif group in ("open_prs", "open"):
        return format_markdown_open_prs(open_prs)
    elif group in ("merged", "merged_prs"):
        return format_markdown_merged_prs(merged_prs)
    elif group in ("reviews", "activity"):
        return format_markdown_review_activity(reviews)
    elif group in ("repositories", "repos"):
        return format_markdown_repositories(repos)

    date_str = summary_data.get("date", now_app_tz().strftime("%Y-%m-%d"))
    gen_at = summary_data.get("generated_at_friendly", "Just now")
    metrics = summary_data.get("metrics", {})

    lines = [
        f"# 🐰 CodeRabbit Daily PR Summary - {date_str}",
        f"*Generated at {gen_at} (covering past {summary_data.get('window_hours', 24)}h)*\n",
        "## 📊 Daily Overview",
        "",
        "| Metric | Count |",
        "| :--- | :---: |",
        f"| 📂 **Total Open PRs** | **{metrics.get('total_open_prs', 0)}** |",
        f"| 🟣 **Merged Today** | **{metrics.get('merged_today', 0)}** |",
        f"| ⚡ **Reviews Completed (24h)** | **{metrics.get('reviews_completed_24h', 0)}** |",
        f"| ⚠️ **Needs Attention** | **{metrics.get('needs_attention_count', 0)}** |",
        f"| ✅ **Ready to Merge** | **{metrics.get('ready_to_merge_count', 0)}** |",
        f"| 💬 **Needs Work** | **{metrics.get('needs_work_count', 0)}** |",
        f"| ❌ **CI Failed** | **{metrics.get('ci_failed_count', 0)}** |",
        f"| ⚠️ **Merge Conflict** | **{metrics.get('conflict_count', 0)}** |",
        f"| ⏳ **Not Reviewed** | **{metrics.get('not_reviewed_count', 0)}** |",
        "",
    ]

    if attention:
        lines.append(format_markdown_action_required(attention))

    lines.append(format_markdown_open_prs_by_author(by_author))
    lines.append(format_markdown_open_prs(open_prs))
    lines.append(format_markdown_merged_prs(merged_prs))

    if reviews:
        lines.append(format_markdown_review_activity(reviews))

    if repos:
        lines.append(format_markdown_repositories(repos))

    return "\n".join(lines)


def format_html_summary(summary_data: Dict[str, Any]) -> str:
    """Formats the daily summary into a standalone styled HTML report."""
    date_str = summary_data.get("date", now_app_tz().strftime("%Y-%m-%d"))
    gen_at = summary_data.get("generated_at_friendly", "Just now")
    metrics = summary_data.get("metrics", {})
    open_prs = summary_data.get("open_prs", [])
    by_author = summary_data.get("open_prs_by_author") or build_open_prs_by_author(open_prs)
    merged_prs = summary_data.get("merged_prs", [])
    attention = summary_data.get("needs_attention", [])
    reviews = summary_data.get("recent_reviews", [])
    repos = summary_data.get("repository_breakdown", [])

    def esc(text: Any) -> str:
        return html.escape(str(text or ""))

    # Cards HTML
    cards_html = f"""
    <div class="stats-grid">
        <div class="stat-card">
            <div class="stat-val">{metrics.get('total_open_prs', 0)}</div>
            <div class="stat-lbl">📂 Open PRs</div>
        </div>
        <div class="stat-card">
            <div class="stat-val">{metrics.get('merged_today', 0)}</div>
            <div class="stat-lbl">🟣 Merged Today</div>
        </div>
        <div class="stat-card">
            <div class="stat-val">{metrics.get('reviews_completed_24h', 0)}</div>
            <div class="stat-lbl">⚡ Reviews (24h)</div>
        </div>
        <div class="stat-card {'stat-alert' if metrics.get('needs_attention_count', 0) > 0 else ''}">
            <div class="stat-val">{metrics.get('needs_attention_count', 0)}</div>
            <div class="stat-lbl">⚠️ Needs Attention</div>
        </div>
        <div class="stat-card">
            <div class="stat-val">{metrics.get('ready_to_merge_count', 0)}</div>
            <div class="stat-lbl">✅ Ready to Merge</div>
        </div>
        <div class="stat-card">
            <div class="stat-val">{metrics.get('auto_approved_count', 0)}</div>
            <div class="stat-lbl">🟢 Auto-Approved</div>
        </div>
    </div>
    """

    def status_badge_html(st: str) -> str:
        if st == "Ready to Merge":
            return '<span class="badge badge-green">✅ Ready to Merge</span>'
        elif st == "Needs Work":
            return '<span class="badge badge-yellow">💬 Needs Work</span>'
        elif st == "Draft":
            return '<span class="badge badge-gray">📝 Draft</span>'
        elif st == "CI Failed":
            return '<span class="badge badge-red">❌ CI Failed</span>'
        elif st == "Merge Conflict":
            return '<span class="badge badge-red">⚠️ Merge Conflict</span>'
        else:
            return '<span class="badge badge-gray">⏳ Not Reviewed</span>'

    # Open PRs Rows
    open_rows = ""
    for p in open_prs:
        draft_badge_html = '<div style="margin-top: 0.25rem;"><span class="badge badge-gray" style="font-size: 0.68rem;">📝 Draft</span></div>' if p.get("is_draft") else ""
        stack_badge_html = ""
        if p.get("is_stacked"):
            if p.get("is_stack_root"):
                stack_badge_html = f'<div style="margin-top: 0.25rem;"><span class="badge badge-purple" style="font-size: 0.68rem;">📚 Stack 1/{esc(p.get("stack_total"))} (Root)</span></div>'
            else:
                stack_badge_html = f'<div style="margin-top: 0.25rem;"><span class="badge badge-purple" style="font-size: 0.68rem;">📚 Stack {esc(p.get("stack_position"))}/{esc(p.get("stack_total"))} (on #{esc(p.get("stack_parent_number"))})</span></div>'
            if p.get("stack_mergeable_to", 0) > 0:
                stack_badge_html += f'<div style="margin-top: 0.2rem;"><span class="badge badge-green" style="font-size: 0.68rem;">🥞 Can be stacked merged to {esc(p.get("stack_mergeable_to"))}/{esc(p.get("stack_total"))} stack</span></div>'

        open_rows += f"""
        <tr>
            <td>
                <a href="{esc(p.get('html_url'))}" target="_blank" class="pr-link"><strong>#{esc(p.get('number'))}</strong>: {esc(p.get('title'))}</a>
                {draft_badge_html}
                {stack_badge_html}
            </td>
            <td><code>{esc(p.get('repo'))}</code></td>
            <td>@{esc(p.get('author'))}</td>
            <td>
                <div>{esc(p.get('created_at_relative'))}</div>
                <div class="text-sub">{esc(p.get('created_at_friendly'))}</div>
            </td>
            <td>
                <div>{esc(p.get('updated_at_relative'))}</div>
                <div class="text-sub">{esc(p.get('updated_at_friendly'))}</div>
            </td>
            <td>{status_badge_html(p.get('summary_status', 'Not Reviewed'))}</td>
        </tr>
        """

    # Merged PRs Rows
    merged_rows = ""
    for m in merged_prs:
        merged_rows += f"""
        <tr>
            <td>
                <a href="{esc(m.get('html_url'))}" target="_blank" class="pr-link"><strong>{esc(m.get('pr_key'))}</strong>: {esc(m.get('title'))}</a>
            </td>
            <td><code>{esc(m.get('repo'))}</code></td>
            <td>@{esc(m.get('author'))}</td>
            <td>
                <div>{esc(m.get('created_at_relative'))}</div>
                <div class="text-sub">{esc(m.get('created_at_friendly'))}</div>
            </td>
            <td>
                <div>{esc(m.get('merged_at_relative'))}</div>
                <div class="text-sub">{esc(m.get('merged_at_friendly'))}</div>
            </td>
            <td><code>{esc(m.get('base_ref'))}</code></td>
        </tr>
        """

    # Attention items
    attention_html = ""
    if attention:
        items = "".join(f"""
        <div class="attention-item">
            <a href="{esc(a.get('html_url'))}" target="_blank"><strong>{esc(a.get('pr_key'))}</strong>: {esc(a.get('title'))}</a>
            <span class="text-sub">by @{esc(a.get('author'))}</span>
            <div class="attention-reasons">⚠️ {esc('; '.join(a.get('reasons', [])))}</div>
        </div>
        """ for a in attention)
        attention_html = f"""
        <div class="section-card">
            <h2 class="section-title">⚠️ Action Required ({len(attention)})</h2>
            {items}
        </div>
        """

    # Per-Author Open PRs
    by_author_html = ""
    if by_author:
        author_blocks = []
        for g in by_author:
            pr_items = "".join(f"""
                <li style="margin-bottom: 0.35rem;">
                    <a href="{esc(p.get('html_url') or '#')}" target="_blank" class="pr-link" title="{esc(p.get('title'))}"><strong>{esc(p.get('short_link_label'))}</strong></a>
                    &mdash; <span>{esc(p.get('action_summary'))}</span>
                </li>
            """ for p in g.get("prs", []))
            author_blocks.append(f"""
                <div style="margin-bottom: 1rem;">
                    <div style="font-weight: 600; margin-bottom: 0.35rem;">@{esc(g.get('author'))} <span class="text-sub">({esc(g.get('total_open_prs'))})</span></div>
                    <ul style="margin: 0; padding-left: 1.25rem;">{pr_items}</ul>
                </div>
            """)
        by_author_html = f"""
        <div class="section-card">
            <h2 class="section-title">👤 Open PRs by Author ({len(open_prs)})</h2>
            {''.join(author_blocks)}
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Daily PR Summary - {esc(date_str)}</title>
    <style>
        :root {{
            --bg: #0f172a;
            --surface: #1e293b;
            --surface-hover: #334155;
            --border: #334155;
            --text: #f8fafc;
            --text-muted: #94a3b8;
            --primary: #6366f1;
            --success: #10b981;
            --danger: #ef4444;
            --warning: #f59e0b;
        }}
        body {{
            background: var(--bg);
            color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            margin: 0;
            padding: 2rem;
            line-height: 1.5;
        }}
        .container {{ max-width: 1100px; margin: 0 auto; }}
        header {{ margin-bottom: 2rem; border-bottom: 1px solid var(--border); padding-bottom: 1rem; }}
        h1 {{ margin: 0 0 0.5rem 0; font-size: 1.8rem; display: flex; align-items: center; gap: 0.5rem; }}
        .text-sub {{ font-size: 0.8rem; color: var(--text-muted); }}
        .stats-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
            gap: 1rem;
            margin-bottom: 2rem;
        }}
        .stat-card {{
            background: var(--surface);
            padding: 1.25rem;
            border-radius: 8px;
            border: 1px solid var(--border);
            text-align: center;
        }}
        .stat-alert {{ border-color: var(--danger); background: rgba(239, 68, 68, 0.08); }}
        .stat-val {{ font-size: 1.8rem; font-weight: bold; margin-bottom: 0.25rem; }}
        .stat-lbl {{ font-size: 0.85rem; color: var(--text-muted); font-weight: 500; }}
        .section-card {{
            background: var(--surface);
            border-radius: 8px;
            border: 1px solid var(--border);
            padding: 1.25rem;
            margin-bottom: 2rem;
        }}
        .section-title {{ margin-top: 0; font-size: 1.25rem; margin-bottom: 1rem; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; text-align: left; }}
        th, td {{ padding: 0.75rem; border-bottom: 1px solid var(--border); }}
        th {{ color: var(--text-muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }}
        a.pr-link {{ color: #a5b4fc; text-decoration: none; }}
        a.pr-link:hover {{ text-decoration: underline; }}
        .badge {{
            display: inline-block;
            padding: 0.2rem 0.5rem;
            border-radius: 4px;
            font-size: 0.75rem;
            font-weight: 600;
        }}
        .badge-info {{ background: rgba(99, 102, 241, 0.2); color: #c7d2fe; }}
        .badge-green {{ background: rgba(16, 185, 129, 0.2); color: #6ee7b7; }}
        .badge-red {{ background: rgba(239, 68, 68, 0.2); color: #fca5a5; }}
        .badge-yellow {{ background: rgba(245, 158, 11, 0.2); color: #fcd34d; }}
        .badge-gray {{ background: rgba(148, 163, 184, 0.2); color: #cbd5e1; }}
        .attention-item {{ padding: 0.75rem 0; border-bottom: 1px solid var(--border); }}
        .attention-item:last-child {{ border-bottom: none; }}
        .attention-reasons {{ color: var(--danger); font-size: 0.85rem; margin-top: 0.25rem; }}
        code {{ background: rgba(255, 255, 255, 0.1); padding: 0.15rem 0.3rem; border-radius: 3px; font-size: 0.85rem; }}
    </style>
</head>
<body>
    <div class="container">
        <header>
            <h1>🐰 CodeRabbit Daily PR Summary</h1>
            <div class="text-sub">Date: {esc(date_str)} | Generated at {esc(gen_at)} | Past {summary_data.get('window_hours', 24)}h</div>
        </header>

        {cards_html}
        {attention_html}
        {by_author_html}

        <div class="section-card">
            <h2 class="section-title">📂 Open Pull Requests ({len(open_prs)})</h2>
            {"<table><thead><tr><th>PR</th><th>Repository</th><th>Author</th><th>Created</th><th>Last Updated</th><th>Status</th></tr></thead><tbody>" + open_rows + "</tbody></table>" if open_prs else "<p class='text-sub'>No open PRs found.</p>"}
        </div>

        <div class="section-card">
            <h2 class="section-title">🟣 Merged Pull Requests Today ({len(merged_prs)})</h2>
            {"<table><thead><tr><th>PR</th><th>Repository</th><th>Author</th><th>Created</th><th>Merged At</th><th>Base Branch</th></tr></thead><tbody>" + merged_rows + "</tbody></table>" if merged_prs else "<p class='text-sub'>No pull requests merged today.</p>"}
        </div>
    </div>
</body>
</html>
    """
