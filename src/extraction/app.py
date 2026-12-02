"""Extract event and stage details from newly classified X posts."""

import json
from html import unescape
import logging
import os
import re
import unicodedata
from datetime import date, datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError


_bedrock = boto3.client("bedrock-runtime")
_ssm = boto3.client("ssm")
_dynamodb = boto3.resource("dynamodb")
_logger = logging.getLogger()
_logger.setLevel(logging.INFO)
_CURRENCY_PREFIX = r"(?:US\$|CA\$|AU\$|HK\$|S\$|NT\$|R\$|[¥￥$€£₩₹₽₺₫฿₱₴₦])"
_CURRENCY_CODE = (
    r"(?:JPY|USD|EUR|GBP|KRW|AUD|CAD|NZD|CNY|RMB|HKD|SGD|TWD|PHP|THB|"
    r"VND|IDR|MYR|INR|CHF|AED|SAR|ウォン|ドル|ユーロ|ポンド|バーツ|ペソ|ルピー|円)"
)
_MONEY_AMOUNT_RE = re.compile(
    rf"(?:{_CURRENCY_PREFIX}\s*\d[\d,]*(?:\.\d+)?-?|"
    rf"{_CURRENCY_CODE}\s*\d[\d,]*(?:\.\d+)?-?|"
    rf"\d[\d,]*(?:\.\d+)?\s*{_CURRENCY_CODE})",
    re.IGNORECASE,
)

_SYSTEM_PROMPT = """Extract event details from the supplied original Japanese X post.
Use only its text and supplied ticket URL candidates; ignore quoted posts,
images, links' contents, and outside sources. Do not invent facts. The supplied
classification is authoritative. Extract distinct events independently, in
source order, with no cross-event field borrowing. For live events, create one
stage per confirmed distinct performance time, in source order; one stage is
still stage 1. Omit emoji from every field value except event_name. Evidence
strings are exact source quotations and must retain their original characters.

Rules by field:
- event_name (required): copy the title exactly once, including source spelling,
  punctuation, brackets, and every emoji included in the title. Never add,
  omit, repeat, alter, translate, transliterate, or normalize title characters.
  Preserve emoji attached to the title, including after a closing bracket.
  Exclude standalone emoji used as section markers outside the title. It may be
  unbracketed or span adjacent lines; join a clear event-title line with its
  subtitle on the next line, but exclude date, announcement, and update wording.
  If uncertain, null and pending_review=true.
- date (required): YYYY-MM-DD. If year is absent, use the closest future
  occurrence of its exact month/day from the supplied Japan-time post date.
  date_text is the complete, contiguous source date including repeated digits
  and weekday; copy verbatim. Verify date_text and evidence.date occur in text.
- venue (required): copy verbatim, including spelling, spacing, punctuation. If
  the post gives an umbrella festival area and a more specific venue clearly
  associated with this event's performance schedule, use the specific venue.
  Use wording, line context, and proximity to the schedule to establish that
  association; 🎪/📍 are clues, not proof by themselves. Do not select a venue
  merely because it appears nearby or belongs to another event.
- open_time/start_time: live: HH:mm or TBA; non-live: null. If either live
  value is explicitly TBA, set both TBA. Otherwise use the earliest explicitly
  labeled OPEN/開場/入場 (including 優先入場/フリー入場) for open_time and
  START/開演 for start_time. Never use unlabeled, sales, ticketing, gathering,
  queue, or performance times. Choose independently per event; these labels do
  not create events or stages.
- stages: each has time and meet_and_greet_time. Live: performance and 特典会
  times; non-live: general event time and null M&G. Normalize to HH:mm or
  HH:mm-HH:mm. Preserve Japanese extended-hour notation from 24:00 through
  29:59 as written (for example, keep 25:00 as 25:00); conversion to a
  next-day clock time is handled only by Calendar sync. Use TBA for unannounced
  times; if a live timetable is absent,
  return exactly one TBA stage (null time evidence, no review for this alone).
  Non-live events without a general time also use TBA. Use END for M&G only
  when 終演後 has no explicit time or only an end is given (e.g. 📸~22:10);
  prefer explicit M&G time. If an M&G interval gives only its end time, store
  END; do not interpret that endpoint as the session start. Keep 🎤 and 📸 lines separate; if 🎤 lacks an end,
  use the corresponding 📸 start, unless 🎤 gives an explicit end. Never treat
  OPEN/START, sales, arrival, collection, queue, or admission as performance
  times, or combine sale times. 🎤 is a hint, not proof; ステージ in a venue
  name is not performance evidence.
- entry_benefit: attendee bonuses only; exclude prices, sales, URLs, hashtags,
  unrelated text. Include all ticket-class benefits in source order in one
  string; omit emoji characters but preserve wording, labels, punctuation, and
  line breaks. Convert ➕ to ASCII + when it is a benefit separator; null if
  absent or non-live.
- fee: include only costs and conditions compulsory to attend this event:
  include every ticket class and its price in source order, required
  admission/participation prices, venue charges or drink packages, mandatory
  taxes/service charges, and stated payment conditions. Scan the whole post
  for amounts in yen and any foreign currency symbols, codes, or names used
  in the source. Copy each required charge with its label and nearby mandatory
  conditions. Exclude optional food/drink menu items, merchandise,
  cheki, champagne/products, shipping, spending bonuses, and purchases that
  are optional or only needed for an optional reservation. Include a product
  purchase only when the post explicitly makes it compulsory for attendance.
  Do not treat ticket distribution or sale-opening times as fees. Evidence must
  contain only the source lines supporting compulsory attendance costs and
  conditions; concatenate those lines with newlines.
- ticket_url: choose one supplied candidate for attending or reserving this
  event. Prefer a URL explicitly labeled as a ticket, application, booking, or
  reservation form over a merchandise, shop, or product-purchase URL, even if
  the shop link is nearby or later in the post. Use local source wording next
  to each URL to determine its purpose; exclude media, quoted-post, access,
  general-info and crowdfunding links. Prefer expanded destination, otherwise
  t.co. Do not follow links. Null if absent.

Emoji are hints only: 📅 date; 🎪/📍 venue; ⏰ general/open/start; 🎤 performance;
📸 M&G; 🎁 benefit; 🎫 fee; 🎟️ ticket. Omit emoji from field values except the
event_name; retain emoji in exact evidence strings.

Include exact source evidence for every event/stage field. Include every
specified evidence key; values are verbatim strings or null. Date/time evidence
must support the normalized value. For inferred performance ends, join the 🎤
and corresponding 📸 lines with newline. Fee evidence includes exact amounts,
labels and conditions; concatenate supporting lines with newlines. Inspect the
whole post before returning null. Verify title characters, exact date text and
fee labels. For any uncertain field, use null and set pending_review=true; do
not guess. Exception: missing live performance timetable alone does not require
review.

Return only valid JSON with all evidence keys present:
{"pending_review":false,"reason":"...","events":[{"event_name":"...|null","date":"YYYY-MM-DD|null","date_text":"...|null","venue":"...|null","start_time":"HH:mm|TBA|null","open_time":"HH:mm|TBA|null","entry_benefit":"...|null","fee":"...|null","ticket_url":"...|null","stages":[{"time":"HH:mm-HH:mm|TBA|null","meet_and_greet_time":"HH:mm-HH:mm|TBA|END|null","entry_benefit":"...|null","fee":"...|null","ticket_url":"...|null","evidence":{"time":"...|null","meet_and_greet_time":"...|null","entry_benefit":"...|null","fee":"...|null","ticket_url":"...|null"}}],"evidence":{"event_name":"...|null","date":"...|null","date_text":"...|null","venue":"...|null","start_time":"...|null","open_time":"...|null","entry_benefit":"...|null","fee":"...|null","ticket_url":"...|null"}}]}"""


def _parameter(name):
    response = _ssm.get_parameter(Name=name, WithDecryption=True)
    return response["Parameter"]["Value"]


def _original_post_container(raw_post):
    note_tweet = raw_post.get("note_tweet")
    note_text = note_tweet.get("text") if isinstance(note_tweet, dict) else None
    if isinstance(note_text, str) and note_text.strip():
        return note_tweet
    return raw_post


def _original_post_text(raw_post):
    return _original_post_container(raw_post).get("text")


