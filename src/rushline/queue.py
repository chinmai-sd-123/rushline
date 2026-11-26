"""Job queue for agent runs: SQS in AWS, a Redis stream consumer group locally.

Both give the same guarantees: at-least-once delivery, and a job whose worker died is
handed to another worker after a visibility timeout. Workers must therefore be
idempotent: the agent's tool calls carry idempotency keys.
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import ResponseError

JOBS = "rushline:agent-jobs"
GROUP = "agents"


@dataclass(frozen=True)
class Job:
    id: str  # stream entry id (Redis) or receipt handle (SQS)
    type: str
    payload: dict


class Queue(Protocol):
    async def ensure_group(self) -> None: ...
    async def put(self, event_id: int, event_type: str, payload: dict) -> None: ...
    async def take(self, consumer: str, block_ms: int = 1000) -> Job | None: ...
    async def keep_alive(self, consumer: str, job: Job) -> None: ...
    async def ack(self, job: Job) -> None: ...


class JobQueue:
    def __init__(self, redis: Redis, visibility_seconds: int = 300):
        self.redis = redis
        self.visibility_ms = visibility_seconds * 1000

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(JOBS, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):  # already exists: fine
                raise

    async def put(self, event_id: int, event_type: str, payload: dict) -> None:
        await self.redis.xadd(
            JOBS, {"event_id": event_id, "type": event_type, "payload": json.dumps(payload)}
        )

    async def take(self, consumer: str, block_ms: int = 1000) -> Job | None:
        # First, any job another worker took but didn't finish in time.
        _, stolen, _ = await self.redis.xautoclaim(
            JOBS, GROUP, consumer, min_idle_time=self.visibility_ms, count=1
        )
        entries = stolen or [
            entry
            for _, items in await self.redis.xreadgroup(
                GROUP, consumer, {JOBS: ">"}, count=1, block=block_ms
            )
            or []
            for entry in items
        ]
        if not entries:
            return None
        entry_id, fields = entries[0]
        return Job(
            entry_id.decode() if isinstance(entry_id, bytes) else entry_id,
            fields[b"type"].decode(),
            json.loads(fields[b"payload"]),
        )

    async def keep_alive(self, consumer: str, job: Job) -> None:
        """Reset the job's idle time, like extending an SQS visibility timeout."""
        await self.redis.xclaim(JOBS, GROUP, consumer, min_idle_time=0, message_ids=[job.id])

    async def ack(self, job: Job) -> None:
        await self.redis.xack(JOBS, GROUP, job.id)


class SqsQueue:
    """SQS behind the same interface. boto3 is synchronous, so calls run in a thread.

    The queue's redrive policy moves a job to the DLQ after repeated failed receives.
    """

    def __init__(self, queue_url: str, visibility_seconds: int = 300, client=None):
        import boto3

        self.url = queue_url
        self.visibility = visibility_seconds
        self.sqs = client or boto3.client("sqs")

    async def ensure_group(self) -> None:
        pass  # the queue is created by Terraform

    async def put(self, event_id: int, event_type: str, payload: dict) -> None:
        body = json.dumps({"event_id": event_id, "type": event_type, "payload": payload})
        await asyncio.to_thread(self.sqs.send_message, QueueUrl=self.url, MessageBody=body)

    async def take(self, consumer: str, block_ms: int = 1000) -> Job | None:
        response = await asyncio.to_thread(
            self.sqs.receive_message,
            QueueUrl=self.url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=min(20, max(0, block_ms // 1000)),  # long polling
            VisibilityTimeout=self.visibility,
        )
        messages = response.get("Messages", [])
        if not messages:
            return None
        body = json.loads(messages[0]["Body"])
        return Job(messages[0]["ReceiptHandle"], body["type"], body["payload"])

    async def keep_alive(self, consumer: str, job: Job) -> None:
        await asyncio.to_thread(
            self.sqs.change_message_visibility,
            QueueUrl=self.url,
            ReceiptHandle=job.id,
            VisibilityTimeout=self.visibility,
        )

    async def ack(self, job: Job) -> None:
        await asyncio.to_thread(self.sqs.delete_message, QueueUrl=self.url, ReceiptHandle=job.id)


def make_queue(settings, redis: Redis) -> Queue:
    if settings.sqs_queue_url:
        return SqsQueue(settings.sqs_queue_url, settings.agent_job_visibility_seconds)
    return JobQueue(redis, settings.agent_job_visibility_seconds)
