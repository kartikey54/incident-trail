# Runbook: Kafka consumer lag

Owner: data-platform.

## Symptoms
- `kafka_consumer_lag` above 10,000 messages for a consumer group.

## Triage
- Lag on analytics consumers is common during peaks and is not user-facing.
- Lag on the payments-ledger consumer delays settlement but does not fail API calls.
- Scale consumers only if lag grows for more than 20 minutes.