def _ticket_url_candidates(raw_post):
    source_post = _original_post_container(raw_post)
    entities = source_post.get("entities")
    urls = entities.get("urls", []) if isinstance(entities, dict) else []
    quoted_ids = {
        str(item.get("id"))
        for item in raw_post.get("referenced_tweets", [])
        if isinstance(item, dict) and item.get("type") == "quoted" and item.get("id")
    }
    candidates = []
    for item in urls:
        if not isinstance(item, dict):
            continue
        source_url = item.get("url")
        expanded_url = item.get("unwound_url") or item.get("expanded_url")
        display_url = item.get("display_url") or ""
        url_text = " ".join(str(value or "") for value in (source_url, expanded_url, display_url)).casefold()
        if (
            not source_url
            or item.get("media_key")
            or "pic.x.com/" in display_url.casefold()
            or re.search(r"/photo/\d+", url_text)
            or "x.com/" in display_url.casefold() and "/status/" in url_text
            or "twitter.com/" in display_url.casefold() and "/status/" in url_text
            or any(f"/status/{quoted_id}" in url_text for quoted_id in quoted_ids)
        ):
            continue
        candidates.append({
            "url": source_url,
            "expanded_url": expanded_url,
            "display_url": display_url,
        })
    return candidates


def _resolve_ticket_url(value, candidates):
    if isinstance(value, list):
        value = " ".join(str(item) for item in value if item is not None)
    if not isinstance(value, str):
        return None, None
    returned_urls = re.findall(r"https?://[^\s<>]+", value)
    if not returned_urls:
        returned_urls = [value.strip()]
    returned_urls = {url.rstrip(".,;:，。）」】") for url in returned_urls}
    for candidate in candidates:
        aliases = {
            alias.rstrip(".,;:，。）」】")
            for alias in (candidate.get("url"), candidate.get("expanded_url"))
            if isinstance(alias, str) and alias
        }
        if aliases & returned_urls:
            direct_url = candidate.get("expanded_url") or candidate["url"]
            return direct_url, candidate["url"]
    return None, None


def _normalize_result_ticket_urls(result, candidates, text=None):
    events = result.get("events", [])
    for event in events:
        if not isinstance(event, dict):
            continue
        event_evidence = event.get("evidence")
        if not isinstance(event_evidence, dict):
            event_evidence = {}
            event["evidence"] = event_evidence
        resolved_url, source_url = _resolve_ticket_url(event.get("ticket_url"), candidates)
        event["ticket_url"] = resolved_url
        if source_url:
            event_evidence["ticket_url"] = source_url
        else:
            event_evidence.pop("ticket_url", None)
        event_name = event.get("event_name")
        event_text = (
            _event_text_block(text, event_name, allow_full_text=len(events) == 1)
            if isinstance(text, str) else ""
        )
        preferred_url, preferred_source = _preferred_contextual_ticket_url(
            event_text, candidates
        )
        if preferred_url:
            event["ticket_url"] = preferred_url
            event_evidence["ticket_url"] = preferred_source
        stages = event.get("stages")
        if not isinstance(stages, list):
            continue
        for stage in stages:
            if not isinstance(stage, dict):
                continue
            stage_evidence = stage.get("evidence")
            if not isinstance(stage_evidence, dict):
                stage_evidence = {}
                stage["evidence"] = stage_evidence
            resolved_url, source_url = _resolve_ticket_url(stage.get("ticket_url"), candidates)
            if preferred_url:
                resolved_url, source_url = preferred_url, preferred_source
            stage["ticket_url"] = resolved_url
            if source_url:
                stage_evidence["ticket_url"] = source_url
            else:
                stage_evidence.pop("ticket_url", None)


def _preferred_contextual_ticket_url(text, candidates):
    """Prefer explicitly labeled reservation/ticket links over shop links."""
    reservation = re.compile(
        r"予約|申込|申し込み|応募|受付|チケット|入場券|\bticket\b|"
        r"\bbooking\b|\breservation\b",
        re.IGNORECASE,
    )
    merchandise = re.compile(
        r"事前購入|購入|物販|商品|グッズ|メニュー|シャンパン|通販|"
        r"オンラインストア|ショップ|\bshop\b|base\.shop|遠隔",
        re.IGNORECASE,
    )
    lines = (text or "").splitlines()
    ranked = []
    for candidate_index, candidate in enumerate(candidates):
        source_url = candidate.get("url")
        if not isinstance(source_url, str) or not source_url:
            continue
        for line_index, line in enumerate(lines):
            if source_url not in line:
                continue
            previous = next(
                (lines[index].strip() for index in range(line_index - 1, -1, -1)
                 if lines[index].strip()),
                "",
            )
            local_line = line.replace(source_url, " ").strip()
            context = f"{previous} {local_line}"
            score = 0
            if reservation.search(context):
                score += 10
            if merchandise.search(context):
                score -= 10
            ranked.append((score, -line_index, -candidate_index, candidate))
            break
    if not ranked:
        return None, None
    score, _, _, candidate = max(ranked, key=lambda item: item[:3])
    if score <= 0:
        return None, None
    return candidate.get("expanded_url") or candidate.get("url"), candidate.get("url")


def _created_local_date(created_at):
    if not created_at:
        return None
    try:
        value = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo("UTC"))
        return value.astimezone(ZoneInfo("Asia/Tokyo")).date()
    except (TypeError, ValueError):
        return None


def _normalize_date(date_text, model_date, created_at):
    if not isinstance(date_text, str) or not date_text.strip():
        return None
    if not isinstance(model_date, str):
        return None

    source = unicodedata.normalize("NFKC", date_text)
    explicit_year = re.search(r"(?<!\d)(20\d{2})(?!\d)", source)
    if explicit_year:
        try:
            parsed = date.fromisoformat(model_date)
            return parsed.isoformat() if parsed.year == int(explicit_year.group(1)) else None
        except ValueError:
            return None

    month_day = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", source)
    if not month_day:
        month_day = re.search(r"(?<!\d)(\d{1,2})\s*/\s*(\d{1,2})(?!\d)", source)
    post_date = _created_local_date(created_at)
    if not month_day or not post_date:
        return None

    month, day = int(month_day.group(1)), int(month_day.group(2))
    year = post_date.year if (month, day) >= (post_date.month, post_date.day) else post_date.year + 1
    for _ in range(8):
        try:
            candidate = date(year, month, day)
            if candidate >= post_date:
                return candidate.isoformat()
        except ValueError:
            pass
        year += 1
    return None


def _source_bracketed_title(text):
    """Return a source title, joining a clear main-title line to its subtitle."""
    titles = list(dict.fromkeys(re.findall(r"『([^』]+)』", text or "")))
    if len(titles) != 1:
        return None, None
    title_text = f"『{titles[0]}』"
    lines = (text or "").splitlines()
    title_line_index = next(
        (i for i, line in enumerate(lines) if title_text in line), None
    )
    if title_line_index is None:
        return titles[0], title_text
    raw_title_line = lines[title_line_index].strip()

    previous_index = title_line_index - 1
    while previous_index >= 0 and not lines[previous_index].strip():
        previous_index -= 1
    main_title_pattern = re.compile(
        r"生誕祭|感謝祭|ライブ|LIVE|FES|祭|撮影会|チェキ会|ワンマン|"
        r"公演|イベント|説明書|デビュー|PARTY|CIRCUIT",
        re.IGNORECASE,
    )
    date_pattern = re.compile(
        r"(?:20\d{2}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日|"
        r"(?<!\d)\d{1,2}\s*/\s*\d{1,2}(?!\d)"
    )
    if (
        previous_index >= 0
        and not date_pattern.search(lines[previous_index])
        and main_title_pattern.search(lines[previous_index])
    ):
        raw_main_title = lines[previous_index].strip()
        main_title = _clean_field(raw_main_title, preserve_emoji=True)
        if main_title:
            return (
                f"{main_title}\n{raw_title_line}",
                f"{raw_main_title}\n{raw_title_line}",
            )
    return raw_title_line, raw_title_line


def _event_name_supported(value, evidence, text):
    """Require the value to preserve the exact title evidence, including emoji."""
    if not _exact_evidence_in_text(evidence, text):
        return False
    normalized_value = _event_name_without_title_brackets(value)
    normalized_evidence = _event_name_without_title_brackets(evidence)
    return bool(normalized_value and normalized_value == normalized_evidence)


