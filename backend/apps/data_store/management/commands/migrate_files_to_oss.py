"""将本地 MEDIA 中的 ManagedFile 迁移到阿里云 OSS，成功后可选删除本地文件。

用法（在已配置 OSS 的环境）:
  python manage.py migrate_files_to_oss --document-type invoice --dry-run
  python manage.py migrate_files_to_oss --document-type invoice --delete-local
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.data_store.models import ManagedFile
from apps.data_store.oss_storage import build_oss_key, get_oss_bucket, require_oss_config


class Command(BaseCommand):
    help = "将 ManagedFile 本地文件上传到 OSS；校验通过后可删除本地副本"

    def add_arguments(self, parser):
        parser.add_argument(
            "--document-type",
            default="invoice",
            help="managed_files.document_type，默认 invoice；传 all 处理全部类型",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="只统计，不上传、不删除",
        )
        parser.add_argument(
            "--delete-local",
            action="store_true",
            help="OSS 校验成功后删除本地文件",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="最多处理 N 条（0=不限制）",
        )
        parser.add_argument(
            "--skip-existing",
            action="store_true",
            default=True,
            help="OSS 已存在则跳过上传（默认开启）",
        )
        parser.add_argument(
            "--no-skip-existing",
            action="store_false",
            dest="skip_existing",
            help="OSS 已存在仍重新上传覆盖",
        )

    def handle(self, *args, **options):
        try:
            cfg = require_oss_config()
        except Exception as exc:
            raise CommandError(str(exc)) from exc

        doc_type = (options["document_type"] or "").strip()
        dry_run = bool(options["dry_run"])
        delete_local = bool(options["delete_local"])
        limit = int(options["limit"] or 0)
        skip_existing = bool(options["skip_existing"])

        media_root = Path(settings.MEDIA_ROOT)
        qs = ManagedFile.objects.all().order_by("id")
        if doc_type and doc_type.lower() != "all":
            qs = qs.filter(document_type=doc_type)
        if limit > 0:
            qs = qs[:limit]

        self.stdout.write(
            self.style.NOTICE(
                f"bucket={cfg['bucket']} prefix={cfg['prefix'] or '(空)'} "
                f"MEDIA_ROOT={media_root} type={doc_type or 'all'} "
                f"dry_run={dry_run} delete_local={delete_local}"
            )
        )

        bucket = get_oss_bucket()
        stats = {
            "total": 0,
            "no_name": 0,
            "missing_local": 0,
            "already_oss": 0,
            "uploaded": 0,
            "deleted_local": 0,
            "failed": 0,
        }
        missing_samples: list[str] = []
        failed_samples: list[str] = []

        for record in qs.iterator():
            stats["total"] += 1
            name = (record.file.name if record.file else "") or ""
            if not name:
                stats["no_name"] += 1
                continue

            local_path = media_root / name
            key = build_oss_key(name)
            exists_oss = False
            try:
                exists_oss = bool(bucket.object_exists(key))
            except Exception as exc:
                stats["failed"] += 1
                if len(failed_samples) < 10:
                    failed_samples.append(f"{record.id} exists_check: {exc}")
                continue

            if exists_oss:
                stats["already_oss"] += 1
                if delete_local and local_path.is_file() and not dry_run:
                    local_path.unlink(missing_ok=True)
                    stats["deleted_local"] += 1
                elif delete_local and local_path.is_file() and dry_run:
                    self.stdout.write(f"[dry-run] would delete local {local_path}")
                continue

            if not local_path.is_file():
                stats["missing_local"] += 1
                if len(missing_samples) < 10:
                    missing_samples.append(f"{record.id} -> {name}")
                continue

            if dry_run:
                self.stdout.write(f"[dry-run] would upload {local_path} -> {key}")
                stats["uploaded"] += 1
                if delete_local:
                    self.stdout.write(f"[dry-run] would delete local {local_path}")
                continue

            try:
                headers = {}
                content_type = (record.content_type or "").strip() or mimetypes.guess_type(name)[0]
                if content_type:
                    headers["Content-Type"] = content_type
                with local_path.open("rb") as fh:
                    bucket.put_object(key, fh, headers=headers or None)
                if not bucket.object_exists(key):
                    raise RuntimeError("upload succeeded but object_exists=False")
                remote_size = int(bucket.get_object_meta(key).headers.get("Content-Length") or 0)
                local_size = local_path.stat().st_size
                if remote_size and local_size and remote_size != local_size:
                    raise RuntimeError(f"size mismatch local={local_size} oss={remote_size}")
                stats["uploaded"] += 1
                self.stdout.write(self.style.SUCCESS(f"uploaded {record.id} -> {key}"))
                if delete_local:
                    local_path.unlink(missing_ok=True)
                    stats["deleted_local"] += 1
            except Exception as exc:
                stats["failed"] += 1
                if len(failed_samples) < 10:
                    failed_samples.append(f"{record.id}: {exc}")
                self.stderr.write(self.style.ERROR(f"failed {record.id}: {exc}"))

        self.stdout.write(self.style.NOTICE(f"stats={stats}"))
        if missing_samples:
            self.stdout.write("missing_local samples:")
            for line in missing_samples:
                self.stdout.write(f"  {line}")
        if failed_samples:
            self.stdout.write("failed samples:")
            for line in failed_samples:
                self.stdout.write(f"  {line}")

        if stats["failed"]:
            raise CommandError(f"迁移完成但有 {stats['failed']} 条失败")
