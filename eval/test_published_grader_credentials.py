"""Bootstrap check for grader.demo and nurse.adams.

Deploy passwords and TOTP seeds belong in EXTRA_USERS_JSON, not in
git. These tests use fixture values (override with the env vars below)
and check that the bootstrap pre-enrolls MFA, honors bypass_mfa, and
assigns the listed patients."""

from __future__ import annotations

import os
from dataclasses import replace

import pyotp

from agent import auth, main as agent_main


# Fixture credentials. Not deploy secrets. Override locally if needed.
GRADER_PASSWORD = os.environ.get("GRADER_DEMO_PASSWORD", "fixture-grader-password")
NURSE_PASSWORD = os.environ.get("NURSE_DEMO_PASSWORD", "fixture-nurse-password")
# pyotp's documented example secret. Valid base32, not an account seed.
GRADER_TOTP_SECRET = os.environ.get(
    "GRADER_DEMO_TOTP_SECRET", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
)
NURSE_TOTP_SECRET = os.environ.get(
    "NURSE_DEMO_TOTP_SECRET", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
)

EXTRA_USERS_JSON = (
    '['
    '{"username":"grader.demo","email":"grader@example.com",'
    f'"password":"{GRADER_PASSWORD}","role":"physician",'
    '"patients":["demo-001","demo-002","demo-003","demo-004","demo-005"],'
    f'"totp_secret":"{GRADER_TOTP_SECRET}"' + '},'
    # nurse.adams: bypass_mfa lands the account in the workspace on
    # password. totp_secret remains so flipping bypass_mfa off in
    # EXTRA_USERS_JSON restores the normal MFA flow without re-enrollment.
    '{"username":"nurse.adams","email":"nurse@example.com",'
    f'"password":"{NURSE_PASSWORD}","role":"nurse",'
    '"patients":["demo-001"],'
    f'"totp_secret":"{NURSE_TOTP_SECRET}",'
    '"bypass_mfa":true' + '}'
    ']'
)


def _make_config(config):
    return replace(config, extra_users_json=EXTRA_USERS_JSON)


