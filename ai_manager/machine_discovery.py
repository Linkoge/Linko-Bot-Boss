"""Main finds other Bot Boss machines on the tailnet and records them in the shared list (ai_manager/machines.json).

`tailscale status --json` lists the peers; each online peer is probed for Bot Boss's public /api/version on the known
ports with a short timeout, and responders are added to the shared file (never removed: the owner or a repo change
removes entries). Only Main writes. There is no app-initiated commit path, so the file is only written in the Main
checkout; the next normal merge/deploy carries it (the "save local changes" step commits it). VMs refuse.
"""
import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from . import machines
from .self_update import fetch_peer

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


def run_status():
    """Parsed `tailscale status --json`, or None when tailscale is missing or fails."""
    binary = tailscale_bin()
    if not binary:
        return None
    try:
        done = subprocess.run([binary, 'status', '--json'], capture_output=True, text=True, timeout=STATUS_SECONDS,
                              stdin=subprocess.DEVNULL)
        value = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return value if isinstance(value, dict) else None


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


class Discovery:
    def __init__(self, main, port, *, status=run_status, probe=fetch_peer, path=None, clock=time.time):
        self.main, self.port, self.status, self.probe, self.path, self.clock = main, port, status, probe, path, clock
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
            raise ValueError('Tailscale is not available on this machine; nothing to find')
        own, ports = self_hosts(status), self.ports()
        targets = [(peer, port) for peer in online_peers(status) if peer['ip'] not in own for port in ports]
        with ThreadPoolExecutor(max_workers=8) as pool:
            answers = list(pool.map(lambda t: self.probe(f"http://{t[0]['ip']}:{t[1]}", PROBE_SECONDS) if t else None, targets))
        known = machines.read_shared(self.path)
        added = []
        for (peer, port), answer in zip(targets, answers):
            if not bot_boss(answer):
                continue
            entry = {'name': peer['name'] if port == machines.DEFAULT_PORT else f"{peer['name']}:{port}",
                     'url': f"http://{peer['ip']}:{port}", **({'hostname': peer['hostname']} if peer['hostname'] else {})}
            if any(machines.same(entry, k) for k in known) or len(known) >= machines.MAX_MACHINES:
                continue
            if any(k['name'].lower() == entry['name'].lower() for k in known):
                entry['name'] = f"{entry['name']} ({peer['ip']})"
            known.append(entry)
            added.append(entry)
        if added:
            machines.write_shared(known, self.path)
            log.info('machine discovery added %d machine(s): %s', len(added), ', '.join(a['name'] for a in added))
        self.last = {'at': self.clock(), 'probed': len(targets), 'added': [a['name'] for a in added]}
        return {**self.last, 'added': added}

    def tick(self):
        """From the runner loop: Main only, about hourly, in a worker thread. Failures are logged, never raised."""
        if self.clock() < self.due or (self.job and not self.job.done()) or not self.main():
            return
        self.due = self.clock() + INTERVAL_SECONDS
        self.job = asyncio.create_task(asyncio.to_thread(self._periodic))

    def _periodic(self):
        try:
            self.find()
        except ValueError as error:
            log.info('machine discovery skipped: %s', error)
        except Exception:
            log.exception('machine discovery failed')

    async def close(self):
        if self.job:
            await asyncio.gather(self.job, return_exceptions=True)
