# Suteneko Scheduler

AWS SAM scaffold for ingesting X posts into DynamoDB and notifying Discord.

## Deployed stack

- Stack name: `SutenekoScheduler`
- Region: `ap-northeast-1` (Tokyo)
- SAM template: `template.yaml`

## Resource names

| Resource | Name |
| --- | --- |
| DynamoDB table | `SutenekoSchedulerPosts` |
| Ingestion Lambda | `SutenekoSchedulerIngestion` |
| Ingestion Function URL | `https://l7jcbghlks6dmc4b6d7ciklwzm0bwxqb.lambda-url.ap-northeast-1.on.aws/` |

The Function URL is public (`AuthType: NONE`) so X can call it. The ingestion
handler implements X webhook CRC challenge responses and HMAC signature
validation. It expects X Activity API v2 event envelopes, accepts `post.create`
and `post.quote.create`, filters out reposts and replies, stores posts
idempotently, and sends optional Discord notifications containing only the X
post link (no post text).

## Parameter Store inputs

The ingestion function reads these existing parameter names at runtime:

- `/suteneko-scheduler/x/oauth1/consumer-key-secret`
- `/suteneko-scheduler/x/oauth2/client-secret`
- `/suteneko-scheduler/discord/webhook-url`
- `/suteneko-scheduler/discord/notification-enabled`

The X setup call used `/suteneko-scheduler/x/oauth1/bearer-token`. The X
consumer key is at `/suteneko-scheduler/x/oauth1/consumer-key`.

Do not put parameter values in this repository. The Lambda reads signing
secrets at runtime and does not log parameter values.

## Current implementation status

Part 1 is deployed with webhook CRC/signature validation, post filtering,
DynamoDB writes, and Discord notifications.

Part 2 is split into two stages:

- **2a: Classification** — a Lambda classifies each post as an event or
  non-event. Event posts are further classified as `live` or `other`; results
  are stored in a separate DynamoDB table. Classification will use Amazon
  Bedrock. The classification criteria and model configuration are pending.
- **2b: Extraction** — details to be defined after classification.

Calendar functionality is also not included yet.

Post `status` values are `ingested`, `classified`, `extracted`, `processed`,
`failed`, and `pending_review`. In the current implementation, ingestion sets
`ingested`, and the classification Lambda sets `classified` after success or
`pending_review` when Bedrock abstains, or `failed` after an error. The
classification Lambda sends a Discord message for every completed result
unless notifications are disabled in Parameter Store. Extraction and
processing are not implemented yet.

The X webhook is registered and currently reports valid. The active X Activity
API subscription listens for the target account's `post.create` event:

- X user ID: `1580223465663385600` (`SUTENEKO_CATS`)
- X webhook ID: `2127673503113732097`
- X subscription ID: `2127673558138777600`

X's `post.create` event includes standalone posts, replies, quote posts, and
reposts; the handler drops replies and reposts. The webhook callback can also
accept `post.quote.create` events, but no such subscription is configured. X
subscriptions require account/app access. Follow X's current access and
billing requirements. No EventBridge polling schedule is defined.

SAM also created its deployment-artifact bucket in the separate
`aws-sam-cli-managed-default` stack:
`aws-sam-cli-managed-default-samclisourcebucket-h6pw0e3eiukk`.

The ingestion Lambda reads the webhook signing secrets and Discord settings
from Parameter Store at runtime. The Lambda role has scoped `ssm:GetParameter`
access. The configured SecureStrings use the AWS managed `alias/aws/ssm` key.

Discord notifications are best effort in both ingestion and classification.
Delivery failures are logged and do not fail ingestion or classification; no
notification retry is attempted.

## Build and deployment

Build locally with:

```sh
sam build
```

`samconfig.toml` sets the stack name and region.

