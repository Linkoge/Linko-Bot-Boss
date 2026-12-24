"""WebAuthn checks of the root cloud approver (scripts/cloud_approver.py): one registration, one signature.

Standard library only. The signature itself is verified by the system's /usr/bin/openssl with fixed arguments; this file
only takes the messages apart (strictly) and compares every field the standard asks for. Passkeys must use ES256
(ECDSA P-256 with SHA-256), which phones, security keys, macOS, Android and password managers all offer.
"""
import base64
import hashlib
import json
import os
import re
import subprocess

OPENSSL = '/usr/bin/openssl'
OPENSSL_SECONDS = 10
USER_PRESENT, USER_VERIFIED, HAS_KEY, HAS_EXTENSIONS = 0x01, 0x04, 0x40, 0x80
MAX_CLIENT_DATA, MAX_AUTH_DATA, MAX_SIGNATURE, MAX_CREDENTIAL_ID = 4096, 4096, 128, 1023
SPKI_P256 = bytes.fromhex('3059301306072a8648ce3d020106082a8648ce3d030107034200')
# A public example (key, message, signature; made once with a key that was thrown away): self_test() proves that openssl
# accepts it and refuses a changed message before the service starts or is installed.
SELF_TEST = (
    '0461f06bbee858d6d23f5327490a8d5bd643f37f14b5bffdd163e636fa03baf00193fd0e6131fb459d46288f19868eaeae22d5924c74b317aa57b6'
    'c5dfc8670a3d',
    '6c696e6b6f20636c6f756420617070726f7665722073656c662074657374',
    '3045022000b13ee470648e597cf9a9026c150b3c85feacea9c6bb092ccfb5fb1431c0343022100e2fa6c8b1e536f5cf446de7616bdd79c13f18ede'
    'a41a573884a1bf5b5d1761ae')


