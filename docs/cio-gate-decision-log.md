# CIO gate decision log (dm#1046)

`POST /api/v1/decision-log` stores one record per CIO gate decision in the Mongo collection
`cio_gate_decisions`. The CIO never talks to Mongo (petrosa-cio#410); data-manager owns the route
and the collection. Only a verified CIO caller (`X-Petrosa-Service: cio` with its bearer token) may write; any other or unverified caller gets 403, also in audit auth mode.

Body (extra fields are rejected): `decision_id` (string, unique key), `decided_at` (datetime, stored in UTC,
not more than one day in the future), `decision` (outcome string, up to 64 characters) and `context`
(object, at most 16 KB and 6 levels deep, keys without `$` or `.`). A repeated `decision_id` updates the
same document (answer `created: false`).

Retention: a TTL index on `decided_at` (ascending, `expireAfterSeconds=604800`, 7 days, index name
`application_ttl`). Mongo removes expired documents in a background pass, so **cleanup is eventual**:
a document can stay readable for a while after 7 days. There is no MySQL copy.

The collection is not in the generic gateway policy, so the generic gateway denies it. The separate
`cio_decisions` collection (execution events, 1-day TTL) is unchanged.
