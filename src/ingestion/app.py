"""X Activity API webhook receiver.

The webhook secret and Discord configuration are read from Parameter Store at
runtime. X must deliver ``post.create`` events to this Function URL. The handler
implements X's CRC and HMAC signature checks before processing POST requests.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import boto3
from botocore.exceptions import ClientError


_ssm = boto3.client("ssm")
_dynamodb = boto3.resource("dynamodb")
_parameter_cache = {}
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _parameter(name):
    if name not in _parameter_cache:
        response = _ssm.get_parameter(Name=name, WithDecryption=True)
        _parameter_cache[name] = response["Parameter"]["Value"]
    return _parameter_cache[name]


def _response(status_code, body=None):
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body or {}),
    }


def _headers(event):
    return {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}


def _request_id(event, context):
    request_context = event.get("requestContext") or {}
    return getattr(context, "aws_request_id", None) or request_context.get("requestId") or "unknown"


def _method(event):
    return (
        event.get("requestContext", {}).get("http", {}).get("method")
        or event.get("httpMethod")
        or ""
    ).upper()


def _body_bytes(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def _webhook_secrets():
    secrets = []
    for env_name in (
        "X_OAUTH2_CLIENT_SECRET_PARAMETER",
        "X_OAUTH1_CONSUMER_KEY_SECRET_PARAMETER",
    ):
        parameter_name = os.environ.get(env_name)
        if parameter_name:
            try:
                value = _parameter(parameter_name)
                if value and value not in secrets:
                    secrets.append(value)
            except ClientError:
                # Permit OAuth 1-only or OAuth 2-only setup; signature checks
                # below reject the request if no configured secret matches.
                continue
    return secrets


def _signature(secret, body):
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return "sha256=" + base64.b64encode(digest).decode("ascii")


def _valid_signature(headers, body):
    candidates = (
        headers.get("x-twitter-webhooks-signature-oauth2"),
        headers.get("x-twitter-webhooks-signature"),
    )
    provided = [candidate for candidate in candidates if candidate]
    if not provided:
        return False
    for secret in _webhook_secrets():
        expected = _signature(secret, body)
        if any(hmac.compare_digest(expected, candidate) for candidate in provided):
            return True
    return False


def _crc_response(event):
    query = event.get("queryStringParameters") or {}
    crc_token = query.get("crc_token")
    if not crc_token:
        return _response(400, {"message": "Missing crc_token"})
    secrets = _webhook_secrets()
    if not secrets:
        return _response(503, {"message": "Webhook secret is not configured"})
    # X computes CRC with the same app secret used to sign its webhook POSTs.
    return _response(200, {"response_token": _signature(secrets[0], crc_token.encode("utf-8"))})


def _post_from_event(envelope):
    """Return (post payload, envelope data, event type) for an XAA event."""
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else envelope
    event_type = data.get("event_type") or envelope.get("event_type")
    post = data.get("payload") or data.get("post") or envelope.get("post")
    if not isinstance(post, dict):
        return None, data, event_type
    return post, data, event_type


def _is_repost(post):
    refs = post.get("referenced_tweets") or []
    return any(ref.get("type") in ("retweeted", "reposted") for ref in refs if isinstance(ref, dict))


def _is_reply(post):
    refs = post.get("referenced_tweets") or []
    return bool(post.get("in_reply_to_tweet_id")) or any(
        ref.get("type") == "replied_to" for ref in refs if isinstance(ref, dict)
    )


def _quoted_post(post, data):
    refs = post.get("referenced_tweets") or []
    quoted_ids = [
        ref.get("id") for ref in refs
        if isinstance(ref, dict) and ref.get("type") in ("quoted", "quote_tweeted")
    ]
    includes = data.get("includes") or {}
    included_posts = includes.get("tweets") or includes.get("posts") or []
    for included in included_posts:
        if isinstance(included, dict) and included.get("id") in quoted_ids:
            return included
    # Some XAA event payloads include the quoted object directly.
    direct_quote = post.get("quoted_post") or post.get("quoted_tweet")
    if isinstance(direct_quote, dict):
        return direct_quote
    return None


def _send_discord(post_id, post):
    enabled_name = os.environ["DISCORD_NOTIFICATION_ENABLED_PARAMETER"]
    enabled = _parameter(enabled_name).strip().lower() in {"true", "1", "yes", "enabled"}
    if not enabled:
        return
    webhook_url = _parameter(os.environ["DISCORD_WEBHOOK_URL_PARAMETER"])
    link = f"https://x.com/i/web/status/{post_id}"
    content = f"📥 Ingestion complete: {link}"
    payload = json.dumps({"content": content}).encode("utf-8")
    request = Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "SutenekoScheduler/1.0"},
        method="POST",
    )
    with urlopen(request, timeout=4) as response:
        if response.status >= 300:
            raise RuntimeError(f"Discord webhook returned HTTP {response.status}")


def _persist_post(post, quoted_post):
    post_id = str(post.get("id") or "")
    if not post_id:
        raise ValueError("X post payload is missing id")
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    table = _dynamodb.Table(os.environ["POSTS_TABLE_NAME"])
    item = {
        "post_id": post_id,
        "raw_post": post,
        "quoted_post": quoted_post,
        "created_at": post.get("created_at"),
        "ingested_at": now,
        "status": "ingested",
        "failed": False,
    }
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(post_id)")
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def handler(event, context):
    method = _method(event)
    headers = _headers(event)
    request_id = _request_id(event, context)
    logger.info(
        "Webhook request received: %s",
        json.dumps({
            "request_id": request_id,
            "method": method,
            "path": event.get("rawPath") or event.get("path"),
            "content_length": headers.get("content-length"),
            "content_type": headers.get("content-type"),
            "has_crc_token": bool((event.get("queryStringParameters") or {}).get("crc_token")),
            "has_signature": bool(
                headers.get("x-twitter-webhooks-signature-oauth2")
                or headers.get("x-twitter-webhooks-signature")
            ),
        }, separators=(",", ":")),
    )
    if method == "GET":
        response = _crc_response(event)
        logger.info("Webhook CRC request completed: %s", json.dumps({"request_id": request_id, "status_code": response["statusCode"]}))
        return response
    if method != "POST":
        logger.warning("Webhook request rejected: %s", json.dumps({"request_id": request_id, "reason": "method_not_allowed"}))
        return _response(405, {"message": "Method not allowed"})

    body = _body_bytes(event)
    if not _valid_signature(headers, body):
        logger.warning("Webhook signature rejected: %s", json.dumps({"request_id": request_id, "body_bytes": len(body)}))
        return _response(401, {"message": "Invalid webhook signature"})

    try:
        envelope = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("Webhook JSON rejected: %s", json.dumps({"request_id": request_id, "body_bytes": len(body)}))
        return _response(400, {"message": "Invalid JSON body"})

    post, data, event_type = _post_from_event(envelope)
    logger.info(
        "Webhook event parsed: %s",
        json.dumps({
            "request_id": request_id,
            "event_type": event_type,
            "post_id": str(post.get("id")) if post and post.get("id") is not None else None,
            "has_post": post is not None,
            "is_repost": _is_repost(post) if post else None,
            "is_reply": _is_reply(post) if post else None,
        }, separators=(",", ":")),
    )
    if not post or event_type not in {"post.create", "post.quote.create"}:
        # Acknowledge valid but irrelevant X events without storing them.
        logger.info("Webhook event ignored: %s", json.dumps({"request_id": request_id, "reason": "unsupported_event"}))
        return _response(200, {"message": "Event ignored"})
    if _is_repost(post) or _is_reply(post):
        logger.info("Webhook post filtered: %s", json.dumps({"request_id": request_id, "post_id": post.get("id"), "reason": "reply_or_repost"}))
        return _response(200, {"message": "Repost or reply ignored"})

    try:
        inserted = _persist_post(post, _quoted_post(post, data))
        logger.info("Webhook post persisted: %s", json.dumps({"request_id": request_id, "post_id": str(post.get("id")), "inserted": inserted}))
        if inserted:
            try:
                _send_discord(str(post.get("id", "")), post)
                logger.info("Discord notification sent: %s", json.dumps({"request_id": request_id, "post_id": str(post.get("id"))}))
            except (ClientError, HTTPError, URLError, TimeoutError, RuntimeError):
                # Notification is best effort; ingestion remains successful.
                logger.exception("Discord notification failed: %s", json.dumps({"request_id": request_id, "post_id": str(post.get("id"))}))
    except (ClientError, HTTPError, URLError, TimeoutError, RuntimeError, ValueError) as exc:
        # Do not log request bodies, exception text, headers, or parameter values.
        logger.error("Webhook processing failed: %s", json.dumps({"request_id": request_id, "error_type": type(exc).__name__}))
        return _response(500, {"message": "Ingestion failed; retry later"})

    logger.info("Webhook request completed: %s", json.dumps({"request_id": request_id, "status_code": 200}))
    return _response(200, {"message": "Event accepted"})
