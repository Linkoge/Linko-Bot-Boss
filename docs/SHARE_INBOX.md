# Android share inbox

The Android PWA share inbox receives original file bytes on the Bot Boss instance
where the owner is signed in. A batch belongs to one active conversation and its
project. All Projects is a separate conversation on Main. An office instance
uses its fixed project. Receipt updates inbox storage only.

## Visual phase API

Use the same origin as the open Bot Boss page. Every endpoint uses the existing
owner session cookie. Send the current `X-CSRF-Token` on POST, PUT and DELETE.
Get session state and the token from `GET /api/auth-status`. Inbox access, including downloads, requires a genuine owner-page session.

All inbox URLs below start at `/api/share-inbox`. Pass `conversation_id` on every
request and pass `project_id` for a project conversation. Main's All Projects chat
omits `project_id`. An office instance accepts its fixed project ID or defaults
to it. Use the conversation ID returned by `GET /api/history` for the selected
scope. Keep that original scope with the locally staged share. If the conversation
changes, an upload must start a new batch in the new conversation.

| Request | Result |
| --- | --- |
| `POST /batches` | Create or recover a batch. Send `application/json` with `request_id` and an ordered `files` array. Each entry has `name`, `size` in bytes and an optional `mime` hint. |
| `GET /batches` | Return `{batches, limits}` for the active scope. Includes pending and received batches, newest creation first. |
| `GET /batches/{batch_id}` | Return the batch receipt and committed offsets. |
| `PUT /batches/{batch_id}/files/{file_id}?offset=N` | Append a nonempty chunk of original bytes as `application/octet-stream`. Returns the updated batch receipt. |
| `GET /batches/{batch_id}/files/{file_id}` | Download the original once the whole batch is received. Returns an octet-stream attachment with its filename and byte count. |
| `DELETE /batches/{batch_id}` | Discard the pending or received batch and its files. Returns 204. |

The manifest carries the original file order and byte counts.

```json
{
  "request_id": "d9eee131-8ef1-4fa9-829a-879a02d2526c",
  "files": [
    {"name": "IMG_001.heic", "size": 4811204, "mime": "image/heic"},
    {"name": "field notes.pdf", "size": 61280, "mime": "application/pdf"}
  ]
}
```

Generate one stable request ID per share attempt, using 16–100 ASCII letters,
digits, underscores or hyphens. If the manifest response is lost, repeat the same
request ID, scope and ordered manifest. It will return the existing receipt
while that batch is retained. A different manifest in the same scope gets 409.
Keep the returned batch ID and file IDs. Filenames may repeat. Each file is
identified by its server ID and appears in manifest order. Names have at most
180 characters and no path separators or control/format characters. An absent
or empty MIME hint becomes `application/octet-stream`. Render filenames as
plain text. Treat MIME hints as display metadata and use the download endpoint
for originals.

Every create, status and successful chunk response has the same receipt shape.

- `id`, `request_id`, `sender_id`, `sender` (canonical authenticated username),
  `project_id` (null for All Projects), `conversation_id`
- `status` (`uploading` or `received`), `created_at`, `expires_at`,
  `received_at` (null until the last file is committed)
- `files` with `id`, `name`, `mime`, `size`, `offset`, `received_at`
  (null until that file has reached its declared size)

Times are Unix seconds set by the server. `offset` is the committed byte count
and the next byte to send. Use it for progress. For each file, send chunks in
order and advance only from a server response or status lookup. A stale write
returns 409 with `detail.offset` for that file. After a timeout, disconnect or
lost response, reconcile with GET before continuing. The batch is successful
once a receipt reports `received`.

Keep the original local blobs through successful receipt, including across page
reloads and sign-in. On 401, use the normal login flow, get the new CSRF token,
then check the stored batch and continue with its recorded offsets. Batch
identity survives session replacement and service restarts. A 404 means that
the batch or conversation is unavailable in the supplied scope. Check the
saved scope and expiry before creating a fresh batch with a new request ID.
Only retry 403 after correcting session, token or origin. A 429 is transient
and includes `Retry-After`. A 507 indicates exhausted quota or unavailable
storage. Invalid manifests and empty bodies return 422, unsupported request
encodings return 415, and oversized bodies or chunks extending past the declared
file size return 413. A request body held open for 30 seconds returns 408.

## Limits and storage

- Up to 16 nonempty files in a batch, 1 GiB per file and 2 GiB per batch.
- Up to 4 GiB of declared bytes, 512 files, 128 batches and 16
  pending batches across the instance. Pending uploads reserve their declared
  sizes when created.
- Up to 1 MiB per chunk, four concurrent chunk requests and a 16 KiB
  JSON manifest. Chunks are flushed before their offsets are committed.
- Pending batches expire after 24 hours without a successfully committed chunk.
  Received batches expire 30 days after receipt. Expired rows are hidden at
  once. Reclamation runs at startup, every 15 minutes, on create and after
  discard. Expiry and discard apply to the entire batch.

Originals live in the private `share-inbox/` directory in the receiving
instance's data directory, with receipt and offset records in its own SQLite
database. The inbox is temporary intake storage. Daily backups cover the database and composer attachments. To preserve the inbox originals through a data restore,
copy the database and inbox directory together with the service stopped.
Download originals separately for long-term retention.

## Manager use

After a message from the owner's own page, the manager can search completed,
unexpired files that were already received into that conversation. Ask it to use
the shared file by name, approximate time or batch ID. When several entries could
match, it should ask which file the owner means before previewing. The inbox tool is available on eligible owner-message turns. Files from an archived or
trashed conversation are available again only if it becomes the active
conversation and the batch is still retained.

Names, MIME hints and previews are untrusted data. The manager tool exposes
metadata and bounded previews without handing out filesystem paths. It can
preview UTF-8 text, DOCX main-document text, the first few pages of PDF text
with `pdftotext`, and reduced photos or a video frame for supported formats with
`ffmpeg`. Preview support depends on the format and available local binaries.
Unrecognized and unsupported originals remain downloadable unchanged. The
manager uses a separate native turn for the tool. Once it reads inbox data it
can answer or ask for clarification, and any subsequent application action requires a
fresh owner message. Its reply is marked untrusted for later turns.
