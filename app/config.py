import logging
import os
import re
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)


def _default_database_url() -> str:
    """The local Postgres from the same POSTGRES_* variables docker-compose uses, so
    a generated POSTGRES_PASSWORD needs no second copy in DATABASE_URL."""
    user = quote(os.getenv("POSTGRES_USER") or "sanctuary", safe="")
    if not os.getenv("POSTGRES_PASSWORD"):
        logging.getLogger(__name__).warning(
            "POSTGRES_PASSWORD is not set: using the local-dev default password. "
            "docker compose will not start the bundled database without one."
        )
    password = quote(os.getenv("POSTGRES_PASSWORD") or "sanctuary", safe="")
    name = quote(os.getenv("POSTGRES_DB") or "sanctuary", safe="")
    return f"postgresql+psycopg://{user}:{password}@localhost:5432/{name}"


def _database_url() -> str:
    """An explicit DATABASE_URL wins; otherwise the one built from POSTGRES_*."""
    return os.getenv("DATABASE_URL") or _default_database_url()


SQLALCHEMY_DATABASE_URL = _database_url()

# Application Settings
# Largest file an MCP agent may upload (base64 in a JSON-RPC body, so keep it modest).
MCP_MAX_UPLOAD_MB = int(os.getenv("MCP_MAX_UPLOAD_MB", "25"))
# Largest single document (upload, scan, email attachment) and largest raw email.
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "50"))
MAX_EMAIL_SIZE_MB = int(os.getenv("MAX_EMAIL_SIZE_MB", "100"))
# An image attached to a mail whose longest side is below this is a logo or icon
# (a readable page of text is never that small) and is ignored, not OCR'd.
MIN_IMAGE_SIDE_PX = int(os.getenv("MIN_IMAGE_SIDE_PX", "600"))
# docx/pptx/xlsx are zip archives: refuse a decompression bomb before it is
# unpacked (declared entry count, total uncompressed size, per-entry ratio).
MAX_ARCHIVE_ENTRIES = int(os.getenv("MAX_ARCHIVE_ENTRIES", "5000"))
MAX_ARCHIVE_UNCOMPRESSED_MB = int(os.getenv("MAX_ARCHIVE_UNCOMPRESSED_MB", "500"))
MAX_ARCHIVE_RATIO = int(os.getenv("MAX_ARCHIVE_RATIO", "200"))
HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "8000"))
DEBUG = os.getenv("DEBUG", "False").lower() == "true"

