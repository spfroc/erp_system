"""定时预热门户/官网公告列表热路径，对齐管理后台闲置后仍可快开的体验。"""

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


def _hall_pages(total: int, page_size: int, *, early_pages: int = 3) -> list[int]:
    """少而稳的预热页，避免整页 SWR 撑爆 Redis LRU、挤掉 COUNT 键。

    闲置后的速度主要靠 COUNT SWR + 直查（与管理后台/Portal 深页同策略）；
    页缓存只覆盖首页、若干前段锚点、中段与末页。
    """
    last_page = max(1, (total + page_size - 1) // page_size) if total else 1
    mid = max(1, last_page // 2)
    early_cap = min(last_page, max(1, early_pages))
    # 前段用锚点而不是 1..N 全写，显著减少大 value 键数量
    early_anchors = {1, 2, 3}
    for page in (5, 10, 15, 20, 25, early_cap):
        if 1 <= page <= early_cap:
            early_anchors.add(page)
    mid_window = {max(1, min(last_page, mid + delta)) for delta in range(-2, 3)}
    tail = {max(1, last_page - offset) for offset in range(0, 3)}
    return sorted(early_anchors | mid_window | tail)


@shared_task(name="apps.data_store.portal_warm_tasks.warm_portal_hot_paths")
def warm_portal_hot_paths() -> dict:
    from apps.data_store.notice_tagging import period_bounds, safe_stats
    from apps.data_store.notice_views import _cached_raw_total, query_crawled_notices
    from apps.data_store.notices import (
        PORTAL_DEAL_NOTICE_KINDS,
        clamp_portal_publish_date_from,
        clamp_public_publish_date_from,
        portal_notice_range_ok,
    )
    from apps.data_store.portal import (
        PORTAL_HALL_KINDS,
        PORTAL_NOTICE_KINDS,
        PORTAL_NOTICES_DEFAULT_CACHE_SECONDS,
        PORTAL_STATS_CACHE_SECONDS,
        PUBLIC_CRAWLED_HARD_SECONDS,
        PUBLIC_HOME_QUAD_SPECS,
        PUBLIC_INTENT_NOTICE_KINDS,
        PUBLIC_OPPORTUNITY_NOTICE_KINDS,
        PUBLIC_RESULT_NOTICE_KINDS,
        _empty_notice_stats,
        _portal_swr_pack,
        _public_crawled_notice_item,
        build_notice_stats,
        portal_hall_swr_cache_key,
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

    # 门户三端大厅页签（商机/公告/意向），与真实请求一致：默认带 publishDateTo=今天
    try:
        publish_from, _ = clamp_portal_publish_date_from("", has_analytics=False)
        publish_from, publish_to = portal_notice_range_ok(
            publish_from,
            timezone.localdate().isoformat(),
        )
        page_size = 24
        portal_tabs = [
            {"name": "opportunity", "kinds": PORTAL_HALL_KINDS, "progress": "ongoing,upcoming,ended"},
            {"name": "result", "kinds": PUBLIC_RESULT_NOTICE_KINDS, "progress": ""},
            {"name": "intent", "kinds": PUBLIC_INTENT_NOTICE_KINDS, "progress": ""},
        ]
        hall_report = []

        def _pack_portal_hall(payload: dict, *, has_analytics: bool) -> dict:
            body = dict(payload)
            body["sites"] = site_options(None)
            if has_analytics:
                body["noticeKinds"] = PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"]
            else:
                body["noticeKinds"] = [
                    kind
                    for kind in (PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"])
                    if kind not in set(PORTAL_DEAL_NOTICE_KINDS)
                ]
            body["publishDateFrom"] = publish_from
            body["publishDateTo"] = publish_to
            body["hasAnalyticsService"] = has_analytics
            body["maxLookbackMonths"] = 6
            body["defaultLookbackMonths"] = 1
            body["lookbackClamped"] = False
            body["dealNoticeBlocked"] = False
            body["dealNoticeRestricted"] = not has_analytics
            body["regions"] = [
                "济南", "青岛", "淄博", "枣庄", "东营", "烟台", "潍坊", "济宁",
                "泰安", "威海", "日照", "临沂", "德州", "聊城", "滨州", "菏泽",
            ]
            return body

        for tab in portal_tabs:
            first = query_crawled_notices(
                page=1,
                page_size=page_size,
                notice_kinds=tab["kinds"],
                publish_date_from=publish_from,
                publish_date_to=publish_to,
                progress=tab["progress"],
            )
            total = int(first.get("total") or 0)
            for page in _hall_pages(total, page_size, early_pages=12):
                payload = (
                    first
                    if page == 1
                    else query_crawled_notices(
                        page=page,
                        page_size=page_size,
                        notice_kinds=tab["kinds"],
                        publish_date_from=publish_from,
                        publish_date_to=publish_to,
                        progress=tab["progress"],
                    )
                )
                for has_analytics in (False, True):
                    body = _pack_portal_hall(payload, has_analytics=has_analytics)
                    cache_key = portal_hall_swr_cache_key(
                        scope_part="all",
                        has_analytics=has_analytics,
                        page=page,
                        page_size=page_size,
                        publish_date_from=publish_from,
                        publish_date_to=publish_to,
                        notice_kind="",
                        notice_kinds=tab["kinds"],
                        exclude_notice_kinds="",
                        progress=tab["progress"],
                    )
                    cache.set(cache_key, _portal_swr_pack(body), PORTAL_NOTICES_DEFAULT_CACHE_SECONDS)
                hall_report.append({"tab": tab["name"], "page": page, "total": total})

        # 采购平台 chip：各站点商机大厅首页（点「山东省框架协议」等不再冷 COUNT）
        site_chip_report = []
        opp_tab = next(tab for tab in portal_tabs if tab["name"] == "opportunity")
        for site in site_options(None):
            sid = str(site.get("id") or "").strip()
            if not sid:
                continue
            payload = query_crawled_notices(
                page=1,
                page_size=page_size,
                site_id=sid,
                notice_kinds=opp_tab["kinds"],
                publish_date_from=publish_from,
                publish_date_to=publish_to,
                progress=opp_tab["progress"],
            )
            for has_analytics in (False, True):
                body = _pack_portal_hall(payload, has_analytics=has_analytics)
                cache_key = portal_hall_swr_cache_key(
                    scope_part="all",
                    has_analytics=has_analytics,
                    page=1,
                    page_size=page_size,
                    publish_date_from=publish_from,
                    publish_date_to=publish_to,
                    notice_kind="",
                    notice_kinds=opp_tab["kinds"],
                    exclude_notice_kinds="",
                    progress=opp_tab["progress"],
                    site_id=sid,
                )
                cache.set(cache_key, _portal_swr_pack(body), PORTAL_NOTICES_DEFAULT_CACHE_SECONDS)
            site_chip_report.append({"site": sid, "total": payload.get("total")})
        # 采购预算 chip：商机大厅首页（点「5-10万」等不再冷 COUNT）
        budget_chip_report = []
        budget_ranges = [
            ("0", "50000"),
            ("50000", "100000"),
            ("100000", "500000"),
            ("500000", ""),
        ]
        for bmin, bmax in budget_ranges:
            payload = query_crawled_notices(
                page=1,
                page_size=page_size,
                notice_kinds=opp_tab["kinds"],
                publish_date_from=publish_from,
                publish_date_to=publish_to,
                progress=opp_tab["progress"],
                budget_min=bmin,
                budget_max=bmax,
            )
            for has_analytics in (False, True):
                body = _pack_portal_hall(payload, has_analytics=has_analytics)
                cache_key = portal_hall_swr_cache_key(
                    scope_part="all",
                    has_analytics=has_analytics,
                    page=1,
                    page_size=page_size,
                    publish_date_from=publish_from,
                    publish_date_to=publish_to,
                    notice_kind="",
                    notice_kinds=opp_tab["kinds"],
                    exclude_notice_kinds="",
                    progress=opp_tab["progress"],
                    budget_min=bmin,
                    budget_max=bmax,
                )
                cache.set(cache_key, _portal_swr_pack(body), PORTAL_NOTICES_DEFAULT_CACHE_SECONDS)
            budget_chip_report.append({"budget": f"{bmin}-{bmax}", "total": payload.get("total")})
        result["steps"]["notices_hall"] = hall_report
        result["steps"]["notices_hall_sites"] = site_chip_report
        result["steps"]["notices_hall_budgets"] = budget_chip_report
    except Exception as exc:
        logger.exception("warm notices hall failed")
        result["ok"] = False
        result["steps"]["notices_hall"] = str(exc)

    # 官网壹采寻源：三页签 + 首页田字格
    try:
        public_from = clamp_public_publish_date_from("")
        public_tabs = [
            {"name": "opportunity", "kinds": PUBLIC_OPPORTUNITY_NOTICE_KINDS, "progress": "ongoing,upcoming,ended"},
            {"name": "result", "kinds": PUBLIC_RESULT_NOTICE_KINDS, "progress": ""},
            {"name": "intent", "kinds": PUBLIC_INTENT_NOTICE_KINDS, "progress": ""},
        ]
        public_pages = []
        kind_options = PORTAL_NOTICE_KINDS + ["意向公开", "结果公告", "成交结果公告"]

        def _public_body(payload: dict, *, publish_from_value: str) -> dict:
            return {
                "items": [_public_crawled_notice_item(item) for item in payload.get("items") or []],
                "total": payload.get("total") or 0,
                "page": payload.get("page") or 1,
                "page_size": payload.get("page_size") or 20,
                "publishDateFrom": publish_from_value,
                "sites": site_options(None),
                "noticeKinds": kind_options,
            }

        def _public_swr_key(
            *,
            page: int,
            page_size: int,
            publish_from_value: str,
            notice_kinds: str,
            progress: str,
            site_id: str = "",
        ) -> str:
            parts = [
                str(page),
                str(page_size),
                publish_from_value,
                "",
                "",
                notice_kinds,
                progress,
            ]
            if site_id:
                parts.append(f"site:{site_id}")
            return "public_crawled_notices_swr_v1:" + hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()

        for tab in public_tabs:
            first_public = query_crawled_notices(
                page=1,
                page_size=20,
                notice_kinds=tab["kinds"],
                publish_date_from=public_from,
                progress=tab["progress"],
            )
            public_total = int(first_public.get("total") or 0)
            # 官网寻源前段翻页更密（截图常见 page=17~23），商机大厅多预热前 25 页
            early = 25 if tab["name"] == "opportunity" else 12
            for page in _hall_pages(public_total, 20, early_pages=early):
                payload = (
                    first_public
                    if page == 1
                    else query_crawled_notices(
                        page=page,
                        page_size=20,
                        notice_kinds=tab["kinds"],
                        publish_date_from=public_from,
                        progress=tab["progress"],
                    )
                )
                body = _public_body(payload, publish_from_value=public_from)
                cache.set(
                    _public_swr_key(
                        page=page,
                        page_size=20,
                        publish_from_value=public_from,
                        notice_kinds=tab["kinds"],
                        progress=tab["progress"],
                    ),
                    _portal_swr_pack(body),
                    PUBLIC_CRAWLED_HARD_SECONDS,
                )
                public_pages.append({"tab": tab["name"], "page": page, "total": body["total"]})

        # 官网采购平台 chip：各站点商机大厅第 1 页
        public_site_pages = []
        opp_kinds = PUBLIC_OPPORTUNITY_NOTICE_KINDS
        opp_progress = "ongoing,upcoming,ended"
        for site in site_options(None):
            sid = str(site.get("id") or "").strip()
            if not sid:
                continue
            payload = query_crawled_notices(
                page=1,
                page_size=20,
                site_id=sid,
                notice_kinds=opp_kinds,
                publish_date_from=public_from,
                progress=opp_progress,
            )
            body = _public_body(payload, publish_from_value=public_from)
            cache.set(
                _public_swr_key(
                    page=1,
                    page_size=20,
                    publish_from_value=public_from,
                    notice_kinds=opp_kinds,
                    progress=opp_progress,
                    site_id=sid,
                ),
                _portal_swr_pack(body),
                PUBLIC_CRAWLED_HARD_SECONDS,
            )
            public_site_pages.append({"site": sid, "total": body["total"]})

        quad_pages = []
        for quad in PUBLIC_HOME_QUAD_SPECS:
            payload = query_crawled_notices(
                page=1,
                page_size=int(quad["page_size"]),
                site_id=str(quad["site_id"]),
                publish_date_from=public_from,
                progress=str(quad["progress"]),
            )
            body = _public_body(payload, publish_from_value=public_from)
            body["page_size"] = int(quad["page_size"])
            cache.set(
                _public_swr_key(
                    page=1,
                    page_size=int(quad["page_size"]),
                    publish_from_value=public_from,
                    notice_kinds="",
                    progress=str(quad["progress"]),
                    site_id=str(quad["site_id"]),
                ),
                _portal_swr_pack(body),
                PUBLIC_CRAWLED_HARD_SECONDS,
            )
            quad_pages.append(
                {
                    "site": quad["site_id"],
                    "total": body["total"],
                    "items": len(body["items"]),
                }
            )
        result["steps"]["public_opportunity"] = public_pages
        result["steps"]["public_site_chips"] = public_site_pages
        result["steps"]["public_home_quad"] = quad_pages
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
