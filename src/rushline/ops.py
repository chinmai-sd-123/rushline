"""One-off operations, run by the deploy's migration task.

    python -m rushline.ops agent-login

The migration creates rushline_agent NOLOGIN (no password in the repo). This lets it log in
with the password from Secrets Manager, so the agent worker connects as a role that can
only use the agent schema.
"""

import asyncio
import sys

from sqlalchemy import text

from rushline.config import Settings
from rushline.db import create_engine


async def agent_login() -> None:
    settings = Settings()
    if settings.agent_database_password is None:
        raise SystemExit("RUSHLINE_AGENT_DATABASE_PASSWORD is not set")
    engine = create_engine(settings)
    async with engine.begin() as conn:
        # ALTER ROLE takes no bind parameters, so let Postgres quote the literal (%L).
        statement = await conn.scalar(
            text(
                "SELECT format('ALTER ROLE rushline_agent LOGIN PASSWORD %L', "
                "CAST(:password AS text))"
            ),
            {"password": settings.agent_database_password.get_secret_value()},
        )
        await conn.execute(text(statement))
    await engine.dispose()
    print("rushline_agent can log in")


if __name__ == "__main__":
    if sys.argv[1:] != ["agent-login"]:
        raise SystemExit("usage: python -m rushline.ops agent-login")
    asyncio.run(agent_login())