# Celery per-task deadlines. task_time_limit is the hard kill (SIGKILL —
# no chance for the task to clean up); task_soft_time_limit raises
# SoftTimeLimitExceeded inside the task first, giving it a chance to mark
# its pipeline stage failed and return cleanly before the hard kill would
# otherwise fire. The gap between them is deliberately generous: the
# worst-case *legitimate* wait a pipeline task can hit is a ~30min
# model_gate acquire plus a ~10min AI_READ_TIMEOUT call (~40min), so the
# soft limit needs comfortable headroom above that, and the hard limit
# needs headroom above the soft one for the cleanup itself to run.
CELERY_TASK_TIME_LIMIT = int(os.getenv("CELERY_TASK_TIME_LIMIT", "3600"))  # 60 min
CELERY_TASK_SOFT_TIME_LIMIT = int(
    os.getenv("CELERY_TASK_SOFT_TIME_LIMIT", "3000")
)  # 50 min
# process_document_task (EXTRACT) gets its own, more generous limits: its
# worst-case legitimate wait stacks a model_gate acquire (30 min, see
# model_gate._DEFAULT_ACQUIRE_TIMEOUT) on top of Chandra's own
# CHANDRA_DOCUMENT_DEADLINE_SECONDS (25 min) *and* a subsequent Docling
# fallback pass if Chandra fails — a total the shared 3000s/50min default
# above has no room for. Every other pipeline stage (METADATA, ENRICH, ...)
# stays on the shared limits; only EXTRACT needs this.
EXTRACT_TASK_SOFT_TIME_LIMIT = int(
    os.getenv("EXTRACT_TASK_SOFT_TIME_LIMIT", "4800")
)  # 80 min
EXTRACT_TASK_TIME_LIMIT = int(os.getenv("EXTRACT_TASK_TIME_LIMIT", "5400"))  # 90 min
# Redis visibility_timeout: with task_acks_late=True, a message becomes
# visible again (and gets redelivered to another worker) after this many
# seconds even if the original task is still running. Must exceed every
# task_time_limit above (EXTRACT's is the largest) — otherwise a task
# running right up against its own hard limit can be redelivered and run
# twice before the first copy is killed.
CELERY_BROKER_VISIBILITY_TIMEOUT = int(
    os.getenv("CELERY_BROKER_VISIBILITY_TIMEOUT", "6000")
)
assert CELERY_TASK_SOFT_TIME_LIMIT < CELERY_TASK_TIME_LIMIT, (
    "Celery timeout misconfiguration: soft_time_limit "
    f"({CELERY_TASK_SOFT_TIME_LIMIT}) must be < task_time_limit "
    f"({CELERY_TASK_TIME_LIMIT}) — otherwise a task can be hard-killed "
    "before it gets the soft-limit warning."
)
assert EXTRACT_TASK_SOFT_TIME_LIMIT < EXTRACT_TASK_TIME_LIMIT, (
    "Celery timeout misconfiguration: EXTRACT_TASK_SOFT_TIME_LIMIT "
    f"({EXTRACT_TASK_SOFT_TIME_LIMIT}) must be < EXTRACT_TASK_TIME_LIMIT "
    f"({EXTRACT_TASK_TIME_LIMIT})."
)
assert (
    max(CELERY_TASK_TIME_LIMIT, EXTRACT_TASK_TIME_LIMIT)
    < CELERY_BROKER_VISIBILITY_TIMEOUT
), (
    "Celery timeout misconfiguration: the broker visibility_timeout "
    f"({CELERY_BROKER_VISIBILITY_TIMEOUT}) must exceed every task_time_limit "
    f"(shared={CELERY_TASK_TIME_LIMIT}, EXTRACT={EXTRACT_TASK_TIME_LIMIT}) — "
    "otherwise a task running right up against its own hard limit can be "
    "redelivered and run twice before the first copy is killed."
)

