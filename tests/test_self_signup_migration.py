"""Migration 0032: users.full_name/account_status and backfilled schools.join_code."""

import logging

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from tests.test_render_migrate import (
    _downgrade_to,
    _sync_url,
    _upgrade_to,
)
from tests.test_render_migrate import disposable_database as _render_disposable_database

disposable_database = pytest.fixture(name="disposable_database")(
    _render_disposable_database.__wrapped__
)


@pytest.fixture(autouse=True)
def keep_application_logging():
    yield
    for logger in logging.Logger.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False


def test_existing_schools_get_unique_codes_and_users_stay_active(disposable_database, monkeypatch):
    _upgrade_to(disposable_database, "20261211_0031", monkeypatch)
    engine = sa.create_engine(_sync_url(disposable_database), poolclass=NullPool)
    with engine.begin() as connection:
        connection.execute(
            sa.text("INSERT INTO schools (id, name) VALUES (gen_random_uuid(), 'A')")
        )
        connection.execute(
            sa.text("INSERT INTO schools (id, name) VALUES (gen_random_uuid(), 'B')")
        )
        connection.execute(
            sa.text(
                "INSERT INTO users (email, hashed_password, role) VALUES ('old@x.test', 'h', 'staff')"
            )
        )
    _upgrade_to(disposable_database, "20261211_0032", monkeypatch)
    with engine.connect() as connection:
        codes = connection.execute(sa.text("SELECT join_code FROM schools")).scalars().all()
        user = connection.execute(
            sa.text("SELECT account_status, full_name FROM users WHERE email = 'old@x.test'")
        ).one()
    assert len(codes) >= 2 and all(code and len(code) == 8 for code in codes)
    assert len(set(codes)) == len(codes)
    assert tuple(user) == ("active", None)
    # Rows inserted outside the app still get a code.
    with engine.begin() as connection:
        raw = connection.execute(
            sa.text(
                "INSERT INTO schools (id, name) VALUES (gen_random_uuid(), 'C') RETURNING join_code"
            )
        ).scalar_one()
    assert raw and len(raw) == 8

    _downgrade_to(disposable_database, "20261211_0031", monkeypatch)
    with engine.connect() as connection:
        user_columns = {c["name"] for c in sa.inspect(connection).get_columns("users")}
        school_columns = {c["name"] for c in sa.inspect(connection).get_columns("schools")}
    engine.dispose()
    assert not {"full_name", "account_status"} & user_columns
    assert "join_code" not in school_columns
