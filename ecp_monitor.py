"""
ECP 采购公告监控脚本

每30分钟抓取一次采购公告列表，提取当天新增项目，
下载公告文件、提取正文、调用大模型判断是否适合玄华智能，
结果写入 JSON 记录和 Markdown 报告。
"""

import io
import os
import re
import json
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

# ──────────────────────────────────────────────
# 配置
# ──────────────────────────────────────────────
LIST_URL = os.getenv(
    "ECP_LIST_URL",
    "https://ecp.sgcc.com.cn/ecp2.0/portal/#/list/list-spe/2018032600289606_1_2018032900295987",
)
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./downloads"))
DATA_DIR = Path("./data")
SPEC_FILE = Path(os.getenv("SPEC_FILE", "./spec.md"))
RECORDS_FILE = DATA_DIR / "processed_projects.json"
REPORTS_DIR = Path("./reports")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL_SECONDS", "1800"))  # 30 分钟

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "qwen")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
QWEN_API_KEY = os.getenv("QWEN_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
QWEN_MODEL = os.getenv("QWEN_MODEL", "qwen-max")
QWEN_BASE_URL = os.getenv("QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")

FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK", "")

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


# ──────────────────────────────────────────────
# 数据结构
# ──────────────────────────────────────────────
@dataclass
class ProjectRecord:
    code: str                          # 项目编号
    name: str                          # 项目名称
    status: str                        # 项目状态
    create_date: str                   # 创建日期 YYYY-MM-DD
    detail_url: str = ""               # 详情页 URL
    purchaser: str = ""                # 采购人
    project_type: str = ""             # 采购类型
    deadline: str = ""                 # 采购文件获取截止时间
    open_time: str = ""                # 开启应答文件时间
    open_location: str = ""            # 开启应答文件地点
    announcement_download_url: str = ""  # 公告文件下载地址（原始 URL）
    announcement_file: str = ""        # 公告文件本地路径
    # announcement_text 仅在内存中使用（传给 LLM），不持久化到 JSON
    announcement_text: str = ""
    is_match: Optional[bool] = None
    match_level: str = ""              # 高度匹配 / 边缘匹配 / 不匹配
    match_reason: str = ""
    recommendation: str = ""
    report_file: str = ""
    processed_at: str = ""
    send_status: int = 0               # 0=未发送  1=已发送（飞书）


# ──────────────────────────────────────────────
# JSON 持久化
# ──────────────────────────────────────────────
def load_records() -> dict[str, ProjectRecord]:
    if not RECORDS_FILE.exists():
        return {}
    try:
        raw = json.loads(RECORDS_FILE.read_text(encoding="utf-8"))
        records = {}
        fields = {f.name for f in ProjectRecord.__dataclass_fields__.values()}
        for k, v in raw.items():
            # 过滤掉 JSON 中不认识的旧字段，补全缺失的新字段
            filtered = {fk: fv for fk, fv in v.items() if fk in fields}
            records[k] = ProjectRecord(**filtered)
        return records
    except Exception as e:
        print(f"[WARN] 读取记录文件失败: {e}")
        return {}


def save_records(records: dict[str, ProjectRecord]) -> None:
    def _serialize(rec: ProjectRecord) -> dict:
        d = asdict(rec)
        d.pop("announcement_text", None)   # 正文不持久化，节省空间
        return d
    data = {k: _serialize(v) for k, v in records.items()}
    RECORDS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def record_key(date: str, code: str) -> str:
    return f"{date}_{code}"


# ──────────────────────────────────────────────
# 网页抓取 — 列表页
# ──────────────────────────────────────────────
def fetch_today_projects(today: str) -> list[dict]:
    """抓取列表页，返回当天所有项目（含 detail_url）"""
    from playwright.sync_api import sync_playwright

    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            accept_downloads=True,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        )
        page = ctx.new_page()
        page.goto(LIST_URL, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(4000)

        # 读取所有行
        rows = page.evaluate("""
            () => {
                const rows = document.querySelectorAll('table tbody tr');
                const out = [];
                rows.forEach(tr => {
                    const tds = tr.querySelectorAll('td');
                    if (tds.length < 4) return;
                    out.push({
                        name:   (tds[0].querySelector('[title]')?.getAttribute('title')
                                 || tds[0].innerText).trim(),
                        code:   tds[1].innerText.trim(),
                        status: tds[2].innerText.trim(),
                        date:   tds[3].innerText.trim()
                    });
                });
                return out;
            }
        """)

        today_rows = [r for r in rows if today in r.get("date", "")]
        print(f"  列表页今日项目: {len(today_rows)} 条")

        # 逐行点击获取详情 URL
        for item in today_rows:
            try:
                with ctx.expect_page(timeout=10000) as np_info:
                    # 精确定位该行的可点击元素（项目名称链接）
                    tr = page.locator("table tbody tr").filter(has_text=item["code"]).first
                    tr.locator("td").first.click()
                detail_page = np_info.value
                detail_page.wait_for_load_state("networkidle", timeout=20000)
                item["detail_url"] = detail_page.url
                detail_page.close()
            except Exception as e:
                print(f"    [WARN] 获取详情URL失败 [{item['code']}]: {e}")
                item["detail_url"] = ""

        browser.close()
    return today_rows


# ──────────────────────────────────────────────
# 网页抓取 — 详情页
# ──────────────────────────────────────────────
# 目标标签 → 字段名（完整匹配优先，子串兜底）
_LABEL_MAP = {
    "采购类型":             "project_type",
    "采购人":               "purchaser",
    "采购文件获取截止时间": "deadline",
    "采购文件获取截止":     "deadline",
    "开启应答文件时间":     "open_time",
    "开始应答文件时间":     "open_time",
    "开启应答文件地点":     "open_location",
    "开始应答文件地点":     "open_location",
}

# 这些标签出现时代表新的字段开始，不能被当作值
_ALL_LABELS = set(_LABEL_MAP.keys()) | {
    "采购项目状态", "采购项目编号", "采购项目名称", "项目介绍",
    "公告文件", "联系人", "备用联系人", "联系电话", "备用联系电话",
    "传真", "电子邮箱", "原公告", "变更公告", "变更公告内容", "变更公告文件",
    "获取采购文件",
}


def fetch_project_detail(detail_url: str) -> dict:
    """
    抓取详情页，提取字段并判断是否含变更公告。
    返回字段: project_type, purchaser, deadline, open_time, open_location,
              announcement_download_url, is_change_notice (bool)
    """
    from playwright.sync_api import sync_playwright

    info: dict = {f: "" for f in set(_LABEL_MAP.values())}
    info["announcement_download_url"] = ""
    info["is_change_notice"] = False
    if not detail_url:
        return info

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        ).new_page()
        page.goto(detail_url, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(3000)

        # ── 用 TreeWalker 遍历所有文本节点，精确配对"标签→值" ──────────
        # 优点：不受两列布局影响，不受 innerText 行合并影响
        extracted = page.evaluate("""
            () => {
                const labels = """ + json.dumps(list(_LABEL_MAP.keys())) + """;
                const allLabels = """ + json.dumps(list(_ALL_LABELS)) + """;

                // 收集所有可见文本节点
                const walker = document.createTreeWalker(
                    document.body,
                    NodeFilter.SHOW_TEXT,
                    { acceptNode: n => {
                        const p = n.parentElement;
                        if (!p) return NodeFilter.FILTER_REJECT;
                        const style = window.getComputedStyle(p);
                        if (style.display === 'none' || style.visibility === 'hidden') return NodeFilter.FILTER_REJECT;
                        return NodeFilter.FILTER_ACCEPT;
                    }}
                );

                const nodes = [];
                let node;
                while ((node = walker.nextNode())) {
                    const t = node.textContent.trim().replace(/[\\s\\u00a0]+/g, ' ');
                    if (t) nodes.push(t);
                }

                const result = {};
                let isChangeNotice = false;

                for (let i = 0; i < nodes.length; i++) {
                    const text = nodes[i].replace(/[：:]+$/, '').trim();

                    // 检测是否是变更公告页
                    if (text === '变更公告') isChangeNotice = true;

                    // 匹配已知标签
                    for (const label of labels) {
                        if (text === label || text.endsWith(label)) {
                            if (result[label]) continue;  // 已找到，跳过（避免变更公告区域覆盖原公告）
                            // 向后找第一个非空、非标签的文本节点作为值
                            for (let j = i + 1; j < Math.min(i + 6, nodes.length); j++) {
                                const candidate = nodes[j].trim();
                                if (!candidate) continue;
                                const isLabel = allLabels.some(l => candidate === l || candidate.endsWith(l));
                                if (isLabel) break;  // 遇到另一个标签，停止
                                result[label] = candidate;
                                break;
                            }
                        }
                    }
                }
                result['_isChangeNotice'] = isChangeNotice;
                return result;
            }
        """)

        for label_text, field_name in _LABEL_MAP.items():
            val = extracted.get(label_text, "").strip()
            if val and not info[field_name]:
                info[field_name] = val

        info["is_change_notice"] = bool(extracted.get("_isChangeNotice", False))

        # DOM 备用：找真实 href 的下载链接（非 javascript:）
        dl_url = page.evaluate("""
            () => {
                for (const a of document.querySelectorAll('a[href]')) {
                    const h = a.href || '';
                    if (h && !h.startsWith('javascript') &&
                        /download|file|attach|\\.zip|\\.docx|\\.pdf/i.test(h)) {
                        return h;
                    }
                }
                return '';
            }
        """)
        if dl_url:
            info["announcement_download_url"] = dl_url

        browser.close()
    return info


# ──────────────────────────────────────────────
# 公告文件下载
# ──────────────────────────────────────────────
def _do_click_download(page, btn_text: str, save_path: Path, all_requests: list) -> tuple[bool, str]:
    """点击指定文本的按钮触发下载，返回 (成功, 真实URL)"""
    try:
        btn = page.get_by_text(btn_text, exact=False).first
        if btn.count() == 0:
            return False, ""
        with page.expect_download(timeout=30000) as dl_info:
            btn.click()
        dl = dl_info.value
        url = dl.url or ""
        if not url or url.startswith("javascript"):
            for req_url in reversed(all_requests):
                if any(x in req_url.lower() for x in ["/download", "file", ".zip", ".docx", ".pdf", "attach", "bid"]):
                    url = req_url
                    break
        original_name = dl.suggested_filename or save_path.name
        suffix = Path(original_name).suffix or ".zip"
        actual_path = save_path.with_suffix(suffix)
        dl.save_as(actual_path)
        return True, url
    except Exception as e:
        print(f"    [WARN] 点击 [{btn_text}] 失败: {e}")
        return False, ""


def download_announcement(
    detail_url: str, code: str, is_change_notice: bool = False
) -> tuple[list[Path], str]:
    """
    下载公告文件。
    - 普通公告：下载"下载公告文件"
    - 变更公告：同时下载"下载公告文件"（原公告全文）和"下载变更公告文件"（变更内容）
    返回 (本地路径列表, 主要下载URL)；失败时列表为空。
    """
    from playwright.sync_api import sync_playwright

    if not detail_url:
        return [], ""

    safe_code = re.sub(r"[^\w\-]", "_", code)
    paths: list[Path] = []
    main_url = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(accept_downloads=True)
        page = ctx.new_page()

        all_requests: list[str] = []
        page.on("request", lambda req: all_requests.append(req.url))

        page.goto(detail_url, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(3000)

        if is_change_notice:
            # 变更公告页：先下原公告（完整内容），再下变更公告
            ok, url = _do_click_download(
                page, "下载公告文件",
                DOWNLOAD_DIR / f"{safe_code}_原公告",
                all_requests,
            )
            if ok:
                saved = sorted(DOWNLOAD_DIR.glob(f"{safe_code}_原公告*"))
                if saved:
                    paths.append(saved[-1])
                    main_url = url

            ok2, url2 = _do_click_download(
                page, "下载变更公告文件",
                DOWNLOAD_DIR / f"{safe_code}_变更公告",
                all_requests,
            )
            if ok2:
                saved2 = sorted(DOWNLOAD_DIR.glob(f"{safe_code}_变更公告*"))
                if saved2:
                    paths.append(saved2[-1])
                    if not main_url:
                        main_url = url2
        else:
            # 普通公告页
            for btn_text, label in [("下载公告文件", "公告"), ("公告文件下载", "公告")]:
                ok, url = _do_click_download(
                    page, btn_text,
                    DOWNLOAD_DIR / f"{safe_code}_{label}",
                    all_requests,
                )
                if ok:
                    saved = sorted(DOWNLOAD_DIR.glob(f"{safe_code}_{label}*"))
                    if saved:
                        paths.append(saved[-1])
                        main_url = url
                    break

        browser.close()
    return paths, main_url


# ──────────────────────────────────────────────
# 文件文本提取
# ──────────────────────────────────────────────
def extract_file_text(file_path: Path) -> str:
    """
    根据文件类型提取纯文本：
    - .zip  → 解压后递归处理内部文件
    - .docx → word/document.xml 提取
    - .pdf  → pdfminer（需安装 pdfminer.six）
    - .txt  → 直接读取
    """
    if not file_path or not file_path.exists():
        return ""
    suffix = file_path.suffix.lower()
    try:
        if suffix == ".zip":
            return _extract_from_zip(file_path)
        if suffix == ".docx":
            return _extract_docx(file_path.read_bytes())
        if suffix == ".pdf":
            return _extract_pdf(file_path.read_bytes())
        if suffix in (".txt", ".md"):
            return file_path.read_text(encoding="utf-8", errors="ignore")
    except Exception as e:
        print(f"  [WARN] 提取文本失败 [{file_path.name}]: {e}")
    return ""


def _read_zip_entry_raw(zip_path: Path, info: zipfile.ZipInfo) -> bytes:
    """
    直接按 header_offset 读取 zip 条目的原始数据并解压，
    完全绕过 zipfile.open() 中的文件名比较检查。
    支持 ZIP_STORED 和 ZIP_DEFLATED 两种压缩方式。
    """
    import struct, zlib

    with open(zip_path, "rb") as f:
        f.seek(info.header_offset)
        sig = f.read(4)
        if sig != b"PK\x03\x04":
            raise ValueError("非本地文件头签名")
        f.read(22)                                # 跳过固定字段
        fname_len, extra_len = struct.unpack("<HH", f.read(4))
        f.read(fname_len + extra_len)             # 跳过文件名和扩展数据
        compressed = f.read(info.compress_size)

    if info.compress_type == zipfile.ZIP_DEFLATED:
        return zlib.decompress(compressed, -15)
    if info.compress_type == zipfile.ZIP_STORED:
        return compressed
    raise ValueError(f"不支持的压缩类型: {info.compress_type}")


def _readable_name(info: zipfile.ZipInfo) -> str:
    """从 ZipInfo 提取可读文件名（处理 cp437/GBK/UTF-8 混用）"""
    raw_name = info.orig_filename  # 已经是字符串（可能是 cp437 乱码）
    # 尝试把 cp437 乱码还原为字节，再用 UTF-8/GBK 解码
    for enc_back in ("cp437", "latin-1"):
        try:
            raw_bytes = raw_name.encode(enc_back)
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        for enc_fw in ("utf-8", "gbk", "gb18030"):
            try:
                return raw_bytes.decode(enc_fw)
            except UnicodeDecodeError:
                continue
    return raw_name  # 兜底：原样返回


def _open_zip(zip_path: Path) -> Optional[zipfile.ZipFile]:
    try:
        return zipfile.ZipFile(zip_path, "r")
    except Exception as e:
        print(f"  [WARN] 无法打开 zip [{zip_path.name}]: {e}")
        return None


def _extract_from_zip(zip_path: Path) -> str:
    """解压 zip，按优先级（docx > pdf > txt）提取内部文本"""
    zf = _open_zip(zip_path)
    if zf is None:
        return ""

    texts = []
    with zf:
        infos = zf.infolist()
        for ext, handler in [
            (".docx", _extract_docx),
            (".pdf",  _extract_pdf),
            (".txt",  lambda b: b.decode("utf-8", errors="ignore")),
        ]:
            for info in infos:
                readable = _readable_name(info)
                if readable.lower().endswith(ext) and "__MACOSX" not in readable:
                    try:
                        # 用原始偏移读取，完全绕过文件名比较
                        data = _read_zip_entry_raw(zip_path, info)
                        result = handler(data)
                        if result:
                            texts.append(result)
                    except Exception as e:
                        print(f"  [WARN] 读取 zip 条目 [{readable}] 失败: {e}")

        if texts:
            return "\n\n".join(t for t in texts if t)

        # 兜底：zip 本身就是 docx 结构（word/document.xml 在顶层）
        for info in infos:
            if "word/document.xml" in _readable_name(info):
                try:
                    data = _read_zip_entry_raw(zip_path, info)
                    return _xml_to_text(data)
                except Exception:
                    pass

    return ""


def _extract_docx(docx_bytes: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as dz:
            if "word/document.xml" in dz.namelist():
                return _xml_to_text(dz.read("word/document.xml"))
    except Exception:
        pass
    return ""


def _xml_to_text(xml_bytes: bytes) -> str:
    try:
        root = ET.fromstring(xml_bytes)
        return "".join(
            elem.text for elem in root.iter()
            if elem.tag.endswith("}t") and elem.text
        )
    except Exception:
        return ""


def _extract_pdf(pdf_bytes: bytes) -> str:
    """用 pdfminer.six 提取 PDF 文本；未安装则返回空"""
    try:
        from pdfminer.high_level import extract_text_to_fp
        from pdfminer.layout import LAParams
        buf = io.StringIO()
        extract_text_to_fp(io.BytesIO(pdf_bytes), buf, laparams=LAParams(), output_type="text")
        return buf.getvalue()
    except ImportError:
        print("  [WARN] 未安装 pdfminer.six，PDF 无法提取。运行: pip install pdfminer.six")
    except Exception as e:
        print(f"  [WARN] PDF 提取失败: {e}")
    return ""


# ──────────────────────────────────────────────
# 大模型分析
# ──────────────────────────────────────────────
def _build_prompt(record: ProjectRecord, spec: str) -> str:
    # 以公告文件全文为主要判断依据，项目标题为辅
    file_content = record.announcement_text.strip() if record.announcement_text else "（未能提取公告文件内容）"
    return f"""你是一个专业招投标顾问，需要判断某ECP采购公告是否适合玄华智能（北京织知玄华）参与投标。

## 玄华智能业务匹配规则（判断标准）
{spec}

## 待分析项目
**项目标题**: {record.name}
**项目编号**: {record.code}
**采购类型**: {record.project_type}
**采购人**: {record.purchaser}

## 公告文件原文（完整内容）
{file_content[:6000]}

---
请仔细阅读公告文件原文内容，结合项目标题，严格按照匹配规则进行判断。

## 输出要求
仅输出一个 JSON 对象，不含任何其他文字或代码块标记：
{{
  "is_match": true 或 false,
  "match_level": "高度匹配" 或 "边缘匹配" 或 "不匹配",
  "match_reason": "详细判定理由，需引用公告中的具体内容（200字以内）",
  "recommendation": "建议行动（50字以内）"
}}
"""


def _call_openai_compat(base_url: str, api_key: str, model: str, prompt: str) -> str:
    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=base_url)
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=1024,
    )
    return resp.choices[0].message.content or ""


def analyze_with_llm(record: ProjectRecord, spec: str) -> dict:
    prompt = _build_prompt(record, spec)
    raw = ""

    if LLM_PROVIDER == "qwen" and QWEN_API_KEY:
        try:
            raw = _call_openai_compat(QWEN_BASE_URL, QWEN_API_KEY, QWEN_MODEL, prompt)
        except Exception as e:
            print(f"  [WARN] Qwen 调用失败: {e}")

    elif LLM_PROVIDER == "anthropic" and ANTHROPIC_API_KEY:
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
            resp = client.messages.create(
                model=ANTHROPIC_MODEL,
                max_tokens=1024,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = resp.content[0].text
        except Exception as e:
            print(f"  [WARN] Anthropic 调用失败: {e}")

    elif LLM_PROVIDER == "openai" and OPENAI_API_KEY:
        try:
            raw = _call_openai_compat(
                "https://api.openai.com/v1", OPENAI_API_KEY, OPENAI_MODEL, prompt
            )
        except Exception as e:
            print(f"  [WARN] OpenAI 调用失败: {e}")

    if raw:
        # 去掉可能的 markdown 代码块
        clean = re.sub(r"```(?:json)?\s*|\s*```", "", raw).strip()
        # 提取第一个 { ... }
        m = re.search(r"\{[\s\S]*\}", clean)
        if m:
            try:
                return json.loads(m.group())
            except json.JSONDecodeError:
                print(f"  [WARN] LLM JSON 解析失败:\n{raw[:400]}")

    return _rule_based_analysis(record)


def _rule_based_analysis(record: ProjectRecord) -> dict:
    """无 LLM 时关键词兜底"""
    match_kw = [
        "AI课程", "智慧教学", "数字人", "在线课程", "企业培训", "知识图谱",
        "教育大模型", "课件", "微课", "AI教学", "培训平台", "学习管理",
        "数字化教学", "教学资源库", "虚拟讲师", "内训", "EMBER",
    ]
    exclude_kw = [
        "电气", "电缆", "备件", "继电器", "线缆", "仪器仪表", "工程机械",
        "建筑", "五金", "交换机", "配电柜", "精密空调", "电力", "供电",
        "电网", "输变电", "变电站", "测绘", "物资", "车辆", "物业",
        "危废", "安防", "医疗", "设备检测",
    ]
    txt = f"{record.name} {record.project_type} {record.purchaser} {record.announcement_text[:1000]}"
    matched = [k for k in match_kw if k in txt]
    excluded = [k for k in exclude_kw if k in txt]
    if matched and not excluded:
        return {"is_match": True,  "match_level": "高度匹配", "match_reason": f"关键词命中: {', '.join(matched)}", "recommendation": "建议参与投标"}
    if matched and excluded:
        return {"is_match": False, "match_level": "边缘匹配", "match_reason": f"匹配词: {', '.join(matched)}，排除词: {', '.join(excluded)}", "recommendation": "需人工评估"}
    return {"is_match": False, "match_level": "不匹配", "match_reason": f"未命中匹配关键词。排除词: {', '.join(excluded) or '无'}", "recommendation": "不建议投标"}


# ──────────────────────────────────────────────
# 报告生成
# ──────────────────────────────────────────────
def generate_report(record: ProjectRecord) -> Path:
    icon = {"高度匹配": "✅", "边缘匹配": "⚠️", "不匹配": "❌"}.get(record.match_level, "❓")
    content = f"""# ECP 采购公告分析报告

**分析时间**: {record.processed_at}

---

## 项目基本信息

| 字段 | 内容 |
|------|------|
| 项目名称 | {record.name} |
| 项目编号 | {record.code} |
| 项目状态 | {record.status} |
| 创建日期 | {record.create_date} |
| 采购人 | {record.purchaser} |
| 采购类型 | {record.project_type} |
| 采购文件获取截止时间 | {record.deadline} |
| 开启应答文件时间 | {record.open_time} |
| 开启应答文件地点 | {record.open_location} |
| 详情页 URL | {record.detail_url} |
| 公告文件下载地址 | {record.announcement_download_url} |
| 本地文件 | {record.announcement_file} |

---

## 匹配判定结果

### {icon} {record.match_level}

**判定理由**: {record.match_reason}

**建议行动**: {record.recommendation}

---

## 公告文件正文

```
{record.announcement_text[:4000] if record.announcement_text else "未能提取公告文件内容"}
```
"""
    safe = re.sub(r"[^\w\-]", "_", record.code)
    path = REPORTS_DIR / f"{record.create_date}_{safe}.md"
    path.write_text(content, encoding="utf-8")
    return path


# ──────────────────────────────────────────────
# 飞书通知
# ──────────────────────────────────────────────
def send_feishu(record: ProjectRecord) -> bool:
    """向飞书机器人 webhook 发送项目通知，成功返回 True"""
    import urllib.request

    if not FEISHU_WEBHOOK:
        print("    [WARN] 未配置 FEISHU_WEBHOOK，跳过发送")
        return False

    icon = {"高度匹配": "✅", "边缘匹配": "⚠️", "不匹配": "❌"}.get(record.match_level, "❓")

    payload = json.dumps(
        {
            "msg_type": "text",
            "content": {
                "name":                      record.name,
                "status":                    record.status,
                "code":                      record.code,
                "project_type":              record.project_type or "—",
                "deadline":                  record.deadline or "—",
                "open_time":                 record.open_time or "—",
                "announcement_download_url": record.announcement_download_url or "—",
                "detail_url":                record.detail_url or "—",
                "match_level":               record.match_level,
                "match_icon":                icon,
                "match_reason":              record.match_reason,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")

    try:
        req = urllib.request.Request(
            FEISHU_WEBHOOK,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if body.get("StatusCode") == 0 or body.get("code") == 0:
                return True
            print(f"    [WARN] 飞书返回异常: {body}")
            return False
    except Exception as e:
        print(f"    [WARN] 飞书发送失败: {e}")
        return False


# ──────────────────────────────────────────────
# 主轮询流程
# ──────────────────────────────────────────────
def run_once(today: str, records: dict[str, ProjectRecord], spec: str) -> dict[str, ProjectRecord]:
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 开始抓取 {today} 的采购公告...")

    try:
        today_items = fetch_today_projects(today)
    except Exception as e:
        print(f"  [ERROR] 抓取列表失败: {e}")
        return records

    new_items = [
        item for item in today_items
        if record_key(today, item["code"]) not in records
    ]
    print(f"  新增（未处理）: {len(new_items)} 条 / 今日共 {len(today_items)} 条")

    if not new_items:
        print("  无新项目，本轮结束。")
        return records

    for item in new_items:
        code = item["code"]
        key = record_key(today, code)
        print(f"\n  ── [{code}] {item['name'][:60]}")

        rec = ProjectRecord(
            code=code,
            name=item["name"],
            status=item["status"],
            create_date=today,
            detail_url=item.get("detail_url", ""),
        )

        # ① 详情页字段
        is_change_notice = False
        try:
            detail = fetch_project_detail(rec.detail_url)
            rec.purchaser                  = detail.get("purchaser", "")
            rec.project_type               = detail.get("project_type", "")
            rec.deadline                   = detail.get("deadline", "")
            rec.open_time                  = detail.get("open_time", "")
            rec.open_location              = detail.get("open_location", "")
            rec.announcement_download_url  = detail.get("announcement_download_url", "")
            is_change_notice               = bool(detail.get("is_change_notice", False))
            page_type = "变更公告" if is_change_notice else "采购公告"
            print(f"    页面类型: {page_type} | 采购人: {rec.purchaser[:25] or '未知'} | 类型: {rec.project_type or '未知'}")
        except Exception as e:
            print(f"    [WARN] 详情页抓取失败: {e}")

        # ② 下载公告文件（变更公告页会同时下载原公告和变更公告）
        ann_paths: list[Path] = []
        try:
            ann_paths, dl_url = download_announcement(rec.detail_url, code, is_change_notice)
            if ann_paths:
                # 以第一个（原公告）为主文件，后续合并所有文本
                rec.announcement_file = str(ann_paths[0])
                if dl_url and not rec.announcement_download_url:
                    rec.announcement_download_url = dl_url
                sizes = "+".join(f"{p.stat().st_size // 1024}KB" for p in ann_paths)
                names = ", ".join(p.name for p in ann_paths)
                print(f"    已下载: {names} ({sizes})")
            else:
                print("    [WARN] 公告文件下载失败")
        except Exception as e:
            print(f"    [WARN] 下载公告失败: {e}")

        # ③ 提取正文（合并所有下载文件的文本）
        if rec.announcement_file:
            try:
                file_list = ann_paths if ann_paths else [Path(rec.announcement_file)]
                all_texts = [t for p in file_list if (t := extract_file_text(p))]
                combined = "\n\n---\n\n".join(all_texts)
                rec.announcement_text = combined
                print(f"    正文提取: {len(combined)} 字（{len(all_texts)} 个文件）")
            except Exception as e:
                print(f"    [WARN] 提取正文失败: {e}")

        # ④ 大模型分析（以公告全文+项目标题为依据）
        try:
            result = analyze_with_llm(rec, spec)
            rec.is_match       = result.get("is_match", False)
            rec.match_level    = result.get("match_level", "不匹配")
            rec.match_reason   = result.get("match_reason", "")
            rec.recommendation = result.get("recommendation", "")
            print(f"    判定: {rec.match_level}（{'✅可投' if rec.is_match else '❌不投'}）")
        except Exception as e:
            print(f"    [WARN] LLM 分析失败: {e}")

        # ⑤ 生成报告并持久化
        try:
            rec.processed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            rec.report_file = str(generate_report(rec))
            print(f"    报告: {rec.report_file}")
        except Exception as e:
            print(f"    [WARN] 生成报告失败: {e}")

        records[key] = rec
        save_records(records)

    # 本轮处理完毕后，发送所有 send_status=0 的项目到飞书
    if FEISHU_WEBHOOK:
        for key, rec in records.items():
            if rec.send_status == 0:
                print(f"\n  发送飞书通知: [{rec.code}] {rec.name[:40]}...")
                if send_feishu(rec):
                    rec.send_status = 1
                    print("    发送成功 ✅")
                else:
                    print("    发送失败，下次重试")
        save_records(records)

    # 本轮所有项目处理完毕，清空 downloads 目录
    try:
        deleted = 0
        for f in DOWNLOAD_DIR.iterdir():
            if f.is_file():
                f.unlink()
                deleted += 1
        if deleted:
            print(f"\n  已清空 downloads 目录（{deleted} 个文件）")
    except Exception as e:
        print(f"\n  [WARN] 清空 downloads 失败: {e}")

    return records


# ──────────────────────────────────────────────
# 入口
# ──────────────────────────────────────────────
def main():
    import argparse

    parser = argparse.ArgumentParser(description="ECP 采购公告监控（每30分钟轮询）")
    parser.add_argument("--once",     action="store_true", help="只运行一次后退出")
    parser.add_argument("--date",     type=str,            help="指定日期 YYYY-MM-DD（默认今天）")
    parser.add_argument("--interval", type=int, default=POLL_INTERVAL,
                        help=f"轮询间隔秒数（默认 {POLL_INTERVAL}）")
    args = parser.parse_args()

    spec = SPEC_FILE.read_text(encoding="utf-8") if SPEC_FILE.exists() else ""
    if not spec:
        print("[WARN] spec.md 未找到，将使用关键词规则兜底匹配")

    records = load_records()
    print(f"已加载 {len(records)} 条历史记录")

    run_count = 0
    while True:
        today = args.date or datetime.now().strftime("%Y-%m-%d")
        records = run_once(today, records, spec)
        run_count += 1

        if args.once:
            print("\n[--once] 完成，退出。")
            break

        wait = args.interval
        print(f"\n本轮完成（第{run_count}次），{wait // 60} 分钟后再次执行… Ctrl+C 退出")
        try:
            time.sleep(wait)
        except KeyboardInterrupt:
            print("\n收到中断，退出。")
            break


if __name__ == "__main__":
    main()
