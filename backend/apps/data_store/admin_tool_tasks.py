from __future__ import annotations

import logging
from datetime import datetime

from celery import shared_task
from django.core.files.base import ContentFile
from django.utils import timezone

from .admin_tool_customer_duplicate import (
    build_result_bytes,
    friendly_workbook_error,
    match_served_rows,
    parse_customer_duplicate_workbook,
    read_field_file_bytes,
)
from .admin_tool_models import AdminToolJob

logger = logging.getLogger(__name__)


def _run_customer_duplicate_screen(job: AdminToolJob) -> None:
    job.status = AdminToolJob.STATUS_RUNNING
    job.started_at = timezone.now()
    job.error_message = ""
    job.save(update_fields=["status", "started_at", "error_message"])
    try:
        rows = parse_customer_duplicate_workbook(read_field_file_bytes(job.input_file))
        if not rows:
            raise ValueError(
                "未读到有效数据行。请确认已按模板填写「店铺ID」或「公司名称」，且表头可识别。"
            )
        matched, stats = match_served_rows(rows, platform=job.platform or "")
        if job.result_file:
            job.result_file.delete(save=False)
            job.result_file = None
        job.result_name = ""
        # 无命中只保留任务记录，不生成导出 Excel
        if matched:
            payload = build_result_bytes(matched)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            result_name = f"客户重复性筛查结果_{stamp}.xlsx"
            job.result_file.save(result_name, ContentFile(payload), save=False)
            job.result_name = result_name
        job.stats_json = stats
        job.status = AdminToolJob.STATUS_SUCCESS
        job.finished_at = timezone.now()
        job.save(
            update_fields=[
                "result_file",
                "result_name",
                "stats_json",
                "status",
                "finished_at",
                "error_message",
            ]
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("customer duplicate screen job %s failed", job.id)
        message = str(exc).strip()
        if isinstance(exc, ValueError) and message:
            job.error_message = message[:2000]
        else:
            job.error_message = friendly_workbook_error(exc)[:2000]
        job.status = AdminToolJob.STATUS_FAILED
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "error_message", "finished_at"])


@shared_task(name="admin_tool.run_customer_duplicate_screen")
def run_customer_duplicate_screen_job(job_id: int) -> dict:
    job = AdminToolJob.objects.filter(id=job_id).first()
    if not job:
        return {"ok": False, "detail": "job not found"}
    if job.tool_key != AdminToolJob.TOOL_CUSTOMER_DUPLICATE_SCREEN:
        return {"ok": False, "detail": "unsupported tool"}
    _run_customer_duplicate_screen(job)
    return {"ok": job.status == AdminToolJob.STATUS_SUCCESS, "jobId": job.id, "status": job.status}
