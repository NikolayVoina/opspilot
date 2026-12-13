# Rehearsal: AWS takes the spot server back

**Question:** what is lost, and how long are we down, when a spot server is interrupted?

A **spot server** is spare AWS capacity at a discount of up to 90%. The price of the discount: AWS
may take the server back at any moment with 2 minutes of warning. OpsPilot can run on one
(`terraform apply -var spot=true`).

## What should happen

- Every finished report is already in DynamoDB, because it is copied right after it is saved.
- An investigation that is running at that moment is lost. The caller has to ask again.
- OpsPilot is down until somebody creates a new server. Nothing does this automatically.
- After the [restore](restore-from-archive.md) the new server shows the old incidents.

## How the interruption is caused

By AWS Fault Injection Service (FIS), the AWS tool for breaking things on purpose. It sends the
same warning as a real interruption and stops the server 2 minutes later. The experiment template
is in [`infra/cluster/main.tf`](../../infra/cluster/main.tf) and exists only when `spot=true`.
Starting it costs about 0.10 USD per minute of action, so about 0.20 USD a run.

## What is not checked

Everything on this page. The Terraform is validated in CI, but the template was never created and
the experiment was never started, so even its IAM permissions are unproven. Also known and open:

- **Nothing reacts to the warning.** In production the
  [AWS Node Termination Handler](https://github.com/aws/aws-node-termination-handler) would see it
  and empty the node in an orderly way. With one server there is nowhere to move the pods to.
- **A report can be lost** if the server stops between saving it and copying it. The window is
  short, but this rehearsal is how its real size would be learned.

## Steps on AWS

PowerShell, signed in as in the [restore rehearsal](restore-from-archive.md):

```powershell
terraform -chdir=infra/cluster apply -var spot=true   # a spot server, plus the experiment template
```

Run the deploy workflow, open the tunnel, create three incidents and write down their ids. Then:

```powershell
$template = terraform -chdir=infra/cluster output -raw spot_interruption_template   # the template's id
aws fis start-experiment --experiment-template-id $template                          # send the warning
Get-Date                                                                             # note the time
```

1. Within the 2 minutes, start one more investigation (`POST /v1/incident`). Note whether it finishes.
2. After about 2 minutes the tunnel breaks: the server is gone. Note the time.
3. `terraform -chdir=infra/cluster apply -var spot=true` creates a new one; then the deploy
   workflow, the tunnel, and the restore. Note the time when `GET /readyz` answers 200 again.
4. Compare `GET /v1/incidents` with the ids you wrote down.
5. `terraform -chdir=infra/cluster destroy` to stop the bill.

**Passed when:** every incident that had finished before the warning is back. Write down the
downtime (step 2 to step 3) and what happened to the investigation of step 1.

## Last run

| Date | Who | Finished incidents kept | Running investigation | Downtime | Result |
| --- | --- | --- | --- | --- | --- |
| not yet run | | | | | |
