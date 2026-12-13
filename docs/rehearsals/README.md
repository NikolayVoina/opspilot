# Rehearsals

A rehearsal is a failure we cause on purpose, at a time we choose, to learn whether the recovery
really works. A recovery plan that was never tried is a guess.

Each page says what is broken on purpose, the steps, what must be true at the end, and what the
last run showed. Fill in the "Last run" table after every run, also when it fails.

| Rehearsal | Question it answers | Checked without AWS | Checked on AWS |
| --- | --- | --- | --- |
| [Load](load-test.md) | Is the API still quick when many people ask at once? | every Monday and on API changes in CI, model replaced by a fixed answer | not yet |
| [Restore from the archive](restore-from-archive.md) | Does a new server get its incident history back? | on every pull request, against an imitation of DynamoDB | not yet |
| [Spot interruption](spot-interruption.md) | What is lost when AWS takes the server back? | Terraform is only validated | not yet |
| [Provider outage](provider-outage.md) | Does OpsPilot keep answering when the Anthropic API fails? | the fallback order, with LiteLLM loaded offline | not yet |

Until the tables on those pages have a date, the answer to "does the restore work?" is: the code
path is tested, the real thing is not.
