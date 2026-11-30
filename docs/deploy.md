# Deploying to AWS

Everything is in `infra/` (Terraform) and `.github/workflows/deploy.yml`. **First applied on 2026-11-30**, by hand from a laptop (not yet through the GitHub workflow). What happened and what was measured is in [First deploy](#first-deploy-2026-11-30) below.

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

## First deploy (2026-11-30)

Region ap-south-1 (Mumbai), 72 resources, no NAT gateway.

**Order that works on an empty account:**
1. Create a private, versioned S3 bucket for state, then `terraform init -backend-config=backend.hcl`.
2. `terraform apply -target=aws_ecr_repository.app -target=aws_secretsmanager_secret_version.app`: just the registry and the secret.
3. Put the OpenAI key into the `rushline/app` secret, and build and push the image (`latest` plus the commit sha). The services can't start without both.
4. `terraform apply` with `enable_dev_login = true` in `terraform.tfvars` for a demo (anyone with the URL can sign in as a seeded user; payments are the mock).
5. Run the `migrate` task (Alembic, then `rushline.ops agent-login`), then the same task with the command `python -m rushline.seed` and `RUSHLINE_SEED_ALLOW_HOST` set to the RDS host. Then force a new deployment of the 4 services.

**Measured:**

| What | Result |
|---|---|
| Remaining apply (16 resources, after RDS, Redis and the ALB existed) | 166 s |
| Migrations as a one-off Fargate task | 49 s, all 7 ran |
| Seed as a one-off task | 48 s (65 s with OpenAI embeddings for 14 policy sections) |
| 4 services stable after a forced redeploy | 293 s |
| API latency at the load balancer (`TargetResponseTime`), first hour, 161 requests of light traffic | **p50 2 ms, p90 6 ms, p99 58 ms** |
| A chat turn from the laptop: "hi", "what shows are on?", "can I bring a backpack?" | 5.5 s, 6.4 s, 7.9 s, mostly model time |
| Policy answer cost | $0.001 (price table, not the bill) |

Not measured yet: the real bill (AWS Cost Explorer lags by about a day) and a load test on AWS. Requests from the laptop took 0.6 to 6.7 s for `GET /shows`, which is the network to Mumbai, not the app: the ALB saw the same requests in single-digit milliseconds.

**What the first real deploy found:**

| Problem | How it showed | Fix |
|---|---|---|
| The API's security group only allowed the load balancer, but the agent calls the API inside the VPC | Found by reading the plan before applying: every agent tool call would have timed out | `api_from_agent` ingress rule. Verified live: the agent lists shows through the API |
| The API had no OpenAI key, but it embeds policy search queries | Same review: queries and policies would use different embeddings | The key goes to the API, agent and migrate task |
| Dev login was off, with no other way to sign in | Same review | `enable_dev_login` variable, off by default |
| The seed refused any remote database | Same review | Needs the exact host in `RUSHLINE_SEED_ALLOW_HOST` |
| The image seeded **0 policy sections** without an error | Only by running it: the seed found `data/policies` relative to its own file, which is in `site-packages` in the image | `RUSHLINE_POLICY_DIR` in the Dockerfile; ingest raises when it finds no files |
| An interrupted `terraform apply` left RDS marked tainted | The next plan wanted to destroy and recreate it (another 10 to 15 minutes) | RDS had finished creating on AWS's side, so `terraform untaint aws_db_instance.main` |
| Image pushes failed with DNS errors inside Docker Desktop | A short network drop | Retried |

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
