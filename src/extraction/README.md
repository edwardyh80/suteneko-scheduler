# Extraction (Part 2b)

## Purpose

Extract event and stage details from posts classified as `live` or `other`,
then store one row per event stage. The same emoji guides used in
classification are hints during extraction.

Stored event and stage field values omit emoji except `event_name`. Evidence
keeps the exact source text, including emoji, so each extracted value remains
auditable against the post.

## Trigger and input

An `INSERT` or `MODIFY` to `SutenekoSchedulerClassifications` invokes the
extraction Lambda when `event_type` is `live`, `other`, or `non_event`. Null
classifications are not sent to extraction. The Lambda reads the original
post's `note_tweet.text` when available, otherwise `raw_post.text`, and uses
the classification result as context. It ignores quoted-post content and
does not read linked pages.

## Processing

For `live` and `other` posts, Bedrock extracts one or more events, each with
one or more stages. Multiple performance ranges marked with 🎤 are a hint for
separate stages, but distinct performance times must be confirmed. Do not
invent information absent from the source. A missing live timetable alone
does not require review. When a live event is extracted confidently but has no
confirmed performance time, it gets exactly one stage row with `time: TBA`.
Multiple OPEN/START schedules do not imply multiple performances or stage
rows. If Bedrock returns no event object, extraction creates no event row.

OPEN and START are stored only as `open_time` and `start_time`; they are never
stage performance times. Associate OPEN with explicitly marked `OPEN`, `開場`,
or `入場` times (including `優先入場` and `フリー入場`), and START with
explicitly marked `START` or `開演` times. Do not use nearby or unlabelled
times, sales, ticket distribution, gathering, queue, or performance times for
these fields. Schedule matching is scoped to the event's section in the post.
For multiple matching times for an event, choose the earliest
for each field independently. In a post describing multiple events, keep each
schedule with its event; do not compare schedules across events. The
source-scanning fallback enforces earliest matching times for single-event
extraction; for multiple events, Bedrock assigns each event's schedules using
the prompt. OPEN/START schedules do not create extra events or performance
stages. Multiple
confirmed performance times within one event may create multiple stages. A
venue name containing `ステージ` does not establish a performance time. If no
live performance timetable is confirmed, the single stage uses `TBA`.

Keep 🎤 performance times separate from 📸 meet-and-greet times; never merge
the two lines into one range. When a 🎤 line gives only a performance start,
use the corresponding 📸 start as the performance end if it is later. For
example, `🎤20:15~` with `📸20:55~21:55` gives performance time `20:15-20:55`
and meet-and-greet time `20:55-21:55`. An explicit performance end takes
precedence. The extractor also reads the corresponding 📸 line as the
meet-and-greet time and its source evidence.

For live events, use `TBA` for OPEN or START when that time is unstated. If
either is explicitly TBA, set both to TBA. For non-live events, use `TBA` for
the general event time when no time is stated.

When a post names both an umbrella multi-venue festival area and a specific
location clearly tied to this group's performance schedule, store the specific
location as `venue`. The extractor uses the schedule wording, nearby lines, and
venue markers together; 🎪 and 📍 are clues, not fixed meanings or sufficient
evidence by themselves. A venue elsewhere in the post or for another event
does not take priority. If multiple equally close venue candidates make the
performance location unclear, the source-based preference is not applied and
the model result continues through the existing evidence checks.

For a unique bracketed title with a numeric date immediately before the title
block, a clearly titled preceding line may be joined with the bracketed
subtitle. The exact source title line is retained, including emoji attached
after its closing bracket; emoji are omitted only from fields other than
`event_name`. Date lines and announcement/update wording are excluded. This
source title takes precedence over a model title that omits title characters
or copies only the subtitle.

For `non_event`, remove that post's associations from existing event rows and
delete rows with no remaining source posts. If the post has no event rows, the
cleanup is a no-op. A confident extraction rerun also detaches stale rows no
longer represented by the post. Uncertain results retain existing event data.

For meet-and-greet times, preserve an explicit time range even if `終演後`
also appears in the same source text. Use `END` when the source only gives
`終演後` or specifies an end time without a start time (for example, `~22:10`).
Keep explicit start-to-end ranges (for example, `17:05~18:05`) as ranges.

Fee evidence is stored with the event or stage evidence. The extractor accepts
an exact fee match, or validates each newline-separated evidence snippet
independently against the source and confirms that every monetary amount in the
fee is present in both the evidence and source. This allows fee components
from separate source lines to be joined with newlines even when unrelated
text appears between them. When fee evidence is absent, the fallback checks
that every monetary amount is present in the source.

Emoji guide field interpretation but are not absolute:

| Emoji | Possible meaning |
| --- | --- |
| 📅 | Date |
| 🎪 / 📍 | Possible venue references; context determines which location applies |
| ⏰ | Open/start time for lives; general time for other events |
| 🎤 | Live performance time and possible stage hint |
| 📸 | Meet-and-greet time |
| 🎁 | Entry benefit |
| 🎫 | Fee |
| 🎟️ | Ticket link |

## Data and side effects

