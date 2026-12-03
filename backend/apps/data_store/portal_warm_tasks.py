"""定时预热门户热路径，避免长时间闲置后首屏/翻页冷查库。"""

from __future__ import annotations

import hashlib
import logging

from celery import shared_task
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)


def _stats_cache_key(*, include_notice: bool, include_tags: bool) -> str:
    raw = "|".join(
        [
            "*",
            "all",
            "last_30_days",
            "",
            "",
            "1" if include_notice else "0",
            "1" if include_tags else "0",
            "0",
            "",
            "",
            "",
        ]
    )
    return "portal_stats_v2:" + hashlib.md5(raw.encode("utf-8")).hexdigest()


@shared_task(name="apps.data_store.portal_warm_tasks.warm_portal_hot_paths")
def warm_portal_hot_paths() -> dict:
    from apps.data_store.notice_tagging import period_bounds, safe_stats
    from apps.data_store.notice_views import _cached_raw_total, query_crawled_notices
    from apps.data_store.notices import PORTAL_DEAL_NOTICE_KINDS, clamp_portal_publish_date_from
    from apps.data_store.portal import (
        PORTAL_NOTICE_KINDS,
        PORTAL_NOTICES_DEFAULT_CACHE_SECONDS,
        PORTAL_STATS_CACHE_SECONDS,
        _empty_notice_stats,
        _portal_swr_pack,
        build_notice_stats,
        site_options,
    )

    started = timezone.now()
    result: dict = {"ok": True, "steps": {}}

    try:
        result["steps"]["raw_total"] = _cached_raw_total()
    except Exception as exc:
        logger.exception("warm raw_total failed")
        result["ok"] = False
        result["steps"]["raw_total"] = str(exc)

    try:
        body = query_crawled_notices(page=1, page_size=20)
        body["sites"] = site_options(None)
        body["noticeKinds"] = PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"]
        cache.set(
            "portal_notices_default_v2:all",
            _portal_swr_pack(body),
            PORTAL_NOTICES_DEFAULT_CACHE_SECONDS,
        )
        result["steps"]["notices_default"] = body.get("total")
    except Exception as exc:
        logger.exception("warm notices failed")
        result["ok"] = False
        result["steps"]["notices_default"] = str(exc)

    # 门户商机大厅：写入与 portal_notices 相同的 SWR 键（含末页），闲置后再点仍秒开
    try:
        from apps.data_store.portal import (
            PORTAL_HALL_KINDS,
            PORTAL_NOTICES_DEFAULT_CACHE_SECONDS,
            portal_hall_swr_cache_key,
            _portal_swr_pack,
        )

        publish_from, _ = clamp_portal_publish_date_from("", has_analytics=False)
        progress = "ongoing,upcoming,ended"
        page_size = 24
        hall_totals = []
        first = query_crawled_notices(
            page=1,
            page_size=page_size,
            notice_kinds=PORTAL_HALL_KINDS,
            publish_date_from=publish_from,
            progress=progress,
        )
        total = int(first.get("total") or 0)
        last_page = max(1, (total + page_size - 1) // page_size) if total else 1
        pages = sorted({1, 2, 3, last_page})

        def _pack_portal_hall(payload: dict) -> dict:
            body = dict(payload)
            body["sites"] = site_options(None)
            body["noticeKinds"] = [
                kind
                for kind in (PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"])
                if kind not in set(PORTAL_DEAL_NOTICE_KINDS)
            ]
            body["publishDateFrom"] = publish_from
            body["publishDateTo"] = ""
            body["hasAnalyticsService"] = False
            body["maxLookbackMonths"] = 6
            body["defaultLookbackMonths"] = 1
            body["lookbackClamped"] = False
            body["dealNoticeBlocked"] = False
            body["dealNoticeRestricted"] = True
            body["regions"] = [
                "济南", "青岛", "淄博", "枣庄", "东营", "烟台", "潍坊", "济宁",
                "泰安", "威海", "日照", "临沂", "德州", "聊城", "滨州", "菏泽",
            ]
            return body

        for page in pages:
            payload = (
                first
                if page == 1
                else query_crawled_notices(
                    page=page,
                    page_size=page_size,
                    notice_kinds=PORTAL_HALL_KINDS,
                    publish_date_from=publish_from,
                    progress=progress,
                )
            )
            body = _pack_portal_hall(payload)
            cache_key = portal_hall_swr_cache_key(
                scope_part="all",
                has_analytics=False,
                page=page,
                page_size=page_size,
                publish_date_from=publish_from,
                publish_date_to="",
                notice_kind="",
                notice_kinds=PORTAL_HALL_KINDS,
                exclude_notice_kinds="",
                progress=progress,
            )
            cache.set(cache_key, _portal_swr_pack(body), PORTAL_NOTICES_DEFAULT_CACHE_SECONDS)
            # 有数据分析权益的账号缓存键不同，同步预热一份（kinds 相同）
            cache_key_analytics = portal_hall_swr_cache_key(
                scope_part="all",
                has_analytics=True,
                page=page,
                page_size=page_size,
                publish_date_from=publish_from,
                publish_date_to="",
                notice_kind="",
                notice_kinds=PORTAL_HALL_KINDS,
                exclude_notice_kinds="",
                progress=progress,
            )
            body_a = dict(body)
            body_a["hasAnalyticsService"] = True
            body_a["dealNoticeRestricted"] = False
            body_a["noticeKinds"] = PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"]
            cache.set(cache_key_analytics, _portal_swr_pack(body_a), PORTAL_NOTICES_DEFAULT_CACHE_SECONDS)
            hall_totals.append({"page": page, "total": body.get("total"), "items": len(body.get("items") or [])})
        result["steps"]["notices_hall"] = hall_totals
    except Exception as exc:
        logger.exception("warm notices hall failed")
        result["ok"] = False
        result["steps"]["notices_hall"] = str(exc)

    # 官网壹采寻源商机大厅：近 3 月 + 同 kinds；写入 SWR 页缓存，避免闲置后翻页 20s+
    try:
        from apps.data_store.notices import clamp_public_publish_date_from
        from apps.data_store.portal import (
            PUBLIC_CRAWLED_HARD_SECONDS,
            PUBLIC_OPPORTUNITY_NOTICE_KINDS,
            _public_crawled_notice_item,
            _portal_swr_pack,
        )

        public_from = clamp_public_publish_date_from("")
        public_pages = []
        first_public = query_crawled_notices(
            page=1,
            page_size=20,
            notice_kinds=PUBLIC_OPPORTUNITY_NOTICE_KINDS,
            publish_date_from=public_from,
            progress="ongoing,upcoming,ended",
        )
        public_total = int(first_public.get("total") or 0)
        public_last = max(1, (public_total + 19) // 20) if public_total else 1
        for page in sorted({1, 2, 3, 4, 5, 6, public_last}):
            payload = (
                first_public
                if page == 1
                else query_crawled_notices(
                    page=page,
                    page_size=20,
                    notice_kinds=PUBLIC_OPPORTUNITY_NOTICE_KINDS,
                    publish_date_from=public_from,
                    progress="ongoing,upcoming,ended",
                )
            )
            body = {
                "items": [_public_crawled_notice_item(item) for item in payload.get("items") or []],
                "total": payload.get("total") or 0,
                "page": payload.get("page") or page,
                "page_size": payload.get("page_size") or 20,
                "publishDateFrom": public_from,
                "sites": site_options(None),
                "noticeKinds": PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"],
            }
            cache_raw = "|".join(
                [
                    str(page),
                    "20",
                    public_from,
                    "",
                    "",
                    PUBLIC_OPPORTUNITY_NOTICE_KINDS,
                    "ongoing,upcoming,ended",
                ]
            )
            cache_key = "public_crawled_notices_swr_v1:" + hashlib.md5(cache_raw.encode("utf-8")).hexdigest()
            cache.set(cache_key, _portal_swr_pack(body), PUBLIC_CRAWLED_HARD_SECONDS)
            public_pages.append({"page": page, "total": body["total"], "items": len(body["items"])})
        result["steps"]["public_opportunity"] = public_pages
    except Exception as exc:
        logger.exception("warm public opportunity failed")
        result["ok"] = False
        result["steps"]["public_opportunity"] = str(exc)

    try:
        bound_start, bound_end = period_bounds("last_30_days")
        range_start = bound_start.date()
        range_end = bound_end.date()
        notice_stats = build_notice_stats(site_ids=None, start=range_start, end=range_end)
        notice_stats.pop("_siteMaps", None)
        notice_stats["sites"] = site_options(None)
        cache.set(
            _stats_cache_key(include_notice=True, include_tags=False),
            _portal_swr_pack({"period": "last_30_days", **notice_stats, "tagStats": {}}),
            PORTAL_STATS_CACHE_SECONDS,
        )

        empty = _empty_notice_stats(None, start=range_start, end=range_end)
        empty["sites"] = site_options(None)
        tag_stats = safe_stats(period="last_30_days", site_ids=None)
        cache.set(
            _stats_cache_key(include_notice=False, include_tags=True),
            _portal_swr_pack({"period": "last_30_days", **empty, "tagStats": tag_stats}),
            PORTAL_STATS_CACHE_SECONDS,
        )
        result["steps"]["stats_notice"] = notice_stats.get("publicNoticeTotal")
        result["steps"]["stats_tags"] = tag_stats.get("noticeCount")
    except Exception as exc:
        logger.exception("warm stats failed")
        result["ok"] = False
        result["steps"]["stats"] = str(exc)

    result["elapsedMs"] = int((timezone.now() - started).total_seconds() * 1000)
    return result
