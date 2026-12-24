"""No secrets where browsing happens (RULES.md rule 18): the one allow/deny function for worker environments.

Worker provider processes (Codex / Claude app servers started with native=True) and the browsers they or the manager's
screenshot tool start never inherit API tokens or keys from the service environment. A page or document that tricks a
worker can then not read them from `env`. Kept on purpose:
- CLAUDE_CODE_OAUTH_TOKEN: the worker's own Claude login, handled exactly as before (claude_host.owner_token).
- AI_MANAGER_* switches that are not secrets, e.g. the suite's speed switches (AI_MANAGER_SQLITE_SYNCHRONOUS,
  AI_MANAGER_TEST_WEAK_PASSWORD_HASH) and paths such as AI_MANAGER_ENV_FILE.
"""
import os
import re

KEEP = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})
DENY_NAMES = frozenset({"GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "NPM_TOKEN",
                        "NODE_AUTH_TOKEN", "HF_TOKEN", "PYPI_TOKEN", "TWINE_PASSWORD", "TWINE_USERNAME",
                        "DATABASE_URL", "SENTRY_DSN", "SLACK_WEBHOOK_URL", "DOCKER_AUTH_CONFIG",
                        "GOOGLE_APPLICATION_CREDENTIALS", "KUBECONFIG", "SSH_AUTH_SOCK", "GPG_AGENT_INFO"})
DENY_PREFIXES = ("CLOUDFLARE_", "CF_API", "TAILSCALE_", "TS_AUTHKEY", "TS_API", "AWS_", "AZURE_", "GCP_", "GOOGLE_API",
                 "AI_MANAGER_GITHUB_", "AI_MANAGER_CLOUDFLARE_", "AI_MANAGER_TAILSCALE_", "DIGITALOCEAN_", "HCLOUD_",
                 "LINODE_", "VAULT_", "OP_SERVICE_ACCOUNT", "STRIPE_", "TWILIO_", "SENDGRID_", "MAILGUN_", "SMTP_")
# Any name that says it is a credential: FOO_TOKEN, X_API_KEY, MY_SECRET, DB_PASSWORD, *_PRIVATE_KEY, ...
DENY_WORDS = re.compile(r"(TOKEN|API_?KEY|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_KEY|ACCESS_KEY|"
                        r"AUTH_KEY|AUTHKEY|_KEY$|^KEY_|COOKIE|SESSION_KEY|BEARER|WEBHOOK)", re.I)
SPEED = ("AI_MANAGER_SQLITE_SYNCHRONOUS", "AI_MANAGER_TEST_WEAK_PASSWORD_HASH", "AI_MANAGER_SECURE_COOKIE")

# The owner's administration keys: no manager, worker or browser process gets them. The Tailscale and Cloudflare ones are
# of an earlier key path and ignored (only the root cloud approver has those keys). See admin_api.hold_credentials.
ADMIN_KEYS = ("AI_MANAGER_GITHUB_ADMIN_", "AI_MANAGER_TAILSCALE_", "AI_MANAGER_CLOUDFLARE_")


def admin_key(name):
    return name.upper().startswith(ADMIN_KEYS)


def without_admin_keys(environ=None):
    """A copy of `environ` (default os.environ) without the administration keys; everything else stays."""
    return {k: v for k, v in (os.environ if environ is None else environ).items() if not admin_key(k)}


def denied(name):
    """True for a variable a worker or browser must never see."""
    if name in KEEP or name in SPEED:
        return False
    upper = name.upper()
    return upper in DENY_NAMES or upper.startswith(DENY_PREFIXES) or bool(DENY_WORDS.search(upper))


def scrub(environ=None):
    """A copy of `environ` (default os.environ) without API tokens, keys and other credentials."""
    environ = os.environ if environ is None else environ
    return {k: v for k, v in environ.items() if not denied(k)}


def removed(environ=None):
    """The names scrub() drops (for a plain log line; never the values)."""
    environ = os.environ if environ is None else environ
    return sorted(k for k in environ if denied(k))
