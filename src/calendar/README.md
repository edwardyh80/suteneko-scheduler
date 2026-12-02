# Calendar (Part 3)

## Purpose

Synchronize extracted event stages with Google Calendar. Each event-stage row
has its own Calendar event.

## Trigger and input

The Calendar Lambda processes `INSERT`, `MODIFY`, and `REMOVE` records from
the `SutenekoSchedulerEvents` DynamoDB stream. It also listens for post-row
updates where `status` becomes `extracted` and `failed` is false, so it can
mark posts `processed` after every associated event stage has synchronized.

## Processing

For an event-stage row, create, update, or delete the corresponding Calendar
event. Its stable Calendar event ID is derived from `event_id` and `stage_id`,
so retries address the same event. Rows with `pending_review: true` are held
out of Calendar. The post remains `extracted` until review is resolved and
all associated rows are synchronized.

Use the latest associated source post by `created_at` for the description,
preferring `note_tweet.text` and falling back to `raw_post.text`. Ignore
quoted-post and image/video URLs. For long posts, use URL entities from the
outer post if `note_tweet` has none. Convert retained URL entities to direct
destinations and render them as clickable HTML links. Preserve source line
breaks, using one HTML `<br>` for each newline. Append a blank line, `元ポスト：`,
and the full clickable X URL for each associated source post, one per line.

| Calendar field | Source |
| --- | --- |
| `summary` | `event_name`; prefix with `* ` when the event uses `start_time` or `open_time` instead of a performance time range |
| `location` | `venue` |
| `description` | Latest original post text, direct links, and the source-post link block |

For timing, use the extracted `time` range as the event start and end. If it
is missing or `TBA`, use `start_time`; if that is absent, use `open_time`. Use
midnight on the following day as the end time. If none of those times is
available, create an all-day event. Timed events use `Asia/Tokyo`.

## Data and side effects

Calendar synchronization writes a `calendar_sync_fingerprint` to each
successfully synced event-stage row. A source post advances from `extracted`
to `processed` only after every associated event-stage row has the expected
fingerprint. On successful completion, its `failed` flag is false.

## Failure and retry behavior

Calendar API failures set the associated post's `failed` flag to true, leave
its status at the last successful stage, and are re-raised for DynamoDB stream
retry. A successful Calendar operation is recorded with its fingerprint so a
retry does not create a duplicate event. Existing rows are not replayed
automatically; replay or backfill requires an explicit operation.

## Discord notifications

After each successful create, update, or delete, send a best-effort message:

- `📅 Calendar event created: {event_name} ({date})`
- `🔄 Calendar event updated: {event_name} ({date})`
- `🗑️ Calendar event deleted: {event_name} ({date})`

Discord delivery errors are logged and do not undo the Calendar operation or
block post processing. Delivery can be disabled with the configured Parameter
Store setting.

## Status

Implemented and deployed. The service account credentials and target Calendar
ID are stored in AWS Systems Manager Parameter Store at
`/suteneko-scheduler/google-calendar/key` (`SecureString`) and
`/suteneko-scheduler/google-calendar/id`. The service account has edit access
to the target Calendar.
