"""Google Identity Services sign-in and explicit account-linking regressions."""
import base64
import json
import os
import sqlite3
import sys
import tempfile
import uuid

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(prefix="sb_google_auth_"), "test.db"))
os.environ.setdefault("PBKDF2_ITERATIONS", "1000")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient
from google.oauth2 import id_token

import main

client = TestClient(main.app)


def _claims(email, sub=None, **overrides):
    claims = {
        "aud": "test-google-client-id",
        "iss": "https://accounts.google.com",
        "sub": sub or "google-" + uuid.uuid4().hex,
        "email": email,
        "email_verified": True,
        "name": "Google Test User",
    }
    claims.update(overrides)
    return claims


@pytest.fixture
def google_verifier(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google-client-id")
    credentials = {}
    audiences = []

    def verify(credential, _request, audience):
        audiences.append(audience)
        if credential not in credentials:
            raise ValueError("invalid test credential")
        return credentials[credential]

    monkeypatch.setattr(id_token, "verify_oauth2_token", verify)
    return credentials, audiences


def _user(email, *, google_sub=None, mfa_enabled=0):
    return main.run(
        "INSERT INTO users(email,name,salt,pw_hash,created,email_verified,google_sub,mfa_enabled) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (email, "Existing User", "salt", "", 1, 1, google_sub, mfa_enabled),
    )


def test_legacy_users_table_receives_google_subject_migration(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT, "
            "salt TEXT, pw_hash TEXT, created REAL)"
        )
        connection.execute(
            "INSERT INTO users(email,name,salt,pw_hash,created) VALUES (?,?,?,?,?)",
            ("legacy@example.com", "Legacy User", "salt", "", 1),
        )
    monkeypatch.setattr(main, "DB_PATH", str(database_path))
    monkeypatch.setattr(main, "DATABASE_URL", "")

    main.init_db()

    user = main.one("SELECT google_sub FROM users WHERE email=?", ("legacy@example.com",))
    indexes = {row["name"] for row in main.allr("SELECT name FROM sqlite_master WHERE type='index'")}
    assert user["google_sub"] is None
    assert "idx_users_google_sub" in indexes


def test_google_login_creates_verified_user_and_session(google_verifier):
    credentials, audiences = google_verifier
    email = f"new-{uuid.uuid4().hex}@example.com"
    claims = _claims(email)
    credentials["valid-id-token"] = claims

    response = client.post(
        "/api/auth/google",
        json={"credential": "valid-id-token", "role": "company"},
    )

    assert response.status_code == 200, response.text
    assert audiences == ["test-google-client-id"]
    token = response.json()["token"]
    user = main.one("SELECT * FROM users WHERE email=?", (email,))
    assert user["google_sub"] == claims["sub"]
    assert user["email_verified"] and user["name"] == claims["name"]
    assert user["pw_hash"]
    assert main.one("SELECT role FROM user_roles WHERE user_id=?", (user["id"],))["role"] == "company"
    payload = json.loads(base64.urlsafe_b64decode(token.split(".", 1)[0]))
    session = main.one("SELECT user_id,revoked FROM auth_sessions WHERE id=?", (payload["sid"],))
    assert session["user_id"] == user["id"] and session["revoked"] == 0
    headers = {"Authorization": "Bearer " + token}
    assert client.get("/api/auth/sessions", headers=headers).status_code == 200
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    assert client.get("/api/auth/sessions", headers=headers).status_code == 401


def test_google_login_does_not_automatically_link_existing_email(google_verifier):
    credentials, _ = google_verifier
    email = f"existing-{uuid.uuid4().hex}@example.com"
    user_id = _user(email)
    credentials["existing-id-token"] = _claims(email)

    response = client.post("/api/auth/google", json={"credential": "existing-id-token"})

    assert response.status_code == 409
    assert main.one("SELECT google_sub FROM users WHERE id=?", (user_id,))["google_sub"] is None


def test_google_login_requires_backend_client_id(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)

    response = client.post("/api/auth/google", json={"credential": "unverified"})

    assert response.status_code == 503


def test_explicit_link_requires_matching_email_and_then_supports_google_login(google_verifier):
    credentials, _ = google_verifier
    email = f"link-{uuid.uuid4().hex}@example.com"
    user_id = _user(email)
    headers = {"Authorization": "Bearer " + main.make_token(user_id)}
    credentials["wrong-email"] = _claims(f"other-{uuid.uuid4().hex}@example.com")

    wrong_email = client.post(
        "/api/auth/google/link",
        json={"credential": "wrong-email"},
        headers=headers,
    )
    assert wrong_email.status_code == 409

    claims = _claims(email)
    credentials["matching-email"] = claims
    linked = client.post(
        "/api/auth/google/link",
        json={"credential": "matching-email"},
        headers=headers,
    )
    assert linked.status_code == 200 and linked.json()["linked"] is True
    assert main.one("SELECT google_sub FROM users WHERE id=?", (user_id,))["google_sub"] == claims["sub"]

    signed_in = client.post("/api/auth/google", json={"credential": "matching-email"})
    assert signed_in.status_code == 200
    payload = json.loads(base64.urlsafe_b64decode(signed_in.json()["token"].split(".", 1)[0]))
    assert main.one("SELECT user_id FROM auth_sessions WHERE id=?",
                    (payload["sid"],))["user_id"] == user_id


def test_google_account_cannot_be_linked_to_two_users(google_verifier):
    credentials, _ = google_verifier
    email_a = f"first-{uuid.uuid4().hex}@example.com"
    email_b = f"second-{uuid.uuid4().hex}@example.com"
    first_id = _user(email_a, google_sub="claimed-by-first")
    second_id = _user(email_b)
    headers = {"Authorization": "Bearer " + main.make_token(second_id)}
    credentials["already-linked"] = _claims(email_b, sub="claimed-by-first")

    response = client.post(
        "/api/auth/google/link",
        json={"credential": "already-linked"},
        headers=headers,
    )

    assert response.status_code == 409
    assert main.one("SELECT google_sub FROM users WHERE id=?", (first_id,))["google_sub"] == "claimed-by-first"
    assert main.one("SELECT google_sub FROM users WHERE id=?", (second_id,))["google_sub"] is None


def test_linked_google_account_keeps_mfa_challenge_and_session_revocation(google_verifier):
    credentials, _ = google_verifier
    email = f"mfa-{uuid.uuid4().hex}@example.com"
    claims = _claims(email)
    _user(email, google_sub=claims["sub"], mfa_enabled=1)
    credentials["mfa-id-token"] = claims

    response = client.post("/api/auth/google", json={"credential": "mfa-id-token"})

    assert response.status_code == 200
    assert response.json()["mfa_required"] is True
    assert "token" not in response.json()


@pytest.mark.parametrize(
    "overrides",
    [
        {"email_verified": False},
        {"aud": "different-client-id"},
        {"iss": "https://attacker.example"},
    ],
)
def test_google_login_rejects_untrusted_identity_claims(google_verifier, overrides):
    credentials, _ = google_verifier
    credentials["untrusted"] = _claims(f"untrusted-{uuid.uuid4().hex}@example.com", **overrides)

    response = client.post("/api/auth/google", json={"credential": "untrusted"})

    assert response.status_code in (401, 403)
