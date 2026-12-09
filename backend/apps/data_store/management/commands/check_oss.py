"""探测阿里云 OSS 配置是否可用（不切换默认存储，不发布业务流量）。"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.data_store.oss_storage import (
    build_oss_key,
    get_oss_bucket,
    public_oss_url,
    require_oss_config,
)


class Command(BaseCommand):
    help = "检查 OSS 环境变量并尝试写入/删除探测对象（不启用 USE_OSS_STORAGE 也可跑）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--write-probe",
            action="store_true",
            help="写入并删除 erp/_oss_probe.txt，验证读写权限",
        )

    def handle(self, *args, **options):
        try:
            cfg = require_oss_config()
        except Exception as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            self.style.NOTICE(
                "bucket={bucket} endpoint={endpoint} domain={domain} prefix={prefix}".format(
                    **{k: cfg[k] or "(空)" for k in ("bucket", "endpoint", "domain", "prefix")}
                )
            )
        )
        try:
            bucket = get_oss_bucket()
            # 轻量探测：列举最多 1 个对象（object_list 是 list，不能 next）
            _ = bucket.list_objects(prefix=build_oss_key(""), max_keys=1).object_list
        except Exception as exc:
            raise CommandError(f"连接 OSS 失败: {exc}") from exc

        self.stdout.write(self.style.SUCCESS("OSS 连接成功"))
        sample = build_oss_key("business_documents/demo.pdf")
        self.stdout.write(f"示例 key: {sample}")
        self.stdout.write(f"示例 URL: {public_oss_url('business_documents/demo.pdf')}")

        if options["write_probe"]:
            key = build_oss_key("_oss_probe.txt")
            try:
                bucket.put_object(key, b"yzc-erp oss probe\n")
                exists = bucket.object_exists(key)
                bucket.delete_object(key)
            except Exception as exc:
                raise CommandError(f"读写探测失败: {exc}") from exc
            if not exists:
                raise CommandError("写入后 object_exists=False")
            self.stdout.write(self.style.SUCCESS(f"读写探测通过: {key}"))

        if settings.USE_OSS_STORAGE:
            self.stdout.write(self.style.WARNING("USE_OSS_STORAGE=1：新上传将写入 OSS。"))
        else:
            self.stdout.write(
                self.style.WARNING(
                    "USE_OSS_STORAGE 未开启，业务上传仍写本地 media；确认迁移后再设 USE_OSS_STORAGE=1。"
                )
            )
