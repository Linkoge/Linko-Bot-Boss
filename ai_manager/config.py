import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .code_view import CODEX_TARGET
from .fsmode import private

CODE_ROOT = Path(__file__).resolve().parents[1]


def provider_binary(provider, configured, home, path):
    """Resolve on each launch under the service user's home and PATH."""
    if configured == "off":
        return None
    if provider == "codex":
        if configured == f"{CODEX_TARGET}/codex":
            configured = provider  # Existing cross-user unit after its adapter is migrated.
        path = os.pathsep.join(part for part in path.split(os.pathsep) if part.rstrip("/") != CODEX_TARGET)
    if configured == provider:
        local = shutil.which(str(home / ".local/bin" / provider))
        if local:
            return local
    return shutil.which(configured, path=path)


def login_aliases(text):
    """{hostname: login name} from HOST:NAME[,HOST:NAME]. A mistake stops the start instead of being ignored."""
    found = {}
    for part in filter(None, map(str.strip, text.split(","))):
        host, _, name = (piece.strip() for piece in part.partition(":"))
        if not re.fullmatch(r"[A-Za-z0-9.-]+", host) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) or host.lower() in found:
            raise ValueError("AI_MANAGER_LOGIN_ALIASES must be HOST:NAME[,HOST:NAME], each host once")
        found[host.lower()] = name
    return found


