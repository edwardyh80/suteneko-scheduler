# Part 2a: Classification

This component uses a Lambda function and Amazon Bedrock to classify each
newly ingested post as an event or non-event. The raw posts table's DynamoDB
INSERT stream invokes the classifier asynchronously. Event posts have a
`live` or `other` type, and classification results are written to
`SutenekoSchedulerClassifications` (`post_id` key, nullable `event_type`, and
`details` containing Bedrock's full classification payload).

After a clear classification, the classifier updates the post's status in
`SutenekoSchedulerPosts` to `classified`. If Bedrock is unsure whether the
post qualifies as an event or whether a qualifying event is live, it records
`pending_review`. If classification raises an error, it records `failed` and
re-raises so the DynamoDB stream can retry the record.

For each completed classification, the Lambda sends a Discord message with
the result/status and X post link, without including post text. Delivery uses
the existing `DISCORD_NOTIFICATION_ENABLED_PARAMETER` setting and webhook URL.
Discord delivery errors are logged and do not prevent the classification from
being recorded.

## Classification criteria

Analyze only the standalone/original post content. Do not use quoted post
content as evidence.

### Event signals

These phrases are strong indications of an event post, including similar
wording:

- `本日の#すてキャ`, `本日のすてキャ`
- `明日の#すてキャ`, `明日のすてキャ`
- `次回の#すてキャ`, `次回のすてキャ`
- `イベント情報`

### Non-event signals

These phrases are strong indications of a non-event post, including similar
thank-you wording:

- `グッズ情報`
- `ありがとう` and similar thank-you messages

Signals are hints and must be evaluated together with the qualification
requirements below.

### Requirements for an event classification

An event post must include all of the following:

- A date
- A venue
- An event name (often enclosed in `『』`)
- Either a time or an explicit statement that the time is to be announced
  (`TBA`)

The classifier must include verbatim evidence from the original post for each
of these four requirements before it can return `live` or `other`. If any
required detail is missing or cannot be verified in the post text, it cannot
be accepted as an event; contradictory or uncertain results go to
`pending_review`.

Fee details and a ticket-purchase link are strong supporting signals, but are
not required because some events are free.

### Distinguishing live and other events

Classify an event as `live` if it includes any live performance, even when it
also includes non-live activities such as a meet-and-greet. Lives usually
include OPEN/START or actual live time, plus a meet-and-greet (`特典会`) time.
The detailed timetable may be announced later. Lives often include an entry
benefit (`入場特典`), but this is not required.

Classify an event as `other` when it has no live performance. Examples of
non-live events include `オフ会`, `チェキ会`, `撮影会`, and `カフェイベント`.
Non-live events usually provide one general time.

A post may describe multiple events, but mixed live and non-live event types
are not expected. If the post describes multiple events and any includes a
live performance, classify the post as `live`.

The following emoji can help identify fields, but are not definitive evidence:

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

## Result

Each classification item has this shape:

```json
{
  "post_id": "1234567890123456789",
  "event_type": "live",
  "details": {
    "event_type": "live",
    "needs_review": false,
    "details": {
      "reason": "...",
      "evidence": {}
    }
  }
}
```

`post_id` is the table's string partition key. Always include `event_type`:
store DynamoDB `NULL` for a non-event, or `live` or `other` for an event.
For an uncertain result, set `event_type` to DynamoDB `NULL` and set
`details.needs_review` to `true`; a clear non-event also has a null
`event_type`, with `details.needs_review` set to `false`. Store Bedrock's full
structured response in `details`. DynamoDB is schemaless for non-key
attributes, so `event_type` and `details` do not need to be declared in the
CloudFormation `AttributeDefinitions`.

The Bedrock model ID is configured by the `BedrockModelId` SAM parameter.