class Rejected(ValueError):
    """The passkey answer does not prove the owner's approval; `code` says which check failed."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def unb64(value, what, limit):
    if not isinstance(value, str) or not value or len(value) > limit * 4 // 3 + 4 or not re.fullmatch(r'[A-Za-z0-9_-]+={0,2}', value):
        raise Rejected('malformed', f'{what} must be base64url text')
    try:
        return base64.urlsafe_b64decode(value.rstrip('=') + '=' * (-len(value.rstrip('=')) % 4))
    except ValueError:
        raise Rejected('malformed', f'{what} must be base64url text') from None


# -- CBOR (the few definite-length types authenticators use) -----------------------------------------------------------

def cbor(data, at=0, depth=0):
    """(value, next position). Refuses anything unusual: floats, tags, indefinite lengths, deep nesting, repeats."""
    if depth > 6 or at >= len(data):
        raise Rejected('malformed', 'the passkey data is not valid CBOR')
    kind, size, at = data[at] >> 5, data[at] & 31, at + 1
    if kind == 7:
        if size in (20, 21, 22):
            return {20: False, 21: True, 22: None}[size], at
        raise Rejected('malformed', 'the passkey data uses an unsupported CBOR type')
    if size >= 24:
        width = {24: 1, 25: 2, 26: 4, 27: 8}.get(size)
        if not width or at + width > len(data):
            raise Rejected('malformed', 'the passkey data is not valid CBOR')
        size, at = int.from_bytes(data[at:at + width], 'big'), at + width
    if kind in (0, 1):
        return (size if kind == 0 else -1 - size), at
    if size > len(data) - at or kind == 6:
        raise Rejected('malformed', 'the passkey data is not valid CBOR')
    if kind in (2, 3):
        raw = bytes(data[at:at + size])
        try:
            return (raw if kind == 2 else raw.decode()), at + size
        except UnicodeDecodeError:
            raise Rejected('malformed', 'the passkey data is not valid CBOR') from None
    if kind == 4:
        items = []
        for _ in range(size):
            item, at = cbor(data, at, depth + 1)
            items.append(item)
        return items, at
    found = {}
    for _ in range(size):
        key, at = cbor(data, at, depth + 1)
        if type(key) not in (int, str) or key in found:
            raise Rejected('malformed', 'the passkey data is not valid CBOR')
        found[key], at = cbor(data, at, depth + 1)
    return found, at


# -- the signature -----------------------------------------------------------------------------------------------------

def _memory_file(data):
    handle = os.memfd_create('linko-webauthn', os.MFD_CLOEXEC)
    os.write(handle, data)
    os.lseek(handle, 0, os.SEEK_SET)
    return handle


def _openssl(argv, files, data=b''):
    """openssl with fixed arguments; FILE0, FILE1 are passed as inherited descriptors (public data, never a path)."""
    handles = [_memory_file(f) for f in files]
    try:
        argv = [a if not a.startswith('FILE') else f'/proc/self/fd/{handles[int(a[4:])]}' for a in argv]
        return subprocess.run([OPENSSL, *argv], input=data, capture_output=True, timeout=OPENSSL_SECONDS, cwd='/',
                              pass_fds=handles, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'OPENSSL_CONF': '/dev/null'})
    except (OSError, subprocess.TimeoutExpired):
        raise Rejected('crypto', 'openssl did not answer, so the passkey could not be checked') from None
    finally:
        for handle in handles:
            os.close(handle)


def _pem(point):
    text = base64.encodebytes(SPKI_P256 + point).decode()
    return f'-----BEGIN PUBLIC KEY-----\n{text}-----END PUBLIC KEY-----\n'.encode()


def verify_es256(point, signature, message):
    """True when `signature` (DER) over `message` was made with the P-256 key `point` (04 || x || y)."""
    if len(point) != 65 or point[0] != 4 or not 8 <= len(signature) <= MAX_SIGNATURE:
        return False
    done = _openssl(['dgst', '-sha256', '-verify', 'FILE0', '-signature', 'FILE1'], [_pem(point), signature], message)
    return done.returncode == 0 and done.stdout.strip() == b'Verified OK'


def valid_point(point):
    return len(point) == 65 and point[0] == 4 and \
        _openssl(['pkey', '-pubin', '-pubcheck', '-noout', '-in', 'FILE0'], [_pem(point)]).returncode == 0


def self_test():
    """Raises when this system's openssl cannot check an ES256 signature (or accepts a wrong one)."""
    point, message, signature = (bytes.fromhex(part) for part in SELF_TEST)
    if not valid_point(point) or not verify_es256(point, signature, message) or verify_es256(point, signature, message + b'x'):
        raise Rejected('crypto', f'{OPENSSL} cannot verify ES256 signatures: install the openssl package (3.0 or newer)')


# -- the two ceremonies ------------------------------------------------------------------------------------------------

def _client_data(raw, kind, challenge, origin):
    try:
        data = json.loads(raw.decode())
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise Rejected('malformed', 'clientDataJSON is not a JSON object')
    if data.get('type') != kind:
        raise Rejected('wrong_type', f'the passkey answered {str(data.get("type"))[:40]!r}, not {kind!r}')
    if data.get('challenge') != b64(challenge):
        raise Rejected('wrong_challenge', 'the passkey signed something else, not this change')
    if data.get('origin') != origin:
        raise Rejected('wrong_origin', 'the passkey was used on another address than the configured one')
    if data.get('crossOrigin') not in (None, False) or data.get('topOrigin') is not None:
        raise Rejected('wrong_origin', 'the passkey was used inside a page of another site')


