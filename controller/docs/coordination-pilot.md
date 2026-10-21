# Distributed coordination pilot runbook

This runbook prepares the eight-session, three-repository, two-provider trial
in `vap-c07t.8`. It is a trial procedure, not deployment evidence. The
OpenCode 2.0.32 plugin currently supports presence and queued mail. Delegation
acceptance returns `UNSUPPORTED_RUNTIME` until `vap-c07t.6.2` proves a trusted
sender fence and `vap-c07t.6.3` proves guarded origin Beads handoff. Do not
include Beads ownership transfer in a trial or call the full epic ready until
those gates pass.

## Before enrollment

1. Deploy the reviewed coordination branch through the normal Vapula release
   path. Confirm the running service revision and back up its SQLite database.
   Check that the main listener is reachable and `/team-mcp`, job API and fleet
   scan services are healthy. The coordination routes are disabled by default.
2. Choose three enrolled repositories and record their canonical `owner/name`
   IDs in the pilot Bead. Do not enroll Vapula itself for fleet intake. Confirm
   Beads 1.3 server access for each repository before any future handoff test.
3. Provision separate principals for each installation using
   `python3 -m vapula.coordtoken NAME --repo OWNER/REPO --scope register
   --scope discover --scope message --enable`, adding scopes only where needed.
   Store printed credentials in mode `0600` files on the corresponding machines.
   Restart `vapula.service` to load the config. Use the [OpenCode adapter](../../adapters/opencode-vapula/README.md)
   for interactive OpenCode and the [generic bridge](../../adapters/coordination-bridge/README.md)
   for a harness with no native adapter. A bridge consumer must durably queue
   each peer message before acking it.
4. Start eight sessions across the three repositories and at least two model
   providers. Confirm each appears once with the correct principal, repository,
   runtime and model on **Connected agents**. Record the eight session IDs and
   the branch/service revision in the pilot Bead. Capabilities are reported
   metadata; `supportsSafePause` must be false for the current OpenCode adapter.

## Trial checks

Run for two hours. At start, every 30 minutes, after each fault exercise, and
at end, capture a read-only aggregate snapshot:

```sh
PYTHONPATH=controller python3 -m vapula.coordmetrics --db ~/.local/state/vapula/vapula.db
```

The snapshot counts active and stale unended sessions, mail recipient states,
expired bodies waiting for pruning, delegation states and active help
reservations. It does not expose message bodies or credentials. It is an
aggregate; retain message IDs, recipient IDs and replay cursors in the pilot
Bead to prove individual delivery and deduplication.

Send scoped principal-addressed and exact-session messages between the three
repositories. Expect only sessions with access to the same canonical repository
to exchange mail. Keep `clientRef` stable when retrying a send; the returned
`messageId` must be unchanged. Hold a recipient busy while sending, then show
that its harness admits mail at a safe checkpoint and the recipient event moves
from `queued` to `surfaced`. Read acknowledgement is separate from surfacing.
Reconnect a recipient and replay from its saved cursor; no message ID should be
processed twice.

Exercise one clean disconnect, one process crash, one controller restart, and
one network outage/recovery. A clean disconnect disappears immediately. A
crashed session disappears from live discovery after its lease; a reconnect
has a new server session ID. Mail to a stable principal survives a disconnect;
mail to an exact old session does not move to the replacement. After service
restart, replay the mailbox cursor and confirm pending bodies and recipient
states persist. A revoked or rotated principal must lose API access and
disappear from the owner roster after config restart:

```sh
PYTHONPATH=controller python3 -m vapula.coordtoken NAME --revoke
systemctl --user restart vapula.service
```

Check the old session token against `GET /api/v1/coordination/agents`: expect
401. Confirm other principals remain connected. Remove the revoked credential
from its machine. Record any stale session, lost message, duplicate processing,
authorization leak or service regression as a Bead with the observed session
and message IDs. The pilot passes only after two hours with no lost persisted
mail, no dual Beads ownership, bounded stale-session expiry, deduplicated
replay, working revocation and unchanged legacy service checks. The Beads
ownership portion requires the separate delegation gates above.
