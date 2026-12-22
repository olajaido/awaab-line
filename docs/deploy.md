# Deploying Awaab Line to AWS (demo)

Status: code ready, nothing created. Every step that creates a resource or spends money is run
or approved by the account owner.

## What gets created

```
Twilio voice ──HTTPS/WSS──┐
Tenant phone (photo page) ─┼─> CloudFront (*.cloudfront.net, WAF) ──VPC origin──> internal ALB
Judges (/dashboard) ──────┘                                                         │ private subnets
                                                     ECS Fargate task (ARM64, 0.5 vCPU, 1 GB)
                                                       │ NAT ──> Anthropic API, Twilio API (SMS)
                                                       ├──> DynamoDB awaab-line-demo-cases (30-day TTL)
                                                       ├──> S3 awaab-line-demo-photos-<account> (30-day expiry)
                                                       ├──> SSM SecureString: API key, auth token, aliases
                                                       └──> CloudWatch logs + alarms ──> SNS email
```

- `infra/bootstrap`, run once by you: encrypted state bucket (KMS, versioned, TLS only, native
  S3 locking) and two GitHub OIDC roles. `awaab-line-gha-plan` is read-only;
  `awaab-line-gha-apply` can only be assumed from the `demo` GitHub environment.
  The account already has the GitHub OIDC provider (Pretexter), so the default is
  `create_github_oidc_provider = false`.
- `infra/envs/demo`, applied by CI after your approval: network (2 AZs, 1 NAT, flow logs), the
  service module, the cases table (PITR, deletion protection, `recent` GSI for the dashboard),
  the photo bucket (SSE, versioning, public access blocked, TLS-only policy) and the alarm topic.
- Secrets never enter Terraform or its state.

## Cost (us-east-1, estimate)

This is a **second, separate stack** next to Pretexter (agreed: one stack per repo), so it
roughly doubles the AWS bill.

| Item | Per month |
|---|---|
| NAT gateway (1) + data | ~$33 |
| ALB (internal) | ~$18 |
| Fargate ARM64 0.5 vCPU / 1 GB, always on | ~$15 |
| CloudFront + WAF + logs | ~$10–15 |
| DynamoDB on demand, S3, SSM, SNS | < $1 |
| **Total** | **~$75–80** |

If cost matters more than isolation, the cheapest change is to share Pretexter's VPC and NAT
(saves ~$33/month) at the price of coupling the two stacks. Not done here.

## One-time setup (you)

Terraform **exactly 1.14.2**, AWS CLI v2, admin access (`aws sso login --profile <p>`).

**1. Check the OIDC subject prefix.** The roles trust
`repo:olajaido@102736714/awaab-line@1487205791` (owner id and repo id; this repo uses GitHub's
immutable subjects). Confirm it before applying:

```bash
gh api repos/olajaido/awaab-line/actions/oidc/customization/sub   # sub_claim_prefix
```

If it differs, pass `-var github_oidc_sub_prefix=...` below.

**2. Bootstrap**

```bash
cd infra/bootstrap
terraform version                     # must say v1.14.2
terraform init -lockfile=readonly     # never -upgrade
terraform apply -var owner=<your-handle>
terraform output                      # note the four values
```

**3. Secrets into SSM** (nothing echoed, nothing in shell history):

```bash
# Works in bash and zsh (macOS default). Re-run with --overwrite to rotate.
for p in anthropic-api-key twilio-auth-token; do
  printf '%s: ' "$p"; read -rs V; echo
  if [ -z "$V" ]; then echo "empty value, skipped $p"; continue; fi
  printf %s "$V" | aws ssm put-parameter --region us-east-1 \
    --name "/awaab-line-demo/$p" --type SecureString --value file:///dev/stdin
  unset V
done
```

Optional, each switched on by a repo variable:

| Parameter (`/awaab-line-demo/…`) | Value | Turn on with |
|---|---|---|
| `twilio-account-sid` | `AC…` | `SMS_ENABLED=true` |
| `twilio-sms-from` | UK-capable sender or Messaging Service `MG…` | `SMS_ENABLED=true` |
| `demo-caller-aliases` | `+447…=T-1001` (your mobile → synthetic tenancy; comma-separated) | `DEMO_ALIASES_ENABLED=true` |
| `resend-api-key` (SecureString) | Resend API key (`re_…`) | `EMAIL_ENABLED=true` |
| `email-from` | `Awaab Line <onboarding@resend.dev>` until you verify a domain | `EMAIL_ENABLED=true` |
| `repairs-email` | Inbox for case emails. Without a verified domain Resend only delivers to your own Resend account email | `EMAIL_ENABLED=true` |
| `on-call-number` (SecureString) | Officer's mobile in E.164 (`+447…`) for warm transfer. Twilio Voice geo permissions must allow UK mobiles | `TRANSFER_ENABLED=true` |
| `twilio-voice-from` | The Twilio voice number follow-up calls come from, E.164 (needs `twilio-account-sid` too). Twilio Voice geo permissions must allow UK mobiles | `FOLLOWUP_ENABLED=true` |
| `staff-token` (SecureString) | Long random string; open `/staff?key=<token>` once to unlock the staff view | `STAFF_VIEW_ENABLED=true` |

