# Ingestion (Part 1)

## Purpose

Receive X Activity API post events, store standalone posts, and notify Discord.

## Trigger / Input

X calls the public Lambda Function URL. The handler supports X webhook CRC
challenge requests and validates POST request signatures using secrets from
AWS Systems Manager Parameter Store. It accepts `post.create` and
`post.quote.create`, and filters out replies and reposts.

## Output / Side effects

New posts are written idempotently to `SutenekoSchedulerPosts`, keyed by the
X `post_id`. Each item includes `raw_post`, nullable `quoted_post`,
`created_at`, `ingested_at`, and `status: "ingested"`.

For a newly inserted post, it sends a best-effort Discord notification:
`📥 Ingestion complete: <link>`. The message contains only the X post link.
Delivery failures are logged and do not fail the webhook request or cause X
to retry.

## Status

Implemented and deployed. X Activity API subscription details and deployment
configuration are maintained in AWS, not in this component README.
