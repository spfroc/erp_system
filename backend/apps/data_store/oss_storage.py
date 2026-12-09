"""阿里云 OSS 存储（可选）。

默认不启用；设置 USE_OSS_STORAGE=1 后 Django FileField / ManagedFile 走 OSS。
公告爬虫附件仍写本地，后续迁移可复用 get_oss_bucket() / build_oss_key()。
"""

from __future__ import annotations

import mimetypes
import os
from io import BytesIO
from typing import BinaryIO
from urllib.parse import urljoin

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import File
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


def oss_enabled() -> bool:
    return bool(getattr(settings, "USE_OSS_STORAGE", False))


def oss_config() -> dict[str, str]:
    access_id = (
        getattr(settings, "OSS_ACCESS_ID", "")
        or os.getenv("OSS_ACCESS_ID", "")
        or os.getenv("OSS_ACCESS_KEY_ID", "")
    ).strip()
    access_key = (
        getattr(settings, "OSS_ACCESS_KEY", "")
        or os.getenv("OSS_ACCESS_KEY", "")
        or os.getenv("OSS_ACCESS_KEY_SECRET", "")
    ).strip()
    bucket = (
        getattr(settings, "OSS_BUCKET", "")
        or os.getenv("OSS_BUCKET", "")
        or os.getenv("OSS_BUCKET_NAME", "")
    ).strip()
    endpoint = (
        getattr(settings, "OSS_ENDPOINT", "")
        or os.getenv("OSS_ENDPOINT", "")
    ).strip()
    domain = (
        getattr(settings, "OSS_DOMAIN", "")
        or os.getenv("OSS_DOMAIN", "")
    ).strip()
    prefix = (
        getattr(settings, "OSS_PREFIX", "")
        or os.getenv("OSS_PREFIX", "")
    ).strip().strip("/")
    return {
        "access_id": access_id,
        "access_key": access_key,
        "bucket": bucket,
        "endpoint": endpoint,
        "domain": domain,
        "prefix": prefix,
    }


def require_oss_config() -> dict[str, str]:
    cfg = oss_config()
    missing = [key for key in ("access_id", "access_key", "bucket", "endpoint") if not cfg.get(key)]
    if missing:
        raise ImproperlyConfigured(f"OSS 配置缺失: {', '.join(missing)}")
    return cfg


def normalize_oss_endpoint(endpoint: str) -> str:
    value = (endpoint or "").strip()
    if not value:
        return value
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return f"https://{value}"


def build_oss_key(name: str, *, prefix: str | None = None) -> str:
    """拼 object key；ManagedFile 的 upload_to 已含 business_documents/年/月。"""
    cfg_prefix = (prefix if prefix is not None else oss_config().get("prefix") or "").strip().strip("/")
    clean = str(name or "").lstrip("/")
    if not cfg_prefix:
        return clean
    if clean.startswith(f"{cfg_prefix}/"):
        return clean
    return f"{cfg_prefix}/{clean}"


def get_oss_bucket():
    import oss2

    cfg = require_oss_config()
    auth = oss2.Auth(cfg["access_id"], cfg["access_key"])
    return oss2.Bucket(auth, normalize_oss_endpoint(cfg["endpoint"]), cfg["bucket"])


def public_oss_url(name: str, *, already_keyed: bool = False) -> str:
    """拼 OSS 对象 HTTPS URL（仅供服务端探测/运维；业务下载勿把此链接下发给浏览器）。

    优先 OSS_DOMAIN；未配置时用虚拟主机：https://{bucket}.{endpoint}/...
    例：https://yizhichan.oss-cn-hangzhou.aliyuncs.com/erp-one/...
    """
    cfg = oss_config()
    key = name if already_keyed else build_oss_key(name)
    domain = (cfg.get("domain") or "").strip()
    if domain:
        if domain.startswith("//"):
            domain = f"https:{domain}"
        if not domain.startswith("http://") and not domain.startswith("https://"):
            domain = f"https://{domain}"
        return urljoin(domain.rstrip("/") + "/", key.lstrip("/"))
    endpoint = normalize_oss_endpoint(cfg.get("endpoint") or "")
    bucket = cfg.get("bucket") or ""
    host = endpoint.replace("https://", "").replace("http://", "")
    return f"https://{bucket}.{host}/{key.lstrip('/')}"


@deconstructible
class AliyunOSSStorage(Storage):
    """Django FileField 用的 OSS 后端；未配置齐全时初始化即报错，避免静默写丢。"""

    def __init__(self, location: str = "", **_kwargs):
        self.location = (location or "").strip().strip("/")
        self._bucket = None

    @property
    def bucket(self):
        if self._bucket is None:
            self._bucket = get_oss_bucket()
        return self._bucket

    def _full_name(self, name: str) -> str:
        base = str(name or "").lstrip("/")
        if self.location and not base.startswith(f"{self.location}/"):
            base = f"{self.location}/{base}"
        return build_oss_key(base)

    def _open(self, name: str, mode: str = "rb"):
        if "w" in mode or "a" in mode or "+" in mode:
            raise ValueError("AliyunOSSStorage 仅支持只读打开")
        key = self._full_name(name)
        result = self.bucket.get_object(key)
        data = result.read()
        return File(BytesIO(data), name=name)

    def _save(self, name: str, content: File) -> str:
        key = self._full_name(name)
        payload: BinaryIO | bytes
        if hasattr(content, "chunks"):
            buffer = BytesIO()
            for chunk in content.chunks():
                buffer.write(chunk)
            payload = buffer.getvalue()
        else:
            content.seek(0)
            payload = content.read()
        headers = {}
        content_type = getattr(content, "content_type", None) or mimetypes.guess_type(name)[0]
        if content_type:
            headers["Content-Type"] = content_type
        self.bucket.put_object(key, payload, headers=headers or None)
        # Django 存相对 name（不含全局 OSS_PREFIX 时与 key 一致）
        return name.lstrip("/")

    def delete(self, name: str) -> None:
        if not name:
            return
        try:
            self.bucket.delete_object(self._full_name(name))
        except Exception:
            # 删除缺失对象不阻断业务
            pass

    def exists(self, name: str) -> bool:
        if not name:
            return False
        return bool(self.bucket.object_exists(self._full_name(name)))

    def size(self, name: str) -> int:
        meta = self.bucket.get_object_meta(self._full_name(name))
        return int(meta.headers.get("Content-Length") or 0)

    def url(self, name: str) -> str:
        # 故意不返回 OSS 公网直链：浏览器一律走 /api/documents/<id>/，由服务端 get_object 转发。
        raise NotImplementedError(
            "OSS 文件请通过鉴权 API /api/documents/<id>/ 由服务端转发，不暴露外部直链"
        )

    def path(self, name: str) -> str:
        raise NotImplementedError("OSS 文件没有本地 path")

    def get_accessed_time(self, name: str):
        raise NotImplementedError("OSS 不提供 atime")

    def get_created_time(self, name: str):
        raise NotImplementedError("OSS 不提供 ctime")

    def get_modified_time(self, name: str):
        from django.utils import timezone

        meta = self.bucket.get_object_meta(self._full_name(name))
        # Last-Modified: HTTP date
        import email.utils
        from datetime import datetime, timezone as dt_timezone

        raw = meta.headers.get("Last-Modified")
        if not raw:
            return timezone.now()
        ts = email.utils.parsedate_to_datetime(raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt_timezone.utc)
        return ts
