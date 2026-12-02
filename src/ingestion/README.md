# Ingestion (Part 1)

## Purpose

Accept X Activity API post events, validate them, and store eligible standalone
posts for downstream processing.

## Trigger and input

X calls the public Lambda Function URL. The handler supports X webhook CRC
challenges and validates POST signatures with secrets from AWS Systems Manager
Parameter Store. It accepts `post.create` and `post.quote.create`; unsupported
events, replies, and reposts are acknowledged without storing a post.

## Processing

Posts are stored idempotently by X post ID. A duplicate delivery does not
create another row or send another ingestion notification. The post's original
payload is retained so later stages can use `note_tweet.text` when available
and otherwise fall back to `raw_post.text`.

## Data and side effects

New rows in `SutenekoSchedulerPosts` contain `post_id`, `raw_post`, nullable
`quoted_post`, `created_at`, `ingested_at`, `status: "ingested"`, and
`failed: false`. Classification is triggered by the new row's DynamoDB stream
record.

## Failure and retry behavior

Invalid signatures are rejected. Storage or request-processing errors return
an error response so X may retry the webhook. Idempotent writes make duplicate
deliveries safe. Discord delivery errors do not fail ingestion or cause a
retry.

## Discord notifications

After a new post is stored, send the best-effort message
`📥 Ingestion complete: <https://x.com/i/web/status/{post_id}>`. The message
contains the X post link and no post text. Discord delivery can be disabled
with the configured Parameter Store setting.

## Status

Implemented and deployed. X Activity API subscription details are maintained
in AWS rather than in this repository.
