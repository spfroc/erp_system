from __future__ import annotations

from urllib.parse import quote

from django.http import FileResponse, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .admin_tool_customer_duplicate import (
    CUSTOMER_DUPLICATE_ASYNC_THRESHOLD,
    build_template_bytes,
    parse_customer_duplicate_workbook,
)
from .admin_tool_models import AdminToolJob
from .admin_tool_tasks import _run_customer_duplicate_screen, run_customer_duplicate_screen_job
from .views import _has_permission, _require_permission


def _serialize_job(job: AdminToolJob) -> dict:
    stats = job.stats_json if isinstance(job.stats_json, dict) else {}
    matched = int(stats.get("matchedRows") or 0)
    return {
        "id": job.id,
        "toolKey": job.tool_key,
        "status": job.status,
        "title": job.title or "",
        "platform": job.platform or "",
        "createdBy": job.created_by,
        "inputName": job.input_name,
        "resultName": job.result_name,
        "stats": stats,
        "errorMessage": job.error_message,
        "async": bool(job.celery_task_id) or job.status in {AdminToolJob.STATUS_PENDING, AdminToolJob.STATUS_RUNNING},
        "createdAt": job.created_at.isoformat() if job.created_at else "",
        "startedAt": job.started_at.isoformat() if job.started_at else "",
        "finishedAt": job.finished_at.isoformat() if job.finished_at else "",
        "downloadReady": (
            job.status == AdminToolJob.STATUS_SUCCESS and bool(job.result_file) and matched > 0
        ),
    }


@csrf_exempt
@require_http_methods(["GET"])
def admin_tool_catalog(request):
    _user, error = _require_permission(request, "adminTool.view")
    if error:
        return error
    platforms = [
        "泉E采",
        "青慧采",
        "齐鲁云采",
        "政采云",
        "公采云",
        "国铁",
        "美云销",
        "渠道",
        "直客",
        "其他",
    ]
    return JsonResponse(
        {
            "items": [
                {
                    "key": "customer_duplicate_screen",
                    "viewId": "customerDuplicateScreen",
                    "title": "客户重复性筛查",
                    "description": "按店铺ID或公司名称筛出指定平台已服务客户中的重复记录，并导出 Excel。",
                    "permission": "customerDuplicateScreen.run",
                    "platforms": platforms,
                }
            ],
            "platforms": platforms,
        }
    )


