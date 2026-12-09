import hashlib
import json
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "generator"))
from guide_on_request import GuideDelivery, GuideSources, GuideUnavailable
from zoneinfo import ZoneInfo

from guide_service import (
    PAGE_SIZE,
    gateway_key_client,
    handler_for,
    read_context,
    respond,
    verified_account,
)
from test_recommendation_context import Registry

DAY = "2026-12-04"


def test_public_key_request_identifies_the_guide_service():
    public_key = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    ).public_key()
    jwks = {"keys": [json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public_key))]}

    class Discovery(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("User-Agent") != "IWE-Personal-Guide/1.0":
                self.send_error(403)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(jwks).encode())

    with HTTPServer(("127.0.0.1", 0), Discovery) as server:
        worker = Thread(target=server.handle_request, daemon=True)
        worker.start()
        keys = gateway_key_client(f"http://127.0.0.1:{server.server_port}/jwks")
        assert keys.fetch_data() == jwks
        worker.join(timeout=5)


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
    assert verified_account(token, "guide_prepare", raw, keys) == "test-pilot"
    for purpose, body in [
        ("guide_confirm", raw),
        ("recommendation_context_read", raw),
        ("guide_prepare", b"{}"),
    ]:
        with pytest.raises(jwt.InvalidTokenError):
            verified_account(token, purpose, body, keys)
    for override in [{"aud": "other"}, {"exp": now - 1}, {"exp": now + 90}]:
        with pytest.raises(jwt.InvalidTokenError):
            verified_account(
                jwt.encode({**claims, **override}, private, algorithm="RS256"),
                "guide_prepare",
                raw,
                keys,
            )


def _context_sources(tmp_path, registry):
    scope = tmp_path / "scope"
    scope.write_text("render_allowed_account_ids: [owner]")
    return GuideSources(
        "owner",
        "p-1",
        scope,
        tmp_path,
        tmp_path / "trials",
        tmp_path / "catalog",
        registry,
    )


def _folder_state(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}


def test_context_reads_the_pilot_last_selection_without_touching_the_registry(tmp_path):
    folder = tmp_path / "registry"
    folder.mkdir()
    db = folder / "registry.db"
    registry = Registry(tmp_path, str(db))
    issued = registry.issue("req-1")
    registry.close()
    sources = _context_sources(tmp_path, db)
    before = _folder_state(folder)

    result = read_context(
        sources, "owner", {"timezone": "Europe/Moscow"}, "2026-12-09T12:00:00Z"
    )

    assert result["tool_version"] == 1
    assert result["history_state"] == "last_issued"
    assert result["flags"] == []
    assert result["now"]["week"]["timezone"] == "Europe/Moscow"
    selection = result["last_selection"]
    assert selection["outcome"] == "recommendation"
    assert selection["recommendation_ref"] == issued.result.recommendation_ref
    # Same bytes, same files: no -wal, -shm or -journal appeared next to the registry.
    assert _folder_state(folder) == before


def test_context_without_a_loadable_zone_is_flagged_not_refused(tmp_path):
    db = tmp_path / "registry.db"
    Registry(tmp_path, str(db)).close()
    sources = _context_sources(tmp_path, db)
    # None: no zone in the profile; the others pass the gateway's Intl check but not ZoneInfo here.
    for zone_name in [None, "europe/moscow", "Not/AZone"]:
        result = read_context(
            sources, "owner", {"timezone": zone_name}, "2026-12-09T12:00:00Z"
        )
        assert result["flags"] == ["timezone_unknown"], zone_name
        assert result["now"]["week"] is None
        assert result["history_state"] == "none"
        assert result["last_selection"] is None


def test_context_refuses_other_accounts_and_malformed_requests(tmp_path):
    db = tmp_path / "registry.db"
    Registry(tmp_path, str(db)).close()
    sources = _context_sources(tmp_path, db)
    now = "2026-12-09T12:00:00Z"
    with pytest.raises(GuideUnavailable, match="outside_pilot_scope"):
        read_context(sources, "other", {"timezone": None}, now)
    for args in [{}, {"timezone": None, "person": "p-2"}, {"timezone": 3}, []]:
        with pytest.raises(ValueError):
            read_context(sources, "owner", args, now)


def test_context_reports_a_missing_registry_as_unavailable_source(tmp_path):
    with pytest.raises(OSError):
        read_context(
            _context_sources(tmp_path, tmp_path / "absent.db"),
            "owner",
            {"timezone": None},
            "2026-12-09T12:00:00Z",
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


def test_context_route_over_http_checks_purpose_and_maps_failures(tmp_path):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=private.public_key())
    )
    db = tmp_path / "registry.db"
    Registry(tmp_path, str(db)).close()
    delivery = SimpleNamespace(sources=_context_sources(tmp_path, db))

    def token(purpose, body, subject="owner"):
        now = int(time.time())
        claims = {
            "sub": subject,
            "iat": now,
            "exp": now + 60,
            "jti": "unique",
            "aud": "guide-on-request",
            "iss": "iwe-gateway",
            "purpose": purpose,
            "request_hash": hashlib.sha256(body).hexdigest(),
        }
        return jwt.encode(claims, private, algorithm="RS256")

    server = HTTPServer(("127.0.0.1", 0), handler_for(delivery, keys, ZoneInfo("UTC")))
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def post(path, body, assertion):
        request = Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Gateway-Assertion": assertion,
            },
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    try:
        body = b'{"timezone": "Europe/Moscow"}'
        status, result = post(
            "/v1/context", body, token("recommendation_context_read", body)
        )
        assert status == 200
        assert result["tool_version"] == 1
        assert result["history_state"] == "none"
        # A token signed for one route is refused on another, both ways.
        assert post("/v1/context", body, token("guide_prepare", body)) == (
            403,
            {"error": "access_denied"},
        )
        assert post(
            "/v1/prepare", body, token("recommendation_context_read", body)
        ) == (
            403,
            {"error": "access_denied"},
        )
        assert post(
            "/v1/context", body, token("recommendation_context_read", body, "other")
        ) == (
            403,
            {"error": "access_denied"},
        )
        bad = b'{"timezone": 3}'
        assert post("/v1/context", bad, token("recommendation_context_read", bad)) == (
            400,
            {"error": "invalid_request"},
        )
        db.unlink()
        assert post(
            "/v1/context", body, token("recommendation_context_read", body)
        ) == (
            503,
            {"error": "source_unavailable"},
        )
    finally:
        server.shutdown()
        server.server_close()
