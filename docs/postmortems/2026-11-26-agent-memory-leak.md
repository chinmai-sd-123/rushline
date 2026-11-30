# Postmortem: agent memory leaked into a reused conversation id

Date: 2026-11-26 · Severity: high (privacy), caught before release · Status: resolved in `1a7f99c`

Blameless: this is about how the system allowed the bug, not who wrote it.

## Summary

The agent keeps each conversation's history in LangGraph checkpoints, keyed by thread id `conversation-<id>`. Resetting the database restarted conversation ids at 1 but left the checkpoints. A new conversation 1 picked up the old conversation 1's history, and in development that could be **another user's** conversation.

## Impact

- **Users:** none. It never reached a deployed environment.
- **Where it could happen:** development and test databases, after any reset (the seed, the test fixtures).
- **What it would have exposed:** in production, ids are never reused, so it couldn't happen there as written. But one restore from backup or one id reset would have exposed earlier messages, tool results and hold details to a different user.

## Timeline (2026-11-26)

1. **The agent worker was added.** Its end-to-end tests passed when run on their own.
2. **The first full test run failed** in `test_checkpoints_live_in_the_agent_schema`: the run ended `completed` when it should have been `waiting_approval`.
3. **Investigation:** the scripted model had acted on messages that weren't from this test. It was reading an earlier test's conversation, through the shared Postgres checkpoint tables.
4. **Fix committed (`1a7f99c`):** thread ids include the user, and resets clear the checkpoint tables. The full suite passed again.

## Root cause

Two things combined:

1. **The thread key was weaker than the data it guarded.** It used only the conversation id, which is unique only as long as the table is never reset. Nothing tied a thread to the user who owned it.
2. **Resets weren't complete.** They cleared the booking tables, but not state in another schema that pointed at their ids. Data deleted in one place stayed reachable from another.

## Detection

- **The full test suite caught it,** because the tests share one database and run in a fixed order. The leaked history changed the scripted model's choices, and an assertion on run status failed.
- **Per-file runs would have missed it,** because each file started from clean state.

## Resolution

- **Thread ids:** `user-<user_id>-conversation-<conversation_id>`. Memory can never cross users, even if an id is reused.
- **Resets:** `clear_all` in `seed.py` also deletes from every `agent.checkpoint*` table.

## What went well

- **The full suite runs on every push,** and it caught this before any deploy.
- **The schema isolation held.** The agent role can't read booking tables, so the bug couldn't leak bookings, only the agent's own memory.

## What went wrong

- **The key choice wasn't reviewed against "who may see this".** Any key for user data should include the owner.
- **The first failure looked like flakiness.** It took reading the scripted model's input to see that it was another conversation.

## Action items

| Item | Status |
|---|---|
| Include the user id in thread ids | Done (`1a7f99c`) |
| Clear checkpoint tables on every reset | Done (`1a7f99c`) |
| Rule for new stores: keys for user data include the owner | Recorded here and in the progress log |
| Commit only after the full suite passes (an earlier commit went in without it) | Done: commits are now gated on the suite |
