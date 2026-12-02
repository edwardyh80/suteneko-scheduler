"""Synchronize extracted event stages with Google Calendar."""

import base64
from datetime import date, datetime, time, timedelta
import hashlib
from html import escape
import json
import logging
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
import requests


_dynamodb = boto3.resource("dynamodb")
_ssm = boto3.client("ssm")
_logger = logging.getLogger()
_logger.setLevel(logging.INFO)
_TIME_ZONE = ZoneInfo("Asia/Tokyo")
_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
_CALENDAR_API = "https://www.googleapis.com/calendar/v3"
_PARAMETER_CACHE = {}


def _parameter(name):
    if name not in _PARAMETER_CACHE:
        value = _ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        _PARAMETER_CACHE[name] = value
    return _PARAMETER_CACHE[name]


def _calendar_session():
    key_data = json.loads(_parameter(os.environ["GOOGLE_CALENDAR_KEY_PARAMETER"]))
    credentials = service_account.Credentials.from_service_account_info(
        key_data, scopes=[_CALENDAR_SCOPE]
    )
    return AuthorizedSession(credentials)


def _calendar_url(calendar_id, event_id=None):
    url = f"{_CALENDAR_API}/calendars/{quote(calendar_id, safe='')}/events"
    if event_id:
        url += f"/{quote(event_id, safe='')}"
    return url


def _event_id(row):
    value = f"{row['event_id']}:{int(row['stage_id'])}".encode("utf-8")
    return base64.b32hexencode(hashlib.sha256(value).digest()).decode("ascii").rstrip("=").lower()


def _render_description(post):
    raw_post = post.get("raw_post") or {}
    note_tweet = raw_post.get("note_tweet")
    has_note_text = (
        isinstance(note_tweet, dict)
        and isinstance(note_tweet.get("text"), str)
        and note_tweet["text"].strip()
    )
    source = note_tweet if has_note_text else raw_post
    text = source.get("text") or ""
    entities = source.get("entities") if isinstance(source.get("entities"), dict) else {}
    if not isinstance(entities.get("urls"), list) or not entities["urls"]:
        raw_entities = raw_post.get("entities") if isinstance(raw_post.get("entities"), dict) else {}
        entities = raw_entities
    urls = entities.get("urls", []) if isinstance(entities.get("urls"), list) else []

    references = raw_post.get("referenced_tweets")
    references = references if isinstance(references, list) else []
    quoted_ids = {
        str(reference.get("id"))
        for reference in references
        if isinstance(reference, dict)
        and reference.get("type") in {"quoted", "quote_tweeted"}
        and reference.get("id")
    }
    quoted_post = post.get("quoted_post")
    if isinstance(quoted_post, dict) and quoted_post.get("id"):
        quoted_ids.add(str(quoted_post["id"]))

    substitutions = {}
    for index, item in enumerate(urls):
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        source_url = item["url"]
        expanded_url = item.get("unwound_url") or item.get("expanded_url") or source_url
        display_url = str(item.get("display_url") or "")
        url_metadata = " ".join((source_url, str(expanded_url), display_url)).casefold()
        is_media = bool(item.get("media_key")) or any(
            marker in url_metadata for marker in ("pic.x.com/", "pbs.twimg.com/", "/photo/", "/video/")
        )
        is_quoted_post = any(
            re.search(rf"/status/{re.escape(quoted_id)}(?:[/?#\s]|$)", url_metadata)
            for quoted_id in quoted_ids
        )
        if is_media or is_quoted_post:
            replacement = ""
        else:
            direct_url = str(expanded_url)
            safe_url = escape(direct_url, quote=True)
            replacement = f'<a href="{safe_url}">{escape(direct_url)}</a>'
        token = f"\u0000CALENDAR_URL_{index}\u0000"
        if source_url in text:
            text = text.replace(source_url, token, 1)
            substitutions[token] = replacement

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    rendered = escape(text, quote=False).replace("\n", "<br>")
    for token, replacement in substitutions.items():
        rendered = rendered.replace(token, replacement)
    return rendered


def _description(row, posts_table):
    source_posts = []
    post_ids = list(dict.fromkeys(str(post_id) for post_id in row.get("post_id", []) if post_id))
    for post_id in post_ids:
        post = posts_table.get_item(Key={"post_id": post_id}).get("Item")
        if post:
            source_posts.append((str(post.get("created_at") or ""), post_id, _render_description(post)))
    latest_text = max(source_posts, key=lambda item: (item[0], item[1]))[2] if source_posts else ""
    source_links = "<br><br>元ポスト：<br>" + "<br>".join(
        "<a href=\"{url}\">{url}</a>".format(
            url=escape(f"https://x.com/i/web/status/{quote(post_id, safe='')}", quote=True)
        )
        for post_id in sorted(post_ids)
    ) if post_ids else ""
    if latest_text and source_links:
        return f"{latest_text}{source_links}"
    return latest_text or source_links.removeprefix("<br><br>")


def _timed_value(event_date, clock_text):
    return _event_datetime(event_date, clock_text).isoformat(timespec="seconds")


