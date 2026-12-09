"""Loopback receiver for the pilot's on-demand guide over a private service binding."""

import hashlib
import hmac
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone as utc_zone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import jwt
import yaml
from guide_on_request import GuideDelivery, GuideSources, GuideUnavailable

PAGE_SIZE = 3200
MAX_BODY = 2048
# Route -> (operation, assertion purpose). The gateway signs each request for exactly one purpose.
ROUTES = {
    "/v1/prepare": ("prepare", "guide_prepare"),
    "/v1/confirm": ("confirm", "guide_confirm"),
    "/v1/context": ("context", "recommendation_context_read"),
}


def gateway_key_client(url):
    return jwt.PyJWKClient(
        url,
        timeout=4,
        headers={"User-Agent": "IWE-Personal-Guide/1.0", "Accept": "application/json"},
    )


def verified_account(token, purpose, body, keys):
    key = keys.get_signing_key_from_jwt(token).key
    claims = jwt.decode(
        token,
        key,
        algorithms=["RS256"],
        audience="guide-on-request",
        issuer="iwe-gateway",
        options={"require": ["sub", "iat", "exp", "jti", "purpose", "request_hash"]},
    )
    expected = hashlib.sha256(body).hexdigest()
    if (
        claims["purpose"] != purpose
        or not isinstance(claims["request_hash"], str)
        or not hmac.compare_digest(claims["request_hash"], expected)
        or not 0 < claims["exp"] - claims["iat"] <= 60
    ):
        raise jwt.InvalidTokenError("invalid assertion binding")
    return claims["sub"]


def identifier(args, name):
    value = args.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("invalid identifier")
    return value


