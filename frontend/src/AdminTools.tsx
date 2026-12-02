import { Wrench } from "lucide-react";
import type { PermissionKey } from "./types";

type CanAccess = (permission: PermissionKey) => boolean;
type NoticeFn = (notice: { type: "success" | "error"; message: string }) => void;

const TOOLS: Array<{
  key: string;
  viewId: "customerDuplicateScreen";
  title: string;
  description: string;
  permission: PermissionKey;
}> = [
  {
    key: "customer_duplicate_screen",
    viewId: "customerDuplicateScreen",
    title: "客户重复性筛查",
    description: "上传待筛查清单，按店铺ID或公司名称匹配指定平台已服务账号，筛出重复客户并导出 Excel。",
    permission: "customerDuplicateScreen.run",
  },
];

export function AdminTools({
  can,
  onOpenTool,
}: {
  can: CanAccess;
  onNotice?: NoticeFn;
  onOpenTool: (viewId: "customerDuplicateScreen") => void;
}) {
  const visible = TOOLS.filter((tool) => can(tool.permission) || can("adminTool.view"));

  return (
    <div className="stack">
      <div className="panel">
        <div className="panel-title action-title">
          <div>
            <h2>小工具</h2>
            <p>管理后台实用工具合集。选择一项进入后按页面说明操作。</p>
          </div>
        </div>
        <div className="admin-tool-grid">
          {visible.map((tool) => {
            const runnable = can(tool.permission);
            return (
              <button
                key={tool.key}
                type="button"
                className="admin-tool-card"
                disabled={!runnable}
                onClick={() => runnable && onOpenTool(tool.viewId)}
              >
                <span className="admin-tool-card-icon">
                  <Wrench size={18} />
                </span>
                <strong>{tool.title}</strong>
                <em>{tool.description}</em>
                {!runnable && <span className="muted">缺少执行权限</span>}
              </button>
            );
          })}
          {visible.length === 0 && <div className="table-empty">暂无可用工具</div>}
        </div>
      </div>
    </div>
  );
}
