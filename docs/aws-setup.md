# First-time setup on AWS

Do this once per AWS account. After it, a working session is three commands: see
[Run it on AWS](../README.md#run-it-on-aws). The commands are for PowerShell.

## What gets created

| Part | Folder | Lives |
| --- | --- | --- |
| Image registry, secrets, spending alerts, access for GitHub, the incident archive | `infra/base` | always |
| Network and one server with Kubernetes (k3s) | `infra/cluster` | only while you work |
| OpsPilot itself | `deploy/helm/opspilot` | on the server |

Nobody can connect to the server from outside: it has no open ports. Access goes through AWS
Systems Manager (SSM) Session Manager, which needs your AWS sign-in and no SSH key.

## What it costs (Frankfurt, estimate)

The server price is from the AWS price list of 2026-12-11; the rest is approximate.

| What | Price |
| --- | --- |
| Server `m7i-flex.large`, 8 GB | 0.115 USD an hour |
| Public address | 0.005 USD an hour |
| Disk, 40 GB | about 0.005 USD an hour |
| Secrets and image storage | about 1 USD a month |

About 0.13 USD for an hour of work, or 3 USD for a day if it is never switched off.
`terraform destroy` in `infra/cluster` stops the hourly cost. AWS gives a new account 100 USD.

## Steps

1. Create an AWS account on the Free plan and turn on MFA (a second sign-in step).
2. Install the AWS CLI, Terraform and the Session Manager plugin, then sign in with `aws login`.
3. Create the bucket for the Terraform state: the file where Terraform remembers what it created.
   The name must be unique in all of AWS, so it ends with your account number.

   ```powershell
   # ask AWS for your account number and build the bucket name from it
   $bucket = "opspilot-tfstate-$(aws sts get-caller-identity --query Account --output text)"
   # create the bucket in Frankfurt
   aws s3api create-bucket --bucket $bucket --region eu-central-1 --create-bucket-configuration LocationConstraint=eu-central-1
   # keep old versions of the state, so a broken one can be rolled back
   aws s3api put-bucket-versioning --bucket $bucket --versioning-configuration Status=Enabled
   ```

4. The permanent part. Terraform asks for the email address that gets the spending alerts.

   ```powershell
   terraform -chdir=infra/base init -backend-config="bucket=$bucket"   # download providers, connect the state
   terraform -chdir=infra/base apply                                   # show the plan, create after "yes"
   ```

5. In the AWS console, Secrets Manager, `opspilot/app`: enter a JSON with the keys
   `ANTHROPIC_API_KEY`, `LITELLM_MASTER_KEY`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`.
   Do not add `LITELLM_SALT_KEY`: Terraform makes it itself in the secret `opspilot/litellm-salt`.
6. On GitHub, create the Actions variables `AWS_ROLE_ARN` (the value of `github_role_arn` from
   step 4) and `AWS_BUILD_ROLE_ARN` (the value of `github_build_role_arn`). The first role installs
   a finished version on the server; the second only uploads images. Running Terraform from GitHub
   needs three more variables and one secret: see the table in the README, section
   "Changing AWS: Terraform from GitHub".
7. Turn on Claude on Bedrock, once per account. Bedrock enables a model from another company at
   its first call, and that call needs the right to subscribe in AWS Marketplace. Your own sign-in
   has it; LiteLLM's role does not, on purpose. So make that first call yourself:

   ```powershell
   # one small question to Claude Haiku 5.5 through the EU inference profile, as you
   aws bedrock-runtime converse --region eu-central-1 --model-id eu.anthropic.claude-haiku-5-5 `
     --messages '[{\"role\":\"user\",\"content\":[{\"text\":\"hi\"}]}]'
   ```

   An answer means it works. `AccessDeniedException` in the first minutes can mean the subscription
   is still being set up: try again after 2 to 15 minutes. Without this step OpsPilot works as
   before; only the fallback to Bedrock fails, and LiteLLM goes on to `fast-backup`.
8. Let one bucket be public. Each pod that calls AWS gets its own role by showing AWS STS a token
   that the cluster signed, and STS checks the signature against the cluster's public keys, which
   Terraform puts into a public S3 bucket ([a role per pod](../README.md#a-role-per-pod)). If the
   account blocks public bucket policies for all buckets, that bucket cannot be created. Check:

   ```powershell
   # the account-wide S3 Block Public Access settings
   aws s3control get-public-access-block --account-id (aws sts get-caller-identity --query Account --output text)
   ```

   `NoSuchPublicAccessBlockConfiguration` means nothing is blocked account-wide: go on. If
   `BlockPublicPolicy` or `RestrictPublicBuckets` is `true`, allow public bucket policies and keep
   public ACLs blocked (each bucket still blocks everything unless its own settings say otherwise):

   ```powershell
   # allow a bucket policy to make chosen files public; ACLs stay blocked everywhere
   aws s3control put-public-access-block --account-id (aws sts get-caller-identity --query Account --output text) `
     --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=false,RestrictPublicBuckets=false
   ```

9. The server. `apply` ends with a bash script that copies the server's public keys to that
   bucket, so on Windows run these two lines in Git Bash (the AWS CLI and Python 3 must work there,
   and `$bucket` is set as in step 3), or press Run in the `terraform` workflow on GitHub instead.

   ```powershell
   terraform -chdir=infra/cluster init -backend-config="bucket=$bucket"
   terraform -chdir=infra/cluster apply
   ```

10. About 5 minutes later, on GitHub: Actions, `deploy`, Run workflow. Leave `version` empty.
11. Open a tunnel. After this OpsPilot answers at `http://localhost:8800`.

   ```powershell
   $id = terraform -chdir=infra/cluster output -raw instance_id      # the server's id
   # forward port 8800 of this computer to port 30800 of the server
   aws ssm start-session --target $id --document-name AWS-StartPortForwardingSession --parameters "portNumber=30800,localPortNumber=8800"
   ```

12. When you finish:

    ```powershell
    terraform -chdir=infra/cluster destroy                            # remove the server, stop the bill
    ```

    Finished reports stay in the DynamoDB table `opspilot-incidents`, which is not removed with
    the server. How they come back to a new server: [Storage](../README.md#storage-hot-and-cold).
