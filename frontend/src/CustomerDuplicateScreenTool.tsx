import { useEffect, useRef, useState } from "react";
import { ArrowLeft, Download, Plus, Upload, X } from "lucide-react";
import { backendApiUrl } from "./apiConfig";
import { AuthExpiredError } from "./db";
import { Pagination } from "./listUi";

type NoticeFn = (notice: { type: "success" | "error"; message: string }) => void;

const DEFAULT_PLATFORMS = ["泉E采", "青慧采", "齐鲁云采", "政采云", "公采云", "国铁", "美云销", "渠道", "直客", "其他"];

type JobItem = {
  id: number;
  status: string;
  title?: string;
  platform?: string;
  createdBy: string;
  inputName: string;
  resultName: string;
  stats: { inputRows?: number; matchedRows?: number; servedMerchantCount?: number };
  errorMessage: string;
  async?: boolean;
  mode?: string;
  createdAt: string;
  finishedAt: string;
  downloadReady: boolean;
};

async function readJson<T>(response: Response): Promise<T> {
  const data = (await response.json()) as T & { detail?: string; errorMessage?: string };
  if (response.status === 401) throw new AuthExpiredError();
  if (!response.ok) throw new Error(data.detail || data.errorMessage || "请求失败");
  return data;
}

function statusLabel(status: string) {
  if (status === "pending") return "排队中";
  if (status === "running") return "处理中";
  if (status === "success") return "已完成";
  if (status === "failed") return "失败";
  return status || "—";
}

function formatTime(value?: string) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value.replace("T", " ").slice(0, 19);
  return date.toLocaleString("zh-CN", { hour12: false });
}

function jobResultHint(job: JobItem): string {
  if (job.status !== "success") return "";
  const inputRows = job.stats?.inputRows ?? 0;
  const matchedRows = job.stats?.matchedRows ?? 0;
  if (inputRows <= 0) {
    return "未读到有效数据行，请按模板填写「店铺ID」或「公司名称」后重试。";
  }
  if (matchedRows <= 0) {
    return "未筛出与平台账号台账匹配的已服务客户，故无结果文件可下载。";
  }
  return "";
}

function localizeJobError(message?: string): string {
  const text = (message || "").trim();
  if (!text) return "";
  if (/cannot be reopened/i.test(text)) {
    return "Excel 文件无法读取，请另存为标准 .xlsx 后重试。";
  }
  return text;
}

