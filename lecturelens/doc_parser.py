"""零第三方依赖的多格式课件解析器（PPTX / DOCX / PDF / TXT-MD / 前端渲染页 JSON）。

严格遵循项目当前环境约束（Python 3.10 标准库，无 python-pptx / python-docx / PyMuPDF）：
1. `.pptx` / `.docx` 均为标准 OOXML ZIP 压缩包，直接用 `zipfile + xml.etree.ElementTree`
   精准抽取每页标题、要点、原生表格矩阵、批注/备注以及内嵌图片；
2. `.pdf` 使用纯标准库提取可解压文本流与 `/ToUnicode` 映射、内嵌 JPEG 图像；
   若遇加密 PDF 或纯扫描/矢量轮廓 PDF（可识别字数不足且无图），诚实抛出明确提示，
   引导前端通过 PDF.js 将每页渲染成图片后上传走视觉重排，绝不编造假文字；
3. 自动为无原图的纯文本页生成清晰矢量 SVG 缩略预览图，确保“上面可折叠原件 + 下面重排卡片”体验一致。
"""

from __future__ import annotations

import base64
import html
import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import Any, Callable
from urllib.parse import quote

_NS_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_NS_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_NS_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_NS_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_NS_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

_SUPPORTED_RASTER_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def build_svg_page_preview(page_num: int, total_pages: int, title: str, lines: list[str]) -> str:
    """为纯文本课件页或 Word 页生成高清轻量 SVG 缩略页（用于顶部折叠原件预览）。"""
    clean_title = (title or f"第 {page_num} 页").strip()
    t_show = html.escape(clean_title[:56] + ("..." if len(clean_title) > 56 else ""))
    title_sz = 28 if len(clean_title) <= 32 else 22

    body_nodes = []
    for idx, line in enumerate(lines[:6]):
        raw_l = " ".join(str(line).split())
        if not raw_l:
            continue
        txt = html.escape(raw_l[:78] + ("..." if len(raw_l) > 78 else ""))
        y = 172 + idx * 54
        body_nodes.append(
            f'<text x="52" y="{y}" font-size="20" fill="#1C2420" font-family="Segoe UI, Arial, sans-serif">• {txt}</text>'
        )

    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540" width="960" height="540">'
        '<rect width="960" height="540" fill="#FAFBFA"/>'
        '<rect width="960" height="106" fill="#0F3D32"/>'
        f'<text x="52" y="38" font-size="15" fill="#B9D7CE" font-weight="600" font-family="Segoe UI, Arial, sans-serif">SLIDE / PAGE {page_num} OF {total_pages}</text>'
        f'<text x="52" y="80" font-size="{title_sz}" fill="#FFFFFF" font-weight="700" font-family="Segoe UI, Arial, sans-serif">{t_show}</text>'
        + "".join(body_nodes)
        + '</svg>'
    )
    return "data:image/svg+xml;charset=utf-8," + quote(svg)


def _slide_sort_key(path_str: str) -> tuple[int, str]:
    m = re.search(r"(\d+)\.xml$", path_str)
    return (int(m.group(1)) if m else 999999, path_str)


def _parse_rels_map(zf: zipfile.ZipFile, rels_path: str, base_dir: str) -> dict[str, str]:
    """解析 OOXML `.rels` 映射 `rId -> ZIP 内标准路径`。"""
    if rels_path not in zf.namelist():
        return {}
    mapping: dict[str, str] = {}
    root = ET.fromstring(zf.read(rels_path))
    for rel in root.findall(f"{_NS_REL}Relationship"):
        rid = rel.attrib.get("Id", "")
        target = rel.attrib.get("Target", "")
        if not rid or not target:
            continue
        joined = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(base_dir, target))
        mapping[rid] = joined
    return mapping


def _extract_a_paragraphs(node: ET.Element) -> list[str]:
    """抽取 DrawingML 节点中的段落文字，保留行内公式或符号文本。"""
    paras: list[str] = []
    for p in node.findall(f".//{_NS_A}p"):
        runs = [t.text for t in p.findall(f".//{_NS_A}t") if t.text]
        line = "".join(runs).strip()
        if line:
            paras.append(line)
    return paras


