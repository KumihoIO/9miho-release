# Remote GPU controller contract v1

This is the provider-neutral wire boundary used by 9miho Canvas model nodes.
Google Cloud, Runpod, and future AWS/Azure adapters may manage compute
differently, but the Canvas does not change when they implement this contract.

## Authentication and transport

- The base URL is remote HTTPS with no query, fragment, or embedded user info.
- Every route except health requires `Authorization: Bearer <access-token>`.
- The access token belongs in the operator's secret manager and the 9miho OS
  keyring. It must not appear in a Canvas file, URL, instance metadata, model
  manifest, log, or command-line argument.
- The controller is the authentication boundary. A raw ComfyUI port is never
  an acceptable implementation of this contract.

## Routes

### `GET /v1/health`

Returns `200` with at least `{"status":"ok"}`. It must not start billable
compute merely because a settings screen probes health.

### `POST /v1/videos`

Accepts the same `application/json` or `multipart/form-data` body as the local
9miho inference service. It validates and durably records the request before it
starts or wakes compute, then returns `202` with:

```json
{
  "id": "opaque-job-id",
  "status": "queued",
  "created_at": 0,
  "detail": "Queued; starting GPU compute if needed"
}
```

Create is not idempotent. Clients must never automatically retry a POST whose
outcome is unknown.

### `GET /v1/videos/{id}`

Returns one of `queued`, `in_progress`, `completed`, `failed`, or `cancelled`.
Progress is a number from 0 through 1 when known. A completed job may advertise
named `artifacts`, currently `proxy` and `hdr_exr`.

### `GET /v1/videos/{id}/content`

Returns or redirects to the validated primary result after completion.

### `GET /v1/videos/{id}/content/{artifact}`

Returns or redirects to a validated named companion. Missing optional
companions return `404`; incomplete jobs return `409`.

### `DELETE /v1/videos/{id}`

Requests cancellation for an active leased job or deletes a terminal/unleased
job and its retained request/result objects. Repeating DELETE is safe and
returns `204` when the job no longer exists.

## Lifecycle invariants

1. A queued request is durable before compute starts.
2. At most one worker owns a job lease at a time.
3. Polling can wake stopped compute, but health probes cannot.
4. Results are published only after their complete artifact set is durable.
5. A retry after worker loss resumes/reclaims the same job; it does not create
   a second generation.
6. Idle shutdown checks both queue state and active leases.
7. Provider-specific IDs, API keys, prices, and machine state never leak into
   Canvas graph documents.

The asynchronous shape is mandatory on Runpod's HTTP proxy because the proxy
has a 100-second connection limit, while video renders can run for minutes.

The public Runpod controller in this revision is an alpha transport/lifecycle
bridge, not yet a full implementation of invariants 1, 4, and 5: it persists
active IDs but not request bodies or completed artifacts. Therefore its setup
defaults to on-demand capacity and requires explicit `-Spot` opt-in. It must
not be described as production-ready until durable replay and artifact
publication tests pass.
