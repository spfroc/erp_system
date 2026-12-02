"""管理后台小工具异步任务。"""

from django.db import models


class AdminToolJob(models.Model):
    TOOL_CUSTOMER_DUPLICATE_SCREEN = "customer_duplicate_screen"

    STATUS_PENDING = "pending"
    STATUS_RUNNING = "running"
    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"

    tool_key = models.CharField(max_length=64, db_index=True)
    status = models.CharField(max_length=16, default=STATUS_PENDING, db_index=True)
    title = models.CharField(max_length=120, blank=True, default="")
    platform = models.CharField(max_length=64, blank=True, default="", db_index=True)
    created_by = models.CharField(max_length=100, blank=True, default="")
    created_by_user_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    input_name = models.CharField(max_length=255, blank=True, default="")
    input_file = models.FileField(upload_to="admin_tools/input/%Y/%m/", blank=True)
    result_name = models.CharField(max_length=255, blank=True, default="")
    result_file = models.FileField(upload_to="admin_tools/result/%Y/%m/", blank=True)
    stats_json = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, default="")
    celery_task_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "admin_tool_job"
        ordering = ["-id"]
