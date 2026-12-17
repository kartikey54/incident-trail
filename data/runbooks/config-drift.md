# Runbook: manual config changes (config drift)

Owner: platform-sre.

## Symptoms
- Errors start minutes after someone changed a running service by hand (`kubectl set env`, `kubectl edit`), with no deploy in between.
- The running config no longer matches git. The config audit log shows the change, who made it and its change id.

## Mitigation
- Revert the manual change with `configctl revert <service> <change-id>`. This puts back the value from git. It needs on-call approval.
- Do not roll back the last deploy: the deploy did not cause it, and a rollback keeps the drifted value.
- Do not raise the pool size by hand: that is another manual change on top of the first.

## Follow-up
- Ask the person who made the change what they meant to fix, and make the change through git if it is still needed.
