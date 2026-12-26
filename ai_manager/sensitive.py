"""The always-ask list (RULES.md rule 14): one classifier, enforced in code even on Full autonomy.

Exactly four things wait for the owner's Approve: changing who can get in (passwords, accounts, access rules, keys), spending
money, sending something as the owner (mail, messages, posts, website forms) and deleting something for good.
classify_command() (shell commands, pattern based), classify_path() (file writes) and classify_text() (an intended action
in words, e.g. an automatic follow-up's objective) name the ones an action falls into. When a command hides what it runs
(eval, decoded scripts) the answer is "unclear", which also asks: the classifier fails closed.

Callers:
- Machine access (autonomy.Autonomy.call): a matching machine_shell / machine_write_file call does not run; it
  becomes an Approve / No card for the owner (MachineActions, POST /api/machine-actions/ID/decision).
- The Browser harness (browser_agent.py): a matching click, form or upload becomes the same kind of card.
- Automatic follow-ups and auto tasks (followups.Followups.authorize) and Autopilot steps (autopilot.Engine): a
  matching objective is refused with a plain reason / waits for the owner's approval.
The rule that the manager never changes its own limits stays where it is (autonomy_level, harness).
"""
import json
import re
import shlex
import time

from .cards import surplus
from .db import new_id

ACCOUNTS, PAYMENT, SEND, DELETION, UNCLEAR = "accounts_keys", "payment", "send_as_owner", "deletion", "unclear"
LABELS = {
    ACCOUNTS: "changes who can get in: passwords, accounts, access rules or keys",
    PAYMENT: "spends money",
    SEND: "sends something as the owner",
    DELETION: "deletes something for good",
    UNCLEAR: "does not show what it does, so it cannot be checked",
}
RULE = "RULES.md rule 14 (always ask)"

# --- shell commands --------------------------------------------------------------------------------------------------
WRAPPERS = {"sudo", "doas", "env", "nohup", "time", "nice", "ionice", "stdbuf", "timeout", "command", "builtin", "exec",
            "xargs", "setsid", "chroot", "runuser", "su", "flock"}
ACCOUNT_COMMANDS = {"passwd", "chpasswd", "chage", "usermod", "useradd", "userdel", "adduser", "deluser", "addgroup",
                    "delgroup", "groupadd", "groupdel", "groupmod", "gpasswd", "newusers", "vipw", "vigr", "visudo",
                    "chsh", "chfn", "pwconv", "smbpasswd", "htpasswd", "ssh-keygen", "ssh-copy-id", "ssh-add",
                    "ufw", "iptables", "ip6tables", "nft", "firewall-cmd", "cloudflared", "wrangler", "flarectl",
                    "certbot", "gpg", "pass", "keyctl", "mokutil", "loginctl"}
TAILSCALE_CHANGES = {"up", "set", "login", "logout", "switch", "down", "serve", "funnel", "lock", "cert", "file"}
GH_CHANGES = {"auth", "ssh-key", "gpg-key", "secret", "api", "repo", "org", "ruleset"}
GH_ORDINARY = {"view", "list", "status", "check", "clone", "fork", "sync", "rename", "set-default"}
SEND_COMMANDS = {"sendmail", "mail", "mailx", "msmtp", "mutt", "neomutt", "swaks", "ssmtp", "s-nail", "mpack",
                 "telegram-send", "signal-cli", "slack", "twurl", "toot", "notify-send-remote"}
SENSITIVE_HOSTS = re.compile(r"(api\.github\.com|github\.com/(settings|[^/\s]+/[^/\s]+/settings)|api\.cloudflare\.com|"
                             r"dash\.cloudflare\.com|api\.tailscale\.com|login\.tailscale\.com|controlplane\.tailscale)",
                             re.I)
SEND_HOSTS = re.compile(r"(smtps?://|api\.sendgrid\.com|api\.mailgun\.net|gmail\.googleapis\.com|graph\.microsoft\.com"
                        r"/v1\.0/me/sendmail|slack\.com/api/chat\.|hooks\.slack\.com|api\.telegram\.org/bot[^/\s]*/"
                        r"send|discord(app)?\.com/api/webhooks|api\.twilio\.com|api\.twitter\.com|graph\.facebook)",
                        re.I)
