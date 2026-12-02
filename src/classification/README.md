# Classification (Part 2a)

## Purpose

Classify each post as `live`, `other`, `non_event`, or uncertain using Amazon
Bedrock. The complete event criteria are described below.

## Trigger and input

An `INSERT` in the `SutenekoSchedulerPosts` DynamoDB stream invokes the
classification Lambda asynchronously. It analyzes `raw_post.note_tweet.text`
when available, falling back to `raw_post.text`. Quoted post content is
ignored. The model is selected with the `BedrockModelId` SAM parameter; the
deployed value is `jp.amazon.nova-2-lite-v1:0`.

## Processing

Bedrock's response is validated before it is stored. A clear non-event
advances the post directly to `processed`; an event or uncertain result
advances it to `classified`. An uncertain result is stored with a null
`event_type` and `pending_review: true`.

Classification analyzes the original post only. Strong event signals include
`本日の#すてキャ`, `本日のすてキャ`, `明日の#すてキャ`, `明日のすてキャ`,
`次回の#すてキャ`, `次回のすてキャ`, `イベント情報`, and similar wording.
`グッズ情報` is a strong non-event signal. Posts containing the exact phrase
`ありがとうございました` are automatically classified as non-events, even if
they also include event details. A bare `ありがとう` inside a title, benefit,
or product name does not trigger this shortcut.

An event needs an explicit numeric calendar date, venue, event name, and time
or explicitly stated TBA. Relative dates such as `明日` do not count. Date,
venue, event name, and time/TBA must all have exact, non-empty verbatim
evidence; the date evidence must contain a valid numeric date, and time
evidence must contain an actual time or explicit TBA wording. Venue wording
must preserve source spelling, spacing, and punctuation. If Bedrock changes
venue quote or bracket style, the classifier may restore the exact venue only
from a matching `🎪` or `📍` source line. If any of these
four fields is missing or unverifiable, the post is classified as a non-event
and does not enter review. Event names are often
inside `『』`; when present, copy the exact text inside the brackets. When a
title spans adjacent lines, preserve all title parts in source order joined by
a newline, including source brackets and omitting decorative emoji. If
Bedrock reformats the title, recover an exact adjacent-line source title
before evidence validation. Fee information and ticket links
are useful but optional. A live performance makes the post `live`, even if it
also includes a meet-and-greet or another activity. An event OPEN/START
schedule is strong evidence for `live`; classify it as `live` in ordinary
cases, especially when performers or guests are listed. A birthday event can
be live; do not classify it as `other` just because it is called `生誕祭`. The
classifier promotes a fully evidenced event with an OPEN/START schedule and
live signals such as performers, guests, or live-ticket wording to `live`.
Use `other` despite OPEN/START only when the post clearly describes a non-live
format such as `オフ会`, `チェキ会`, `撮影会`, or `カフェイベント`. Distinguish
event OPEN/START from ticket-sales, reception, or meet-up times. If several
events are described, classify the post as `live` if any includes a live
performance.

An explicit event-day timetable also supplies time evidence without OPEN/START.
Times under `タイムテーブル`, such as `1部 12:00〜12:45`, count; ticket-sale
and reception times do not. As a narrow safeguard, a Bedrock `non_event` result
is promoted to `other` for a clear photo/cheki/offline event only when the post
has an exact bracketed title, an adjacent numeric event date, a venue on a
`🎪`/`📍` line, and a timed `タイムテーブル`. A performance schedule instead
promotes it to `live`.

For a Bedrock `non_event` result, another narrow fallback can recover an event
announcement only when an announcement cue, adjacent numeric date and bracketed
title, labeled venue, and explicit OPEN/START or performance-time line are all
present. It promotes to `live` only with a live signal or explicit performance
schedule. It restores evidence from exact source substrings and does not treat
a date line as part of the event title.

The `time_or_tba` evidence must be one short, exact, contiguous source
substring; do not combine separate schedule lines. When multiple OPEN/START
schedules are provided, use the schedule with the earliest OPEN time. If no
OPEN time is provided, use the schedule with the earliest START time. Quote
only one exact substring from the selected schedule. This is a single
classification evidence value, not a shared schedule for every event in the
post. Extraction separately assigns each event its own OPEN/START values.

Emoji are hints, not definitive evidence:

| Emoji | Possible meaning |
| --- | --- |
| 📅 | Date |
| 🎪 / 📍 | Primary / secondary venue |
| ⏰ | Open/start time for lives; general time for other events |
| 🎤 | Live performance time |
| 📸 | Meet-and-greet time |
| 🎁 | Entry benefit |
| 🎫 | Fee |
| 🎟️ | Ticket link |

## Data and side effects

Write one row per post to `SutenekoSchedulerClassifications`, keyed by
`post_id`. The row contains `event_type`, Bedrock `details`, and a top-level
`pending_review` boolean. `event_type` is `live`, `other`, `non_event`, or
DynamoDB `NULL` when the result needs review. Event results require all four
evidence fields to be non-empty and match the source text. A missing or
unverifiable field makes the result a non-event. Only classification ambiguity
after all four fields are present can result in `pending_review: true`.

The post row's `failed` flag is cleared after successful classification.
Classification does not store a post-level `pending_review` field.

## Failure and retry behavior

Classification errors set the post's `failed` flag to true, leave `status` at
the last successful stage, and are re-raised for DynamoDB stream retry.
Successful classification clears `failed`. Discord delivery errors are
logged and do not cause classification to fail or retry.

## Discord notifications

Send a best-effort message for each completed result. Messages identify the
classification stage and result, include an angle-bracketed X post URL, and do
not include post text. Uncertain classifications are clearly marked as
needing review. Delivery can be disabled with the configured Parameter Store
setting.

## Status

Implemented and deployed. Review flags are reported in Discord, but a human
review and resolution workflow is not implemented.
