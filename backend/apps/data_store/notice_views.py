from __future__ import annotations

import re
import threading
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from typing import Any

from django.core.cache import cache
from django.db import ProgrammingError, connection
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .notice_models import NoticeGoods, NoticeParsed, NoticeRaw
from .jd_notice_html import build_jd_notice_content_html, clean_jd_content_text
from .notice_site_config import (
    list_enabled_sites,
    mapped_category_options,
    q_for_mapped_category,
    resolve_mapped_category,
    site_label as mapped_site_label,
)
from .notice_tag_models import NoticeResultTag
from .views import _require_permission

# 列表查询只取展示所需列，避免拖出 MEDIUMTEXT / 大 JSON
_LIST_RAW_ONLY = (
    "id",
    "site_id",
    "notice_key",
    "auction_type",
    "notice_type",
    "title",
    "region_name",
    "district_name",
    "region_guid",
    "publish_time",
    "source_url",
    "crawl_status",
    "parse_status",
    "crawled_at",
)
_LIST_PARSED_ONLY = (
    "notice_raw_id",
    "site_id",
    "project_code",
    "project_name",
    "notice_title",
    "buyer_name",
    "buyer_contact_name",
    "buyer_phone",
    "buyer_address",
    "buyer_contact",
    "region_name",
    "district_name",
    "region_guid",
    "budget_amount",
    "deal_amount",
    "deal_supplier",
    "notice_kind",
    "procurement_mode",
    "publish_time",
    "start_time",
    "end_time",
)
_OPTIONS_TTL_SEC = 300.0
# 全表 COUNT(*) 冷启动可达 1s+；Redis 跨 worker 共享，拉长 TTL 抗闲置
_RAW_COUNT_TTL_SEC = 1800.0
# 筛选 COUNT：软过期可先返回旧值。硬 TTL 拉长，降低 Redis LRU 挤掉后官网再冷 COUNT 到十余秒的概率
_FILTERED_COUNT_HARD_SEC = 86400.0
_FILTERED_COUNT_SOFT_SEC = 1800.0
_FILTERED_COUNT_TTL_SEC = _FILTERED_COUNT_HARD_SEC  # 进程内缓存与硬 TTL 对齐
_RAW_COUNT_REDIS_KEY = "notice_raw_total_v1"
_FILTERED_COUNT_REDIS_PREFIX = "notice_filtered_total_v1:"
_options_cache: dict[str, tuple[float, Any]] = {}
_raw_count_cache: tuple[float, int] | None = None
_filtered_count_cache: dict[str, tuple[float, int]] = {}
_site_counts_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _cached_options(key: str, builder):
    now = time.monotonic()
    hit = _options_cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = builder()
    _options_cache[key] = (now + _OPTIONS_TTL_SEC, value)
    return value


def _cached_raw_total() -> int:
    """无筛选列表的总数缓存：进程内 + Redis，避免反复 COUNT(*) 全表。"""
    global _raw_count_cache
    now = time.monotonic()
    if _raw_count_cache and _raw_count_cache[0] > now:
        return _raw_count_cache[1]
    shared = cache.get(_RAW_COUNT_REDIS_KEY)
    if isinstance(shared, int) and shared >= 0:
        _raw_count_cache = (now + _RAW_COUNT_TTL_SEC, shared)
        return shared
    total = int(NoticeRaw.objects.count())
    cache.set(_RAW_COUNT_REDIS_KEY, total, int(_RAW_COUNT_TTL_SEC))
    _raw_count_cache = (now + _RAW_COUNT_TTL_SEC, total)
    return total


def _count_unordered(qs) -> int:
    """COUNT 前清掉 ORDER BY，避免 MySQL 对大结果集先排序再计数。"""
    return int(qs.order_by().count())


def _unpack_filtered_total(raw: Any) -> tuple[int | None, bool]:
    """返回 (total, is_stale)。兼容旧版直接存 int（视为未过软 TTL）。"""
    if isinstance(raw, int) and raw >= 0:
        return raw, False
    if isinstance(raw, dict) and "total" in raw:
        try:
            total = int(raw.get("total"))
        except (TypeError, ValueError):
            return None, False
        if total < 0:
            return None, False
        age = time.time() - float(raw.get("ts") or 0)
        return total, age > _FILTERED_COUNT_SOFT_SEC
    return None, False


def _pack_filtered_total(total: int) -> dict:
    return {"ts": time.time(), "total": int(total)}


def _cached_filtered_total(cache_key: str, counter) -> int:
    """带筛选 COUNT：进程内 + Redis SWR；软过期先返回旧值，硬未命中短等后直查。

    对齐管理后台体验：避免 Portal 中段翻页在 COUNT 单飞锁上干等十余秒。
    """
    now = time.monotonic()
    hit = _filtered_count_cache.get(cache_key)
    if hit and hit[0] > now:
        return hit[1]
    redis_key = f"{_FILTERED_COUNT_REDIS_PREFIX}{cache_key}"
    packed = cache.get(redis_key)
    # 旧版 int 升级为带时间戳结构，后续才能走软过期续命
    if isinstance(packed, int) and packed >= 0:
        cache.set(redis_key, _pack_filtered_total(packed), int(_FILTERED_COUNT_HARD_SEC))
        packed = _pack_filtered_total(packed)
    shared, stale = _unpack_filtered_total(packed)

    def _remember(total: int) -> int:
        total = int(total)
        _filtered_count_cache[cache_key] = (time.monotonic() + _FILTERED_COUNT_TTL_SEC, total)
        if len(_filtered_count_cache) > 64:
            alive_now = time.monotonic()
            alive = {k: v for k, v in _filtered_count_cache.items() if v[0] > alive_now}
            _filtered_count_cache.clear()
            _filtered_count_cache.update(alive)
        return total

    def _store(total: int) -> int:
        total = int(total)
        cache.set(redis_key, _pack_filtered_total(total), int(_FILTERED_COUNT_HARD_SEC))
        return _remember(total)

    lock_key = f"{redis_key}:lock"

    if shared is not None and not stale:
        return _remember(shared)

    if shared is not None and stale:
        if cache.add(lock_key, "1", 120):

            def _refresh() -> None:
                try:
                    _store(counter())
                except Exception:
                    pass
                finally:
                    cache.delete(lock_key)

            threading.Thread(target=_refresh, daemon=True).start()
        return _remember(shared)

    # 硬未命中：单飞；同伴重建中最多等约 1s，超时自行直查
    if cache.add(lock_key, "1", 120):
        try:
            packed = cache.get(redis_key)
            shared, _ = _unpack_filtered_total(packed)
            if shared is not None:
                return _store(shared)
            return _store(counter())
        finally:
            cache.delete(lock_key)

    for _ in range(10):
        time.sleep(0.1)
        packed = cache.get(redis_key)
        shared, _ = _unpack_filtered_total(packed)
        if shared is not None:
            return _remember(shared)
    return _store(counter())


_ORG_SUFFIX_RE = re.compile(
    r"(派出所|财政局|采购中心|管理局|委员会|办公室|医院|大学|小学|中学|中心|公司|局|院|校|部|处|办)$"
)
# 粘连「单位名+品名」：贪婪匹配到最后一个机构后缀，余下当商品词
_GLUED_BUYER_GOODS_RE = re.compile(
    r"^(?P<buyer>.+(?:派出所|财政局|采购中心|管理局|委员会|办公室|医院|大学|小学|中学|中心|公司|局|院|校|部|处|办))"
    r"(?P<goods>.+)$"
)
_SEARCH_NOISE_TOKENS = {
    "昨天",
    "昨日",
    "今天",
    "今日",
    "前天",
    "发布的",
    "发布",
    "公告",
    "采购",
    "查询",
    "查找",
    "搜索",
    "最近",
    "的",
}


def _project_code_filter_q(project_code: str) -> Q:
    """项目编号精确匹配（含「编号，1」包号变体）。禁止用含 _ 的 LIKE，避免 MySQL 通配符误伤。"""
    code = _normalize_project_code(project_code)
    if not code:
        return Q(pk__in=[])
    values = _project_code_lookup_values([code])
    # 若带 _A 等包后缀，同时允许无后缀主编号等值命中
    base = re.sub(r"[_\-][A-Za-z0-9]{1,4}$", "", code)
    if base and base.upper() != code.upper():
        values = sorted(set(values) | set(_project_code_lookup_values([base])))
    return Q(notice_key__in=values) | Q(
        Exists(
            NoticeParsed.objects.filter(
                notice_raw_id=OuterRef("pk"),
                project_code__in=values,
            )
        )
    )


# 关键词先单独查出 id 再与业务筛选相交，避免 LIKE + 相关子查询在大结果集上嵌套慢查
_KEYWORD_ID_CAP = 40000
# 长词标题已命中则不再扫 parsed 四字段 OR（全表 LIKE 冷启动可达十余秒）
_KEYWORD_TITLE_EARLY_LEN = 6


def _split_glued_buyer_goods(token: str) -> tuple[str, str] | None:
    """把无无空格的「单位名+品名」拆开，便于走 buyer 精确路径。"""
    text = (token or "").strip()
    if len(text) < 8 or re.search(r"[\s,，、]", text):
        return None
    match = _GLUED_BUYER_GOODS_RE.match(text)
    if not match:
        return None
    buyer = (match.group("buyer") or "").strip()
    goods = (match.group("goods") or "").strip()
    if len(buyer) < 4 or not (2 <= len(goods) <= 24):
        return None
    if _ORG_SUFFIX_RE.search(goods):
        return None
    return buyer, goods


def _keyword_token_ids(
    token: str,
    *,
    cap: int = _KEYWORD_ID_CAP,
    scope_q: Q | None = None,
) -> set[int]:
    """收集单个词命中的 notice_raw.id；拆开查 title / parsed，避免 DEPENDENT SUBQUERY。

    scope_q: 可选下推到 raw 的范围条件（如发布日），让 LIKE 走 publish_time 索引范围而非全表扫。
    """
    token = (token or "").strip()
    if not token or token in _SEARCH_NOISE_TOKENS:
        return set()
    ids: set[int] = set()

    def _raw_qs():
        qs = NoticeRaw.objects.all()
        if scope_q is not None:
            qs = qs.filter(scope_q)
        return qs

    def _parsed_qs():
        qs = NoticeParsed.objects.all()
        if scope_q is not None:
            qs = qs.filter(notice_raw_id__in=_raw_qs().values("id"))
        return qs

    def _consume(qs) -> bool:
        for pk in qs.iterator(chunk_size=2000):
            ids.add(int(pk))
            if len(ids) >= cap:
                return True
        return False

    # 单位名（以机构后缀结尾）优先只扫 buyer
    if len(token) >= 4 and _ORG_SUFFIX_RE.search(token):
        _consume(_parsed_qs().filter(buyer_name__icontains=token).values_list("notice_raw_id", flat=True))
        return ids

    # 1) 标题主路径；长词一旦命中即返回，避免再扫 parsed 四字段 OR
    if _consume(_raw_qs().filter(title__icontains=token).values_list("id", flat=True)):
        return ids
    if ids and len(token) >= _KEYWORD_TITLE_EARLY_LEN:
        return ids

    # 2) 粘连「单位+品名」：仅在标题未命中时拆开，避免漏掉仅标题命中的记录
    glued = _split_glued_buyer_goods(token)
    if glued:
        buyer, goods = glued
        buyer_ids: set[int] = set()
        for pk in (
            _parsed_qs()
            .filter(buyer_name__icontains=buyer)
            .values_list("notice_raw_id", flat=True)
            .iterator(chunk_size=2000)
        ):
            buyer_ids.add(int(pk))
            if len(buyer_ids) >= cap:
                break
        if buyer_ids:
            buyer_list = list(buyer_ids)
            goods_ids: set[int] = set()
            # 只在单位命中集内匹配品名，禁止对短词全表 LIKE
            for pk in (
                _raw_qs()
                .filter(pk__in=buyer_list, title__icontains=goods)
                .values_list("id", flat=True)
                .iterator(chunk_size=2000)
            ):
                goods_ids.add(int(pk))
                if len(goods_ids) >= cap:
                    return goods_ids
            if len(goods_ids) < cap:
                for pk in (
                    _parsed_qs()
                    .filter(notice_raw_id__in=buyer_list)
                    .filter(Q(project_name__icontains=goods) | Q(notice_title__icontains=goods))
                    .values_list("notice_raw_id", flat=True)
                    .iterator(chunk_size=2000)
                ):
                    goods_ids.add(int(pk))
                    if len(goods_ids) >= cap:
                        break
            if goods_ids:
                return goods_ids
            return buyer_ids

    # 3) 解析字段逐列查，命中即停（不再一次 OR 四列全表扫）
    for field in ("buyer_name", "project_name", "notice_title", "project_code"):
        if _consume(_parsed_qs().filter(**{f"{field}__icontains": token}).values_list("notice_raw_id", flat=True)):
            return ids
        if ids and len(token) >= _KEYWORD_TITLE_EARLY_LEN:
            return ids
    return ids


