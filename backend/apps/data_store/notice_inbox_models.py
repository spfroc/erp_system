from django.db import models


class PortalNoticeInbox(models.Model):
    """门户订阅命中公告消息（按账号收件箱展示）。"""

    customer_account_id = models.CharField(max_length=64, db_index=True)
    notice_raw_id = models.BigIntegerField(db_index=True)
    digest_date = models.DateField(db_index=True)
    push_log_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    title = models.CharField(max_length=500, blank=True, default="")
    project_name = models.CharField(max_length=255, blank=True, default="")
    buyer_name = models.CharField(max_length=255, blank=True, default="")
    region_name = models.CharField(max_length=128, blank=True, default="")
    site_id = models.CharField(max_length=64, blank=True, default="")
    is_read = models.BooleanField(default=False, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "portal_notice_inbox"
        constraints = [
            models.UniqueConstraint(
                fields=["customer_account_id", "notice_raw_id", "digest_date"],
                name="uniq_pinbox_acct_notice_day",
            )
        ]
        indexes = [
            models.Index(
                fields=["customer_account_id", "-created_at"],
                name="pinbox_acct_created_idx",
            ),
            models.Index(
                fields=["customer_account_id", "is_read", "-created_at"],
                name="pinbox_acct_read_idx",
            ),
        ]


class PortalProjectWatch(models.Model):
    """门户商机关注：按「站点 + 项目键」关注，聚合同项目公告时间线。"""

    customer_account_id = models.CharField(max_length=64, db_index=True)
    site_id = models.CharField(max_length=64, blank=True, default="")
    project_key = models.CharField(max_length=128, db_index=True)
    project_code = models.CharField(max_length=128, blank=True, default="")
    project_name = models.CharField(max_length=512, blank=True, default="")
    buyer_name = models.CharField(max_length=255, blank=True, default="")
    region_name = models.CharField(max_length=128, blank=True, default="")
    seed_notice_raw_id = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "portal_project_watch"
        constraints = [
            models.UniqueConstraint(
                fields=["customer_account_id", "site_id", "project_key"],
                name="uniq_pwatch_acct_site_key",
            )
        ]
        indexes = [
            models.Index(
                fields=["customer_account_id", "-created_at"],
                name="pwatch_acct_created_idx",
            ),
        ]
