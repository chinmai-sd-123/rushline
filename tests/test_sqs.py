"""SqsQueue against moto's in-memory SQS: same behaviour as the Redis stream queue."""

import boto3
import pytest
from moto import mock_aws

from rushline.queue import SqsQueue


@pytest.fixture
def sqs(monkeypatch, anyio_backend):
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "ap-south-1",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        client = boto3.client("sqs")
        yield client, client.create_queue(QueueName="rushline-agent-jobs")["QueueUrl"]


@pytest.mark.anyio
async def test_put_take_ack(sqs):
    client, url = sqs
    queue = SqsQueue(url, visibility_seconds=60, client=client)

    await queue.put(7, "run.queued", {"run_id": 1})
    job = await queue.take("worker-a", block_ms=0)
    await queue.ack(job)

    assert (job.type, job.payload) == ("run.queued", {"run_id": 1})
    assert await queue.take("worker-a", block_ms=0) is None


@pytest.mark.anyio
async def test_unacked_job_is_redelivered_after_the_visibility_timeout(sqs):
    client, url = sqs
    queue = SqsQueue(url, visibility_seconds=0, client=client)  # stale at once

    await queue.put(7, "run.queued", {"run_id": 1})
    first = await queue.take("worker-a", block_ms=0)  # worker-a dies
    again = await queue.take("worker-b", block_ms=0)

    assert first.payload == again.payload == {"run_id": 1}


@pytest.mark.anyio
async def test_keep_alive_hides_a_running_job(sqs):
    client, url = sqs
    queue = SqsQueue(url, visibility_seconds=60, client=client)
    await queue.put(7, "run.queued", {"run_id": 1})
    job = await queue.take("worker-a", block_ms=0)

    await queue.keep_alive("worker-a", job)

    assert await queue.take("worker-b", block_ms=0) is None
