# Node NotReady

The control plane stopped receiving heartbeats from kubelet. After five minutes pods are evicted.

## Diagnose

Run kubectl describe node and read Conditions: MemoryPressure, DiskPressure, PIDPressure. Then connect to the node and check kubelet and containerd.
```bash
systemctl status kubelet containerd
journalctl -u kubelet --since '15 min ago'
```

## Fix

Cordon the node first, then drain it.
```bash
kubectl cordon NODE
kubectl drain NODE --ignore-daemonsets --delete-emptydir-data
```
Restart kubelet. If it does not recover in ten minutes replace the instance.

## Escalate

If more than one node is NotReady, declare an incident and suspect the network or the control plane.
