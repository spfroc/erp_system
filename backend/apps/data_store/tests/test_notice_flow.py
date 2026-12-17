from unittest.mock import patch

from django.db.models import Q
from django.test import SimpleTestCase

from apps.data_store.notice_views import (
    _auction_no,
    _normalize_project_code,
    _site_type_codes_for_kinds,
)


class NoticeFlowKeyTests(SimpleTestCase):
    def test_normalize_project_code_drops_package_suffix(self):
        self.assertEqual(_normalize_project_code("SCDZ-2026-1406634，1"), "SCDZ-2026-1406634")
        self.assertEqual(_normalize_project_code("SCJJ-3704062026042103227,1"), "SCJJ-3704062026042103227")
        self.assertEqual(_normalize_project_code("SDGP371600000202601002849_A"), "SDGP371600000202601002849_A")

    def test_auction_no_uses_jd_notice_key_prefix(self):
        self.assertEqual(_auction_no("jd-qing-huicai", "JJ20261020110000001:4"), "JJ20261020110000001")
        self.assertEqual(_auction_no("sd-ggzyjyzx", "7512225214894374912"), "")
        self.assertEqual(_auction_no("jd-qing-huicai", "F20261020124510000018"), "")

    def test_sd_result_kinds_collapse_to_notice_type_codes(self):
        kinds = ["成交公告", "成交结果公告", "结果公告", "失利公告", "终止公告", "废标公告"]
        with patch("apps.data_store.notice_views.q_for_mapped_category", return_value=Q()):
            codes = _site_type_codes_for_kinds(kinds, "sd-ggzyjyzx")
        self.assertEqual(codes, ["1", "5", "10"])

    def test_mapped_auction_filter_keeps_slow_path(self):
        with patch(
            "apps.data_store.notice_views.q_for_mapped_category",
            return_value=Q(site_id="sd-ggzyjyzx", notice_type="1", auction_type="21"),
        ):
            codes = _site_type_codes_for_kinds(["成交结果公告"], "sd-ggzyjyzx")
        self.assertIsNone(codes)
