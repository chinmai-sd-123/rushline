"""ADR 004, extended to cancellations: an agent can only ask, the user's click cancels.

Found in a manual chat: the agent cancelled a paid booking and said "no refund" only after.
"""

import pytest
from helpers import book, hold, query
from test_agent_api import start_run


@pytest.fixture
def booked(client, auth):
    """A confirmed booking of user 1, a run, and that run's agent token."""
    booking_id = book(client, auth(), hold(client, auth(), [1, 2])).json()["booking_id"]
    run_id = start_run(client, auth)
    return booking_id, run_id, auth(1, "agent", run_id=run_id)


def ask(client, agent, booking_id):
    return client.post("/approvals", json={"booking_id": booking_id}, headers=agent)


def decide(client, auth, run_id, approval_id, **body):
    return client.post(f"/runs/{run_id}/approvals/{approval_id}", json=body, headers=auth())


def booking_status(booking_id):
    return query("SELECT status FROM bookings WHERE id = :id", id=booking_id)[0][0]


def test_agent_cannot_cancel_directly(client, booked):
    booking_id, _, agent = booked

    assert client.delete(f"/bookings/{booking_id}", headers=agent).status_code == 403
    assert booking_status(booking_id) == "confirmed"


def test_confirming_the_request_cancels_the_booking(client, auth, booked):
    booking_id, run_id, agent = booked
    approval = ask(client, agent, booking_id).json()
    assert (approval["action"], approval["amount_paise"]) == ("cancel", 100000)

    response = decide(client, auth, run_id, approval["approval_id"], decision="approve")

    assert response.status_code == 200 and response.json()["status"] == "used"
    assert booking_status(booking_id) == "cancelled"
    assert query("SELECT status FROM seats WHERE id IN (1, 2)") == [("available",)] * 2
    events = [r.event_type for r in query("SELECT event_type FROM outbox ORDER BY id")]
    assert events[-2:] == ["booking.cancelled", "run.resume"]
    again = decide(client, auth, run_id, approval["approval_id"], decision="approve")
    assert again.status_code == 409  # single use


def test_declining_keeps_the_booking(client, auth, booked):
    booking_id, run_id, agent = booked
    approval = ask(client, agent, booking_id).json()

    response = decide(client, auth, run_id, approval["approval_id"], decision="reject")

    assert response.json()["status"] == "rejected"
    assert booking_status(booking_id) == "confirmed"


def test_only_the_user_can_decide(client, auth, booked):
    booking_id, run_id, agent = booked
    approval = ask(client, agent, booking_id).json()

    response = client.post(
        f"/runs/{run_id}/approvals/{approval['approval_id']}",
        json={"decision": "approve"},
        headers=agent,
    )

    assert response.status_code == 403
    assert booking_status(booking_id) == "confirmed"


def test_a_payment_token_cannot_approve_a_cancellation(client, auth, booked):
    booking_id, run_id, agent = booked
    approval = ask(client, agent, booking_id).json()

    response = decide(
        client, auth, run_id, approval["approval_id"], decision="approve", payment_token="tok_ok"
    )

    assert response.status_code == 422
    assert booking_status(booking_id) == "confirmed"


def test_requests_are_only_for_your_own_confirmed_bookings(client, auth, booked):
    booking_id, _, agent = booked
    other = book(client, auth(2), hold(client, auth(2), [3])).json()["booking_id"]

    assert ask(client, agent, other).status_code == 404  # someone else's: invisible
    assert ask(client, agent, booking_id).status_code == 201
    assert ask(client, agent, booking_id).status_code == 409  # one live request per booking
    assert client.post("/approvals", json={}, headers=agent).status_code == 422
    both = {"hold_id": 1, "booking_id": booking_id}
    assert client.post("/approvals", json=both, headers=agent).status_code == 422


def test_booking_cancelled_meanwhile_fails_cleanly(client, auth, booked):
    booking_id, run_id, agent = booked
    approval = ask(client, agent, booking_id).json()
    assert client.delete(f"/bookings/{booking_id}", headers=auth()).status_code == 204

    response = decide(client, auth, run_id, approval["approval_id"], decision="approve")

    assert response.status_code == 409
    [(status,)] = query("SELECT status FROM approvals WHERE id = :id", id=approval["approval_id"])
    assert status == "pending"  # rolled back with the failed cancel


@pytest.mark.anyio
async def test_agent_asks_then_the_users_click_cancels(env):
    """End to end: the run pauses on the request, the user's confirm cancels, the run resumes."""
    import uuid

    from agent_helpers import call, last_outbox_job, run_status, start_run, tool_calls_so_far, user
    from helpers import aquery
    from langgraph.checkpoint.memory import InMemorySaver

    from rushline.agent import worker
    from rushline.agent.gateway import FakeProvider, Gateway, LLMReply

    settings, redis, client = env
    headers = user(settings)
    held = await client.post(
        "/holds",
        json={"show_id": 1, "seat_ids": [1, 2]},
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
    )
    booked = await client.post(
        "/bookings",
        json={"hold_id": held.json()["hold_id"], "payment_token": "tok_ok"},
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
    )
    booking_id = booked.json()["booking_id"]

    def cancel_model(messages):
        if "request_cancellation" not in tool_calls_so_far(messages):
            return call(messages, "request_cancellation", booking_id=booking_id)
        return LLMReply(messages[-1]["content"])  # repeats the decision note

    gateway = Gateway(FakeProvider(cancel_model), ["fake"], redis, 100_000, 5)
    saver = InMemorySaver()
    run_id, _ = await start_run(client, settings, "cancel my booking")
    await worker.handle(await last_outbox_job(), settings, gateway, redis, saver)

    assert (await run_status(client, settings, run_id))["status"] == "waiting_approval"
    assert await aquery("SELECT status FROM bookings") == [("confirmed",)]  # asked, not done
    [approval] = (await client.get(f"/runs/{run_id}/approvals", headers=headers)).json()
    assert approval["action"] == "cancel" and approval["booking_id"] == booking_id

    await client.post(
        f"/runs/{run_id}/approvals/{approval['approval_id']}",
        json={"decision": "approve"},
        headers=headers,
    )
    await worker.handle(await last_outbox_job(), settings, gateway, redis, saver)

    done = await run_status(client, settings, run_id)
    assert done["status"] == "completed"
    assert done["output"] == (
        f"The user approved cancelling booking {booking_id}. "
        "It is now cancelled and its seats are back on sale."
    )
    assert await aquery("SELECT status FROM bookings") == [("cancelled",)]
