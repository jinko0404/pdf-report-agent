from os import environ
from pathlib import Path

import psycopg
from dotenv import dotenv_values


def connect_database() -> psycopg.Connection:
    dsn = environ.get("DATABASE_URL")
    if not dsn:
        env_path = Path(__file__).resolve().parents[2] / ".env"
        dsn = dotenv_values(env_path, interpolate=False, encoding="utf-8-sig").get("DATABASE_URL")
    if not dsn:
        raise psycopg.OperationalError("DATABASE_URL is missing")

    return psycopg.connect(dsn, connect_timeout=3)


def database_is_ready() -> bool:
    try:
        with connect_database() as connection:
            connection.execute("SELECT report_id FROM report_agent.reports LIMIT 0")
            connection.execute("SELECT job_id FROM report_agent.jobs LIMIT 0")
    except psycopg.Error:
        return False
    return True