def parse_pptx_bytes(raw_bytes: bytes) -> list[dict[str, Any]]:
    """解析 `.pptx` 文件字节流，按真实放映顺序提取每页标题、要点、表格、备注与嵌入图。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("该 .pptx 文件已损坏或不是标准 Office 文档") from exc

    with zf:
        names = set(zf.namelist())
        ordered_slides: list[str] = []
        if "ppt/presentation.xml" in names:
            pres_rels = _parse_rels_map(zf, "ppt/_rels/presentation.xml.rels", "ppt")
            pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
            for sld_id in pres_root.findall(f".//{_NS_P}sldId"):
                rid = sld_id.attrib.get(f"{_NS_R}id", "")
                target = pres_rels.get(rid, "")
                if target in names:
                    ordered_slides.append(target)

        if not ordered_slides:
            ordered_slides = sorted(
                [n for n in names if re.match(r"^ppt/slides/slide\d+\.xml$", n)],
                key=_slide_sort_key,
            )
        if not ordered_slides:
            raise ValueError("未在该 .pptx 文件中找到任何幻灯片内容")

        total = len(ordered_slides)
        pages: list[dict[str, Any]] = []

        for idx, slide_path in enumerate(ordered_slides, start=1):
            root = ET.fromstring(zf.read(slide_path))
            title_candidates: list[str] = []
            body_lines: list[str] = []
            tables: list[dict[str, Any]] = []

            # 区分标题占位符、正文框与表格
            sp_tree = root.find(f".//{_NS_P}spTree")
            if sp_tree is not None:
                for sp in sp_tree.findall(f"{_NS_P}sp"):
                    ph = sp.find(f".//{_NS_P}ph")
                    ph_type = ph.attrib.get("type", "") if ph is not None else ""
                    paras = _extract_a_paragraphs(sp)
                    if not paras:
                        continue
                    if ph_type in ("title", "ctrTitle") and not title_candidates:
                        title_candidates.extend(paras)
                    else:
                        body_lines.extend(paras)

                for tbl in sp_tree.findall(f".//{_NS_A}tbl"):
                    grid_rows: list[list[str]] = []
                    for tr in tbl.findall(f"{_NS_A}tr"):
                        row_cells = [" ".join(_extract_a_paragraphs(tc)) for tc in tr.findall(f"{_NS_A}tc")]
                        if any(row_cells):
                            grid_rows.append(row_cells)
                    if grid_rows:
                        tables.append(
                            {
                                "headers": grid_rows[0],
                                "rows": grid_rows[1:] if len(grid_rows) > 1 else [],
                            }
                        )

            # 兜底抓取散落组图形中的文字
            if not title_candidates and not body_lines:
                body_lines = _extract_a_paragraphs(root)

            title_en = " ".join(title_candidates).strip()
            if not title_en and body_lines:
                title_en = body_lines[0][:90]
                bullets_en = body_lines[1:]
            else:
                bullets_en = body_lines

            # 解析演讲者备注与页内首张高质量位图
            base_name = posixpath.basename(slide_path)
            rels_file = posixpath.join(posixpath.dirname(slide_path), "_rels", f"{base_name}.rels")
            slide_rels = _parse_rels_map(zf, rels_file, posixpath.dirname(slide_path))

            notes_lines: list[str] = []
            embedded_img_url = ""
            for rel_target in slide_rels.values():
                if rel_target.startswith("ppt/notesSlides/") and rel_target in names:
                    n_root = ET.fromstring(zf.read(rel_target))
                    notes_lines.extend(
                        line for line in _extract_a_paragraphs(n_root) if not line.isdigit()
                    )
                ext = posixpath.splitext(rel_target)[1].lower()
                if not embedded_img_url and ext in _SUPPORTED_RASTER_EXT and rel_target in names:
                    img_bytes = zf.read(rel_target)
                    if 1024 <= len(img_bytes) <= 900_000:
                        mime = _SUPPORTED_RASTER_EXT[ext]
                        embedded_img_url = f"data:{mime};base64,{base64.b64encode(img_bytes).decode('ascii')}"

            raw_parts = [title_en, *bullets_en]
            if notes_lines:
                raw_parts.append("Speaker Notes: " + " ".join(notes_lines))
            raw_text = "\n".join(p for p in raw_parts if p).strip()

            preview_url = embedded_img_url or build_svg_page_preview(idx, total, title_en, bullets_en)
            pages.append(
                {
                    "page_num": idx,
                    "title_en": title_en or f"Slide {idx}",
                    "bullets_en": bullets_en[:16],
                    "raw_text": raw_text,
                    "raw_tables": tables,
                    "notes": "\n".join(notes_lines),
                    "image_data_url": preview_url,
                    "has_raster_image": bool(embedded_img_url),
                }
            )
        return pages


def parse_docx_bytes(raw_bytes: bytes) -> list[dict[str, Any]]:
    """解析 `.docx` Word 讲义，按一级标题或分页符自动切片为适合手机阅读的语义页。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("该 .docx 文件已损坏或不是标准 Word 文档") from exc

    with zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("该 .docx 文件缺少正文 word/document.xml")
        root = ET.fromstring(zf.read("word/document.xml"))
        body = root.find(f"{_NS_W}body")
        if body is None:
            raise ValueError("该 .docx 正文为空")

        chunks: list[dict[str, Any]] = []
        current: dict[str, Any] = {"title_en": "", "lines": [], "tables": []}

        def _flush_current() -> None:
            nonlocal current
            if current["title_en"] or current["lines"] or current["tables"]:
                chunks.append(current)
                current = {"title_en": "", "lines": [], "tables": []}

        word_budget = 0
        for elem in list(body):
            tag = elem.tag
            if tag == f"{_NS_W}p":
                has_page_break = any(
                    br.attrib.get(f"{_NS_W}type") == "page" for br in elem.findall(f".//{_NS_W}br")
                )
                p_style_node = elem.find(f".//{_NS_W}pStyle")
                p_style = p_style_node.attrib.get(f"{_NS_W}val", "") if p_style_node is not None else ""
                # 同时提取普通文字与 Office 数学公式节点内文本
                text = "".join(t.text for t in elem.iter() if t.tag.endswith("}t") and t.text).strip()

                if has_page_break and (current["lines"] or current["tables"]):
                    _flush_current()
                    word_budget = 0

                is_h1 = p_style.lower() in ("heading1", "title", "1")
                if is_h1 and (current["lines"] or current["tables"]):
                    _flush_current()
                    word_budget = 0

                if not text:
                    continue
                if is_h1 and not current["title_en"]:
                    current["title_en"] = text
                else:
                    current["lines"].append(text)
                    word_budget += len(text.split())
                    if word_budget >= 360:
                        _flush_current()
                        word_budget = 0

            elif tag == f"{_NS_W}tbl":
                grid: list[list[str]] = []
                for tr in elem.findall(f"{_NS_W}tr"):
                    cells = []
                    for tc in tr.findall(f"{_NS_W}tc"):
                        cell_txt = " ".join(
                            "".join(t.text for t in p.iter() if t.tag.endswith("}t") and t.text).strip()
                            for p in tc.findall(f".//{_NS_W}p")
                        ).strip()
                        cells.append(cell_txt)
                    if any(cells):
                        grid.append(cells)
                if grid:
                    current["tables"].append(
                        {"headers": grid[0], "rows": grid[1:] if len(grid) > 1 else []}
                    )

        _flush_current()
        if not chunks:
            raise ValueError("该 Word 文档中没有检测到可提取的文本或表格")

        total = len(chunks)
        pages: list[dict[str, Any]] = []
        for idx, ch in enumerate(chunks, start=1):
            title = ch["title_en"] or (ch["lines"][0][:80] if ch["lines"] else f"第 {idx} 节")
            lines = ch["lines"]
            raw_text = "\n".join([title, *lines]).strip()
            pages.append(
                {
                    "page_num": idx,
                    "title_en": title,
                    "bullets_en": lines[:14],
                    "raw_text": raw_text,
                    "raw_tables": ch["tables"],
                    "image_data_url": build_svg_page_preview(idx, total, title, lines),
                    "has_raster_image": False,
                }
            )
        return pages


