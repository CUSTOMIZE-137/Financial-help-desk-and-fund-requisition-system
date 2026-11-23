"""Project configuration, with local SQLite defaults and environment overrides."""

import importlib.util
import os
from pathlib import Path
import sys
from urllib.parse import parse_qs, unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

from financial_helpdesk.storage import build_storages_setting

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv_files(*filenames: str) -> None:
    """Load key=value pairs from .env.local / .env without overriding existing process env."""
    for filename in filenames:
        env_path = BASE_DIR / filename
        if not env_path.is_file():
            continue
        try:
            content = env_path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value


# Load Neon-pulled .env.local and .env files automatically when present.
_load_dotenv_files(".env.local", ".env")

# Detect Vercel serverless runtime and target environment ("production", "preview", "development").
IS_VERCEL = os.getenv("VERCEL", "").lower() in {"1", "true"} or bool(
    os.getenv("VERCEL_ENV")
)
VERCEL_ENV = os.getenv("VERCEL_ENV", "").strip().lower()
VERCEL_TARGET_ENV = os.getenv("VERCEL_TARGET_ENV", VERCEL_ENV).strip().lower()
IS_VERCEL_PREVIEW = VERCEL_ENV == "preview" or (
    bool(VERCEL_TARGET_ENV) and VERCEL_TARGET_ENV not in {"production", "development"}
)

# Read environment configuration without requiring a dotenv dependency.
# Default DEBUG to False on Vercel unless explicitly overridden.
_default_debug = "False" if IS_VERCEL else "True"
DEBUG = os.getenv("DJANGO_DEBUG", os.getenv("DEBUG", _default_debug)).lower() in {
    "1",
    "true",
    "yes",
}
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", os.getenv("SECRET_KEY", ""))
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set when DEBUG is false.")
    SECRET_KEY = "local-development-only-change-before-deployment"

# Allow localhost for development and .vercel.app preview/production domains.
ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv(
        "DJANGO_ALLOWED_HOSTS",
        os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1,.vercel.app"),
    ).split(",")
    if host.strip()
]
# Automatically register Vercel system URLs for unique preview deployments,
# Git branch staging aliases (VERCEL_BRANCH_URL), and production domains.
_VERCEL_HOST_ENV_VARS = (
    "VERCEL_URL",
    "VERCEL_BRANCH_URL",
    "VERCEL_PROJECT_PRODUCTION_URL",
)
for _host_var in _VERCEL_HOST_ENV_VARS:
    _vercel_host = os.getenv(_host_var, "").strip()
    if _vercel_host and _vercel_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_vercel_host)

# Trust HTTPS origins on Vercel so CSRF-protected POST requests succeed across
# Production, Preview (branch/PR URLs), and Custom Staging domains.
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "DJANGO_CSRF_TRUSTED_ORIGINS",
        os.getenv("CSRF_TRUSTED_ORIGINS", "https://*.vercel.app"),
    ).split(",")
    if origin.strip()
]
for _host_var in _VERCEL_HOST_ENV_VARS:
    _vercel_host = os.getenv(_host_var, "").strip()
    if _vercel_host:
        _vercel_origin = f"https://{_vercel_host}"
        if _vercel_origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(_vercel_origin)

# Register Django's built-ins, the REST API, and the requisition domain app.
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "requisitions.apps.RequisitionsConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serve static assets via WhiteNoise when installed in the runtime environment.
    *(
        ["whitenoise.middleware.WhiteNoiseMiddleware"]
        if importlib.util.find_spec("whitenoise") is not None
        else []
    ),
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "requisitions.middleware.ForcePasswordChangeMiddleware",
    "requisitions.middleware.SiteMetadataHeadersMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "financial_helpdesk.urls"

# Shared templates receive request, authentication, messages, and role navigation.
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "requisitions.context_processors.role_navigation",
            ],
        },
    },
]

# Expose both deployment entry points for servers using either protocol.
WSGI_APPLICATION = "financial_helpdesk.wsgi.application"
ASGI_APPLICATION = "financial_helpdesk.asgi.application"


def _build_postgres_options(query_sslmode: str = "", query_channel_binding: str = "") -> dict:
    """Build PostgreSQL connection options including timeout, SSL mode, and channel binding."""
    options = {"connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT", "10"))}
    sslmode = os.getenv("DB_SSLMODE", "").strip() or query_sslmode
    if sslmode:
        options["sslmode"] = sslmode
    if query_channel_binding:
        options["channel_binding"] = query_channel_binding
    return options


