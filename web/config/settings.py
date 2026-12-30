import os
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

# Local development keeps working with no environment at all (DEBUG on, SQLite,
# a fixed dev key). With DJANGO_DEBUG set to anything but "1" the settings
# below refuse to start on a missing or published secret, missing hosts, or a
# missing PostgreSQL URL, instead of quietly running with unsafe defaults.
DEV_SECRET_KEY = "dev-only-portage-secret"


def _env_list(name, default=""):
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


def _env_flag(name):
    return os.environ.get(name, "0") == "1"


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", DEV_SECRET_KEY)
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
# "*" only in development; elsewhere hosts must be named (or come from Render).
ALLOWED_HOSTS = _env_list("DJANGO_ALLOWED_HOSTS", "*" if DEBUG else "")
# Full origins (scheme and host) allowed to POST forms, e.g. https://portage.onrender.com.
CSRF_TRUSTED_ORIGINS = _env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

# Render sets RENDER_EXTERNAL_HOSTNAME to the service's public host name.
_render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
if _render_host:
    if "*" not in ALLOWED_HOSTS and _render_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_render_host)
    if f"https://{_render_host}" not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(f"https://{_render_host}")

if not DEBUG:
    if not SECRET_KEY.strip() or SECRET_KEY == DEV_SECRET_KEY:
        raise ImproperlyConfigured("Set DJANGO_SECRET_KEY to a private random value when DJANGO_DEBUG is not 1.")
    if not ALLOWED_HOSTS:
        raise ImproperlyConfigured("Set DJANGO_ALLOWED_HOSTS (comma-separated host names) when DJANGO_DEBUG is not 1.")

# DJANGO_HTTPS=1 means the site is served over HTTPS by a proxy that ends TLS
# and sets X-Forwarded-Proto (Render does). Only set it behind such a proxy:
# without one, a client could fake the header.
if _env_flag("DJANGO_HTTPS"):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    # Platform health checks call the container directly over plain HTTP.
    SECURE_REDIRECT_EXEMPT = [r"^health(/ready)?$"]
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", "31536000"))

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "trips",
]

MIDDLEWARE = [
    "config.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]


_LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _database():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        # SQLite lives on the container's disk, which free hosts wipe on every
        # restart, so outside development it needs an explicit opt-in.
        if not DEBUG and not _env_flag("DJANGO_ALLOW_SQLITE"):
            raise ImproperlyConfigured(
                "Set DATABASE_URL to a PostgreSQL URL when DJANGO_DEBUG is not 1 "
                "(or DJANGO_ALLOW_SQLITE=1 to use the local SQLite file on purpose)."
            )
        # The web server and the agent worker write to one file: wait for the
        # lock, and take it at the start of a transaction.
        return {
            "ENGINE": "django.db.backends.sqlite3",
            # The single-container image points this at a directory its user can write.
            "NAME": Path(os.environ.get("SQLITE_PATH") or BASE_DIR / "db.sqlite3"),
            "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
        }
    parsed = urlparse(url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise ImproperlyConfigured("DATABASE_URL must start with postgres:// or postgresql://.")
    # Query parameters (sslmode, channel_binding, ...) go to libpq unchanged.
    options = dict(parse_qsl(parsed.query))
    host = parsed.hostname or ""
    # Outside development, a remote database is reached over TLS unless the URL
    # says otherwise. Loopback and single-label hosts (a Compose service such as
    # "db") are private networks and keep libpq's default.
    if not DEBUG and "sslmode" not in options and "." in host and host not in _LOCAL_DB_HOSTS:
        options["sslmode"] = "require"
    config = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parsed.path.lstrip("/")),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": host,
        "PORT": parsed.port or 5432,
    }
    if options:
        config["OPTIONS"] = options
    return config


DATABASES = {"default": _database()}
AUTH_PASSWORD_VALIDATORS = []
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
if not DEBUG:
    # Serves collected static files (the admin's CSS and JS) from gunicorn;
    # in development runserver already does this.
    MIDDLEWARE.insert(MIDDLEWARE.index("django.middleware.security.SecurityMiddleware") + 1,
                      "whitenoise.middleware.WhiteNoiseMiddleware")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

GATE_URL = os.environ.get("GATE_URL", "http://127.0.0.1:8080")
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "amazon.nova-lite-v1:0")
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")

# "bedrock" calls Bedrock, which costs money, so the assistant is off unless asked
# for. "demo" is a scripted stand-in with no AI model and no AWS account.
AGENT_PROVIDER = os.environ.get("AGENT_PROVIDER", "off")
PLAN_API_LIMIT = 30  # POST /api/v1/plan calls per minute for one address
AGENT_DEMO_DELAY = float(os.environ.get("AGENT_DEMO_DELAY", "1"))  # seconds per demo reply
AGENT_DEADLINE_SECONDS = 30  # no new model call after this long
AGENT_LEASE_SECONDS = 90  # a run still going after this is given up
AGENT_QUEUE_TIMEOUT_SECONDS = 60  # a run no worker has started by then is given up
AGENT_QUEUE_LIMIT = 20  # runs waiting for a worker
AGENT_TTL_SECONDS = 30 * 60  # how long a priced trip can still be approved
AGENT_SESSION_LIMIT = 5  # runs per minute for one session
AGENT_GLOBAL_LIMIT = 30  # runs per minute for everyone

# Destination notes (trips/knowledge). "off", "demo" (word overlap, no AWS) or
# "bedrock" (an embedding model, costs money). By default it follows the assistant.
EMBEDDING_PROVIDER = os.environ.get("EMBEDDING_PROVIDER") or {"demo": "demo", "bedrock": "bedrock"}.get(
    AGENT_PROVIDER, "off"
)
BEDROCK_EMBED_MODEL_ID = os.environ.get("BEDROCK_EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0")
EMBEDDING_DIMENSIONS = int(os.environ.get("EMBEDDING_DIMENSIONS", "1024"))
# Notes less similar than this to the request are not used (bedrock only).
RAG_MIN_SCORE = float(os.environ.get("RAG_MIN_SCORE", "0.2"))