Follow-up calls only ring numbers in `demo-caller-aliases`: synthetic tenancies use Ofcom drama
numbers, so their follow-ups show as "not scheduled" on the dashboard.

The aliases hold your real number, so they live only in SSM. Texts go to UK mobiles only;
for everyone else the dashboard shows the message instead.

**4. GitHub settings** (repo → Settings):

- Environments → **`demo`**: required reviewer you, deployment branches `main` only.
- Variables: `AWS_PLAN_ROLE_ARN`, `AWS_APPLY_ROLE_ARN`, `TF_STATE_BUCKET`, `TF_STATE_KMS_KEY_ARN`
  (bootstrap output), `OWNER`, and optionally `SMS_ENABLED`, `DEMO_ALIASES_ENABLED`.
- Secrets: `ALARM_EMAIL`.

Until `AWS_PLAN_ROLE_ARN` exists, every deploy job is skipped, so CI stays green.

## Deploying (CI)

1. A PR touching infra or app code runs **plan** with the read-only role; the plan is in the
   job summary.
2. A merge to `main` plans again, then **deploy** waits for your approval on `demo`. It creates
   the image repository on the first run, builds `linux/arm64` tagged with the git SHA
   (immutable tags), applies, waits for the service to be stable and smoke-tests `/healthz`.
3. The first apply takes about 15 minutes, mostly CloudFront.

## After the first deploy (you)

- Twilio Console → number → Voice → "A call comes in": Webhook
  `https://<id>.cloudfront.net/twiml`, HTTP POST.
- Confirm the SNS subscription email.
- Dashboard: `https://<id>.cloudfront.net/dashboard` (public, read-only, masked numbers).

## Texts show "sent" but don't arrive

"sent" means Twilio accepted the message. Delivery comes back later through the status callback
(`/sms/status`), and the dashboard then shows `delivered` or `undelivered (Twilio error NNNNN)`.
Common causes for UK mobiles:

- **Geo permissions:** Console → Messaging → Settings → Geo permissions → enable United Kingdom.
- **Sender:** a US long code or toll-free number in the Messaging Service is often filtered by UK
  networks (error 30007/30008). Add an alphanumeric sender ID (for example `Northmere`) to the
  Messaging Service; the UK accepts these without registration, one-way only.

## Supply chain pins (HCSEC-2026-64)

Same rules as Pretexter: Terraform `= 1.14.2`, `hashicorp/aws = 6.75.0`, `hashicorp/random =
3.9.1`, committed lock files, CI `init -lockfile=readonly`, all Actions pinned to commit SHAs.
No Dependabot/Renovate for Terraform and no `-upgrade` until HashiCorp confirms key rotation.
`terraform validate` warns that `hash_key`/`range_key` are deprecated in favour of `key_schema`;
that is cosmetic on 6.75.0 and is left until the provider can be upgraded.

## Security notes

- No public ALB: only CloudFront reaches it through a VPC origin; the ALB security group allows
  only the CloudFront origin-facing prefix list. The app checks the secret origin header and
  Twilio's request signature.
- Task role: `GetItem`/`PutItem`/`Query` on the cases table and its index, `PutObject` on
  `photos/*` in the photo bucket. Nothing else.
- Photo uploads go through the service, not presigned S3 URLs, so the bytes are sniffed
  (JPEG/PNG/WebP/GIF only) and the link is single use with a 15-minute expiry.
- Apply role: name-scoped to `awaab-line-demo*` for IAM roles, SSM, DynamoDB, S3, SNS, ECR and
  logs. EC2, ELB, ECS, CloudWatch, CloudFront and WAF cannot be name-scoped at create time
  (checkov skips CKV_AWS_111/356/109 record this). Tighten after the first deploy with IAM
  Access Analyzer policy generation from CloudTrail.
- Suggested penetration-test scope: WAF bypass on `/twiml`, `/relay` and `/p/*`; forged Twilio
  signatures; photo-token guessing and replay; oversized or polyglot uploads; prompt injection
  through speech or photo content (severity can only rise, and deadlines and texts are computed
  in code); dashboard data exposure.

## Teardown

Turn off deletion protection on the cases table (`deletion_protection_enabled = false`, apply),
empty the photo bucket, then `terraform destroy` in `infra/envs/demo`. The state bucket has
`prevent_destroy`; remove it last, by hand.

## Follow-up calls and the demo clock

With `FOLLOWUP_ENABLED=true`, every new case gets a follow-up time worked out in code: 10am on
working day 9 for a significant hazard (the day before the 10-working-day investigation
deadline), or 20 hours in for an emergency (4 hours before the make-safe deadline). The service
checks every 30 seconds for follow-ups that are due (a query on the sparse `followups` index, no
table scans), claims each with a conditional write, and asks Twilio to ring the tenant. The call
comes back into the same agent with a narrow tool set: find a slot, book it, record the outcome,
hang up. If nobody answers, code books the first free slot before the deadline and texts it.

For the video, open the staff view, pick a case and press **Demo: jump to the follow-up and ring
now**. That moves the demo clock to the case's follow-up time (inbound calls keep real time),
marks its visit as missed and rings your phone straight away. The clock snaps back after 30
minutes, or `POST /staff/demo/reset`.

The service runs one task, so if it is down when a follow-up is due, the call goes out when it
comes back. The `awaab-line-demo-followup-failures` alarm emails you if calls fail to start.
