from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from django.utils import timezone

from apps.data_store.notice_digest import _watch_template_data, match_notices_for_watches


SHANGHAI = ZoneInfo("Asia/Shanghai")


class WatchNoticeDigestTests(SimpleTestCase):
    def test_watch_template_copy(self):
        data = _watch_template_data(
            hits=[{"id": 1, "projectName": "济南办公采购", "title": "公告A"}],
            now=datetime(2026, 12, 1, 11, 0, 0, tzinfo=SHANGHAI),
        )
        self.assertIn("关注", data["thing1"]["value"])
        self.assertEqual(data["thing3"]["value"], "点击查看新消息")
        self.assertEqual(data["character_string5"]["value"], "1")

        multi = _watch_template_data(hits=[{"id": 1}, {"id": 2}, {"id": 3}])
        self.assertEqual(multi["thing1"]["value"], "关注项目有3条新公告")
        self.assertEqual(multi["character_string5"]["value"], "3")

    def test_match_notices_for_watches(self):
        now = timezone.now()
        watch = SimpleNamespace(
            site_id="sd-ggzyjyzx",
            project_key="code:SDGP123456",
            seed_notice_raw_id=10,
            created_at=now - timedelta(hours=1),
        )
        notices = [
            {
                "id": 10,
                "siteId": "sd-ggzyjyzx",
                "projectCode": "SDGP123456",
                "noticeKey": "",
                "title": "种子公告",
                "publishTime": now,
            },
            {
                "id": 11,
                "siteId": "sd-ggzyjyzx",
                "projectCode": "SDGP123456",
                "noticeKey": "",
                "title": "新结果公告",
                "publishTime": now,
            },
            {
                "id": 12,
                "siteId": "sd-ggzyjyzx",
                "projectCode": "SDGP999",
                "noticeKey": "",
                "title": "其他项目",
                "publishTime": now,
            },
            {
                "id": 13,
                "siteId": "sd-ggzyjyzx",
                "projectCode": "SDGP123456",
                "noticeKey": "",
                "title": "关注前的旧公告",
                "publishTime": now - timedelta(days=2),
            },
        ]

        with self.settings():
            from unittest.mock import patch

            with patch(
                "apps.data_store.notice_digest.PortalProjectWatch.objects.filter",
                return_value=[watch],
            ):
                hits = match_notices_for_watches(account_id="acc-1", notices=notices)

        self.assertEqual([item["id"] for item in hits], [11])