AI_BASE_URL = os.getenv("AI_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
AI_SUMMARY_MODEL = os.getenv("AI_SUMMARY_MODEL", "qwen3.5:9b")
AI_EMBED_MODEL = os.getenv("AI_EMBED_MODEL", "nomic-embed-text:v1.5")
AI_EMBED_DIM = int(os.getenv("AI_EMBED_DIM", "768"))  # nomic-embed-text default

# Largest original file the MCP get_original_file tool will hand to an agent.
MCP_MAX_DOWNLOAD_MB = int(os.getenv("MCP_MAX_DOWNLOAD_MB", "25"))
AI_USER_CONTEXT = os.getenv("AI_USER_CONTEXT", "")
# Read timeout (seconds) for streaming AI calls. Local inference on long prompts
# can easily exceed 60s; the default of 600s gives slow local models headroom.
AI_READ_TIMEOUT = float(os.getenv("AI_READ_TIMEOUT", "600"))
# Chandra OCR's own per-document wall-clock budget. Each page call already
# has its own AI_READ_TIMEOUT-bounded HTTP client timeout, but a many-page
# document run through a handful of page-parallel workers has no overall cap
# otherwise — extraction just keeps going, round after round, however long
# that takes. Deliberately well under CELERY_TASK_SOFT_TIME_LIMIT: giving up
# gracefully here returns whatever pages did complete, instead of the whole
# task later being hard-killed by Celery and losing all of that OCR work.
CHANDRA_DOCUMENT_DEADLINE_SECONDS = float(
    os.getenv("CHANDRA_DOCUMENT_DEADLINE_SECONDS", "1500")
)  # 25 min
# A page whose OCR call fails with a transient error (connection error,
# timeout, HTTP 429 or 5xx, or a 4xx whose body says the model was unloaded or
# is still loading) is retried this many times, waiting
# CHANDRA_PAGE_RETRY_BACKOFF_SECONDS * 2**n between attempts (at least a 503's
# numeric Retry-After, up to 60 s). Any other 4xx is never retried. Retries
# stop at the document deadline.
CHANDRA_PAGE_RETRIES = int(os.getenv("CHANDRA_PAGE_RETRIES", "2"))
CHANDRA_PAGE_RETRY_BACKOFF_SECONDS = float(
    os.getenv("CHANDRA_PAGE_RETRY_BACKOFF_SECONDS", "2")
)

# Name of a request header that tells a queueing proxy in front of the model
# server (e.g. llm-turnstile: ``X-Turnstile-Priority``) that a person is waiting:
# requests of the chat stream and the slicing review send it as ``high``. Empty
# (the default) sends no header at all; every other request leaves the proxy's
# own default priority in force. Never sent to an external endpoint.
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_RESERVED_HEADER_NAMES = frozenset(
    {"authorization", "content-type", "content-length", "host", "x-api-key"}
)
AI_PRIORITY_HEADER = os.getenv("AI_PRIORITY_HEADER", "").strip()
if AI_PRIORITY_HEADER and (
    not _HEADER_NAME_RE.fullmatch(AI_PRIORITY_HEADER)
    or AI_PRIORITY_HEADER.lower() in _RESERVED_HEADER_NAMES
):
    raise ValueError(
        f"AI_PRIORITY_HEADER={AI_PRIORITY_HEADER!r} is not usable: give the name of "
        "an HTTP header such as X-Turnstile-Priority (letters, digits and "
        "-!#$%&'*+.^_`|~ only; not Authorization, Content-Type, Content-Length, "
        "Host or X-Api-Key), or leave it empty to send no header."
    )

# AI Provider Configuration. Registered instances always store "auto" (the UI
# no longer exposes a manual picker — API shape is probed at runtime); this env
# default only applies to the no-instance fallback and as an explicit override.
AI_PROVIDER = os.getenv("AI_PROVIDER", "ollama").lower()
AI_API_KEY = os.getenv("AI_API_KEY", "not-needed")

# --- Authentication / Accounts ---
# When false, the request is auto-bound to the bootstrap admin (single-user dev
# mode): there is always exactly one current_user and no login is required.
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "true").lower() == "true"
# Self-service signup. Off by default — flip on (here or at runtime via the admin
# UI) once you intend to onboard additional users. New signups are regular users.
AUTH_SIGNUP_ENABLED = os.getenv("AUTH_SIGNUP_ENABLED", "false").lower() == "true"
# Optional code-driven provisioning of the first admin (e.g. Ansible). FRESH DB
# ONLY: both must be set, and they seed the primary admin exactly once when the
# database has no users. After setup they are inert — editing them does nothing;
# change the account from the UI. When unset, the one-time create-admin screen
# onboards the first admin instead.
BOOTSTRAP_ADMIN_EMAIL = os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
BOOTSTRAP_ADMIN_PASSWORD = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
# Signed-cookie session lifetime. Sessions older than this (by issued-at) are
# treated as logged out. Default 14 days.
SESSION_LIFETIME_SECONDS = int(os.getenv("SESSION_LIFETIME_SECONDS", "1209600"))

# OIDC / authentik (Phase 2). OIDC is active only when issuer + client id +
# secret are all set; otherwise the OIDC routes 404 and the login button hides.
OIDC_ISSUER = os.getenv("OIDC_ISSUER", "").strip().rstrip("/")
OIDC_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", "").strip()
OIDC_REDIRECT_URI = os.getenv(
    "OIDC_REDIRECT_URI", "http://localhost:8000/auth/oidc/callback"
)
OIDC_SCOPES = os.getenv("OIDC_SCOPES", "openid email profile")
OIDC_PROVIDER_NAME = os.getenv("OIDC_PROVIDER_NAME", "authentik")