def _database_from_url(database_url: str) -> dict:
    """Parse a PostgreSQL or SQLite connection URL into a Django DATABASES config."""
    parsed = urlparse(database_url)
    scheme = parsed.scheme.split("+", 1)[0].lower()
    if scheme in {"postgres", "postgresql", "pgsql"}:
        query = parse_qs(parsed.query)
        query_sslmode = query["sslmode"][0] if "sslmode" in query and query["sslmode"] else ""
        query_channel_binding = (
            query["channel_binding"][0]
            if "channel_binding" in query and query["channel_binding"]
            else ""
        )
        host = parsed.hostname or "localhost"
        is_pooled = "-pooler." in host
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed.path.lstrip("/")) or "financial_helpdesk",
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": host,
            "PORT": str(parsed.port or "5432"),
            # Neon pooled (-pooler) endpoints use PgBouncer in transaction mode; disable
            # server-side cursors and reset connection age on serverless runtimes.
            "CONN_MAX_AGE": int(
                os.getenv("DB_CONN_MAX_AGE", "0" if (IS_VERCEL or is_pooled) else "60")
            ),
            "CONN_HEALTH_CHECKS": os.getenv("DB_CONN_HEALTH_CHECKS", "True").lower()
            in {"1", "true", "yes"},
            "DISABLE_SERVER_SIDE_CURSORS": is_pooled,
            "OPTIONS": _build_postgres_options(query_sslmode, query_channel_binding),
        }
    if scheme == "sqlite":
        db_path = unquote(parsed.path)
        if db_path in {"", "/", "/:memory:"}:
            name = ":memory:"
        else:
            name = db_path.lstrip("/") if not db_path.startswith("//") else db_path[1:]
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": name or str(BASE_DIR / "db.sqlite3"),
        }
    raise ImproperlyConfigured(f"Unsupported database URL scheme: {parsed.scheme}")


# Per Neon Postgres best practices, schema migrations and session-level commands use the
# direct connection (DATABASE_URL_UNPOOLED), while web/API traffic uses pooled DATABASE_URL.
_DIRECT_DB_COMMANDS = {
    "migrate",
    "makemigrations",
    "sqlmigrate",
    "squashmigrations",
    "dbshell",
    "dumpdata",
    "loaddata",
}
_IS_DIRECT_DB_COMMAND = len(sys.argv) > 1 and sys.argv[1] in _DIRECT_DB_COMMANDS
DATABASE_URL_UNPOOLED = (
    os.getenv("DATABASE_URL_UNPOOLED") or os.getenv("POSTGRES_URL_NON_POOLING") or ""
).strip()
DATABASE_URL = (
    (DATABASE_URL_UNPOOLED if _IS_DIRECT_DB_COMMAND and DATABASE_URL_UNPOOLED else "")
    or os.getenv("DATABASE_URL")
    or os.getenv("POSTGRES_URL")
    or DATABASE_URL_UNPOOLED
    or ""
).strip()
DATABASE_ENGINE = os.getenv("DB_ENGINE", "").strip()
DB_CONN_MAX_AGE = int(os.getenv("DB_CONN_MAX_AGE", "0" if IS_VERCEL else "60"))
DB_CONN_HEALTH_CHECKS = os.getenv("DB_CONN_HEALTH_CHECKS", "True").lower() in {
    "1",
    "true",
    "yes",
}

# Support DATABASE_URL/POSTGRES_URL, explicit DB_ENGINE, or local SQLite.
if DATABASE_URL:
    DATABASES = {"default": _database_from_url(DATABASE_URL)}
elif DATABASE_ENGINE:
    if DATABASE_ENGINE == "django.db.backends.sqlite3":
        DATABASES = {
            "default": {
                "ENGINE": DATABASE_ENGINE,
                "NAME": os.getenv("DB_NAME", str(BASE_DIR / "db.sqlite3")),
            }
        }
    else:
        DATABASES = {
            "default": {
                "ENGINE": DATABASE_ENGINE,
                "NAME": os.getenv("DB_NAME", "financial_helpdesk"),
                "USER": os.getenv("DB_USER", ""),
                "PASSWORD": os.getenv("DB_PASSWORD", ""),
                "HOST": os.getenv("DB_HOST", ""),
                "PORT": os.getenv("DB_PORT", ""),
                "CONN_MAX_AGE": DB_CONN_MAX_AGE,
                "CONN_HEALTH_CHECKS": DB_CONN_HEALTH_CHECKS,
                "OPTIONS": _build_postgres_options()
                if "postgresql" in DATABASE_ENGINE
                else {},
            }
        }
