# Deploying to AWS

Everything is in `infra/` (Terraform) and `.github/workflows/deploy.yml`. **It has been validated (`terraform validate`, actionlint, shellcheck) but never applied:** no numbers below come from a real deployment.

## One-time setup

```bash
cd infra
cp backend.hcl.example backend.hcl            # an S3 bucket you own for state
cp terraform.tfvars.example terraform.tfvars  # your alert email
terraform init -backend-config=backend.hcl
terraform apply
```

Then:

1. **OpenAI key:** put it in the `rushline/app` secret under the `OPENAI_API_KEY` key. Terraform never sees it.
2. **Repository variables:** set these in GitHub under Settings → Variables:

| Variable | Value |
|---|---|
| `AWS_REGION` | Your region |
| `AWS_DEPLOY_ROLE_ARN` | `terraform output deploy_role_arn` |
| `ECS_CLUSTER` | `terraform output ecs_cluster` |
| `ECS_SUBNETS` | From `terraform output migrate_network`, comma separated |
| `ECS_SECURITY_GROUP` | From `terraform output migrate_network` |

3. **Deploy:** run the **Deploy** workflow. It builds the image, runs migrations (including `rushline.ops agent-login`), and rolls the services.
4. **Load demo data:** run a one-off `migrate` task with the command `python -m rushline.seed`. The seed refuses non-local hosts, so for a demo database, run it from a machine with a tunnel instead.

## Tear down when idle

```bash
terraform destroy
```

RDS skips the final snapshot and ECR force-deletes images, so a destroy leaves nothing billing.

## Rough cost (estimate, not measured)

This uses AWS list prices as I last knew them, in us-east-1. Check the AWS pricing pages before relying on it; ap-south-1 is close but not identical.

| Part | Size | ~USD per hour |
|---|---|---|
| Fargate | 1.5 vCPU, 3 GB across 4 services | 0.074 |
| ALB | 1, low traffic | 0.023 |
| RDS Postgres | db.t4g.micro | 0.016 |
| ElastiCache Redis | cache.t4g.micro | 0.017 |
| Public IPv4 | about 5 addresses | 0.025 |
| **Total** | | **about 0.16** |

That's about $115 a month if left running, roughly 4 times the $30 budget. So the design's rule applies: apply for a demo or a load test, and destroy afterwards. About 190 hours a month stays under budget, and the budget alarm emails at 80% of $30.
