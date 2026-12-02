"""Classify newly ingested X posts with Amazon Bedrock."""

import json
import logging
import os
import re
import unicodedata
from datetime import date
from html import unescape
from urllib.request import Request, urlopen

import boto3
from botocore.exceptions import ClientError


_bedrock = boto3.client("bedrock-runtime")
_ssm = boto3.client("ssm")
_dynamodb = boto3.resource("dynamodb")
_logger = logging.getLogger()
_logger.setLevel(logging.INFO)

_THANK_YOU_RE = re.compile(
    r"ありがとうございました"
)
_DATE_PATTERNS = (
    re.compile(r"(?<!\d)(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"),
    re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日"),
    re.compile(r"(?<!\d)(20\d{2})-(\d{1,2})-(\d{1,2})(?!\d)"),
    re.compile(r"(?<!\d)(\d{1,2})\s*/\s*(\d{1,2})(?!\d)"),
)
_TIME_OR_TBA_RE = re.compile(
    r"(?:(?<!\d)\d{1,2}:\d{2}(?!\d)|(?<!\d)\d{1,2}\s*時(?:\s*\d{1,2}\s*分)?|"
    r"\bTBA\b|未定|後日(?:発表|公開|解禁))",
    re.IGNORECASE,
)


_SYSTEM_PROMPT = """Classify the supplied original Japanese SUTENEKO post. Ignore quoted
post content. Do not infer details absent from the post.

A post is an event only when its own text supports all four: (1) explicit
numeric calendar date, (2) venue, (3) event name, and (4) clock time or explicit
TBA. Relative dates (明日, 明後日, 来週, 今週末, etc.) do not count. Each item
must be verifiable in the source; copy venue exactly, including punctuation and
Japanese brackets/quotes. Do not paraphrase or guess. Fee or ticket-purchase
information is useful but not required. Missing/uncertain required details mean
non_event with needs_review=false; do not abstain. Use needs_review=true and
null event_type only if all four exist but live/other or another genuine point
is ambiguous.

Classify qualifying events as live if any live performance is part of them,
otherwise other. OPEN/START is strong live evidence, especially with performers.
A birthday 生誕祭 can be live even without the word ライブ. Choose other despite
OPEN/START only when clearly non-live (e.g. オフ会, チェキ会, 撮影会, カフェ
イベント). Distinguish event schedules from ticket sales, reception, and
meet-up times. Performance, 特典会, and 入場特典 details can support live
classification but are not required. If any event in the post includes a live
performance, classify the post as live.

An event-day session timetable is valid time evidence even without OPEN/START.
Count clock times on lines under タイムテーブル—including numbered sessions
or slots such as 1部 12:00〜12:45 and 1枠目 12:00~—as event times; do not
confuse them with ticket-sale or reception times. With an explicit event date,
title, venue, and session timetable, classify a 撮影会 or チェキ会 as other
unless an actual live performance is also scheduled.

Strong announcement hints include 本日の#すてキャ, 本日のすてキャ, 明日の
#すてキャ, 明日のすてキャ, 次回の#すてキャ, 次回のすてキャ, イベント情報
and similar wording; these do not replace the four required elements. A post
containing ありがとうございました is always non_event, even if it also gives
event details. The word ありがとう alone, especially inside a title, benefit,
or product name, does not make a post a thank-you post. グッズ情報 is a non-event
hint. Emoji are hints only:
📅 date; 🎪/📍 venue; ⏰ time;
🎤 performance; 📸 M&G; 🎁 benefit; 🎫 fee; 🎟️ ticket.

For live/other, return exact, non-empty source evidence for date, venue,
event_name, and time_or_tba. Date evidence must contain a numeric calendar date
(e.g. 12月6日, 2026年12月6日, 2026-12-06, 12/6); relative dates do not count.
time_or_tba must be one short contiguous source substring with a clock time or
explicit TBA; do not combine separate lines. If schedules list OPEN/START, use
the schedule with the earliest OPEN, or earliest START when no OPEN is given.

Return only valid JSON:
{"event_type":null|"non_event"|"live"|"other","needs_review":true|false,"details":{"reason":"...","evidence":{"date":"...","venue":"...","event_name":"...","time_or_tba":"..."}}}"""


