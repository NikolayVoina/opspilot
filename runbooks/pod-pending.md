# Pod stuck in Pending

The scheduler cannot find a node for the pod, or its volume cannot bind.

## Diagnose

kubectl describe pod shows FailedScheduling with the reason: 'Insufficient cpu', 'Insufficient memory', an untolerated taint, or an unbound PersistentVolumeClaim.

## Fix

For insufficient resources lower the pod's requests or add a node and check the cluster autoscaler log. For taints add a toleration. For volumes check the StorageClass exists and the volume is in the same availability zone as the node.

## Escalate

Escalate to the platform team if the autoscaler has hit the node group maximum or the cloud quota.
