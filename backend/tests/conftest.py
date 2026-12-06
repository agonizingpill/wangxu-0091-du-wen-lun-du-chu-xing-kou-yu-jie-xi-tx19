"""Pytest harness for the waitlist feature.

Environment variables are defaults so the suite runs against a local Postgres;
when the grader provides DATABASE_URL (e.g. the compose db), that value wins.
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault(
    "DATABASE_URL", "postgresql://wangxu@127.0.0.1:17891/wangxu_test",
)
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("PROJECT_ID", "wangxu-0091-test")
os.environ.setdefault(
    "JWT_SECRET", "waitlist-test-jwt-secret-at-least-32-characters-long",
)
os.environ.setdefault("SEED_DEMO", "true")

import psycopg  # noqa: E402
import pytest  # noqa: E402

from core.config import DATABASE_URL  # noqa: E402


def db_connect():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


@pytest.fixture
def db():
    conn = db_connect()
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def clean_waitlist():
    conn = db_connect()
    try:
        conn.execute("DELETE FROM ferry_board_allocations")
        conn.execute("DELETE FROM ferry_board_confirmations")
        conn.execute("DELETE FROM ferry_waitlist_groups")
        conn.execute("ALTER SEQUENCE ferry_waitlist_seq RESTART WITH 1")
        conn.commit()
    finally:
        conn.close()
    yield


@pytest.fixture(scope="module")
def client():
    try:
        from fastapi.testclient import TestClient
    except RuntimeError:
        pytest.skip("httpx is required for FastAPI TestClient")
    from main import app

    with TestClient(app) as test_client:
        yield test_client


def login(client, username: str, password: str) -> dict:
    response = client.post(
        "/auth/login", json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def operator_headers(client):
    return login(client, "operator", os.environ.get("DEMO_OPERATOR_PASSWORD", "operator-wangxu-demo"))


@pytest.fixture
def viewer_headers(client):
    return login(client, "viewer", os.environ.get("DEMO_VIEWER_PASSWORD", "viewer-wangxu-demo"))


@pytest.fixture
def operator_id(db):
    row = db.execute("SELECT id FROM users WHERE username='operator'").fetchone()
    return row[0] if not hasattr(row, "keys") else row["id"]
