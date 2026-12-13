# ADR-0016: Claude on Amazon Bedrock as the second provider, behind the same gateway

- **Status:** Accepted
- **Date:** 2026-12-13

## Context

Every agent call goes to the Anthropic API. The existing fallback (`fast-backup`, an older Haiku)
comes from the same provider, so an Anthropic outage, an expired key or a rate limit on our account
stops OpsPilot completely. Our own model on vLLM could be the second source, but it needs a GPU,
and AWS has not granted the GPU quota yet. The server already runs in AWS with an IAM role.

## Options

1. **Our own model (`selfhosted`) as the fallback.** No other company involved. But it needs a GPU
   that we do not have, and a small open model answers worse than Haiku, so the eval gate would
   see a different product during an outage.
2. **A second Anthropic key or a second account.** Helps with a rate limit or a leaked key, not
   with an outage of the API itself.
3. **The same Claude model through Amazon Bedrock.** Different infrastructure, run by AWS, billed to
   the AWS account. Same model, so the same prompts and the same quality. The server's IAM role
   signs the calls, so no new secret. Price: 10% more than the Anthropic API for the EU profile.
4. **Another vendor's model (Vertex AI, Azure OpenAI).** A second cloud account, a new kind of
   credential, and a different model family for the prompts.

## Decision

Option 3. LiteLLM gets a third alias, `fast-bedrock`, with Claude Haiku 5.5 through the **EU
cross-Region inference profile** (`eu.anthropic.claude-haiku-5-5`): Bedrock picks an EU Region with
free capacity, and requests never leave the EU. The fallback order for `fast` is
`fast-bedrock`, then `fast-backup`. The application does not change: it still asks for `fast`.

Access is keyless and as narrow as IAM allows ([`infra/cluster`](../../infra/cluster/main.tf)):
the server role may call `bedrock:InvokeModel` and `InvokeModelWithResponseStream` on that one
inference profile, and on the Haiku 5.5 model in EU Regions only when the call came through that
profile (condition `bedrock:InferenceProfileArn`). A test checks that the profile in
`litellm/config.yaml` is the one the role allows.

The role gets no `aws-marketplace:Subscribe`. Bedrock enables a third-party model on its first call
in an account, and that call needs Marketplace rights. The account owner makes that first call
once, by hand; the server never needs the right to buy anything.

## Consequences

- An outage of the Anthropic API no longer stops the agents. LiteLLM counts the failures, rests the
  failing provider for a while (cooldown), and Langfuse shows which provider answered each call.
- The LiteLLM pod may now reach the instance metadata address, so it holds the server's AWS role.
  On one k3s server all pods share that role; the role's other rights (DynamoDB, two secrets) are
  small. On EKS this would be EKS Pod Identity, with a role for the LiteLLM pod only.
- Bedrock has its own quotas per account and Region (tokens and requests per minute); a new account
  starts low. During a long Anthropic outage Bedrock may throttle, and then `fast-backup` is tried.
- The judge (`judge`, Sonnet) and the eval gate still use Anthropic only. A judge that changes
  provider in the middle of a run would make the scores harder to compare.
- Not yet proven against a real outage: see the
  [provider outage rehearsal](../rehearsals/provider-outage.md).
- Decide again if the GPU quota arrives: our own model could then become the first fallback for
  cost, with Bedrock behind it for quality.
