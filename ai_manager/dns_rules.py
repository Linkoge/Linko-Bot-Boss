"""Strict rules for one Cloudflare DNS record: argument checks, the API body and the plain line shown to the owner.

Standard library only and no imports from the app: the root cloud approver (scripts/cloud_approver.py) installs a
root-owned copy of this file; the app itself uses only the small checks (admin_api.py).
"""
import ipaddress
import re


class Refused(ValueError):
    """A value the rules do not allow; nothing was sent."""


DNS_TYPES = ('A', 'AAAA', 'CNAME', 'TXT', 'MX', 'CAA')
PROXIABLE = ('A', 'AAAA', 'CNAME')
DNS_NAME = re.compile(r'(?:\*\.)?(?:[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\.)*'
                      r'[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?')
CAA_VALUE = re.compile(r'(\d{1,3}) (issue|issuewild|iodef) "?([^"\s\x00-\x1f]{1,255})"?')
DNS_FIELDS = ('name', 'content', 'ttl', 'proxied', 'priority')


def check_bool(value, what):
    if not isinstance(value, bool):
        raise Refused(f'{what} must be true or false')
    return value


def check_choice(value, options, what):
    if value not in options:
        raise Refused(f'{what} must be one of {", ".join(options)}')
    return value


def check_int(value, what, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Refused(f'{what} must be a whole number from {low} to {high}')
    return value


def check_ttl(value):
    if isinstance(value, bool) or not isinstance(value, int) or not (value == 1 or 60 <= value <= 86400):
        raise Refused('ttl must be 1 (automatic) or 60 to 86400 seconds')
    return value


def dns_name(value):
    name = value.strip().rstrip('.').lower() if isinstance(value, str) else ''
    if not name or len(name) > 253 or not DNS_NAME.fullmatch(name):
        raise Refused('name must be a full DNS name such as www.example.com (letters, digits, - and _; no spaces)')
    return name


def check_hostname(value, what):
    name = dns_name(value)
    if name.startswith('*') or re.fullmatch(r'[0-9.]+', name):
        raise Refused(f'{what} must be a host name, not an address or a wildcard')
    return name


def dns_record(kind, fields):
    """One DNS record fully checked for its type (strict): the same fields Cloudflare would send back."""
    kind = check_choice(kind, DNS_TYPES, 'type')
    name, content = dns_name(fields.get('name')), fields.get('content')
    ttl = check_ttl(fields['ttl']) if fields.get('ttl') is not None else 1
    proxied, priority = fields.get('proxied'), fields.get('priority')
    if not isinstance(content, str) or not content.strip() or len(content) > 2048 or '\x00' in content:
        raise Refused('content must be text of 1-2048 characters')
    content = content.strip()
    try:
        if kind == 'A':
            content = str(ipaddress.IPv4Address(content))
        elif kind == 'AAAA':
            content = str(ipaddress.IPv6Address(content))
    except ValueError:
        raise Refused(f'content of an {kind} record must be an {"IPv4" if kind == "A" else "IPv6"} address') from None
    if kind in ('CNAME', 'MX'):
        content = check_hostname(content, f'content of a {kind} record')
    if kind == 'TXT' and re.search(r'[\x00-\x08\x0a-\x1f]', content):
        raise Refused('content of a TXT record must be one line of text')
    if kind == 'CAA':
        found = CAA_VALUE.fullmatch(content)
        if not found or int(found[1]) > 255:
            raise Refused('content of a CAA record must look like: 0 issue "letsencrypt.org"')
        content = f'{int(found[1])} {found[2]} "{found[3]}"'
    if kind == 'MX':
        if priority is None:
            raise Refused('an MX record needs a priority (0-65535)')
    elif priority is not None:
        raise Refused('priority is only for MX records')
    if kind in PROXIABLE:
        proxied = False if proxied is None else check_bool(proxied, 'proxied')
        if proxied and ttl != 1:
            raise Refused('a proxied record always uses automatic ttl (1)')
    elif proxied is not None:
        raise Refused(f'proxied is only for A, AAAA and CNAME records, not {kind}')
    record = {'type': kind, 'name': name, 'content': content, 'ttl': ttl}
    if kind in PROXIABLE:
        record['proxied'] = proxied
    if kind == 'MX':
        record['priority'] = priority
    return record


def dns_body(record):
    body = {k: record[k] for k in ('type', 'name', 'ttl', 'proxied', 'priority') if record.get(k) is not None}
    if record['type'] == 'CAA':
        flags, tag, value = CAA_VALUE.fullmatch(record['content']).groups()
        body['data'] = {'flags': int(flags), 'tag': tag, 'value': value}
    else:
        body['content'] = record['content']
    return body


def dns_line(record):
    extra = f' priority {record["priority"]}' if record.get('priority') is not None else ''
    mode = '' if 'proxied' not in record else ', proxied' if record['proxied'] else ', DNS only'
    return f'{record["type"]} {record["name"]} -> {record["content"]}{extra} (ttl {"auto" if record["ttl"] == 1 else record["ttl"]}{mode})'


def record_key(record):
    content = record.get('content') or ''
    if record.get('type') == 'CAA' and (found := CAA_VALUE.fullmatch(content)):
        content = f'{int(found[1])} {found[2]} "{found[3]}"'
    return record.get('type'), (record.get('name') or '').lower(), content, record.get('priority')
