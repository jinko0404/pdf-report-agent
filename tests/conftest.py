import os
import uuid
from pathlib import Path

import psycopg
import pytest
from dotenv import dotenv_values
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def report_test_database_url():
    explicit_dsn = os.environ.get("REPORT_TEST_DATABASE_URL")
    if explicit_dsn:
        test_db = conninfo_to_dict(explicit_dsn).get("dbname", "")
        if not test_db.startswith("report_agent_test_"):
            pytest.fail("REPORT_TEST_DATABASE_URL must target a report_agent_test_* database.")
        yield explicit_dsn
        return

    env = dotenv_values(ROOT / ".env", interpolate=False, encoding="utf-8-sig")
    app_info = conninfo_to_dict(env.get("DATABASE_URL", ""))
    admin_info = {
        "host": env.get("PGHOST", "127.0.0.1"),
        "port": env.get("PGPORT", "5432"),
        "dbname": env.get("PGDATABASE", "personal_report_agent"),
        "user": env.get("PGUSER", "postgres"),
        "password": env.get("PGPASSWORD"),
    }
    app_user = app_info.get("user")
    if not admin_info["password"] or not app_user:
        pytest.skip("Configure PostgreSQL admin and app credentials in .env or set REPORT_TEST_DATABASE_URL.")

    test_db = "report_agent_test_" + uuid.uuid4().hex[:10]
    try:
        admin = psycopg.connect(**admin_info, connect_timeout=5, autocommit=True)
    except psycopg.Error:
        pytest.skip("Local PostgreSQL is unavailable for the isolated test database.")

    created = False
    try:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
            sql.Identifier(test_db), sql.Identifier(app_user),
        ))
        created = True
        db = psycopg.connect(**{**admin_info, "dbname": test_db}, connect_timeout=5)
        try:
            db.execute("CREATE EXTENSION vector")
            for migration in sorted((ROOT / "app" / "storage" / "migrations").glob("00*.sql")):
                db.execute(migration.read_text(encoding="utf-8-sig"))
            db.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA report_agent TO {}").format(sql.Identifier(app_user)))
            db.execute(sql.SQL("GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA report_agent TO {}").format(
                sql.Identifier(app_user),
            ))
            db.execute(sql.SQL("GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA report_agent TO {}").format(
                sql.Identifier(app_user),
            ))
            db.commit()
        finally:
            db.close()

        app_info["dbname"] = test_db
        yield make_conninfo(**app_info)
    finally:
        if created:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (test_db,),
            )
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(test_db)))
        admin.close()
