import os
from pathlib import Path

from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-only-change-me")
DEBUG = os.getenv("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = os.getenv(
    "DJANGO_ALLOWED_HOSTS",
    "localhost,127.0.0.1,0.0.0.0,backend,comp,one,182.168.1.166,182.168.1.120",
).split(",")
CSRF_TRUSTED_ORIGINS = [
    origin
    for origin in [
        *os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(","),
        "http://localhost:18082",
        "http://127.0.0.1:18082",
        "http://comp:18082",
        "http://one:18082",
        "http://182.168.1.166:18082",
        "http://182.168.1.120:18082",
    ]
    if origin.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "corsheaders",
    "apps.data_store",
    "apps.assistant",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.gzip.GZipMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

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

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": os.getenv("MYSQL_DATABASE", "yicai_erp"),
        "USER": os.getenv("MYSQL_USER", "yicai"),
        "PASSWORD": os.getenv("MYSQL_PASSWORD", "yicai"),
        "HOST": os.getenv("MYSQL_HOST", "localhost"),
        "PORT": os.getenv("MYSQL_PORT", "3306"),
        "CONN_MAX_AGE": int(os.getenv("MYSQL_CONN_MAX_AGE", "60")),
        "OPTIONS": {
            "charset": "utf8mb4",
            "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
        },
    }
}

if os.getenv("USE_SQLITE", "0") == "1":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "local-preview.sqlite3",
        }
    }

if mysql_ssl_ca := os.getenv("MYSQL_SSL_CA"):
    DATABASES["default"]["OPTIONS"]["ssl"] = {"ca": mysql_ssl_ca}

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
MEDIA_ROOT = BASE_DIR / "media"
MEDIA_URL = os.getenv("MEDIA_URL", "/media/")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# 阿里云 OSS（默认关闭；USE_OSS_STORAGE=1 后 ManagedFile 等 FileField 写入 OSS）
# 密钥只放环境变量 / .env.oss.local，勿提交仓库。
OSS_ACCESS_ID = os.getenv("OSS_ACCESS_ID", "") or os.getenv("OSS_ACCESS_KEY_ID", "")
OSS_ACCESS_KEY = os.getenv("OSS_ACCESS_KEY", "") or os.getenv("OSS_ACCESS_KEY_SECRET", "")
OSS_BUCKET = os.getenv("OSS_BUCKET", "") or os.getenv("OSS_BUCKET_NAME", "")
OSS_ENDPOINT = os.getenv("OSS_ENDPOINT", "")
OSS_DOMAIN = os.getenv("OSS_DOMAIN", "")
OSS_PREFIX = os.getenv("OSS_PREFIX", "erp").strip().strip("/")
USE_OSS_STORAGE = os.getenv("USE_OSS_STORAGE", "0") == "1"

STORAGES = {
    "default": {
        "BACKEND": (
            "apps.data_store.oss_storage.AliyunOSSStorage"
            if USE_OSS_STORAGE
            else "django.core.files.storage.FileSystemStorage"
        ),
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_SAVE_EVERY_REQUEST = False
CSRF_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SAMESITE = "Lax"

CORS_ALLOWED_ORIGINS = [
    origin
    for origin in [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:18082",
        "http://127.0.0.1:18082",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://comp:5173",
        "http://comp:5174",
        "http://comp:18082",
        "http://comp:8000",
        "http://comp:18080",
        "http://182.168.1.166:18082",
        "http://182.168.1.166:18080",
        "http://one:18082",
        "http://one:18080",
        "http://182.168.1.120:18082",
        "http://182.168.1.120:18080",
        "https://assist.qlyc.co",
        "https://qlyc.co",
        "https://www.qlyc.co",
        "https://yizhichan.co",
        "https://www.yizhichan.co",
        "http://qinghuicai.cn",
        "http://www.qinghuicai.cn",
        "https://qinghuicai.cn",
        "https://www.qinghuicai.cn",
        "https://preview.qinghuicai.cn",
        "https://portal.qlyc.co",
        "https://preview.qlyc.co",
        "https://yizhichan.qlyc.co",
        "https://preview.yizhichan.co",
        *os.getenv("DJANGO_CORS_ALLOWED_ORIGINS", "").split(","),
    ]
    if origin.strip()
]
CORS_ALLOW_ALL_ORIGINS = os.getenv("CORS_ALLOW_ALL_ORIGINS", "0") == "1"
CORS_ALLOW_CREDENTIALS = True

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
}

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
# 扫码登录 ticket / 列表短缓存需跨 gunicorn worker 共享，勿用默认 LocMem
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": os.getenv("DJANGO_CACHE_REDIS_URL", REDIS_URL),
        "KEY_PREFIX": "yzc",
        "TIMEOUT": 300,
    }
}
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", REDIS_URL)
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# 全量采集 timeout=86400；acks_late 下 visibility 过短会重复投递导致状态错乱
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "visibility_timeout": int(os.getenv("CELERY_VISIBILITY_TIMEOUT", "90000")),
}
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_ROUTES = {
    "apps.data_store.dev_ops_tasks.run_crawler_script": {"queue": "crawler"},
}
CELERY_BEAT_SCHEDULE = {
    "tick-dev-ops-jobs": {
        "task": "apps.data_store.dev_ops_tasks.tick_scheduled_jobs",
        "schedule": 60.0,
    },
    "daily-notice-digest": {
        "task": "apps.data_store.notice_digest_tasks.run_daily_notice_digest",
        # 每分钟检查账号自定义推送时刻（最多 5 个；1 小时内最多 3 个）
        "schedule": crontab(minute="*"),
    },
    # 预热门户/官网大厅页缓存与 COUNT，避免闲置后翻页冷查
    "warm-portal-hot-paths": {
        "task": "apps.data_store.portal_warm_tasks.warm_portal_hot_paths",
        "schedule": 120.0,
    },
}

# 微信认证服务号（公众平台 AppID/AppSecret，非开放平台）
WECHAT_MP_APP_ID = os.getenv("WECHAT_MP_APP_ID", "").strip()
WECHAT_MP_APP_SECRET = os.getenv("WECHAT_MP_APP_SECRET", "").strip()
WECHAT_MP_TOKEN = os.getenv("WECHAT_MP_TOKEN", "").strip()
WECHAT_MP_AES_KEY = os.getenv("WECHAT_MP_AES_KEY", "").strip()
WECHAT_MP_TEMPLATE_ID_NOTICE_DIGEST = os.getenv("WECHAT_MP_TEMPLATE_ID_NOTICE_DIGEST", "").strip()
WECHAT_MP_OAUTH_REDIRECT_URI = os.getenv("WECHAT_MP_OAUTH_REDIRECT_URI", "").strip()
WECHAT_MP_PORTAL_NOTICE_URL = os.getenv("WECHAT_MP_PORTAL_NOTICE_URL", "").strip()
NOTICE_CRAWLER_DIR = os.getenv("NOTICE_CRAWLER_DIR", str(BASE_DIR.parent / "notice_crawler"))
# 若设置，devops crawler 脚本经 docker exec 进该容器执行（生产 notice-crawler 已有依赖/SOCKS）。
NOTICE_CRAWLER_DOCKER_CONTAINER = os.getenv("NOTICE_CRAWLER_DOCKER_CONTAINER", "").strip()