def _classify(text):
    normalized_text = unicodedata.normalize("NFKC", unescape(text))
    if _THANK_YOU_RE.search(normalized_text):
        result = {
            "event_type": "non_event",
            "needs_review": False,
            "details": {
                "reason": "Thank-you posts are always excluded, regardless of event details mentioned.",
                "evidence": {},
            },
        }
        return "non_event", result, False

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
    if event_type not in (None, "non_event", "live", "other"):
        raise ValueError("Bedrock returned an invalid event_type")
    needs_review = result.get("needs_review")
    if not isinstance(needs_review, bool):
        raise ValueError("Bedrock returned invalid needs_review")
    details = result.get("details")
    if not isinstance(details, dict):
        raise ValueError("Bedrock returned invalid details")
    evidence = details.get("evidence") if isinstance(details.get("evidence"), dict) else {}
    event_name = evidence.get("event_name")
    if not isinstance(event_name, str) or not event_name or not _evidence_in_text(event_name, text):
        source_title = _adjacent_title_evidence(text)
        if source_title:
            # Restore the exact multiline source title when Bedrock changes
            # punctuation or quote style in its event-name evidence.
            evidence["event_name"] = source_title
            details["evidence"] = evidence
            reason = details.get("reason", "")
            details["reason"] = (reason + " Event name restored from the exact adjacent-line title in the post.").strip()
        else:
            bracketed_names = list(dict.fromkeys(re.findall(r"『([^』]+)』", text)))
            if len(bracketed_names) == 1:
                evidence["event_name"] = bracketed_names[0]
                details["evidence"] = evidence
                reason = details.get("reason", "")
                details["reason"] = (reason + " Event name copied exactly from the post's unique 『...』 title.").strip()
    venue = evidence.get("venue")
    if isinstance(venue, str) and venue and not _evidence_in_text(venue, text):
        source_venue = _source_venue_evidence(text, venue)
        if source_venue:
            evidence["venue"] = source_venue
            details["evidence"] = evidence
            reason = details.get("reason", "")
            details["reason"] = (reason + " Venue evidence punctuation restored from the exact source venue line.").strip()
    required_evidence = ("date", "venue", "event_name", "time_or_tba")
    evidence_is_verifiable = all(
        isinstance(evidence.get(field), str)
        and evidence[field].strip()
        and _evidence_in_text(evidence[field], text)
        for field in required_evidence
    )
    date_is_explicit = (
        isinstance(evidence.get("date"), str)
        and _evidence_in_text(evidence["date"], text)
        and _has_explicit_calendar_date(evidence["date"])
    )
    time_is_explicit = (
        isinstance(evidence.get("time_or_tba"), str)
        and _evidence_in_text(evidence["time_or_tba"], text)
        and bool(_TIME_OR_TBA_RE.search(unicodedata.normalize("NFKC", evidence["time_or_tba"])))
    )
    if event_type in ("live", "other") and (
        needs_review or not evidence_is_verifiable or not date_is_explicit or not time_is_explicit
    ):
        event_type = "non_event"
        needs_review = False
        result["event_type"] = "non_event"
        result["needs_review"] = False
        reason = details.get("reason", "")
        details["reason"] = (reason + " One or more required event details are missing or could not be verified in the original post; classified as a non-event.").strip()
    elif event_type == "non_event" and needs_review:
        event_type = None
        result["event_type"] = None
    elif event_type is None and not needs_review:
        # Null is reserved for an unclassifiable result, never a clear non-event.
        needs_review = True
        result["needs_review"] = True
        reason = details.get("reason", "")
        details["reason"] = (reason + " No definitive classification was returned; review is needed.").strip()
    timetable_evidence = _event_timetable_time_evidence(text)
    if (
        event_type == "non_event"
        and not needs_review
        and date_is_explicit
        and isinstance(evidence.get("date"), str)
        and isinstance(evidence.get("event_name"), str)
        and isinstance(evidence.get("venue"), str)
        and _evidence_in_text(evidence["event_name"], text)
        and _event_date_is_adjacent_to_title(text, evidence["date"], evidence["event_name"])
        and _source_venue_evidence(text, evidence["venue"])
        and timetable_evidence
        and _is_non_live_session_event(text)
    ):
        evidence["time_or_tba"] = timetable_evidence
        details["evidence"] = evidence
        event_type = "live" if _has_explicit_performance_schedule(text) else "other"
        needs_review = False
        result["event_type"] = event_type
        result["needs_review"] = False
        reason = details.get("reason", "")
        details["reason"] = (
            reason
            + " Reclassified from a verified event-day session timetable; "
            + "ticket-sale times were not used as event-time evidence."
        ).strip()
        evidence_is_verifiable = all(
            isinstance(evidence.get(field), str)
            and evidence[field].strip()
            and _evidence_in_text(evidence[field], text)
            for field in required_evidence
        )
        time_is_explicit = True
    announcement_date, announcement_title = _source_event_date_title(text)
    announcement_venue = _source_labeled_venue(text)
    announcement_time = _source_open_start_or_performance_line(text)
    if (
        event_type == "non_event"
        and not needs_review
        and _has_event_announcement_cue(text)
        and announcement_date
        and announcement_title
        and announcement_venue
        and announcement_time
        and (_has_strong_live_signals(text) or _has_explicit_performance_schedule(text))
    ):
        evidence.update({
            "date": announcement_date,
            "venue": announcement_venue,
            "event_name": announcement_title,
            "time_or_tba": announcement_time,
        })
        details["evidence"] = evidence
        event_type = "live"
        needs_review = False
        result["event_type"] = "live"
        result["needs_review"] = False
        reason = details.get("reason", "")
        details["reason"] = (
            reason
            + " Reclassified as live from an explicit event announcement with "
            + "source-backed date, title, venue, and performance schedule."
        ).strip()
        evidence_is_verifiable = True
        date_is_explicit = True
        time_is_explicit = True
    if (
        event_type in ("other", "non_event")
        and evidence_is_verifiable
        and date_is_explicit
        and time_is_explicit
        and _has_strong_live_signals(text)
    ):
        event_type = "live"
        needs_review = False
        result["event_type"] = "live"
        result["needs_review"] = False
        reason = details.get("reason", "")
        details["reason"] = (reason + " Classified as live because the post has an explicit event schedule and live-performance signals.").strip()
    return event_type, result, needs_review