PAY_HOSTS = re.compile(r"(api\.stripe\.com|api(-m)?\.(sandbox\.)?paypal\.com|checkout\.|/checkout\b|/payments?\b|"
                       r"/orders?\b.*-X\s*POST|api\.revolut|wise\.com/v\d)", re.I)
SENSITIVE_PATHS = re.compile(r"(authorized_keys|/\.ssh(/|$|\s)|\bid_(rsa|dsa|ecdsa|ed25519)\b|/etc/sudoers|"
                             r"/etc/(shadow|gshadow|passwd|group)\b|/etc/ssh/|/etc/pam\.d|\.git-credentials|"
                             r"\.config/gh/hosts|/var/lib/tailscale|/etc/default/tailscaled|\.cloudflared|"
                             r"/etc/cloudflared|\.netrc|/etc/security/|deploy[_-]?keys?)", re.I)
# curl and wget only read unless one of these sends something.
SENDS_DATA = re.compile(r"(^|\s)(-[A-Za-z]*[XdFTK]|--(request|data|json|form|upload-file|config|method|post|body)\b)")
WRITE_MARKERS = re.compile(r"(>|\btee\b|\bsed\s+-i|\bcp\b|\bmv\b|\binstall\b|\bchmod\b|\bchown\b|\brm\b|\bln\b|"
                           r"\btruncate\b|\bdd\b|\bperl\s+-i|\bvi(m)?\b|\bnano\b|\bed\b|\bsetfacl\b|\brsync\b|\bscp\b|"
                           r"\bcat\b.*>>?)")
HIDDEN = re.compile(r"(\beval\b|base64\s+(-d|--decode)|\bxxd\s+-r|\bopenssl\s+(enc|base64)\s+-d|"
                    r"\\x[0-9a-f]{2}|\$'\\|b64decode|\bexec\s*\(|\bcompile\s*\(|fromCharCode|\|\s*(ba|z|da)?sh\b|"
                    r"\bsh\s+-c\s+\"?\$\(|\bsource\s+<\(|\.\s+<\()", re.I)

# Deleting for good. Files under the temporary folders are nobody's only copy.
DELETE_COMMANDS = {"rm", "unlink", "shred", "srm", "wipe", "wipefs", "blkdiscard", "truncate", "dropdb", "fdisk", "sfdisk",
                   "sgdisk", "parted", "lvremove", "vgremove", "pvremove"}
DELETES = re.compile(
    r"(\bfind\b.*\s-delete\b|\bdd\b.*\bof=|\brmtree\b|\bos\.(remove|unlink)\b|\.unlink\(|\bfs\.(rm|unlink)|"
    r"\bgit\b.*\s(push\b.*\s(--force\S*|-[a-z]*f|--delete|-d|--mirror|--prune|[+:]\S+)|clean\b.*\s-[a-z]*f|"
    r"reset\b.*\s--hard|stash\s+(drop|clear)|reflog\s+(expire|delete)|gc\b.*--prune)|"
    r"\b(docker|podman|nerdctl)\b.*\s(rm|prune|down\b.*\s(-v|--volumes)|volume\s+rm)\b|"
    r"\b(drop\s+(table|database|schema|index|column|user|role)|delete\s+from|truncate\s+table|flushall|flushdb)\b|"
    r"\b(kubectl|helm|terraform|lxc|incus|virsh|zfs|zpool|btrfs|snapper|timeshift|aws|gsutil|gcloud|rclone|restic|borg|gh|"
    r"vercel|flyctl|heroku)\b.*\s-*(delete|destroy|undefine|uninstall|purge|forget|prune|deletefile|rm|rb)\b|"
    r"\b(rsync|rclone)\b.*(--delete|\ssync\s)|\bapt(-get)?\b.*\bpurge\b|\bcrontab\b.*\s-r\b|\bjournalctl\b.*--vacuum|"
    r"\bnpm\s+unpublish\b)", re.I)
TEMPORARY = re.compile(r"/(var/)?tmp/[^/]")