def _authenticator(raw, rp_id):
    """(flags, counter) after the checks both ceremonies share."""
    if len(raw) < 37:
        raise Rejected('malformed', 'authenticatorData is too short')
    if raw[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise Rejected('wrong_rp', 'the passkey belongs to another site')
    flags = raw[32]
    if not flags & USER_PRESENT:
        raise Rejected('not_present', 'the passkey did not confirm that someone was there')
    if not flags & USER_VERIFIED:
        raise Rejected('not_verified', 'the passkey did not check a fingerprint, face or PIN')
    return flags, int.from_bytes(raw[33:37], 'big')


def _fields(value, names, what):
    if not isinstance(value, dict) or set(value) - {*names, 'userHandle'} or not set(names) <= set(value):
        raise Rejected('malformed', f'{what} needs exactly {", ".join(names)}')


def fingerprint(credential_id, point):
    """Short text both the terminal and the browser show: 64 bits over the passkey's id and public key."""
    digest = hashlib.sha256(b'linko-passkey\0' + len(credential_id).to_bytes(2, 'big') + credential_id + point).hexdigest()
    return ' '.join(digest[i:i + 4] for i in range(0, 16, 4))


def registration(answer, challenge, origin, rp_id):
    """The new passkey {id, point, sign_count, fingerprint} from a navigator.credentials.create() answer."""
    _fields(answer, ('id', 'clientDataJSON', 'attestationObject'), 'credential')
    _client_data(unb64(answer['clientDataJSON'], 'clientDataJSON', MAX_CLIENT_DATA), 'webauthn.create', challenge, origin)
    raw = unb64(answer['attestationObject'], 'attestationObject', 16384)
    attestation, end = cbor(raw)
    auth = attestation.get('authData') if isinstance(attestation, dict) else None
    if end != len(raw) or not isinstance(auth, bytes) or len(auth) > MAX_AUTH_DATA:
        raise Rejected('malformed', 'attestationObject has no usable authData')
    flags, count = _authenticator(auth, rp_id)
    if not flags & HAS_KEY or len(auth) < 55:
        raise Rejected('malformed', 'the passkey sent no public key')
    size = int.from_bytes(auth[53:55], 'big')
    credential_id = auth[55:55 + size]
    if not 16 <= size <= MAX_CREDENTIAL_ID or len(credential_id) != size or credential_id != unb64(answer['id'], 'id', MAX_CREDENTIAL_ID):
        raise Rejected('malformed', 'the passkey id does not match')
    key, end = cbor(auth, 55 + size)
    if flags & HAS_EXTENSIONS:
        _, end = cbor(auth, end)
    if end != len(auth):
        raise Rejected('malformed', 'authenticatorData has unexpected extra bytes')
    x, y = (key.get(-2), key.get(-3)) if isinstance(key, dict) else (None, None)
    if not isinstance(key, dict) or (key.get(1), key.get(3), key.get(-1)) != (2, -7, 1):
        raise Rejected('unsupported_key', 'only ES256 (P-256) passkeys are supported')
    if not isinstance(x, bytes) or not isinstance(y, bytes) or len(x) != 32 or len(y) != 32 or not valid_point(b'\4' + x + y):
        raise Rejected('unsupported_key', 'the public key of this passkey is not valid')
    point = b'\4' + x + y
    return {'id': b64(credential_id), 'point': b64(point), 'sign_count': count, 'fingerprint': fingerprint(credential_id, point)}


def assertion(answer, challenge, origin, rp_id, passkeys, counters):
    """(passkey, new counter) when a known passkey signed exactly `challenge`; raises Rejected otherwise."""
    _fields(answer, ('id', 'clientDataJSON', 'authenticatorData', 'signature'), 'assertion')
    credential_id = b64(unb64(answer['id'], 'id', MAX_CREDENTIAL_ID))
    passkey = next((p for p in passkeys if p['id'] == credential_id), None)
    if not passkey:
        raise Rejected('unknown_passkey', 'this passkey is not enrolled here')
    client = unb64(answer['clientDataJSON'], 'clientDataJSON', MAX_CLIENT_DATA)
    _client_data(client, 'webauthn.get', challenge, origin)
    auth = unb64(answer['authenticatorData'], 'authenticatorData', MAX_AUTH_DATA)
    _, count = _authenticator(auth, rp_id)
    signature = unb64(answer['signature'], 'signature', MAX_SIGNATURE)
    if not verify_es256(unb64(passkey['point'], 'point', 65), signature, auth + hashlib.sha256(client).digest()):
        raise Rejected('bad_signature', 'the signature does not match this passkey')
    seen = max(int(passkey['sign_count']), int(counters.get(credential_id, 0)))
    if (seen or count) and count <= seen:  # both zero: the authenticator does not count (most synced passkeys)
        raise Rejected('counter', 'the passkey counter went backwards: it may have been copied. Remove it and enrol a new one')
    return passkey, count