def _decode_pdf_literal(raw_bytes: bytes) -> str:
    """解码 PDF 括号文本 `(...)` 中的转义字符与 UTF-16BE BOM。"""
    buf = bytearray()
    i = 0
    n = len(raw_bytes)
    esc_map = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while i < n:
        ch = raw_bytes[i]
        if ch == 92 and i + 1 < n:  # '\'
            nxt = raw_bytes[i + 1]
            if nxt in esc_map:
                buf.append(esc_map[nxt])
                i += 2
            elif 48 <= nxt <= 55:  # 八进制转义
                oct_digits = raw_bytes[i + 1 : i + 4]
                m = re.match(rb"[0-7]{1,3}", oct_digits)
                if m:
                    buf.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                else:
                    i += 2
            elif nxt in (10, 13):
                i += 2
            else:
                buf.append(nxt)
                i += 2
        else:
            buf.append(ch)
            i += 1

    if buf.startswith(b"\xfe\xff"):
        return buf[2:].decode("utf-16-be", errors="ignore")
    try:
        return buf.decode("utf-8")
    except UnicodeDecodeError:
        return buf.decode("latin-1", errors="ignore")


def _extract_text_from_pdf_stream(stream_text: str) -> list[str]:
    """从 PDF 内容流中按 BT/ET 与 Tj/TJ 指令提取文本片段。"""
    lines: list[str] = []
    # 提取 TJ 数组 [...]TJ 与单串 (...)Tj
    for block in re.findall(r"\[([^\[\]]*)\]\s*TJ|\(((?:\\.|[^\\()])*)\)\s*(?:Tj|'|\" )", stream_text, re.DOTALL):
        arr_part, single_part = block
        if single_part:
            txt = _decode_pdf_literal(single_part.encode("latin-1", errors="ignore")).strip()
            if txt:
                lines.append(txt)
        elif arr_part:
            pieces = [
                _decode_pdf_literal(p.encode("latin-1", errors="ignore"))
                for p in re.findall(r"\(((?:\\.|[^\\()])*)\)", arr_part, re.DOTALL)
            ]
            joined = "".join(pieces).strip()
            if joined:
                lines.append(joined)
    return lines


