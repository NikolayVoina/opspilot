# Roll back a bad release

Use when an incident started within 30 minutes of a deploy.

## Diagnose

List the history and compare the start of the incident with the time of the revision.
```bash
helm history RELEASE -n NS
kubectl rollout history deployment/NAME -n NS
```

## Fix

```bash
helm rollback RELEASE REVISION -n NS --wait
```
For plain manifests use kubectl rollout undo. Pause the GitOps sync in Argo CD first, otherwise it reapplies the bad version. Do not roll back past a destructive database migration.

## Escalate

If a migration dropped or renamed columns, stop and call the service owner: fix forward.
