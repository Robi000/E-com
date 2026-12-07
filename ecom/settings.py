"""deliverTULU | Django settings for the ecom project.

Local development configuration. Keep this file private if it contains real
credentials. Before deployment, review the production checklist at the end.
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# 01 / Security and environment
DEBUG = True
SECRET_KEY = 'zkyrfp^=8vh$)_4uzae8@obxob3irsb=nw*my$&0j(wy4kvr%c'
ALLOWED_HOSTS = ['localhost', '127.0.0.1', '[::1]']
CSRF_TRUSTED_ORIGINS = []

# 02 / Applications
INSTALLED_APPS = [
    'unfold',
    'unfold.contrib.filters',
    'unfold.contrib.forms',
    'unfold.contrib.inlines',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django_htmx',
    'pwa',
    'huey.contrib.djhuey',
    'accounts',
    'marketplace',
    'orders',
]
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'django_htmx.middleware.HtmxMiddleware',
]
ROOT_URLCONF = 'ecom.urls'
WSGI_APPLICATION = 'ecom.wsgi.application'
ASGI_APPLICATION = 'ecom.asgi.application'

# 03 / Templates
TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [BASE_DIR / 'templates'],
    'APP_DIRS': True,
    'OPTIONS': {'context_processors': [
        'django.template.context_processors.request',
        'django.contrib.auth.context_processors.auth',
        'django.contrib.messages.context_processors.messages',
    ]},
}]

# 04 / Database
DATABASES = {'default': {
    'ENGINE': 'django.db.backends.sqlite3',
    'NAME': BASE_DIR / 'db.sqlite3',
    'OPTIONS': {'timeout': 20},
}}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# 05 / Authentication and role destinations
AUTH_USER_MODEL = 'accounts.User'
AUTHENTICATION_BACKENDS = ['django.contrib.auth.backends.ModelBackend']
ACCOUNTS_SESSION_BACKEND = 'django.contrib.auth.backends.ModelBackend'
LOGIN_URL = '/auth/'
LOGIN_REDIRECT_URL = '/shop/'
LOGOUT_REDIRECT_URL = '/auth/'
ACCOUNTS_ROLE_DESTINATIONS = {
    'customer': '/shop/',
    'vendor': '/vendor/',
    'rider': '/rider/',
    'admin': '/admin/',
}
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# 06 / Manual SMS verification via private Telegram operator chat
# No .env required. Never commit actual bot credentials to a repository.
TELEGRAM_BOT_TOKEN = '8326068578:AAGzksGt0IB4nOL_YYrzdTvnnDdpCg73CHA'  # Paste your BotFather token here.
TELEGRAM_ADMIN_CHAT_ID = '6411566688'  # Paste your private numeric chat ID here.
# Enables the manual SMS recovery path in the supplied accounts views.
# Does not configure an automated SMS gateway or disable/enable OTP endpoints.
ACCOUNTS_SMS_ENABLED = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_CHAT_ID)

# 07 / Sessions, cookies and browser security
SESSION_ENGINE = 'django.contrib.sessions.backends.db'
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_SAVE_EVERY_REQUEST = False
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_HTTPONLY = False  # Fetch API may read the CSRF cookie.
CSRF_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'

# 08 / Cache (single-process development only)
CACHES = {'default': {
    'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    'LOCATION': 'delivertulu-cache',
    'TIMEOUT': 300,
}}

# 09 / Ethiopia regional configuration
LANGUAGE_CODE = 'en'
TIME_ZONE = 'Africa/Addis_Ababa'
USE_I18N = True
USE_TZ = True
LANGUAGES = [
    ('en', 'English'),
    ('am', 'Amharic'),
    ('om', 'Afaan Oromoo'),
]
LOCALE_PATHS = [BASE_DIR / 'locale']

# 10 / Static assets and uploaded media
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static'] if (BASE_DIR / 'static').is_dir() else []
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
# Threshold for temporary-file buffering, not a maximum upload size.
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024

# 11 / Email (development console)
MAILERS = {'default': {
    'BACKEND': 'django.core.mail.backends.console.EmailBackend',
}}

# 12 / Unfold back office
UNFOLD = {
    'SITE_TITLE': 'deliverTULU Admin',
    'SITE_HEADER': 'deliverTULU',
    'SITE_SUBHEADER': 'Neighborhood delivery operations',
    'SITE_URL': '/',
    'SITE_SYMBOL': 'storefront',
    'SHOW_HISTORY': True,
    'SHOW_VIEW_ON_SITE': True,
    'SHOW_BACK_BUTTON': True,
    'BORDER_RADIUS': '8px',
    'COLORS': {'primary': {
        '50': '#ecfdf5', '100': '#d1fae5', '200': '#a7f3d0',
        '300': '#6ee7b7', '400': '#34d399', '500': '#10b981',
        '600': '#059669', '700': '#047857', '800': '#065f46',
        '900': '#064e3b', '950': '#022c22',
    }},
    'SIDEBAR': {'show_search': True, 'show_all_applications': True},
}

# 13 / Progressive Web App
PWA_APP_NAME = 'deliverTULU'
PWA_APP_DESCRIPTION = 'Your neighborhood shops, delivered to your door.'
PWA_APP_THEME_COLOR = '#059669'
PWA_APP_BACKGROUND_COLOR = '#ffffff'
PWA_APP_DISPLAY = 'standalone'
PWA_APP_ORIENTATION = 'portrait'
PWA_APP_START_URL = '/'
PWA_APP_SCOPE = '/'
PWA_APP_DEBUG_MODE = DEBUG
# Add custom 192x192 and 512x512 icons when the actual assets exist.
# Use a custom service worker before enabling offline order submission;
# never cache private API responses, auth pages or admin pages.

# 14 / Background jobs
# In-memory inline tasks in development: no Redis server required.
HUEY = {
    'huey_class': 'huey.MemoryHuey',
    'name': 'delivertulu',
    'results': True,
    'store_none': False,
    'immediate': True,
    'utc': True,
    'consumer': {'workers': 2, 'worker_type': 'thread'},
}

# 15 / Logging
# Do not log OTPs, bot tokens, request bodies or private customer data.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'root': {'handlers': ['console'], 'level': 'WARNING'},
}

# Production checklist (not automatically configured):
# - Replace SECRET_KEY with a fresh private key; set DEBUG=False.
# - Set actual ALLOWED_HOSTS, HTTPS and trusted origins as needed.
# - Move SQLite to PostgreSQL with a planned data migration.
# - Use shared Redis cache for rate limits and RedisHuey for durable jobs.
# - Set Huey immediate=False and run a separate consumer process.
# - Serve collected static files and uploaded media through the web server.
# - Keep credentials out of Git; secure backups and operator chat access.
# - Review the service worker and run manage.py check --deploy.