def _keyword_search_q(keyword: str, *, scope_q: Q | None = None) -> Q:
    """关键词搜索：先物化命中 id，再与站点/进度等条件相交；多词空格拆成 AND。"""
    text = (keyword or "").strip()
    if not text:
        return Q()

    # 粘连中文的项目编号（如「SDGP…_A项目相关」）优先精确匹配编号
    embedded_codes = extract_gov_project_codes(text)
    if embedded_codes:
        combined = Q()
        for code in embedded_codes[:3]:
            combined |= _project_code_filter_q(code)
        return combined

    tokens = [part for part in re.split(r"[\s,，、]+", text) if part and part not in _SEARCH_NOISE_TOKENS]
    if not tokens:
        return Q()
    # 单字过宽且易全表扫，直接无结果提示换词
    tokens = [t for t in tokens[:4] if len(t) >= 2 or extract_gov_project_codes(t)]
    if not tokens:
        return Q(pk__in=[])

    if len(tokens) == 1:
        token = tokens[0]
        if extract_gov_project_codes(token):
            return _project_code_filter_q(token)
        ids = _keyword_token_ids(token, scope_q=scope_q)
        return Q(pk__in=list(ids)) if ids else Q(pk__in=[])

    id_set: set[int] | None = None
    for token in tokens:
        if extract_gov_project_codes(token):
            code_qs = NoticeRaw.objects.filter(_project_code_filter_q(token))
            if scope_q is not None:
                code_qs = code_qs.filter(scope_q)
            part_ids = set(code_qs.values_list("id", flat=True)[:_KEYWORD_ID_CAP])
        else:
            part_ids = _keyword_token_ids(token, scope_q=scope_q)
        if id_set is None:
            id_set = set(part_ids)
        else:
            id_set &= part_ids
        if not id_set:
            return Q(pk__in=[])
    return Q(pk__in=list(id_set or []))


SITE_LABELS = {
    "sd-ggzyjyzx": "山东网上商城",
    "sd-gpfa-frame": "框架协议",
    "sd-ccgp": "山东政府采购网",
    "jd-quan-yicai": "京东泉易采",
    "jd-qing-huicai": "京东青慧采",
}

# 与抓取端一致：青慧采=青岛，泉E采=济南
SITE_FIXED_REGIONS = {
    "jd-qing-huicai": "青岛",
    "jd-quan-yicai": "济南",
}
SHANDONG_CITIES = (
    "济南",
    "青岛",
    "淄博",
    "枣庄",
    "东营",
    "烟台",
    "潍坊",
    "济宁",
    "泰安",
    "威海",
    "日照",
    "临沂",
    "德州",
    "聊城",
    "滨州",
    "菏泽",
)
_CITY_SUFFIX_RE = re.compile(r"(特别行政区|自治区|地区|盟|州|市)$")
_PROVINCE_PREFIX_RE = re.compile(r"^[\u4e00-\u9fff]{2,3}省")


def _normalize_region_name(site_id: str | None, region_name: str | None) -> str | None:
    fixed = SITE_FIXED_REGIONS.get((site_id or "").strip())
    if fixed:
        return fixed
    text = (region_name or "").strip()
    if not text:
        return None
    for city in SHANDONG_CITIES:
        if city in text:
            return city
    for sep in ("/", "\\", "-", "—", "·", ">", "|"):
        if sep in text:
            parts = [p.strip() for p in text.split(sep) if p.strip()]
            if parts:
                picked = next(
                    (
                        p
                        for p in parts
                        if p.endswith(("市", "州", "地区", "盟", "自治区", "特别行政区"))
                    ),
                    parts[0],
                )
                text = picked
            break
    text = _PROVINCE_PREFIX_RE.sub("", text).strip()
    text = _CITY_SUFFIX_RE.sub("", text).strip()
    return text or None


def _resolve_region(raw: NoticeRaw, parsed: NoticeParsed | None) -> str | None:
    raw_region = (parsed.region_name if parsed and parsed.region_name else None) or raw.region_name
    return _normalize_region_name(raw.site_id, raw_region)

# 与京东公告页 tab 一致：竞价公告 / 询比公告 / 成交 / 终止 / 失败 / 废标
JD_NOTICE_TYPE_LABELS = {
    "1": "竞价公告",
    "2": "成交公告",
    "3": "终止公告",
    "4": "失败公告",
    "5": "询比公告",
    "6": "废标公告",
}
JD_SITE_IDS = frozenset({"jd-quan-yicai", "jd-qing-huicai"})

# 结果类公告一般不算「进行中」
CLOSED_NOTICE_KINDS = (
    "成交公告",
    "成交结果公告",
    "成交结果",
    "终止公告",
    "终止",
    "废标公告",
    "废标",
    "失败公告",
    "结果公告",
    "验收公告",
    "合同公告",
)
CLOSED_KIND_KEYWORDS = ("成交结果", "结果公告", "终止", "废标", "失败公告", "成交公告", "验收公告", "合同公告")
# 「进行中」不包含直接采购 / 直购
DIRECT_PURCHASE_KEYWORDS = ("直接采购", "直购")

# 列表接口按分类抓取时已写入 notice_raw.notice_type，未解析也能显示
NOTICE_TYPE_LABELS = {
    "jd-quan-yicai": JD_NOTICE_TYPE_LABELS,
    "jd-qing-huicai": JD_NOTICE_TYPE_LABELS,
    "sd-ggzyjyzx": {
        "0": "采购公告",
        "1": "成交公告",
        "5": "终止公告",
        "10": "终止公告",
        "13": "公示公告",
    },
    "sd-gpfa-frame": {
        "0": "采购公告",
        "1": "成交公告",
        "10": "终止公告",
    },
    "sd-ccgp": {
        "2500": "意向公开",
        "0301": "采购公告",
        "0305": "更正公告",
        "0302": "结果公告",
        "0306": "终止公告",
        "2502": "合同公告",
        "2503": "验收公告",
        "2102": "单一来源公示",
    },
}