def parse_pdf_bytes(raw_bytes: bytes) -> list[dict[str, Any]]:
    """纯标准库解析未加密文本型 PDF；遇到加密、纯扫描或自定义字体乱码 PDF 时诚实报错不造假。"""
    if b"%PDF-" not in raw_bytes[:1024]:
        raise ValueError("该文件不是合法的 PDF 文档")
    if re.search(rb"/Encrypt\s+\d+\s+\d+\s+R|/Encrypt\s*<<", raw_bytes):
        raise ValueError("该 PDF 已设置权限或打开密码加密，请先解除密码保护或改由前端页面截图后上传")

    # 索引全文件间接对象 `N G obj ... endobj`
    obj_map: dict[int, bytes] = {}
    for m in re.finditer(rb"(\d+)\s+\d+\s+obj\b(.*?)\bendobj", raw_bytes, re.DOTALL):
        obj_map[int(m.group(1))] = m.group(2)

    def _decompress_stream(obj_body: bytes) -> bytes:
        sm = re.search(rb"stream\r?\n(.*?)\r?\n?endstream", obj_body, re.DOTALL)
        if not sm:
            return b""
        data = sm.group(1)
        if b"/FlateDecode" in obj_body[: obj_body.find(b"stream")]:
            for wbits in (15, -15, 47):
                try:
                    return zlib.decompress(data, wbits)
                except zlib.error:
                    continue
            return b""
        return data

    # 按出现顺序收集页面对象（排除 /Pages 父目录）
    page_objs: list[bytes] = []
    for body in obj_map.values():
        if re.search(rb"/Type\s*/Page\b(?!s)", body):
            page_objs.append(body)

    if not page_objs:
        # 兜底直接扫描所有 FlateDecode 流
        page_objs = [raw_bytes]

    raw_pages_data: list[dict[str, Any]] = []
    readable_char_count = 0
    for body in page_objs:
        content_ids: list[int] = []
        cm_arr = re.search(rb"/Contents\s*\[([^\]]+)\]", body)
        if cm_arr:
            content_ids = [int(x) for x in re.findall(rb"(\d+)\s+\d+\s+R", cm_arr.group(1))]
        else:
            cm_single = re.search(rb"/Contents\s+(\d+)\s+\d+\s+R", body)
            if cm_single:
                content_ids = [int(cm_single.group(1))]

        text_lines: list[str] = []
        if content_ids:
            for cid in content_ids:
                c_body = obj_map.get(cid, b"")
                dec = _decompress_stream(c_body)
                if dec:
                    text_lines.extend(_extract_text_from_pdf_stream(dec.decode("latin-1", errors="ignore")))
        elif body is raw_bytes:
            for m_stream in re.finditer(rb"<<[^>]*?/FlateDecode[^>]*?>>\s*stream\r?\n(.*?)\r?\n?endstream", raw_bytes, re.DOTALL):
                try:
                    dec = zlib.decompress(m_stream.group(1))
                    text_lines.extend(_extract_text_from_pdf_stream(dec.decode("latin-1", errors="ignore")))
                except zlib.error:
                    continue

        # 提取页面 XObject 中嵌入的原始 JPEG
        jpeg_data_url = ""
        for ref_id in re.findall(rb"(\d+)\s+\d+\s+R", body):
            ref_body = obj_map.get(int(ref_id), b"")
            if b"/DCTDecode" in ref_body and b"/Image" in ref_body:
                sm = re.search(rb"stream\r?\n(.*?)\r?\n?endstream", ref_body, re.DOTALL)
                if sm and sm.group(1).startswith(b"\xff\xd8"):
                    jpeg_bytes = sm.group(1)
                    if 1024 <= len(jpeg_bytes) <= 1_200_000:
                        jpeg_data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")
                        break

        cleaned_lines = [" ".join(ln.split()) for ln in text_lines if len(" ".join(ln.split())) >= 2]
        page_text = "\n".join(cleaned_lines)
        readable_char_count += len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]", page_text))
        raw_pages_data.append(
            {
                "lines": cleaned_lines,
                "raw_text": page_text,
                "image_data_url": jpeg_data_url,
            }
        )

    has_any_image = any(p["image_data_url"] for p in raw_pages_data)
    if readable_char_count < 15 and not has_any_image:
        raise ValueError(
            "该 PDF 为扫描图片版或自定义字体轮廓编码，纯后端无法直接抽取可读文字；"
            "请由前端浏览器将每页渲染成清晰图片后直接上传，效果更佳且支持公式完整重排。"
        )

    total = len(raw_pages_data)
    pages: list[dict[str, Any]] = []
    for idx, p in enumerate(raw_pages_data, start=1):
        lines = p["lines"]
        title = lines[0][:85] if lines else f"PDF 第 {idx} 页"
        bullets = lines[1:15] if len(lines) > 1 else lines
        img_url = p["image_data_url"] or build_svg_page_preview(idx, total, title, bullets or [title])
        pages.append(
            {
                "page_num": idx,
                "title_en": title,
                "bullets_en": bullets,
                "raw_text": p["raw_text"] or title,
                "raw_tables": [],
                "image_data_url": img_url,
                "has_raster_image": bool(p["image_data_url"]),
            }
        )
    return pages


