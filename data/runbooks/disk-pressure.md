# Runbook: disk pressure on log nodes

Owner: observability.

## Symptoms
- `node_disk_used_percent` above 85 percent on a log-shipper node.

## Triage
- Log nodes do not serve user traffic. Disk pressure there can delay logs but cannot cause user-facing 5xx.
- Rotate old segments with `logctl prune --older-than 3d`.