@dataclass
class Settings:
    data_dir: Path = field(
        default_factory=lambda: Path(os.getenv("AI_MANAGER_DATA", "~/.local/share/linko-bot-manager")).expanduser()
    )
    project_roots: tuple[Path, ...] = field(
        default_factory=lambda: tuple(
            Path(p).expanduser() for p in os.getenv("AI_MANAGER_PROJECT_ROOTS", "~/projects").split(os.pathsep)
        )
    )
    # Restricted "work" instance: exactly one fixed project, no deploy, self-edit or host-agent actions.
    restricted: bool = field(default_factory=lambda: os.getenv("AI_MANAGER_RESTRICTED", "0") == "1")
    project_path: Path | None = field(
        default_factory=lambda: Path(p).expanduser() if (p := os.getenv("AI_MANAGER_PROJECT")) else None
    )
    # Legacy note location and write policy, used for one-time Wiki migration.
    wiki_directories: str = field(default_factory=lambda: os.getenv("AI_MANAGER_WIKILINKO_DIRECTORIES", ""))
    wiki_writable_directories: str = field(
        default_factory=lambda: os.getenv("AI_MANAGER_WIKILINKO_WRITABLE_DIRECTORIES", ""))
    port: int = field(default_factory=lambda: int(os.getenv("AI_MANAGER_PORT", "8787")))
    # Ignored KEY=VALUE credentials for the Add User screen (Tailscale API key, Cloudflare/Syncthing tokens); outside git.
    onboarding_config: Path = field(
        default_factory=lambda: Path(os.getenv("AI_MANAGER_ONBOARDING_CONFIG", "~/.config/linko-onboarding.env")).expanduser()
    )
    codex_bin: str = field(default_factory=lambda: os.getenv("AI_MANAGER_CODEX") or "codex")
    claude_bin: str = field(default_factory=lambda: os.getenv("AI_MANAGER_CLAUDE") or "claude")
    secure_cookie: bool = field(default_factory=lambda: os.getenv("AI_MANAGER_SECURE_COOKIE", "1") == "1")
    # Audio-only external provider; secrets never go through SQLite/browser settings.
    xai_api_key: str = field(default_factory=lambda: os.getenv("XAI_API_KEY", ""), repr=False)
    audio_provider: str = field(default_factory=lambda: os.getenv("AI_MANAGER_AUDIO_PROVIDER", "grok"))
    audio_model: str = field(default_factory=lambda: os.getenv("AI_MANAGER_AUDIO_MODEL", "grok-voice-transcribe-2.0"))
    tts_voice: str = field(default_factory=lambda: os.getenv("AI_MANAGER_TTS_VOICE", "eve"))
    audio_probe: str = field(default_factory=lambda: os.getenv("AI_MANAGER_AUDIO_PROBE", "ffprobe"))
    # Separate GitHub classic tokens, outside every repository. The legacy path remains Personal.
    github_token_file: Path | None = field(
        default_factory=lambda: Path(p).expanduser() if (p := os.getenv("AI_MANAGER_GITHUB_TOKEN_FILE")) else None
    )
    github_company_token_file: Path | None = field(
        default_factory=lambda: Path(p).expanduser() if (p := os.getenv("AI_MANAGER_GITHUB_COMPANY_TOKEN_FILE")) else None
    )
    github_sync_seconds: int = field(default_factory=lambda: int(os.getenv("AI_MANAGER_GITHUB_SYNC_SECONDS", "300")))
    session_seconds: int = field(default_factory=lambda: int(os.getenv("AI_MANAGER_SESSION_SECONDS", "2592000")))
    allowed_hosts: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            os.getenv("AI_MANAGER_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
        )
    )

    # Public tunnel hostname(s) always accepted next to AI_MANAGER_ALLOWED_HOSTS (the Tailscale name).
    # Configuration only: there is no built-in public host.
    public_hosts: tuple[str, ...] = field(
        default_factory=lambda: tuple(os.getenv("AI_MANAGER_PUBLIC_HOSTS", "").split(","))
    )
    pwa_name: str = field(default_factory=lambda: os.getenv("AI_MANAGER_PWA_NAME", "").strip())
    pwa_short_name: str = field(default_factory=lambda: os.getenv("AI_MANAGER_PWA_SHORT_NAME", "").strip())
    pwa_icon_dir: Path | None = field(default_factory=lambda: Path(p).expanduser()
                                     if (p := os.getenv("AI_MANAGER_PWA_ICON_DIR")) else None)
    # A short login name that stands for the owner's own at one hostname only, as HOST:NAME[,HOST:NAME]. Same account and password.
    login_aliases: dict[str, str] = field(default_factory=lambda: login_aliases(os.getenv("AI_MANAGER_LOGIN_ALIASES", "")))
    # Direct peers whose CF-Connecting-IP / X-Forwarded-For / X-Forwarded-Proto are believed (IPs or CIDRs).
    trusted_proxies: tuple[str, ...] = field(
        default_factory=lambda: tuple(os.getenv("AI_MANAGER_TRUSTED_PROXIES", "127.0.0.1,::1").split(","))
    )
    # Allow-list of client addresses (IPs/CIDRs). Set: every other client gets 403 before auth (loopback health checks stay
    # allowed); unset: no client restriction. The Add User step writes the joined PC's Tailscale IP here.
    allowed_clients: tuple[str, ...] = field(
        default_factory=lambda: tuple(os.getenv("AI_MANAGER_ALLOWED_CLIENTS", "").split(","))
    )

    # Autopilot (ai_manager/autopilot.py, docs/AUTOPILOT.md). The config lock is only this process's environment, i.e.
    # the line AI_MANAGER_AUTOPILOT=full in this machine's own env file: never a database setting, never synced.
    autopilot: str = field(default_factory=lambda: os.getenv("AI_MANAGER_AUTOPILOT", "").strip().lower())
    env_file: Path = field(default_factory=lambda: Path(
        os.getenv("AI_MANAGER_ENV_FILE", "~/.config/linko-bot-manager.env")).expanduser())
    snapshot_cmd: str = field(default_factory=lambda: os.getenv("AI_MANAGER_SNAPSHOT_CMD", "").strip())
    screenshot_cmd: str = field(default_factory=lambda: os.getenv("AI_MANAGER_SCREENSHOT_CMD", "").strip())
    autopilot_display: str = field(default_factory=lambda: os.getenv("AI_MANAGER_AUTOPILOT_DISPLAY", "").strip())

    def __post_init__(self):
        self.allowed_clients = tuple(c.strip() for c in self.allowed_clients if c.strip())
        hosts = [h.strip() for h in (*self.allowed_hosts, *self.public_hosts) if h.strip()]
        self.allowed_hosts = tuple(dict.fromkeys(hosts))
        if not self.restricted:
            return
        if not self.project_path or not self.project_path.is_dir():
            raise ValueError("Restricted mode needs AI_MANAGER_PROJECT: an existing project directory")
        project, data = self.project_path.resolve(), self.data_dir.expanduser().resolve()
        for other in (CODE_ROOT, data):  # the app's own code is never a restricted project (no self-edit)
            if project.is_relative_to(other) or other.is_relative_to(project):
                raise ValueError("Restricted project must not contain or sit inside the application code or data directory")
        self.project_path, self.project_roots = project, (project,)

    @property
    def fixed_project(self) -> Path | None:
        return self.project_path if self.restricted else None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "manager.sqlite3"

    def prepare(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        private(self.data_dir, 0o700)  # keeps named ACL entries (Main's traversal of an instance's data)
