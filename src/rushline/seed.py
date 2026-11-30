"""Demo data for local runs and tests. Wipes existing data first."""

import asyncio
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection

from rushline.config import Settings
from rushline.db import create_engine
from rushline.embeddings import make_embedder

LOCAL_HOSTS = {"localhost", "127.0.0.1"}
# From a checkout, data/ sits next to src/. Installed in an image it doesn't, so the
# Dockerfile sets RUSHLINE_POLICY_DIR.
POLICY_DIR = Path(
    os.environ.get("RUSHLINE_POLICY_DIR")
    or Path(__file__).resolve().parents[2] / "data" / "policies"
)
IST = ZoneInfo("Asia/Kolkata")

USERS = [
    ("asha@example.com", "Asha"),
    ("ravi@example.com", "Ravi"),
    ("meera@example.com", "Meera"),
]
SHOW_TITLES = ["Tatkal Tuesday", "Launch Night"]
ROWS = "ABCDE"
SEATS_PER_ROW = 10
PRICE_PAISE_BY_ROW = {"A": 50000, "B": 50000, "C": 35000, "D": 35000, "E": 20000}

# Children first, so foreign keys never block a delete.
TABLES = [
    "outbox",
    "idempotency_keys",
    "approvals",
    "bookings",
    "seats",
    "holds",
    "agent_runs",
    "conversations",
    "policy_chunks",
    "shows",
    "venues",
    "users",
]
ID_TABLES = [t for t in TABLES if t != "idempotency_keys"]


async def clear_all(conn: AsyncConnection) -> None:
    """Empty every table and restart ids at 1.

    DELETE, not TRUNCATE: TRUNCATE creates new files per table and index, which is slow
    on disks with slow flushes. For demo-sized data DELETE is much faster.
    """
    for table in TABLES:
        await conn.execute(text(f"DELETE FROM {table}"))  # fixed names, no user input
    for table in ID_TABLES:
        await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN id RESTART"))
    # Agent memory (LangGraph checkpoints) is keyed by conversation id. Ids restart above,
    # so old threads must go too, or a new conversation would inherit an old one's history.
    checkpoint_tables = await conn.scalars(
        text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'agent' "
            "AND tablename LIKE 'checkpoint%' AND tablename <> 'checkpoint_migrations'"
        )
    )
    for table in list(checkpoint_tables):
        await conn.execute(text(f'DELETE FROM agent."{table}"'))


async def load_demo_data(conn: AsyncConnection) -> None:
    """Replace all data with the demo set. Runs inside the caller's transaction."""
    await clear_all(conn)
    await conn.execute(
        text("INSERT INTO users (email, name) VALUES (:email, :name)"),
        [{"email": email, "name": name} for email, name in USERS],
    )
    venue_id = (
        await conn.execute(
            text("INSERT INTO venues (name, city) VALUES (:name, :city) RETURNING id"),
            {"name": "Rushline Arena", "city": "Bengaluru"},
        )
    ).scalar_one()

    # Shows start tomorrow at 8 pm IST, one day apart, so they're always in the future.
    first_show = datetime.now(IST).replace(hour=20, minute=0, second=0, microsecond=0)
    first_show += timedelta(days=1)
    show_ids = [
        (
            await conn.execute(
                text(
                    "INSERT INTO shows (venue_id, title, starts_at) "
                    "VALUES (:venue_id, :title, :starts_at) RETURNING id"
                ),
                {"venue_id": venue_id, "title": title, "starts_at": first_show + timedelta(days=i)},
            )
        ).scalar_one()
        for i, title in enumerate(SHOW_TITLES)
    ]

    await conn.execute(
        text(
            "INSERT INTO seats (show_id, seat_no, price_paise) "
            "VALUES (:show_id, :seat_no, :price_paise)"
        ),
        [
            {"show_id": show_id, "seat_no": f"{row}{n}", "price_paise": PRICE_PAISE_BY_ROW[row]}
            for show_id in show_ids
            for row in ROWS
            for n in range(1, SEATS_PER_ROW + 1)
        ],
    )


def check_host(host: str | None, allowed: str | None) -> None:
    """Seeding wipes the database. A remote one only when its exact host is named
    (RUSHLINE_SEED_ALLOW_HOST), e.g. a fresh demo database in AWS."""
    if host in LOCAL_HOSTS or (allowed and host == allowed):
        return
    raise SystemExit(
        f"Refusing to seed a non-local database (host: {host}). This wipes it: to go ahead, "
        "set RUSHLINE_SEED_ALLOW_HOST to exactly that host."
    )


async def seed() -> None:
    settings = Settings()
    check_host(make_url(settings.database_url).host, os.environ.get("RUSHLINE_SEED_ALLOW_HOST"))

    from rushline.policies import ingest  # policies imports the API layer; keep seed light

    engine, embedder = create_engine(settings), make_embedder(settings)
    async with engine.begin() as conn:  # one transaction: fully seeded or unchanged
        await load_demo_data(conn)
        sections = await ingest(conn, embedder, POLICY_DIR)
    await embedder.aclose()
    await engine.dispose()
    seats = len(SHOW_TITLES) * len(ROWS) * SEATS_PER_ROW
    print(
        f"Seeded {len(USERS)} users, 1 venue, {len(SHOW_TITLES)} shows, {seats} seats, "
        f"{sections} policy sections"
    )


if __name__ == "__main__":
    asyncio.run(seed())
