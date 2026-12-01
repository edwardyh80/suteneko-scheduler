"""Classify newly ingested X posts with Amazon Bedrock."""

import json
import logging
import os
from urllib.request import Request, urlopen

import boto3
from botocore.exceptions import ClientError


_bedrock = boto3.client("bedrock-runtime")
_ssm = boto3.client("ssm")
_dynamodb = boto3.resource("dynamodb")
_logger = logging.getLogger()
_logger.setLevel(logging.INFO)


_SYSTEM_PROMPT = """You classify Japanese social posts about SUTENEKO events.
Analyze only the supplied original post text. Ignore quoted post content.

An event must contain all four required elements in the original post:
(1) a date, (2) a venue, (3) an event name, and (4) a time or an explicit TBA
statement. If any element is missing, the post is not an event. Do not infer
missing details or treat event-like wording alone as sufficient. Fee and
ticket purchase details are useful signals but are not required.

Strong event signals include 本日の#すてキャ, 本日のすてキャ,
明日の#すてキャ, 明日のすてキャ, 次回の#すてキャ, 次回のすてキャ,
イベント情報, and similar wording. Strong non-event signals include
グッズ情報 and ありがとう or similar thank-you messages. Treat these as
signals, not absolute rules.

For qualifying events, use event_type "live" if any live performance is part
of the event, even if it also includes other activities. Otherwise use
"other". Non-live examples include オフ会, チェキ会, 撮影会, and
カフェイベント. OPEN/START, performance, 特典会, and 入場特典 information
can help identify live events; a detailed timetable or entry benefit is not
required. Emoji such as 📅, 🎪, 📍, ⏰, 🎤, 📸, 🎁, 🎫, and 🎟️ are hints only.

A post may describe multiple events; if any includes a live performance,
classify the post as live.

If you cannot confidently determine whether the post qualifies as an event, or
cannot confidently distinguish live from other for a qualifying event, abstain
and set needs_review to true and event_type to null. Explain the uncertainty
and include available evidence in details. For a clear non-event, set
needs_review to false and event_type to null. For a clear event, set
needs_review to false and event_type to live or other.

When event_type is live or other, include exact verbatim text spans from the
post for all four required elements in details.evidence using keys date,
venue, event_name, and time_or_tba. If you cannot quote all four elements,
do not label it an event; set needs_review true if genuinely uncertain.

Return only valid JSON with this shape:
{"event_type": null|"live"|"other", "needs_review": true|false, "details": {"reason": "...", "evidence": {"date": "...", "venue": "...", "event_name": "...", "time_or_tba": "..."}}}"""


def _classify(text):
    response = _bedrock.converse(
        modelId=os.environ["BEDROCK_MODEL_ID"],
        system=[{"text": _SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": text}]}],
        inferenceConfig={"temperature": 0, "maxTokens": 700},
    )
    output = response["output"]["message"]["content"][0]["text"].strip()
    if output.startswith("```"):
        output = output.split("\n", 1)[1] if "\n" in output else output
        if output.rstrip().endswith("```"):
            output = output.rstrip()[:-3].rstrip()
    result = json.loads(output)
    event_type = result.get("event_type")
    if event_type not in (None, "live", "other"):
        raise ValueError("Bedrock returned an invalid event_type")
    needs_review = result.get("needs_review")
    if not isinstance(needs_review, bool):
        raise ValueError("Bedrock returned invalid needs_review")
    details = result.get("details")
    if not isinstance(details, dict):
        raise ValueError("Bedrock returned invalid details")
    evidence = details.get("evidence") if isinstance(details.get("evidence"), dict) else {}
    required_evidence = ("date", "venue", "event_name", "time_or_tba")
    evidence_is_verifiable = all(
        isinstance(evidence.get(field), str)
        and evidence[field].strip()
        and evidence[field] in text
        for field in required_evidence
    )
    if event_type is not None and (needs_review or not evidence_is_verifiable):
        # Never accept an event label without all required details quoted from
        # the original post. Send contradictory or unsupported cases for review.
        event_type = None
        needs_review = True
        result["event_type"] = None
        result["needs_review"] = True
        reason = details.get("reason", "")
        details["reason"] = (reason + " Required event details could not all be verified verbatim; review is needed.").strip()
    return event_type, result, needs_review


def _parameter(name):
    response = _ssm.get_parameter(Name=name, WithDecryption=True)
    return response["Parameter"]["Value"]


def _notify_discord(post_id, event_type, status):
    enabled_name = os.environ["DISCORD_NOTIFICATION_ENABLED_PARAMETER"]
    enabled = _parameter(enabled_name).strip().lower() in {"true", "1", "yes", "enabled"}
    if not enabled:
        return

    webhook_url = _parameter(os.environ["DISCORD_WEBHOOK_URL_PARAMETER"])
    link = f"<https://x.com/i/web/status/{post_id}>"
    if status == "pending_review":
        message = f"🔎 Classification needs review: {link}"
    else:
        if event_type == "live":
            message = f"🏷️ Classification complete — live: {link}"
        elif event_type == "other":
            message = f"🏷️ Classification complete — other event: {link}"
        else:
            message = f"🏷️ Classification complete — non-event: {link}"
    payload = json.dumps({"content": message}).encode("utf-8")
    request = Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "SutenekoScheduler/1.0"},
        method="POST",
    )
    with urlopen(request, timeout=4) as response:
        if response.status >= 300:
            raise RuntimeError(f"Discord webhook returned HTTP {response.status}")


def handler(event, context):
    table = _dynamodb.Table(os.environ["CLASSIFICATIONS_TABLE_NAME"])
    posts_table = _dynamodb.Table(os.environ["POSTS_TABLE_NAME"])
    for record in event.get("Records", []):
        if record.get("eventName") != "INSERT":
            continue
        image = record.get("dynamodb", {}).get("NewImage", {})
        post_id = image.get("post_id", {}).get("S")
        raw_post = image.get("raw_post", {}).get("M", {})
        post_text = raw_post.get("text", {}).get("S")
        if not post_id or not post_text:
            _logger.warning("Skipping stream record missing post ID or original text")
            continue

        try:
            event_type, details, needs_review = _classify(post_text)
            table.put_item(Item={
                "post_id": post_id,
                "event_type": event_type,
                "details": details,
            })
            status = "pending_review" if needs_review else "classified"
            posts_table.update_item(
                Key={"post_id": post_id},
                UpdateExpression="SET #status = :status",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":status": status},
            )
            _logger.info("Post classification completed: %s", json.dumps({"post_id": post_id, "event_type": event_type, "status": status}))
            try:
                _notify_discord(post_id, event_type, status)
            except (ClientError, OSError, TimeoutError, RuntimeError):
                _logger.exception("Classification Discord notification failed: %s", json.dumps({"post_id": post_id, "status": status}))
        except Exception:
            posts_table.update_item(
                Key={"post_id": post_id},
                UpdateExpression="SET #status = :status",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":status": "failed"},
            )
            _logger.exception("Post classification failed: %s", json.dumps({"post_id": post_id}))
            raise

    return {"statusCode": 200}
