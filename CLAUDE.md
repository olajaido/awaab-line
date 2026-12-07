# CLAUDE.md — Awaab Line

Durable context for any Claude session in this repo.

## Hard rules
- Ask the owner before creating any cloud resource (AWS, Twilio), buying numbers, or spending money.
- Never commit secrets. Runtime secrets live in SSM SecureString, created outside Terraform.
- Synthetic tenant data only.
- Severity can be raised by the model or a photo, never lowered. Deadlines and SMS wording are
  computed in Python, never generated.
- Conversation history is append-only. Steer the model with mid-conversation system notes.
- `relay_core/` and `infra/modules/` are vendored into Pretexter: keep them model-agnostic, bump
  `relay_core/VERSION` and tag (`vX.Y.Z`) on every change, and tell the Pretexter thread.

## Decisions
- Model `claude-opus-5-5`; effort low on live call turns, high for photo assessment, summaries
  and follow-up reasoning. Model and effort are per call in code.
- Twilio Conversation Relay (Agent Connect spike pending). AWS us-east-1. CloudFront default
  domain, WAF on CloudFront, VPC origin to an internal ALB. Apache-2.0. Separate repo per project.

## Conventions
Python 3.12, ruff (100), mypy, pytest offline. Terraform modules + envs, S3 remote state with
native locking, provider default_tags, plan in CI, apply behind a manual gate.
