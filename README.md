# Suteneko Scheduler

AWS SAM application that receives X posts, stores them in DynamoDB, classifies
them with Amazon Bedrock, and sends best-effort Discord notifications.

## Deployed stack

- Stack: `SutenekoScheduler`
- Region: `ap-northeast-1` (Tokyo)
- Template: `template.yaml`
- Runtime: Python 3.12

## Resources

| Resource | Name |
| --- | --- |
| Raw posts table | `SutenekoSchedulerPosts` |
| Classifications table | `SutenekoSchedulerClassifications` |
| Ingestion Lambda | `SutenekoSchedulerIngestion` |
| Classification Lambda | `SutenekoSchedulerClassification` |
| Ingestion Function URL | `https://l7jcbghlks6dmc4b6d7ciklwzm0bwxqb.lambda-url.ap-northeast-1.on.aws/` |

The public ingestion Function URL (`AuthType: NONE`) is the X webhook
endpoint. See the stage READMEs for behavior and data details:

- [Ingestion](src/ingestion/README.md)
- [Classification](src/classification/README.md)
- [Extraction](src/extraction/README.md)
- [Calendar](src/calendar/README.md)

## Post status lifecycle

Supported status values are `ingested`, `classified`, `extracted`,
`processed`, `failed`, and `pending_review`. In the deployed implementation,
ingestion sets `ingested`; classification sets `classified`, `pending_review`
when Bedrock abstains or evidence is incomplete, or `failed` when processing
errors occur. Extraction and processing are not implemented yet.

## Discord notifications

Ingestion and classification notifications are best effort. Delivery failures
are logged and do not fail their stage or trigger retries. The messages contain
the X post link but not post text. Notification delivery can be disabled via
the existing Parameter Store setting.

## Configuration and secrets

The Lambda functions read these Parameter Store values at runtime:

- `/suteneko-scheduler/x/oauth1/consumer-key-secret`
- `/suteneko-scheduler/x/oauth2/client-secret`
- `/suteneko-scheduler/discord/webhook-url`
- `/suteneko-scheduler/discord/notification-enabled`

The X setup also uses `/suteneko-scheduler/x/oauth1/bearer-token` and
`/suteneko-scheduler/x/oauth1/consumer-key`. Do not store parameter values in
this repository.

The `BedrockModelId` SAM parameter defaults to `amazon.nova-lite-v1:0`.

## Build and deploy

```sh
sam build
sam deploy
```

`samconfig.toml` sets the stack name and region.
