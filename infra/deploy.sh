#!/usr/bin/env bash
# Deploy one image to ECS: migrate first, then roll every service onto it.
# Run by .github/workflows/deploy.yml; needs IMAGE, CLUSTER, SUBNETS, SECURITY_GROUP.
#
# Migrations run before the new code, while the old code still serves traffic, so each
# migration must work with both (add columns first, drop them in a later release).
set -euo pipefail
: "${IMAGE:?}" "${CLUSTER:?}" "${SUBNETS:?}" "${SECURITY_GROUP:?}"
PROJECT=${PROJECT:-rushline}
SERVICES=(api worker agent mockpay)

new_revision() {  # family -> ARN of a new task definition revision running $IMAGE
  aws ecs describe-task-definition --task-definition "$1" --query taskDefinition \
    | jq --arg image "$IMAGE" '.containerDefinitions[0].image = $image
        | del(.taskDefinitionArn, .revision, .status, .requiresAttributes,
              .compatibilities, .registeredAt, .registeredBy)' > /tmp/taskdef.json
  aws ecs register-task-definition --cli-input-json file:///tmp/taskdef.json \
    --query taskDefinition.taskDefinitionArn --output text
}

echo "1/2 migrations"
task=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE \
  --task-definition "$(new_revision "$PROJECT-migrate")" \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SECURITY_GROUP],assignPublicIp=ENABLED}" \
  --query 'tasks[0].taskArn' --output text)
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$task"
code=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task" \
  --query 'tasks[0].containers[0].exitCode' --output text)
if [ "$code" != "0" ]; then
  echo "migrations failed (exit $code): nothing was rolled out" >&2
  exit 1
fi

echo "2/2 rolling ${SERVICES[*]}"
for service in "${SERVICES[@]}"; do
  aws ecs update-service --cluster "$CLUSTER" --service "$service" \
    --task-definition "$(new_revision "$PROJECT-$service")" > /dev/null
done
# The circuit breaker rolls a service back if its new tasks never get healthy.
aws ecs wait services-stable --cluster "$CLUSTER" --services "${SERVICES[@]}"
echo "deployed $IMAGE"