elif os.getenv("DB_NAME") and os.getenv("DB_HOST"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("DB_NAME", "financial_helpdesk"),
            "USER": os.getenv("DB_USER", ""),
            "PASSWORD": os.getenv("DB_PASSWORD", ""),
            "HOST": os.getenv("DB_HOST", "localhost"),
            "PORT": os.getenv("DB_PORT", "5432"),
            "CONN_MAX_AGE": DB_CONN_MAX_AGE,
            "CONN_HEALTH_CHECKS": DB_CONN_HEALTH_CHECKS,
            "OPTIONS": _build_postgres_options(),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# Caching configuration (Redis in production when REDIS_URL is set, LocMemCache otherwise).
CACHE_DEFAULT_TIMEOUT = int(os.getenv("CACHE_DEFAULT_TIMEOUT", "300"))
REDIS_URL = os.getenv("REDIS_URL", os.getenv("CACHE_URL", "")).strip()
CACHE_BACKEND = os.getenv("CACHE_BACKEND", "").strip()
if CACHE_BACKEND:
    CACHES = {
        "default": {
            "BACKEND": CACHE_BACKEND,
            "LOCATION": os.getenv("CACHE_LOCATION", REDIS_URL or "financial-helpdesk-cache"),
            "TIMEOUT": CACHE_DEFAULT_TIMEOUT,
        }
    }
elif REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "TIMEOUT": CACHE_DEFAULT_TIMEOUT,
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "financial-helpdesk-local",
            "TIMEOUT": CACHE_DEFAULT_TIMEOUT,
        }
    }

SESSION_ENGINE = os.getenv(
    "SESSION_ENGINE",
    "django.contrib.sessions.backends.cached_db"
    if REDIS_URL
    else "django.contrib.sessions.backends.db",
)

# Use the workflow-aware account model and Django's standard password policy.
AUTH_USER_MODEL = "requisitions.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static and shared/object media storage configuration.
STATIC_URL = os.getenv("STATIC_URL", "static/")
STATIC_ROOT = Path(os.getenv("STATIC_ROOT", str(BASE_DIR / "staticfiles")))
STATICFILES_DIRS = [BASE_DIR / "static"]
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", str(BASE_DIR / "media")))
MEDIA_URL = os.getenv("MEDIA_URL", "media/")

AWS_STORAGE_BUCKET_NAME = os.getenv(
    "AWS_STORAGE_BUCKET_NAME", os.getenv("S3_BUCKET_NAME", "")
).strip()
AWS_S3_REGION_NAME = os.getenv("AWS_S3_REGION_NAME", "us-east-1").strip()
AWS_S3_ENDPOINT_URL = os.getenv("AWS_S3_ENDPOINT_URL", "").strip() or None
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "").strip() or None
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "").strip() or None
AWS_LOCATION = os.getenv(
    "AWS_LOCATION",
    "preview/media" if IS_VERCEL_PREVIEW else "media",
).strip("/")
AWS_S3_CUSTOM_DOMAIN = os.getenv("AWS_S3_CUSTOM_DOMAIN", "").strip()
AWS_QUERYSTRING_AUTH = os.getenv("AWS_QUERYSTRING_AUTH", "True").lower() in {
    "1",
    "true",
    "yes",
}
AWS_QUERYSTRING_EXPIRE = int(os.getenv("AWS_QUERYSTRING_EXPIRE", "300"))
AWS_S3_ENCRYPT = os.getenv("AWS_S3_ENCRYPT", "True").lower() in {"1", "true", "yes"}
STORAGE_USE_SIGNED_REDIRECT = os.getenv("STORAGE_USE_SIGNED_REDIRECT", "False").lower() in {
    "1",
    "true",
    "yes",
}
STORAGES = build_storages_setting(debug=DEBUG)

# Background task queue configuration ("eager", "thread", or "db_queue").
BACKGROUND_TASK_MODE = os.getenv("BACKGROUND_TASK_MODE", "eager").strip().lower()
WORKFLOW_EMAIL_NOTIFICATIONS = os.getenv(
    "WORKFLOW_EMAIL_NOTIFICATIONS", "False"
).lower() in {"1", "true", "yes"}

# Vercel serverless functions have a 4.5 MB request body limit; default to 4 MB on Vercel.
MAX_UPLOAD_SIZE_MB = int(
    os.getenv("MAX_UPLOAD_SIZE_MB", "4" if IS_VERCEL else "15")
)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

