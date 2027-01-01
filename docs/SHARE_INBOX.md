# Android share inbox

The Android PWA share inbox receives original file bytes on the Bot Boss instance
where the owner is signed in. A batch belongs to one active conversation and its
project. All Projects is a separate conversation on Main. An office instance
uses its fixed project. Receipt updates inbox storage only.

## Share files from Android

1. Open the instance's usual HTTPS address in Chrome and install Bot Boss from
   Chrome's menu. Open the installed app online once so its service worker can
   activate, then open the chat that should receive the files.
2. Select one or more files in Gallery or Files. Tap **Share** and select the
   installed app for that instance. The upload screen shows the instance
   hostname and the destination. On Main, the screen uses the project last
   opened in that Chrome profile, or All Projects if none was saved. On a
   restricted instance it uses the fixed project.
3. Check the destination and tap **Upload files**. Keep the screen open while
   it uploads. The progress bar reflects bytes acknowledged by the server.
   **Upload complete** confirms that every file reached that chat's inbox.
   Open the same chat and ask the manager to use the files when you are ready.

If a transfer stops, reopen the share from the installed app's **Share inbox**
shortcut where available, or visit `/share` on that same origin in Chrome.
Sign in there if prompted and tap **Resume upload** or **Retry upload**. The
screen checks the existing batch before sending bytes again. Once the screen
resolves the destination, later project selections and sign-ins keep that
conversation ID. If the chat was replaced or the server batch expired, open the
intended chat and share the originals again.

The service worker stages the files in Chrome's origin-local IndexedDB. Pending
files survive navigation, reload and session expiry as long as Chrome retains
the site's data. The transfer runs in the foreground and requires the server to
be reachable. Chrome or Android can stop large shares before local staging
finishes. Free storage, avoid clearing site data, and try smaller batches if
Chrome cannot stage the selection. Local records are eligible for cleanup
after 24 hours without a saved update. The browser releases its staged copies
once the server confirms receipt. **Remove from phone** removes the local
copy. Any partial server batch keeps its normal server expiry.

The inbox receives the exact bytes delivered by the source app. If Gallery
offers a conversion option, use its original-file option or select the file in
Files. Uploading updates the inbox only. Sending a chat message is a separate action.

## Install metadata per instance

Distinct origins have separate installations and separate browser storage. The
default name is **Linko Bot Boss**, the short name is **Bot Boss**, and the icons
are the bundled Bot Boss icons. The owner can choose the label and icon on each
instance through its service environment:

- `AI_MANAGER_PWA_NAME` sets the full name and the short name by default.
- `AI_MANAGER_PWA_SHORT_NAME` overrides the short name. Use a compact,
  distinct label so it fits in the Android share picker.
- `AI_MANAGER_PWA_ICON_DIR` points to a directory readable by the service
  user. Supply `pwa-192.png` at 192×192 and `pwa-512.png` and
  `pwa-maskable-512.png` at 512×512. Keep the important artwork of the maskable
  icon in its central safe area. Choose files intended for public display on
  the instance's install surface.

The service loads these settings at startup. For an existing installation,
if Chrome continues showing cached branding, finish any pending shares before
removing and reinstalling the app. Each phone must already be able to reach
and sign in to each chosen origin through its existing access setup.

## Verification

The Chromium browser suite uses a disposable profile and servers. It submits
a multipart navigation through the actual service worker, checks original byte
receipt, interrupts a committed chunk response, expires the session, and
verifies resume and origin and project isolation. Mobile viewport screenshots
show the upload screen in Chromium.

Android Chrome installation, the Android share picker and its icon and label
refresh, Gallery and Files returning multiple originals, high-volume staging,
and background or process-kill behavior require a real Android device check.
On a phone, install two owner-configured origins, share mixed files to each,
check the displayed destination and server receipt, then repeat with a large
video while interrupting and resuming the foreground upload.

## API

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
Parsers run with memory, CPU, descriptor and no-write limits and are stopped after
15 seconds per run; the service log names why one gave no preview.
Unrecognized and unsupported originals remain downloadable unchanged. The
manager uses a separate native turn for the tool. Once it reads inbox data it
can answer or ask for clarification, and any subsequent application action requires a
fresh owner message. Its reply is marked untrusted for later turns.