def _segments(command):
    """The simple commands of a shell line (split on ; && || | newlines and $( / backticks)."""
    return [part.strip() for part in re.split(r"(?:\|\||&&|[;|\n`]|\$\(|\(|\))", command) if part.strip()]


ARG_OPTIONS = {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-n", "-s", "-k", "--user", "--group",
               "--signal", "--kill-after", "--chdir", "-w"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}


def _words(segment):
    """The words of one simple command, starting at the command itself (wrappers, their options and VAR=x skipped)."""
    try:
        words = shlex.split(segment, comments=True)
    except ValueError:
        words = segment.split()
    index, wrapped = 0, False
    while index < len(words):
        word = words[index]
        if word.rsplit("/", 1)[-1] in WRAPPERS:
            wrapped = True
        elif "=" in word and not word.startswith("-") and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            pass
        elif wrapped and word.startswith("-"):
            if word in ARG_OPTIONS:
                index += 1
        elif wrapped and re.fullmatch(r"\d+(\.\d+)?[smhd]?", word):
            pass  # timeout DURATION / nice level
        else:
            break
        index += 1
    return words[index:]


def classify_command(command):
    """The always-ask categories a shell command falls into ([] when none). Unparseable or hidden code fails closed."""
    if not isinstance(command, str) or not command.strip():
        return []
    found = set()
    if HIDDEN.search(command):
        found.add(UNCLEAR)
    if DELETES.search(command):
        found.add(DELETION)
    for segment in _segments(command):
        words = _words(segment)
        if not words:
            continue
        name = words[0].rsplit("/", 1)[-1].lower()
        rest = [w.lower() for w in words[1:]]
        if name in SHELLS | {"su"} and "-c" in words[1:-1]:
            found.update(classify_command(words[words.index("-c", 1) + 1]))  # the inner script decides
        if name == "ssh" and len(words) > 2:
            found.update(classify_command(" ".join(w for w in words[2:] if not w.startswith("-"))))
        if (name in DELETE_COMMANDS or name.startswith("mkfs")) and not set(rest) & {"-l", "--list", "--help"}:
            targets = [w for w in words[1:] if not w.startswith("-")]
            if not targets or not all(TEMPORARY.match(t) and ".." not in t for t in targets):
                found.add(DELETION)
        if name in ACCOUNT_COMMANDS:
            if name == "gpg" and not set(rest) & {"--gen-key", "--full-generate-key", "--quick-gen-key",
                                                  "--delete-key", "--delete-secret-key", "--import", "--edit-key"}:
                pass
            elif name in {"ufw", "iptables", "ip6tables", "nft", "firewall-cmd"} and (
                    not rest or rest[0] in {"status", "-l", "-L", "--list", "list", "--state", "show"}
                    or rest[:1] == ["-S"]):
                pass
            elif name == "loginctl" and not set(rest) & {"enable-linger", "terminate-user", "kill-user"}:
                pass
            elif name == "ssh-keygen" and rest and rest[0] in {"-l", "-lf", "-y"} and "-f" not in rest[1:2]:
                pass
            else:
                found.add(ACCOUNTS)
        if name == "tailscale" and rest and rest[0] in TAILSCALE_CHANGES:
            found.add(ACCOUNTS)
        if name == "gh" and rest and rest[0] in GH_CHANGES:
            if rest[0] != "api" and rest[1:2] and rest[1] in GH_ORDINARY:
                pass
            elif rest[0] == "api" and not re.search(r"(-X|--method)\s*(post|put|patch|delete)|-f\b|-F\b|--field|"
                                                    r"--raw-field|--input|keys|secrets|collaborators|protection|"
                                                    r"hooks|permissions|members", " ".join(rest)):
                pass
            else:
                found.add(ACCOUNTS)
        if name == "gh" and rest[:1] in (["issue"], ["pr"]) and set(rest[1:2]) & {"comment", "review", *(
                ("create",) if rest[0] == "issue" else ())}:
            found.add(SEND)
        if name in {"chpasswd", "passwd"} or (name == "openssl" and "passwd" in rest):
            found.add(ACCOUNTS)
        if name in SEND_COMMANDS:
            found.add(SEND)
        if name in {"curl", "wget", "http", "https", "httpie", "xh", "python", "python3", "node"}:
            text = " ".join(words)
            if SENSITIVE_HOSTS.search(text) and (name not in {"curl", "wget"} or SENDS_DATA.search(text)):
                found.add(ACCOUNTS)
            if SEND_HOSTS.search(text):
                found.add(SEND)
            if PAY_HOSTS.search(text):
                found.add(PAYMENT)
    if SENSITIVE_PATHS.search(command) and WRITE_MARKERS.search(command):
        found.add(ACCOUNTS)
    return sorted(found)