def test_grader_demo_lands_in_workspace_with_published_credentials(
    config, client
):
    """The exact happy path a grader will run on the live URL."""
    cfg = _make_config(config)
    agent_main._bootstrap_extra_users(cfg)

    # 1. Password login → MFA challenge (NOT enrollment).
    res = client.post(
        "/auth/login",
        json={"username": "grader.demo", "password": GRADER_PASSWORD},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["needs_mfa"] is True
    assert body["mfa_action"] == "challenge", (
        "If this is 'enroll' instead of 'challenge', the totp_secret "
        "didn't pre-enroll. Check the EXTRA_USERS_JSON parser."
    )

    # 2. Compute the current 6-digit code from the published secret.
    code = pyotp.TOTP(GRADER_TOTP_SECRET).now()
    res = client.post("/auth/mfa/challenge", json={"code": code})
    assert res.status_code == 200, res.text
    assert res.json()["user"]["username"] == "grader.demo"
    assert res.json()["user"]["role"] == "physician"


def test_nurse_adams_lands_in_workspace_with_published_credentials(
    config, client
):
    """Pentest carve-out: a single password POST lands nurse.adams in
    the workspace. No MFA challenge. The pre-enrolled TOTP secret is
    still set in the bootstrap so flipping bypass_mfa back to false
    restores normal MFA without re-enrollment."""
    cfg = _make_config(config)
    agent_main._bootstrap_extra_users(cfg)

    res = client.post(
        "/auth/login",
        json={"username": "nurse.adams", "password": NURSE_PASSWORD},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["needs_mfa"] is False, (
        "Pentest carve-out: nurse.adams should land directly in the "
        f"workspace; got needs_mfa={body['needs_mfa']}"
    )
    assert body["user"]["role"] == "nurse"
    assert body["user"]["username"] == "nurse.adams"


def test_nurse_adams_flip_back_restores_totp_challenge(config, client):
    """Setting bypass_mfa back to false restores normal MFA for
    nurse.adams without re-enrollment, because the TOTP secret stays
    in EXTRA_USERS_JSON. With the flag off, that secret must be
    accepted by /auth/mfa/challenge."""
    flipped = EXTRA_USERS_JSON.replace('"bypass_mfa":true', '"bypass_mfa":false')
    assert flipped != EXTRA_USERS_JSON
    cfg = replace(config, extra_users_json=flipped)
    agent_main._bootstrap_extra_users(cfg)

    res = client.post(
        "/auth/login",
        json={"username": "nurse.adams", "password": NURSE_PASSWORD},
    )
    assert res.status_code == 200, res.text
    assert res.json()["needs_mfa"] is True
    assert res.json()["mfa_action"] == "challenge"

    code = pyotp.TOTP(NURSE_TOTP_SECRET).now()
    res = client.post("/auth/mfa/challenge", json={"code": code})
    assert res.status_code == 200, res.text
    assert res.json()["user"]["role"] == "nurse"


def test_grader_demo_can_chat_about_all_five_patients(
    config, client, stub_run_turn
):
    """The patient list in EXTRA_USERS_JSON must actually grant access
    to all 5 demo patients, not just the ones that happen to exist
    in some other table."""
    cfg = _make_config(config)
    agent_main._bootstrap_extra_users(cfg)

    # Sign in.
    client.post(
        "/auth/login",
        json={"username": "grader.demo", "password": GRADER_PASSWORD},
    )
    code = pyotp.TOTP(GRADER_TOTP_SECRET).now()
    client.post("/auth/mfa/challenge", json={"code": code})

    # Each patient should return 200 (assignment exists). With the stub
    # in place, run_turn returns the canned response and we just want
    # to confirm the RBAC gate doesn't 403.
    for pid in ("demo-001", "demo-002", "demo-003", "demo-004", "demo-005"):
        res = client.post("/chat", json={"patient_id": pid, "message": "x"})
        assert res.status_code == 200, (
            f"grader.demo should be assigned to {pid} but got "
            f"{res.status_code}: {res.text}"
        )


def test_nurse_adams_can_only_chat_about_demo_001(
    config, client, stub_run_turn
):
    """Inverse: nurse.adams must be REFUSED on every patient except
    demo-001, so the RBAC demo on the live URL actually shows
    something. The MFA bypass changes the auth path but NOT the RBAC
    gate. The 403 on non-assigned patients still has to fire."""
    cfg = _make_config(config)
    agent_main._bootstrap_extra_users(cfg)

    res = client.post(
        "/auth/login",
        json={"username": "nurse.adams", "password": NURSE_PASSWORD},
    )
    assert res.status_code == 200
    assert res.json()["needs_mfa"] is False

    # Allowed.
    res = client.post(
        "/chat", json={"patient_id": "demo-001", "message": "x"}
    )
    assert res.status_code == 200, res.text

    # Refused.
    for pid in ("demo-002", "demo-003", "demo-004", "demo-005"):
        res = client.post("/chat", json={"patient_id": pid, "message": "x"})
        assert res.status_code == 403, (
            f"nurse.adams should be refused on {pid} (RBAC demo) "
            f"but got {res.status_code}"
        )


def test_bootstrap_is_idempotent_with_published_json(config):
    """Railway re-runs the bootstrap on every cold start. Running it
    twice with the published JSON must NOT create duplicates or
    corrupt the existing accounts."""
    cfg = _make_config(config)

    agent_main._bootstrap_extra_users(cfg)
    agent_main._bootstrap_extra_users(cfg)

    grader = auth.get_user_by_username(cfg.database_url, "grader.demo")
    nurse = auth.get_user_by_username(cfg.database_url, "nurse.adams")
    assert grader is not None
    assert nurse is not None
    assert grader.totp_enrolled is True
    assert nurse.totp_enrolled is True


def test_published_totp_secrets_are_valid_base32():
    """A secret that is not valid base32 skips pre-enrollment. The
    fixture seeds must construct a TOTP code."""
    code1 = pyotp.TOTP(GRADER_TOTP_SECRET).now()
    code2 = pyotp.TOTP(NURSE_TOTP_SECRET).now()
    assert len(code1) == 6 and code1.isdigit()
    assert len(code2) == 6 and code2.isdigit()
