# ADR-0006: k3s on one EC2 server instead of EKS

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

OpsPilot investigates Kubernetes workloads, so it needs a real Kubernetes of its own: Helm, RBAC,
probes, network policies and secrets from a secret manager. The infrastructure budget is small and
fixed, so the server exists only during working sessions and is destroyed afterwards.

## Options

1. **Amazon EKS.** The managed standard, with managed node groups, IAM roles for pods and upgrades
   done by AWS. The control plane alone costs about 0.10 USD an hour, close to the price of our
   whole server, plus a NAT gateway or public nodes.
2. **Docker Compose on a server.** Cheapest and simplest, but no RBAC, probes or network policies,
   and nothing for the diagnostics agent to read.
3. **k3s on one EC2 instance.** A certified Kubernetes distribution in one binary. Same API, same
   Helm chart, same RBAC.

## Decision

Option 3. Terraform creates one server in a VPC that accepts no inbound connections
([`infra/cluster`](../../infra/cluster)), k3s is installed at first boot, and the same Helm chart
([`deploy/helm/opspilot`](../../deploy/helm/opspilot)) would install on EKS.

## Consequences

- About 0.13 USD an hour, and `terraform destroy` stops the bill.
- One server and one copy of everything: if it dies, OpsPilot is down. Not acceptable in production.
- Things EKS gives for free are missing or done by hand: several availability zones, control plane
  upgrades, hosting the keys for IAM roles per pod (done with an S3 bucket instead,
  [ADR-0019](0019-a-role-per-pod-through-the-clusters-own-oidc-issuer.md)).
- Moving to EKS means new Terraform for the cluster and small changes to chart values (storage
  class, ingress, pod identity). The application manifests stay.