def _source_date_before_title(text, title_evidence):
    """Return the nearest numeric date immediately preceding an exact title."""
    if not isinstance(title_evidence, str) or not title_evidence:
        return None
    lines = (text or "").splitlines()
    evidence_anchor = title_evidence.splitlines()[0].strip()
    title_index = next(
        (index for index, line in enumerate(lines) if evidence_anchor and evidence_anchor in line),
        None,
    )
    if title_index is None:
        return None
    date_pattern = re.compile(
        r"(?:20\d{2}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日"
        r"(?:\s*[（(][月火水木金土日](?:曜日)?[）)])?|"
        r"(?<!\d)\d{1,2}\s*/\s*\d{1,2}(?!\d)"
    )
    for line in reversed(lines[:title_index]):
        if not line.strip():
            continue
        if re.search(r"『[^』]+』", line):
            break
        match = date_pattern.search(line)
        if match:
            return match.group(0)
        # Only trust an adjacent date line; farther dates may be ticket-sale
        # schedules or dates for another event.
        break
    return None


def _source_ticket_fee_line(text):
    """Return a single unambiguous 🎫 fee line, without its marker."""
    lines = [
        match.group(1).strip()
        for line in (text or "").splitlines()
        if (match := re.match(r"\s*🎫\s*(.+?)\s*$", line))
    ]
    if len(lines) != 1:
        return None
    candidate = _clean_field(lines[0])
    if not candidate or not (_MONEY_AMOUNT_RE.search(candidate) or re.search(r"無料", candidate, re.IGNORECASE)):
        return None
    return candidate


def _source_compulsory_fee_section(text):
    """Read an explicit system/attendance-fee block without menu sections."""
    lines = (text or "").splitlines()
    fee_heading = re.compile(
        r"^\s*[【\[［(（]?\s*(?:システム|入場料|参加費|参加料金|チケット料金)"
        r"\s*[】\]］)）]?\s*$"
    )
    next_section = re.compile(r"^\s*[【\[［].+[】\]］]\s*$")
    for index, line in enumerate(lines):
        if not fee_heading.fullmatch(unicodedata.normalize("NFKC", line).strip()):
            continue
        section = []
        for section_line in lines[index + 1:]:
            stripped = section_line.strip()
            if not stripped or next_section.fullmatch(stripped):
                break
            section.append(stripped)
        value = "\n".join(section)
        if value and (
            _MONEY_AMOUNT_RE.search(unicodedata.normalize("NFKC", value))
            or re.search(
                r"チャージ|入場料|参加費|参加料金|ドリンク代|飲み放題",
                unicodedata.normalize("NFKC", value),
            )
        ):
            return value
    return None


def _source_labeled_fee(text):
    """Join explicit country ticket labels to their adjacent source prices."""
    lines = (text or "").splitlines()
    amount_pattern = _MONEY_AMOUNT_RE
    label_pattern = re.compile(r"(日本チケット|韓国チケット)")
    values = []
    evidence = []
    labels = []
    for index, line in enumerate(lines):
        label_match = label_pattern.search(unicodedata.normalize("NFKC", line))
        if not label_match:
            continue
        label = label_match.group(1)
        for price_line in lines[index + 1:index + 4]:
            stripped = price_line.strip()
            if not stripped or re.search(r"https?://|\bt\.co/", stripped, re.IGNORECASE):
                break
            if label_pattern.search(unicodedata.normalize("NFKC", stripped)):
                break
            if amount_pattern.search(unicodedata.normalize("NFKC", stripped)):
                cleaned_label = _clean_field(label)
                cleaned_price = _clean_field(stripped)
                if cleaned_label and cleaned_price:
                    values.append(f"{cleaned_label} {cleaned_price}")
                    evidence.extend((line.strip(), stripped))
                    labels.append(cleaned_label)
                break
    if not values:
        return None
    return "\n".join(values), "\n".join(evidence), labels


