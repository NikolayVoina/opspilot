# ADR-0009: No stored cloud or model keys in CI: OIDC and workload identity federation

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

CI needs AWS (to push the image and run the deploy) and Claude (for the eval gate). The usual way
is a long-lived key stored as a GitHub secret. Such a key can be stolen by any compromised action,
as in the trivy-action attack of March 2026, and then works from anywhere until someone notices.

## Options

1. **Long-lived keys in GitHub secrets.** Works everywhere, leaks forever.
2. **Keys rotated on a schedule.** A smaller window, more machinery, still a stored secret.
3. **Short-lived credentials from an identity token.** GitHub signs a token that says which
   repository and workflow is running (OIDC). AWS and Anthropic each check it against a rule and
   answer with a credential that lives minutes to an hour. Nothing is stored.

## Decision

Option 3 for both.

- **AWS:** an IAM role trusts GitHub's OIDC provider for this repository only
  ([`infra/base`](../../infra/base)); the deploy assumes it.
- **Anthropic:** workload identity federation. LiteLLM trades the GitHub token for an access token
  of about 10 minutes ([`.github/wif-compose.yml`](../../.github/wif-compose.yml)), and
  [`scripts/oidc-refresh.sh`](../../scripts/oidc-refresh.sh) keeps a fresh GitHub token on disk.
- **On the server** secrets stay in AWS Secrets Manager and reach pods through External Secrets.

## Consequences

- There is no AWS or Anthropic key in GitHub to steal.
- Pull requests from forks get no identity token, so the eval gate cannot run for them and is red
  on purpose.
- The trust rules (which repository, which branch or event) are now the thing to review carefully.
- The server still reads `ANTHROPIC_API_KEY` from Secrets Manager; only CI is keyless to Claude.
- The token dance is harder to debug than a key. The `wif-check` workflow exists to prove each step.