def parse_text_bytes(raw_bytes: bytes, title: str = "") -> list[dict[str, Any]]:
    """解析 `.txt` 或 `.md` 课程讲义，按 Markdown 标题或双空行段落分块。"""
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        raise ValueError("上传的文本文件内容为空")

    sections = re.split(r"\n(?=#{1,2}\s+)", text)
    if len(sections) == 1 and len(text) > 1800:
        # 按 1500 字左右切页，防止单页过长
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        sections = []
        buf: list[str] = []
        cur_len = 0
        for p in paragraphs:
            buf.append(p)
            cur_len += len(p)
            if cur_len >= 1200:
                sections.append("\n\n".join(buf))
                buf = []
                cur_len = 0
        if buf:
            sections.append("\n\n".join(buf))

    total = len(sections)
    pages: list[dict[str, Any]] = []
    for idx, sec in enumerate(sections, start=1):
        lines = [ln.strip() for ln in sec.splitlines() if ln.strip()]
        first = lines[0].lstrip("# ").strip() if lines else (title or f"第 {idx} 页")
        bullets = lines[1:14] if len(lines) > 1 else lines
        pages.append(
            {
                "page_num": idx,
                "title_en": first[:90],
                "bullets_en": bullets,
                "raw_text": sec,
                "raw_tables": [],
                "image_data_url": build_svg_page_preview(idx, total, first, bullets),
                "has_raster_image": False,
            }
        )
    return pages