def record_page(delivery, receipt, start, end):
    """Only release the receipt once all preceding pages have been returned in order."""
    with closing(sqlite3.connect(delivery.path, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS guide_pages (receipt TEXT PRIMARY KEY, reached INTEGER NOT NULL)"
        )
        row = db.execute(
            "SELECT reached FROM guide_pages WHERE receipt=?", (receipt,)
        ).fetchone()
        reached = row[0] if row else 0
        if start > reached:
            raise GuideUnavailable("previous_page_required")
        if end > reached:
            db.execute(
                "INSERT INTO guide_pages VALUES (?,?) ON CONFLICT(receipt) DO UPDATE SET reached=excluded.reached",
                (receipt, end),
            )


def respond(delivery, account, operation, args, today):
    # The cloud chat is the only presentation surface enabled by this adapter.
    delivery.sources.check_account(account)
    if not isinstance(args, dict):
        raise TypeError("expected object")
    if operation == "confirm":
        if (
            set(args) != {"receipt_id", "presence_session_id", "displayed"}
            or args["displayed"] is not True
        ):
            raise ValueError("invalid confirmation")
        return delivery.confirm(
            account,
            "browser",
            identifier(args, "receipt_id"),
            identifier(args, "presence_session_id"),
            "onboarder-v1",
            expected_date=today,
        )
    if operation != "prepare" or args.keys() - {
        "request_id",
        "presence_session_id",
        "date",
        "recommendation_ref",
        "offset",
    }:
        raise ValueError("invalid request")
    day = args.get("date", today)
    if day != today:
        raise GuideUnavailable("current_day_only")
    offset = args.get("offset", 0)
    if type(offset) is not int or offset < 0 or offset % PAGE_SIZE:
        raise ValueError("invalid offset")
    ref = (
        identifier(args, "recommendation_ref") if "recommendation_ref" in args else None
    )
    guide = delivery.prepare(
        account,
        "browser",
        identifier(args, "request_id"),
        day,
        ref,
        presence_session_id=identifier(args, "presence_session_id"),
    )
    content = guide["markdown"]
    if offset >= len(content):
        raise ValueError("invalid offset")
    end = min(offset + PAGE_SIZE, len(content))
    record_page(delivery, guide["receipt_id"], offset, end)
    result = {k: guide[k] for k in ("status", "basis", "date", "content_hash")}
    result.update(
        markdown=content[offset:end],
        offset=offset,
        total=len(content),
        next_offset=end if end < len(content) else None,
    )
    if end == len(content):
        result["receipt_id"] = guide["receipt_id"]
    return result


def read_context(sources, account, args, now):
    """The read-only recommendation context of the pilot (gateway tool recommendation_context).

    The zone comes from the gateway (the person's profile) or is null. A zone this host cannot load
    (the gateway checks names with Intl, which ignores case and may carry other tzdata) counts as
    unknown, like an unset one: both yield the timezone_unknown flag instead of no context at all.
    """
    sources.check_account(account)
    if not isinstance(args, dict) or set(args) != {"timezone"}:
        raise ValueError("invalid request")
    zone_name = args["timezone"]
    if zone_name is not None and not isinstance(zone_name, str):
        raise ValueError("invalid timezone")
    # Imported per request: a broken reader must fail this route only, not the guide routes.
    try:
        from person_week import zone
        from recommendation_context import (
            StoredDataError,
            open_read_only,
            recommendation_context,
        )
    except Exception as exc:
        raise OSError("recommendation context reader unavailable") from exc
    try:
        zone(zone_name)
    except ValueError:
        zone_name = None

    try:
        with closing(open_read_only(str(sources.registry))) as connection:
            return recommendation_context(
                connection, sources.registry_person, now, zone_name
            )
    except StoredDataError as exc:
        raise OSError("registry unreadable") from exc


def handler_for(delivery, keys, timezone):
    class GuideHandler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *_args):
            pass  # URL, request headers and private material never enter an access log.

        def reply(self, code, result):
            raw = json.dumps(result, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            route = ROUTES.get(self.path)
            if route is None:
                return self.reply(404, {"error": "unknown_operation"})
            op, purpose = route
            try:
                size = int(self.headers.get("Content-Length", 0))
                if self.headers.get("Transfer-Encoding") or not 0 < size <= MAX_BODY:
                    return self.reply(400, {"error": "invalid_request"})
                raw = self.rfile.read(size)
                if len(raw) != size:
                    return self.reply(400, {"error": "invalid_request"})
                token = self.headers.get("X-Gateway-Assertion", "")
                if not token:
                    return self.reply(403, {"error": "access_denied"})
                account = verified_account(token, purpose, raw, keys)
                if op == "context":
                    now = datetime.now(utc_zone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    result = read_context(
                        delivery.sources, account, json.loads(raw), now
                    )
                else:
                    result = respond(
                        delivery,
                        account,
                        op,
                        json.loads(raw),
                        datetime.now(timezone).date().isoformat(),
                    )
            except jwt.PyJWKClientConnectionError:
                return self.reply(503, {"error": "verification_unavailable"})
            except jwt.PyJWTError:
                return self.reply(403, {"error": "access_denied"})
            except GuideUnavailable as exc:
                if str(exc) == "outside_pilot_scope":
                    return self.reply(403, {"error": "access_denied"})
                return self.reply(409, {"error": str(exc)})
            except (ValueError, TypeError, UnicodeError):
                return self.reply(400, {"error": "invalid_request"})
            except (OSError, KeyError, sqlite3.Error, yaml.YAMLError):
                return self.reply(503, {"error": "source_unavailable"})
            self.reply(200, result)

    return GuideHandler


def main():
    config = json.loads(Path(os.environ["GUIDE_SERVICE_CONFIG"]).read_text())
    sources = GuideSources(
        owner_account=config["owner_account"],
        registry_person=config["registry_person"],
        scope_config=Path(config["scope_config"]),
        daily_dir=Path(config["daily_dir"]),
        trial_journal=Path(config["trial_journal"]),
        catalog=Path(config["catalog"]),
        registry=Path(config["registry"]),
    )
    delivery = GuideDelivery(config["delivery_db"], sources)
    keys = gateway_key_client(config["jwks_url"])
    server = ThreadingHTTPServer(
        ("127.0.0.1", config["port"]),
        handler_for(delivery, keys, ZoneInfo(config["timezone"])),
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
