"""Restricted, loopback-only origin for an HTTPS test tunnel.

Only Android client routes are forwarded. Personal invitation codes are
exchanged for existing backend bearer credentials; neither local pairing codes
nor operator/service headers are exposed or accepted by this gateway.
"""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import hmac
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request as UpstreamRequest, urlopen

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response


MAX_BODY = 128 * 1024
CLIENT_ROUTES = {
    "GET": re.compile(
        r"/(?:demo/(?:session|orders|income|simulation|smart-offer|map|trip-state)|me/(?:profile|notifications|forecast|reports/\d{4}-\d{2}-\d{2}))"
    ),
    "POST": re.compile(
        r"/(?:demo/(?:state|notifications|simulation|scenario|telemetry|voice-command|orders/\d+/(?:accept|complete|skip)|smart-offer/[A-Za-z0-9_-]{1,128}/respond)|me/(?:assistant(?:/audio)?|speech|state|voice/sessions(?:/[A-Za-z0-9_-]{1,128}/audio)?|recommendations/[A-Za-z0-9_-]{1,128}/feedback|notifications/\d+/ack))"
    ),
    "PUT": re.compile(r"/me/profile"),
    "DELETE": re.compile(r"/me/voice/sessions/[A-Za-z0-9_-]{1,128}"),
}


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def fetch(origin, method, path, query, body, headers):
    # path is allowlisted before this call. No client-controlled upstream host.
    url = origin + path + ("?" + query if query else "")
    request = UpstreamRequest(
        url,
        data=body if method not in {"GET", "HEAD"} else None,
        method=method,
        headers=headers,
    )
    try:
        response = urlopen(request, timeout=95)
    except HTTPError as exc:
        response = exc
    with response:
        data = response.read(20 * 1024 * 1024 + 1)
        if len(data) > 20 * 1024 * 1024:
            raise ValueError("Upstream response too large")
        # Location, cookies, proxy and service headers must not cross this boundary.
        allowed = {
            key: value
            for key, value in response.headers.items()
            if key.lower() in {"content-type", "content-disposition", "x-trace-id"}
        }
        return response.status, data, allowed