def _adjacent_title_evidence(text):
    """Return an exact two-line title when an event name precedes 『...』."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.search(r"『[^』]+』", line)
        if not match:
            continue
        previous_index = index - 1
        while previous_index >= 0 and not lines[previous_index].strip():
            previous_index -= 1
        if previous_index < 0 or previous_index != index - 1:
            continue
        preceding = lines[previous_index].strip()
        # A numeric date immediately above a bracketed title is event-date
        # evidence, not a line of the title.
        if _has_explicit_calendar_date(preceding):
            continue
        bracketed_title = match.group(0)
        candidate = f"{preceding}\n{bracketed_title}"
        if _evidence_in_text(candidate, text):
            return candidate
    return None


def _venue_match_key(value):
    normalized = unicodedata.normalize("NFKC", value)
    quote_and_bracket_marks = set("'\"`“”‘’『』「」()（）[]［］【】〈〉《》")
    return "".join(
        char.casefold()
        for char in normalized
        if not char.isspace() and char not in quote_and_bracket_marks
    )


def _source_venue_evidence(text, reported_venue):
    """Recover exact venue text only from a labeled venue source line."""
    reported_key = _venue_match_key(reported_venue)
    if not reported_key:
        return None
    for line in text.splitlines():
        match = re.search(r"[🎪📍]\s*(.+?)\s*$", line)
        if not match:
            continue
        source_venue = match.group(1).strip()
        if source_venue and _venue_match_key(source_venue) == reported_key:
            return source_venue
    return None


def _source_labeled_venue(text):
    """Return the first exact venue span explicitly marked 🎪 or 📍."""
    for line in text.splitlines():
        match = re.search(r"[🎪📍]\s*(.+?)\s*$", line)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return None


def _source_event_date_title(text):
    """Return an exact numeric date and bracketed title on adjacent lines."""
    lines = text.splitlines()
    title_pattern = re.compile(r"『[^』]+』|「[^」]+」|【[^】]+】|\[[^\]]+\]")
    for index, line in enumerate(lines):
        date_match = None
        for pattern in _DATE_PATTERNS:
            candidate = pattern.search(line)
            if candidate and _has_explicit_calendar_date(candidate.group(0)):
                date_match = candidate
                break
        if date_match is None:
            continue
        remainder = line[:date_match.start()] + line[date_match.end():]
        remainder = re.sub(r"[（(][月火水木金土日](?:曜日)?[）)]", "", remainder)
        if remainder.strip():
            continue
        title_index = index + 1
        while title_index < len(lines) and not lines[title_index].strip():
            title_index += 1
        if title_index >= len(lines):
            continue
        title_match = title_pattern.search(lines[title_index])
        if title_match:
            return date_match.group(0), title_match.group(0)
    return None, None


def _source_open_start_or_performance_line(text):
    """Return exact event schedule evidence, excluding sale/reception lines."""
    excluded = re.compile(r"販売|発売|受付|抽選|当選|物販|購入|チケット")
    for line in text.splitlines():
        normalized = unicodedata.normalize("NFKC", unescape(line))
        if excluded.search(normalized) or not _TIME_OR_TBA_RE.search(normalized):
            continue
        if re.search(r"\bOPEN\b|\bSTART\b|開場|開演", normalized, re.IGNORECASE):
            return line.strip()
    for line in text.splitlines():
        normalized = unicodedata.normalize("NFKC", unescape(line))
        if (
            not excluded.search(normalized)
            and re.search(r"🎤|出演時間|ライブ時間|パフォーマンス", line)
            and _TIME_OR_TBA_RE.search(normalized)
        ):
            return line.strip()
    return None


def _has_event_announcement_cue(text):
    return bool(re.search(
        r"イベント情報|(?:本日|明日|次回)の\s*#?すてキャ",
        text,
    ))


def _has_strong_live_signals(text):
    normalized = unicodedata.normalize("NFKC", unescape(text))
    has_schedule = bool(re.search(r"\b(?:OPEN|START)\b|開場|開演", normalized, re.IGNORECASE))
    has_live_signal = bool(re.search(r"ライブ|LIVE|出演|ゲスト|SPECIAL\s*GUEST|ライブチケット", normalized, re.IGNORECASE))
    explicit_non_live = bool(re.search(r"オフ会|チェキ会|撮影会|カフェイベント", normalized))
    return has_schedule and has_live_signal and not explicit_non_live


def _event_timetable_time_evidence(text):
    """Return an exact session-time line under an explicit timetable heading."""
    in_timetable = False
    for line in text.splitlines():
        stripped = line.strip()
        normalized = unicodedata.normalize("NFKC", unescape(stripped))
        if re.search(r"タイムテーブル|TIME\s*TABLE", normalized, re.IGNORECASE):
            in_timetable = True
            continue
        if not in_timetable or not stripped:
            continue
        if re.search(r"販売|発売|受付|抽選|当選|チケット|入場特典|イベント詳細", normalized):
            continue
        if re.search(r"(?:\d{1,2}:\d{2}|\d{1,2}\s*時)", normalized):
            return stripped
    return None


def _event_date_is_adjacent_to_title(text, date_evidence, event_name):
    """Require the event date immediately before its title for the fallback."""
    if not isinstance(date_evidence, str) or not isinstance(event_name, str):
        return False
    lines = text.splitlines()
    title_index = next(
        (i for i, line in enumerate(lines) if event_name in line), None
    )
    if title_index is None:
        return False
    if not re.search(r"『[^』]+』|「[^」]+」|【[^】]+】|\[[^\]]+\]", lines[title_index]):
        return False
    if date_evidence in lines[title_index] and _has_explicit_calendar_date(lines[title_index]):
        return True
    previous_index = title_index - 1
    while previous_index >= 0 and not lines[previous_index].strip():
        previous_index -= 1
    return (
        previous_index >= 0
        and date_evidence in lines[previous_index]
        and _has_explicit_calendar_date(lines[previous_index])
    )


def _is_non_live_session_event(text):
    return bool(re.search(r"撮影会|チェキ会|オフ会|カフェイベント", text))


def _has_explicit_performance_schedule(text):
    return any(
        re.search(r"🎤|出演時間|ライブ時間|パフォーマンス", line)
        and _TIME_OR_TBA_RE.search(unicodedata.normalize("NFKC", line))
        for line in text.splitlines()
    )


def _evidence_in_text(value, text):
    return isinstance(value, str) and bool(value) and unescape(value) in unescape(text)


def _has_explicit_calendar_date(value):
    normalized = unicodedata.normalize("NFKC", unescape(value))
    for index, pattern in enumerate(_DATE_PATTERNS):
        match = pattern.search(normalized)
        if not match:
            continue
        groups = [int(group) for group in match.groups()]
        if index in (0, 2):
            year, month, day = groups
        else:
            year, (month, day) = 2000, groups
        try:
            date(year, month, day)
            return True
        except ValueError:
            continue
    return False


def _parameter(name):
    response = _ssm.get_parameter(Name=name, WithDecryption=True)
    return response["Parameter"]["Value"]


def _notify_discord(post_id, event_type, pending_review):
    enabled_name = os.environ["DISCORD_NOTIFICATION_ENABLED_PARAMETER"]
    enabled = _parameter(enabled_name).strip().lower() in {"true", "1", "yes", "enabled"}
    if not enabled:
        return

    webhook_url = _parameter(os.environ["DISCORD_WEBHOOK_URL_PARAMETER"])
    link = f"<https://x.com/i/web/status/{post_id}>"
    if pending_review:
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
        note_tweet = raw_post.get("note_tweet", {}).get("M", {})
        note_text = note_tweet.get("text", {}).get("S")
        post_text = note_text or raw_post.get("text", {}).get("S")
        if not post_id or not post_text:
            _logger.warning("Skipping stream record missing post ID or original text")
            continue

        try:
            event_type, details, needs_review = _classify(post_text)
            table.put_item(Item={
                "post_id": post_id,
                "event_type": event_type,
                "details": details,
                "pending_review": needs_review,
            })
            status = "processed" if event_type == "non_event" else "classified"
            posts_table.update_item(
                Key={"post_id": post_id},
                UpdateExpression="SET #status = :status, failed = :failed REMOVE pending_review",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":status": status, ":failed": False},
            )
            _logger.info("Post classification completed: %s", json.dumps({"post_id": post_id, "event_type": event_type, "status": status}))
            try:
                _notify_discord(post_id, event_type, needs_review)
            except (ClientError, OSError, TimeoutError, RuntimeError):
                _logger.exception("Classification Discord notification failed: %s", json.dumps({"post_id": post_id, "status": status}))
        except Exception:
            _logger.exception("Post classification failed: %s", json.dumps({"post_id": post_id}))
            if post_id:
                try:
                    posts_table.update_item(
                        Key={"post_id": post_id},
                        UpdateExpression="SET failed = :failed REMOVE pending_review",
                        ExpressionAttributeValues={":failed": True},
                    )
                except Exception:
                    _logger.exception("Failed to mark post processing failure: %s", json.dumps({"post_id": post_id}))
            raise

    return {"statusCode": 200}
