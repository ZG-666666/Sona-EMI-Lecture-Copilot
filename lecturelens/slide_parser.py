"""LectureLens 课件加载、拍图视觉解析与 5 类语义积木重排（Semantic Block Reflow）引擎。

严格遵循诚实边界原则：
1. 对复杂公式/表格密布的课件或实拍照片，不再把中文硬贴在歪斜原图上造成遮挡乱码，
   而是拆解为 5 类标准语义积木卡片（`callout`、`prose`、`formula`、`table`、`steps`），
   配合上方可折叠原图锚点，支持「纯净中文精读 / 中英双语对照」无缝切换；
2. 若未配置 API Key 或方舟控制台未开通模型（ModelNotOpen），严禁编造翻译结果，
   必须保留高清裁剪图并显式返回错误状态说明；
3. 兼容旧版 `title / title_zh / bullets / bullets_zh / hot_words / glossary` 字段，保证向后平滑。
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import aiohttp

from lecturelens.core import ACADEMIC_DICTIONARY, SlideCard, build_corpus_from_slide

_RASTER_PREFIXES = ("data:image/png", "data:image/jpeg", "data:image/jpg", "data:image/webp")

_REFLOW_SYSTEM_PROMPT = (
    "You are a bilingual university STEM teaching assistant transforming an English slide or lecture page "
    "into a clean, slide-mirror Chinese study layout JSON.\n"
    "Rules:\n"
    "1. STRICT VISUAL ORDER: Preserve the EXACT top-to-bottom reading order and visual hierarchy of the original slide! "
    "Do NOT reorder corner callouts or bottom takeaways to the top—keep every section, bullet list, formula, table, "
    "diagram flow, and callout box in the exact position it appears on the original slide.\n"
    "2. NO INVENTED HEADINGS: If a bullet section on the original slide has no subheading, leave `title_zh` as an empty "
    'string "" (never invent boilerplate labels like "本页要点" or "核心内容").\n'
    "3. Preserve every math formula accurately in LaTeX (`latex` field) and provide BOTH English (`intuition_en`) and plain Chinese "
    "(`intuition_zh`) intuition plus each key symbol (`symbols`: [{\"sym\": \"...\", \"meaning_en\": \"...\", \"meaning_zh\": \"...\"}]).\n"
    "4. Put comparison data into native `table` blocks (`headers_en`, `headers_zh`, `rows`).\n"
    "5. Put multi-step pipelines or diagrams into ordered `steps` blocks (`steps`: [{\"en\": \"...\", \"zh\": \"...\"}]).\n"
    "6. Put regular bullet points into `prose` blocks (`title_zh`, `items`: [{\"en\": \"...\", \"zh\": \"...\"}]), "
    "keeping each item's `en` faithful to the original bullet and `zh` crisp and natural.\n"
    "7. Put side notes, exam warnings, or boxed conclusions into `callout` blocks at their actual position on the slide.\n"
    "8. CRITICAL JSON rule: every LaTeX backslash MUST be double-escaped (e.g. `\\\\cdots`, `\\\\frac`, `\\\\sum`, `\\\\theta`, `\\\\beta`).\n"
    "Return ONLY valid JSON (no markdown fence) matching this exact schema:\n"
    "{\n"
    '  "title_en": "string",\n'
    '  "title_zh": "concise Chinese slide title",\n'
    '  "summary_en": "1-sentence core takeaway in English (empty string if slide is only a title/cover)",\n'
    '  "summary_zh": "1-sentence core takeaway in Chinese (empty string if slide is only a title/cover)",\n'
    '  "blocks": [\n'
    '    {"type": "prose", "title_en": "optional", "title_zh": "optional original section heading or empty string", "items": [{"en": "string", "zh": "string"}]},\n'
    '    {"type": "formula", "title_en": "optional", "title_zh": "optional heading or empty", "latex": "LaTeX math", "intuition_en": "concise English intuition", "intuition_zh": "plain Chinese intuition", '
    '"symbols": [{"sym": "symbol", "meaning_en": "English meaning", "meaning_zh": "Chinese meaning"}], "en": "optional raw formula context"},\n'
    '    {"type": "table", "title_zh": "optional heading or empty", "headers_en": ["..."], "headers_zh": ["..."], "rows": [["..."]], "footnote_zh": "optional"},\n'
    '    {"type": "steps", "title_zh": "optional heading or empty", "steps": [{"en": "string", "zh": "string"}]},\n'
    '    {"type": "callout", "level": "warning|tip", "title_zh": "string", "en": "string", "zh": "string"}\n'
    "  ],\n"
    '  "hot_words": ["English technical term", "..."],\n'
    '  "glossary": {"English Term": "精准中文译名"}\n'
    "}"
)


def load_preset_decks(decks_path: Path) -> list[dict[str, Any]]:
    """读取本地结构化课程课件库。"""
    if not decks_path.exists():
        return []
    return json.loads(decks_path.read_text(encoding="utf-8"))


def _is_raster_image(data_url: str | None) -> bool:
    s = (data_url or "").strip().lower()
    return any(s.startswith(p) for p in _RASTER_PREFIXES)


def _offline_glossary_hints(bullets_en: list[str]) -> list[str]:
    out = []
    for b in bullets_en:
        hits = [
            f"{entry['term']}={entry['zh']}"
            for k, entry in ACADEMIC_DICTIONARY.items()
            if len(k) >= 4 and k in b.casefold()
        ]
        out.append(f"{b}  [{' · '.join(hits[:4])}]" if hits else b)
    return out


def normalize_reflow_payload(raw: dict[str, Any], *, fallback_title: str = "") -> dict[str, Any]:
    """清洗并标准化大模型输出的 5 类积木 JSON，并衍生兼容旧版 UI 的 bullets_en/bullets_zh。"""
    title_en = str(raw.get("title_en") or raw.get("title") or fallback_title or "Untitled Slide").strip()
    title_zh = str(raw.get("title_zh") or title_en).strip()
    summary_en = str(raw.get("summary_en") or "").strip()
    summary_zh = str(raw.get("summary_zh") or "").strip()

    normalized_blocks: list[dict[str, Any]] = []
    bullets_en: list[str] = []
    bullets_zh: list[str] = []

    raw_blocks = raw.get("blocks")
    if isinstance(raw_blocks, list):
        for blk in raw_blocks[:16]:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "prose").strip().lower()
            if btype == "callout":
                en = str(blk.get("en") or "").strip()
                zh = str(blk.get("zh") or "").strip()
                tzh = str(blk.get("title_zh") or "重点提示").strip()
                if en or zh:
                    normalized_blocks.append(
                        {
                            "type": "callout",
                            "level": "warning" if str(blk.get("level")) == "warning" else "tip",
                            "title_zh": tzh,
                            "en": en,
                            "zh": zh or en,
                        }
                    )
                    if en:
                        bullets_en.append(en)
                    if zh:
                        bullets_zh.append(f"【{tzh}】{zh}")
            elif btype == "formula":
                latex = str(blk.get("latex") or blk.get("en") or "").strip()
                intuition_en = str(blk.get("intuition_en") or "").strip()
                intuition = str(blk.get("intuition_zh") or blk.get("zh") or "").strip()
                tzh = str(blk.get("title_zh") or "核心公式").strip()
                ten = str(blk.get("title_en") or "").strip()
                syms = []
                for s in blk.get("symbols") or []:
                    if isinstance(s, dict) and (s.get("sym") or s.get("meaning_zh")):
                        syms.append(
                            {
                                "sym": str(s.get("sym") or "").strip(),
                                "meaning_en": str(s.get("meaning_en") or "").strip(),
                                "meaning_zh": str(s.get("meaning_zh") or "").strip(),
                            }
                        )
                if latex or intuition:
                    normalized_blocks.append(
                        {
                            "type": "formula",
                            "title_en": ten,
                            "title_zh": tzh,
                            "latex": latex,
                            "intuition_en": intuition_en,
                            "intuition_zh": intuition,
                            "symbols": syms[:10],
                            "en": str(blk.get("en") or latex).strip(),
                        }
                    )
                    if latex:
                        bullets_en.append(latex)
                    if intuition:
                        bullets_zh.append(f"公式直观：{intuition}")
            elif btype == "table":
                h_en = [str(x).strip() for x in (blk.get("headers_en") or [])]
                h_zh = [str(x).strip() for x in (blk.get("headers_zh") or h_en)]
                rows = [[str(c).strip() for c in r] for r in (blk.get("rows") or []) if isinstance(r, list)]
                if h_zh or rows:
                    normalized_blocks.append(
                        {
                            "type": "table",
                            "title_en": str(blk.get("title_en") or "").strip(),
                            "title_zh": str(blk.get("title_zh") or "对比表格").strip(),
                            "headers_en": h_en,
                            "headers_zh": h_zh,
                            "rows": rows[:20],
                            "footnote_en": str(blk.get("footnote_en") or "").strip(),
                            "footnote_zh": str(blk.get("footnote_zh") or "").strip(),
                        }
                    )
                    bullets_zh.append(f"表格：{blk.get('title_zh') or '数据对比'}（{len(rows)} 行）")
            elif btype == "steps":
                steps = []
                for st in blk.get("steps") or []:
                    if isinstance(st, dict):
                        se = str(st.get("en") or "").strip()
                        sz = str(st.get("zh") or se).strip()
                        if se or sz:
                            steps.append({"en": se, "zh": sz})
                            if se:
                                bullets_en.append(se)
                            if sz:
                                bullets_zh.append(sz)
                if steps:
                    normalized_blocks.append(
                        {
                            "type": "steps",
                            "title_en": str(blk.get("title_en") or "").strip(),
                            "title_zh": str(blk.get("title_zh") or "流程步骤").strip(),
                            "steps": steps[:12],
                        }
                    )
            else:
                items = []
                for it in blk.get("items") or []:
                    if isinstance(it, dict):
                        ie = str(it.get("en") or "").strip()
                        iz = str(it.get("zh") or ie).strip()
                        if ie or iz:
                            items.append({"en": ie, "zh": iz})
                            if ie:
                                bullets_en.append(ie)
                            if iz:
                                bullets_zh.append(iz)
                    elif isinstance(it, str) and it.strip():
                        items.append({"en": it.strip(), "zh": it.strip()})
                        bullets_en.append(it.strip())
                if items:
                    normalized_blocks.append(
                        {
                            "type": "prose",
                            "title_en": str(blk.get("title_en") or "").strip(),
                            "title_zh": str(blk.get("title_zh") or "核心要点").strip(),
                            "items": items[:14],
                        }
                    )

    # 若模型退回旧字段 bullets / bullets_zh，自动兜底封装为 prose block
    if not normalized_blocks:
        raw_en = [str(x).strip() for x in (raw.get("bullets") or raw.get("bullets_en") or []) if str(x).strip()]
        raw_zh = [str(x).strip() for x in (raw.get("bullets_zh") or []) if str(x).strip()]
        if raw_en or raw_zh:
            items = []
            for idx in range(max(len(raw_en), len(raw_zh))):
                ie = raw_en[idx] if idx < len(raw_en) else ""
                iz = raw_zh[idx] if idx < len(raw_zh) else ie
                items.append({"en": ie, "zh": iz})
            normalized_blocks.append({"type": "prose", "title_zh": "核心要点", "items": items})
            bullets_en = raw_en
            bullets_zh = raw_zh

    hot_words = [str(w).strip() for w in (raw.get("hot_words") or []) if str(w).strip()]
    glossary = {
        str(k).strip(): str(v).strip()
        for k, v in (raw.get("glossary") or {}).items()
        if str(k).strip() and str(v).strip()
    }

    return {
        "title_en": title_en,
        "title_zh": title_zh,
        "summary_en": summary_en,
        "summary_zh": summary_zh,
        "blocks": normalized_blocks,
        "bullets_en": bullets_en[:16],
        "bullets_zh": bullets_zh[:16],
        "hot_words": hot_words,
        "glossary": glossary,
    }


# 容易与 JSON 控制转义 (\b/\f/\n/\r/\t) 撞车的常见 LaTeX 数学命令，避免被 json.loads 吞成控制字符
_LATEX_COLLISION_CMD_RE = re.compile(
    r"^\\(?:frac|forall|flat|beta|bar|bf|big|bigl|bigr|binom|bot|bullet|"
    r"theta|tau|text|textbf|textit|mathrm|times|to|tilde|triangle|top|"
    r"rho|right|rightarrow|rangle|rceil|rfloor|"
    r"nu|nabla|neq|ne|not|norm|ni|natural)(?![a-zA-Z])"
)
_HEX4_RE = re.compile(r"^[0-9a-fA-F]{4}")


def _repair_llm_json_escapes(raw_json: str) -> str:
    """线性扫描 JSON 字符串字面量，自动修复大模型输出 LaTeX 公式时漏写的单反斜杠（如 \\cdots / \\frac / \\theta）。"""
    out: list[str] = []
    in_str = False
    i = 0
    n = len(raw_json)
    while i < n:
        ch = raw_json[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue

        if ch == '"':
            out.append(ch)
            in_str = False
            i += 1
            continue

        if ch != "\\":
            out.append(ch)
            i += 1
            continue

        # 字符串内的反斜杠分支
        if i + 1 >= n:
            out.append("\\\\")
            i += 1
            continue

        nxt = raw_json[i + 1]
        if nxt in ("\\", '"', "/"):
            out.append(raw_json[i : i + 2])
            i += 2
        elif nxt == "u" and _HEX4_RE.match(raw_json[i + 2 : i + 6]):
            out.append(raw_json[i : i + 6])
            i += 6
        elif nxt in ("b", "f", "n", "r", "t"):
            if _LATEX_COLLISION_CMD_RE.match(raw_json[i:]):
                out.append("\\\\")
                i += 1
            else:
                out.append(raw_json[i : i + 2])
                i += 2
        else:
            # 其余如 \cdots / \sum / \alpha / \mu / \upsilon 均属非法 JSON 转义，补齐为合法双反斜杠
            out.append("\\\\")
            i += 1

    return "".join(out)


def extract_json_object(content: str) -> dict[str, Any]:
    """从大模型返回文本中容错提取 JSON 对象（自动修复 LaTeX 单反斜杠转义，供重排/总结/导图共用）。"""
    cleaned = (content or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        raise RuntimeError(f"模型未返回合法 JSON: {cleaned[:180]}")
    raw_obj = m.group(0)
    repaired = _repair_llm_json_escapes(raw_obj)
    try:
        return json.loads(repaired, strict=False)
    except json.JSONDecodeError:
        return json.loads(raw_obj, strict=False)


# 兼容旧内部命名
_extract_json_object = extract_json_object


async def reflow_slide_content(
    *,
    title_en: str = "",
    raw_text: str = "",
    raw_tables: list[dict[str, Any]] | None = None,
    image_data_url: str | None = None,
    api_key: str = "",
    base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    model: str = "doubao-seed-2-1-lite-260915",
    http_session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    """对单页课件或实拍照片执行「5 类语义积木重排」，支持纯净中文与中英对照切换。"""
    key = (api_key or "").strip()
    has_raster = _is_raster_image(image_data_url)

    if not key:
        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        hints = _offline_glossary_hints(lines[:10])
        items = [{"en": lines[i] if i < len(lines) else "", "zh": hints[i]} for i in range(len(hints))]
        fallback_blocks = [{"type": "prose", "title_zh": "词典辅助对照（未配置大模型 Key）", "items": items}] if items else []
        return {
            "mode": "missing_llm_key",
            "error": "尚未配置后端大模型 Key，暂返回本地学术词典辅助对照。",
            "title_en": title_en or "Untitled Slide",
            "title_zh": title_en or "未命名页面",
            "summary_zh": "",
            "blocks": fallback_blocks,
            "bullets_en": lines[:10],
            "bullets_zh": hints,
            "hot_words": [],
            "glossary": {},
            "usage": {},
        }

    if not has_raster and not (title_en or raw_text or raw_tables):
        raise RuntimeError("该页既无清晰图片也无可提取文字，无法重排翻译")

    user_context = {
        "title_en": title_en,
        "raw_text": (raw_text or "")[:4500],
        "raw_tables": raw_tables or [],
    }
    if has_raster:
        user_content: Any = [
            {
                "type": "text",
                "text": (
                    "Parse and semantically reflow this university slide/photo into Chinese-friendly structured blocks.\n"
                    f"Optional extracted text hints: {json.dumps(user_context, ensure_ascii=False)}"
                ),
            },
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ]
    else:
        user_content = (
            "Transform and translate this university lecture slide content into Semantic Block Reflow JSON:\n"
            + json.dumps(user_context, ensure_ascii=False)
        )

    endpoint = base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": model,
        "temperature": 0.1,
        "thinking": {"type": "disabled"},
        "messages": [
            {"role": "system", "content": _REFLOW_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }

    owns_sess = http_session is None
    sess = http_session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35, connect=6), trust_env=False)
    try:
        async with sess.post(
            endpoint,
            json=body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        ) as resp:
            raw_resp = await resp.text()
            if resp.status >= 400:
                if "ModelNotOpen" in raw_resp:
                    raise RuntimeError(f"模型 {model} 尚未在方舟控制台开通（ModelNotOpen）")
                raise RuntimeError(f"重排翻译接口返回 HTTP {resp.status}: {raw_resp[:220]}")
            data = json.loads(raw_resp)
    finally:
        if owns_sess and not sess.closed:
            await sess.close()

    content = data["choices"][0]["message"]["content"]
    parsed = _extract_json_object(content)
    norm = normalize_reflow_payload(parsed, fallback_title=title_en)
    return {
        "mode": "vlm_reflow" if has_raster else "llm_reflow",
        "error": "",
        "usage": data.get("usage") or {},
        **norm,
    }


async def translate_slide_text(
    *,
    title_en: str,
    bullets_en: list[str],
    api_key: str = "",
    base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    model: str = "doubao-seed-2-1-lite-260915",
) -> dict[str, Any]:
    """为任意 PPT 文本要点提供翻译；若未配置或未开通模型则基于内置词典诚实提示。"""
    key = (api_key or "").strip()
    if key and (title_en or bullets_en):
        endpoint = base_url.rstrip("/") + "/chat/completions"
        prompt = (
            "Translate the lecture slide title and bullets into concise Simplified Chinese. "
            'Return ONLY valid JSON: {"title_zh": string, "bullets_zh": [string...]}.'
        )
        body = {
            "model": model,
            "temperature": 0.1,
            "thinking": {"type": "disabled"},
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps({"title": title_en, "bullets": bullets_en}, ensure_ascii=False)},
            ],
        }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as sess:
                async with sess.post(
                    endpoint,
                    json=body,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                ) as resp:
                    raw = await resp.text()
                    if resp.status >= 400:
                        if "ModelNotOpen" in raw:
                            raise RuntimeError(f"方舟模型 {model} 尚未在控制台开通")
                        raise RuntimeError(f"HTTP {resp.status}: {raw[:180]}")
                    data = json.loads(raw)
            content = data["choices"][0]["message"]["content"]
            parsed = _extract_json_object(content)
            return {
                "mode": "llm",
                "title_zh": parsed.get("title_zh", title_en),
                "bullets_zh": parsed.get("bullets_zh", []),
            }
        except Exception as exc:
            return {
                "mode": "error_fallback",
                "error": str(exc),
                "title_zh": title_en,
                "bullets_zh": _offline_glossary_hints(bullets_en),
            }

    return {
        "mode": "missing_key",
        "error": "尚未配置或开通视觉/翻译模型，展示术语词典辅助释义。",
        "title_zh": title_en,
        "bullets_zh": _offline_glossary_hints(bullets_en),
    }


async def parse_uploaded_slide(
    *,
    timestamp_sec: float,
    title: str = "",
    slide_text: str = "",
    image_data_url: str | None = None,
    manual_glossary: dict[str, str] | None = None,
    llm_api_key: str = "",
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    llm_model: str = "doubao-seed-2-1-lite-260915",
    http_session: aiohttp.ClientSession | None = None,
) -> tuple[SlideCard, str | None]:
    """解析课中拍下的自动裁剪 PPT 或讲义文本，返回 (SlideCard, 诚实提示信息)。"""
    slide_id = f"slide_{uuid.uuid4().hex[:8]}"
    bullets = [line.strip("-• \t") for line in slide_text.splitlines() if line.strip()][:8]
    ocr_status = "text_parsed"
    ocr_message: str | None = None
    parsed_title = title.strip() or (bullets[0][:60] if bullets else "课堂实拍 PPT")
    parsed_title_zh = ""
    bullets_zh: list[str] = []
    summary_zh = ""
    blocks: list[dict[str, Any]] = []
    extracted_hot_words: list[str] = []
    extracted_glossary: dict[str, str] = dict(manual_glossary or {})

    if image_data_url:
        if llm_api_key.strip():
            try:
                reflow = await reflow_slide_content(
                    title_en=parsed_title if parsed_title != "课堂实拍 PPT" else "",
                    raw_text=slide_text,
                    image_data_url=image_data_url,
                    api_key=llm_api_key.strip(),
                    base_url=llm_base_url,
                    model=llm_model,
                    http_session=http_session,
                )
                parsed_title = reflow["title_en"] or parsed_title
                parsed_title_zh = reflow["title_zh"]
                summary_zh = reflow["summary_zh"]
                blocks = reflow["blocks"]
                if reflow["bullets_en"]:
                    bullets = reflow["bullets_en"][:8]
                if reflow["bullets_zh"]:
                    bullets_zh = reflow["bullets_zh"][:8]
                extracted_hot_words = reflow["hot_words"]
                for k, v in reflow["glossary"].items():
                    extracted_glossary[k] = v
                ocr_status = "vlm_ocr_ok"
            except Exception as exc:
                detail = str(exc) or type(exc).__name__
                ocr_status = "model_not_open" if "ModelNotOpen" in detail or "尚未在方舟控制台开通" in detail else "vlm_ocr_error"
                ocr_message = f"视觉解析暂不可用，已秒嵌自动裁剪后的清晰 PPT 图片：{detail}"
        else:
            ocr_status = "missing_llm_key"
            ocr_message = (
                "未配置视觉大模型 Key（LLM_API_KEY / ARK_API_KEY），已秒嵌自动裁剪的 PPT 图片；"
                "联系管理员完成服务端配置后即可自动重排并翻译该页。"
            )

    combined_text = "\n".join([parsed_title, *bullets, slide_text])
    corpus = build_corpus_from_slide(
        combined_text,
        preset_glossary=extracted_glossary,
        preset_hot_words=extracted_hot_words,
    )

    card = SlideCard(
        slide_id=slide_id,
        timestamp_sec=round(float(timestamp_sec), 2),
        title=parsed_title,
        bullets=bullets,
        image_data_url=image_data_url,
        hot_words=corpus["hot_words_list"],
        glossary=corpus["glossary_list"],
        source="camera_upload" if image_data_url else "text_upload",
        ocr_status=ocr_status,
    )
    # 附带语义重排积木与双语对照字段供 v1/v2 前端舞台直接使用
    card._extra_bilingual = {
        "title_en": parsed_title,
        "title_zh": parsed_title_zh or parsed_title,
        "summary_zh": summary_zh,
        "bullets_en": bullets,
        "bullets_zh": bullets_zh,
        "blocks": blocks,
        "image_url": image_data_url,
    }
    return card, ocr_message
