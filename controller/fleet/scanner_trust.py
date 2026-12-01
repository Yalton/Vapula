"""Scanner trust policy for agent label events and approved issue text."""

from __future__ import annotations

from datetime import timedelta

LABEL = "agent"

def agent_labeler(events):
    """(login, event id) of whoever last added the fleet label, or None.

    Gitea records a label change as a "label" event whose body is "1" for an
    add and "" for a removal; labels set when an issue is created are recorded
    the same way, as added by its poster. Event ids only grow, so the highest
    add is the most recent one.
    """
    latest = agent_label_event(events)
    login = ((latest or {}).get("user") or {}).get("login")
    return (login, latest.get("id")) if login else None


def agent_label_event(events):
    """The timeline event that last added the fleet label, or None."""
    adds = [event for event in events
            if event.get("type") == "label" and event.get("body") == "1"
            and (event.get("label") or {}).get("name") == LABEL]
    return max(adds, key=lambda event: event.get("id") or 0) if adds else None


# Adding a label moves an issue's updated_at to the label event's created_at,
# to the second (Gitea 1.27, checked live 2026-10-13 on a test repository).
# So do a body edit, a title edit, a comment and any other label change; a
# comment edit does not. Body edits leave no timeline event, so updated_at is
# the only trace of them.
LABEL_TOUCH_TOLERANCE = timedelta(seconds=2)


def unchanged_since_label(issue, event, *, parse_instant):
    """Whether nothing has touched *issue* since label *event*.

    Over-strict by design: a comment or another label change after the label
    counts as a change too, since Gitea cannot tell those from a body edit.
    An unreadable timestamp answers False.
    """
    updated = parse_instant((issue or {}).get("updated_at") or "")
    labelled = parse_instant((event or {}).get("created_at") or "")
    return updated is not None and labelled is not None \
        and updated <= labelled + LABEL_TOUCH_TOLERANCE


def trusted_labelers(repo, bot, user_owner=True, *, fleet_settings):
    """Logins whose agent label starts work on *repo*, lowercased.

    The bot always qualifies: it labels the issues it files itself
    (discoveries). So does the repository's owner: *user_owner* is that owner's
    login (for an organisation, the one fleet.org_owners names), True for the
    repository's own owner, or falsy when it has none, as an organisation
    fleet.org_owners does not list.
    fleet.trusted_labelers adds users fleet-wide, and
    fleet.repo_trusted_labelers adds users for one repository; neither can
    remove the defaults. Both live in the controller's fleet-settings.json: a
    repository's own .fleet.json is ignored here, since anyone who can push
    the repository could add themselves to it (vap-7nvb).
    """
    fleet = fleet_settings.fleet if fleet_settings else None
    extra = (*fleet.trusted_labelers, *fleet.labelers_for(repo)) if fleet else ()
    owner = ((user_owner,) if isinstance(user_owner, str) else (repo.split("/", 1)[0],)) if user_owner else ()
    return {name.lower() for name in (*owner, bot, *extra)}
