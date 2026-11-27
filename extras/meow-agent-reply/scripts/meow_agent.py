#!/usr/bin/env python3
"""MeoW HTTPS transport and reply classification for the shared receiver."""

import json
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

PUSH = "https://api.chuckfang.com"
MANAGE = "https://api.chuckfang.com:12500"
KEY = re.compile(r"mw_[A-Za-z0-9_-]{22}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(NoRedirect())


def post(url, key, body):
    request = Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        response = HTTP.open(request, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        raw = response.read(65537)
        data = None
        if len(raw) <= 65536 and raw:
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError):
                pass
        return response.code, response.headers, data if isinstance(data, dict) else {}


def result_for(action, status, headers, data):
    if status == 401:
        return {"result": "unauthorized", "status": status}, 1
    if status == 403 or (action == "notify" and data.get("status") == 403):
        return {"result": "forbidden", "status": 403}, 1
    if status == 429 or data.get("status") == 429:
        try:
            seconds = max(1, int(headers.get("Retry-After", "60")))
        except ValueError:
            seconds = 60
        return {"result": "rate_limited", "status": 429, "retryAfter": seconds}, 0

    if action == "notify" and status == 200 and data.get("data") is True:
        enabled = headers.get("X-MeoW-Reply-Enabled", "").lower() == "true"
        return {"result": "reply_enabled" if enabled else "ordinary", "status": status}, 0

    if action in ("pull", "close") and status == 410:
        return {"result": "closed", "status": status}, 0
    if status == 204 and action in ("pull", "close"):
        return {"result": "empty" if action == "pull" else "closed", "status": status}, 0
    if action == "pull" and status == 200:
        message_id, text, expires = data.get("messageId"), data.get("text"), data.get("expiresAt")
        if (
            isinstance(message_id, str)
            and message_id
            and isinstance(text, str)
            and text
            and type(expires) is int
        ):
            return {"result": "message", "messageId": message_id, "text": text, "expiresAt": expires}, 0
        return {"result": "unconfirmed", "status": status}, 1

    result = {"result": "error", "status": status}
    if type(data.get("status")) is int:
        result["businessStatus"] = data["status"]
    return result, 1