@csrf_exempt
@require_http_methods(["GET"])
def customer_duplicate_screen_template(request):
    _user, error = _require_permission(request, "customerDuplicateScreen.run")
    if error:
        return error
    payload = build_template_bytes()
    filename = "客户重复性筛查模板.xlsx"
    response = HttpResponse(
        payload,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


@csrf_exempt
@require_http_methods(["GET", "POST"])
def customer_duplicate_screen_jobs(request):
    if request.method == "GET":
        user, error = _require_permission(request, "adminTool.view")
        if error:
            return error
        qs = AdminToolJob.objects.filter(tool_key=AdminToolJob.TOOL_CUSTOMER_DUPLICATE_SCREEN)
        user_id = str((user or {}).get("id") or "")
        # 非管理员仅看自己的任务；有 user.manage 可看全部
        if not _has_permission(user, "user.manage"):
            qs = qs.filter(created_by_user_id=user_id)
        try:
            page = max(int(request.GET.get("page") or 1), 1)
        except ValueError:
            page = 1
        try:
            page_size = min(max(int(request.GET.get("page_size") or 20), 1), 50)
        except ValueError:
            page_size = 20
        total = qs.count()
        start = (page - 1) * page_size
        items = [_serialize_job(job) for job in qs.order_by("-id")[start : start + page_size]]
        return JsonResponse({"items": items, "total": total, "page": page, "pageSize": page_size})

    user, error = _require_permission(request, "customerDuplicateScreen.run")
    if error:
        return error
    title = str(request.POST.get("title") or request.POST.get("name") or "").strip()
    if not title:
        return JsonResponse({"detail": "请填写任务名称。"}, status=400)
    if len(title) > 120:
        return JsonResponse({"detail": "任务名称请控制在 120 字以内。"}, status=400)
    platform = str(request.POST.get("platform") or "").strip()
    if not platform:
        return JsonResponse({"detail": "请选择平台。"}, status=400)
    if len(platform) > 64:
        return JsonResponse({"detail": "平台名称过长。"}, status=400)
    upload = request.FILES.get("file") or request.FILES.get("upload")
    if not upload:
        return JsonResponse({"detail": "请上传 Excel 文件。"}, status=400)
    name = str(getattr(upload, "name", "") or "upload.xlsx")
    if not name.lower().endswith((".xlsx", ".xlsm")):
        return JsonResponse({"detail": "仅支持 .xlsx 文件。"}, status=400)
    if upload.size and upload.size > 40 * 1024 * 1024:
        return JsonResponse({"detail": "文件过大，请控制在 40MB 以内。"}, status=400)

    job = AdminToolJob(
        tool_key=AdminToolJob.TOOL_CUSTOMER_DUPLICATE_SCREEN,
        status=AdminToolJob.STATUS_PENDING,
        title=title[:120],
        platform=platform[:64],
        created_by=str((user or {}).get("name") or "")[:100],
        created_by_user_id=str((user or {}).get("id") or "")[:64],
        input_name=name[:255],
    )
    job.input_file.save(name, upload, save=False)
    job.save()

    # 先数行决定同步/异步
    try:
        with job.input_file.open("rb") as handle:
            rows = parse_customer_duplicate_workbook(handle)
    except Exception as exc:  # noqa: BLE001
        job.status = AdminToolJob.STATUS_FAILED
        job.error_message = f"无法解析 Excel：{exc}"[:2000]
        job.finished_at = timezone.now()
        job.save(update_fields=["status", "error_message", "finished_at"])
        return JsonResponse(_serialize_job(job), status=400)

    force_async = str(request.POST.get("async") or "").lower() in {"1", "true", "yes"}
    if force_async or len(rows) >= CUSTOMER_DUPLICATE_ASYNC_THRESHOLD:
        async_result = run_customer_duplicate_screen_job.delay(job.id)
        job.celery_task_id = str(async_result.id or "")
        job.save(update_fields=["celery_task_id"])
        payload = _serialize_job(job)
        payload["mode"] = "async"
        return JsonResponse(payload, status=202)

    # 同步执行（小文件即时返回）
    _run_customer_duplicate_screen(job)
    job.refresh_from_db()
    payload = _serialize_job(job)
    payload["mode"] = "sync"
    status = 200 if job.status == AdminToolJob.STATUS_SUCCESS else 400
    return JsonResponse(payload, status=status)


@csrf_exempt
@require_http_methods(["GET", "DELETE"])
def customer_duplicate_screen_job_detail(request, job_id: int):
    if request.method == "DELETE":
        user, error = _require_permission(request, "customerDuplicateScreen.run")
        if error:
            return error
        job = AdminToolJob.objects.filter(
            id=job_id, tool_key=AdminToolJob.TOOL_CUSTOMER_DUPLICATE_SCREEN
        ).first()
        if not job:
            return JsonResponse({"detail": "任务不存在"}, status=404)
        if not _has_permission(user, "user.manage") and job.created_by_user_id != str(
            (user or {}).get("id") or ""
        ):
            return JsonResponse({"detail": "无权删除该任务"}, status=403)
        if job.input_file:
            job.input_file.delete(save=False)
        if job.result_file:
            job.result_file.delete(save=False)
        job.delete()
        return JsonResponse({"ok": True})

    user, error = _require_permission(request, "adminTool.view")
    if error:
        return error
    job = AdminToolJob.objects.filter(
        id=job_id, tool_key=AdminToolJob.TOOL_CUSTOMER_DUPLICATE_SCREEN
    ).first()
    if not job:
        return JsonResponse({"detail": "任务不存在"}, status=404)
    if not _has_permission(user, "user.manage") and job.created_by_user_id != str(
        (user or {}).get("id") or ""
    ):
        return JsonResponse({"detail": "无权查看该任务"}, status=403)
    return JsonResponse(_serialize_job(job))


@csrf_exempt
@require_http_methods(["GET"])
def customer_duplicate_screen_job_download(request, job_id: int):
    user, error = _require_permission(request, "customerDuplicateScreen.run")
    if error:
        return error
    job = AdminToolJob.objects.filter(
        id=job_id, tool_key=AdminToolJob.TOOL_CUSTOMER_DUPLICATE_SCREEN
    ).first()
    if not job:
        return JsonResponse({"detail": "任务不存在"}, status=404)
    if not _has_permission(user, "user.manage") and job.created_by_user_id != str(
        (user or {}).get("id") or ""
    ):
        return JsonResponse({"detail": "无权下载该结果"}, status=403)
    stats = job.stats_json if isinstance(job.stats_json, dict) else {}
    matched = int(stats.get("matchedRows") or 0)
    if job.status != AdminToolJob.STATUS_SUCCESS or not job.result_file or matched <= 0:
        return JsonResponse({"detail": "无可下载结果（无命中或尚未生成）"}, status=400)
    handle = job.result_file.open("rb")
    filename = job.result_name or f"客户重复性筛查结果_{job.id}.xlsx"
    response = FileResponse(
        handle,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response
