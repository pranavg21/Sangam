"""Explicit modes. No anonymous access or example data unless the operator selects demo."""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

from sangam.database import managed_db

BASE_DIR = Path(__file__).resolve().parent.parent
MODE = os.getenv("SANGAM_MODE", "production")
if MODE not in ("production", "demo", "test"):
    raise ImproperlyConfigured("Set SANGAM_MODE to production, demo or test.")
DEMO = MODE == "demo"
PRODUCTION = MODE == "production"
DEBUG = False
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if PRODUCTION:
        raise ImproperlyConfigured("A unique DJANGO_SECRET_KEY is required.")
    SECRET_KEY = "local-tests-and-fictional-data-only"
if PRODUCTION and len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("Set a strong random DJANGO_SECRET_KEY.")
ORIGIN = os.getenv("SANGAM_ORIGIN", "http://localhost:3000").rstrip("/")
origin = urlsplit(ORIGIN)
if not origin.hostname or origin.path or origin.query or origin.fragment or origin.username:
    raise ImproperlyConfigured("Set an exact origin including scheme, without path.")
if PRODUCTION and origin.scheme != "https":
    raise ImproperlyConfigured("A secure SANGAM_ORIGIN is required.")
RP_ID = origin.hostname
ALLOWED_HOSTS = list(dict.fromkeys([RP_ID, *os.getenv("SANGAM_EXTRA_HOSTS", "").split(",")]))
ALLOWED_HOSTS = [h.strip() for h in ALLOWED_HOSTS if h.strip()]
if "*" in ALLOWED_HOSTS:
    raise ImproperlyConfigured("Only explicit hosts are supported.")
CSRF_TRUSTED_ORIGINS = [ORIGIN]
if not PRODUCTION:
    ALLOWED_HOSTS += ["testserver", "localhost", "127.0.0.1", "[::1]"]
    CSRF_TRUSTED_ORIGINS += ["http://localhost:3000", "http://127.0.0.1:3000"]
if os.getenv("SANGAM_TRUST_TLS_PROXY") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = PRODUCTION
SECURE_REDIRECT_EXEMPT = [r"^health/(live|ready)/$"]
SECURE_HSTS_SECONDS = 31536000 if PRODUCTION else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = PRODUCTION
SECURE_HSTS_PRELOAD = False
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = PRODUCTION
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_NAME = "__Host-sangam" if PRODUCTION else "sangam"
SESSION_COOKIE_AGE = 60 * 15
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
CSRF_COOKIE_SECURE = PRODUCTION
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

DATABASE_URL = os.getenv("DATABASE_URL")
if os.getenv("SANGAM_DB_SECRET"):
    if DATABASE_URL or not PRODUCTION:
        raise ImproperlyConfigured(
            "Use one database source. Managed credentials require production mode."
        )
    DB = managed_db(os.environ)
elif DATABASE_URL:
    DB = dj_database_url.parse(DATABASE_URL, conn_max_age=60, conn_health_checks=True)
else:
    raise ImproperlyConfigured("Set a PostgreSQL database connection.")
if DB["ENGINE"] != "django.db.backends.postgresql":
    raise ImproperlyConfigured("Only PostgreSQL is supported.")
if PRODUCTION and DB.get("OPTIONS", {}).get("sslmode") != "verify-full":
    raise ImproperlyConfigured("Production requires database TLS with hostname verification.")
DB.setdefault("OPTIONS", {})["connect_timeout"] = 5
DATABASES = {"default": DB}
OPERATIONS_ROLE = os.getenv("SANGAM_OPS_ROLE", "sangam_ops")
RUNTIME_ROLE = os.getenv("SANGAM_RUNTIME_ROLE", "sangam_app")
TEST_ROLE = os.getenv("SANGAM_TEST_ROLE", "sangam_qa")
if MODE == "test" and not ("pytest" in sys.modules or "test" in sys.argv):
    raise ImproperlyConfigured("Test mode cannot serve traffic.")
SITE_LIMIT = 100
DATA_UPLOAD_MAX_MEMORY_SIZE = 600 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 180
DATA_UPLOAD_MAX_NUMBER_FILES = 1
FILE_UPLOAD_MAX_MEMORY_SIZE = DATA_UPLOAD_MAX_MEMORY_SIZE
FILE_UPLOAD_HANDLERS = ["desk.intake.BoundedUploadHandler"]
PASSWORD_HASHERS = ["django.contrib.auth.hashers.Argon2PasswordHasher"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 15},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "desk",
]
MIDDLEWARE = [
    "desk.middleware.SecurityHeaders",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "desk.middleware.WorkspaceAccess",
]
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"
ROOT_URLCONF = "sangam.urls"
WSGI_APPLICATION = "sangam.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "desk.ui.context",
            ],
            "builtins": ["desk.templatetags.presentation"],
        },
    }
]
LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
if PRODUCTION:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    }
else:
    WHITENOISE_USE_FINDERS = True
    WHITENOISE_AUTOREFRESH = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
CSRF_FAILURE_VIEW = "desk.views.auth.csrf_failure"
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"safe": {"format": "%(levelname)s %(name)s"}},
    "handlers": {
        "safe": {"class": "logging.StreamHandler", "formatter": "safe"},
        "telemetry": {"class": "logging.StreamHandler"},
    },
    "loggers": {
        "sangam": {
            "handlers": ["telemetry"],
            "level": "INFO" if PRODUCTION else "WARNING",
            "propagate": False,
        },
        "django": {"handlers": ["safe"], "level": "WARNING", "propagate": False},
        "django.server": {"handlers": ["safe"], "level": "WARNING", "propagate": False},
    },
}
