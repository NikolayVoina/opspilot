# High HTTP 5xx error rate

The ingress returns more than 2 percent 5xx responses for five minutes.

## Diagnose

Split by code. 502 means the upstream closed the connection or crashed, 503 means no ready endpoints, 504 means the upstream timed out. Check whether a deploy or a config change happened in the last 30 minutes.

## Fix

If a release correlates, roll back first and investigate later. For 503 check readiness probes and kubectl get endpoints. For 504 look for a slow dependency before raising timeouts.

## Escalate

Above 10 percent for five minutes, declare a SEV-1 and open an incident channel.
