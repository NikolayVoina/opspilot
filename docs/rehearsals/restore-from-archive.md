# Rehearsal: restore from the archive

**Question:** the server is gone and a new one is created. Does it get its incident history back?

## What should happen

```mermaid
sequenceDiagram
    participant Old as Old server (PostgreSQL)
    participant DDB as DynamoDB (archive)
    participant New as New server (PostgreSQL)
    Old->>DDB: every finished report, at once
    Note over Old: destroyed
    Note over New: created, empty
    New->>DDB: python -m app.restore
    DDB-->>New: the newest reports
    Note over New: GET /v1/incidents shows the history again
```

Without the restore a single old report is still found (`GET /v1/incident/{id}` falls back to the
archive), but the list of recent incidents is empty.

## What is already checked, without AWS

[`tests/test_restore.py`](../../tests/test_restore.py) runs on every pull request. It saves
incidents, copies them to an imitation of DynamoDB ([moto](https://docs.getmoto.org), with the same
keys and index as the real table), empties the database, restores, and compares the list before
and after. It also checks that a second restore changes nothing and that nothing is copied to the
archive twice. It runs against both SQLite and PostgreSQL.

## What is not checked

Nobody has run this against real AWS. Unknown until then: whether the server's IAM role may read
everything the restore reads, how long it takes over the real network, and whether the real index
behaves like the imitation.

## Steps on AWS

It needs the server, so it costs about 0.13 USD an hour while it runs. PowerShell:

```powershell
aws sso login --profile opspilot                  # sign in to AWS
$env:AWS_PROFILE = "opspilot"                     # use that sign-in for the commands below
terraform -chdir=infra/cluster apply              # create the server; then run the deploy workflow on GitHub
$id = terraform -chdir=infra/cluster output -raw instance_id      # remember the server's id
aws ssm start-session --target $id --document-name AWS-StartPortForwardingSession --parameters "portNumber=30800,localPortNumber=8800"
```

The last command opens a tunnel: OpsPilot answers at `http://localhost:8800`. In a second window:

1. Create three incidents and write down their ids:
   `curl.exe -X POST localhost:8800/v1/incident -H "content-type: application/json" -d '{\"description\":\"payments-api is down\"}'`
2. Check that they reached the archive: `curl.exe localhost:8800/v1/incidents/archive` lists all three.
3. Destroy and create the server: `terraform -chdir=infra/cluster destroy`, then `apply`, then the
   deploy workflow. Open the tunnel again with the new id.
4. `curl.exe localhost:8800/v1/incidents` is empty: the new database knows nothing.
5. Open a shell on the server and restore:

   ```powershell
   aws ssm start-session --target $id             # a shell on the server, no SSH key needed
   ```
   ```bash
   # inside that shell: run the restore in the api pod, and time it
   time sudo k3s kubectl exec --namespace opspilot deploy/api -- python -m app.restore
   ```
6. `curl.exe localhost:8800/v1/incidents` lists the three incidents again, with the same ids and times.
7. `terraform -chdir=infra/cluster destroy` to stop the bill.

**Passed when:** step 6 shows every incident of step 1, the restore printed `restored 3`, and a
second run prints `restored 0, already here 3`.

## Last run

| Date | Who | Incidents | Time of the restore | Result |
| --- | --- | --- | --- | --- |
| not yet run | | | | |