def _event_datetime(event_date, clock_text):
    """Convert HH:mm, including Japanese 24:00–29:59 notation, to JST."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", clock_text or "")
    if not match:
        raise ValueError(f"Invalid event time: {clock_text!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 29 or minute > 59:
        raise ValueError(f"Invalid event time: {clock_text!r}")
    day_offset, hour = divmod(hour, 24)
    local_date = event_date + timedelta(days=day_offset)
    return datetime.combine(local_date, time(hour, minute), tzinfo=_TIME_ZONE)


def _event_body(row, description):
    event_date = date.fromisoformat(row["date"])
    event_time = row.get("time")
    uses_fallback_time = not (
        isinstance(event_time, str)
        and "-" in event_time
        and event_time != "TBA"
    )
    event_name = row.get("event_name") or "Event"
    summary = f"* {event_name}" if uses_fallback_time else event_name
    body = {
        "id": _event_id(row),
        "summary": summary,
        "location": row.get("venue") or "",
        "description": description,
    }

    start_dt = end_dt = None
    if isinstance(event_time, str) and "-" in event_time and event_time != "TBA":
        parts = event_time.split("-", 1)
        if len(parts) == 2 and all(len(part) == 5 and part[2] == ":" for part in parts):
            try:
                start_dt = _event_datetime(event_date, parts[0])
                end_dt = _event_datetime(event_date, parts[1])
            except ValueError:
                pass
            else:
                if end_dt <= start_dt:
                    end_dt += timedelta(days=1)
    if start_dt is not None:
        body["start"] = {"dateTime": start_dt.isoformat(timespec="seconds"), "timeZone": "Asia/Tokyo"}
        body["end"] = {"dateTime": end_dt.isoformat(timespec="seconds"), "timeZone": "Asia/Tokyo"}
        return body

    # A lone HH:mm is outside the extraction time contract (which requires a
    # range). Treat it as missing and apply the requested START/OPEN fallback.
    for candidate in (row.get("start_time"), row.get("open_time")):
        if isinstance(candidate, str) and len(candidate) == 5 and candidate[2] == ":":
            try:
                time.fromisoformat(candidate)
            except ValueError:
                continue
            start_time = candidate
            break
    if start_time:
        start_dt = _event_datetime(event_date, start_time)
        next_day_midnight = start_dt.date() + timedelta(days=1)
        body["start"] = {"dateTime": start_dt.isoformat(timespec="seconds"), "timeZone": "Asia/Tokyo"}
        body["end"] = {"dateTime": _timed_value(next_day_midnight, "00:00"), "timeZone": "Asia/Tokyo"}
    else:
        body["start"] = {"date": event_date.isoformat()}
        body["end"] = {"date": (event_date + timedelta(days=1)).isoformat()}
    return body


def _body_fingerprint(body):
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _request(session, method, calendar_id, event_id, body=None):
    response = session.request(
        method,
        _calendar_url(calendar_id, event_id if method != "POST" else None),
        params={"sendUpdates": "none"},
        json=body,
        timeout=20,
    )
    return response


def _create_or_update(session, calendar_id, event_id, body, is_insert):
    if is_insert:
        response = _request(session, "POST", calendar_id, event_id, body)
        if response.status_code < 300:
            return "created"
        if response.status_code == 409:
            # A retried stream insert can arrive after Calendar created it.
            response = _request(session, "PUT", calendar_id, event_id, body)
            if response.status_code < 300:
                return "updated"
    else:
        response = _request(session, "PUT", calendar_id, event_id, body)
        if response.status_code < 300:
            return "updated"
        if response.status_code == 404:
            response = _request(session, "POST", calendar_id, event_id, body)
            if response.status_code < 300:
                return "created"
            if response.status_code == 409:
                response = _request(session, "PUT", calendar_id, event_id, body)
                if response.status_code < 300:
                    return "updated"
    response.raise_for_status()
    raise RuntimeError(f"Unexpected Google Calendar response: {response.status_code}")


def _delete(session, calendar_id, event_id):
    response = _request(session, "DELETE", calendar_id, event_id)
    if response.status_code in (200, 204):
        return True
    if response.status_code in (404, 410):
        return False
    response.raise_for_status()
    raise RuntimeError(f"Unexpected Google Calendar delete response: {response.status_code}")


def _notify_discord(action, row):
    enabled = _parameter(os.environ["DISCORD_NOTIFICATION_ENABLED_PARAMETER"]).strip().lower()
    if enabled not in {"true", "1", "yes", "enabled"}:
        return
    webhook_url = _parameter(os.environ["DISCORD_WEBHOOK_URL_PARAMETER"])
    message = f"{action} {row.get('event_name') or 'Event'} ({row.get('date') or 'date unknown'})"
    request = Request(
        webhook_url,
        data=json.dumps({"content": message}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "SutenekoScheduler/1.0"},
        method="POST",
    )
    with urlopen(request, timeout=4) as response:
        if response.status >= 300:
            raise RuntimeError(f"Discord webhook returned HTTP {response.status}")


def _notify_discord_best_effort(action, row):
    try:
        _notify_discord(action, row)
    except Exception:
        _logger.exception("Calendar Discord notification failed: %s", action)


def _rows_for_post(events_table, post_id):
    response = events_table.scan(FilterExpression=Attr("post_id").contains(post_id))
    rows = response.get("Items", [])
    while "LastEvaluatedKey" in response:
        response = events_table.scan(
            FilterExpression=Attr("post_id").contains(post_id),
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        rows.extend(response.get("Items", []))
    return rows


def _mark_processed_if_synced(post_id, events_table, posts_table):
    post = posts_table.get_item(Key={"post_id": post_id}).get("Item")
    if not post or post.get("status") not in {"extracted", "processed"}:
        return
    rows = _rows_for_post(events_table, post_id)
    for row in rows:
        if row.get("pending_review"):
            return
        row_description = _description(row, posts_table)
        expected = _body_fingerprint(_event_body(row, row_description))
        if row.get("calendar_sync_fingerprint") != expected:
            return
    posts_table.update_item(
        Key={"post_id": post_id},
        UpdateExpression="SET #status = :processed, failed = :failed REMOVE pending_review",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":processed": "processed", ":failed": False},
    )


def _mark_failed(post_ids, posts_table):
    for post_id in set(post_ids):
        try:
            posts_table.update_item(
                Key={"post_id": post_id},
                UpdateExpression="SET failed = :failed REMOVE pending_review",
                ExpressionAttributeValues={":failed": True},
            )
        except Exception:
            _logger.exception("Could not mark calendar sync failure: %s", post_id)


def _process_event_row(record, events_table, posts_table, session, calendar_id):
    event_name = record.get("eventName")
    if event_name not in {"INSERT", "MODIFY", "REMOVE"}:
        return
    image = record.get("dynamodb", {})
    current = image.get("NewImage") if event_name != "REMOVE" else image.get("OldImage")
    if not current:
        return
    row = _dynamodb_type_map(current)
    post_ids = row.get("post_id", [])
    event_id = _event_id(row)
    if event_name == "REMOVE":
        deleted = _delete(session, calendar_id, event_id)
        if deleted:
            _notify_discord_best_effort("🗑️ Calendar event deleted:", row)
        for post_id in post_ids:
            _mark_processed_if_synced(post_id, events_table, posts_table)
        return

    if row.get("pending_review"):
        return

    description = _description(row, posts_table)
    body = _event_body(row, description)
    fingerprint = _body_fingerprint(body)
    if row.get("calendar_sync_fingerprint") == fingerprint:
        for post_id in post_ids:
            _mark_processed_if_synced(post_id, events_table, posts_table)
        return

    action = _create_or_update(session, calendar_id, event_id, body, event_name == "INSERT")
    events_table.update_item(
        Key={"event_id": row["event_id"], "stage_id": row["stage_id"]},
        UpdateExpression="SET calendar_sync_fingerprint = :fingerprint",
        ExpressionAttributeValues={":fingerprint": fingerprint},
    )
    label = "📅 Calendar event created:" if action == "created" else "🔄 Calendar event updated:"
    _notify_discord_best_effort(label, row)
    for post_id in post_ids:
        _mark_processed_if_synced(post_id, events_table, posts_table)


def _dynamodb_type_map(value):
    """Deserialize the stream image for values used by this integration."""
    if not isinstance(value, dict):
        return value
    if "S" in value:
        return value["S"]
    if "N" in value:
        number = value["N"]
        return int(number) if number.isdigit() else float(number)
    if "BOOL" in value:
        return value["BOOL"]
    if "NULL" in value:
        return None
    if "L" in value:
        return [_dynamodb_type_map(item) for item in value["L"]]
    if "M" in value:
        return {key: _dynamodb_type_map(item) for key, item in value["M"].items()}
    return {key: _dynamodb_type_map(item) for key, item in value.items()}


def handler(event, context):
    events_table = _dynamodb.Table(os.environ["EVENTS_TABLE_NAME"])
    posts_table = _dynamodb.Table(os.environ["POSTS_TABLE_NAME"])
    calendar_id = _parameter(os.environ["GOOGLE_CALENDAR_ID_PARAMETER"])
    session = _calendar_session()

    for record in event.get("Records", []):
        stream = record.get("dynamodb", {})
        new_image = stream.get("NewImage", {})
        old_image = stream.get("OldImage", {})
        if new_image.get("event_id") or old_image.get("event_id"):
            candidate = new_image or old_image
            post_ids = _dynamodb_type_map(candidate.get("post_id", {"L": []}))
            try:
                _process_event_row(record, events_table, posts_table, session, calendar_id)
            except Exception:
                _mark_failed(post_ids, posts_table)
                _logger.exception("Calendar event synchronization failed")
                raise
        else:
            post_id = _dynamodb_type_map(new_image.get("post_id"))
            if post_id:
                _mark_processed_if_synced(post_id, events_table, posts_table)

    return {"statusCode": 200}