def classify_path(path):
    """A file write to keys, accounts or access configuration: ['accounts_keys'], else []."""
    return [ACCOUNTS] if isinstance(path, str) and SENSITIVE_PATHS.search(path) else []


# --- intended actions in words ---------------------------------------------------------------------------------------
TEXT = {
    PAYMENT: re.compile(r"\b(pay\s+(for|the|an?|my|our|\$|€|£)|make\s+(a\s+)?payments?|purchase|buy(ing)?\s|"
                        r"check\s*out\s+(the\s+)?(cart|order|basket)|place\s+(an?|the)\s+order|book(ing)?\s+(a|an|the|my)"
                        r"\s+(flight|hotel|room|ticket|table|appointment|trip|seat|car|taxi|stay)|reserve\s+(a|the)\s+"
                        r"(table|room|flight|ticket)|subscribe\s+to|renew\s+(the\s+|my\s+)?subscription|"
                        r"(send|transfer|wire)\s+money|top\s+up|donate)", re.I),
    SEND: re.compile(r"\b((send|reply|forward|answer|respond)(\s+(to|an?|the|this|that|my|our))*\s+(e-?mails?|mails?|"
                     r"messages?|texts?|sms|dms?|whatsapp|telegram|slack|tweets?|posts?|invitations?|invites?)|"
                     r"e-?mail\s+(the|him|her|them|my|our|back)|(post|tweet|publish)\s+(on|to)\s+(twitter|x|linkedin|"
                     r"facebook|instagram|mastodon|reddit|slack|discord)|message\s+(the|him|her|them|my|our)|"
                     r"(fill|complete)\s+(in|out)?\s*(the|a|an|this|my)?\s*(\w+\s+)?(form|application|"
                     r"registration|sign-?up)|submit\s+(the|a|an|this|my)?\s*(\w+\s+)?(form|application|"
                     r"registration|details)|sign\s+(me\s+)?up\s+(for|to)|personal\s+(data|details|information)|"
                     r"passport|social\s+security|\bssn\b|date\s+of\s+birth|home\s+address|bank\s+(account|details)|"
                     r"\biban\b|credit\s+card|card\s+number|tax\s+id)", re.I),
    ACCOUNTS: re.compile(r"\b((change|reset|rotate|set|update|remove|revoke|add|create|delete|disable|enable)\s+(\w+\s+){0,3}"
                         r"(passwords?|passphrases?|2fa|mfa|ssh[- ]keys?|deploy[- ]keys?|gpg[- ]keys?|"
                         r"(api|access|auth|personal\s+access)[- ]tokens?|api[- ]keys?|credentials?|secrets?|"
                         r"access\s+rules?|acls?|firewall(\s+rules?)?|sudo(ers)?|sudo\s+rights|collaborators?|"
                         r"branch\s+protection|(linux|system|unix|machine|server|host|owner'?s?|email|google|"
                         r"github|cloudflare|tailscale|bank)\s+(users?|accounts?|logins?|permissions?))|authorized_keys|"
                         r"sudoers|visudo|passwd|chpasswd|usermod|ssh-keygen|deploy\s+keys?|"
                         r"(tailscale|cloudflare|github)\s+(acls?|settings|rules?|access|dns|keys?|tokens?|"
                         r"permissions?|policy|tunnel))", re.I),
    DELETION: re.compile(r"\b((delete|erase|wipe|purge|destroy|drop)\s+(\w+\s+){0,3}(databases?|repositor(y|ies)|repos?|backups?|"
                         r"snapshots?|volumes?|disks?|partitions?|mailbox(es)?|(user|customer|production|live)\s+data)|"
                         r"permanently\s+(delete|remove|erase|wipe)|(delete|remove|erase|wipe)\s+(\w+\s+){0,4}(permanently|"
                         r"for\s+good|forever)|force[- ]push|rm\s+-r)", re.I),
}


