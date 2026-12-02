import { useCallback, useEffect, useState, type ReactNode } from "react";
import { FileText, Search, X } from "lucide-react";
import { backendApiUrl } from "./apiConfig";
import { DateTimeField } from "./DateTimeField";
import { AuthExpiredError } from "./db";
import { CopyableLine, Pagination } from "./listUi";
import {
  fetchNoticeDetail,
  NoticeDetailModal,
  type NoticeDetail,
  type NoticeListItem,
} from "./NoticeDetailModal";
export type { NoticeDetail, NoticeListItem };

type HallTabId = "opportunity" | "result" | "intent";

type NoticeQuery = {
  hallTab: HallTabId;
  search: string;
  projectCode: string;
  projectName: string;
  buyerName: string;
  supplierName: string;
  goodsName: string;
  siteId: string;
  procurementMode: string;
  resultKind: string;
  regionName: string;
  parseStatus: string;
  progress: string;
  budgetRange: string;
  publishDateFrom: string;
  publishDateTo: string;
  startDateFrom: string;
  startDateTo: string;
  endDateFrom: string;
  endDateTo: string;
};

type ChipOption = { value: string; label: string };

const HALL_TABS: Array<{
  id: HallTabId;
  label: string;
  noticeKinds: string;
  progressDefault: string;
  kindLabel: string;
  kindChips: ChipOption[] | null;
  kindMode: "procurementMode" | "resultKind" | "";
}> = [
  {
    id: "opportunity",
    label: "商机大厅",
    noticeKinds: "采购公告,竞价公告,询比公告,更正公告,单一来源公示,竞价项目",
    progressDefault: "ongoing,upcoming,ended",
    kindLabel: "采购方式",
    kindChips: [
      { value: "", label: "全部" },
      { value: "竞价", label: "竞价" },
      { value: "反拍", label: "反拍" },
      { value: "询比", label: "询比" },
      { value: "招标", label: "招标" },
    ],
    kindMode: "procurementMode",
  },
  {
    id: "result",
    label: "公告大厅",
    noticeKinds: "成交公告,成交结果公告,结果公告,失败公告,终止公告,废标公告",
    progressDefault: "",
    kindLabel: "公告类型",
    kindChips: [
      { value: "", label: "全部" },
      { value: "成交", label: "成交" },
      { value: "失败", label: "失败" },
    ],
    kindMode: "resultKind",
  },
  {
    id: "intent",
    label: "采购意向",
    noticeKinds: "意向公开",
    progressDefault: "",
    kindLabel: "",
    kindChips: null,
    kindMode: "",
  },
];

const RESULT_KIND_MAP: Record<string, string> = {
  成交: "成交公告,成交结果公告,结果公告",
  失败: "失败公告,终止公告,废标公告",
};

const PROGRESS_CHIPS: ChipOption[] = [
  { value: "", label: "全部" },
  { value: "upcoming", label: "未开始" },
  { value: "ongoing", label: "进行中" },
  { value: "ended", label: "已结束" },
];

const BUDGET_CHIPS: ChipOption[] = [
  { value: "", label: "全部" },
  { value: "0-50000", label: "5万以下" },
  { value: "50000-100000", label: "5-10万" },
  { value: "100000-500000", label: "10-50万" },
  { value: "500000-", label: "50万以上" },
];

