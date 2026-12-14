"""
Reset script that empties all PostgreSQL tables EXCEPT:
- users
- projects
- organizations
- refresh_tokens

Usage:
    cd bakcend && ./.venv/bin/python tests/reset_data_tables.py
"""

import asyncio
import sys
from pathlib import Path

from sqlalchemy import text

# Ensure `bakcend/` is on sys.path regardless of working directory
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.database import engine  # noqa: E402

KEEP_TABLES = {
    "users",
    "projects",
    "organizations",
    "refresh_tokens",
}


async def reset_tables() -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            text(
                """
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = 'public'
                ORDER BY tablename;
                """
            )
        )
        all_tables = [row[0] for row in result.fetchall()]
        tables_to_empty = [t for t in all_tables if t not in KEEP_TABLES]

        if not tables_to_empty:
            print("No tables to empty.")
            return

        quoted = ", ".join(f'"{t}"' for t in tables_to_empty)
        await conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE;"))

        print(f"Preserved tables: {', '.join(sorted(KEEP_TABLES))}")
        print(f"Emptied tables ({len(tables_to_empty)}): {', '.join(tables_to_empty)}")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(reset_tables())
