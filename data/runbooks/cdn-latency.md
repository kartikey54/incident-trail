# Runbook: CDN edge latency alerts

Owner: edge-team.

## Symptoms
- `cdn_edge_latency_p95` alert for one or two points of presence.
- Usually affects static assets only. API traffic goes through the API gateway, not the CDN cache.

## Triage
- If only one POP is slow and origin error rate is flat, this is an edge issue, not a backend incident. Hand it to the edge team and keep going.
- If every POP is slow and origin 5xx is up, look at the origin service.
