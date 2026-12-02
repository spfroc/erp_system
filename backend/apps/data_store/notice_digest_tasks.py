"""公告订阅 / 关注项目推送 Celery 任务。"""

from __future__ import annotations

from celery import shared_task
from django.utils import timezone
from zoneinfo import ZoneInfo

from .notice_digest import run_notice_digest, run_watch_notice_digest

SHANGHAI = ZoneInfo("Asia/Shanghai")


@shared_task(name="apps.data_store.notice_digest_tasks.run_daily_notice_digest")
def run_daily_notice_digest() -> dict:
    """每分钟调度：订阅条件推送 + 关注项目新公告推送。"""
    now = timezone.localtime(timezone.now(), SHANGHAI)
    slot = now.strftime("%H:%M")
    day = now.date()
    subscription = run_notice_digest(digest_date=day, push_slot=slot, dry_run=False)
    watch = run_watch_notice_digest(digest_date=day, push_slot=slot, dry_run=False)
    return {"subscription": subscription, "watch": watch}
