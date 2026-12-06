"""Launch failures during a scan's dispatch (vap-hyrr).

A bead whose launch fails stays claimed until dispatch ends, then is handed
back. Reopened at once, it would be the next claim again, so one bead that
fails every scan would hold every bead queued behind it: on 2026-12-05
slop-infra-6e2 hit a ReadTimeout every scan for 45 minutes and
velma-dictate-78a, queued behind it, never launched. Kept claimed, the claim
skips it and dispatch goes on to the next bead; the next scan retries it.
"""

from __future__ import annotations

import sys

from fleet import beads, server_beads, view_registry
from fleet.bead_work import bead_source, work_name

# Launch failures after which a dispatch stops claiming. One bad bead must not
# starve the queue, but when Docker or Gitea is down every launch fails, and
# claiming the whole queue would alert on each bead and spend the scan's deadline.
MAX_FAILED_LAUNCHES = 3


def launch_failed(bead, why, failed):
    """Record a bead whose launch failed in *failed*, and say why where the owner looks.

    A refusal that repeats every scan (no agent for the tier, a broken image)
    would otherwise only reach the scan log: the reason goes to the view's
    alerts and the source bead's notes once, until it changes.
    """
    metadata = bead.get("metadata") or {}
    failed.append(bead["id"])
    print(f"  {work_name(metadata)}: launch failed ({why}); handed back after this scan's launches",
          file=sys.stderr)
    if metadata.get("launch_failure") != why:
        _report(bead["id"], metadata, why)


def _report(bead_id, metadata, why):
    try:
        beads.set_metadata(bead_id, launch_failure=why)
        view_registry.record_alert(f"{work_name(metadata)}: launch failed: {why}")
        source = bead_source(metadata)
        if source:
            server_beads.note(source[0], source[1], f"Fleet could not start this bead: {why}. "
                                                    "The fleet retries it each scan.")
    except Exception as exc:  # noqa: BLE001 - the bead is handed back regardless; the report is best effort
        print(f"  {work_name(metadata)}: could not report the launch failure ({exc})", file=sys.stderr)


def hand_back_failed(failed):
    """Reopen the beads whose launch failed this dispatch, each on its own."""
    for bead_id in failed:
        try:
            beads.reopen(bead_id)
        except Exception as exc:  # noqa: BLE001 - one lost hand-back must not strand the rest
            print(f"  {bead_id}: could not hand back the failed launch ({exc})", file=sys.stderr)
