# Delivery and read semantics

This document describes the observable behavior of the Linux WeChat
channel: what a send result means, when a retry is safe, how idempotency is
scoped, and how reads behave when the database is available or not. It is the
behavioral companion to the API overview in [README.md](../README.md).

## Scope

- **Reads** use decrypted copies of the official Linux WeChat client's SQLite
  databases.
- **Writes** are performed through the running official Linux WeChat client
  using AT-SPI and X11 input events. No protocol implementation, process
  injection, or patched client is involved.
- The channel is **single-conversation** and is tested with WeChat
  `4.1.13.29`. Group chats are not implemented.
- The project includes the bridge, the read-only database layer, and a Python
  HTTP client. It does not include reply generation, memory, or scheduling.

## Send results

Every send returns a `SendResult`: `status`, `may_have_sent`, `code`, `why`,
and `client_msg_id`.

| status | may_have_sent | meaning | retry? |
|---|---|---|---|
| `sent` | true | The database contains the message (or an earlier successful attempt with the same id was replayed). | not needed |
| `unconfirmed` | true | Enter was injected, but the bridge could not confirm the message in the database within its wait. | **no** |
| `maybe_sent` | true | The operation failed after input may already have been accepted. | **no** |
| `not_sent` | false | The message was not entered into the input box. | only for transient causes; inspect `why` |
| `failed` | false | Explicit non-retryable failure defined by the contract. The current Linux send paths do not normally emit it. | no |

The client resolves ambiguous outcomes toward **not duplicating** a message.
`unconfirmed` and `maybe_sent` are never retried automatically. A retry can
return the cached result of an earlier attempt; in that case `why` is often
`already_sent`.

`not_sent` normally means the request can be retried with the same
`client_msg_id`. A multi-part `SendRequest` is currently rejected as
`not_sent` with `why=multi_part_unsupported`; that case is permanent and
should not be retried.

## What confirms a send

- The bridge takes the conversation, injects the message, presses Enter, and
  then polls the decrypted database for confirmation. `sent` means that
  lookup succeeded; OCR text is not used as proof for the write path.
- For `unconfirmed`, the Python client starts a background database check
  using the message id before the send and the send time. It only matches
  messages after that baseline with the expected kind (or exact text for
  text messages), so an old message with the same text is not treated as
  confirmation.
- The background check updates `verify_status`; it does **not** rewrite the
  original `SendResult`. The documented retry rule still applies.

## Idempotency

- The idempotency key is `(kind, canonical chat, client_msg_id)`.
- The canonical chat is resolved through the contact database, so display
  names and aliases of the same account produce the same key. If the database
  is unavailable, the bridge falls back to the raw chat string.
- `SendRequest` generates a `client_msg_id` when one is not supplied. Direct
  `send_file` / `send_image` / `send_voice` helpers also generate one. The id
  is returned in `SendResult.client_msg_id`; a retry must reuse that value.
  Calling a helper again without the id creates a new id and is not a
  retry.
- The bridge persists idempotency records under `_shots/`. Records are valid
  for 10 minutes and the newest 100 entries per kind are kept. A replay
  within the window returns the cached result; an old record may have been
  dropped.
- Send operations are serialized by a process-wide lock. This makes the
  idempotency check and the UI action atomic, but a slow send also delays
  other sends. Reads and the HTTP server itself are not part of that lock.
- Idempotency state written by older versions without a chat component is
  discarded on load.

## Reads

- `GET /messages` reads the database when possible. Rows carry `id` (the
  database `local_id`), `time`, `side` (`me` / `them`), and, where available,
  `kind`, `file_id`, and media metadata.
- `since_id` is a database cursor: only messages with a larger `id` are
  returned. `limit` caps the result size.
- If the database read fails, the bridge may fall back to OCR only after
  confirming that the requested conversation is the one currently open.
  Such responses have `source: "ocr"`. OCR rows carry a negative synthetic
  `id`, a capture time, and `source`. The synthetic ids are valid only for
  that screen snapshot; they are not durable history ids. `limit` applies;
  `since_id` is a database cursor and is ignored for OCR responses, which is
  reported with `since_id_ignored: true`.
- If the requested conversation is not open, the bridge returns an error
  instead of returning another conversation's OCR text.
- The Python client keeps the latest read failure in
  `LinuxChannel.last_read_error` and the last source in `last_source`. Poll
  events preserve the row's `kind`; older code hard-coded `text`.

## Health

- `GET /health` on the bridge requires the same token as other endpoints. It
  reports window, login, database, and key health without OCR, screenshots,
  or moving the window. It does not expose conversation names.
- `LinuxChannel.health()` reports the client object's most recent send
  state. It is not a bridge probe.
- `LinuxChannel.bridge_health()` requests `/health` with the token and a
  timeout. On success it returns the bridge JSON; on failure it returns
  `{"ok": false, "err": ..., "kind": "timeout" | "connect" | "http" | "bad_json"}`
  rather than raising.

## Asynchronous jobs

- Only file and image sends support `async=1`. The bridge returns a `job_id`
  and exposes the result through `GET /job?id=...`.
- Jobs are an in-process table with a count limit (`WLC_JOBS_MAX`, default
  100) and a time-to-live (`WLC_JOBS_TTL`, default 3600 seconds for completed
  or failed jobs). They are **not persisted**; `job_id` values are lost when
  the bridge restarts.
- If a job is lost, retain `client_msg_id` and replay the request with that
  same id; the idempotency store decides whether a new action is needed.

## Media

- Inbound media: file cards, decrypted images, voice (SILK), and stickers
  (decrypted from the emoticon cache) are described in
  [README.md](../README.md).
- Outbound media: files use a `text/uri-list` paste, images are converted to
  PNG when necessary and pasted as an image, and WAV voice messages are sent
  by routing a recording source-output to `paplay`. Voice over 60 seconds is
  split into 50-second parts; the maximum is 300 seconds.
- Speech-to-text (ASR) is not included. Outbound sticker sending is not
  implemented.

## Boundaries

- The operating assumption is a logged-in Linux WeChat `4.1.13.29` window at
  a normalized `916x666` geometry under Xvfb. Window movement is corrected by
  normalization and button positions are ratio-based, but UI changes in a new
  WeChat version can still break the automation.
- There is no persistent outbound queue, no group-chat support, and no
  background resubmission after an ambiguous result.
- The bridge binds to `127.0.0.1` by default and requires a token on every
  endpoint. Decrypted database and inbox files are plaintext on disk and are
  given restrictive permissions, but they still need a controlled location
  and cleanup.
- Client automation can violate the platform's terms and carries account
  risk. The repository does not provide 24-hour continuous-run evidence.