def _normalize_time(value, allow_range=True):
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = unicodedata.normalize("NFKC", value).strip()
    if normalized.upper() == "TBA" or any(word in normalized for word in ("未定", "後日発表", "後日公開", "後日解禁")):
        return "TBA"
    matches = re.findall(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", normalized)
    if not matches or len(matches) > 2:
        return None
    formatted = []
    for hour_text, minute_text in matches:
        hour, minute = int(hour_text), int(minute_text)
        # Japanese schedules may use extended hours (24:00–29:59) to describe
        # times after midnight. Keep that notation in the extracted value;
        # Calendar sync converts it to the corresponding next-day clock time.
        if hour > 29 or minute > 59:
            return None
        formatted.append(f"{hour:02d}:{minute:02d}")
    if len(formatted) == 2:
        return f"{formatted[0]}-{formatted[1]}" if allow_range else None
    return formatted[0]


def _event_text_block(text, event_name, allow_full_text=False):
    lines = (text or "").splitlines()
    normalized_name = _normalized_match_text(event_name)
    start = next(
        (index for index, line in enumerate(lines)
         if normalized_name and normalized_name in _normalized_match_text(line)),
        None,
    )
    if start is None:
        return text if allow_full_text else ""
    date_pattern = re.compile(r"(?:20\d{2}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s*/\s*\d{1,2}")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if not re.search(r"『[^』]+』", lines[index]) or re.search(r"[🎪📍]", lines[index]):
            continue
        preceding_lines = lines[start + 1:index]
        if any(date_pattern.search(line) for line in preceding_lines):
            end = index
            break
    return "\n".join(lines[start:end])


def _earliest_schedule_time(text, label):
    source = unicodedata.normalize("NFKC", unescape(text or ""))
    terms = {
        "OPEN": r"(?:OPEN|開場|入場開始|優先入場|フリー入場|入場)",
        "START": r"(?:START|開演)",
    }[label]
    time_value = r"(TBA|未定|後日発表|後日公開|後日解禁|\d{1,2}:\d{2})"
    # Match only times explicitly tied to an OPEN/START synonym, whether the
    # cue precedes the time (OPEN 10:00) or follows it (15:15 START).
    patterns = (
        rf"(?<![A-Z]){terms}(?![A-Z]|券)\s*[:：|｜~〜～\-]?\s*{time_value}",
        rf"{time_value}\s*[:：|｜~〜～\-]?\s*{terms}(?![A-Z]|券)",
    )
    values = []
    for line in source.splitlines():
        if label == "OPEN" and re.search(r"集合|販売|配布|整理番号|受付|整列|物販|購入", line):
            continue
        values.extend(value for pattern in patterns for value in re.findall(pattern, line, re.IGNORECASE))
    if any(value.upper() == "TBA" or value in {"未定", "後日発表", "後日公開", "後日解禁"} for value in values):
        return "TBA"
    normalized = [_normalize_time(value, allow_range=False) for value in values]
    normalized = [value for value in normalized if value]
    return min(normalized) if normalized else None


def _performance_time_from_source(schedule_text, stage_index, meet_and_greet_time):
    """Read the stage's 🎤 line and infer a missing end from its 📸 start."""
    performance_lines = [line.strip() for line in (schedule_text or "").splitlines() if "🎤" in line]
    if stage_index >= len(performance_lines):
        return None, None
    evidence = performance_lines[stage_index]
    performance_time = _normalize_time(evidence, allow_range=True)
    if not performance_time or performance_time == "TBA":
        return None, None
    if "-" in performance_time:
        return performance_time, evidence
    if not meet_and_greet_time or meet_and_greet_time in {"TBA", "END"}:
        return performance_time, evidence
    meet_and_greet_start = meet_and_greet_time.split("-", 1)[0]
    if meet_and_greet_start > performance_time:
        return f"{performance_time}-{meet_and_greet_start}", evidence
    return performance_time, evidence


def _meet_and_greet_time_from_source(schedule_text, stage_index):
    """Read the corresponding 📸 time line without relying on model evidence."""
    meet_and_greet_lines = [
        line.strip()
        for line in (schedule_text or "").splitlines()
        if "📸" in line
    ]
    if stage_index >= len(meet_and_greet_lines):
        return None, None
    evidence = meet_and_greet_lines[stage_index]
    normalized_evidence = unicodedata.normalize("NFKC", evidence)
    clocks = re.findall(r"(?<!\d)\d{1,2}:\d{2}(?!\d)", normalized_evidence)
    has_explicit_range = bool(
        re.search(
            r"\d{1,2}:\d{2}\s*(?:~|〜|～|至|-)\s*\d{1,2}:\d{2}",
            normalized_evidence,
        )
    )
    end_only = (
        len(clocks) == 1
        and not has_explicit_range
        and (
            re.search(r"(?:~|〜|～|至|まで)\s*\d{1,2}:\d{2}\s*$", normalized_evidence)
            or re.search(r"\d{1,2}:\d{2}\s*(?:まで|迄)\s*$", normalized_evidence)
        )
    )
    if end_only:
        return "END", evidence
    value = _normalize_time(evidence, allow_range=True)
    if not value or value == "TBA":
        return None, None
    return value, evidence


def _performance_time_supported(value, evidence, meet_and_greet_time, meet_evidence, text):
    if _field_supported(value, evidence, text):
        return True
    if not isinstance(value, str) or "-" not in value:
        return False
    if not isinstance(evidence, str) or "🎤" not in evidence or not _evidence_in_text(evidence, text):
        return False
    performance_start = _normalize_time(evidence, allow_range=False)
    if not performance_start:
        return False
    if not isinstance(meet_evidence, str) or "📸" not in meet_evidence or not _evidence_in_text(meet_evidence, text):
        return False
    normalized_mng = _normalize_time(meet_and_greet_time, allow_range=True)
    if not normalized_mng or normalized_mng in {"TBA", "END"}:
        return False
    mng_start = normalized_mng.split("-", 1)[0]
    return value == f"{performance_start}-{mng_start}"


def _stage_time_is_start_time(value, start_time, evidence, text=None):
    if not value:
        return False
    source = unicodedata.normalize("NFKC", unescape(evidence or "")).upper()
    performance = re.search(r"🎤|出演時間|タイムテーブル|パフォーマンス|ライブ時間", source)
    if performance:
        return False
    if value == "TBA":
        if re.search(r"(?:OPEN\s*/\s*)?START\s*[:：]?\s*TBA\b", source):
            return True
    elif re.search(
        rf"(?:OPEN\s*/\s*)?START\s*[:：]?\s*{re.escape(value)}\b",
        source,
    ):
        return True
    if not isinstance(text, str):
        return False
    full_source = unicodedata.normalize("NFKC", unescape(text)).upper()
    if value == "TBA":
        start_is_listed = bool(re.search(r"(?:OPEN\s*/\s*)?START\s*[:：]?\s*TBA\b", full_source))
        value_pattern = r"TBA"
    else:
        hour, minute = value.split(":", 1)
        value_pattern = rf"0?{int(hour)}:{re.escape(minute)}"
        start_is_listed = bool(re.search(
            rf"(?:OPEN\s*/\s*)?START\s*[:：]?\s*{value_pattern}\b",
            full_source,
        ))
    if not start_is_listed:
        return False
    performance_time = re.compile(
        rf"(?:🎤|出演時間|タイムテーブル|パフォーマンス|ライブ時間)[^\n]{{0,30}}{value_pattern}",
        re.IGNORECASE,
    )
    return not performance_time.search(full_source)


def _stage_time_is_logistics_time(evidence, text=None):
    if not isinstance(evidence, str):
        return False
    source = unicodedata.normalize("NFKC", unescape(evidence))
    logistics = re.search(
        r"販売開始|発売開始|予約開始|物販|購入|集合時間|整理番号|入場開始|フリー入場|入場券|受付開始|開場|OPEN|START",
        source,
        re.IGNORECASE,
    )
    performance = re.search(r"🎤|出演時間|タイムテーブル|パフォーマンス|ライブ時間", source)
    if logistics and not performance:
        return True
    if text and not performance:
        normalized_evidence = _normalized_match_text(evidence)
        lines = unescape(text).splitlines()
        matched = [
            index for index, line in enumerate(lines)
            if normalized_evidence and normalized_evidence in _normalized_match_text(line)
        ]
        logistics_context = re.compile(
            r"販売開始|発売開始|チケット販売|チケット発売|予約開始|物販|購入|整理番号|入場開始|入場券",
            re.IGNORECASE,
        )
        for index in matched:
            context = "\n".join(lines[max(0, index - 1): index + 2])
            if logistics_context.search(unicodedata.normalize("NFKC", unescape(context))):
                return True
    return False


def _parse_response(text, created_at, event_type, url_candidates):
    response = _bedrock.converse(
        modelId=os.environ["BEDROCK_MODEL_ID"],
        system=[{"text": _SYSTEM_PROMPT}],
        messages=[{
            "role": "user",
            "content": [{"text": json.dumps({
                "post_created_at": created_at,
                "post_created_date_japan": str(_created_local_date(created_at) or "unknown"),
                "classified_event_type": event_type,
                "original_post_text": text,
                "ticket_url_candidates": url_candidates,
            }, ensure_ascii=False)}],
        }],
        inferenceConfig={"temperature": 0, "maxTokens": 1800},
    )
    if response.get("stopReason") == "max_tokens":
        raise ValueError("Bedrock extraction response reached maxTokens and may be truncated")
    output = response["output"]["message"]["content"][0]["text"].strip()
    if output.startswith("```"):
        output = output.split("\n", 1)[1] if "\n" in output else output
        if output.rstrip().endswith("```"):
            output = output.rstrip()[:-3].rstrip()
    result = json.loads(output)
    if not isinstance(result, dict) or not isinstance(result.get("pending_review"), bool):
        raise ValueError("Bedrock returned an invalid extraction response")
    if not isinstance(result.get("events"), list):
        raise ValueError("Bedrock returned an invalid events list")
    _normalize_result_ticket_urls(result, url_candidates, text)
    return result


def _matching_event_rows(table, event_name, event_date):
    response = table.query(
        IndexName="EventDateNameIndex",
        KeyConditionExpression=Key("date").eq(event_date) & Key("event_name").eq(event_name),
    )
    rows = response.get("Items", [])
    while "LastEvaluatedKey" in response:
        response = table.query(
            IndexName="EventDateNameIndex",
            KeyConditionExpression=Key("date").eq(event_date) & Key("event_name").eq(event_name),
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        rows.extend(response.get("Items", []))
    return rows


def _matching_event_rows_for_date(table, event_date):
    response = table.query(
        IndexName="EventDateNameIndex",
        KeyConditionExpression=Key("date").eq(event_date),
    )
    rows = response.get("Items", [])
    while "LastEvaluatedKey" in response:
        response = table.query(
            IndexName="EventDateNameIndex",
            KeyConditionExpression=Key("date").eq(event_date),
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        rows.extend(response.get("Items", []))
    return rows


def _event_id(table, post_id, event_index, event_name, event_date, venue=None):
    if event_name and event_date:
        matches = _matching_event_rows(table, event_name, event_date)
        ids = sorted({row["event_id"] for row in matches})
        if len(ids) == 1:
            return ids[0], False
        if len(ids) > 1:
            return str(uuid5(NAMESPACE_URL, f"suteneko:{post_id}:event:{event_index}")), True
        normalized_name = _normalized_match_text(event_name)
        normalized_venue = _normalized_match_text(venue)
        if len(normalized_name) >= 6 and normalized_venue:
            candidates = []
            for row in _matching_event_rows_for_date(table, event_date):
                old_name = _normalized_match_text(row.get("event_name"))
                old_venue = _normalized_match_text(row.get("venue"))
                if (
                    old_venue == normalized_venue
                    and len(old_name) >= 6
                    and (old_name in normalized_name or normalized_name in old_name)
                ):
                    candidates.append(row)
            candidate_ids = sorted({row["event_id"] for row in candidates})
            if len(candidate_ids) == 1:
                return candidate_ids[0], False
            if len(candidate_ids) > 1:
                return str(uuid5(NAMESPACE_URL, f"suteneko:{post_id}:event:{event_index}")), True
    return str(uuid5(NAMESPACE_URL, f"suteneko:{post_id}:event:{event_index}")), False


def _value_or_keep(new_value, old_value):
    # A later post may omit a previously confirmed time, causing extraction to
    # fall back to TBA. Keep the known value unless a concrete replacement is
    # extracted. This applies to event and stage time fields alike.
    if (
        isinstance(new_value, str)
        and new_value == "TBA"
        and old_value is not None
        and old_value != "TBA"
    ):
        return old_value
    return old_value if new_value is None and old_value is not None else new_value


def _evidence_in_text(value, text):
    if not isinstance(value, str) or not value:
        return False
    if unescape(value) in unescape(text):
        return True
    normalized_value = _normalized_match_text(value)
    normalized_source = _normalized_match_text(text)
    return bool(normalized_value and normalized_value in normalized_source)


def _exact_evidence_in_text(value, text):
    """Check verbatim source evidence without normalized substring fallback."""
    return isinstance(value, str) and bool(value) and unescape(value) in unescape(text or "")


def _normalized_match_text(value):
    cleaned = _clean_field(value)
    if not cleaned:
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", unescape(cleaned))).casefold()


def _venue_match_key(value):
    normalized = unicodedata.normalize("NFKC", value)
    quote_and_bracket_marks = set("'\"`“”‘’『』「」()（）[]［］【】〈〉《》")
    return "".join(
        char.casefold()
        for char in normalized
        if not char.isspace() and char not in quote_and_bracket_marks
    )


def _source_venue_evidence(text, reported_venue):
    """Return exact venue text from a labeled venue line when punctuation differs."""
    reported_key = _venue_match_key(reported_venue)
    if not reported_key:
        return None
    for line in (text or "").splitlines():
        match = re.search(r"[🎪📍]\s*(.+?)\s*$", line)
        if not match:
            continue
        source_venue = match.group(1).strip()
        if source_venue and _venue_match_key(source_venue) == reported_key:
            return source_venue
    return None


def _performance_venue_from_source(text, event_name, reported_venue):
    """Prefer a venue clearly attached to this event's performance schedule."""
    event_text = _event_text_block(text, event_name)
    if not event_text:
        return None

    lines = event_text.splitlines()
    performance_lines = []
    time_pattern = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")
    performance_cue = re.compile(
        r"出演|ライブ\s*TT|タイムテーブル|パフォーマンス|performance|演奏",
        re.IGNORECASE,
    )
    for index, line in enumerate(lines):
        # Require both a schedule cue and a clock time; emoji alone is not
        # enough to identify a performance line.
        if time_pattern.search(line) and performance_cue.search(line):
            performance_lines.append(index)
    if not performance_lines:
        return None

    venue_lines = []
    for index, line in enumerate(lines):
        marked = re.search(r"[🎪📍]\s*(.+?)\s*$", line)
        labeled = re.search(r"(?:会場|venue)\s*[:：]\s*(.+?)\s*$", line, re.IGNORECASE)
        match = marked or labeled
        if match:
            candidate = match.group(1).strip()
            if candidate:
                venue_lines.append((index, candidate))

    related = []
    for venue_index, candidate in venue_lines:
        distance = min(abs(venue_index - performance_index) for performance_index in performance_lines)
        if distance <= 1 and _venue_match_key(candidate) != _venue_match_key(reported_venue):
            related.append((distance, candidate))
    if not related:
        return None

    closest_distance = min(distance for distance, _ in related)
    closest = {
        candidate for distance, candidate in related
        if distance == closest_distance
    }
    # If equally close lines name different venues, leave the model choice
    # intact rather than guessing which one is the specific performance site.
    return next(iter(closest)) if len(closest) == 1 else None


def _field_supported(value, evidence, text):
    if value is None:
        return True
    if value == "END" and "終演後" in unescape(text):
        return True
    if value == "TBA" and re.search(r"\bTBA\b|未定|後日発表|後日公開|後日解禁", unescape(text), re.IGNORECASE):
        return True
    if _evidence_in_text(evidence, text):
        return True
    normalized_value = _normalized_match_text(value)
    normalized_source = _normalized_match_text(text)
    return bool(normalized_value and normalized_value in normalized_source)


def _fee_supported(value, evidence, text):
    """Accept a fee when its text or each evidenced fee component is supported."""
    normalized_fee = unicodedata.normalize("NFKC", unescape(value or ""))
    has_fee_anchor = bool(
        _MONEY_AMOUNT_RE.search(normalized_fee)
        or re.search(r"無料|(?:観覧|入場|参加)料|ドリンク代|\b1D\b", normalized_fee, re.IGNORECASE)
    )
    if not has_fee_anchor:
        return False
    if _field_supported(value, evidence, text):
        return True
    normalized_value = _normalized_match_text(value)
    normalized_source = _normalized_match_text(text)
    if normalized_value and normalized_value in normalized_source:
        return True

    def monetary_amounts(candidate):
        normalized = unicodedata.normalize("NFKC", unescape(candidate or ""))
        return [
            re.sub(r"\s+", "", match.group(0)).casefold()
            for match in _MONEY_AMOUNT_RE.finditer(normalized)
        ]

    fee_amounts = monetary_amounts(value)
    source_amounts = monetary_amounts(text)

    # Fee evidence can contain several exact source snippets separated by
    # newlines, even when unrelated text separates those snippets in the post.
    # Match each evidence line independently, then ensure it accounts for
    # every amount in the proposed fee.
    if isinstance(evidence, str) and evidence.strip():
        evidence_lines = [
            _normalized_match_text(line)
            for line in evidence.splitlines()
            if line.strip()
        ]
        evidence_amounts = monetary_amounts(evidence)
        return bool(evidence_lines) and all(
            line in normalized_source for line in evidence_lines
        ) and all(amount in evidence_amounts for amount in fee_amounts) and all(
            amount in source_amounts for amount in fee_amounts
        )

    # Preserve the legacy evidence-free fallback for fees whose monetary
    # amounts are all explicitly present in the source.
    return bool(fee_amounts) and all(amount in source_amounts for amount in fee_amounts)


def _clean_field(value, preserve_emoji=False):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if preserve_emoji:
        return value or None
    cleaned = "".join(
        char for char in value
        if (
            unicodedata.category(char) != "So"
            and ord(char) not in range(0xFE00, 0xFE10)
            and ord(char) not in range(0x1F3FB, 0x1F400)
            and ord(char) != 0x200D
            and ord(char) != 0x20E3
            and ord(char) not in range(0xE0020, 0xE0080)
        )
    )
    return cleaned.strip() or None


def _clean_entry_benefit(value):
    """Remove emoji from benefit values while keeping a plus separator legible."""
    if not isinstance(value, str):
        return None
    return _clean_field(value.replace("➕", "+"))


def _event_name_without_title_brackets(value):
    """Strip one outer 『...』 pair from an event name, preserving suffixes."""
    if not isinstance(value, str):
        return value
    value = value.strip()
    if value.startswith("『"):
        value = value[1:]
        closing = value.find("』")
        if closing >= 0:
            value = value[:closing] + value[closing + 1:]
    return value.strip() or None


def _entry_benefit_section(text):
    """Return source text for a clearly marked attendee-benefit list."""
    lines = text.splitlines()
    header_index = next(
        (
            index for index, line in enumerate(lines)
            if "入場特典" in line
            or re.fullmatch(r"\s*🎁\s*", line)
        ),
        None,
    )
    if header_index is None:
        return None

    section = []
    started = False
    stop_pattern = re.compile(
        r"(?:チケット.*(?:販売|発売|受付)|先行(?:販売|予約)|一般販売|抽選販売|"
        r"先着販売|販売開始|^#|^◎)"
    )
    benefit_pattern = re.compile(
        r"(?:\d+\s*pt|ポイント|写メ|チェキ|動画|特典|プレゼント|ギフト|カイロ|"
        r"トーク券|ブロマイド|サイン|集合写真|集合写メ|進呈|配布|引換|交換)",
        re.IGNORECASE,
    )
    tier_pattern = re.compile(r"^(?:一般|前方|通常|最前VIP|VIP|後方).{0,12}チケット$")
    for line in lines[header_index + 1:]:
        stripped = line.strip()
        ticket_marker_only = bool(re.fullmatch(r"🎟(?:️)?\s*", stripped))
        if not stripped:
            if started:
                section.append("")
            continue
        normalized = unicodedata.normalize("NFKC", unescape(stripped))
        if (
            re.search(r"https?://|\bt\.co/", normalized, re.IGNORECASE)
            or stop_pattern.search(normalized)
            or normalized.startswith(("🎟", "🔗"))
            and not ticket_marker_only
            and not tier_pattern.fullmatch(normalized.strip("🎟️ \t"))
        ):
            break
        if not benefit_pattern.search(normalized) and not tier_pattern.fullmatch(normalized.strip("🎟️ \t")):
            if started:
                # Keep explanatory continuation lines belonging to the last
                # benefit (for example, available designs or member choice).
                if re.search(r"全\d+種|好きなメンバー|選べます|選択", normalized):
                    section.append(stripped)
                    continue
                break
            continue
        section.append(stripped)
        started = True

    benefit = "\n".join(section).strip()
    return benefit or None


def _normalize_meet_and_greet_time(value, evidence, text):
    normalized = _normalize_time(value, allow_range=True)
    if normalized:
        return normalized
    if isinstance(evidence, str):
        explicit_time = _normalize_time(evidence, allow_range=True)
        if explicit_time and _evidence_in_text(evidence, text):
            return explicit_time
        # An end-only cue like "📸~22:10" states when the session ends,
        # but an explicit range like "📸17:05~18:05" must remain a range.
        normalized_evidence = unicodedata.normalize("NFKC", evidence)
        if (
            _evidence_in_text(evidence, text)
            and not re.search(r"\d{1,2}:\d{2}\s*(?:~|〜|～|至|-)\s*\d{1,2}:\d{2}", normalized_evidence)
            and re.search(r"(?:~|〜|～|至|まで)\s*\d{1,2}:\d{2}\s*$", normalized_evidence)
        ):
            return "END"
    if isinstance(value, str) and "終演後" in unicodedata.normalize("NFKC", value):
        return "END"
    if isinstance(evidence, str) and "終演後" in evidence and _evidence_in_text(evidence, text):
        return "END"
    return None


def _store_stage(table, event_id, stage_id, event_data, stage, post_id, details, event_pending):
    old = table.get_item(Key={"event_id": event_id, "stage_id": stage_id}).get("Item", {})
    post_ids = list(dict.fromkeys((old.get("post_id") or []) + [post_id]))
    row = {
        "event_id": event_id,
        "stage_id": stage_id,
        "event_name": event_data.get("event_name"),
        "date": event_data.get("date"),
        "venue": event_data.get("venue"),
        "start_time": event_data.get("start_time"),
        "open_time": event_data.get("open_time"),
        "time": stage.get("time"),
        "meet_and_greet_time": stage.get("meet_and_greet_time"),
        "entry_benefit": _value_or_keep(stage.get("entry_benefit"), event_data.get("entry_benefit")),
        "fee": _value_or_keep(stage.get("fee"), event_data.get("fee")),
        "ticket_url": _value_or_keep(stage.get("ticket_url"), event_data.get("ticket_url")),
        "post_id": post_ids,
        "details": details,
        "pending_review": event_pending,
    }
    for field in (
        "event_name", "date", "venue", "start_time", "open_time", "time",
        "meet_and_greet_time", "entry_benefit", "fee", "ticket_url",
    ):
        row[field] = _value_or_keep(row[field], old.get(field))
    table.put_item(Item=row)
    return old, row


def _cleanup_post_event_rows(table, post_id, keep_keys=None):
    """Detach obsolete rows and report whether any association was removed."""
    keep_keys = keep_keys or set()
    response = table.scan(FilterExpression=Attr("post_id").contains(post_id))
    rows = response.get("Items", [])
    while "LastEvaluatedKey" in response:
        response = table.scan(
            FilterExpression=Attr("post_id").contains(post_id),
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        rows.extend(response.get("Items", []))

    changed = False
    for row in rows:
        key = (row["event_id"], row["stage_id"])
        if key in keep_keys:
            continue
        post_ids = row.get("post_id", [])
        if post_id not in post_ids:
            continue
        remaining_post_ids = [item for item in post_ids if item != post_id]
        row_key = {"event_id": row["event_id"], "stage_id": row["stage_id"]}
        if remaining_post_ids:
            table.update_item(
                Key=row_key,
                UpdateExpression="SET post_id = :post_ids",
                ExpressionAttributeValues={":post_ids": remaining_post_ids},
            )
        else:
            table.delete_item(Key=row_key)
        changed = True
    return changed


def _rows_for_post(table, post_id):
    """Return every event-stage row associated with a source post."""
    response = table.scan(FilterExpression=Attr("post_id").contains(post_id))
    rows = response.get("Items", [])
    while "LastEvaluatedKey" in response:
        response = table.scan(
            FilterExpression=Attr("post_id").contains(post_id),
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        rows.extend(response.get("Items", []))
    return rows


def _extract_event_rows(result, text, created_at, post_id, event_type, table):
    events = result["events"]
    if not events:
        if result["pending_review"]:
            events = [{"stages": [{}], "pending_review": True}]
        else:
            return False, set(), {}
    any_pending = bool(result["pending_review"])
    keep_keys = set()
    changes_by_key = {}

    for event_index, event in enumerate(events, start=1):
        if not isinstance(event, dict):
            event = {}
        date_text = event.get("date_text")
        event_name = _event_name_without_title_brackets(
            _clean_field(event.get("event_name"), preserve_emoji=True)
        )
        # Venue names may contain meaningful symbols such as ♡. Preserve the
        # source spelling here so exact-evidence validation compares the same
        # text Bedrock extracted. The prompt still excludes emoji from venue
        # values; this prevents cleanup from corrupting legitimate name text.
        venue = _clean_field(event.get("venue"), preserve_emoji=True)
        evidence = event.get("evidence") if isinstance(event.get("evidence"), dict) else {}

        source_title, source_title_evidence = _source_bracketed_title(text)
        source_title_date = (
            _source_date_before_title(text, source_title_evidence)
            if source_title_evidence else None
        )
        source_title_has_emoji = bool(
            source_title and _clean_field(source_title) != source_title
        )
        if source_title and (source_title_date or source_title_has_emoji):
            event_name = _event_name_without_title_brackets(
                _clean_field(source_title, preserve_emoji=True)
            )
            evidence["event_name"] = source_title_evidence
        elif not _event_name_supported(event_name, evidence.get("event_name"), text) and source_title:
            event_name = _event_name_without_title_brackets(
                _clean_field(source_title, preserve_emoji=True)
            )
            evidence["event_name"] = source_title_evidence
        elif not _event_name_supported(event_name, evidence.get("event_name"), text):
            source_name = evidence.get("event_name")
            if isinstance(source_name, str) and _exact_evidence_in_text(source_name, text):
                event_name = _event_name_without_title_brackets(
                    _clean_field(source_name, preserve_emoji=True)
                )
        if not _exact_evidence_in_text(date_text, text) and source_title_date:
            date_text = source_title_date
            evidence["date"] = source_title_date
            evidence["date_text"] = source_title_date
        elif _exact_evidence_in_text(date_text, text) and not _exact_evidence_in_text(evidence.get("date"), text):
            evidence["date"] = date_text
        event_date = _normalize_date(date_text, event.get("date"), created_at)

        performance_venue = _performance_venue_from_source(text, event_name, venue)
        if performance_venue:
            venue = performance_venue
            evidence["venue"] = performance_venue
        if venue:
            source_venue = _source_venue_evidence(text, venue)
            if source_venue:
                venue = source_venue
                evidence["venue"] = source_venue
        if venue and not _exact_evidence_in_text(evidence.get("venue"), text):
            evidence["venue"] = venue if _exact_evidence_in_text(venue, text) else evidence.get("venue")

        event_pending = bool(event.get("pending_review", result["pending_review"]))
        if not event_name or not _event_name_supported(
            event_name, evidence.get("event_name"), text
        ):
            event_pending = True
        if not venue or not _exact_evidence_in_text(venue, text):
            event_pending = True
        if not event_date or not _exact_evidence_in_text(date_text, text):
            event_pending = True
        if not _exact_evidence_in_text(evidence.get("event_name"), text):
            event_pending = True
        if not _exact_evidence_in_text(evidence.get("date"), text):
            event_pending = True

        required_event_evidence_valid = bool(
            event_name
            and event_date
            and venue
            and _event_name_supported(event_name, evidence.get("event_name"), text)
            and _exact_evidence_in_text(date_text, text)
            and _exact_evidence_in_text(venue, text)
            and _exact_evidence_in_text(evidence.get("event_name"), text)
            and _exact_evidence_in_text(evidence.get("date"), text)
            and _exact_evidence_in_text(evidence.get("venue"), text)
        )
        if not required_event_evidence_valid:
            # Do not persist a candidate row with an unsupported identity or
            # date; otherwise it can become a duplicate event record.
            any_pending = True
            continue

        live = event_type == "live"
        event_data = {
            "event_name": event_name,
            "date": event_date,
            "venue": venue,
            "start_time": _normalize_time(event.get("start_time"), allow_range=False) if live else None,
            "open_time": _normalize_time(event.get("open_time"), allow_range=False) if live else None,
            "entry_benefit": _clean_entry_benefit(event.get("entry_benefit")) if live else None,
            "fee": _clean_field(event.get("fee")),
            "ticket_url": _clean_field(event.get("ticket_url")),
        }
        if len(events) == 1:
            source_fee = _source_ticket_fee_line(text)
            if source_fee and (
                event_data["fee"] is None
                or not _fee_supported(event_data["fee"], evidence.get("fee"), text)
            ):
                event_data["fee"] = source_fee
                evidence["fee"] = next(
                    line.strip()
                    for line in text.splitlines()
                    if re.match(r"\s*🎫\s*", line)
                )
            labeled_fee = _source_labeled_fee(text)
            if labeled_fee:
                labeled_value, labeled_evidence, labels = labeled_fee
                current_fee_key = _normalized_match_text(event_data["fee"])
                if any(_normalized_match_text(label) not in current_fee_key for label in labels):
                    event_data["fee"] = labeled_value
                    evidence["fee"] = labeled_evidence
            compulsory_fee = _source_compulsory_fee_section(text)
            if compulsory_fee:
                event_data["fee"] = compulsory_fee
                evidence["fee"] = compulsory_fee
        source_benefit = None
        if live and len(events) == 1:
            event_source_text = _event_text_block(
                text, event_name, allow_full_text=True
            )
            source_benefit = _entry_benefit_section(event_source_text)
            if source_benefit:
                event_data["entry_benefit"] = _clean_entry_benefit(source_benefit)
                evidence["entry_benefit"] = source_benefit
        schedule_text = _event_text_block(text, event_name, allow_full_text=len(events) == 1) if live else ""
        earliest_open = _earliest_schedule_time(schedule_text, "OPEN") if live else None
        earliest_start = _earliest_schedule_time(schedule_text, "START") if live else None
        raw_fee = event.get("fee")
        fee_evidence = evidence.get("fee")
        for field in ("start_time", "open_time", "entry_benefit", "fee", "ticket_url"):
            if live and field in {"start_time", "open_time"}:
                continue
            supported = (
                _fee_supported(event_data[field], evidence.get(field), text)
                if field == "fee"
                else _field_supported(event_data[field], evidence.get(field), text)
            )
            if event_data[field] is not None and not supported:
                if field == "fee":
                    _logger.warning(
                        "Fee evidence rejected: %s",
                        json.dumps({"post_id": post_id, "fee": event_data[field], "evidence": fee_evidence}, ensure_ascii=False),
                    )
                event_data[field] = None
        if live:
            event_data["open_time"] = earliest_open or "TBA"
            event_data["start_time"] = earliest_start or "TBA"
        if raw_fee is not None:
            _logger.info(
                "Fee extraction response: %s",
                json.dumps({
                    "post_id": post_id,
                    "raw_fee": raw_fee,
                    "cleaned_fee": event_data["fee"],
                    "fee_evidence": fee_evidence,
                    "evidence_supported": _fee_supported(_clean_field(raw_fee), fee_evidence, text),
                }, ensure_ascii=False),
            )
        else:
            _logger.info("Fee extraction response: %s", json.dumps({"post_id": post_id, "raw_fee": None, "fee_evidence": fee_evidence}, ensure_ascii=False))

        stages = event.get("stages")
        if not isinstance(stages, list) or not stages:
            stages = [{"time": event.get("time"), "meet_and_greet_time": event.get("meet_and_greet_time")}]
        if not live:
            declared_times = [stage.get("time") for stage in stages if isinstance(stage, dict)]
            has_valid_time = any(
                (normalized := _normalize_time(value, allow_range=True)) not in (None, "TBA")
                for value in declared_times
            )
            has_invalid_time = any(
                value and _normalize_time(value, allow_range=True) is None
                for value in declared_times
            )
            if not has_valid_time and not has_invalid_time:
                stages = [{"time": "TBA", "_fallback_tba": True}]
        if live and not event_pending:
            confirmed_times = []
            uncertain_time = False
            for candidate in stages:
                if not isinstance(candidate, dict):
                    continue
                candidate_evidence = candidate.get("evidence") if isinstance(candidate.get("evidence"), dict) else {}
                candidate_time = _normalize_time(candidate.get("time"), allow_range=True)
                if _stage_time_is_start_time(
                    candidate_time, event_data.get("start_time"), candidate_evidence.get("time"), text
                ) or _stage_time_is_logistics_time(candidate_evidence.get("time"), text):
                    continue
                if candidate_time and candidate_time != "TBA":
                    if _field_supported(candidate_time, candidate_evidence.get("time"), text):
                        confirmed_times.append(candidate_time)
                    else:
                        uncertain_time = True
                elif candidate.get("time") and candidate_time is None:
                    uncertain_time = True
            if not confirmed_times and not uncertain_time:
                stages = [{
                    "time": "TBA",
                    "meet_and_greet_time": event.get("meet_and_greet_time"),
                    "_fallback_tba": True,
                }]
        event_id, ambiguous_match = _event_id(
            table, post_id, event_index, event_name, event_date, venue
        )
        if ambiguous_match:
            event_pending = True

        for stage_index, stage in enumerate(stages, start=1):
            if not isinstance(stage, dict):
                stage = {}
            stage_evidence = stage.get("evidence") if isinstance(stage.get("evidence"), dict) else {}
            stage_data = {
                "time": "TBA" if stage.get("_fallback_tba") else _normalize_time(stage.get("time"), allow_range=True),
                "meet_and_greet_time": _normalize_meet_and_greet_time(
                    stage.get("meet_and_greet_time"),
                    stage_evidence.get("meet_and_greet_time"),
                    text,
                ) if live else None,
                "entry_benefit": _clean_entry_benefit(stage.get("entry_benefit")) if live else None,
                "fee": _clean_field(stage.get("fee")),
                "ticket_url": _clean_field(stage.get("ticket_url")),
            }
            if live and len(stages) == 1 and source_benefit:
                stage_data["entry_benefit"] = _clean_entry_benefit(source_benefit)
                stage_evidence["entry_benefit"] = source_benefit
            source_meet_and_greet_time, source_meet_and_greet_evidence = (
                _meet_and_greet_time_from_source(schedule_text, stage_index - 1)
                if live else (None, None)
            )
            if source_meet_and_greet_time:
                stage_data["meet_and_greet_time"] = source_meet_and_greet_time
                stage_evidence["meet_and_greet_time"] = source_meet_and_greet_evidence
            source_time, source_time_evidence = _performance_time_from_source(
                schedule_text, stage_index - 1, stage_data["meet_and_greet_time"]
            ) if live else (None, None)
            if source_time:
                stage_data["time"] = source_time
                stage_evidence["time"] = source_time_evidence
            # TBA is an intentional placeholder for a live event without a
            # confirmed performance timetable. It is not the OPEN/START cue
            # itself, even when the source says OPEN / START TBA.
            if stage_data["time"] != "TBA" and (
                _stage_time_is_start_time(
                    stage_data["time"], event_data.get("start_time"), stage_evidence.get("time"), text
                ) or _stage_time_is_logistics_time(stage_evidence.get("time"), text)
            ):
                stage_data["time"] = None
            elif stage_data["time"] is None:
                if stage.get("time"):
                    event_pending = True
            elif not stage.get("_fallback_tba") and not _performance_time_supported(
                stage_data["time"], stage_evidence.get("time"),
                stage_data["meet_and_greet_time"], stage_evidence.get("meet_and_greet_time"), text,
            ):
                event_pending = True
            if stage_data["meet_and_greet_time"] and not _field_supported(stage_data["meet_and_greet_time"], stage_evidence.get("meet_and_greet_time"), text):
                event_pending = True
            for field in ("entry_benefit", "fee", "ticket_url"):
                supported = (
                    _fee_supported(stage_data[field], stage_evidence.get(field), text)
                    if field == "fee"
                    else _field_supported(stage_data[field], stage_evidence.get(field), text)
                )
                if stage_data[field] is not None and not supported:
                    stage_data[field] = None
            if live and stage.get("meet_and_greet_time") and stage_data["meet_and_greet_time"] is None:
                event_pending = True
            if live and stage_data["time"] is None and not event_pending:
                # OPEN/START and other logistics times cannot create a live
                # performance row. Keep only confirmed performance times.
                continue
            row_details = {
                "reason": result.get("reason"),
                "event_evidence": evidence,
                "stage_evidence": stage_evidence,
            }
            old_row, new_row = _store_stage(
                table, event_id, stage_index, event_data, stage_data, post_id, row_details, event_pending
            )
            if old_row:
                changes_by_key[(event_id, stage_index)] = {
                    field: (old_row.get(field), new_row.get(field))
                    for field, _ in _SUMMARY_FIELDS
                    if old_row.get(field) != new_row.get(field)
                }
            keep_keys.add((event_id, stage_index))
        any_pending = any_pending or event_pending

    return any_pending, keep_keys, changes_by_key


_SUMMARY_FIELDS = (
    ("event_name", "Event name"),
    ("date", "Date"),
    ("venue", "Venue"),
    ("open_time", "Open"),
    ("start_time", "Start"),
    ("time", "Performance"),
    ("meet_and_greet_time", "Meet & greet"),
    ("entry_benefit", "Entry benefit"),
    ("fee", "Fee"),
    ("ticket_url", "Ticket"),
)


def _format_extraction_summary(rows, changes_by_key=None):
    changes_by_key = changes_by_key or {}
    lines = []
    for row in rows:
        key = (row.get("event_id"), row.get("stage_id"))
        changes = changes_by_key.get(key)
        if changes is not None:
            lines.append(f"**{row.get('event_name') or 'Event'}** — {row.get('date') or 'Date unknown'} · {row.get('venue') or 'Venue unknown'}")
            if changes:
                for field, label in _SUMMARY_FIELDS:
                    if field in changes:
                        before, after = changes[field]
                        if field == "ticket_url":
                            before = f"<{before}>" if before else None
                            after = f"<{after}>" if after else None
                        lines.append(f"{label}: {before or '—'} → {after or '—'}")
            else:
                lines.append("No event fields changed.")
            lines.append("")
            continue

        lines.append(f"**{row.get('event_name') or 'Event'}** — {row.get('date') or 'Date unknown'} · {row.get('venue') or 'Venue unknown'}")
        times = []
        if row.get("open_time") is not None:
            times.append(f"Open: {row['open_time']}")
        if row.get("start_time") is not None:
            times.append(f"Start: {row['start_time']}")
        if row.get("time") is not None:
            times.append(f"Performance: {row['time']}")
        if times:
            lines.append(" · ".join(times))
        social = []
        if row.get("meet_and_greet_time") is not None:
            social.append(f"Meet & greet: {row['meet_and_greet_time']}")
        if row.get("entry_benefit") is not None:
            social.append(f"Entry benefit: {row['entry_benefit']}")
        if social:
            lines.append(" · ".join(social))
        purchase = []
        if row.get("fee") is not None:
            purchase.append(f"Fee: {row['fee']}")
        if row.get("ticket_url") is not None:
            purchase.append(f"Ticket: <{row['ticket_url']}>")
        if purchase:
            lines.append(" · ".join(purchase))
        lines.append("")
    return "\n".join(lines).rstrip()


def _notify_discord(post_id, pending_review, rows, changes_by_key=None):
    enabled = _parameter(os.environ["DISCORD_NOTIFICATION_ENABLED_PARAMETER"]).strip().lower()
    if enabled not in {"true", "1", "yes", "enabled"}:
        return
    webhook_url = _parameter(os.environ["DISCORD_WEBHOOK_URL_PARAMETER"])
    link = f"<https://x.com/i/web/status/{post_id}>"
    title = "🔎 Extraction needs review" if pending_review else (
        "🔄 Extraction updated" if changes_by_key else "🧾 Extraction complete"
    )
    summary = _format_extraction_summary(rows, changes_by_key)
    message = f"{title}: {link}"
    if summary:
        message += f"\n{summary}"
    request = Request(
        webhook_url,
        data=json.dumps({"content": message}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "SutenekoScheduler/1.0"},
        method="POST",
    )
    with urlopen(request, timeout=4) as response:
        if response.status >= 300:
            raise RuntimeError(f"Discord webhook returned HTTP {response.status}")


def _notify_event_cleanup(post_id):
    enabled = _parameter(os.environ["DISCORD_NOTIFICATION_ENABLED_PARAMETER"]).strip().lower()
    if enabled not in {"true", "1", "yes", "enabled"}:
        return
    webhook_url = _parameter(os.environ["DISCORD_WEBHOOK_URL_PARAMETER"])
    link = f"<https://x.com/i/web/status/{post_id}>"
    message = f"🧹 Event data cleared (classified as non-event): {link}"
    request = Request(
        webhook_url,
        data=json.dumps({"content": message}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "SutenekoScheduler/1.0"},
        method="POST",
    )
    with urlopen(request, timeout=4) as response:
        if response.status >= 300:
            raise RuntimeError(f"Discord webhook returned HTTP {response.status}")


def handler(event, context):
    events_table = _dynamodb.Table(os.environ["EVENTS_TABLE_NAME"])
    posts_table = _dynamodb.Table(os.environ["POSTS_TABLE_NAME"])
    classifications_table = _dynamodb.Table(os.environ["CLASSIFICATIONS_TABLE_NAME"])
    for record in event.get("Records", []):
        if record.get("eventName") not in {"INSERT", "MODIFY"}:
            continue
        image = record.get("dynamodb", {}).get("NewImage", {})
        post_id = image.get("post_id", {}).get("S")
        if not post_id:
            continue

        # Stream records can be retried long after the classification row has
        # changed. Use the current classification so a stale event record does
        # not repeat extraction after a post was corrected to non_event.
        current_classification = classifications_table.get_item(
            Key={"post_id": post_id}
        ).get("Item", {})
        event_type = current_classification.get("event_type")
        if event_type is None:
            event_type = image.get("event_type", {}).get("S")

        if event_type == "non_event":
            try:
                event_data_cleared = _cleanup_post_event_rows(events_table, post_id)
                posts_table.update_item(
                    Key={"post_id": post_id},
                    UpdateExpression="SET failed = :failed REMOVE pending_review",
                    ExpressionAttributeValues={":failed": False},
                )
                if event_data_cleared:
                    _logger.info("Removed obsolete event rows for non-event post: %s", post_id)
            except Exception:
                _logger.exception("Failed to clean event rows for non-event post: %s", post_id)
                try:
                    posts_table.update_item(
                        Key={"post_id": post_id},
                        UpdateExpression="SET failed = :failed REMOVE pending_review",
                        ExpressionAttributeValues={":failed": True},
                    )
                except Exception:
                    _logger.exception("Failed to mark post processing failure: %s", json.dumps({"post_id": post_id}))
                raise
            if event_data_cleared:
                try:
                    _notify_event_cleanup(post_id)
                except (ClientError, HTTPError, URLError, TimeoutError, RuntimeError):
                    _logger.exception("Event cleanup Discord notification failed: %s", json.dumps({"post_id": post_id}))
            continue

        if event_type not in {"live", "other"}:
            continue

        try:
            post = posts_table.get_item(Key={"post_id": post_id}).get("Item", {})
            raw_post = post.get("raw_post") or {}
            text = _original_post_text(raw_post)
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Original post text is missing")
            url_candidates = _ticket_url_candidates(raw_post)
            result = _parse_response(text, post.get("created_at"), event_type, url_candidates)
            pending_review, keep_keys, changes_by_key = _extract_event_rows(
                result, text, post.get("created_at"), post_id, event_type, events_table
            )
            summary_rows = [
                row for row in _rows_for_post(events_table, post_id)
                if (row.get("event_id"), row.get("stage_id")) in keep_keys
            ]
            summary_rows.sort(key=lambda row: (row.get("date") or "", row.get("event_name") or "", row.get("stage_id") or 0))
            if not pending_review:
                _cleanup_post_event_rows(events_table, post_id, keep_keys)
            status = "extracted"
            posts_table.update_item(
                Key={"post_id": post_id},
                UpdateExpression="SET #status = :status, failed = :failed REMOVE pending_review",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":status": status, ":failed": False},
            )
            try:
                _notify_discord(post_id, pending_review, summary_rows, changes_by_key)
            except (ClientError, HTTPError, URLError, TimeoutError, RuntimeError):
                _logger.exception("Extraction Discord notification failed: %s", json.dumps({"post_id": post_id, "status": status}))
            _logger.info("Post extraction completed: %s", json.dumps({"post_id": post_id, "status": status}))
        except Exception:
            _logger.exception("Post extraction failed: %s", json.dumps({"post_id": post_id}))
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
