# Container OOMKilled

The kernel killed the container because it exceeded its memory limit. Last state shows reason OOMKilled and exit code 137.

## Diagnose

```bash
kubectl top pod POD -n NS --containers
kubectl get pod POD -n NS -o jsonpath='{.status.containerStatuses[*].lastState}'
```
A sawtooth memory graph is a leak. A sudden jump follows a traffic spike or a large request.

## Fix

Raise resources.limits.memory by 25 to 50 percent as a stopgap. For JVM services set MaxRAMPercentage to 75 so the heap respects the limit. Restarting only buys time when there is a leak.

## Escalate

Give the service owner a heap dump and the memory graph.