# Login protection: combined per-IP rate limiting and per-account lockout.
LOGIN_LOCKOUT_THRESHOLD = int(os.getenv("LOGIN_LOCKOUT_THRESHOLD", "5"))
LOGIN_LOCKOUT_WINDOW_SECONDS = int(os.getenv("LOGIN_LOCKOUT_WINDOW_SECONDS", "900"))
LOGIN_LOCKOUT_DURATION_SECONDS = int(os.getenv("LOGIN_LOCKOUT_DURATION_SECONDS", "900"))
LOGIN_IP_RATE_LIMIT = int(os.getenv("LOGIN_IP_RATE_LIMIT", "20"))
LOGIN_IP_RATE_WINDOW_SECONDS = int(os.getenv("LOGIN_IP_RATE_WINDOW_SECONDS", "300"))
LOGIN_TRUSTED_PROXY_COUNT = int(
    os.getenv("LOGIN_TRUSTED_PROXY_COUNT", "1" if IS_VERCEL else "0")
)

# Browser sessions support the UI; Basic auth is available to API clients.
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
        "rest_framework.authentication.BasicAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
        "requisitions.middleware.PasswordResetCompletedPermission",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
}

# Email, branding, canonical metadata, and site URL configuration.
SITE_NAME = os.getenv("SITE_NAME", "FinanceDesk").strip() or "FinanceDesk"
ORGANIZATION_NAME = (
    os.getenv("ORGANIZATION_NAME", "Mukisa Foundation").strip() or "Mukisa Foundation"
)
# Only load Vercel's edge Speed Insights script on production/preview Vercel deployments
# so local development and self-hosted environments never log a 404 console error.
ENABLE_VERCEL_SPEED_INSIGHTS = os.getenv(
    "ENABLE_VERCEL_SPEED_INSIGHTS", "True" if (IS_VERCEL and not DEBUG) else "False"
).lower() in {"1", "true", "yes"}
# Optional canonical production origin (e.g. https://finance.mukisafoundation.org) used for
# canonical links, Open Graph URLs, and sitemap entries so preview domains are never indexed.
CANONICAL_SITE_URL = os.getenv("CANONICAL_SITE_URL", "").strip().rstrip("/")
# On Vercel Preview / Staging, automatically default SITE_URL to the branch/preview URL.
_default_vercel_host = (
    (os.getenv("VERCEL_BRANCH_URL") or os.getenv("VERCEL_URL") or "").strip()
    if IS_VERCEL_PREVIEW
    else (os.getenv("VERCEL_PROJECT_PRODUCTION_URL") or os.getenv("VERCEL_URL") or "").strip()
)
SITE_URL = os.getenv(
    "SITE_URL",
    CANONICAL_SITE_URL
    or (f"https://{_default_vercel_host}" if _default_vercel_host else "http://127.0.0.1:8000"),
)
SECURE_REFERRER_POLICY = os.getenv("SECURE_REFERRER_POLICY", "strict-origin-when-cross-origin")
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend"
    if EMAIL_HOST
    else "django.core.mail.backends.console.EmailBackend",
)
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() in {"1", "true", "yes"}
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "False").lower() in {"1", "true", "yes"}
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@financedesk.local")

# Browsers must send session and CSRF cookies over HTTPS outside development.
# Honor X-Forwarded-Proto from reverse proxies (e.g. Caddy, Vercel) when determining request.is_secure().
if not DEBUG:
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "True").lower() in {
        "1",
        "true",
        "yes",
    }
    CSRF_COOKIE_SECURE = os.getenv("CSRF_COOKIE_SECURE", "True").lower() in {
        "1",
        "true",
        "yes",
    }
    SESSION_COOKIE_HTTPONLY = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = os.getenv("USE_X_FORWARDED_HOST", "False").lower() in {
        "1",
        "true",
        "yes",
    }
    SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", "False").lower() in {
        "1",
        "true",
        "yes",
    }
    SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv(
        "SECURE_HSTS_INCLUDE_SUBDOMAINS", "True"
    ).lower() in {"1", "true", "yes"}
    SECURE_HSTS_PRELOAD = os.getenv(
        "SECURE_HSTS_PRELOAD", "False" if IS_VERCEL_PREVIEW else "True"
    ).lower() in {"1", "true", "yes"}

# Structured operational logging.
LOG_LEVEL = os.getenv("DJANGO_LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "structured": {
            "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "structured",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": LOG_LEVEL,
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": LOG_LEVEL,
            "propagate": False,
        },
        "requisitions": {
            "handlers": ["console"],
            "level": LOG_LEVEL,
            "propagate": False,
        },
    },
}
