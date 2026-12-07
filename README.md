# Awaab Line

A phone line for social-housing tenants in England. It triages a repair against Awaab's Law, starts
the legal repair clock during the call, texts the tenant a reference and the deadline date, and
escalates emergencies to a human. Twilio Voice AI Hackathon entry (Track 1).

Status: week 1. The shared voice core (`relay_core/`) and Terraform modules are in place; the
Awaab Line agent itself is next.

- PRD: https://claude.ai/artifact/57ajNagLc8P766tiWQn8rV
- Spec, architecture and plan: https://claude.ai/artifact/JUVptvGjwuktRZUV8qh6wJ

## Layout

| Path | What |
| --- | --- |
| `relay_core/` | Model-agnostic Conversation Relay server core, shared with Pretexter by vendoring (see its README) |
| `infra/modules/fargate-wss-service` | CloudFront (default domain) + WAF, VPC origin to an internal ALB, ECS Fargate, ECR, logs, alarms |
| `infra/modules/network` | VPC, 2 AZs, private subnets, one NAT gateway, S3 and DynamoDB gateway endpoints, flow logs |
| `infra/envs/demo` | The us-east-1 demo stack. Not applied without the owner's go-ahead |
| `scripts/export_vendored.sh` | Copies the core and modules at a tag into another repo |

## Develop

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest -q                  # offline; no Twilio or Anthropic calls
ruff check . && mypy relay_core --ignore-missing-imports
```

## Licence

Apache-2.0. All tenant data in this repo is synthetic.