Each row in `SutenekoSchedulerEvents` represents one stage; there is no
stages array in the table. Stages for the same event share `event_id` and
event-level details, and each has its own numeric `stage_id`. The table uses
`event_id` as the partition key and `stage_id` as the sort key.

| Field | Meaning |
| --- | --- |
| `event_id` | Deterministic opaque UUID based on the first source post and event position |
| `stage_id` | Stage number, starting at 1 and following source order |
| `event_name` | Required source event name, including title emoji; one outer `『...』` pair at the beginning/end is stripped |
| `date` | Required date normalized to `YYYY-MM-DD` |
| `venue` | Required venue string, preserving source spelling and punctuation; a quote/bracket-style mismatch may be restored from a matching `🎪` or `📍` source line |
| `start_time` | For live events, normalized `HH:mm` or `TBA`; null for non-live events |
| `open_time` | For live events, normalized `HH:mm` or `TBA`; null for non-live events |
| `time` | Live performance time or non-live general time, normalized as `HH:mm`, `HH:mm-HH:mm`, or `TBA`; use `TBA` when the applicable time is unstated |
| `meet_and_greet_time` | Live-event time as `HH:mm`, `HH:mm-HH:mm`, `TBA`, `END`, or null; null for non-live events |
| `entry_benefit` | Attendee benefits from an explicit entry-benefit section or a clearly numbered benefit list under a benefit marker, or null when none is stated. A marker alone is not enough; the listed items must contain benefit text. A standalone `🎟` marker before ticket-class benefits does not end the section. Extraction stops at ticket-sale text, URLs, hashtags, and unrelated promotional prose. If benefits differ by ticket class, preserve every class and its benefits in source order while omitting emoji from the stored value. Preserve the raw source wording, including emoji, in evidence. Convert `➕` to `+` when used as a separator. |
| `fee` | Optional ticket/admission fee text. Preserve ticket-class and country labels alongside their prices. Require a monetary amount or explicit admission-cost term such as `無料` or `1D`; ticket-distribution instructions alone are not a fee. |
| `ticket_url` | Optional first qualifying ticket URL in source order |
| `post_id` | List of X post IDs that refer to the event |
| `details` | Bedrock reasoning and evidence for the row |
| `pending_review` | Boolean indicating extraction uncertainty |

Event names may span adjacent lines. Extraction preserves those line breaks
and emoji attached to title lines. When a post has one unique `『...』` title,
the extractor can join it to a clearly titled preceding line and restores the
exact title line, including trailing emoji, from the source. It strips one
outer `『...』` pair from the event name while preserving brackets within a
multi-line title. If the date evidence is invalid, it can restore a numeric
date only from the non-empty line immediately preceding that unique title.
Candidate event rows whose required name, date, or venue cannot be verified
verbatim are not written, avoiding bad duplicate rows; the extraction remains
marked for review.

If either live-event `open_time` or `start_time` is explicitly `TBA`, both
must be `TBA`; otherwise each unstated field uses `TBA`. `START` only supplies
`start_time`; it is not a performance time.
Exclude ticket-sale, merchandise-sale, arrival, collection, queue, and
admission times from the live performance `time`. When a year is absent, use
the closest future occurrence relative to the post's creation date in Japan
time. Free events may omit `fee`. A ticket URL may be null; exclude media,
quoted-post, venue-access, general event-info, and crowdfunding URLs.

`EventDateNameIndex` supports exact matching by normalized date and event
name. If a later post expands or decorates the title, extraction can also reuse
an event ID when the date and venue match and one title contains the other; an
ambiguous match is sent for review. A match updates stage rows with newly
known values and adds the post ID. If a later extraction produces `TBA` for a
field that already has a concrete value, the existing value is retained; a
concrete newly extracted value can still replace it.

After extraction, the post status advances to `extracted` and the post's
`failed` flag is cleared. Calendar synchronization later advances it to
`processed` when all required event rows are synced.

## Failure and retry behavior

Extraction errors set the post's `failed` flag to true, leave `status` at the
last successful stage, and are re-raised for DynamoDB stream retry. Successful
extraction or non-event cleanup clears `failed`. Discord delivery errors are
logged and do not cause extraction to fail or retry.

## Discord notifications

Send a best-effort X-linked message when extraction completes or needs review,
including a compact summary of each extracted event-stage row: name, date,
venue, available times, benefits, fees, and ticket URL. Open/start share a
line, meet-and-greet/benefit share a line, and fee/ticket share a line. Wrap
both the source-post link and ticket URL in angle brackets in Discord. When an
existing stage row is updated, use `Extraction updated` and list only changed
fields as old-to-new values below the event name/date/current-venue header.
Send
`🧹 Event data cleared (classified as non-event): <https://x.com/i/web/status/{post_id}>`
only when non-event cleanup actually removes the post's association from at
least one event row. Initial non-event classifications with no existing event
data do not send this message. Messages do not include post text. Delivery can
be disabled with the configured Parameter Store setting.

## Status

The extraction flow is deployed. The per-event OPEN/START prompt clarification
in the current source has not yet been deployed. Review flags are reported in
Discord, but a human review and resolution workflow is not implemented.