function formatYmd(date: Date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function monthsAgoYmd(months: number) {
  const date = new Date();
  date.setHours(0, 0, 0, 0);
  date.setMonth(date.getMonth() - months);
  return formatYmd(date);
}

function defaultPublishFrom() {
  // 默认近一个月
  return monthsAgoYmd(1);
}

function publishLookbackFloorYmd() {
  // 最多查询近半年
  return monthsAgoYmd(6);
}

function clampPublishDateFrom(value: string) {
  const floor = publishLookbackFloorYmd();
  const raw = (value || "").trim() || defaultPublishFrom();
  return raw < floor ? floor : raw;
}

const EMPTY_NOTICE_QUERY: NoticeQuery = {
  hallTab: "opportunity",
  search: "",
  projectCode: "",
  projectName: "",
  buyerName: "",
  supplierName: "",
  goodsName: "",
  siteId: "",
  procurementMode: "",
  resultKind: "",
  regionName: "",
  parseStatus: "",
  progress: "",
  budgetRange: "",
  // 默认近 30 天，避免无日期条件扫全表
  publishDateFrom: defaultPublishFrom(),
  publishDateTo: "",
  startDateFrom: "",
  startDateTo: "",
  endDateFrom: "",
  endDateTo: "",
};

function currentHallTab(hallTab: HallTabId) {
  return HALL_TABS.find((tab) => tab.id === hallTab) || HALL_TABS[0];
}

function resolveNoticeKinds(filters: NoticeQuery) {
  const tab = currentHallTab(filters.hallTab);
  if (tab.kindMode === "resultKind" && filters.resultKind && RESULT_KIND_MAP[filters.resultKind]) {
    return RESULT_KIND_MAP[filters.resultKind];
  }
  return tab.noticeKinds;
}

function resolveProgress(filters: NoticeQuery) {
  const tab = currentHallTab(filters.hallTab);
  if (filters.progress) return filters.progress;
  return tab.progressDefault;
}

function NoticeClearable({
  value,
  onClear,
  clearLabel,
  variant = "input",
  children,
}: {
  value: string;
  onClear: () => void;
  clearLabel: string;
  variant?: "input" | "select";
  children: ReactNode;
}) {
  const hasValue = Boolean(value);
  return (
    <div className={`notice-clearable${hasValue ? " has-value" : ""}${variant === "select" ? " is-select" : ""}`}>
      {children}
      {hasValue ? (
        <button
          type="button"
          className="notice-field-clear"
          aria-label={clearLabel}
          title={clearLabel}
          onClick={(event) => {
            event.preventDefault();
            event.stopPropagation();
            onClear();
          }}
        >
          <X size={14} />
        </button>
      ) : null}
    </div>
  );
}

type SiteOption = { id: string; label: string; count?: number };

type NoticeListResponse = {
  items: NoticeListItem[];
  total: number;
  page: number;
  pageSize: number;
  sites?: SiteOption[];
  siteCounts?: SiteOption[];
  noticeKinds?: string[];
  regionNames?: string[];
  detail?: string;
};

function money(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return "—";
  return new Intl.NumberFormat("zh-CN", {
    style: "currency",
    currency: "CNY",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(value);
}

function text(value: string | number | null | undefined) {
  if (value == null || value === "") return "—";
  return String(value);
}

const ORG_TAG_TONES: Record<string, string> = {
  幼儿园: "mint",
  小学: "mint",
  中学: "mint",
  大专: "mint",
  大学: "mint",
  教育: "teal",
  医疗卫生: "rose",
  公安系统: "navy",
  司法: "indigo",
  财税: "amber",
  公共资源: "cyan",
  文化: "purple",
  科研: "violet",
  交通: "sky",
  住建: "orange",
  农业: "lime",
  民政: "pink",
  应急: "red",
  群团: "fuchsia",
  机关: "slate",
  其他: "gray",
};

const NATURE_TAG_TONES: Record<string, string> = {
  政府: "blue",
  事业单位: "green",
  国企: "orange",
  央企: "red",
  其他: "gray",
};

function orgTagTone(label: string | null | undefined) {
  const name = (label || "").trim();
  return ORG_TAG_TONES[name] || "gray";
}

function natureTagTone(label: string | null | undefined) {
  const name = (label || "").trim();
  return NATURE_TAG_TONES[name] || "gray";
}

function dealKindTagTone(label: string | null | undefined) {
  const name = (label || "").trim();
  if (name === "商品") return "deal-goods";
  if (name === "服务") return "deal-service";
  if (name === "工程") return "deal-engineering";
  if (name === "未识别") return "deal-unknown";
  return "gray";
}

async function fetchNotices(params: URLSearchParams): Promise<NoticeListResponse> {
  const response = await fetch(backendApiUrl(`/api/notices/?${params.toString()}`), {
    credentials: "include",
  });
  if (response.status === 401) throw new AuthExpiredError();
  const data = (await response.json()) as NoticeListResponse;
  if (!response.ok && response.status !== 503) {
    throw new Error(data.detail || "加载公告失败");
  }
  return data;
}

export function Notices({
  onNotice,
}: {
  onNotice: (notice: { type: "success" | "error"; message: string }) => void;
}) {
  const [draft, setDraft] = useState<NoticeQuery>(EMPTY_NOTICE_QUERY);
  const [request, setRequest] = useState({ filters: EMPTY_NOTICE_QUERY, page: 1, nonce: 0 });
  const [pageSize, setPageSizeState] = useState(20);
  const setPageSize = (next: number) => {
    setPageSizeState(next);
    setRequest((prev) => ({ ...prev, page: 1, nonce: Date.now() }));
  };
  const [total, setTotal] = useState(0);
  const [items, setItems] = useState<NoticeListItem[]>([]);
  const [sites, setSites] = useState<SiteOption[]>([]);
  const [siteCountsTotal, setSiteCountsTotal] = useState<number | null>(null);
  const [regionNames, setRegionNames] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [detail, setDetail] = useState<NoticeDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const page = request.page;
  const activeHallTab = currentHallTab(draft.hallTab);
  const patchDraft = useCallback((patch: Partial<NoticeQuery>) => {
    setDraft((prev) => ({ ...prev, ...patch }));
  }, []);

  const applyQuery = useCallback((filters: NoticeQuery, nextPage = 1) => {
    setDraft(filters);
    setRequest({ filters, page: nextPage, nonce: Date.now() });
  }, []);

  const runQuery = useCallback(() => {
    const publishDateFrom = clampPublishDateFrom(draft.publishDateFrom);
    const next = { ...draft, publishDateFrom };
    if (next.publishDateTo && next.publishDateTo < publishDateFrom) {
      next.publishDateTo = publishDateFrom;
    }
    applyQuery(next, 1);
  }, [applyQuery, draft]);

  const clearFilters = useCallback(() => {
    applyQuery({ ...EMPTY_NOTICE_QUERY, hallTab: draft.hallTab }, 1);
  }, [applyQuery, draft.hallTab]);

  const switchHallTab = useCallback(
    (hallTab: HallTabId) => {
      if (hallTab === draft.hallTab) return;
      applyQuery(
        {
          ...draft,
          hallTab,
          progress: "",
          procurementMode: "",
          resultKind: "",
          siteId: "",
        },
        1,
      );
    },
    [applyQuery, draft],
  );

  const applyChip = useCallback(
    (patch: Partial<NoticeQuery>) => {
      applyQuery({ ...draft, ...patch }, 1);
    },
    [applyQuery, draft],
  );

  const load = useCallback(async () => {
    const filters = request.filters;
    setLoading(true);
    try {
      const params = new URLSearchParams({
        page: String(request.page),
        pageSize: String(pageSize),
      });
      if (filters.search.trim()) params.set("search", filters.search.trim());
      if (filters.projectCode.trim()) params.set("projectCode", filters.projectCode.trim());
      if (filters.projectName.trim()) params.set("projectName", filters.projectName.trim());
      if (filters.buyerName.trim()) params.set("buyerName", filters.buyerName.trim());
      if (filters.supplierName.trim()) params.set("supplierName", filters.supplierName.trim());
      if (filters.goodsName.trim()) params.set("goodsName", filters.goodsName.trim());
      if (filters.siteId) params.set("siteId", filters.siteId);
      const noticeKinds = resolveNoticeKinds(filters);
      if (noticeKinds) params.set("noticeKinds", noticeKinds);
      if (filters.hallTab === "opportunity" && filters.procurementMode) {
        params.set("procurementMode", filters.procurementMode);
      }
      if (filters.regionName) params.set("regionName", filters.regionName);
      if (filters.parseStatus) params.set("parseStatus", filters.parseStatus);
      const progress = resolveProgress(filters);
      if (progress) params.set("progress", progress);
      if (filters.budgetRange) {
        const [min, max = ""] = String(filters.budgetRange).split("-");
        if (min) params.set("budgetMin", min);
        if (max) params.set("budgetMax", max);
      }
      if (filters.publishDateFrom) params.set("publishDateFrom", filters.publishDateFrom);
      if (filters.publishDateTo) params.set("publishDateTo", filters.publishDateTo);
      if (filters.startDateFrom) params.set("startDateFrom", filters.startDateFrom);
      if (filters.startDateTo) params.set("startDateTo", filters.startDateTo);
      if (filters.endDateFrom) params.set("endDateFrom", filters.endDateFrom);
      if (filters.endDateTo) params.set("endDateTo", filters.endDateTo);
      const data = await fetchNotices(params);
      setItems(data.items || []);
      setTotal(data.total || 0);
      if (data.sites?.length) {
        setSites(data.sites);
      } else if (data.siteCounts?.length) {
        setSites(data.siteCounts);
      }
      const counts = data.siteCounts?.length
        ? data.siteCounts
        : (data.sites || []).filter((site) => typeof site.count === "number");
      if (counts.length > 0 && (filters.progress === "ongoing" || filters.progress === "upcoming")) {
        setSiteCountsTotal(counts.reduce((sum, site) => sum + (site.count || 0), 0));
      } else {
        setSiteCountsTotal(null);
      }
      const regions = data.regionNames || [];
      setRegionNames(regions);
      const regionInvalid = Boolean(filters.regionName) && (regions.length === 0 || !regions.includes(filters.regionName));
      if (regionInvalid) {
        const cleaned = {
          ...filters,
          regionName: "",
        };
        setDraft(cleaned);
        setRequest((prev) => ({ ...prev, filters: cleaned }));
      }
      if (data.detail && data.total === 0) {
        onNotice({ type: "error", message: data.detail });
      }
    } catch (error) {
      if (error instanceof AuthExpiredError) return;
      onNotice({ type: "error", message: error instanceof Error ? error.message : "加载失败" });
    } finally {
      setLoading(false);
    }
  }, [onNotice, pageSize, request]);

  useEffect(() => {
    void load();
  }, [load]);

  async function openDetail(id: number) {
    setDetailLoading(true);
    try {
      const data = await fetchNoticeDetail(id);
      setDetail(data);
    } catch (error) {
      if (error instanceof AuthExpiredError) return;
      onNotice({ type: "error", message: error instanceof Error ? error.message : "加载详情失败" });
    } finally {
      setDetailLoading(false);
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  return (
    <div className="stack">
      <div className="panel">
        <div className="page-toolbar">
          <div className="page-toolbar-tabs">
            <div className="segmented" role="tablist" aria-label="商机页签">
              {HALL_TABS.map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  className={draft.hallTab === tab.id ? "active" : ""}
                  onClick={() => switchHallTab(tab.id)}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>
        </div>
        <div className="notice-filters">
          <div className="notice-chip-filters">
            <div className="notice-chip-row">
              <span className="notice-chip-label">采购平台</span>
              <div className="notice-chip-list">
                <button
                  type="button"
                  className={`notice-chip${!draft.siteId ? " active" : ""}`}
                  onClick={() => applyChip({ siteId: "", regionName: "" })}
                >
                  全部{siteCountsTotal != null ? ` ${siteCountsTotal}` : ""}
                </button>
                {sites.map((site) => (
                  <button
                    key={site.id}
                    type="button"
                    className={`notice-chip${draft.siteId === site.id ? " active" : ""}`}
                    onClick={() => applyChip({ siteId: site.id, regionName: "" })}
                  >
                    {site.label}
                    {typeof site.count === "number" ? ` ${site.count}` : ""}
                  </button>
                ))}
              </div>
            </div>
            {activeHallTab.kindChips ? (
              <div className="notice-chip-row">
                <span className="notice-chip-label">{activeHallTab.kindLabel}</span>
                <div className="notice-chip-list">
                  {activeHallTab.kindChips.map((chip) => {
                    const active =
                      activeHallTab.kindMode === "procurementMode"
                        ? draft.procurementMode === chip.value
                        : draft.resultKind === chip.value;
                    return (
                      <button
                        key={`${activeHallTab.kindMode}-${chip.value || "all"}`}
                        type="button"
                        className={`notice-chip${active ? " active" : ""}`}
                        onClick={() =>
                          applyChip(
                            activeHallTab.kindMode === "procurementMode"
                              ? { procurementMode: chip.value }
                              : { resultKind: chip.value },
                          )
                        }
                      >
                        {chip.label}
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : null}
            {draft.hallTab === "opportunity" ? (
              <div className="notice-chip-row">
                <span className="notice-chip-label">状态</span>
                <div className="notice-chip-list">
                  {PROGRESS_CHIPS.map((chip) => (
                    <button
                      key={chip.value || "all"}
                      type="button"
                      className={`notice-chip${draft.progress === chip.value ? " active" : ""}`}
                      onClick={() => applyChip({ progress: chip.value })}
                    >
                      {chip.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : null}
            <div className="notice-chip-row">
              <span className="notice-chip-label">采购预算</span>
              <div className="notice-chip-list">
                {BUDGET_CHIPS.map((chip) => (
                  <button
                    key={chip.value || "all"}
                    type="button"
                    className={`notice-chip${draft.budgetRange === chip.value ? " active" : ""}`}
                    onClick={() => applyChip({ budgetRange: chip.value })}
                  >
                    {chip.label}
                  </button>
                ))}
              </div>
            </div>
          </div>
          <div className="notice-filters-row notice-filters-selects">
            <label className="orders-filter-field">
              <span>区域</span>
              <NoticeClearable value={draft.regionName} clearLabel="清空区域" variant="select" onClear={() => patchDraft({ regionName: "" })}>
                <select value={draft.regionName} onChange={(event) => patchDraft({ regionName: event.target.value })}>
                  <option value="">全部区域</option>
                  {regionNames.map((region) => (
                    <option key={region} value={region}>
                      {region}
                    </option>
                  ))}
                </select>
              </NoticeClearable>
            </label>
            <label className="orders-filter-field notice-date-range-field">
              <span>发布日期（默认近1个月，最多半年）</span>
              <div className="notice-date-range-inputs">
                <NoticeClearable
                  value={draft.publishDateFrom}
                  clearLabel="清空发布开始日期"
                  onClear={() => patchDraft({ publishDateFrom: defaultPublishFrom() })}
                >
                  <DateTimeField
                    mode="date"
                    format="iso"
                    value={draft.publishDateFrom}
                    onChange={(value) => patchDraft({ publishDateFrom: clampPublishDateFrom(value) })}
                    placeholder="开始日期"
                    ariaLabel="发布开始日期"
                  />
                </NoticeClearable>
                <span className="notice-date-range-sep">至</span>
                <NoticeClearable value={draft.publishDateTo} clearLabel="清空发布结束日期" onClear={() => patchDraft({ publishDateTo: "" })}>
                  <DateTimeField
                    mode="date"
                    format="iso"
                    value={draft.publishDateTo}
                    onChange={(value) => patchDraft({ publishDateTo: value })}
                    placeholder="结束日期"
                    ariaLabel="发布结束日期"
                  />
                </NoticeClearable>
              </div>
            </label>
          </div>
          <div className="notice-filters-row notice-filters-texts">
            <label className="orders-filter-field">
              <span>项目编号</span>
              <NoticeClearable value={draft.projectCode} clearLabel="清空项目编号" onClear={() => patchDraft({ projectCode: "" })}>
                <input
                  value={draft.projectCode}
                  onChange={(event) => patchDraft({ projectCode: event.target.value })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") runQuery();
                  }}
                  placeholder="项目编号"
                />
              </NoticeClearable>
            </label>
            <label className="orders-filter-field">
              <span>项目名称</span>
              <NoticeClearable value={draft.projectName} clearLabel="清空项目名称" onClear={() => patchDraft({ projectName: "" })}>
                <input
                  value={draft.projectName}
                  onChange={(event) => patchDraft({ projectName: event.target.value })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") runQuery();
                  }}
                  placeholder="项目名称"
                />
              </NoticeClearable>
            </label>
            <label className="orders-filter-field">
              <span>采购单位</span>
              <NoticeClearable value={draft.buyerName} clearLabel="清空采购单位" onClear={() => patchDraft({ buyerName: "" })}>
                <input
                  value={draft.buyerName}
                  onChange={(event) => patchDraft({ buyerName: event.target.value })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") runQuery();
                  }}
                  placeholder="采购单位"
                />
              </NoticeClearable>
            </label>
            <label className="orders-filter-field">
              <span>供应商名称</span>
              <NoticeClearable value={draft.supplierName} clearLabel="清空供应商名称" onClear={() => patchDraft({ supplierName: "" })}>
                <input
                  value={draft.supplierName}
                  onChange={(event) => patchDraft({ supplierName: event.target.value })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") runQuery();
                  }}
                  placeholder="供应商名称"
                />
              </NoticeClearable>
            </label>
            <label className="orders-filter-field">
              <span>商品名称</span>
              <NoticeClearable value={draft.goodsName} clearLabel="清空商品名称" onClear={() => patchDraft({ goodsName: "" })}>
                <input
                  value={draft.goodsName}
                  onChange={(event) => patchDraft({ goodsName: event.target.value })}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") runQuery();
                  }}
                  placeholder="商品名称"
                />
              </NoticeClearable>
            </label>
          </div>
          <div className="notice-filters-actions">
            <button className="ghost" type="button" onClick={clearFilters} disabled={loading}>
              清除
            </button>
            <button className="primary" type="button" onClick={runQuery} disabled={loading}>
              <Search size={15} />
              查询
            </button>
          </div>
        </div>
        <div className="table">
          <div className="table-row notice-table head">
            <span>公告名称/编号</span>
            <span>站点/区域</span>
            <span>采购单位</span>
            <span>成交供应商</span>
            <span>金额</span>
            <span>种类/方式</span>
            <span>时间</span>
            <span>进度/解析</span>
            <span>操作</span>
          </div>
          {loading && items.length === 0 && (
            <div className="empty-hint">加载中…</div>
          )}
          {!loading && items.length === 0 && (
            <div className="empty-hint">暂无公告数据，请先运行 notice_crawler 抓取。</div>
          )}
          {items.map((item) => {
            const displayName = item.title || "";
            const displayCode = item.projectCode || item.noticeKey || "";
            return (
              <div className="table-row notice-table" key={item.id}>
                <span className="notice-main-cell">
                  <CopyableLine text={displayName} label="公告名称">
                    <strong>{text(displayName)}</strong>
                  </CopyableLine>
                  {displayCode ? (
                    <CopyableLine
                      text={displayCode}
                      label="项目编号"
                      className="is-secondary"
                      onOpen={
                        item.projectCode
                          ? () => {
                              applyQuery(
                                {
                                  ...EMPTY_NOTICE_QUERY,
                                  hallTab: draft.hallTab,
                                  projectCode: item.projectCode || "",
                                },
                                1,
                              );
                            }
                          : undefined
                      }
                    >
                      <em>{displayCode}</em>
                    </CopyableLine>
                  ) : (
                    <em>—</em>
                  )}
                  {(item.tagContent || item.tagDealKind || item.tagOrgType || item.tagNature || item.tagProvince || item.tagCity || item.tagDistrict) && (
                    <span className="notice-list-tags">
                      {item.tagContent ? (
                        <span className="notice-list-tag tone-content">{item.tagContent}</span>
                      ) : null}
                      {item.tagDealKind ? (
                        <span className={`notice-list-tag tone-${dealKindTagTone(item.tagDealKind)}`}>{item.tagDealKind}</span>
                      ) : null}
                      {item.tagOrgType ? (
                        <span className={`notice-list-tag tone-${orgTagTone(item.tagOrgType)}`}>{item.tagOrgType}</span>
                      ) : null}
                      {item.tagNature ? (
                        <span className={`notice-list-tag tone-${natureTagTone(item.tagNature)}`}>{item.tagNature}</span>
                      ) : null}
                      {item.tagProvince ? (
                        <span className="notice-list-tag tone-region-province">{item.tagProvince}</span>
                      ) : null}
                      {item.tagCity ? (
                        <span className="notice-list-tag tone-region-city">{item.tagCity}</span>
                      ) : null}
                      {item.tagDistrict ? (
                        <span className="notice-list-tag tone-region-district">{item.tagDistrict}</span>
                      ) : null}
                    </span>
                  )}
                </span>
                <span>
                  {text(item.siteLabel)}
                  <em>{text(item.regionName)}</em>
                </span>
                <span>{text(item.buyerName)}</span>
                <span>{text(item.dealSupplier)}</span>
                <span>
                  <strong>{money(item.dealAmount)}</strong>
                  <em>预算 {money(item.budgetAmount)}</em>
                </span>
                <span>
                  {text(item.noticeKind)}
                  <em>{text(item.procurementMode)}</em>
                  {(item.siblingKinds || []).length > 0 && (
                    <em className="notice-sibling-kinds">
                      另有 {(item.siblingKinds || []).join("、")}
                    </em>
                  )}
                </span>
                <span className="notice-times">
                  <em>发布 {text(item.publishTime)}</em>
                  <em>开始 {text(item.startTime)}</em>
                  <em>结束 {text(item.endTime)}</em>
                  <em>采集 {text(item.crawledAt)}</em>
                </span>
                <span>
                  <strong className={`notice-progress notice-progress-${item.progressStatus || "unknown"}`}>
                    {text(item.progressLabel || "未知")}
                  </strong>
                  <em>{text(item.parseStatus)}</em>
                </span>
                <span>
                  <button className="copy-link" onClick={() => void openDetail(item.id)} disabled={detailLoading}>
                    <FileText size={14} />
                    详情
                  </button>
                </span>
              </div>
            );
          })}
        </div>
        <Pagination
          page={page}
          totalPages={totalPages}
          total={total}
          pageSize={pageSize}
          onPageChange={(next) => setRequest((prev) => ({ ...prev, page: next, nonce: Date.now() }))}
          onPageSizeChange={setPageSize}
        />
      </div>

      {detail && (
        <NoticeDetailModal
          detail={detail}
          loading={detailLoading}
          onClose={() => setDetail(null)}
          onSelectRelated={(id) => void openDetail(id)}
        />
      )}
    </div>
  );
}