def create_gateway(config, sessions_path, *, transport=fetch, stop_callback=None):
    origin = config["upstream"].rstrip("/")
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
    ):
        raise ValueError("Gateway upstream must be the local HTTP server")
    testers = config["testers"]
    if not testers or any(
        not re.fullmatch(r"\d+", driver) or len(item["code"]) < 16
        for driver, item in testers.items()
    ):
        raise ValueError(
            "Each tester needs a numeric driver ID and a strong invitation code"
        )
    if len(config["control_key"]) < 32:
        raise ValueError("Local control key too short")
    sessions_path = Path(sessions_path)
    sessions_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(sessions_path) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, driver TEXT, invitation_hash TEXT, created REAL)"
        )
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    attempts = deque()
    calls = {driver: deque() for driver in testers}

    def admitted_token(value):
        kind, _, token = value.partition(" ")
        if kind.lower() != "bearer" or not token or len(token) > 256:
            return None
        with sqlite3.connect(sessions_path) as db:
            row = db.execute(
                "SELECT driver,invitation_hash FROM sessions WHERE token_hash=?",
                (fingerprint(token),),
            ).fetchone()
        if (
            not row
            or row[0] not in testers
            or not hmac.compare_digest(row[1], fingerprint(testers[row[0]]["code"]))
        ):
            return None
        return row[0]

    def permit(bucket, maximum):
        now = time.monotonic()
        while bucket and bucket[0] < now - 60:
            bucket.popleft()
        if len(bucket) >= maximum:
            return False
        bucket.append(now)
        return True

    def error(code, text):
        return JSONResponse(
            {"detail": text}, status_code=code, headers={"Cache-Control": "no-store"}
        )

    @app.api_route(
        "/{path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    async def proxy(path: str, request: Request, tasks: BackgroundTasks):
        path = "/" + path
        method = request.method
        if path in {"/__local/status", "/__local/stop"}:
            supplied = request.headers.get("X-Tester-Control", "")
            if (
                not request.client
                or request.client.host not in {"127.0.0.1", "::1", "testclient"}
                or not hmac.compare_digest(supplied, config["control_key"])
            ):
                return error(404, "Не найдено")
            if path.endswith("/stop") and method == "POST" and stop_callback:
                tasks.add_task(stop_callback)
                return {"stopping": True}
            if path.endswith("/status") and method == "GET":
                return {"service": "driver-ai-tester-gateway", "drivers": list(testers)}
            return error(405, "Метод не поддерживается")
        if path == "/" and method in {"GET", "HEAD"}:
            return HTMLResponse(
                """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
                <title>Driver AI · тестирование</title><body style="background:#111824;color:#eef3fa;font:18px sans-serif;padding:32px;max-width:680px;margin:auto">
                <h1>Driver AI</h1><p>Прототип помощника водителя.</p><p><a style="color:#79dfa8" href="/demo/app.apk">Скачать Android-приложение</a></p>
                <p>В приложении укажите адрес этой страницы, свой номер водителя и персональный код от организатора тестирования.</p>
                <p>Все участники видят одну симуляцию города. Заказы учебные.</p></body></html>""",
                headers={
                    "Cache-Control": "no-store",
                    "X-Robots-Tag": "noindex, nofollow",
                },
            )
        if path == "/health" and method == "GET":
            return {"status": "ok", "service": "driver-ai-tester-gateway"}
        connecting = path == "/demo/connect" and method == "POST"
        apk = path == "/demo/app.apk" and method in {"GET", "HEAD"}
        if (
            not connecting
            and not apk
            and not (method in CLIENT_ROUTES and CLIENT_ROUTES[method].fullmatch(path))
        ):
            return error(404, "Не найдено")
        if connecting:
            if not permit(attempts, 30):
                return error(429, "Слишком много попыток. Подождите минуту.")
        elif not apk:
            driver = admitted_token(request.headers.get("Authorization", ""))
            if not driver:
                return error(401, "Подключитесь с персональным кодом тестера")
            if not permit(calls[driver], 900):
                return error(429, "Слишком много запросов. Подождите минуту.")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                return error(413, "Слишком большой запрос")
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() in {"authorization", "content-type", "accept", "x-trace-id", "x-trip-order-id", "x-simulation-run-id"}
        }
        if connecting:
            try:
                data = json.loads(body)
                driver, code = data["driver_id"], data["pairing_code"]
                if not isinstance(driver, str) or not isinstance(code, str):
                    raise ValueError()
                candidate = testers.get(driver)
                expected = (
                    candidate["code"] if candidate else "invalid-invitation-placeholder"
                )
                valid = hmac.compare_digest(code.encode(), expected.encode())
            except (ValueError, KeyError, TypeError, UnicodeError):
                return error(401, "Неверный номер водителя или персональный код")
            if not valid or not candidate:
                return error(401, "Неверный номер водителя или персональный код")
            body = json.dumps(
                {"driver_id": driver, "pairing_code": config["upstream_pairing_code"]}
            ).encode()
            headers = {"Content-Type": "application/json"}
        try:
            status, result, response_headers = await asyncio.to_thread(
                transport,
                origin,
                "GET" if apk and method == "HEAD" else method,
                path,
                request.url.query,
                bytes(body),
                headers,
            )
            if connecting and status == 200:
                payload = json.loads(result)
                if payload["driver_id"] != driver or not payload.get("access_token"):
                    raise ValueError("Invalid upstream identity")
                with sqlite3.connect(sessions_path) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)",
                        (
                            fingerprint(payload["access_token"]),
                            driver,
                            fingerprint(candidate["code"]),
                            time.time(),
                        ),
                    )
                    db.execute(
                        "DELETE FROM sessions WHERE driver=? AND token_hash NOT IN (SELECT token_hash FROM sessions WHERE driver=? ORDER BY created DESC LIMIT 5)",
                        (driver, driver),
                    )
            if status >= 500:
                return error(502, "Основной сервер временно недоступен")
            return Response(
                result if method != "HEAD" else b"",
                status_code=status,
                headers={
                    **response_headers,
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except (OSError, URLError, ValueError, KeyError):
            return error(502, "Основной сервер временно недоступен")

    return app