def oidc_enabled() -> bool:
    return bool(OIDC_ISSUER and OIDC_CLIENT_ID and OIDC_CLIENT_SECRET)


# Fernet key for credentials stored in the settings JSON (Gmail tokens, AI API
# keys). Dedicated — not derived from SESSION_SECRET — so rotating the session
# secret can't strand stored tokens. Generated into .env by `make setup`.
SECRETS_ENCRYPTION_KEY = os.getenv("SECRETS_ENCRYPTION_KEY", "")
# Retired keys (comma-separated) that may still open old values after a rotation;
# the startup/daily reseal sweep moves them onto SECRETS_ENCRYPTION_KEY.
SECRETS_ENCRYPTION_KEY_PREVIOUS = os.getenv("SECRETS_ENCRYPTION_KEY_PREVIOUS", "")

# Gmail OAuth client — env fallback; Settings → Gmail overrides it (gmail_oauth_config).
GMAIL_CLIENT_ID = os.getenv("GMAIL_CLIENT_ID", "")
GMAIL_CLIENT_SECRET = os.getenv("GMAIL_CLIENT_SECRET", "")
# Empty = use the callback route on the host the request came in on.
GMAIL_REDIRECT_URI = os.getenv("GMAIL_REDIRECT_URI", "")

# Scan folder ingest
SCAN_INGEST_ROOT = DATA_DIR / "scans"
SCAN_INCOMING_DIR = SCAN_INGEST_ROOT / "incoming"
SCAN_PROCESSING_DIR = SCAN_INGEST_ROOT / "processing"
SCAN_PROCESSED_DIR = SCAN_INGEST_ROOT / "processed"
SCAN_FAILED_DIR = SCAN_INGEST_ROOT / "failed"
SCAN_POLL_INTERVAL_SECONDS = int(os.getenv("SCAN_POLL_INTERVAL_SECONDS", "30"))
# A file is claimed into processing/ via an atomic rename, then either
# archived to processed/ or moved to failed/ within one scan_and_ingest call
# — normally a few seconds. A directory that's been sitting in processing/
# longer than this was almost certainly abandoned by a worker that crashed
# mid-claim; the sweeper moves it to failed/ so it isn't stranded invisibly.
SCAN_PROCESSING_STALE_SECONDS = int(
    os.getenv("SCAN_PROCESSING_STALE_SECONDS", "600")
)  # 10 min

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# Where rate-limit counters live (a `limits` storage URI). Defaults to Redis so
# the budget is shared across workers; "memory://" keeps it per-process.
RATE_LIMIT_STORAGE_URI = os.getenv("RATE_LIMIT_STORAGE_URI", REDIS_URL)

TIMEZONE = os.getenv("TIMEZONE", "Europe/Berlin")

# Optional Host allow-list for /mcp (comma-separated, e.g. "sanctuary.example.org").
# Unset = any Host; bearer-token auth is the protection either way.
MCP_ALLOWED_HOSTS = [
    h.strip().lower()
    for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",")
    if h.strip()
]

CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3000,http://localhost:8000,http://host.docker.internal:3000,http://host.docker.internal:8000",
    ).split(",")
    if origin.strip()
]

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    pool_recycle=3600,
)


@event.listens_for(engine, "connect")
def register_pgvector_adapter(dbapi_conn, connection_record):
    """Register the pgvector type adapter on every new psycopg connection so
    `Vector` columns bind/read Python lists directly."""
    from pgvector.psycopg import register_vector

    register_vector(dbapi_conn)


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Vite build output of the SPA in frontend/ (index.html + hashed assets/).
FRONTEND_DIST = Path(
    os.getenv("FRONTEND_DIST", str(PROJECT_ROOT / "frontend" / "dist"))
)
