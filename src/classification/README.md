# Classification (Part 2a)

## Purpose

Classify each post as a non-event, a `live` event, or an `other` event. If
Bedrock is unsure, mark the post for review.

## Trigger / Input

The `SutenekoSchedulerPosts` DynamoDB INSERT stream invokes this Lambda
asynchronously. It analyzes only `raw_post.text`; quoted post content is
ignored. The Bedrock model is configured with the `BedrockModelId` SAM
parameter (default `amazon.nova-lite-v1:0`).

## Output / Side effects

The Lambda writes one item per post to `SutenekoSchedulerClassifications`:

```json
{
  "post_id": "1234567890123456789",
  "event_type": "live",
  "details": {
    "event_type": "live",
    "needs_review": false,
    "details": {
      "reason": "...",
      "evidence": {
        "date": "...",
        "venue": "...",
        "event_name": "...",
        "time_or_tba": "..."
      }
    }
  }
}
```

`post_id` is the string partition key. `event_type` is always present: DynamoDB
`NULL` for a non-event or review case, otherwise `live` or `other`. `details`
contains Bedrock's structured response. A live or other result is accepted
only when the original post contains verbatim evidence for its date, venue,
event name, and time or TBA. Unsupported or contradictory event labels are
sent to `pending_review`.

The post status in `SutenekoSchedulerPosts` becomes `classified` for a clear
result, `pending_review` when Bedrock abstains or required evidence cannot be
verified, and `failed` if classification processing raises an error. Stream
errors are re-raised so AWS can retry them.

For each completed classification, the Lambda sends a best-effort Discord
message with the stage and result plus an angle-bracketed X link. It does not
include post text. Notification delivery errors are logged without failing
classification.

## Classification criteria

Analyze the standalone/original post only. Quoted post content is not evidence.

Strong event signals include `本日の#すてキャ`, `本日のすてキャ`,
`明日の#すてキャ`, `明日のすてキャ`, `次回の#すてキャ`,
`次回のすてキャ`, `イベント情報`, and similar wording. Strong non-event
signals include `グッズ情報` and `ありがとう` or similar thank-you messages.
These are hints and do not override the event requirements.

An event must include all four elements: date, venue, event name (often
enclosed in `『』`), and a time or explicit TBA. The classifier must quote
verbatim evidence from the post for each element. Fee information and a ticket
link are useful signals but are not required.

Classify an event as `live` if it includes any live performance, including
when it is combined with a meet-and-greet or other activity. Otherwise use
`other`; examples include `オフ会`, `チェキ会`, `撮影会`, and
`カフェイベント`. If a post describes several events and any includes a
live performance, classify the post as `live`.

Lives often include OPEN/START or performance time, a meet-and-greet
(`特典会`) time, and an entry benefit (`入場特典`), but the detailed timetable
and entry benefit are not required. Non-live events usually have a general
time.

Emoji are hints, not definitive evidence:

| Emoji | Possible meaning |
| --- | --- |
| 📅 | Date |
| 🎪 / 📍 | Primary / secondary venue |
| ⏰ | Open/start time for lives; general time for other events |
| 🎤 | Live time |
| 📸 | Meet-and-greet time |
| 🎁 | Entry benefit |
| 🎫 | Fee |
| 🎟️ | Ticket link |

## Status

Implemented and deployed. `pending_review` records are flagged and reported
in Discord; a human review and resolution workflow is not implemented.
