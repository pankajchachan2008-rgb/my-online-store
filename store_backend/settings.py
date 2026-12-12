from pathlib import Path
import os
import dj_database_url

# Base directory setup
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY')
if not SECRET_KEY:
    raise RuntimeError(
        "DJANGO_SECRET_KEY environment variable is not set. "
        "Set it in Render's environment variables before deploying."
    )

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = False

# Allowed hosts and trusted corporate endpoints
ALLOWED_HOSTS = [
    'cgsmart.in',
    'www.cgsmart.in',
    'my-online-store-ggbj.onrender.com',
]

# CSRF Trusted Origins
CSRF_TRUSTED_ORIGINS = [
    'https://cgsmart.in',
    'https://www.cgsmart.in',
    'https://my-online-store-ggbj.onrender.com',
]

# Application definition
INSTALLED_APPS = [
    'cloudinary_storage',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'cloudinary',
    'rest_framework',
    'products',
    'django.contrib.sitemaps',
    # Phase 2: Django Admin 2FA Security (OTP)
    'django_otp',
    'django_otp.plugins.otp_totp',
    'django.contrib.postgres',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'store_backend.middleware.BlockBadBotsMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # Phase 2: OTP Middleware (always directly below AuthenticationMiddleware)
    'django_otp.middleware.OTPMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'store_backend.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates', BASE_DIR / 'products' / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'products.context_processors.get_active_banners',
            ],
        },
    },
]

# Database Configuration
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
    }
}

if 'DATABASE_URL' in os.environ:
    DATABASES['default'] = dj_database_url.config(
        default=os.environ.get('DATABASE_URL'),
        # Short pooling + health checks prevents Aiven stale connections & OOM
        conn_max_age=60,
        conn_health_checks=True,
    )

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

# =====================================================================
#                 STATIC & MEDIA STORAGE (BULLETPROOF FIX)
# =====================================================================
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Legacy fallback for third-party packages
STATICFILES_STORAGE = 'django.contrib.staticfiles.storage.StaticFilesStorage'

# Modern Django 4.2+ Storage Dictionary (No post-processing crash)
STORAGES = {
    "default": {
        "BACKEND": "cloudinary_storage.storage.MediaCloudinaryStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# =====================================================================
#                 SECURITY HARDENING & SESSION SETTINGS
# =====================================================================
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/'

SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'

# Keep customer carts & logins persistent across mobile browser restarts (14 days)
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14

SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = "same-origin"

# =====================================================================
#                 EMAIL & CLOUDINARY CONFIGURATION
# =====================================================================
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = 'smtp-relay.brevo.com'
EMAIL_PORT = 587
EMAIL_HOST_USER = 'b368f6001@smtp-brevo.com'
EMAIL_HOST_PASSWORD = os.environ.get('BREVO_PASSWORD')
EMAIL_USE_TLS = True
EMAIL_USE_SSL = False
DEFAULT_FROM_EMAIL = 'support@cgsmart.in'

CLOUDINARY_STORAGE = {
    'CLOUD_NAME': os.environ.get('CLOUDINARY_CLOUD_NAME'),
    'API_KEY': os.environ.get('CLOUDINARY_API_KEY'),
    'API_SECRET': os.environ.get('CLOUDINARY_API_SECRET'),
}

# =====================================================================
#                 ADMIN & LOGGING
# =====================================================================
ADMINS = []

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'ERROR',
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': True,
        },
    },
}

# ERP Bulk Update ke liye Form Field Limit badhana (Default 1000 hota hai)
DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000

# =====================================================================
#                 CELERY, REDIS & CACHE SETTINGS (AIVEN SSL FIX)
# =====================================================================
RAW_REDIS_URL = os.environ.get('REDIS_URL', 'redis://localhost:6379/0')

# Safe query param handling for Celery's rediss:// SSL requirement
if RAW_REDIS_URL.startswith('rediss://') and 'ssl_cert_reqs' not in RAW_REDIS_URL:
    sep = '&' if '?' in RAW_REDIS_URL else '?'
    CELERY_REDIS_URL = f"{RAW_REDIS_URL}{sep}ssl_cert_reqs=CERT_NONE"
else:
    CELERY_REDIS_URL = RAW_REDIS_URL

CELERY_BROKER_URL = CELERY_REDIS_URL
CELERY_RESULT_BACKEND = CELERY_REDIS_URL

CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'Asia/Kolkata'

CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BROKER_TRANSPORT_OPTIONS = {
    'health_check_interval': 30,
    'socket_keepalive': True,
}
CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = {
    'health_check_interval': 30,
    'socket_keepalive': True,
}

# Shared Cache for django-ratelimit across Gunicorn workers
if os.environ.get('REDIS_URL'):
    _redis_cache_options = {}
    if RAW_REDIS_URL.startswith('rediss://') and 'ssl_cert_reqs' not in RAW_REDIS_URL:
        _redis_cache_options['ssl_cert_reqs'] = None
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': RAW_REDIS_URL,
            'OPTIONS': _redis_cache_options,
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        }
    }