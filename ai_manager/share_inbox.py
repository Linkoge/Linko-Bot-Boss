"""Durable, conversation-scoped receipt of original files. No chat or queue side effects."""
import asyncio
import hashlib
import logging
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.requests import ClientDisconnect

from .auth import digest
from .db import new_id

MIB = 1024 * 1024
CHUNK_BYTES = MIB
MANIFEST_BYTES = 16 * 1024
MAX_FILE_BYTES = 1024 * MIB
MAX_BATCH_BYTES = 2 * MAX_FILE_BYTES
MAX_INBOX_BYTES = 4 * MAX_FILE_BYTES
MAX_BATCH_FILES = 16
MAX_FILES = 512
MAX_BATCHES = 128
MAX_PENDING = 16
MAX_CONCURRENT = 4
BODY_SECONDS = 30
PARTIAL_SECONDS = 24 * 3600
RECEIPT_SECONDS = 30 * 24 * 3600
CLEANUP_SECONDS = 15 * 60
ID = re.compile('[0-9a-f]{32}')
MIME = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")
LOG = logging.getLogger(__name__)


class Original(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    name: str = Field(min_length=1, max_length=180)
    size: int = Field(gt=0, le=MAX_FILE_BYTES)
    mime: str = Field(default='application/octet-stream', max_length=127)

    @field_validator('name')
    @classmethod
    def display_name(cls, name):
        if (not name.strip() or name in {'.', '..'} or any(
                c in '/\\' or unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in name)):
            raise ValueError('Invalid filename')
        return name

    @field_validator('mime')
    @classmethod
    def mime_hint(cls, mime):
        mime = mime.lower() or 'application/octet-stream'
        if not MIME.fullmatch(mime):
            raise ValueError('Invalid MIME hint')
        return mime


class Manifest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{16,100}$')
    files: list[Original] = Field(min_length=1, max_length=MAX_BATCH_FILES)


@dataclass(frozen=True)
class Scope:
    project_id: str | None
    conversation_id: str

    @property
    def params(self):
        return self.project_id, self.conversation_id


def scope_error():
    return HTTPException(404, 'Share inbox or batch unavailable in this chat')


def owner(conn):
    return conn.execute('SELECT id,username FROM owner').fetchone()


def authenticated_owner(conn, token_hash):
    row = conn.execute("""SELECT id,username FROM owner WHERE EXISTS(
        SELECT 1 FROM sessions WHERE token_hash=? AND expires_at>?)""", (token_hash, time.time())).fetchone()
    if not row:
        raise HTTPException(401, 'Login required')
    return row


def require_scope(conn, scope):
    if not conn.execute("""SELECT 1 FROM conversations c LEFT JOIN projects p ON p.id=c.project_id
        WHERE c.project_id IS ? AND c.id=? AND c.context=coalesce(c.project_id,'global')
        AND (c.project_id IS NULL OR p.status!='removed')""", scope.params).fetchone():
        raise scope_error()


def file_info(row):
    return {key: row[key] for key in ('id', 'name', 'mime', 'size', 'offset', 'received_at')}


class Inbox:
    def __init__(self, db):
        self.db = db
        self.root = db.path.parent / 'share-inbox'
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.root.chmod(0o700)
        self.upload_slots = asyncio.Semaphore(MAX_CONCURRENT)
        self.preview_slots = asyncio.Semaphore(2)

    def path(self, identifier):
        return self.root / identifier

    @staticmethod
    def _batch(conn, sender, scope, identifier):
        batch = conn.execute("""SELECT * FROM share_batches WHERE id=? AND sender_id=? AND sender=?
            AND project_id IS ? AND conversation_id=? AND expires_at>?""",
                             (identifier, *sender, *scope.params, time.time())).fetchone()
        if not batch:
            raise scope_error()
        return batch

    @staticmethod
    def _file(conn, batch_id, identifier):
        item = conn.execute('SELECT * FROM share_files WHERE batch_id=? AND id=?', (batch_id, identifier)).fetchone()
        if not item:
            raise scope_error()
        return item

    @staticmethod
    def _receipt(conn, batch):
        files = conn.execute('SELECT * FROM share_files WHERE batch_id=? ORDER BY position', (batch['id'],))
        return {
            **{key: batch[key] for key in ('id', 'request_id', 'sender_id', 'sender', 'project_id',
                                           'conversation_id', 'created_at', 'expires_at', 'received_at')},
            'status': 'received' if batch['received_at'] is not None else 'uploading',
            'files': [file_info(row) for row in files],
        }

    def clean(self):
        # Expire metadata first. A crash before unlink leaves an orphan, never a live receipt with missing bytes.
        with self.db.transaction() as conn:
            conn.execute('DELETE FROM share_batches WHERE expires_at<=?', (time.time(),))
        with self.db.transaction() as conn:
            live = {row['id'] for row in conn.execute('SELECT id FROM share_files')}
            for path in self.root.iterdir():
                if ID.fullmatch(path.name) and path.name not in live:
                    path.unlink(missing_ok=True)

    async def maintain(self):
        while True:
            await asyncio.sleep(CLEANUP_SECONDS)
            try:
                await asyncio.to_thread(self.clean)
            except (OSError, sqlite3.Error):
                LOG.exception('Share inbox cleanup failed')

    def create(self, token_hash, scope, body):
        total = sum(file.size for file in body.files)
        if total > MAX_BATCH_BYTES:
            raise HTTPException(413, 'Share batch exceeds 2 GiB')
        self.clean()
        with self.db.transaction() as conn:
            sender = authenticated_owner(conn, token_hash)
            require_scope(conn, scope)
            conn.execute('DELETE FROM share_batches WHERE expires_at<=?', (time.time(),))
            manifest_hash = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
            existing = conn.execute('SELECT * FROM share_batches WHERE sender_id=? AND sender=? AND request_id=?',
                                    (*sender, body.request_id)).fetchone()
            if existing:
                if (existing['project_id'], existing['conversation_id']) != scope.params:
                    raise scope_error()
                if existing['manifest_hash'] != manifest_hash:
                    raise HTTPException(409, 'Request ID already used with different files')
                return self._receipt(conn, existing)
            batches, pending = conn.execute(
                'SELECT count(*), count(*) FILTER (WHERE received_at IS NULL) FROM share_batches').fetchone()
            count, reserved = conn.execute('SELECT count(*), coalesce(sum(size), 0) FROM share_files').fetchone()
            if (batches >= MAX_BATCHES or pending >= MAX_PENDING or count + len(body.files) > MAX_FILES
                    or reserved + total > MAX_INBOX_BYTES):
                raise HTTPException(507, 'Share inbox quota reached. Remove a batch or wait for expiry.')
            identifier, now = new_id(), time.time()
            conn.execute("""INSERT INTO share_batches(id,request_id,manifest_hash,sender_id,sender,project_id,
                conversation_id,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                         (identifier, body.request_id, manifest_hash, *sender, *scope.params, now, now + PARTIAL_SECONDS))
            conn.executemany('INSERT INTO share_files(id,batch_id,position,name,mime,size) VALUES(?,?,?,?,?,?)',
                             ((new_id(), identifier, index, file.name, file.mime, file.size)
                              for index, file in enumerate(body.files)))
            return self._receipt(conn, self._batch(conn, sender, scope, identifier))

    def list(self, token_hash, scope):
        with closing(self.db.connect()) as conn:
            conn.execute('BEGIN')
            sender = authenticated_owner(conn, token_hash)
            require_scope(conn, scope)
            rows = conn.execute("""SELECT * FROM share_batches WHERE sender_id=? AND sender=?
                AND project_id IS ? AND conversation_id=? AND expires_at>? ORDER BY created_at DESC,id""",
                                (*sender, *scope.params, time.time()))
            return [self._receipt(conn, batch) for batch in rows]

    def status(self, token_hash, scope, batch_id):
        with closing(self.db.connect()) as conn:
            conn.execute('BEGIN')
            sender = authenticated_owner(conn, token_hash)
            require_scope(conn, scope)
            return self._receipt(conn, self._batch(conn, sender, scope, batch_id))

    def remove(self, token_hash, scope, batch_id):
        with self.db.transaction() as conn:
            sender = authenticated_owner(conn, token_hash)
            require_scope(conn, scope)
            self._batch(conn, sender, scope, batch_id)
            conn.execute('DELETE FROM share_batches WHERE id=?', (batch_id,))
        # The delete is committed. Periodic cleanup retries any failed unlink.
        try:
            self.clean()
        except (OSError, sqlite3.Error):
            LOG.exception('Share inbox cleanup after delete failed')

    def _write(self, item, data):
        path = self.path(item['id'])
        offset = item['offset']
        # The committed offset is authoritative. A crash between fsync and the DB commit may leave a tail.
        flags = os.O_WRONLY | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags if offset else flags | os.O_CREAT, 0o600), 'wb') as file:
            if os.fstat(file.fileno()).st_size < offset:
                raise HTTPException(503, 'Stored upload is incomplete. Remove the batch and start again.')
            file.truncate(offset)
            file.seek(offset)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if not offset:
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def append(self, token_hash, scope, batch_id, file_id, offset, data):
        with self.db.transaction() as conn:
            sender = authenticated_owner(conn, token_hash)
            require_scope(conn, scope)
            self._batch(conn, sender, scope, batch_id)
            item = self._file(conn, batch_id, file_id)
            if offset != item['offset'] or item['received_at'] is not None:
                raise HTTPException(409, {'message': 'Upload offset changed', 'offset': item['offset']})
            end = offset + len(data)
            if end > item['size']:
                raise HTTPException(413, 'Chunk exceeds declared file size')
            self._write(item, data)
            now = time.time()
            conn.execute('UPDATE share_files SET offset=?,received_at=? WHERE id=?',
                         (end, now if end == item['size'] else None, file_id))
            pending = conn.execute('SELECT 1 FROM share_files WHERE batch_id=? AND received_at IS NULL',
                                   (batch_id,)).fetchone()
            conn.execute('UPDATE share_batches SET expires_at=?,received_at=? WHERE id=?',
                         (now + (PARTIAL_SECONDS if pending else RECEIPT_SECONDS), None if pending else now, batch_id))
            return self._receipt(conn, self._batch(conn, sender, scope, batch_id))

    def open_original(self, token_hash, scope, batch_id, file_id):
        with closing(self.db.connect()) as conn:
            conn.execute('BEGIN')
            sender = authenticated_owner(conn, token_hash)
            require_scope(conn, scope)
            batch = self._batch(conn, sender, scope, batch_id)
            if batch['received_at'] is None:
                raise scope_error()
            item = self._file(conn, batch_id, file_id)
            return Download(item, self.open_bytes(item))

    def open_bytes(self, item):
        # Fetch a descriptor before responding so cleanup can unlink without interrupting an open read.
        try:
            fd = os.open(self.path(item['id']), os.O_RDONLY | os.O_NOFOLLOW)
            file = os.fdopen(fd, 'rb', buffering=0)
        except FileNotFoundError:
            raise scope_error() from None
        except OSError:
            raise HTTPException(503, 'Stored original is unavailable') from None
        if os.fstat(file.fileno()).st_size != item['size']:
            file.close()
            raise HTTPException(503, 'Stored original is unavailable')
        return file


class Download(StreamingResponse):
    def __init__(self, item, file):
        self.file = file
        disposition = "attachment; filename*=UTF-8''" + quote(item['name'], safe='')
        super().__init__(iter(lambda: file.read(CHUNK_BYTES), b''), media_type='application/octet-stream',
                         headers={'Content-Disposition': disposition, 'Content-Length': str(item['size'])})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()


async def read_body(request, limit):
    data = bytearray()
    try:
        async with asyncio.timeout(BODY_SECONDS):
            async for chunk in request.stream():
                if len(data) + len(chunk) > limit:
                    raise HTTPException(413, 'Share request body too large')
                data.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, 'Share request body timed out') from None
    except ClientDisconnect:
        raise HTTPException(400, 'Share request body interrupted') from None
    if not data:
        raise HTTPException(422, 'Share request body is empty')
    return bytes(data)


def register_routes(app: FastAPI, inbox, require_share_owner, project_scope):
    batches = '/api/share-inbox/batches'
    batch = batches + '/{batch_id}'
    file = batch + '/files/{file_id}'
    dependencies = [Depends(require_share_owner)]

    def context(request: Request, conversation_id: str = Query(min_length=1, max_length=64),
                project_id: str | None = Query(default=None, max_length=64)):
        return digest(request.cookies.get('ai_manager_session') or ''), Scope(project_scope(project_id), conversation_id)

    @app.get(batches, dependencies=dependencies)
    def list_batches(access=Depends(context)):
        return {'batches': inbox.list(*access), 'limits': {
            'chunk_bytes': CHUNK_BYTES, 'file_bytes': MAX_FILE_BYTES, 'batch_bytes': MAX_BATCH_BYTES,
            'batch_files': MAX_BATCH_FILES, 'inbox_bytes': MAX_INBOX_BYTES, 'inbox_files': MAX_FILES,
            'inbox_batches': MAX_BATCHES, 'pending_batches': MAX_PENDING, 'concurrent_chunks': MAX_CONCURRENT,
            'partial_seconds': PARTIAL_SECONDS, 'receipt_seconds': RECEIPT_SECONDS,
        }}

    @app.post(batches, dependencies=dependencies)
    async def create_batch(request: Request, access=Depends(context)):
        if request.headers.get('content-type', '').split(';')[0].lower() != 'application/json':
            raise HTTPException(415, 'Use application/json for the share manifest')
        try:
            body = Manifest.model_validate_json(await read_body(request, MANIFEST_BYTES))
        except ValidationError:
            raise HTTPException(422, 'Invalid share manifest') from None
        try:
            return await asyncio.to_thread(inbox.create, *access, body)
        except OSError:
            raise HTTPException(507, 'Share inbox storage unavailable') from None

    @app.get(batch, dependencies=dependencies)
    def get_batch(batch_id: str, access=Depends(context)):
        return inbox.status(*access, batch_id)

    @app.delete(batch, dependencies=dependencies, status_code=204)
    def delete_batch(batch_id: str, access=Depends(context)):
        inbox.remove(*access, batch_id)

    @app.put(file, dependencies=dependencies)
    async def upload_chunk(request: Request, batch_id: str, file_id: str,
                           offset: int = Query(ge=0, le=MAX_FILE_BYTES), access=Depends(context)):
        if request.headers.get('content-type', '').lower() != 'application/octet-stream':
            raise HTTPException(415, 'Use application/octet-stream for original bytes')
        if request.headers.get('content-encoding', 'identity').lower() != 'identity':
            raise HTTPException(415, 'Send original bytes without content encoding')
        if inbox.upload_slots.locked():
            raise HTTPException(429, 'Share upload concurrency limit reached', headers={'Retry-After': '1'})
        async with inbox.upload_slots:
            data = await read_body(request, CHUNK_BYTES)
            try:
                return await asyncio.to_thread(inbox.append, *access, batch_id, file_id, offset, data)
            except OSError:
                raise HTTPException(507, 'Share inbox storage unavailable') from None

    @app.get(file, dependencies=dependencies)
    def download_original(batch_id: str, file_id: str, access=Depends(context)):
        return inbox.open_original(*access, batch_id, file_id)