def classify_text(text):
    """The always-ask categories an intended action described in words falls into ([] when none)."""
    if not isinstance(text, str) or not text.strip():
        return []
    return sorted(category for category, pattern in TEXT.items() if pattern.search(text))


def describe(categories):
    return "; ".join(LABELS[c] for c in categories)


def refusal(categories):
    """The plain reason an action on the always-ask list does not run automatically."""
    return (f"this {describe(categories)}, which is on the always-ask list ({RULE}): it never runs automatically, "
            "even on Full; the owner decides")


# --- Approve / No cards for machine access -----------------------------------------------------------------------------
PREFIX = "machine_action:"
KEEP = 40


class MachineActions:
    """Machine-access calls on the always-ask list wait here as Approve / No cards (settings rows machine_action:ID).

    Nothing runs before the owner presses Approve; every request, decision and result is an `events` row
    (kind machine.*). The card runs through the same Autonomy switch, so turning Machine access off refuses it."""

    def __init__(self, db):
        self.db = db

    def propose(self, tool, args, categories, conversation_id, source="manager", description=None, risk=None):
        if not conversation_id or not self.db.one("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)):
            raise ValueError(f"Not run: this {describe(categories)} ({RULE}); ask the owner in their chat")
        for card in self.list(conversation_id):
            if card["status"] == "pending" and card["tool"] == tool and card["args"] == args:
                return {**card, "note": "Already waiting for the owner"}
        what = args.get("command") if tool == "machine_shell" else f"write {args.get('path')}"
        card = {"id": new_id(), "tool": tool, "args": args, "categories": categories, "risk": risk,
                "description": description or f"Run on this machine: {str(what)[:300]} ({describe(categories)})",
                "conversation_id": conversation_id, "source": source, "status": "pending", "created_at": time.time()}
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?)", (PREFIX + card["id"], json.dumps(card)))
            self.db.event(conn, "machine.requested", {k: card[k] for k in ("id", "tool", "categories", "source",
                                                                          "conversation_id")})
        self._trim()
        return card

    def list(self, conversation_id=None):
        rows = self.db.all("SELECT value FROM settings WHERE key LIKE 'machine\\_action:%' ESCAPE '\\'")
        cards = sorted((json.loads(r["value"]) for r in rows), key=lambda c: c["created_at"])
        return [c for c in cards if conversation_id is None or c["conversation_id"] == conversation_id]

    def _trim(self):
        for card in surplus(self.list(), KEEP):
            self.db.run("DELETE FROM settings WHERE key=?", (PREFIX + card["id"],))

    def _save(self, conn, card):
        conn.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(card), PREFIX + card["id"]))

    def claim(self, card_id, approve):
        """Record the owner's decision; returns the card (status running when approved, declined otherwise)."""
        if not isinstance(approve, bool):
            raise ValueError("Choose Approve or No")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (PREFIX + str(card_id),)).fetchone()
            if not row:
                raise ValueError("Unknown machine action")
            card = json.loads(row["value"])
            if card["status"] != "pending":
                raise ValueError("This machine action was already decided")
            card.update(status="running" if approve else "declined", decided_at=time.time())
            self._save(conn, card)
            self.db.event(conn, "machine.approved" if approve else "machine.declined",
                          {"id": card["id"], "tool": card["tool"]})
        return card

    def finish(self, card, ok, result=None, error="", unclear=False):
        card.update(status="unknown" if unclear else "done" if ok else "failed", finished_at=time.time(), result=result, error=str(error)[-1000:])
        with self.db.transaction() as conn:
            self._save(conn, card)
            self.db.event(conn, "machine.result", {"id": card["id"], "status": card["status"],
                                                   "error": card["error"][:500]})
        return card
