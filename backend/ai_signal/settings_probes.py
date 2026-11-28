"""Authentication probes use provider APIs without generating AI usage."""
import json

import httpx

from .collection_http import Budget, CollectionError, request_bounded
from .github_collection import github_headers, quota_delay
from .news_collection import MAX_FEED_BYTES, decode_feed
from .feed_http import fetch_feed


def probe_feed(url):
    try:
        status, _, body = fetch_feed(url, Budget(9), max_bytes=MAX_FEED_BYTES)
        if status != 200:
            return "unavailable"
    except CollectionError:
        return "unavailable"
    try:
        return "ok" if decode_feed(body).entries else "empty"
    except CollectionError:
        return "format"


def probe_credential(service, value):
    github = service == "github"
    if github:
        route = "/user" if value else "/repos/octocat/Hello-World"
        url = "https://api.github.com" + route
        headers = github_headers(value)
    else:
        url = "https://api.deepseek.com/models"
        headers = {"Authorization": f"Bearer {value}"}
    try:
        with httpx.Client(follow_redirects=False) as client:
            status, response_headers, body = request_bounded(
                client, "GET", url, Budget(10), headers=headers, max_bytes=1024 * 1024, timeout=8)
        if status == 429 or (github and quota_delay(status, response_headers, body) is not None):
            return "rate_limit"
        if status in (401, 403):
            return "auth"
        if status != 200:
            return "unavailable"
        data = json.loads(body)
        if not isinstance(data, dict):
            return "invalid_response"
        if github:
            field = "login" if value else "full_name"
            valid = isinstance(data.get(field), str) and bool(data[field])
        else:
            models = data.get("data")
            valid = isinstance(models, list) and all(
                isinstance(item, dict) and isinstance(item.get("id"), str) for item in models)
        return "ok" if valid else "invalid_response"
    except (httpx.HTTPError, CollectionError):
        return "unavailable"
    except (ValueError, RecursionError):
        return "invalid_response"
