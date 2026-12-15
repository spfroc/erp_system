"""客户重复性筛查：按店铺ID/公司名称匹配已服务平台账号，导出命中行。"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Any, Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from .models import OrganizationRecord, PlatformAccountRecord

# 超过该行数走 Celery 异步
CUSTOMER_DUPLICATE_ASYNC_THRESHOLD = 3000

_COMPANY_SUFFIX_RE = re.compile(
    r"(有限责任公司|股份有限公司|有限公司|集团公司|集团|公司|厂|店|中心)$"
)


@dataclass(frozen=True)
class CustomerDuplicateRow:
    sku: str
    shop_id: str
    company_name: str
    reason: str
    remediation: str = ""
    remark: str = ""
    sheet: str = ""
    row_no: int = 0


@dataclass(frozen=True)
class ServedMerchant:
    shop_id: str
    shop_name: str
    company_name: str
    platform: str
    account_id: str


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _norm_id(value: str) -> str:
    return re.sub(r"\s+", "", _cell_text(value))


def _norm_name(value: str) -> str:
    text = re.sub(r"\s+", "", _cell_text(value)).lower()
    text = _COMPANY_SUFFIX_RE.sub("", text)
    return text


def _header_map(cells: list[str]) -> dict[str, int]:
    """把表头映射到标准字段。"""
    mapping: dict[str, int] = {}
    for idx, raw in enumerate(cells):
        key = re.sub(r"\s+", "", _cell_text(raw)).lower()
        if not key:
            continue
        if key == "sku" or key in {"商品sku", "商品编号"}:
            mapping.setdefault("sku", idx)
        if key in {"店铺id", "店铺id号", "商家id", "商家id号"} or (
            ("店铺" in key or "商家" in key) and "id" in key
        ):
            mapping["shop_id"] = idx
        if key in {"公司名称", "企业名称", "客户名称", "商家名称", "店铺名称"} or (
            ("公司" in key or "企业" in key or "客户" in key) and "名称" in key
        ):
            mapping["company_name"] = idx
        if key in {"说明", "重复说明", "违规说明", "违规原因", "原因说明"} or (("违规" in key or "重复" in key) and ("说明" in key or "原因" in key)):
            mapping["reason"] = idx
        if key in {"整改方案", "整改措施", "处理方案"} or ("整改" in key and ("方案" in key or "措施" in key)):
            mapping["remediation"] = idx
        if key in {"备注", "说明备注", "其他说明"} or key == "remark":
            mapping["remark"] = idx
    return mapping


def _looks_like_header(cells: list[str]) -> bool:
    joined = "".join(_cell_text(c) for c in cells).lower()
    has_sku = "sku" in joined
    has_match_key = ("店铺id" in joined) or ("商家id" in joined) or ("公司名称" in joined) or ("商家名称" in joined)
    return has_sku and has_match_key


def _rows_from_sheet_values(sheet_title: str, matrix: list[list[Any]]) -> list[CustomerDuplicateRow]:
    rows: list[CustomerDuplicateRow] = []
    header: dict[str, int] | None = None
    for row_no, raw in enumerate(matrix, start=1):
        cells = [_cell_text(v) for v in raw]
        if not any(cells):
            continue
        if header is None:
            if _looks_like_header(cells):
                mapped = _header_map(cells)
                if "sku" in mapped and ("shop_id" in mapped or "company_name" in mapped):
                    header = mapped
            continue

        def take(field: str) -> str:
            idx = header.get(field) if header else None
            if idx is None or idx >= len(cells):
                return ""
            return cells[idx]

        sku = take("sku")
        shop_id = take("shop_id")
        company_name = take("company_name")
        reason = take("reason")
        remediation = take("remediation")
        remark = take("remark")
        if not sku and not shop_id and not company_name:
            continue
        rows.append(
            CustomerDuplicateRow(
                sku=sku,
                shop_id=shop_id,
                company_name=company_name,
                reason=reason,
                remediation=remediation,
                remark=remark,
                sheet=sheet_title,
                row_no=row_no,
            )
        )
    return rows


def _parse_with_openpyxl(file_obj) -> list[CustomerDuplicateRow]:
    wb = load_workbook(file_obj, read_only=True, data_only=True)
    rows: list[CustomerDuplicateRow] = []
    try:
        for sheet in wb.worksheets:
            matrix = [list(raw) for raw in sheet.iter_rows(values_only=True)]
            rows.extend(_rows_from_sheet_values(sheet.title, matrix))
    finally:
        wb.close()
    return rows


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha())
    value = 0
    for ch in letters.upper():
        value = value * 26 + (ord(ch) - 64)
    return max(value - 1, 0)


def _parse_with_zip_xml(file_obj) -> list[CustomerDuplicateRow]:
    """跳过 DataValidation 等扩展节点，直接读 sheet 单元格（兼容政企原表）。"""
    import zipfile
    import xml.etree.ElementTree as ET

    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    raw = file_obj.read() if hasattr(file_obj, "read") else file_obj
    if hasattr(file_obj, "seek"):
        try:
            file_obj.seek(0)
        except Exception:  # noqa: BLE001
            pass
    rows: list[CustomerDuplicateRow] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                texts = [node.text or "" for node in si.iterfind(".//m:t", ns)]
                shared.append("".join(texts))
        workbook = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_map = {
            rel.attrib["Id"]: rel.attrib["Target"]
            for rel in rels
            if rel.tag.endswith("Relationship")
        }
        for sheet in workbook.findall("m:sheets/m:sheet", ns):
            title = sheet.attrib.get("name") or "Sheet"
            rid = sheet.attrib.get(
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            )
            target = rel_map.get(rid or "", "")
            if not target:
                continue
            path = target if target.startswith("xl/") else f"xl/{target.lstrip('/')}"
            if path not in zf.namelist():
                continue
            sheet_root = ET.fromstring(zf.read(path))
            sparse: dict[int, dict[int, str]] = {}
            max_col = 0
            for row in sheet_root.findall("m:sheetData/m:row", ns):
                row_no = int(row.attrib.get("r") or 0)
                if row_no <= 0:
                    continue
                sparse.setdefault(row_no, {})
                for cell in row.findall("m:c", ns):
                    ref = cell.attrib.get("r") or ""
                    col = _col_index(ref)
                    max_col = max(max_col, col)
                    cell_type = cell.attrib.get("t")
                    value_node = cell.find("m:v", ns)
                    raw_value = value_node.text if value_node is not None else ""
                    if cell_type == "s":
                        try:
                            text = shared[int(raw_value)]
                        except Exception:  # noqa: BLE001
                            text = raw_value or ""
                    else:
                        text = raw_value or ""
                    sparse[row_no][col] = text
            if not sparse:
                continue
            matrix: list[list[Any]] = []
            for row_no in range(1, max(sparse) + 1):
                width = max_col + 1
                line = [""] * width
                for col, text in sparse.get(row_no, {}).items():
                    if 0 <= col < width:
                        line[col] = text
                matrix.append(line)
            rows.extend(_rows_from_sheet_values(title, matrix))
    return rows


def friendly_workbook_error(exc: BaseException) -> str:
    """将 openpyxl/zip 等底层英文异常转成可展示的中文说明。"""
    text = str(exc or "").strip()
    lower = text.lower()
    if "cannot be reopened" in lower or "file is not a zip" in lower:
        return "Excel 文件无法读取，请另存为标准 .xlsx 后重试（勿直接上传临时下载文件或损坏文件）。"
    if "no valid workbook" in lower or "not a valid" in lower:
        return "不是有效的 Excel 工作簿，请使用「下载模板」填写后再上传。"
    if "bad zip" in lower or "zipfile" in lower:
        return "Excel 压缩包损坏或格式不正确，请重新导出为 .xlsx。"
    if text:
        return f"无法解析 Excel：{text}"
    return "无法解析 Excel，请检查文件后重试。"


def read_field_file_bytes(field_file) -> bytes:
    """读取已落盘的上传文件。

    FieldFile.save 之后仍握着上传时的句柄。第一次 with open 会把它关掉，
    再次 open 会抛 “The file cannot be reopened.”。先丢掉句柄，再从 storage 读。
    """
    cached = getattr(field_file, "_file", None)
    if cached is not None:
        try:
            cached.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            del field_file.file
        except Exception:  # noqa: BLE001
            field_file.__dict__.pop("_file", None)
    with field_file.open("rb") as handle:
        payload = handle.read()
    try:
        del field_file.file
    except Exception:  # noqa: BLE001
        field_file.__dict__.pop("_file", None)
    return payload if isinstance(payload, (bytes, bytearray)) else bytes(payload)


def parse_customer_duplicate_workbook(file_obj) -> list[CustomerDuplicateRow]:
    """解析上传/模板 workbook；兼容多 sheet、表头不在首行。"""
    if hasattr(file_obj, "seek"):
        try:
            file_obj.seek(0)
        except Exception:  # noqa: BLE001
            pass
    raw = file_obj.read() if hasattr(file_obj, "read") else file_obj
    if not raw:
        raise ValueError("上传文件为空，请重新选择 Excel 后重试。")
    payload = raw if isinstance(raw, (bytes, bytearray)) else bytes(raw)
    # 先读入内存，避免 storage 流/只读 workbook 关闭后再打开触发 “cannot be reopened”
    primary = io.BytesIO(payload)
    try:
        return _parse_with_openpyxl(primary)
    except Exception as first:  # noqa: BLE001
        fallback = io.BytesIO(payload)
        try:
            return _parse_with_zip_xml(fallback)
        except Exception:  # noqa: BLE001
            raise ValueError(friendly_workbook_error(first)) from first


def build_served_merchant_indexes(
    platform: str = "",
) -> tuple[dict[str, ServedMerchant], dict[str, list[ServedMerchant]]]:
    """已服务客户 = 平台账号台账（未删除）。

    - 店铺ID → platformAccounts.data.merchantId（可按平台精确限定）
    - 公司名称 → 客户组织名称（兼匹配店铺名）
    """
    org_names = {
        str(row.id): str(row.name or "")
        for row in OrganizationRecord.objects.filter(is_deleted=False).only("id", "name")
    }
    by_id: dict[str, ServedMerchant] = {}
    by_name: dict[str, list[ServedMerchant]] = {}
    platform_key = _cell_text(platform)
    qs = PlatformAccountRecord.objects.filter(is_deleted=False)
    if platform_key:
        qs = qs.filter(platform=platform_key)
    for account in qs.iterator(chunk_size=1000):
        data = account.data if isinstance(account.data, dict) else {}
        shop_id = _norm_id(data.get("merchantId") or "")
        shop_name = _cell_text(data.get("shopName") or account.account_name or "")
        company_name = org_names.get(str(account.customer_org_id or ""), "")
        item = ServedMerchant(
            shop_id=shop_id,
            shop_name=shop_name,
            company_name=company_name,
            platform=_cell_text(account.platform or data.get("platform") or ""),
            account_id=str(account.id),
        )
        if shop_id and shop_id not in by_id:
            by_id[shop_id] = item
        for raw_name in (company_name, shop_name):
            key = _norm_name(raw_name)
            if not key:
                continue
            by_name.setdefault(key, [])
            if item not in by_name[key]:
                by_name[key].append(item)
    return by_id, by_name


def match_served_rows(
    rows: Iterable[CustomerDuplicateRow],
    *,
    platform: str = "",
) -> tuple[list[dict[str, str]], dict[str, int]]:
    by_id, by_name = build_served_merchant_indexes(platform=platform)
    matched: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    total = 0
    for row in rows:
        total += 1
        hit: ServedMerchant | None = None
        shop_id = _norm_id(row.shop_id)
        if shop_id and shop_id in by_id:
            hit = by_id[shop_id]
        if hit is None and row.company_name:
            candidates = by_name.get(_norm_name(row.company_name)) or []
            if len(candidates) == 1:
                hit = candidates[0]
            elif len(candidates) > 1 and shop_id:
                for item in candidates:
                    if item.shop_id == shop_id:
                        hit = item
                        break
                if hit is None:
                    hit = candidates[0]
            elif candidates:
                hit = candidates[0]
        if hit is None:
            continue
        export_shop_id = hit.shop_id or shop_id or row.shop_id
        export_company = hit.company_name or hit.shop_name or row.company_name
        key = (row.sku, export_shop_id, export_company, row.reason)
        if key in seen:
            continue
        seen.add(key)
        matched.append(
            {
                "sku": row.sku,
                "shopId": export_shop_id,
                "companyName": export_company,
                "reason": row.reason,
                "remediation": row.remediation,
                "remark": row.remark,
                "platform": hit.platform,
                "matchBy": "shopId" if shop_id and hit.shop_id == shop_id else "companyName",
            }
        )
    stats = {
        "inputRows": total,
        "matchedRows": len(matched),
        "servedMerchantCount": len(by_id),
        "platform": _cell_text(platform),
    }
    return matched, stats


def build_template_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "筛查清单"
    headers = ["sku", "店铺ID", "公司名称", "说明", "整改方案", "备注"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.append(
        [
            "10238740641941",
            "279552677",
            "示例科技有限公司",
            "商品详情缺失或者太简单",
            "补充完整详情图与参数",
            "",
        ]
    )
    widths = {"A": 22, "B": 16, "C": 28, "D": 36, "E": 28, "F": 20}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    tip = wb.create_sheet("填写说明")
    tip.append(["1. 请按「筛查清单」表头填写：sku、店铺ID、公司名称、说明、整改方案、备注。"])
    tip.append(["2. 店铺ID 与公司名称至少填一项；优先按店铺ID精确匹配平台账号台账中的商家ID。"])
    tip.append(["3. 公司名称按已服务客户的组织名称匹配（也会兼容店铺名称）。"])
    tip.append(["4. 筛查结果仅导出命中「平台账号」台账中已服务客户的重复记录。"])
    tip.column_dimensions["A"].width = 96
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_result_bytes(matched: list[dict[str, str]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "已服务客户命中"
    headers = ["sku", "店铺ID", "公司名称", "说明", "整改方案", "备注"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for item in matched:
        ws.append(
            [
                item.get("sku") or "",
                item.get("shopId") or "",
                item.get("companyName") or "",
                item.get("reason") or "",
                item.get("remediation") or "",
                item.get("remark") or "",
            ]
        )
    widths = {"A": 22, "B": 16, "C": 28, "D": 36, "E": 28, "F": 20}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
