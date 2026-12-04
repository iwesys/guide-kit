import hashlib
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "generator"))
from guide_on_request import GuideDelivery, GuideSources, GuideUnavailable
from guide_service import PAGE_SIZE, respond, verified_account

DAY = "2026-12-04"


def test_real_signature_binds_subject_operation_body_and_lifetime():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=private.public_key())
    )
    now = int(time.time())
    raw = b'{"request_id":"example"}'
    claims = {
        "sub": "test-pilot",
        "iat": now,
        "exp": now + 60,
        "jti": "unique",
        "aud": "guide-on-request",
        "iss": "iwe-gateway",
        "purpose": "guide_prepare",
        "request_hash": hashlib.sha256(raw).hexdigest(),
    }
    token = jwt.encode(claims, private, algorithm="RS256")
    assert verified_account(token, "prepare", raw, keys) == "test-pilot"
    for operation, body in [("confirm", raw), ("prepare", b"{}")]:
        with pytest.raises(jwt.InvalidTokenError):
            verified_account(token, operation, body, keys)
    for override in [{"aud": "other"}, {"exp": now - 1}, {"exp": now + 90}]:
        with pytest.raises(jwt.InvalidTokenError):
            verified_account(
                jwt.encode({**claims, **override}, private, algorithm="RS256"),
                "prepare",
                raw,
                keys,
            )


def test_paginated_guide_scope_retries_and_actual_confirmation(tmp_path):
    scope = tmp_path / "scope"
    scope.write_text("render_allowed_account_ids: [owner]")
    journal = tmp_path / "trials"
    journal.write_text("")
    content = "x" * PAGE_SIZE + "résumé"
    (tmp_path / f"{DAY}.md").write_text(content)
    delivery = GuideDelivery(
        tmp_path / "receipts",
        GuideSources(
            "owner",
            "pilot",
            scope,
            tmp_path,
            journal,
            tmp_path / "catalog",
            tmp_path / "registry",
        ),
    )
    params = {"request_id": "request", "presence_session_id": "chat-a"}
    with pytest.raises(GuideUnavailable, match="outside_pilot_scope"):
        respond(delivery, "other", "prepare", params, DAY)
    with pytest.raises(GuideUnavailable, match="previous_page_required"):
        respond(delivery, "owner", "prepare", {**params, "offset": PAGE_SIZE}, DAY)
    first = respond(delivery, "owner", "prepare", params, DAY)
    assert respond(delivery, "owner", "prepare", params, DAY) == first
    assert first["next_offset"] == PAGE_SIZE and "receipt_id" not in first
    second = respond(
        delivery, "owner", "prepare", {**params, "offset": first["next_offset"]}, DAY
    )
    assert (
        second["next_offset"] is None
        and first["markdown"] + second["markdown"] == content
    )
    with sqlite3.connect(delivery.path) as db:
        assert db.execute("SELECT COUNT(*) FROM guide_issued").fetchone() == (0,)
    confirm = {
        "receipt_id": second["receipt_id"],
        "presence_session_id": "chat-a",
        "displayed": True,
    }
    legacy = delivery.prepare("owner", "browser", "legacy-local", DAY)
    with pytest.raises(GuideUnavailable, match="unknown_receipt"):
        respond(
            delivery,
            "owner",
            "confirm",
            {**confirm, "receipt_id": legacy["receipt_id"]},
            DAY,
        )
    with pytest.raises(ValueError, match="invalid confirmation"):
        respond(delivery, "owner", "confirm", {**confirm, "displayed": False}, DAY)
    with pytest.raises(GuideUnavailable, match="current_day_only"):
        respond(delivery, "owner", "confirm", confirm, "2026-12-05")
    with pytest.raises(GuideUnavailable, match="unknown_receipt"):
        respond(
            delivery,
            "owner",
            "confirm",
            {**confirm, "presence_session_id": "other-chat"},
            DAY,
        )
    scope.write_text("render_allowed_account_ids: []")
    with pytest.raises(GuideUnavailable, match="outside_pilot_scope"):
        respond(delivery, "owner", "confirm", confirm, DAY)
    scope.write_text("render_allowed_account_ids: [owner]")
    assert respond(delivery, "owner", "confirm", confirm, DAY)["new"] is True
    assert respond(delivery, "owner", "confirm", confirm, DAY)["new"] is False
    with pytest.raises(GuideUnavailable, match="current_day_only"):
        respond(delivery, "owner", "prepare", {**params, "date": "2025-01-01"}, DAY)
