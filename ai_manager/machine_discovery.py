"""Main finds other Bot Boss machines on the tailnet and records them in the shared list (ai_manager/machines.json).

`tailscale status --json` lists the peers; each online peer is probed for Bot Boss's public /api/version on the known
ports with a short timeout, and responders are added to the shared file (never removed: the owner or a repo change
removes entries). Only Main writes, and commits the file with the bot identity (machines.commit_shared); the normal
backup after a deploy pushes it and VMs get it with their update. VMs refuse.
"""
import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

from . import fence, machines

log = logging.getLogger('ai_manager.machine_discovery')
PORTS_ENV = 'AI_MANAGER_DISCOVERY_PORTS'
DEFAULT_PORTS = (8787,)
PROBE_SECONDS = 2
STATUS_SECONDS = 10
INTERVAL_SECONDS = 3600
FIRST_SECONDS = 300
IDENTITY_TTL = 300
CANDIDATES = ('/usr/bin/tailscale', '/usr/local/bin/tailscale', '/snap/bin/tailscale')


def tailscale_bin():
    return shutil.which('tailscale') or next((p for p in CANDIDATES if os.access(p, os.X_OK)), None)


def status_detail():
    """(parsed `tailscale status --json`, None) or (None, plain reason) when tailscale is missing or fails."""
    binary = tailscale_bin()
    if not binary:
        return None, 'the tailscale command was not found for the service user (not on its PATH, /usr/bin, /usr/local/bin or /snap/bin)'
    try:
        done = subprocess.run([binary, 'status', '--json'], capture_output=True, text=True, timeout=STATUS_SECONDS,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, f'`tailscale status` timed out after {STATUS_SECONDS}s'
    except (OSError, subprocess.SubprocessError) as error:
        return None, f'`tailscale status` could not run: {error}'
    if done.returncode:
        text = ' '.join((done.stderr or done.stdout or '').split())[:160]
        return None, f'`tailscale status` failed for the service user (exit {done.returncode}){": " + text if text else ""}'
    try:
        value = json.loads(done.stdout)
    except ValueError:
        value = None
    return (value, None) if isinstance(value, dict) else (None, '`tailscale status --json` did not return JSON')


def run_status():
    """Parsed `tailscale status --json`, or None when tailscale is missing or fails."""
    return status_detail()[0]


def _ips(node):
    return [ip for ip in (node.get('TailscaleIPs') or []) if isinstance(ip, str) and ':' not in ip and machines.tailnet_host(ip)]


def _dns(node):
    name = node.get('DNSName')
    return name.lower().rstrip('.') if isinstance(name, str) and machines.tailnet_host(name) else ''


def self_hosts(status) -> set:
    """Lowercase names/addresses this machine answers to (from the status Self node)."""
    node = (status or {}).get('Self')
    if not isinstance(node, dict):
        return set()
    hosts = set(_ips(node))
    for name in (_dns(node), node.get('HostName')):
        if isinstance(name, str) and name:
            hosts.add(name.lower())
    return hosts


def online_peers(status) -> list[dict]:
    """[{'name', 'ip', 'hostname'}] of each online peer that has a tailnet IPv4 address."""
    out = []
    peers = (status or {}).get('Peer')
    for node in (peers.values() if isinstance(peers, dict) else []):
        if not isinstance(node, dict) or not node.get('Online'):
            continue
        ips = _ips(node)
        name = ' '.join(str(node.get('HostName') or '').split())[:50]
        if ips and name:
            out.append({'name': name, 'ip': ips[0], 'hostname': _dns(node)})
    return out


def bot_boss(answer) -> bool:
    return isinstance(answer, dict) and isinstance(answer.get('commit_count'), int) and 'version' in answer


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


MARKERS = ('bot boss', 'linko-bot', 'ai_manager')


def probe_url(url, timeout=PROBE_SECONDS):
    """(found, result) for GET <url>/api/version. A 401/403, a redirect to a login page or any answer with a Bot Boss
    marker counts as found (the endpoint may require login); everything else is a short reason."""
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url.rstrip('/') + '/api/version', headers={'Accept': 'application/json'})
    try:
        with opener.open(request, timeout=timeout) as response:
            status, body, location = response.status, response.read(4096), ''
    except urllib.error.HTTPError as error:
        status, location = error.code, error.headers.get('Location', '') if error.headers else ''
        try:
            body = error.read(4096)
        except OSError:
            body = b''
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, 'reason', error)
        if isinstance(reason, (TimeoutError, socket.timeout)) or 'timed out' in str(reason):
            return False, 'timeout'
        if isinstance(reason, ConnectionRefusedError):
            return False, 'connection refused'
        return False, f'unreachable ({str(reason)[:60]})'
    try:
        answer = json.loads(body)
    except ValueError:
        answer = None
    text = body.decode('utf-8', 'replace').lower()
    if bot_boss(answer):
        return True, 'Bot Boss found'
    if status in (401, 403):
        return True, f'Bot Boss found (HTTP {status}, login required)'
    if 300 <= status < 400 and 'login' in location.lower():
        return True, f'Bot Boss found (HTTP {status}, redirect to login)'
    if any(m in text for m in MARKERS):
        return True, f'Bot Boss found (HTTP {status}, marker in response)'
    return False, f'not Bot Boss (HTTP {status})'