def _parse_dt(value: Any):
    """解析字符串 / 秒或毫秒时间戳为 aware datetime。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return timezone.make_aware(value, timezone.get_current_timezone())
        return value
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        num = float(value)
        # 13 位毫秒 / 10 位秒
        if num > 1e12:
            num = num / 1000.0
        try:
            return datetime.fromtimestamp(num, tz=timezone.get_current_timezone())
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip().replace("T", " ")
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            naive = datetime.strptime(s[:n], fmt)
            return timezone.make_aware(naive, timezone.get_current_timezone())
        except ValueError:
            continue
    return None


def _json_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _field_deferred(obj, name: str) -> bool:
    try:
        return name in obj.get_deferred_fields()
    except Exception:  # noqa: BLE001
        return False


def _safe_json_dict(obj, name: str) -> dict:
    if _field_deferred(obj, name):
        return {}
    return _json_dict(getattr(obj, name, None))


def _notice_wall_clock(now=None) -> str:
    """公告库时间为上海墙钟 naive；返回当前上海墙钟字符串。"""
    now = now or timezone.now()
    if timezone.is_aware(now):
        local = timezone.localtime(now, timezone.get_default_timezone())
    else:
        local = now
    return local.strftime("%Y-%m-%d %H:%M:%S")


def _wall_clock_as_db_dt(value: str | datetime):
    """把上海墙钟转成与 notice_* DATETIME 存储一致的比较值。

    爬虫写入的是「墙钟数字」；Django USE_TZ 读库时会把该数字误标成 UTC。
    筛选时必须用「同样数字的 UTC aware」去比，不能用上海本地 aware（否则会再偏 -8 小时，
    把已开始的项目错收进「将开始」）。
    """
    if isinstance(value, datetime):
        naive = value.replace(tzinfo=None) if timezone.is_aware(value) else value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            naive = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                naive = datetime.strptime(text[:10], "%Y-%m-%d")
            except ValueError:
                return None
    return timezone.make_aware(naive, dt_timezone.utc)


def _notice_db_clock(now=None) -> datetime:
    """当前时刻对应的库内比较时钟（墙钟数字 + UTC 标签）。"""
    return _wall_clock_as_db_dt(_notice_wall_clock(now))


def _dig(data: dict, *paths: str):
    """按 a.b.c 路径取值，跳过空值。"""
    for path in paths:
        cur: Any = data
        ok = True
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                ok = False
                break
            cur = cur[part]
        if ok and cur not in (None, "", []):
            return cur
    return None


def _from_notice_db(value):
    """notice_* 表由爬虫写入上海墙钟 naive DATETIME。

    Django USE_TZ=True 读 MySQL 时会把 naive 误标成 UTC，这里还原为 Asia/Shanghai。
    """
    if value is None:
        return None
    if timezone.is_aware(value):
        wall = timezone.make_naive(value, dt_timezone.utc)
    else:
        wall = value
    return timezone.make_aware(wall, timezone.get_default_timezone())


_TIME_TOKEN = r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)"
_TIME_RANGE_RE = re.compile(
    rf"(?:报价|竞价|报名|采购|询比)?\s*(?:时间|起止时间|时段)\s*[:：]?\s*{_TIME_TOKEN}\s*"
    rf"(?:至|到|—|–|-|~|～)\s*{_TIME_TOKEN}",
    re.I,
)
_START_TIME_TEXT_RE = re.compile(
    rf"(?:竞价|报价|报名|采购|询比)?\s*(?:开始时间|起始时间|开标时间)\s*[:：]\s*{_TIME_TOKEN}",
    re.I,
)
_PLAIN_START_TIME_RE = re.compile(rf"开始时间\s*[:：]\s*{_TIME_TOKEN}", re.I)
_END_TIME_TEXT_RE = re.compile(
    rf"(?:竞价|报价|报名|采购|询比)?\s*(?:截止时间|结束时间|终止时间|闭标时间)\s*[:：]\s*{_TIME_TOKEN}",
    re.I,
)
_PLAIN_END_TIME_RE = re.compile(rf"(?:结束时间|截止时间)\s*[:：]\s*{_TIME_TOKEN}", re.I)


def _normalize_time_token(raw: str) -> str:
    text = (raw or "").strip()
    return (
        text.replace("年", "-")
        .replace("月", "-")
        .replace("日", " ")
        .replace("/", "-")
        .replace("  ", " ")
        .strip()
    )


def _extract_time_window_from_text(*blobs: str):
    """与 crawler utils.extract_time_window 对齐，供列表展示兜底。"""
    text = "\n".join(b for b in blobs if b)
    if not text.strip():
        return None, None
    start = end = None
    m = _TIME_RANGE_RE.search(text)
    if m:
        start = _parse_dt(_normalize_time_token(m.group(1)))
        end = _parse_dt(_normalize_time_token(m.group(2)))
    if start is None:
        for pattern in (_START_TIME_TEXT_RE, _PLAIN_START_TIME_RE):
            m = pattern.search(text)
            if m:
                start = _parse_dt(_normalize_time_token(m.group(1)))
                if start:
                    break
    if end is None:
        for pattern in (_END_TIME_TEXT_RE, _PLAIN_END_TIME_RE):
            m = pattern.search(text)
            if m:
                end = _parse_dt(_normalize_time_token(m.group(1)))
                if end:
                    break
    return start, end


_FW_DIGIT_TRANS = str.maketrans("０１２３４５６７８９－—　", "0123456789-- ")
_CONTACT_PHONE_FALLBACK_RE = re.compile(
    r"(?:项目|采购人|采购单位)?(?:联系方式|联系电话|联系号码|电话|手机号?)"
    r"\s*[:：]?\s*(?:\n|\r|\s)*"
    r"((?:\+?86[-\s]*)?1[3-9](?:[\s-]?\d){9}|0\d{2,3}[-\s]?\d{7,8})",
    re.I,
)
_CONTACT_NAME_FALLBACK_RE = re.compile(
    r"(?:项目|采购人|采购单位)?联系人\s*[:：]\s*([^\n\r，,；;。、<>{}]{1,20})"
)
_SECTION_CONTACT_HEADER_RE = re.compile(
    r"^[（(]?[一二三四五六七八九十百千零\d]+[、.．)）].{0,12}联系方式\s*$"
    r"|^\s*项目联系方式\s*$"
)


def _normalize_phone_display(raw: str | None) -> str | None:
    if not raw:
        return None
    text = str(raw).translate(_FW_DIGIT_TRANS).replace(" ", "").replace("　", "")
    text = re.sub(r"^\+?86", "", text)
    m = re.search(r"(1[3-9]\d{9})", text)
    if m:
        return m.group(1)
    m = re.search(r"(0\d{2,3}-?\d{7,8})", text)
    if m:
        return m.group(1)
    return None


def _clean_fallback_contact_name(raw: str | None) -> str | None:
    if not raw:
        return None
    name = re.sub(r"(?:联系方式|联系电话|电话|手机).*$", "", str(raw)).strip(" ：:,，")
    if not name or re.fullmatch(r"[\d\-\s]+", name):
        return None
    if "、" in name or name in {"联系", "方式", "电话", "手机", "四", "三", "二", "一"}:
        return None
    if re.match(r"^[一二三四五六七八九十\d]+", name):
        return None
    return name


def _extract_contact_from_text(*blobs: str) -> tuple[str | None, str | None]:
    text = "\n".join(b for b in blobs if b).translate(_FW_DIGIT_TRANS)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    if not text.strip():
        return None, None
    # 去掉供应商联系段，减少误命中
    safe = re.sub(r".{0,30}供应商联系.{0,80}", " ", text)
    name = None
    phone = None
    m = _CONTACT_NAME_FALLBACK_RE.search(safe)
    if m:
        name = _clean_fallback_contact_name(m.group(1))
    m = _CONTACT_PHONE_FALLBACK_RE.search(safe)
    if m:
        phone = _normalize_phone_display(m.group(1))
    if not name or not phone:
        lines = [ln.strip() for ln in safe.splitlines() if ln.strip()]
        for i, line in enumerate(lines):
            if _SECTION_CONTACT_HEADER_RE.match(line):
                for nxt in lines[i + 1 : i + 5]:
                    if _SECTION_CONTACT_HEADER_RE.match(nxt):
                        break
                    if not name:
                        nm = _CONTACT_NAME_FALLBACK_RE.search(nxt)
                        if nm:
                            name = _clean_fallback_contact_name(nm.group(1)) or name
                    if not phone:
                        phone = _normalize_phone_display(nxt)
                        if not phone:
                            pm = _CONTACT_PHONE_FALLBACK_RE.search(nxt)
                            if pm:
                                phone = _normalize_phone_display(pm.group(1))
                    if name and phone:
                        break
                continue
            if not phone and re.fullmatch(
                r"(?:项目|采购人)?(?:联系方式|联系电话|电话|手机)\s*[:：]?", line
            ):
                for nxt in lines[i + 1 : i + 3]:
                    phone = _normalize_phone_display(nxt)
                    if phone:
                        break
            if phone and name:
                break
    return name, phone


def _resolve_buyer_contact(raw: NoticeRaw, parsed: NoticeParsed | None) -> tuple[str | None, str | None]:
    name = (parsed.buyer_contact_name if parsed and parsed.buyer_contact_name else None) or None
    phone = _normalize_phone_display(parsed.buyer_phone if parsed else None)
    if name and phone:
        return name, phone
    detail = _json_dict(raw.detail_json)
    list_item = _json_dict(raw.list_json)
    if not name:
        name = (
            detail.get("contactName")
            or detail.get("linkMan")
            or detail.get("linkman")
            or list_item.get("contactName")
            or list_item.get("linkMan")
        )
    if not phone:
        phone = _normalize_phone_display(
            detail.get("contactPhone")
            or detail.get("linkPhone")
            or detail.get("linkTel")
            or detail.get("mobile")
            or detail.get("tel")
            or detail.get("phone")
            or list_item.get("contactPhone")
            or list_item.get("linkPhone")
            or list_item.get("mobile")
        )
    if not name or not phone:
        # 正文与 HTML 都扫一遍（联系块有时只在其一）
        t_name, t_phone = _extract_contact_from_text(
            raw.content_text or "",
            (raw.content_html or "")[:30000],
        )
        name = name or t_name
        phone = phone or t_phone
    if (not name or not phone) and parsed and (parsed.project_code or "").strip():
        # 成交/终止等：同项目编号其它公告（优先采购公告）已有联系方式时借用来展示
        siblings = list(
            NoticeParsed.objects.filter(
                site_id=raw.site_id,
                project_code=parsed.project_code,
            )
            .exclude(notice_raw_id=raw.id)
            .exclude(buyer_phone__isnull=True)
            .exclude(buyer_phone="")
            .only("buyer_contact_name", "buyer_phone", "notice_kind", "notice_raw_id")[:20]
        )
        siblings.sort(
            key=lambda s: (0 if (s.notice_kind or "") == "采购公告" else 1, -(s.notice_raw_id or 0))
        )
        if siblings:
            sib = siblings[0]
            name = name or sib.buyer_contact_name
            phone = phone or _normalize_phone_display(sib.buyer_phone)
    if name and ("、" in str(name) or re.match(r"^[一二三四五六七八九十\d]+", str(name))):
        name = None
    return (str(name).strip() if name else None), phone


def _resolve_times(raw: NoticeRaw, parsed: NoticeParsed | None) -> tuple:
    """优先 parsed，回落到 list/detail JSON（含京东嵌套毫秒时间）。

    列表查询 deferred 了大 JSON 时，只用 parsed 时间，避免 N+1。
    """
    start = _from_notice_db(parsed.start_time) if parsed and parsed.start_time else None
    end = _from_notice_db(parsed.end_time) if parsed and parsed.end_time else None
    if start and end:
        return start, end

    detail = _safe_json_dict(raw, "detail_json")
    list_item = _safe_json_dict(raw, "list_json")
    if not detail and not list_item:
        return start, end

    nested = _json_dict(detail.get("detail"))
    base = _json_dict(nested.get("auctionNoticeBaseInfo"))
    demand = _json_dict(nested.get("auctionDemandInfo"))
    start_keys = (
        "startTime",
        "beginTime",
        "quoteStartTime",
        "bidStartTime",
        "auctionStartTime",
        "offerStartTime",
        "priceStartTime",
    )
    end_keys = (
        "endTime",
        "closeTime",
        "deadline",
        "quoteEndTime",
        "bidEndTime",
        "auctionEndTime",
        "offerEndTime",
        "priceEndTime",
    )
    if not start:
        start = _parse_dt(
            _dig(detail, *start_keys)
            or _dig(list_item, *start_keys)
            or _dig(base, *start_keys)
            or _dig(demand, *start_keys)
        )
    if not end:
        end = _parse_dt(
            _dig(detail, *end_keys)
            or _dig(list_item, *end_keys)
            or _dig(base, *end_keys)
            or _dig(demand, *end_keys)
        )
    # 正文「报价时间：A至B」兜底（商城 HTML 常落在 content_text；列表 deferred 则跳过）
    if (not start or not end) and not (
        _field_deferred(raw, "content_text") and _field_deferred(raw, "content_html")
    ):
        blob = ""
        if not _field_deferred(raw, "content_text"):
            blob = (raw.content_text or "").strip()
        if len(blob) < 40 and not _field_deferred(raw, "content_html"):
            blob = ((raw.content_html or "")[:12000]).strip()
        if blob:
            t_start, t_end = _extract_time_window_from_text(blob)
            start = start or t_start
            end = end or t_end
    return start, end


def _kind_from_notice_type(site_id: str | None, notice_type: Any) -> str:
    code = str(notice_type).strip() if notice_type not in (None, "") else ""
    if not code:
        return ""
    return NOTICE_TYPE_LABELS.get(site_id or "", {}).get(code, "")


def _normalize_display_kind(site_id: str | None, kind: str) -> str:
    """把历史统一名改回各站原文（京东竞价页叫「竞价公告」不是「采购公告」）。"""
    text = (kind or "").strip()
    if not text or text.isdigit():
        return text
    if site_id in JD_SITE_IDS and text == "采购公告":
        return "竞价公告"
    return text


def _resolve_kind(raw: NoticeRaw, parsed: NoticeParsed | None) -> str:
    detail = _safe_json_dict(raw, "detail_json")
    list_item = _safe_json_dict(raw, "list_json")

    notice_type = raw.notice_type
    if notice_type in (None, ""):
        notice_type = (
            detail.get("noticeType")
            if detail.get("noticeType") not in (None, "")
            else list_item.get("noticeType")
        )
    auction_type = raw.auction_type
    if auction_type in (None, ""):
        auction_type = (
            detail.get("projectType")
            if detail.get("projectType") not in (None, "")
            else list_item.get("projectType")
            if list_item.get("projectType") not in (None, "")
            else list_item.get("auctionType")
        )

    # 优先：系统配置「分类映射」
    configured = resolve_mapped_category(raw.site_id, auction_type, notice_type)
    if configured:
        return configured

    # 兼容：站点内置 notice_type 标签（映射未覆盖时）
    mapped = _kind_from_notice_type(raw.site_id, notice_type)
    if mapped:
        return mapped

    kind = (parsed.notice_kind if parsed and parsed.notice_kind else "") or ""
    kind = _normalize_display_kind(raw.site_id, kind)
    # 解析结果有时只落了接口里的数字编码
    if kind and not kind.isdigit():
        return kind
    for key in ("noticeTypeName", "noticeKind", "typeName"):
        for src in (detail, list_item):
            v = src.get(key)
            if v and not str(v).strip().isdigit():
                return _normalize_display_kind(raw.site_id, str(v))
    title = (raw.title or "") + " " + (parsed.notice_title if parsed and parsed.notice_title else "")
    for token, label in (
        ("废标公告", "废标公告"),
        ("终止公告", "终止公告"),
        ("成交结果", "成交结果公告"),
        ("结果公告", "结果公告"),
        ("成交公告", "成交公告"),
        ("失败公告", "失败公告"),
        ("询比公告", "询比公告"),
        ("竞价公告", "竞价公告"),
        ("采购公告", "采购公告"),
    ):
        if token in title:
            return label
    return kind if kind and not kind.isdigit() else ""


def _parse_notice_kinds(*values: str) -> list[str]:
    kinds: list[str] = []
    seen: set[str] = set()
    for value in values:
        for part in str(value or "").replace("，", ",").split(","):
            kind = part.strip()
            if kind and kind not in seen:
                seen.add(kind)
                kinds.append(kind)
    return kinds


def _raw_ids_for_kinds(
    notice_kinds: list[str],
    site_id: str,
    *,
    prefer_exists: bool = False,
    scope_q: Q | None = None,
) -> Q:
    """多选公告类型：批量 notice_type / 映射分类，避免逐类型 DEPENDENT SUBQUERY。

    解析表兜底仅用于「内置 notice_type 与映射分类都未覆盖」的类型。
    prefer_exists=True：关键词已把候选缩得很小时，用 Exists 替代全表物化 id（搜索场景更快）。
    prefer_exists=False：大厅无关键词 COUNT 仍物化 id，避免大结果集上相关子查询。
    scope_q：可选，把 parsed 兜底限制在日期/站点等已收敛范围内，避免全表扫 NoticeParsed。
    """
    kinds = [kind for kind in notice_kinds if kind and kind != "全部"]
    if not kinds:
        return Q()
    kind_set = set(kinds)
    sid_filter = (site_id or "").strip()

    type_q = Q()
    covered: set[str] = set()
    for sid, mapping in NOTICE_TYPE_LABELS.items():
        if sid_filter and sid != sid_filter:
            continue
        codes = [code for code, label in mapping.items() if label in kind_set]
        if not codes:
            continue
        type_q |= Q(site_id=sid, notice_type__in=codes)
        for label in mapping.values():
            if label in kind_set:
                covered.add(label)

    # 已被 notice_type 覆盖的类型不再叠 mapped OR（映射条件爆炸会拖慢排序/COUNT）
    mapped_q = Q()
    mapped_covered: set[str] = set()
    for kind in kinds:
        if kind in covered:
            continue
        part = q_for_mapped_category(kind, sid_filter)
        if part:
            mapped_q |= part
            mapped_covered.add(kind)

    # 仅对 notice_type / 映射都未覆盖的类型才回落 parsed（否则会全表扫解析表导致大厅超时）
    parsed_kinds = [kind for kind in kinds if kind not in covered and kind not in mapped_covered]
    # 已选站点：该站 NOTICE_TYPE_LABELS 没有的类型不要回落 parsed
    #（大厅多类型 OR 时否则会对大站扫 notice_parsed → 网关 504）
    if sid_filter and parsed_kinds:
        site_labels = set(NOTICE_TYPE_LABELS.get(sid_filter, {}).values())
        if site_labels:
            parsed_kinds = [kind for kind in parsed_kinds if kind in site_labels]
    need_legacy = (
        "竞价公告" in kind_set
        and "采购公告" not in kind_set
        and (not sid_filter or sid_filter in JD_SITE_IDS)
    )

    parsed_q = Q()
    if parsed_kinds or need_legacy:
        # 已选站点：半连接 IN，并把日期/站点 scope 下推到子查询，避免扫全站历史 parsed
        if sid_filter and not prefer_exists:
            scoped_raw = NoticeRaw.objects.filter(site_id=sid_filter)
            if scope_q is not None:
                scoped_raw = scoped_raw.filter(scope_q)
            scoped_raw_ids = scoped_raw.values("pk")

            def _site_parsed_ids(kind_list: list[str]):
                return NoticeParsed.objects.filter(
                    site_id=sid_filter,
                    notice_kind__in=kind_list,
                    notice_raw_id__in=scoped_raw_ids,
                ).values("notice_raw_id")

            if parsed_kinds:
                parsed_q |= Q(pk__in=_site_parsed_ids(parsed_kinds))
            if need_legacy:
                parsed_q |= Q(pk__in=_site_parsed_ids(["采购公告"]))
        elif prefer_exists or scope_q is not None:
            # 关键词已收窄 / 仅有日期 scope：相关 Exists 更合适，避免物化超大 id 列表
            if parsed_kinds:
                parsed_filter = Q(notice_kind__in=parsed_kinds)
                if sid_filter:
                    parsed_filter &= Q(site_id=sid_filter)
                parsed_q |= Q(
                    Exists(NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk")).filter(parsed_filter))
                )
            if need_legacy:
                legacy_sites = [sid_filter] if sid_filter else list(JD_SITE_IDS)
                parsed_q |= Q(
                    Exists(
                        NoticeParsed.objects.filter(
                            notice_raw_id=OuterRef("pk"),
                            site_id__in=legacy_sites,
                            notice_kind="采购公告",
                        )
                    )
                )
        else:
            parsed_ids: set[int] = set()
            if parsed_kinds:
                parsed_qs = NoticeParsed.objects.filter(notice_kind__in=parsed_kinds)
                if sid_filter:
                    parsed_qs = parsed_qs.filter(site_id=sid_filter)
                parsed_ids.update(
                    int(pk)
                    for pk in parsed_qs.values_list("notice_raw_id", flat=True).iterator(chunk_size=5000)
                )
            if need_legacy:
                legacy_sites = [sid_filter] if sid_filter else list(JD_SITE_IDS)
                legacy = NoticeParsed.objects.filter(site_id__in=legacy_sites, notice_kind="采购公告")
                parsed_ids.update(
                    int(pk)
                    for pk in legacy.values_list("notice_raw_id", flat=True).iterator(chunk_size=5000)
                )
            if parsed_ids:
                parsed_q = Q(pk__in=list(parsed_ids))

    combined = type_q | mapped_q | parsed_q
    return combined if combined else Q(pk__in=[])


def _raw_ids_for_kind(notice_kind: str, site_id: str) -> Q:
    """单类型筛选：复用批量实现。"""
    kind = (notice_kind or "").strip()
    if not kind or kind == "全部":
        return Q()
    return _raw_ids_for_kinds([kind], site_id)


_SITE_TYPE_PUBLISH_INDEX = "idx_raw_site_type_publish"
_INDEX_EXISTS_OK: set[tuple[str, str]] = set()


def _notice_mysql_index_exists(table: str, index_name: str) -> bool:
    """只缓存命中。索引刚建好时，下一次请求就能用上，不必等进程重启。"""
    key = (table, index_name)
    if key in _INDEX_EXISTS_OK:
        return True
    if connection.vendor != "mysql":
        return False
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = %s AND index_name = %s "
                "LIMIT 1",
                [table, index_name],
            )
            exists = cursor.fetchone() is not None
    except ProgrammingError:
        return False
    if exists:
        _INDEX_EXISTS_OK.add(key)
    return exists


def _mapped_q_adds_rows(part: Q) -> bool:
    """映射未命中时是空 Q 或 pk__in=[]，不会增加行。"""
    if not part:
        return False
    children = list(getattr(part, "children", []) or [])
    if len(children) == 1 and isinstance(children[0], tuple):
        key, value = children[0]
        if key in {"pk__in", "id__in"} and not value:
            return False
    return True


def _site_type_codes_for_kinds(kinds: list[str], site_id: str) -> list[str] | None:
    """站点内置 notice_type 能覆盖时返回代码。

    需要 auction_type 映射 OR 或 parsed 兜底时返回 None，避免漏行。
    本站没有的类型（映射为空）直接忽略，与现有 SQL 把空 IN 优化掉一致。
    """
    sid = (site_id or "").strip()
    mapping = NOTICE_TYPE_LABELS.get(sid) or {}
    if not sid or not kinds or not mapping:
        return None
    codes: list[str] = []
    seen: set[str] = set()
    for kind in kinds:
        hit = [code for code, label in mapping.items() if label == kind]
        if hit:
            for code in hit:
                if code not in seen:
                    seen.add(code)
                    codes.append(code)
            continue
        if _mapped_q_adds_rows(q_for_mapped_category(kind, sid)):
            return None
    return codes or None


def _try_site_type_publish_page(
    *,
    page: int,
    page_size: int,
    site_id: str,
    site_ids: list[str] | None,
    kinds: list[str],
    publish_date_from: str,
    publish_date_to: str,
    sort: str,
    blocked: bool,
) -> dict | None:
    """站点 + 类型 + 发布日：走 (site_id, notice_type, publish_time) 覆盖计数。

    现有 (site_id, publish_time) 还要回 30GB 级大表过滤 notice_type，COUNT 会超过网关超时。
    """
    if blocked or not site_id or not kinds:
        return None
    if site_ids is not None and site_id not in site_ids:
        return None
    key = str(sort or "").strip()
    if key in {"publishTime", "publish_time", "publishAsc"}:
        descending = False
    elif key in {"", "-publishTime", "-publish_time", "publishDesc"}:
        descending = True
    else:
        return None
    codes = _site_type_codes_for_kinds(kinds, site_id)
    if not codes or not _notice_mysql_index_exists("notice_raw", _SITE_TYPE_PUBLISH_INDEX):
        return None

    lo, hi = _range_bound_strings(_parse_filter_ymd(publish_date_from), _parse_filter_ymd(publish_date_to))
    where = "site_id=%s AND notice_type IN (" + ", ".join(["%s"] * len(codes)) + ")"
    params: list = [site_id, *codes]
    if lo:
        where += " AND publish_time>=%s"
        params.append(lo)
    if hi:
        where += " AND publish_time<%s"
        params.append(hi)
    force = f" FORCE INDEX (`{_SITE_TYPE_PUBLISH_INDEX}`)"
    count_sql = f"SELECT COUNT(*) FROM notice_raw{force} WHERE {where}"
    count_params = list(params)

    def _count() -> int:
        with connection.cursor() as cursor:
            cursor.execute(count_sql, count_params)
            row = cursor.fetchone()
        return int(row[0] if row else 0)

    cache_key = "typepub|" + "|".join(
        [site_id, ",".join(codes), lo or "", hi or ""]
    )
    total = _cached_filtered_total(cache_key, _count)
    page_no, start, count = _notice_page_window(page, page_size, total)
    if count <= 0:
        return {"page": page_no, "total": total, "rows": []}

    use_reverse = start > max(0, total - start - count)
    effective_desc = (not descending) if use_reverse else descending
    offset = (total - start - count) if use_reverse else start
    direction = "DESC" if effective_desc else "ASC"
    order = f"publish_time {direction}, id {direction}"
    page_sql = (
        f"SELECT id FROM notice_raw{force} WHERE {where} "
        f"ORDER BY {order} LIMIT %s OFFSET %s"
    )
    with connection.cursor() as cursor:
        cursor.execute(page_sql, params + [count, offset])
        ids = [int(row[0]) for row in cursor.fetchall()]
    if use_reverse:
        ids.reverse()
    if not ids:
        return {"page": page_no, "total": total, "rows": []}
    fetched = {
        row.id: row
        for row in NoticeRaw.objects.filter(id__in=ids).only(*_LIST_RAW_ONLY)
    }
    return {"page": page_no, "total": total, "rows": [fetched[i] for i in ids if i in fetched]}


def _notice_kind_options(site_id: str) -> list[str]:
    """类型筛选按钮：优先系统配置的映射分类，未配置时回退站点原始类型标签。"""
    try:
        mapped = mapped_category_options(site_id)
        if mapped:
            return mapped
    except Exception:  # noqa: BLE001
        pass
    labels: set[str] = set()
    for sid, mapping in NOTICE_TYPE_LABELS.items():
        if site_id and sid != site_id:
            continue
        labels.update(mapping.values())
    return sorted(labels)


def _is_closed_kind(kind: str, title: str = "") -> bool:
    text = f"{kind} {title}".strip()
    if not text:
        return False
    if kind in CLOSED_NOTICE_KINDS:
        return True
    return any(k in text for k in CLOSED_KIND_KEYWORDS)


def _is_direct_purchase(raw: NoticeRaw, parsed: NoticeParsed | None, kind: str, title: str) -> bool:
    """直接采购 / 直购不计入「进行中」。"""
    mode = (parsed.procurement_mode if parsed and parsed.procurement_mode else "") or ""
    text = f"{kind} {mode} {title}".strip()
    if any(k in text for k in DIRECT_PURCHASE_KEYWORDS):
        return True
    list_item = _safe_json_dict(raw, "list_json")
    detail = _safe_json_dict(raw, "detail_json")
    for src in (list_item, detail):
        for key in ("procurementMode", "projectTypeName", "noticeTypeName", "title"):
            v = src.get(key)
            if v and any(k in str(v) for k in DIRECT_PURCHASE_KEYWORDS):
                return True
    return False


def _progress_status(raw: NoticeRaw, parsed: NoticeParsed | None, now=None) -> str:
    """ongoing=进行中 / upcoming=未开始 / ended=已截止 / unknown=未知。"""
    now = now or timezone.now()
    start, end = _resolve_times(raw, parsed)
    kind = _resolve_kind(raw, parsed)
    title = (parsed.notice_title if parsed and parsed.notice_title else None) or raw.title or ""
    if _is_closed_kind(kind, title):
        return "ended"
    if end and end < now:
        return "ended"
    if start and start > now:
        return "upcoming"
    # 直接采购即使未截止也不算进行中
    if _is_direct_purchase(raw, parsed, kind, title):
        return "unknown"
    if end and end >= now and (not start or start <= now):
        return "ongoing"
    # 有截止时间且未开始时间：视为进行中（常见于商城列表只带 endTime）
    if end and end >= now and not start:
        return "ongoing"
    if not end and start and start <= now and ("采购" in kind or "竞价" in kind or "反拍" in kind):
        return "ongoing"
    return "unknown"


def _dec(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _plain_text(value: str | None) -> str | None:
    """去掉抓取残留的 HTML 标签，避免列表/详情原样展示。"""
    if value is None:
        return None
    text = str(value)
    if not text:
        return text
    if "<" in text or "&" in text:
        from html import unescape

        text = unescape(text)
        text = _HTML_TAG_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _dt(value) -> str | None:
    """格式化为上海本地字符串；ORM 字段需先经 _from_notice_db。"""
    if not value:
        return None
    if timezone.is_aware(value):
        local = timezone.localtime(value, timezone.get_default_timezone())
    else:
        local = value
    return local.strftime("%Y-%m-%d %H:%M:%S")


def _serialize_list_item(raw: NoticeRaw, parsed: NoticeParsed | None, now=None) -> dict:
    start, end = _resolve_times(raw, parsed)
    progress = _progress_status(raw, parsed, now=now)
    progress_label = {
        "ongoing": "进行中",
        "upcoming": "未开始",
        "ended": "已截止",
        "unknown": "未知",
    }.get(progress, "未知")
    kind = _resolve_kind(raw, parsed) or (parsed.notice_kind if parsed else None)
    publish = (parsed.publish_time if parsed and parsed.publish_time else None) or raw.publish_time
    return {
        "id": raw.id,
        "siteId": raw.site_id,
        "siteLabel": mapped_site_label(raw.site_id) or SITE_LABELS.get(raw.site_id or "", raw.site_id or ""),
        "noticeKey": raw.notice_key,
        "title": _plain_text(
            (parsed.notice_title if parsed and parsed.notice_title else None) or raw.title
        ),
        "projectCode": parsed.project_code if parsed else None,
        "projectName": _plain_text(parsed.project_name if parsed else None),
        "buyerName": _plain_text(parsed.buyer_name if parsed else None),
        "dealSupplier": _plain_text(parsed.deal_supplier if parsed else None),
        "dealAmount": _dec(parsed.deal_amount) if parsed else None,
        "budgetAmount": _dec(parsed.budget_amount) if parsed else None,
        "noticeKind": kind,
        "procurementMode": parsed.procurement_mode if parsed else None,
        "regionName": _resolve_region(raw, parsed),
        "districtName": (getattr(parsed, "district_name", None) if parsed else None)
        or getattr(raw, "district_name", None),
        "regionGuid": (getattr(parsed, "region_guid", None) if parsed else None)
        or getattr(raw, "region_guid", None),
        "publishTime": _dt(_from_notice_db(publish)),
        "startTime": _dt(start),
        "endTime": _dt(end),
        "progressStatus": progress,
        "progressLabel": progress_label,
        "crawlStatus": raw.crawl_status,
        "parseStatus": raw.parse_status,
        "sourceUrl": raw.source_url,
        "crawledAt": _dt(_from_notice_db(raw.crawled_at)),
    }


# 同项目关联公告展示顺序：采购/竞价 → 结果类
_RELATED_KIND_ORDER = (
    "竞价公告",
    "询比公告",
    "采购公告",
    "成交公告",
    "成交结果公告",
    "失败公告",
    "终止公告",
    "废标公告",
    "公示公告",
)


def _related_kind_sort_key(kind: str | None) -> tuple[int, str]:
    label = (kind or "").strip()
    try:
        return (_RELATED_KIND_ORDER.index(label), label)
    except ValueError:
        return (len(_RELATED_KIND_ORDER), label)


# 包号后缀：，1 / ,1 / -1~-99 / _A（不可吃掉 SCFP-3707… 这类编号中段）
_PROJECT_CODE_SUFFIX_RE = re.compile(r"(?:[，,]\d+|-\d{1,2}|_[A-Za-z])$")
# 政府采购常见项目编号（含包号后缀 _A / -1 等）；用于精确检索，避免整句模糊扫全表
_GOV_PROJECT_CODE_RE = re.compile(
    r"(?i)((?:SDGP|SDKJXY|SCJJ|ECJJ|SDKJ)[0-9A-Za-z_\-]{6,})"
)


def extract_gov_project_codes(text: str | None) -> list[str]:
    """从自然语言或关键词中抽出政府采购项目编号（保序去重）。"""
    found: list[str] = []
    seen: set[str] = set()
    for match in _GOV_PROJECT_CODE_RE.finditer(text or ""):
        code = (match.group(1) or "").strip()
        key = code.upper()
        if not code or key in seen:
            continue
        seen.add(key)
        found.append(code)
    return found


def _normalize_project_code(code: str | None) -> str:
    """去掉包号后缀（，1 / -1 / _A），让同一项目的采购/成交/终止能对上。"""
    text = (code or "").strip().replace("－", "-").replace("，", ",")
    while True:
        nxt = _PROJECT_CODE_SUFFIX_RE.sub("", text)
        if nxt == text:
            break
        text = nxt
    return text.strip(" ,，-_")


_BAD_PROJECT_CODE_LABEL_RE = re.compile(
    r"(建议书编号|项目编号|招标编号|采购编号|合同编号|编号)\s*[）)]?\s*[:：]?\s*$"
)


def _is_usable_project_code(code: str | None) -> bool:
    """过滤解析失败留下的占位文案（如「（建议书编号）：」），避免无关公告被串到同一项目。"""
    text = (code or "").strip()
    if not text or len(text) < 4:
        return False
    # 真实编号几乎都含字母或数字；纯中文标签/标点不可用
    if not re.search(r"[0-9A-Za-z]", text):
        return False
    if _BAD_PROJECT_CODE_LABEL_RE.search(text) and not re.search(r"[0-9A-Za-z]{4,}", text):
        return False
    return True


def _auction_no(site_id: str | None, notice_key: str | None) -> str:
    """京东公告键是「项目编号:类型」，项目编号才是同一采购的关联键。"""
    if site_id not in JD_SITE_IDS:
        return ""
    head, sep, tail = (notice_key or "").strip().partition(":")
    if sep and head and tail.isdigit():
        return head
    return ""


def _project_code_of(parsed: NoticeParsed | None) -> str:
    if not parsed:
        return ""
    code = _normalize_project_code(parsed.project_code)
    return code if _is_usable_project_code(code) else ""


def _sort_related_items(items: list[dict]) -> list[dict]:
    """项目公告流程：发布时间从早到晚；无时间的排最后，再按种类、id。"""
    items.sort(
        key=lambda item: (
            1 if not (item.get("publishTime") or "").strip() else 0,
            (item.get("publishTime") or "").strip(),
            _related_kind_sort_key(item.get("noticeKind")),
            item.get("id") or 0,
        )
    )
    return items


def _related_from_raws(raws: list[NoticeRaw], *, exclude_raw_id: int | None, now=None) -> list[dict]:
    raws = [row for row in raws if exclude_raw_id is None or row.id != exclude_raw_id]
    if not raws:
        return []
    parsed_map = {
        item.notice_raw_id: item
        for item in NoticeParsed.objects.filter(notice_raw_id__in=[row.id for row in raws])
    }
    return _sort_related_items(
        [_serialize_list_item(row, parsed_map.get(row.id), now=now) for row in raws]
    )


def _load_related_notices(raw: NoticeRaw, parsed: NoticeParsed | None, now=None) -> list[dict]:
    """同一项目下的其他公告。京东按竞价单号，其余站点按规范化项目编号。"""
    auction = _auction_no(raw.site_id, raw.notice_key)
    if auction:
        siblings = list(
            NoticeRaw.objects.filter(site_id=raw.site_id, notice_key__startswith=f"{auction}:").exclude(id=raw.id)[:80]
        )
        return _related_from_raws(siblings, exclude_raw_id=None, now=now)

    code = _project_code_of(parsed)
    if not code:
        return []
    raw_code = (parsed.project_code or "").strip() if parsed else ""
    lookup = _project_code_lookup_values([code] + ([raw_code] if raw_code else []))
    raw_ids = list(
        NoticeParsed.objects.filter(site_id=raw.site_id, project_code__in=lookup)
        .exclude(notice_raw_id=raw.id)
        .values_list("notice_raw_id", flat=True)[:80]
    )
    if not raw_ids:
        return []
    return _related_from_raws(list(NoticeRaw.objects.filter(id__in=raw_ids)), exclude_raw_id=None, now=now)


def _project_code_lookup_values(codes: list[str]) -> list[str]:
    """展开项目编号等值匹配集合，避免 project_code LIKE 前缀扫表。

    含包号变体：编号，1 / 编号,1 / 编号-1 / 编号_A。
    """
    values: set[str] = set()
    for code in codes:
        raw = (code or "").strip()
        if not raw or not _is_usable_project_code(_normalize_project_code(raw) or raw):
            continue
        base = _normalize_project_code(raw) or raw
        for text in {raw, base}:
            if not text or not _is_usable_project_code(text):
                continue
            values.add(text)
            for idx in range(1, 31):
                values.add(f"{text}，{idx}")
                values.add(f"{text},{idx}")
                values.add(f"{text}-{idx}")
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                values.add(f"{text}_{letter}")
                values.add(f"{text}_{letter.lower()}")
    return sorted(values)


def _sibling_kinds_by_project(
    *,
    project_codes: list[str],
    site_ids: list[str] | None = None,
) -> dict[tuple[str, str], list[str]]:
    """(site_id, project_code) -> 去重后的公告种类列表（含当前条）。"""
    codes = sorted({_normalize_project_code(c) for c in project_codes if _normalize_project_code(c)})
    if not codes:
        return {}
    # 等值 IN 可走索引；旧实现 OR + startswith 在列表页可拖到 1s+
    parsed_qs = NoticeParsed.objects.filter(project_code__in=_project_code_lookup_values(codes))
    if site_ids:
        parsed_qs = parsed_qs.filter(site_id__in=site_ids)
    parsed_rows = list(
        parsed_qs.values("notice_raw_id", "site_id", "project_code", "notice_kind")[:2000]
    )
    if not parsed_rows:
        return {}
    raw_ids = [row["notice_raw_id"] for row in parsed_rows]
    # 与列表/详情展示一致：优先分类映射，再内置 notice_type，最后才用 parsed.notice_kind
    # 否则会出现「展示成交公告、另有结果公告」其实是同一条 0302
    raw_type = {
        rid: (sid, auction_type, ntype)
        for rid, sid, auction_type, ntype in NoticeRaw.objects.filter(id__in=raw_ids).values_list(
            "id", "site_id", "auction_type", "notice_type"
        )
    }
    buckets: dict[tuple[str, str], set[str]] = {}
    for row in parsed_rows:
        code = _normalize_project_code(row.get("project_code") or "")
        if not code:
            continue
        sid = row.get("site_id") or ""
        raw_meta = raw_type.get(row["notice_raw_id"])
        auction_type = raw_meta[1] if raw_meta else None
        notice_type = raw_meta[2] if raw_meta else None
        if raw_meta and raw_meta[0]:
            sid = sid or raw_meta[0]
        kind = (
            resolve_mapped_category(sid, auction_type, notice_type)
            or _kind_from_notice_type(sid, notice_type)
            or _normalize_display_kind(sid, row.get("notice_kind") or "")
        )
        if not kind or str(kind).strip().isdigit():
            continue
        buckets.setdefault((sid, code), set()).add(kind)
    return {
        key: sorted(kinds, key=_related_kind_sort_key)
        for key, kinds in buckets.items()
    }


def _sibling_kinds_by_auction(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
    """(site_id, auction_no) -> 该竞价单下的公告种类。

    用 notice_key 等值 IN（auction:1..6）走 uk_site_notice，避免 startswith + 延迟加载 JSON/auction_type 的 N+1。
    """
    unique = sorted({(site, auction) for site, auction in pairs if site and auction})
    if not unique:
        return {}
    site_ids = sorted({site for site, _ in unique})
    notice_keys: list[str] = []
    for _, auction in unique:
        for notice_type in ("1", "2", "3", "4", "5", "6"):
            notice_keys.append(f"{auction}:{notice_type}")
    raw_rows = list(
        NoticeRaw.objects.filter(site_id__in=site_ids, notice_key__in=notice_keys).only(
            "id", "site_id", "notice_key", "notice_type", "auction_type", "title"
        )[:400]
    )
    if not raw_rows:
        return {}
    parsed_kind = {
        item.notice_raw_id: item.notice_kind
        for item in NoticeParsed.objects.filter(notice_raw_id__in=[row.id for row in raw_rows]).only(
            "notice_raw_id", "notice_kind"
        )
    }
    buckets: dict[tuple[str, str], set[str]] = {}
    for raw in raw_rows:
        auction = _auction_no(raw.site_id, raw.notice_key)
        if not auction:
            continue
        configured = resolve_mapped_category(raw.site_id, raw.auction_type, raw.notice_type)
        kind = (
            configured
            or _kind_from_notice_type(raw.site_id, raw.notice_type)
            or _normalize_display_kind(raw.site_id, parsed_kind.get(raw.id) or "")
        )
        if not kind or str(kind).strip().isdigit():
            continue
        buckets.setdefault((raw.site_id or "", auction), set()).add(kind)
    return {key: sorted(kinds, key=_related_kind_sort_key) for key, kinds in buckets.items()}


def _attach_sibling_kinds(items: list[dict]) -> list[dict]:
    auctions: list[tuple[str, str]] = []
    codes: list[str] = []
    code_sites: set[str] = set()
    for item in items:
        site = str(item.get("siteId") or "")
        auction = _auction_no(site, str(item.get("noticeKey") or ""))
        if auction:
            auctions.append((site, auction))
            continue
        code = _normalize_project_code(str(item.get("projectCode") or ""))
        if code:
            codes.append(code)
            if site:
                code_sites.add(site)
    auction_map = _sibling_kinds_by_auction(auctions)
    code_map = _sibling_kinds_by_project(project_codes=codes, site_ids=sorted(code_sites) or None)
    for item in items:
        site = str(item.get("siteId") or "")
        auction = _auction_no(site, str(item.get("noticeKey") or ""))
        if auction:
            kinds = auction_map.get((site, auction), [])
        else:
            kinds = code_map.get((site, _normalize_project_code(str(item.get("projectCode") or ""))), [])
        current = (item.get("noticeKind") or "").strip()
        others = [k for k in kinds if k != current]
        item["siblingKinds"] = others
        item["projectNoticeKinds"] = kinds
    return items


def _attach_result_tags(items: list[dict]) -> list[dict]:
    """批量挂上结果公告采购人标签，供列表首列展示。"""
    if not items:
        return items
    raw_ids = [int(item["id"]) for item in items if item.get("id") is not None]
    if not raw_ids:
        return items
    try:
        tags = {
            tag.notice_raw_id: tag
            for tag in NoticeResultTag.objects.select_related("buyer_profile").filter(notice_raw_id__in=raw_ids)
        }
    except Exception:
        tags = {}
    for item in items:
        tag = tags.get(int(item["id"]))
        profile = tag.buyer_profile if tag and tag.buyer_profile_id else None
        item["tagDealKind"] = ((tag.deal_kind if tag else "") or "").strip()
        item["tagContent"] = ((tag.content_tag if tag else "") or "").strip()
        if not profile:
            item["tagOrgType"] = ""
            item["tagNature"] = ""
            item["tagProvince"] = ""
            item["tagCity"] = ""
            item["tagDistrict"] = ""
            item["tagRegion"] = ""
            continue
        province = (profile.province or "").strip()
        city = (profile.city or "").strip()
        district = (profile.district or "").strip()
        item["tagOrgType"] = (profile.org_type or "").strip()
        item["tagNature"] = (profile.nature or "").strip()
        item["tagProvince"] = province
        item["tagCity"] = city
        item["tagDistrict"] = district
        item["tagRegion"] = " ".join(part for part in (province, city, district) if part)
    return items


def _serialize_detail(raw: NoticeRaw, parsed: NoticeParsed | None, goods: list[NoticeGoods]) -> dict:
    base = _serialize_list_item(raw, parsed)
    related = _load_related_notices(raw, parsed)
    sibling_kinds = sorted(
        {
            k
            for k in [base.get("noticeKind"), *[r.get("noticeKind") for r in related]]
            if k
        },
        key=_related_kind_sort_key,
    )
    contact_name, contact_phone = _resolve_buyer_contact(raw, parsed)
    contact_joined = " ".join(x for x in (contact_name, contact_phone) if x) or None
    content_html = (raw.content_html or "").strip()
    content_text = (raw.content_text or "").strip()
    # 泉E采/青慧采：详情是 JSON，组装可读 HTML；并去掉 content_text 里的结构化 JSON 尾巴
    if raw.site_id in JD_SITE_IDS:
        detail_json = _safe_json_dict(raw, "detail_json")
        if not content_html:
            content_html = build_jd_notice_content_html(detail_json)
        content_text = clean_jd_content_text(content_text)
    base.update(
        {
            "buyerContactName": contact_name,
            "buyerPhone": contact_phone,
            "buyerAddress": parsed.buyer_address if parsed else None,
            "buyerContact": contact_joined or (parsed.buyer_contact if parsed else None),
            "dealSupplierPhone": parsed.deal_supplier_phone if parsed else None,
            "dealSupplierAddress": parsed.deal_supplier_address if parsed else None,
            "deliveryAddress": parsed.delivery_address if parsed else None,
            "quoteCount": parsed.quote_count if parsed else None,
            "quotes": parsed.quotes_json if parsed else [],
            "suppliers": parsed.suppliers_json if parsed else [],
            "modelName": parsed.model_name if parsed else None,
            "confidence": _dec(parsed.confidence) if parsed else None,
            "contentText": content_text[:50000],
            "contentHtml": content_html[:120000],
            "goods": [
                {
                    "id": g.id,
                    "lineNo": g.line_no,
                    "productName": g.product_name,
                    "category": g.category,
                    "quantity": _dec(g.quantity),
                    "unit": g.unit,
                    "brand": g.brand,
                    "model": g.product_model,
                    "unitPrice": _dec(g.unit_price),
                    "spec": g.spec,
                    "amount": _dec(g.amount),
                }
                for g in goods
            ],
            "relatedNotices": related,
            "siblingKinds": [k for k in sibling_kinds if k != base.get("noticeKind")],
            "projectNoticeKinds": sibling_kinds,
        }
    )
    return _attach_result_tags([base])[0]


def _region_filter_q(region_name: str) -> Q:
    """区域筛选：固定站点映射 + 精确别名优先，长串用前缀/包含兜底。"""
    region = (region_name or "").strip()
    if not region:
        return Q()
    aliases = {region, f"{region}市"}
    q = Q(region_name__in=aliases)
    for site_id, label in SITE_FIXED_REGIONS.items():
        if label == region:
            q |= Q(site_id=site_id)
    # 历史长串：山东省济南市…；用子查询而不是先拉全量 id
    long_forms = {f"山东省{region}", f"山东省{region}市", f"{region}市"}
    parsed_match = NoticeParsed.objects.filter(
        Q(region_name__in=aliases | long_forms) | Q(region_name__startswith=f"山东省{region}")
    ).values("notice_raw_id")
    q |= Q(id__in=parsed_match) | Q(region_name__in=long_forms) | Q(
        region_name__startswith=f"山东省{region}"
    )
    return q


def _region_options(site_id: str = "") -> list[str]:
    def build() -> list[str]:
        labels: set[str] = set(SHANDONG_CITIES)
        if site_id:
            fixed = SITE_FIXED_REGIONS.get(site_id)
            if fixed:
                return [fixed]
            # 指定站点时仍返回山东地市全集，避免每次 distinct 扫表
            return sorted(labels)
        for sid, label in SITE_FIXED_REGIONS.items():
            labels.add(label)
        return sorted(labels)

    return _cached_options(f"notice_regions:{site_id or '*'}", build)


def _parse_filter_ymd(value: str) -> date | None:
    text = (value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _range_bound_strings(from_day: date | None, to_day: date | None) -> tuple[str | None, str | None]:
    """公告时间为上海墙钟 naive DATETIME；返回 [lo, hi) 字符串，缺省端为 None。"""
    if from_day and to_day and to_day < from_day:
        from_day, to_day = to_day, from_day
    lo = from_day.strftime("%Y-%m-%d 00:00:00") if from_day else None
    hi = (to_day + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00") if to_day else None
    return lo, hi


def _parsed_time_range_q(field: str, lo: str | None, hi: str | None) -> Q:
    """用 Exists 关联 parsed 时间字段，避免 id__in 物化大结果集。"""
    filters: dict[str, datetime] = {}
    if lo:
        bound = _wall_clock_as_db_dt(lo)
        if bound is not None:
            filters[f"{field}__gte"] = bound
    if hi:
        bound = _wall_clock_as_db_dt(hi)
        if bound is not None:
            filters[f"{field}__lt"] = bound
    if not filters:
        return Q()
    return Q(Exists(NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk"), **filters)))


def _notice_day_filter_q(
    *,
    publish_from: str = "",
    publish_to: str = "",
    start_from: str = "",
    start_to: str = "",
    end_from: str = "",
    end_to: str = "",
) -> Q | None:
    """发布 / 开始 / 结束各一对起止日期（yyyy-mm-dd），闭区间按自然日筛选。"""
    q = Q()
    applied = False

    publish_lo, publish_hi = _range_bound_strings(_parse_filter_ymd(publish_from), _parse_filter_ymd(publish_to))
    if publish_lo or publish_hi:
        applied = True
        raw_filters: dict[str, datetime] = {}
        if publish_lo:
            bound = _wall_clock_as_db_dt(publish_lo)
            if bound is not None:
                raw_filters["publish_time__gte"] = bound
        if publish_hi:
            bound = _wall_clock_as_db_dt(publish_hi)
            if bound is not None:
                raw_filters["publish_time__lt"] = bound
        # 当前库 raw.publish_time 已全覆盖；只走 raw 索引，避免 OR + Exists 拖慢筛选
        if raw_filters:
            q &= Q(**raw_filters)

    start_lo, start_hi = _range_bound_strings(_parse_filter_ymd(start_from), _parse_filter_ymd(start_to))
    if start_lo or start_hi:
        applied = True
        q &= _parsed_time_range_q("start_time", start_lo, start_hi)

    end_lo, end_hi = _range_bound_strings(_parse_filter_ymd(end_from), _parse_filter_ymd(end_to))
    if end_lo or end_hi:
        applied = True
        q &= _parsed_time_range_q("end_time", end_lo, end_hi)

    return q if applied else None


def _notice_field_filter_q(
    *,
    project_code: str,
    project_name: str,
    buyer_name: str,
    supplier_name: str,
    goods_name: str,
) -> Q | None:
    """按项目编号、项目名称、采购单位、供应商、商品名称叠加子查询。无筛选时返回 None。"""
    q = Q()
    applied = False
    if project_code:
        applied = True
        q &= _project_code_filter_q(project_code)
    if project_name:
        applied = True
        # id__in 子查询通常比相关 Exists 更易被优化；同时保留 raw.title 命中
        parsed_title_ids = NoticeParsed.objects.filter(
            Q(project_name__icontains=project_name) | Q(notice_title__icontains=project_name)
        ).values("notice_raw_id")
        q &= Q(title__icontains=project_name) | Q(id__in=parsed_title_ids)
    if buyer_name:
        applied = True
        q &= Q(
            id__in=NoticeParsed.objects.filter(buyer_name__icontains=buyer_name).values("notice_raw_id")
        )
    if supplier_name:
        applied = True
        # 列表筛只走 deal_supplier；不对 quotes/suppliers JSON 做全文 CAST+LIKE（会扫全表且极慢）
        q &= Q(
            id__in=NoticeParsed.objects.filter(deal_supplier__icontains=supplier_name).values(
                "notice_raw_id"
            )
        )
    if goods_name:
        applied = True
        q &= Q(
            id__in=NoticeGoods.objects.filter(product_name__icontains=goods_name).values("notice_raw_id")
        )
    return q if applied else None


def _site_count_breakdown(qs) -> list[dict[str, Any]]:
    """按站点汇总数量（用于进行中 / 未开始时展示各平台条数）。"""
    # 必须清空 order_by，否则 MySQL/Django 会把排序列并进 GROUP BY，每条都变成 count=1
    rows = list(qs.order_by().values("site_id").annotate(count=Count("id")))
    count_map = {(row.get("site_id") or ""): int(row.get("count") or 0) for row in rows}
    enabled = list_enabled_sites()
    if not enabled:
        enabled = [{"siteId": key, "label": label} for key, label in SITE_LABELS.items()]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in enabled:
        sid = str(item.get("siteId") or "")
        if not sid:
            continue
        seen.add(sid)
        out.append(
            {
                "id": sid,
                "label": item.get("label") or SITE_LABELS.get(sid, sid),
                "count": count_map.get(sid, 0),
            }
        )
    for sid, count in sorted(count_map.items()):
        if not sid or sid in seen:
            continue
        out.append({"id": sid, "label": SITE_LABELS.get(sid, sid), "count": count})
    return out


def _progress_filter_q(progress_target: str, now=None) -> Q:
    """进度筛选下推到 SQL（基于 notice_parsed 时间 + notice_type/kind），避免拉全表到内存。"""
    clock = _notice_db_clock(now)
    closed_type_q = Q()
    for sid, mapping in NOTICE_TYPE_LABELS.items():
        codes = [
            code
            for code, label in mapping.items()
            if label in CLOSED_NOTICE_KINDS or any(k in label for k in ("成交", "终止", "废标", "失败"))
        ]
        if codes:
            closed_type_q |= Q(site_id=sid, notice_type__in=codes)

    closed_q = closed_type_q | Q(
        Exists(NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk"), notice_kind__in=CLOSED_NOTICE_KINDS))
    )

    direct_q = Q(
        Exists(
            NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk")).filter(
                Q(procurement_mode__icontains="直购") | Q(procurement_mode__icontains="直接采购")
            )
        )
    )

    # 用库内时钟口径比较（见 _wall_clock_as_db_dt），与 _progress_status 展示一致
    ended_q = Q(Exists(NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk"), end_time__lt=clock)))
    upcoming_q = Q(Exists(NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk"), start_time__gt=clock)))
    ongoing_q = Q(
        Exists(
            NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk"), end_time__gte=clock)
            .filter(Q(start_time__isnull=True) | Q(start_time__lte=clock))
            .exclude(notice_kind__in=CLOSED_NOTICE_KINDS)
            .exclude(Q(procurement_mode__icontains="直购") | Q(procurement_mode__icontains="直接采购"))
        )
    )

    if progress_target == "ended":
        return closed_q | ended_q
    if progress_target == "upcoming":
        return upcoming_q & ~closed_q & ~ended_q
    if progress_target == "ongoing":
        return ongoing_q & ~closed_type_q & ~direct_q
    if progress_target == "unknown":
        return ~((closed_q | ended_q) | (upcoming_q & ~closed_q & ~ended_q) | (ongoing_q & ~closed_type_q & ~direct_q))
    return Q()


def _tables_missing_response():
    return JsonResponse(
        {
            "detail": "公告表尚未创建，请先在 notice_crawler 执行 python cli.py init-db",
            "items": [],
            "total": 0,
            "page": 1,
            "pageSize": 20,
            "noticeKinds": [],
            "regionNames": [],
        },
        status=503,
    )


def _list_raw_qs(*, ordered: bool = False):
    """列表查询基表。

    默认不加 ORDER BY：复杂筛选下带排序的 COUNT 会被 MySQL 拖到十几秒。
    取分页行时再显式 order_by。
    """
    qs = NoticeRaw.objects.only(*_LIST_RAW_ONLY)
    if ordered:
        return qs.order_by("-id")
    return qs


def _load_parsed_map(raw_ids: list[int]) -> dict[int, NoticeParsed]:
    if not raw_ids:
        return {}
    return {
        item.notice_raw_id: item
        for item in NoticeParsed.objects.filter(notice_raw_id__in=raw_ids).only(*_LIST_PARSED_ONLY)
    }


def _normalize_progress_targets(progress: str) -> list[str]:
    """支持 ongoing / upcoming,ongoing / 进行中 等。"""
    mapping = {
        "ongoing": "ongoing",
        "in_progress": "ongoing",
        "进行中": "ongoing",
        "upcoming": "upcoming",
        "未开始": "upcoming",
        "将开始": "upcoming",
        "ended": "ended",
        "已截止": "ended",
        "unknown": "unknown",
        "未知": "unknown",
    }
    targets: list[str] = []
    seen: set[str] = set()
    for part in str(progress or "").replace("，", ",").split(","):
        key = part.strip().lower() if part.strip().isascii() else part.strip()
        mapped = mapping.get(key) or mapping.get(part.strip())
        if mapped and mapped not in seen:
            seen.add(mapped)
            targets.append(mapped)
    return targets


def _parse_budget_bound(value: str | int | float | None) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        amount = float(text)
    except (TypeError, ValueError):
        return None
    if amount < 0:
        return None
    return amount


def _budget_amount_filter_q(
    *,
    budget_min: str | int | float | None = "",
    budget_max: str | int | float | None = "",
    site_id: str = "",
    publish_date_from: str = "",
    publish_date_to: str = "",
) -> Q | None:
    """预算筛选：半连接 notice_parsed，并把发布日下推，避免相关 Exists 拖慢 COUNT。"""
    lo = _parse_budget_bound(budget_min)
    hi = _parse_budget_bound(budget_max)
    if lo is None and hi is None:
        return None
    parsed = NoticeParsed.objects.filter(budget_amount__isnull=False)
    if lo is not None:
        parsed = parsed.filter(budget_amount__gte=lo)
    if hi is not None:
        parsed = parsed.filter(budget_amount__lte=hi)
    sid = (site_id or "").strip()
    if sid:
        parsed = parsed.filter(site_id=sid)
    publish_lo, publish_hi = _range_bound_strings(
        _parse_filter_ymd(publish_date_from),
        _parse_filter_ymd(publish_date_to),
    )
    if publish_lo:
        bound = _wall_clock_as_db_dt(publish_lo)
        if bound is not None:
            parsed = parsed.filter(publish_time__gte=bound)
    if publish_hi:
        bound = _wall_clock_as_db_dt(publish_hi)
        if bound is not None:
            parsed = parsed.filter(publish_time__lt=bound)
    return Q(pk__in=parsed.values("notice_raw_id"))


PROCUREMENT_MODE_ALIASES: dict[str, tuple[str, ...]] = {
    "竞价": ("竞价",),
    "反拍": ("反拍", "电子反拍"),
    "询比": ("询比",),
    "招标": ("招标", "公开招标", "邀请招标"),
}
# 与前端展示优先级一致：反拍优先于竞价；筛「竞价」时排除反拍
PROCUREMENT_MODE_EXCLUDE: dict[str, tuple[str, ...]] = {
    "竞价": ("反拍", "电子反拍"),
}


def _procurement_mode_text_q(aliases: tuple[str, ...]) -> Q:
    """notice_kind / procurement_mode / 标题任一包含别名。"""
    combined = Q()
    for alias in aliases:
        if not alias:
            continue
        combined |= Q(
            Exists(
                NoticeParsed.objects.filter(
                    notice_raw_id=OuterRef("pk"),
                    notice_kind__icontains=alias,
                )
            )
        )
        combined |= Q(
            Exists(
                NoticeParsed.objects.filter(
                    notice_raw_id=OuterRef("pk"),
                    procurement_mode__icontains=alias,
                )
            )
        )
        combined |= Q(title__icontains=alias)
    return combined


def _procurement_mode_filter_q(mode: str) -> Q:
    """按采购方式过滤：匹配 notice_kind / procurement_mode / 标题。

    「竞价」与「反拍」互斥：反拍公告常带「竞价」字样，筛竞价时需排除反拍。
    """
    key = str(mode or "").strip()
    if not key or key == "全部":
        return Q()
    aliases = PROCUREMENT_MODE_ALIASES.get(key) or (key,)
    combined = _procurement_mode_text_q(tuple(aliases))
    excludes = PROCUREMENT_MODE_EXCLUDE.get(key) or ()
    if excludes:
        combined &= ~_procurement_mode_text_q(tuple(excludes))
    return combined


def _parse_time_sort(sort: str) -> tuple[str, bool] | None:
    """解析截止/开始时间排序；返回 (end_time|start_time, descending)。"""
    key = str(sort or "").strip()
    if key in {"endTime", "end_time", "endAsc"}:
        return ("end_time", False)
    if key in {"-endTime", "-end_time", "endDesc"}:
        return ("end_time", True)
    if key in {"startTime", "start_time", "startAsc"}:
        return ("start_time", False)
    if key in {"-startTime", "-start_time", "startDesc"}:
        return ("start_time", True)
    return None


def _notice_page_window(page: int, page_size: int, total: int) -> tuple[int, int, int]:
    """把页码钳到有效范围，返回 (page, start, count)。"""
    page_size = max(int(page_size or 1), 1)
    total = max(int(total or 0), 0)
    if total <= 0:
        return 1, 0, 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(int(page or 1), 1), total_pages)
    start = (page - 1) * page_size
    count = min(page_size, total - start)
    return page, start, count


def _page_ids_by_parsed_time(
    qs,
    *,
    field: str,
    descending: bool,
    page: int,
    page_size: int,
    total: int | None = None,
) -> tuple[int, list[int]]:
    """借助 notice_parsed 时间索引取一页 id；后半段从尾部反查，避免超大 OFFSET。"""
    from django.db import connection

    field = "end_time" if field == "end_time" else "start_time"
    index = "idx_parsed_end_time" if field == "end_time" else "idx_parsed_start_time"
    if total is None:
        total = max(int(page or 1), 1) * max(int(page_size or 1), 1)
    page, start, count = _notice_page_window(page, page_size, total)
    if count <= 0:
        return page, []
    base = qs.order_by().values("id")
    sql, params = base.query.sql_with_params()
    if "WHERE" not in sql.upper():
        where_sql = "1=1"
        where_params: list = []
    else:
        where_sql = sql.split("WHERE", 1)[1]
        where_sql = where_sql.replace("`notice_raw`.", "r.").replace("notice_raw.", "r.")
        where_params = list(params)
    use_reverse = start > max(0, total - start - count)
    effective_desc = (not descending) if use_reverse else descending
    offset = (total - start - count) if use_reverse else start
    order = f"p.`{field}` {'DESC' if effective_desc else 'ASC'}"
    id_order = "DESC" if effective_desc else "ASC"
    full_sql = (
        f"SELECT p.notice_raw_id FROM notice_parsed p FORCE INDEX (`{index}`) "
        f"WHERE EXISTS (SELECT 1 FROM notice_raw r WHERE r.id = p.notice_raw_id AND ({where_sql})) "
        f"ORDER BY {order}, p.notice_raw_id {id_order} LIMIT %s OFFSET %s"
    )
    with connection.cursor() as cursor:
        cursor.execute(full_sql, where_params + [count, offset])
        ids = [int(row[0]) for row in cursor.fetchall()]
    if use_reverse:
        ids.reverse()
    return page, ids


def _fetch_publish_sorted_page(qs, *, page: int, page_size: int, total: int, sort: str = ""):
    """默认发布时间排序分页；靠近末页时反向 OFFSET，避免点「末页」扫几十万行。

    先只取 id 再回表，减轻中段深 OFFSET 拖宽行的成本（Portal/官网/后台共用）。
    """
    page, start, count = _notice_page_window(page, page_size, total)
    if count <= 0:
        return page, []
    key = str(sort or "").strip()
    descending = key not in {"publishTime", "publish_time", "publishAsc"}
    use_reverse = start > max(0, total - start - count)
    if use_reverse:
        rev_start = total - start - count
        if descending:
            id_qs = qs.order_by(F("publish_time").asc(nulls_first=True), "id")
        else:
            id_qs = qs.order_by(F("publish_time").desc(nulls_last=True), "-id")
        ids = list(id_qs.values_list("id", flat=True)[rev_start : rev_start + count])
        ids.reverse()
    else:
        ordered = _apply_notice_sort(qs, sort)
        ids = list(ordered.values_list("id", flat=True)[start : start + count])
    if not ids:
        return page, []
    fetched = {
        row.id: row
        for row in NoticeRaw.objects.filter(id__in=ids).only(*_LIST_RAW_ONLY)
    }
    return page, [fetched[i] for i in ids if i in fetched]


def _apply_notice_sort(qs, sort: str):
    """sort 字段：publishTime|endTime|startTime；前缀 '-' 表示倒序，无参为默认发布时间倒序。

    截止/开始时间排序请优先走 _page_ids_by_parsed_time；此处保留兼容路径。
    注意：调用方应先 COUNT 再排序，避免排序注解拖慢总数统计。
    """
    key = str(sort or "").strip()
    if key in {"publishTime", "publish_time", "publishAsc"}:
        return qs.order_by(F("publish_time").asc(nulls_last=True), "id")
    if key in {"-publishTime", "-publish_time", "publishDesc"}:
        return qs.order_by("-publish_time", "-id")

    parsed_sort = _parse_time_sort(key)
    if parsed_sort:
        field, descending = parsed_sort
        sq = NoticeParsed.objects.filter(notice_raw_id=OuterRef("pk")).values(field)[:1]
        alias = "_sort_end" if field == "end_time" else "_sort_start"
        qs = qs.annotate(**{alias: Subquery(sq)})
        order = F(alias).desc(nulls_last=True) if descending else F(alias).asc(nulls_last=True)
        return qs.order_by(order, "-id")

    return qs.order_by("-publish_time", "-id")


def query_crawled_notices(
    *,
    page: int = 1,
    page_size: int = 20,
    search: str = "",
    site_id: str = "",
    notice_kind: str = "",
    notice_kinds: list[str] | str | None = None,
    site_ids: list[str] | None = None,
    publish_date_from: str = "",
    publish_date_to: str = "",
    start_date_from: str = "",
    start_date_to: str = "",
    end_date_from: str = "",
    end_date_to: str = "",
    buyer_name: str = "",
    project_code: str = "",
    project_name: str = "",
    supplier_name: str = "",
    goods_name: str = "",
    region_name: str = "",
    progress: str = "",
    budget_min: str | int | float | None = None,
    budget_max: str | int | float | None = None,
    procurement_mode: str = "",
    sort: str = "",
    exclude_notice_kinds: list[str] | str | None = None,
) -> dict:
    """客户控制台和后台列表共用的抓取公告查询。

    site_ids:
      - None：不按站点白名单限制
      - []：无可见站点
      - [id, ...]：仅这些站点
    """
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 20), 1), 100)
    if site_ids is not None and not site_ids:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}
    if site_ids is not None and site_id and site_id not in site_ids:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}
    qs = _list_raw_qs()
    if site_ids is not None:
        qs = qs.filter(site_id__in=site_ids)
    if site_id:
        qs = qs.filter(site_id=site_id)

    buyer = (buyer_name or "").strip()
    code = (project_code or "").strip()
    pname = (project_name or "").strip()
    supplier = (supplier_name or "").strip()
    goods = (goods_name or "").strip()
    keyword = (search or "").strip()
    if not code:
        embedded = extract_gov_project_codes(search)
        if embedded:
            code = embedded[0]

    # 发布/开始/结束日先算好，下推到关键词物化，避免全表 LIKE
    day_q = _notice_day_filter_q(
        publish_from=publish_date_from,
        publish_to=publish_date_to,
        start_from=start_date_from,
        start_to=start_date_to,
        end_from=end_date_from,
        end_to=end_date_to,
    )
    keyword_scope = day_q
    if site_ids is not None:
        keyword_scope = (keyword_scope & Q(site_id__in=site_ids)) if keyword_scope is not None else Q(site_id__in=site_ids)
    if site_id:
        keyword_scope = (keyword_scope & Q(site_id=site_id)) if keyword_scope is not None else Q(site_id=site_id)

    # 日期/站点先收敛，再叠类型与关键词，避免类型兜底全表扫解析表
    if day_q is not None:
        qs = qs.filter(day_q)

    # 关键字先收敛到命中 id，再叠 noticeKinds/进度等，避免大结果集上相关子查询拖慢
    keyword_applied = False
    if keyword and not code:
        qs = qs.filter(_keyword_search_q(keyword, scope_q=keyword_scope))
        keyword_applied = True
    elif keyword and code and not extract_gov_project_codes(keyword):
        qs = qs.filter(_keyword_search_q(keyword, scope_q=keyword_scope))
        keyword_applied = True

    if isinstance(notice_kinds, list):
        kinds = _parse_notice_kinds(notice_kind, *notice_kinds)
    else:
        kinds = _parse_notice_kinds(notice_kind, notice_kinds or "")
    # 关键词收窄后可用 Exists；已选站点走半连接（见 _raw_ids_for_kinds），禁止大站相关子查询
    if kinds:
        qs = qs.filter(
            _raw_ids_for_kinds(
                kinds,
                site_id,
                prefer_exists=keyword_applied,
                scope_q=keyword_scope,
            )
        )
    if isinstance(exclude_notice_kinds, list):
        excluded = _parse_notice_kinds(*exclude_notice_kinds)
    else:
        excluded = _parse_notice_kinds(exclude_notice_kinds or "")
    if excluded:
        qs = qs.exclude(
            _raw_ids_for_kinds(
                excluded,
                site_id,
                prefer_exists=keyword_applied,
                scope_q=keyword_scope,
            )
        )
    mode = (procurement_mode or "").strip()
    if mode:
        qs = qs.filter(_procurement_mode_filter_q(mode))
    region = (region_name or "").strip()
    if region:
        qs = qs.filter(_region_filter_q(region))
    if buyer or code or pname or supplier or goods:
        field_q = _notice_field_filter_q(
            project_code=code,
            project_name=pname,
            buyer_name=buyer,
            supplier_name=supplier,
            goods_name=goods,
        )
        if field_q is not None:
            qs = qs.filter(field_q)
    progress_targets = _normalize_progress_targets(progress)
    # 商机大厅默认 ongoing+upcoming+ended：三类齐全时跳过进度 SQL（约等于非 unknown）
    if set(progress_targets) >= {"ongoing", "upcoming", "ended"}:
        progress_targets = []
    if progress_targets:
        now = timezone.now()
        progress_q = Q()
        for target in progress_targets:
            progress_q |= _progress_filter_q(target, now=now)
        qs = qs.filter(progress_q)
    budget_lo = _parse_budget_bound(budget_min)
    budget_hi = _parse_budget_bound(budget_max)
    budget_q = _budget_amount_filter_q(
        budget_min=budget_min,
        budget_max=budget_max,
        site_id=site_id,
        publish_date_from=publish_date_from,
        publish_date_to=publish_date_to,
    )
    if budget_q is not None:
        qs = qs.filter(budget_q)
    has_budget = budget_lo is not None or budget_hi is not None
    fast_page = _try_site_type_publish_page(
        page=page,
        page_size=page_size,
        site_id=site_id,
        site_ids=site_ids,
        kinds=kinds,
        publish_date_from=publish_date_from,
        publish_date_to=publish_date_to,
        sort=sort,
        blocked=bool(
            excluded
            or mode
            or region
            or buyer
            or code
            or pname
            or supplier
            or goods
            or keyword
            or progress_targets
            or has_budget
            or start_date_from
            or start_date_to
            or end_date_from
            or end_date_to
        ),
    )
    if fast_page is not None:
        rows = fast_page["rows"]
        parsed_map = _load_parsed_map([row.id for row in rows])
        items = _attach_result_tags(
            [_serialize_list_item(row, parsed_map.get(row.id)) for row in rows]
        )
        return {
            "items": items,
            "total": fast_page["total"],
            "page": fast_page["page"],
            "page_size": page_size,
            "project_code": code or "",
        }
    has_filter = bool(
        site_id
        or kinds
        or excluded
        or mode
        or region
        or day_q is not None
        or buyer
        or pname
        or supplier
        or goods
        or keyword
        or code
        or progress_targets
        or has_budget
        or (site_ids is not None)
    )
    # COUNT 不带排序注解，避免排序子查询拖慢 total
    if not has_filter:
        total = _cached_raw_total()
    else:
        cache_key = "|".join(
            [
                f"site:{site_id}",
                f"sites:{','.join(site_ids or [])}",
                f"kinds:{','.join(kinds)}",
                f"ex:{','.join(excluded)}",
                f"mode:{mode}",
                f"region:{region}",
                f"day:{publish_date_from}:{publish_date_to}",
                f"buyer:{buyer}",
                f"pname:{pname}",
                f"kw:{keyword}",
                f"code:{code}",
                f"prog:{','.join(progress_targets)}",
                f"budget:{budget_lo}:{budget_hi}",
            ]
        )
        total = _cached_filtered_total(cache_key, lambda: _count_unordered(qs))
    parsed_sort = _parse_time_sort(sort)
    if parsed_sort and total > 0:
        field, descending = parsed_sort
        page, ordered_ids = _page_ids_by_parsed_time(
            qs,
            field=field,
            descending=descending,
            page=page,
            page_size=page_size,
            total=total,
        )
        fetched = {
            row.id: row
            for row in NoticeRaw.objects.filter(id__in=ordered_ids).only(*_LIST_RAW_ONLY)
        }
        rows = [fetched[i] for i in ordered_ids if i in fetched]
    else:
        page, rows = _fetch_publish_sorted_page(
            qs, page=page, page_size=page_size, total=total, sort=sort
        )
    parsed_map = _load_parsed_map([row.id for row in rows])
    items = _attach_result_tags(
        [_serialize_list_item(row, parsed_map.get(row.id)) for row in rows]
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "project_code": code or "",
    }


@csrf_exempt
@require_http_methods(["GET"])
def notice_list(request):
    _, error = _require_permission(request, "notice.view")
    if error:
        return error

    try:
        page = max(int(request.GET.get("page") or 1), 1)
    except ValueError:
        page = 1
    try:
        page_size = min(max(int(request.GET.get("pageSize") or 20), 1), 100)
    except ValueError:
        page_size = 20

    site_id = (request.GET.get("siteId") or "").strip()
    parse_status = (request.GET.get("parseStatus") or "").strip()
    notice_kinds = _parse_notice_kinds(
        request.GET.get("noticeKinds") or request.GET.get("notice_kinds") or "",
        request.GET.get("noticeKind") or "",
    )
    progress = (request.GET.get("progress") or "").strip().lower()
    procurement_mode = (request.GET.get("procurementMode") or request.GET.get("procurement_mode") or "").strip()
    budget_min = (request.GET.get("budgetMin") or request.GET.get("budget_min") or "").strip()
    budget_max = (request.GET.get("budgetMax") or request.GET.get("budget_max") or "").strip()
    search = (request.GET.get("search") or "").strip()
    project_code = (request.GET.get("projectCode") or "").strip()
    project_name = (request.GET.get("projectName") or "").strip()
    buyer_name = (request.GET.get("buyerName") or "").strip()
    supplier_name = (request.GET.get("supplierName") or "").strip()
    goods_name = (request.GET.get("goodsName") or "").strip()
    region_name = (request.GET.get("regionName") or request.GET.get("region") or "").strip()
    publish_from = (request.GET.get("publishDateFrom") or request.GET.get("publish_date_from") or "").strip()
    publish_to = (request.GET.get("publishDateTo") or request.GET.get("publish_date_to") or "").strip()
    start_from = (request.GET.get("startDateFrom") or request.GET.get("start_date_from") or "").strip()
    start_to = (request.GET.get("startDateTo") or request.GET.get("start_date_to") or "").strip()
    end_from = (request.GET.get("endDateFrom") or request.GET.get("end_date_from") or "").strip()
    end_to = (request.GET.get("endDateTo") or request.GET.get("end_date_to") or "").strip()
    now = timezone.now()

    try:
        qs = _list_raw_qs()
        # 站点筛选稍后施加，便于「进行中/未开始」先汇总各平台数量
        if parse_status:
            qs = qs.filter(parse_status=parse_status)
        if region_name:
            qs = qs.filter(_region_filter_q(region_name))
        day_q = _notice_day_filter_q(
            publish_from=publish_from,
            publish_to=publish_to,
            start_from=start_from,
            start_to=start_to,
            end_from=end_from,
            end_to=end_to,
        )
        # 日期先收敛，再叠类型；COUNT 前不加 ORDER BY
        if day_q is not None:
            qs = qs.filter(day_q)
        kind_scope = day_q
        if search:
            qs = qs.filter(_keyword_search_q(search, scope_q=day_q))

        progress_targets = _normalize_progress_targets(progress)
        # 商机大厅默认三类齐全时跳过进度 SQL
        if set(progress_targets) >= {"ongoing", "upcoming", "ended"}:
            progress_targets = []
        progress_target = progress_targets[0] if len(progress_targets) == 1 else None
        # 需要分平台计数时不能先按 site 收窄；否则点「采购平台」可先收窄再筛类型
        need_site_breakdown = progress_target in {"ongoing", "upcoming"}
        if site_id and not need_site_breakdown:
            qs = qs.filter(site_id=site_id)
            kind_scope = (kind_scope & Q(site_id=site_id)) if kind_scope is not None else Q(site_id=site_id)

        if notice_kinds:
            qs = qs.filter(
                _raw_ids_for_kinds(
                    notice_kinds,
                    site_id if (site_id and not need_site_breakdown) else "",
                    prefer_exists=bool(search),
                    scope_q=kind_scope,
                )
            )
        if procurement_mode:
            qs = qs.filter(_procurement_mode_filter_q(procurement_mode))
        field_q = _notice_field_filter_q(
            project_code=project_code,
            project_name=project_name,
            buyer_name=buyer_name,
            supplier_name=supplier_name,
            goods_name=goods_name,
        )
        if field_q is not None:
            qs = qs.filter(field_q)

        if progress_targets:
            progress_q = Q()
            for target in progress_targets:
                progress_q |= _progress_filter_q(target, now=now)
            qs = qs.filter(progress_q)

        budget_lo = _parse_budget_bound(budget_min)
        budget_hi = _parse_budget_bound(budget_max)
        budget_q = _budget_amount_filter_q(
            budget_min=budget_min,
            budget_max=budget_max,
            site_id=site_id,
            publish_date_from=publish_from,
            publish_date_to=publish_to,
        )
        if budget_q is not None:
            qs = qs.filter(budget_q)

        site_counts: list[dict[str, Any]] = []
        if need_site_breakdown:
            # 进度随时间变化，短缓存即可
            counts_key = (
                "site_counts:"
                f"{progress_target}:{parse_status}:{region_name}:{search}:"
                f"{','.join(notice_kinds)}:{project_code}:{project_name}:{buyer_name}:"
                f"{supplier_name}:{goods_name}:{publish_from}:{publish_to}:"
                f"{start_from}:{start_to}:{end_from}:{end_to}:"
                f"{procurement_mode}:{budget_min}:{budget_max}"
            )
            now_mono = time.monotonic()
            hit = _site_counts_cache.get(counts_key)
            if hit and hit[0] > now_mono:
                site_counts = hit[1]
            else:
                site_counts = _site_count_breakdown(qs)
                _site_counts_cache[counts_key] = (now_mono + _FILTERED_COUNT_TTL_SEC, site_counts)
                if len(_site_counts_cache) > 64:
                    alive = {k: v for k, v in _site_counts_cache.items() if v[0] > now_mono}
                    _site_counts_cache.clear()
                    _site_counts_cache.update(alive)

        if site_id and need_site_breakdown:
            qs = qs.filter(site_id=site_id)

        has_budget = budget_lo is not None or budget_hi is not None
        has_filter = bool(
            site_id
            or parse_status
            or region_name
            or search
            or notice_kinds
            or procurement_mode
            or field_q is not None
            or day_q is not None
            or progress_targets
            or has_budget
        )
        # 无筛选 / 常见轻量筛（日期、站点、类型）短缓存 COUNT，避免重复慢聚合
        light_only = (
            day_q is not None or site_id or notice_kinds
        ) and not (
            parse_status
            or region_name
            or search
            or field_q is not None
            or progress_targets
            or procurement_mode
            or has_budget
        )
        if not has_filter:
            total = _cached_raw_total()
        elif light_only:
            kinds_key = ",".join(notice_kinds) if notice_kinds else ""
            total = _cached_filtered_total(
                f"list:{site_id}:{kinds_key}:{publish_from}:{publish_to}:{start_from}:{start_to}:{end_from}:{end_to}",
                lambda: _count_unordered(qs),
            )
        elif progress_target in {"ongoing", "upcoming"} and site_counts and not site_id:
            total = sum(int(item.get("count") or 0) for item in site_counts)
        else:
            total = _count_unordered(qs)
        # 取页数据时再排序；后半段/末页走反向 OFFSET，避免深分页扫全表
        page, page_rows = _fetch_publish_sorted_page(
            qs, page=page, page_size=page_size, total=total, sort="-publishTime"
        )
        parsed_map = _load_parsed_map([r.id for r in page_rows])
        items = _attach_result_tags(
            _attach_sibling_kinds(
                [_serialize_list_item(r, parsed_map.get(r.id), now=now) for r in page_rows]
            )
        )

        sites_payload = [
            {"id": item["siteId"], "label": item["label"]}
            for item in list_enabled_sites()
        ] or [
            {"id": key, "label": label}
            for key, label in SITE_LABELS.items()
        ]
        if site_counts:
            count_map = {item["id"]: item["count"] for item in site_counts}
            sites_payload = [
                {**site, "count": int(count_map.get(site["id"], 0))}
                for site in sites_payload
            ]

        return JsonResponse(
            {
                "items": items,
                "total": total,
                "page": page,
                "pageSize": page_size,
                "sites": sites_payload,
                "siteCounts": site_counts,
                "noticeKinds": _notice_kind_options(site_id),
                "regionNames": _region_options(site_id),
            }
        )
    except ProgrammingError:
        return _tables_missing_response()


@csrf_exempt
@require_http_methods(["GET"])
def notice_detail(request, notice_id: int):
    _, error = _require_permission(request, "notice.view")
    if error:
        # 标签修正页也可查看公告详情
        _, tag_error = _require_permission(request, "notice.tag.view")
        if tag_error:
            return error
    try:
        raw = NoticeRaw.objects.filter(id=notice_id).first()
        if not raw:
            return JsonResponse({"detail": "公告不存在"}, status=404)
        parsed = NoticeParsed.objects.filter(notice_raw_id=raw.id).first()
        goods = list(
            NoticeGoods.objects.filter(notice_raw_id=raw.id).order_by("line_no", "id")
        )
        return JsonResponse(_serialize_detail(raw, parsed, goods))
    except ProgrammingError:
        return JsonResponse({"detail": "公告表尚未创建"}, status=503)
