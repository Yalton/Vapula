# Vapula Go Core Interface Specification

## Compute Runner Routes (`vap-f9m4.3`)

- `GET /healthz` — runner liveness check.
- `GET /v1/capacity` — runner core count, active run count, and warm slot keys.
- `POST /v1/runs/{id}` — execute a v2-ticket-authenticated container run with workspace tar archive upload.
