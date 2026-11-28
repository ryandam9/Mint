# Mint infrastructure

Fargate task on a daily EventBridge Scheduler, S3 for data, SES for the report,
SNS for alerts, plus a small Lambda that alerts if a session day ended with no
accepted email. Everything is `ap-southeast-2` and named `mint-*`. Account
IDs, domains and addresses live only in the gitignored `terraform.tfvars`.

## Runbook

1. **Bootstrap the state bucket** (local state, once):
   ```
   cd infra/bootstrap
   terraform init && terraform apply -var state_bucket=<unique-name>
   ```
   Copy the `backend_hcl` output to `infra/backend.hcl` (see `backend.hcl.example`).
2. **Create the SSM parameter by hand, before `terraform apply`** (never in Terraform state; the
   `alias/aws/ssm` KMS lookup in the plan fails until the first SSM parameter exists):
   ```
   aws ssm put-parameter --region ap-southeast-2 --name /mint/github_token \
     --type SecureString --value '<fine-grained token, read-only on the repo>'
   ```
   `/mint/anthropic_api_key` is added in a later plan; do not reference it before it exists.
3. **Configure and apply**:
   ```
   cd infra
   cp terraform.tfvars.example terraform.tfvars   # fill in
   terraform init -backend-config=backend.hcl
   terraform apply
   ```
   The first apply needs an `image_tag`; the task definition only references the
   tag, so the apply succeeds before the image exists. Deploy the image (step 5)
   before the first run.
4. **Confirm emails**: click the SNS subscription link sent to `alert_email`, and
   the SES verification link sent to `report_email` (the account is in the SES
   sandbox, so the recipient must be verified). DKIM verifies by itself once
   the Route 53 records propagate.
5. **Deploy the image**: `scripts/deploy.sh` (refuses a dirty tree unless
   `--allow-dirty`). Put the printed tag in `terraform.tfvars` as `image_tag`
   and `terraform apply` again.
6. **One-off run**: `terraform output -raw run_task_command` prints an
   `aws ecs run-task` command; edit the `command` override to `["probe","--date","YYYY-MM-DD"]`
   or `["backfill", ...]` as needed. Logs are in `/ecs/mint`.
7. **Missed-report drill**: invoke the check Lambda with a past session date that
   has no `runs/<date>/email.json`:
   `aws lambda invoke --function-name mint-check-delivery --payload '{"date":"YYYY-MM-DD"}' --cli-binary-format raw-in-base64-out /dev/stdout`
   and confirm the alert email arrives.
8. **Enable the schedule**: set `schedule_enabled = true` and apply. The daily
   run is 19:00 IST every day (the app skips non-sessions); the delivery check
   is 22:30 IST.

## Entering holdings (`holdings.csv`)

Enter buy price and quantity exactly as on your contract note (before any later
split/bonus) — Mint adjusts automatically for actions inside its price history.
For a split/bonus that happened before the history start date shown in the
report ("Price history from …" at the bottom of the full report), enter
post-action values. Lines starting with `#` are comments and are ignored. Rows
Mint cannot use (e.g. a mistyped symbol) are listed at the top of the report
and counted in the subject ("N input issues"); that lot is *not* checked until
the row is fixed.

## Recovery

- **Exit code 2 — bhavcopy not published by `poll_until_ist`** (alert: ECS task
  stopped, exit code 2). NSE was late. Nothing was written; rerun once it is up:
  `run-task` with command `["run","--date","YYYY-MM-DD","--write"]` (`--write` is
  required for a date other than today IST, otherwise the run is a read-only
  diagnostic).
- **"another run holds the lock" / a killed run** (the task was stopped or hit the
  hard deadline, so `runs/<date>/lock.json` stayed behind). Check no run is in
  progress (`aws ecs list-tasks --cluster mint`), then rerun with
  `["run","--date","YYYY-MM-DD","--write","--force-unlock"]`. A log line
  `could not release the lock` (ERROR) also means the next rerun of that date
  needs `--force-unlock`.
- **What each alert email means**
  - *ECS task stopped with a non-zero exit code*: 1 = the run failed (see
    `/ecs/mint`; `current.json` was left unchanged, no report published),
    2 = bhavcopy late (above). Fix, then rerun with `--write`.
  - *TaskFailedToStart*: the image or network did not come up (bad `image_tag`,
    ECR pull, subnet); nothing ran. Fix and rerun.
  - *Scheduler DLQ not empty*: EventBridge Scheduler could not launch the task
    (IAM/role or quota); nothing ran. Inspect the DLQ message, fix, rerun.
  - *No accepted report email on a session day* (check Lambda, 22:30 IST): the
    run did not finish, or SES did not accept the email. Look at `/ecs/mint`;
    if the run published but email failed, rerun with `--write` (it resends
    unless SES already accepted, `--resend` forces).
- **Restore a snapshot from S3 versions.** The run keeps the 10 newest snapshot
  dates (plus the current and previous ones) and deletes older ones itself;
  deletes and overwrites stay recoverable as noncurrent versions for 30 days.
  A run failing with `snapshot missing: snapshots/<date>/<run>/` means the
  snapshot `current.json` names is gone:
  ```
  aws s3api list-object-versions --bucket <data_bucket> --prefix snapshots/<date>/<run>/
  # for each key, copy the newest non-delete-marker version back:
  aws s3api copy-object --bucket <data_bucket> --key <key> \
    --copy-source '<data_bucket>/<key>?versionId=<id>'
  ```
  To roll back to an older snapshot instead, restore it the same way and point
  `current.json` at it (`{"date", "prefix", "previous_date", "previous_prefix"}`).
  If nothing can be restored, rerun `mint backfill` (holding stop history is then
  rebuilt from scratch).

## Alerts

- ECS task stopped with a non-zero exit code, or `TaskFailedToStart` (two EventBridge rules to SNS).
- Scheduler dead-letter queue non-empty (CloudWatch alarm to SNS).
- No accepted report email on a session day (check Lambda to SNS).
- The check Lambda has no alarm of its own (cost); if it fails, see `/aws/lambda/mint-check-delivery`.

## Approximate monthly cost

| Item | Estimate |
| --- | --- |
| Fargate 0.5 vCPU / 2 GB, ~10 min per day | ~$0.50 |
| CloudWatch alarm (1) | $0.10 |
| CloudWatch Logs (30-day retention, small) | ~$0.10 |
| S3 (versioned, small objects; snapshots pruned by the run, old versions expire in 30 days) | < $0.10 |
| ECR (10 images) | ~$0.10 to $0.50 |
| Scheduler, Lambda, SNS, SQS, SES | ~$0 (free tier or cents) |
| VPC (no NAT, S3 gateway endpoint) | $0 |
| **Total** | **< $2** |
