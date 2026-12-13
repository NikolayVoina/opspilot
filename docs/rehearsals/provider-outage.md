# Rehearsal: the Anthropic API stops answering

**Question:** when the Anthropic API fails, does OpsPilot keep answering, and who answers?

## What should happen

- LiteLLM tries `fast` (Anthropic) with its retries, then `fast-bedrock` (the same Claude Haiku 5.5
  on Amazon Bedrock, EU profile), and only then `fast-backup`.
- The answer has the same quality, because it is the same model.
- In Langfuse the generation shows the Bedrock model, `eu.anthropic.claude-haiku-5-5`.
- After a failure LiteLLM rests the failing provider for a few seconds (cooldown), so the next
  requests go straight to Bedrock instead of waiting for Anthropic again.

## How the failure is caused

The cheapest honest way: give LiteLLM a wrong Anthropic key. Anthropic then answers 401 to every
call, exactly as during an outage that rejects us. Each run costs a few cents of Bedrock tokens.

### On a laptop (PowerShell)

```powershell
# sign in to AWS, as in "Run it on AWS" in the README; opens the browser
aws sso login --profile opspilot
# use that sign-in for every aws command in this terminal
$env:AWS_PROFILE = "opspilot"
# print short-lived credentials of that sign-in as PowerShell commands and run them, so that
# docker compose passes them to LiteLLM (they expire by themselves, nothing is stored in a file)
aws configure export-credentials --format powershell | Invoke-Expression
# the "outage": a key Anthropic will reject
$env:ANTHROPIC_API_KEY = "sk-ant-broken-on-purpose"
# start the gateway again with these settings
docker compose up -d --force-recreate litellm
# ask for `fast`; the `model` field of the reply says who answered
curl.exe -s http://localhost:4000/v1/chat/completions `
  -H "Authorization: Bearer $env:LITELLM_MASTER_KEY" -H "Content-Type: application/json" `
  -d '{\"model\": \"fast\", \"messages\": [{\"role\": \"user\", \"content\": \"Say hi\"}]}'
```

Afterwards: `Remove-Item Env:ANTHROPIC_API_KEY` and `docker compose up -d --force-recreate litellm`
bring the real key back.

### On the server

The same idea, through Secrets Manager: change `ANTHROPIC_API_KEY` in `opspilot/app`, wait for
External Secrets to copy it (1 hour, or annotate the ExternalSecret to force it), restart LiteLLM.
Then put the right key back the same way.

## Before the first run

Bedrock enables a third-party model on the first call in an account, and that call needs AWS
Marketplace rights that the server role does not have on purpose ([ADR-0016](../adr/0016-bedrock-as-the-second-provider.md)).
Make the first call once as the account owner, either in the Bedrock console playground
(Frankfurt, Claude Haiku 5.5) or from the laptop:

```powershell
# one small call to Claude Haiku 5.5 through the EU profile, as yourself
aws bedrock-runtime converse --region eu-central-1 --model-id eu.anthropic.claude-haiku-5-5 `
  --messages '[{\"role\":\"user\",\"content\":[{\"text\":\"hi\"}]}]'
```

## What is not checked

The fallback order is checked offline: LiteLLM loaded with this config tries `fast`, then
`fast-bedrock`, then `fast-backup`, and the Bedrock call reaches `bedrock-runtime.eu-central-1`.
A real answer from Bedrock has not been seen yet.

## Last run

| Date | Where | Result |
| --- | --- | --- |
| not yet run | | |
