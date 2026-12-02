# Suteneko Scheduler

AWS SAM application that receives X posts, classifies them with Amazon
Bedrock, extracts event details, syncs event stages to Google Calendar, and
sends best-effort Discord notifications.

## Project status

The ingestion, classification, extraction, and Calendar synchronization stages
are deployed in AWS. The current stack uses Python 3.12 in `ap-northeast-1`.
Detailed behavior and data formats are documented by stage:

| Stage | Responsibility | Documentation |
| --- | --- | --- |
| Ingestion | Verify X webhook requests and store standalone posts | [Ingestion](src/ingestion/README.md) |
| Classification (2a) | Classify posts as `live`, `other`, `non_event`, or uncertain | [Classification](src/classification/README.md) |
| Extraction (2b) | Store event and stage rows; remove obsolete rows after confident updates | [Extraction](src/extraction/README.md) |
| Calendar | Create, update, and delete one Calendar event per event-stage row | [Calendar](src/calendar/README.md) |

## Processing flow

X sends post events to the public ingestion Lambda Function URL. New posts are
stored in `SutenekoSchedulerPosts` and trigger classification. Clear
non-event posts finish at `processed`. Event posts advance through
`classified` and `extracted`; they reach `processed` after all associated
event-stage rows sync successfully to Google Calendar.

An uncertain classification is stored with `event_type: null` and
`pending_review: true` in the classification table. An uncertain extraction
is stored with `pending_review: true` on its event row. Classification and
event review flags are separate from the post-level `failed` flag. Review
notifications are sent to Discord, but a human review and resolution workflow
is not implemented. Event rows awaiting review are not sent to Calendar, so
their posts remain at `extracted` until the data is resolved and synchronized.

The post `status` is the last successfully completed stage:
`ingested`, `classified`, `extracted`, or `processed`. The post-level `failed`
boolean indicates a processing error; it does not replace `status`. Successful
stage completion clears `failed`.

When an event post is confidently reclassified as `non_event`, extraction
removes that post's references from event rows and deletes rows with no other
source posts. Confident extraction reruns also detach stale rows, while
uncertain results leave existing event data intact.

## AWS resources

| Resource | Name |
| --- | --- |
| CloudFormation stack | `SutenekoScheduler` |
| Posts table | `SutenekoSchedulerPosts` |
| Classifications table | `SutenekoSchedulerClassifications` |
| Events table | `SutenekoSchedulerEvents` |
| Ingestion Lambda | `SutenekoSchedulerIngestion` |
| Classification Lambda | `SutenekoSchedulerClassification` |
| Extraction Lambda | `SutenekoSchedulerExtraction` |
| Calendar Lambda | `SutenekoSchedulerCalendar` |
| Ingestion Function URL | `https://l7jcbghlks6dmc4b6d7ciklwzm0bwxqb.lambda-url.ap-northeast-1.on.aws/` |

The ingestion Function URL has `AuthType: NONE` and is the configured X
webhook endpoint. X Activity API subscription details are maintained in AWS.

## Notifications and configuration

All stage notifications to Discord are best effort. A delivery failure is
logged but does not fail processing or trigger a retry. Notification delivery
can be disabled using the configured Parameter Store setting.

Runtime secrets and settings are stored in AWS Systems Manager Parameter Store;
do not commit their values to this repository. The application uses these
parameters:

- `/suteneko-scheduler/x/oauth1/bearer-token`
- `/suteneko-scheduler/x/oauth1/consumer-key`
- `/suteneko-scheduler/x/oauth1/consumer-key-secret`
- `/suteneko-scheduler/x/oauth2/client-secret`
- `/suteneko-scheduler/discord/webhook-url`
- `/suteneko-scheduler/discord/notification-enabled`
- `/suteneko-scheduler/google-calendar/key` (`SecureString`)
- `/suteneko-scheduler/google-calendar/id`

Classification and extraction use the `jp.amazon.nova-2-lite-v1:0` Japan
inference profile.

## Build and deploy

```sh
sam build
sam deploy
```

`samconfig.toml` provides the stack name and AWS Region.
