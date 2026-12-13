# Pod in CrashLoopBackOff

The container starts, exits, and kubelet restarts it with a growing delay.

## Diagnose

Read why the previous container died before touching anything.
```bash
kubectl describe pod POD -n NS
kubectl logs POD -n NS --previous
```
Exit code 1 is usually an application error, 127 a missing command, 137 a kill by SIGKILL. For 137 with reason OOMKilled use the OOMKilled runbook.

## Fix

Check for a missing Secret or ConfigMap key, a wrong entrypoint, or a liveness probe that fires before the app is up. Add a startupProbe for slow starters. If the crash began with a release, roll back.

## Escalate

Escalate to the service owner if logs --previous is empty and the events show no probe failure.