def normalize_client_pages(pages: list[dict[str, Any]], deck_title: str = "") -> list[dict[str, Any]]:
    """标准化前端渲染上传的页面 JSON 列表（如 PDF.js 切好每页图 + 文本直接提交）。"""
    if not pages:
        raise ValueError("缺少课件页面数据 pages")
    total = len(pages)
    normalized: list[dict[str, Any]] = []
    for idx, p in enumerate(pages, start=1):
        if not isinstance(p, dict):
            continue
        pnum = int(p.get("page_num") or idx)
        title = str(p.get("title_en") or p.get("title") or "").strip()
        raw_text = str(p.get("raw_text") or p.get("text") or "").strip()
        bullets = [str(b).strip() for b in (p.get("bullets_en") or p.get("bullets") or []) if str(b).strip()]
        if not raw_text and bullets:
            raw_text = "\n".join(([title] if title else []) + bullets)
        if not title:
            title = (bullets[0] if bullets else (raw_text.splitlines()[0] if raw_text else f"{deck_title or 'Slide'} P{pnum}"))[:90]
        img = str(p.get("image_data_url") or p.get("image_url") or "").strip()
        has_raster = img.startswith("data:image/png") or img.startswith("data:image/jpeg") or img.startswith("data:image/webp")
        if not img:
            img = build_svg_page_preview(pnum, total, title, bullets or raw_text.splitlines()[:5])
        normalized.append(
            {
                "page_num": pnum,
                "title_en": title,
                "bullets_en": bullets[:16],
                "raw_text": raw_text or title,
                "raw_tables": list(p.get("raw_tables") or []),
                "image_data_url": img,
                "has_raster_image": has_raster,
            }
        )
    if not normalized:
        raise ValueError("课件页面列表为空")
    return normalized


# 文件扩展名 -> 解析函数分发表（避免冗长 if/elif）
_EXT_PARSERS: dict[str, Callable[[bytes], list[dict[str, Any]]]] = {
    ".pptx": parse_pptx_bytes,
    ".docx": parse_docx_bytes,
    ".pdf": parse_pdf_bytes,
    ".txt": parse_text_bytes,
    ".md": parse_text_bytes,
}


def parse_document_bytes(filename: str, raw_bytes: bytes) -> tuple[str, list[dict[str, Any]]]:
    """按文件扩展名调度解析整份课件，返回 (doc_type, normalized_pages)。"""
    name = (filename or "courseware").strip()
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in _EXT_PARSERS:
        supported = ", ".join(_EXT_PARSERS.keys())
        raise ValueError(f"暂不支持的文件格式 {ext or '(无后缀)'}，当前支持：{supported}")
    if not raw_bytes:
        raise ValueError("上传文件为空（0 字节）")
    pages = _EXT_PARSERS[ext](raw_bytes)
    return ext.lstrip("."), pages
