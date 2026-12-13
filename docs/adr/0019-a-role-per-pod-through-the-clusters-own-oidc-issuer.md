# ADR-0019: A role per pod, through the cluster's own OIDC issuer

- **Status:** Accepted, not yet run on AWS
- **Date:** 2026-12-13

## Context

The server is one EC2 instance with k3s ([ADR-0006](0006-k3s-on-one-server-not-eks.md)). Pods
that called AWS read the instance role from the metadata address (169.254.169.254): the api for
the incident archive in DynamoDB, LiteLLM for Bedrock ([ADR-0016](0016-bedrock-as-the-second-provider.md)).
So both held the same role, and the network policy was the only thing deciding who could get it.

The application secret (`opspilot/app`: the Anthropic key, Langfuse keys, the LiteLLM master key)
was moved off that role earlier, to a role that External Secrets assumed with an external ID that
Terraform pushed onto the server. AWS says an external ID is
[not a secret](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_common-scenarios_third-party.html):
it is an argument against the confused deputy, not a credential. The arrangement also did not
reach Argo CD, whose SecretStore was left on the instance role and so could no longer read the
secret.

What a review asked for: the role the api can reach must not read the secret; it must write and
read incidents and nothing else.

## Options

1. **Keep one instance role, narrow it.** Still shared by every pod that reaches the metadata
   address; any pod in a namespace without our network policy (operators, Argo CD) can reach it.
2. **Static keys per pod** in Kubernetes Secrets. Long-lived keys to rotate and to leak, the thing
   short-lived roles exist to replace.
3. **IAM Roles Anywhere.** Certificates per workload from a private CA; a CA to run and protect.
4. **IRSA without EKS.** Kubernetes already signs a token for each ServiceAccount. Make the
   cluster's signing keys public under an HTTPS address, register that address as an OIDC identity
   provider in IAM, and give each role a trust policy that names one ServiceAccount. AWS STS then
   swaps a pod's token for keys of its own role. This is how EKS does it; EKS also hosts the keys
   and adds the token to the pod with a webhook.

## Decision

Option 4. Three roles, each trusting only the ServiceAccounts that need it
([`infra/cluster/main.tf`](../../infra/cluster/main.tf), `pod_roles`):

| Role | ServiceAccount | May |
| --- | --- | --- |
| `opspilot-api` | `opspilot/api` | put and get incidents, query the two indexes |
| `opspilot-litellm` | `opspilot/litellm` | call one Bedrock model through the EU profile |
| `opspilot-external-secrets` | `opspilot/external-secrets`, `argocd/external-secrets` | read `opspilot/app` and the LiteLLM salt |

- **The issuer.** k3s starts with `service-account-issuer` set to the address of an S3 bucket.
  The bucket serves two files, the OIDC discovery document and the public keys, to anyone; that is
  what makes them checkable, and they hold nothing secret.
- **Who writes the keys.** Terraform copies them from the server to the bucket with the
  credentials of whoever applies it ([`publish-oidc.sh`](../../infra/cluster/publish-oidc.sh)).
  The server has no right to write there: a pod that reached the node's role could otherwise put
  its own key in place and sign tokens for any of the three roles.
- **The pods.** The chart adds to the api and LiteLLM pods what the EKS webhook would: a projected
  token with audience `sts.amazonaws.com`, valid for an hour and renewed by the kubelet, and
  `AWS_ROLE_ARN` with `AWS_WEB_IDENTITY_TOKEN_FILE`, which every AWS SDK reads. External Secrets
  asks Kubernetes for a token of its ServiceAccount itself (`auth.jwt`) and reads the role from the
  ServiceAccount's `eks.amazonaws.com/role-arn` annotation.
- **The node's role** keeps only ECR pulls and SSM. No pod in the `opspilot` namespace may reach
  the metadata address. The hop limit stays at 2, because the Sigstore policy-controller (in its
  own namespace) reads our signatures from ECR with the node's role.

## Consequences

- A pod gets the rights of its own job and no more. A break-in into the api cannot read the API
  keys; a break-in into LiteLLM cannot write incidents.
- Argo CD reads the repository token through the same role, so GitOps works again with a private
  repository.
- The design is the one EKS uses, so moving to EKS changes where the keys live (EKS hosts them)
  and who adds the token (the webhook or EKS Pod Identity), not the roles.
- The bucket is public on purpose and needs the account's S3 Block Public Access to allow public
  bucket policies ([setup](../aws-setup.md)). It holds two small files.
- A new server means new signing keys. Terraform publishes them when it creates the server; tokens
  of the old server stop working, which is right, since that server is gone.
- `terraform apply` in `infra/cluster` now runs a bash script at the end, which needs bash, the AWS
  CLI and Python 3 where Terraform runs: the GitHub workflow has them; on Windows use Git Bash.
- Not yet run on AWS: the k3s issuer override, STS accepting the bucket as issuer, and the three
  roles answering. The chart part (token, audience, subject, which credentials boto3 picks) is
  checked on kind in CI.