export function CustomerDuplicateScreenTool({
  canRun,
  onNotice,
  onBack,
}: {
  canRun: boolean;
  onNotice: NoticeFn;
  onBack: () => void;
}) {
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSizeState] = useState(20);
  const [total, setTotal] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [activeJobId, setActiveJobId] = useState<number | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [taskTitle, setTaskTitle] = useState("");
  const [platform, setPlatform] = useState("");
  const [platforms, setPlatforms] = useState<string[]>(DEFAULT_PLATFORMS);
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [formError, setFormError] = useState("");
  const fileRef = useRef<HTMLInputElement | null>(null);
  const totalPages = Math.max(1, Math.ceil(total / pageSize) || 1);

  const setPageSize = (next: number) => {
    setPageSizeState(next);
    setPage(1);
  };

  const loadJobs = async (targetPage = page) => {
    const response = await fetch(
      backendApiUrl(`/api/admin-tools/customer-duplicate-screen/jobs/?page=${targetPage}&page_size=${pageSize}`),
      { credentials: "include" },
    );
    const data = await readJson<{ items: JobItem[]; total: number; page: number }>(response);
    setJobs(data.items || []);
    setTotal(data.total || 0);
    setPage(data.page || targetPage);
  };

  useEffect(() => {
    fetch(backendApiUrl("/api/admin-tools/"), { credentials: "include" })
      .then(async (response) => {
        const data = await readJson<{ platforms?: string[]; items?: Array<{ platforms?: string[] }> }>(response);
        const fromCatalog = data.platforms?.length
          ? data.platforms
          : data.items?.find((item) => item.platforms?.length)?.platforms;
        if (fromCatalog?.length) setPlatforms(fromCatalog);
      })
      .catch(() => {
        /* 使用默认平台列表 */
      });
  }, []);

  useEffect(() => {
    loadJobs(page).catch((error) => {
      if (error instanceof AuthExpiredError) return;
      onNotice({ type: "error", message: error instanceof Error ? error.message : "加载任务失败" });
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, pageSize]);

  useEffect(() => {
    if (!activeJobId) return;
    let cancelled = false;
    const tick = async () => {
      try {
        const response = await fetch(
          backendApiUrl(`/api/admin-tools/customer-duplicate-screen/jobs/${activeJobId}/`),
          { credentials: "include" },
        );
        const job = await readJson<JobItem>(response);
        if (cancelled) return;
        setJobs((prev) => {
          const exists = prev.some((item) => item.id === job.id);
          if (!exists) return [job, ...prev];
          return prev.map((item) => (item.id === job.id ? job : item));
        });
        if (job.status === "success" || job.status === "failed") {
          setActiveJobId(null);
          if (job.status === "success") {
            const matched = job.stats?.matchedRows ?? 0;
            onNotice({
              type: "success",
              message:
                matched > 0
                  ? `筛查完成：输入 ${job.stats?.inputRows ?? 0} 行，命中 ${matched} 行`
                  : `筛查完成：输入 ${job.stats?.inputRows ?? 0} 行，无命中（未生成导出文件）`,
            });
          } else {
            onNotice({ type: "error", message: job.errorMessage || "筛查失败" });
          }
          await loadJobs(1);
        }
      } catch (error) {
        if (error instanceof AuthExpiredError) return;
        if (!cancelled) {
          setActiveJobId(null);
          onNotice({ type: "error", message: error instanceof Error ? error.message : "轮询失败" });
        }
      }
    };
    tick();
    const timer = window.setInterval(tick, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeJobId]);

  const openCreateModal = () => {
    setTaskTitle("");
    setPlatform("");
    setUploadFile(null);
    setFormError("");
    if (fileRef.current) fileRef.current.value = "";
    setCreateOpen(true);
  };

  const closeCreateModal = () => {
    if (uploading) return;
    setCreateOpen(false);
    setFormError("");
  };

  const downloadTemplate = async () => {
    try {
      const response = await fetch(backendApiUrl("/api/admin-tools/customer-duplicate-screen/template/"), {
        credentials: "include",
      });
      if (response.status === 401) throw new AuthExpiredError();
      if (!response.ok) {
        const data = (await response.json().catch(() => ({}))) as { detail?: string };
        throw new Error(data.detail || "下载模板失败");
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "客户重复性筛查模板.xlsx";
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (error) {
      if (error instanceof AuthExpiredError) return;
      onNotice({ type: "error", message: error instanceof Error ? error.message : "下载模板失败" });
    }
  };

  const downloadResult = async (job: JobItem) => {
    try {
      const response = await fetch(
        backendApiUrl(`/api/admin-tools/customer-duplicate-screen/jobs/${job.id}/download/`),
        { credentials: "include" },
      );
      if (response.status === 401) throw new AuthExpiredError();
      if (!response.ok) {
        const data = (await response.json().catch(() => ({}))) as { detail?: string };
        throw new Error(data.detail || "下载失败");
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = job.resultName || `客户重复性筛查结果_${job.id}.xlsx`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (error) {
      if (error instanceof AuthExpiredError) return;
      onNotice({ type: "error", message: error instanceof Error ? error.message : "下载失败" });
    }
  };

  const deleteJob = async (job: JobItem) => {
    if (!canRun) return;
    const label = job.title || `#${job.id}`;
    if (!window.confirm(`确认删除任务「${label}」？相关上传/结果文件将一并删除。`)) return;
    try {
      const response = await fetch(
        backendApiUrl(`/api/admin-tools/customer-duplicate-screen/jobs/${job.id}/`),
        { method: "DELETE", credentials: "include" },
      );
      await readJson<{ ok?: boolean }>(response);
      onNotice({ type: "success", message: `已删除任务「${label}」` });
      const nextTotal = Math.max(total - 1, 0);
      const nextPages = Math.max(1, Math.ceil(nextTotal / pageSize) || 1);
      const nextPage = Math.min(page, nextPages);
      setPage(nextPage);
      await loadJobs(nextPage);
    } catch (error) {
      if (error instanceof AuthExpiredError) return;
      onNotice({ type: "error", message: error instanceof Error ? error.message : "删除失败" });
    }
  };

  const createTask = async () => {
    if (!canRun || uploading) return;
    const title = taskTitle.trim();
    if (!title) {
      setFormError("请填写任务名称。");
      return;
    }
    if (!platform) {
      setFormError("请选择平台。");
      return;
    }
    if (!uploadFile) {
      setFormError("请上传 Excel 文件。");
      return;
    }
    setFormError("");
    setUploading(true);
    try {
      const form = new FormData();
      form.append("title", title);
      form.append("platform", platform);
      form.append("file", uploadFile);
      const response = await fetch(backendApiUrl("/api/admin-tools/customer-duplicate-screen/jobs/"), {
        method: "POST",
        credentials: "include",
        body: form,
      });
      const job = await readJson<JobItem>(response);
      setCreateOpen(false);
      setTaskTitle("");
      setPlatform("");
      setUploadFile(null);
      if (fileRef.current) fileRef.current.value = "";
      setPage(1);
      await loadJobs(1);
      if (job.status === "pending" || job.status === "running" || job.mode === "async") {
        setActiveJobId(job.id);
        onNotice({ type: "success", message: "任务已创建并进入队列" });
      } else if (job.status === "success") {
        const matched = job.stats?.matchedRows ?? 0;
        onNotice({
          type: "success",
          message:
            matched > 0
              ? `筛查完成：输入 ${job.stats?.inputRows ?? 0} 行，命中 ${matched} 行`
              : `筛查完成：输入 ${job.stats?.inputRows ?? 0} 行，无命中（未生成导出文件）`,
        });
      } else {
        onNotice({ type: "error", message: job.errorMessage || "筛查失败" });
      }
    } catch (error) {
      if (error instanceof AuthExpiredError) return;
      setFormError(error instanceof Error ? error.message : "创建失败");
    } finally {
      setUploading(false);
    }
  };

  const canSubmit = Boolean(taskTitle.trim() && platform && uploadFile) && !uploading;

  return (
    <div className="stack">
      <div className="panel">
        <div className="panel-title action-title">
          <div>
            <h2>客户重复性筛查</h2>
            <p>
              创建任务时选择平台，按店铺ID或公司名称匹配该平台已服务账号，筛出重复客户；数量较多时自动走队列。
            </p>
          </div>
          <div className="panel-title-buttons">
            <button type="button" className="ghost" onClick={onBack}>
              <ArrowLeft size={16} /> 返回工具列表
            </button>
            {canRun && (
              <>
                <button type="button" className="ghost" onClick={downloadTemplate}>
                  <Download size={16} /> 下载模板
                </button>
                <button type="button" className="primary" onClick={openCreateModal}>
                  <Plus size={16} /> 创建任务
                </button>
              </>
            )}
          </div>
        </div>

        <div className="table">
          <div className="table-row admin-tool-job-table head">
            <span>任务</span>
            <span>状态</span>
            <span>统计</span>
            <span>时间</span>
            <span>操作</span>
          </div>
          {jobs.map((job) => {
            const resultHint = jobResultHint(job);
            return (
            <div className="table-row admin-tool-job-table" key={job.id}>
              <div className="admin-tool-job-main">
                <strong>{job.title || `#${job.id}`}</strong>
                <em>
                  #{job.id}
                  {job.platform ? ` · ${job.platform}` : ""}
                  {job.inputName ? ` · ${job.inputName}` : ""}
                </em>
                {job.errorMessage && <em className="form-error">{localizeJobError(job.errorMessage)}</em>}
                {!job.errorMessage && resultHint && <em className="admin-tool-job-hint">{resultHint}</em>}
              </div>
              <span>{statusLabel(job.status)}</span>
              <span>
                输入 {job.stats?.inputRows ?? "—"} / 命中 {job.stats?.matchedRows ?? "—"}
                {job.status === "success" && (job.stats?.matchedRows ?? 0) <= 0 ? "（无命中）" : ""}
              </span>
              <span>
                {formatTime(job.createdAt)}
                {job.finishedAt ? ` → ${formatTime(job.finishedAt)}` : ""}
              </span>
              <div className="option-actions admin-tool-job-actions">
                {job.downloadReady && (
                  <button type="button" className="copy-link" onClick={() => downloadResult(job)}>
                    下载结果
                  </button>
                )}
                {canRun && (
                  <button type="button" className="copy-link danger-action" onClick={() => void deleteJob(job)}>
                    删除
                  </button>
                )}
              </div>
            </div>
            );
          })}
          {jobs.length === 0 && <div className="table-empty">暂无筛查记录</div>}
        </div>

        <Pagination
          page={page}
          totalPages={totalPages}
          total={total}
          pageSize={pageSize}
          onPageChange={setPage}
          onPageSizeChange={setPageSize}
        />
      </div>

      {createOpen && (
        <div className="modal-backdrop" role="presentation" onClick={closeCreateModal}>
          <div
            className="modal customer-duplicate-create-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="customer-duplicate-create-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-head">
              <div>
                <h3 id="customer-duplicate-create-title">创建筛查任务</h3>
                <p>选择平台后按该平台店铺ID精确匹配；任务名称与文件均必填。</p>
              </div>
              <button type="button" className="icon-button" aria-label="关闭" onClick={closeCreateModal}>
                <X size={18} />
              </button>
            </div>
            <div className="customer-duplicate-create-form">
              <div className="customer-duplicate-create-row">
                <label className="orders-filter-field">
                  <span>任务名称</span>
                  <input
                    value={taskTitle}
                    maxLength={120}
                    placeholder="例如：12月齐鲁云采客户重复筛查"
                    onChange={(event) => {
                      setTaskTitle(event.target.value);
                      if (formError) setFormError("");
                    }}
                  />
                </label>
                <label className="orders-filter-field">
                  <span>平台</span>
                  <select
                    value={platform}
                    onChange={(event) => {
                      setPlatform(event.target.value);
                      if (formError) setFormError("");
                    }}
                  >
                    <option value="">请选择平台</option>
                    {platforms.map((item) => (
                      <option key={item} value={item}>
                        {item}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <div className="orders-filter-field customer-duplicate-create-upload">
                <span>Excel 文件</span>
                <div className="customer-duplicate-file-picker">
                  <input
                    ref={fileRef}
                    type="file"
                    accept=".xlsx,.xlsm"
                    hidden
                    onChange={(event) => {
                      setUploadFile(event.target.files?.[0] || null);
                      if (formError) setFormError("");
                    }}
                  />
                  <button
                    type="button"
                    className="customer-duplicate-file-button"
                    onClick={() => fileRef.current?.click()}
                  >
                    <Upload size={15} />
                    {uploadFile ? "重新选择文件" : "选择 Excel 文件"}
                  </button>
                  <em className={uploadFile ? "has-file" : ""}>
                    {uploadFile ? uploadFile.name : "未选择文件（.xlsx）"}
                  </em>
                </div>
              </div>
              {formError && <p className="form-error">{formError}</p>}
            </div>
            <div className="modal-actions">
              <button type="button" className="ghost" disabled={uploading} onClick={closeCreateModal}>
                取消
              </button>
              <button type="button" className="primary" disabled={!canSubmit} onClick={() => void createTask()}>
                {uploading ? "创建中…" : "创建任务"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
