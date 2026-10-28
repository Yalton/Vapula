"""Per-repository maintenance discovery and its isolated failure reporting."""

from __future__ import annotations

import sys

from fleet import maintenance, maintenance_view, project, view_registry

def run_maintenance_discovery(repos, token, dry_run, live_detections=None, *, state_dir,
                              gitea, open_enable_pulls, fetch_file_for_preflight,
                              requeue_refreshed_issues, queue_decision_assessments,
                              one_line, scan_timeout):
    """Scan tracked repos independently and update Vapula maintenance state.

    Live-check detections a repository has due are appended to
    `live_detections` for the live phase; none runs here.
    """
    maintenance_failed = False
    try:
        known_maintained = maintenance_view.list_repos()
    except Exception:
        known_maintained = {}
    enable_pulls = {}
    if not dry_run:
        try:
            enable_pulls = open_enable_pulls(repos, token)
        except scan_timeout:
            raise
        except Exception as exc:  # noqa: BLE001 - enrollment PRs show up next scan
            print(f"  maintenance enrollment PR search failed ({one_line(exc, token)})",
                  file=sys.stderr)
    for repo in repos:
        try:
            view_row = known_maintained.get(repo) or {}
            if view_row.get("suppressed") is True:
                raw = fetch_file_for_preflight(repo, project.CONFIG_PATH, token)
                if project.maintenance_policy(raw) is None:
                    if not dry_run:
                        maintenance_view.not_enrolled(repo)
                elif view_row.get("status") in {"pending", "unenrolled", "setup-closed"}:
                    pass  # verify branch protection and pinned policy before resuming work
                else:
                    number = view_row.get("unenroll_pr_number")
                    pull = gitea(f"/repos/{repo}/pulls/{number}", token) if number else {}
                    if pull.get("state") == "closed" and not (pull.get("merged") or pull.get("merged_at")):
                        if not dry_run:
                            maintenance_view.resume_after_closed_unenroll(repo)
                    else:
                        print(f"  {repo}: maintenance suppressed pending owner unenrollment")
                        continue
            result = maintenance.scan_repo(
                repo, token, gitea, fetch_file_for_preflight,
                state_dir / "maintenance", dry_run=dry_run)
            if live_detections is not None and (result.get("live_detection") or {}).get("repo"):
                live_detections.append(result["live_detection"])
            if not dry_run and result["status"] in {"scanned", "current"}:
                try:
                    if view_row.get("suppressed") is True and view_row.get("status") in {
                            "pending", "unenrolled", "setup-closed"}:
                        maintenance_view.activated(repo)
                    maintenance_view.scan(repo, result)
                except Exception as exc:  # UI projection does not change scan success
                    detail = one_line(exc, token)
                    print(f"  {repo}: maintenance view unavailable ({detail})", file=sys.stderr)
                    try:
                        view_registry.record_alert(f"{repo}: maintenance view unavailable ({detail})")
                    except Exception:
                        pass
            if not dry_run and result["status"] == "not-enrolled" and repo in known_maintained:
                row = known_maintained[repo]
                setup_closed = False
                if row.get("status") == "pending" and row.get("pr_number"):
                    pull = gitea(f"/repos/{repo}/pulls/{row['pr_number']}", token) or {}
                    setup_closed = pull.get("state") == "closed" and not (pull.get("merged") or pull.get("merged_at"))
                maintenance_view.not_enrolled(repo, setup_closed=setup_closed)
            if not dry_run and result["status"] == "not-enrolled" and enable_pulls.get(repo):
                # Only while the default branch has not opted in: an active
                # policy is never shown as pending again.
                pulls = enable_pulls[repo]
                row = maintenance_view.list_repos().get(repo) or {}
                if not (row.get("status") == "pending" and
                        any(pull["number"] == row.get("pr_number") for pull in pulls)):
                    maintenance_view.pending(repo, max(pulls, key=lambda pull: pull["number"]))
            if not dry_run and result.get("refreshed_issues"):
                requeue_refreshed_issues(repo, result["refreshed_issues"], token)
            if not dry_run and result["status"] == "scanned" and result.get("new_issues"):
                try:
                    queued = queue_decision_assessments(repo, result["new_issues"], token)
                    if queued:
                        print(f"  {repo}: queued {len(queued)} owner-decision assessment(s)")
                except scan_timeout:
                    raise
                except Exception as exc:  # noqa: BLE001 - the issue stands; alert for a human
                    detail = one_line(exc, token)
                    print(f"  {repo}: owner-decision assessment not queued ({detail})",
                          file=sys.stderr)
                    try:
                        view_registry.record_alert(
                            f"{repo}: owner-decision assessment not queued ({detail})")
                    except Exception:
                        pass
            if result["status"] == "scanned":
                print(f"  {repo}: maintenance inventory {len(result['inventory']['modules'])} "
                      f"module(s), {result['created']} candidate(s), "
                      f"{result['deferred']} deferred")
            if result["status"] in {"scanned", "current"}:
                for gap in result.get("upkeep_gaps") or ():
                    print(f"  {repo}: upkeep check gap ({one_line(gap, token)})", file=sys.stderr)
                ci = result.get("default_ci") or {}
                if ci.get("gap"):
                    print(f"  {repo}: default-branch CI not read ({one_line(ci['gap'], token)})",
                          file=sys.stderr)
                elif ci.get("failing") and not dry_run:
                    # Repeated every scan while red; the alert list counts repeats.
                    issue = f" (issue #{ci['issue']})" if ci.get("issue") else ""
                    view_registry.record_alert(f"{repo}: default branch {ci['branch']} CI "
                                               f"failing at {ci['commit'][:7]}{issue}")
        except Exception as exc:  # one repository must not halt the others
            maintenance_failed = True
            detail = one_line(exc, token)
            print(f"  {repo}: maintenance scan incomplete ({detail})", file=sys.stderr)
            if not dry_run:
                try:
                    view_registry.record_alert(f"{repo}: maintenance scan incomplete ({detail})")
                except Exception:
                    pass
                try:
                    if repo in maintenance_view.list_repos():
                        maintenance_view.scan(repo, {}, error=detail)
                except Exception:
                    pass

    return maintenance_failed
