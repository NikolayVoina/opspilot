# PostgreSQL connection exhaustion

Clients see 'FATAL: sorry, too many clients already' or pool timeouts.

## Diagnose

```sql
SELECT state, count(*) FROM pg_stat_activity GROUP BY state;
SELECT pid, now() - xact_start AS age, query FROM pg_stat_activity WHERE state = 'idle in transaction' ORDER BY age DESC;
```
Many 'idle in transaction' sessions point at an application that does not close transactions.

## Fix

Terminate the oldest idle transactions with pg_terminate_backend(pid). Set idle_in_transaction_session_timeout to 60s. Put PgBouncer in transaction mode in front instead of raising max_connections, which needs a restart.

## Escalate

Page the database owner before any restart or failover.