def tally(peers_seen, online, rows, added):
    """One short line for the UI."""
    probed = sum(len(r['results']) for r in rows)
    found = sum(1 for r in rows if any(x['found'] for x in r['results']))
    line = f'{peers_seen} peer(s) seen, {len(online)} online, {probed} address(es) tried, {found} with Bot Boss'
    return line + (f'; added {len(added)}' if added else '; nothing new added')


class Discovery:
    def __init__(self, main, port, *, status=run_status, probe=probe_url, path=None, problem=None, clock=time.time,
                 write_guard=nullcontext):
        self.main, self.port, self.status, self.probe, self.path, self.clock = main, port, status, probe, path, clock
        self.problem, self.write_guard = problem, write_guard
        self.due = clock() + FIRST_SECONDS
        self.job = None
        self._identity = (0, set())
        self.last = {}

    def ports(self):
        extra = [p for p in os.environ.get(PORTS_ENV, '').replace(',', ' ').split() if p.isdigit() and 0 < int(p) < 65536]
        return list(dict.fromkeys([*DEFAULT_PORTS, self.port, *map(int, extra)]))

    def identity(self) -> set:
        """This machine's tailscale names/addresses, cached; empty when tailscale is unavailable."""
        stamp, hosts = self._identity
        if self.clock() - stamp > IDENTITY_TTL:
            hosts = self_hosts(self.status())
            self._identity = (self.clock(), hosts)
        return hosts

    def find(self) -> dict:
        """One discovery round. ValueError (short reason) when this is not Main or tailscale is unavailable."""
        if not self.main():
            raise ValueError('Only Main finds machines; this machine reads the shared list')
        status = self.status()
        if status is None:
            why = (self.problem or (lambda: status_detail()[1]))() or 'it returned nothing'
            raise ValueError('Tailscale is not available on this machine; nothing to find: ' + why)
        own, ports = self_hosts(status), self.ports()
        online = [p for p in online_peers(status) if p['ip'] not in own]
        peers = status.get('Peer')
        peers_seen = len(peers) if isinstance(peers, dict) else 0
        # One group per peer and endpoint: the IP first, then the MagicDNS name; https on 443 (tailscale serve) by name.
        groups = []
        for peer in online:
            for port in ports:
                urls = [f"http://{peer['ip']}:{port}"] + ([f"http://{peer['hostname']}:{port}"] if peer['hostname'] else [])
                groups.append((peer, urls))
            if peer['hostname']:
                groups.append((peer, [f"https://{peer['hostname']}"]))

        def run_group(group):
            results = []
            for url in group[1]:
                found, text = self.probe(url, PROBE_SECONDS)
                results.append({'url': url, 'found': found, 'result': text})
                if found:
                    break
            return results
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(run_group, groups))
        rows = []
        for peer in online:
            mine = [(g, o) for g, o in zip(groups, outcomes) if g[0] is peer]
            rows.append({'peer': peer['name'], 'ip': peer['ip'], 'results': [x for _, o in mine for x in o]})
        with self.write_guard(own):
            added = self._record(own, groups, outcomes)
        if added:
            log.info('machine discovery added %d machine(s): %s', len(added), ', '.join(a['name'] for a in added))
        details = [f"{row['peer']} ({row['ip']}): " + '; '.join(f"{x['url']} → {x['result']}" for x in row['results'])
                   for row in rows] or ['No online peers to probe']
        summary = tally(peers_seen, online, rows, added)
        self.last = {'at': self.clock(), 'probed': sum(len(r['results']) for r in rows), 'added': [a['name'] for a in added]}
        return {**self.last, 'added': [{k: v for k, v in a.items() if k != 'peer'} for a in added],
                'peers_seen': peers_seen, 'online': len(online), 'summary': summary, 'details': details, 'report': rows}

    def _record(self, own, groups, outcomes):
        known = machines.read_shared(self.path)
        added = []
        for (peer, _), results in zip(groups, outcomes):
            hit = next((r for r in results if r['found']), None)
            if not hit or any(a['peer'] == peer['name'] for a in added) and hit['url'].startswith('https'):
                continue
            url = hit['url']
            port = url.rsplit(':', 1)[1] if url.count(':') == 2 else '443'
            entry = {'name': peer['name'] if port == str(machines.DEFAULT_PORT) or port == '443' else f"{peer['name']}:{port}",
                     'url': url, **({'hostname': peer['hostname']} if peer['hostname'] else {})}
            if any(machines.same(entry, k) for k in known) or len(known) >= machines.MAX_MACHINES:
                continue
            if any(k['name'].lower() == entry['name'].lower() for k in known):
                entry['name'] = f"{entry['name']} ({peer['ip']})"
            known.append(entry)
            added.append({**entry, 'peer': peer['name']})
        claimed = machines.claim_main(known, own, self.port)
        if added or claimed:
            if machines.write_shared(known, self.path):
                machines.commit_shared(self.path or None)
        return added

    def tick(self):
        """From the runner loop: Main only, about hourly, in a worker thread. Failures are logged, never raised."""
        if self.clock() < self.due or (self.job and not self.job.done()) or not self.main():
            return
        self.due = self.clock() + INTERVAL_SECONDS
        self.job = asyncio.create_task(asyncio.to_thread(self._periodic))

    def _periodic(self):
        try:
            self.find()
        except (ValueError, fence.Busy) as error:
            log.info('machine discovery skipped: %s', error)
        except Exception:
            log.exception('machine discovery failed')

    async def close(self):
        if self.job:
            await asyncio.gather(self.job, return_exceptions=True)
