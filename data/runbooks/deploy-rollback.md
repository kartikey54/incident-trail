# Runbook: rolling back a deploy

Owner: release-engineering.

## When
- Errors or latency regress within 30 minutes of a deploy and the change is the most likely cause.

## How
1. Find the previous good release in the deploy log.
2. Roll back with `deployctl rollback <service> --to <version>`. This also restores the release's config.
3. Watch the error rate and the main saturation metric for 10 minutes.

## Policy
- Production rollbacks need a human approval from the on-call engineer. Record who approved and why.
- After a rollback, open a follow-up to fix forward. Never re-deploy the same change unchanged.
