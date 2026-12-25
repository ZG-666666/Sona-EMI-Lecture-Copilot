"""LectureLens aiohttp HTTP + WebSocket 服务端。

提供：
- 移动端 PWA 静态资源托管（Apple 极简体验）；
- `/api/demo/audio` 与 `/api/demo/bundle`：数据挖掘课程录音 + 4 页 PPT 同步演示数据包；
- `/ws/session`：双向流式语音识别 + 子句流式翻译中继、课中 PPT 动态注词、卡顿标记；
- `/api/slides/upload`、`/api/slides/translate`、`/api/lookup`、`/api/confusion/explain`、`/api/sessions` 等接口；
- 所有外部边界异常结构化显式暴露，绝不吞错或伪造结果。
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import html
import json
import os
import re
import socket
import time
import traceback
import uuid
import wave
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import WSMsgType, web

from lecturelens.billing import (
    BILLING_RATES_MP,
    MILLI_PER_POINT,
    RECHARGE_SKUS,
    SIGNUP_BONUS_POINTS,
    AuthError,
    BillingManager,
    BillingValidationError,
    InsufficientPointsError,
    RateLimitError,
    mp_to_points,
)
from lecturelens.core import (
    ACADEMIC_DICTIONARY,
    ConfusionMark,
    TranscriptStateMachine,
    bind_mark_to_segments,
    build_corpus_from_slide,
    export_session_markdown,
    lookup_word_offline,
)
from lecturelens.dictionary import EcdictStore
from lecturelens.doc_parser import normalize_client_pages, parse_document_bytes
from lecturelens.providers import (
    MockStreamSession,
    ProviderError,
    create_provider,
    explain_in_context,
    extract_syllabus_ddls,
    generate_doc_mindmap,
    summarize_session_with_llm,
)
from lecturelens.slide_parser import (
    load_preset_decks,
    parse_uploaded_slide,
    reflow_slide_content,
    translate_slide_text,
)
from lecturelens.storage import LectureStorage

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
DEFAULT_DB_PATH = ROOT / "data" / "lecturelens.db"
DEFAULT_ECDICT_PATH = ROOT / "data" / "ecdict.db"
CORE_DICT_GZ_PATH = WEB_DIR / "dict_core.json.gz"
DEFAULT_DECKS_PATH = ROOT / "data" / "slides" / "csc5051_decks.json"
DEMO_AUDIO_PATH = ROOT / "data" / "demo" / "datamining_lecture.wav"
DEMO_SLIDES_PATH = ROOT / "data" / "demo" / "datamining_slides.json"
DEMO_SCRIPT_PATH = ROOT / "data" / "demo" / "datamining_script.json"

APP_ENV_KEY = web.AppKey("env_overrides", dict)
APP_STORAGE_KEY = web.AppKey("storage", LectureStorage)
APP_BILLING_KEY = web.AppKey("billing", BillingManager)
APP_ECDICT_KEY = web.AppKey("ecdict", EcdictStore)
APP_LLM_HTTP_KEY = web.AppKey("llm_http", aiohttp.ClientSession)
APP_PRESET_SLIDES_KEY = web.AppKey("preset_slides", list)
APP_DEMO_SLIDES_KEY = web.AppKey("demo_slides", list)
APP_ACTIVE_SESSIONS_KEY = web.AppKey("active_sessions", dict)
APP_PAGE_LOCKS_KEY = web.AppKey("page_locks", dict)

SAMPLES_CATALOG = {
    "csc5051_eval": {
        "id": "csc5051_eval",
        "label": "CSC5051 专业术语样音 (12 句 / 118s)",
        "wav_path": ROOT / "data" / "benchmark" / "csc5051_lecture_eval.wav",
        "markers_path": ROOT / "data" / "benchmark" / "csc5051_terms_eval.json",
    },
    "sample36": {
        "id": "sample36",
        "label": "基础 NLP 样音 (6 句 / 36s)",
        "wav_path": ROOT / "data" / "samples" / "lecture-sample.wav",
        "markers_path": ROOT / "data" / "samples" / "markers.json",
    },
}


def load_dotenv_file(env_path: Path) -> dict[str, str]:
    """轻量读取 .env 文件，不覆盖系统已有的环境变量。"""
    loaded: dict[str, str] = {}
    if not env_path.exists():
        return loaded
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key:
            loaded[key] = val
    return loaded


def _resolve_env(app: web.Application, name: str, client_val: str = "") -> str:
    # 统一托管官方 API Key：默认忽略前端传入的客户 Key，除非显式开启 ALLOW_CLIENT_BYOK=1
    allow_byok = (os.getenv("ALLOW_CLIENT_BYOK") or app[APP_ENV_KEY].get("ALLOW_CLIENT_BYOK") or "").strip() == "1"
    if allow_byok and (client_val or "").strip():
        return client_val.strip()
    return (os.getenv(name) or app[APP_ENV_KEY].get(name) or "").strip()


def _client_ip_from_request(request: web.Request) -> str:
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.remote or "127.0.0.1"


def _extract_auth_token(request: web.Request) -> str:
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return (request.headers.get("X-Auth-Token") or request.query.get("token") or "").strip()


def _is_billing_enforced(app: web.Application) -> bool:
    return (os.getenv("BILLING_ENFORCE_AUTH") or app[APP_ENV_KEY].get("BILLING_ENFORCE_AUTH") or "0").strip() == "1"


def _resolve_user_optional_or_raise(request: web.Request, *, require_if_enforced: bool = False) -> dict[str, Any] | None:
    """解析请求携带的登录态。

    - 若请求头自带了 Token（或后台开启了 BILLING_ENFORCE_AUTH=1 且本接口需要鉴权），则严格校验并返回用户字典；
    - 校验失败直接抛出 AuthError (401)；
    - 在 Dec 12-13 过渡兼容期内未开强制鉴权且未传 Token 时返回 None（保持 v1 前端与 20 个旧测试零破坏）。
    """
    raw_tok = _extract_auth_token(request)
    if not raw_tok:
        if require_if_enforced and _is_billing_enforced(request.app):
            raise AuthError("请先使用邮箱登录领取体验点数后继续使用")
        return None
    user = request.app[APP_BILLING_KEY].authenticate_token(raw_tok)
    if user is None:
        raise AuthError("登录状态已过期或无效，请重新登录")
    return user


def _billing_error_response(exc: Exception) -> web.Response:
    status = int(getattr(exc, "status_code", 400))
    payload: dict[str, Any] = {"error": str(exc)}
    if isinstance(exc, InsufficientPointsError):
        payload["code"] = "INSUFFICIENT_POINTS"
        payload["balance_points"] = exc.balance_points
        payload["required_points"] = exc.required_points
    elif isinstance(exc, AuthError):
        payload["code"] = "UNAUTHORIZED"
    elif isinstance(exc, RateLimitError):
        payload["code"] = "RATE_LIMITED"
    return web.json_response(payload, status=status)


def _resolve_provider_key(app: web.Application, provider: str, client_key: str) -> str:
    if provider == "doubao":
        return _resolve_env(app, "VOLC_API_KEY", client_key) or _resolve_env(app, "VOLC_SPEECH_API_KEY", client_key)
    if provider == "volc_sauc":
        return (
            _resolve_env(app, "VOLC_ACCESS_TOKEN", client_key)
            or _resolve_env(app, "VOLC_SPEECH_API_KEY", client_key)
            or _resolve_env(app, "VOLC_API_KEY", client_key)
        )
    if provider == "aliyun":
        return _resolve_env(app, "DASHSCOPE_API_KEY", client_key)
    return ""


def _resolve_llm_creds(app: web.Application, data: dict[str, Any]) -> tuple[str, str, str]:
    key = (
        _resolve_env(app, "LLM_API_KEY", str(data.get("llm_api_key", "")))
        or _resolve_env(app, "ARK_API_KEY", str(data.get("ark_api_key", "")))
        or _resolve_env(app, "DASHSCOPE_API_KEY", "")
    )
    if _resolve_env(app, "ARK_API_KEY") and not _resolve_env(app, "LLM_API_KEY", str(data.get("llm_api_key", ""))):
        default_base = _resolve_env(app, "ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3"
        default_model = _resolve_env(app, "ARK_MODEL") or "doubao-seed-2-1-lite-260915"
    else:
        default_base = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        default_model = "qwen-plus"
    base_url = _resolve_env(app, "LLM_BASE_URL", str(data.get("llm_base_url", ""))) or default_base
    model = _resolve_env(app, "LLM_MODEL", str(data.get("llm_model", ""))) or default_model
    return key, base_url, model


def _build_corpus_for_slide(slide: dict[str, Any] | None) -> dict[str, Any]:
    if not slide:
        return {"hot_words_list": [], "glossary_list": {}}
    bullets = slide.get("bullets_en") or slide.get("bullets") or []
    title = slide.get("title_en") or slide.get("title") or ""
    text = "\n".join([str(title), *(str(b) for b in bullets)])
    return build_corpus_from_slide(
        text,
        preset_glossary=slide.get("glossary") or {},
        preset_hot_words=slide.get("hot_words") or [],
    )


async def handle_index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIR / "index.html")


async def handle_manifest(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIR / "manifest.json")


async def handle_sw(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIR / "sw.js", headers={"Service-Worker-Allowed": "/"})


async def handle_config(request: web.Request) -> web.Response:
    app = request.app
    samples = [
        {
            "id": sid,
            "label": item["label"],
            "available": item["wav_path"].exists() and item["markers_path"].exists(),
        }
        for sid, item in SAMPLES_CATALOG.items()
    ]
    return web.json_response(
        {
            "has_server_ark_key": bool(_resolve_env(app, "ARK_API_KEY")),
            "has_server_doubao_key": bool(_resolve_env(app, "VOLC_API_KEY") or _resolve_env(app, "VOLC_SPEECH_API_KEY")),
            "has_server_sauc_creds": bool(
                _resolve_env(app, "VOLC_ACCESS_TOKEN") or _resolve_env(app, "VOLC_SPEECH_API_KEY")
            ),
            "recommended_provider": (
                "volc_sauc"
                if (_resolve_env(app, "VOLC_ACCESS_TOKEN") or _resolve_env(app, "VOLC_SPEECH_API_KEY"))
                else "ark_audio"
            ),
            "has_server_aliyun_key": bool(_resolve_env(app, "DASHSCOPE_API_KEY")),
            "has_server_llm_key": bool(
                _resolve_env(app, "LLM_API_KEY") or _resolve_env(app, "ARK_API_KEY") or _resolve_env(app, "DASHSCOPE_API_KEY")
            ),
            "slides": app[APP_PRESET_SLIDES_KEY],
            "demo_slides": app[APP_DEMO_SLIDES_KEY],
            "academic_terms": sorted(ACADEMIC_DICTIONARY.keys()),
            "dict_stats": {
                "ecdict_words": app[APP_ECDICT_KEY].word_count(),
                "core_pack_ready": CORE_DICT_GZ_PATH.exists(),
            },
            "samples": samples,
        }
    )


def _render_slide_svg_data_url(page_num: int, total_pages: int, deck_title: str, title: str, bullets: list[str], glossary: dict[str, str]) -> str:
    """为 CSC5051 真实课件生成高清矢量 SVG Data-URI，并按标题长度自适应缩字防裁切。"""
    bullet_nodes = []
    for idx, b in enumerate(bullets[:4]):
        y = 185 + idx * 62
        raw_b = str(b)
        txt = html.escape(raw_b[:76] + ("..." if len(raw_b) > 76 else ""))
        bullet_nodes.append(
            f'<text x="52" y="{y}" font-size="21" fill="#1C2420" font-family="Segoe UI, Arial, sans-serif">• {txt}</text>'
        )
    chip_nodes = []
    cx = 52
    for term in list(glossary.keys())[:4]:
        label = html.escape(str(term))
        w = max(84, min(210, len(label) * 11 + 26))
        if cx + w > 900:
            break
        chip_nodes.append(
            f'<rect x="{cx}" y="445" width="{w}" height="32" rx="16" fill="#E1EFEA"/>'
            f'<text x="{cx + w // 2}" y="466" text-anchor="middle" font-size="14" font-weight="600" fill="#0F3D32" font-family="Segoe UI, Arial, sans-serif">{label}</text>'
        )
        cx += w + 12

    full_title = f"{page_num}. {title}"
    t_len = len(full_title)
    title_size = 30 if t_len <= 36 else (25 if t_len <= 48 else 21)

    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540" width="960" height="540">'
        '<rect width="960" height="540" fill="#FFFFFF"/>'
        '<rect width="960" height="114" fill="#143642"/>'
        f'<text x="52" y="42" font-size="16" fill="#B7D1DA" font-weight="600" font-family="Segoe UI, Arial, sans-serif">{html.escape(deck_title)} · SLIDE {page_num}/{total_pages}</text>'
        f'<text x="52" y="86" font-size="{title_size}" fill="#FFFFFF" font-weight="700" font-family="Segoe UI, Arial, sans-serif">{html.escape(full_title)}</text>'
        + "".join(bullet_nodes)
        + "".join(chip_nodes)
        + '<text x="908" y="512" text-anchor="end" font-size="13" fill="#7D8882" font-family="Segoe UI, Arial, sans-serif">CUHK-Shenzhen · CSC5051 NLP</text>'
        '</svg>'
    )
    return "data:image/svg+xml;charset=utf-8," + quote(svg)


def _wav_duration_sec(wav_path: Path, default_sec: float = 70.6) -> float:
    if not wav_path.exists():
        return default_sec
    with wave.open(str(wav_path), "rb") as w:
        rate = w.getframerate() or 16000
        return round(w.getnframes() / float(rate), 2)


async def handle_demo_bundle(request: web.Request) -> web.Response:
    """支持双课程切换（datamining 默认 4 页 / csc5051 12 页大模型真课）同步演示数据包。"""
    course = (request.query.get("course") or "datamining").strip().lower()
    if course == "csc5051":
        raw_slides = load_preset_decks(DEFAULT_DECKS_PATH)
        markers = load_preset_decks(SAMPLES_CATALOG["csc5051_eval"]["markers_path"])
        trigger_by_slide: dict[str, float] = {}
        for m in markers:
            sid = str(m.get("slide_id", ""))
            if sid and sid not in trigger_by_slide:
                trigger_by_slide[sid] = float(m.get("start", 0.0))

        slides: list[dict[str, Any]] = []
        total = len(raw_slides)
        last_trig = 0.0
        for idx, s in enumerate(raw_slides, start=1):
            sid = s.get("slide_id", f"csc_{idx}")
            trig = trigger_by_slide.get(sid, round(last_trig + 8.5, 2))
            last_trig = max(last_trig, trig)
            bullets_en = list(s.get("bullets") or [])
            glossary = dict(s.get("glossary") or {})
            title_en = str(s.get("title") or "")
            # 用预设术语表自动生成直观的中文要点辅助展示（用户点译文/双语立即可读）
            term_pairs = "；".join(f"{k}（{v}）" for k, v in list(glossary.items())[:3])
            bullets_zh = [
                f"核心机制：{term_pairs}" if term_pairs else title_en,
                *[f"要点 {bi + 1}：{b}" for bi, b in enumerate(bullets_en[1:])],
            ]
            title_zh_hint = " / ".join(dict.fromkeys(list(glossary.values())[:2]))
            slides.append(
                {
                    **s,
                    "page_number": idx,
                    "trigger_sec": trig if idx > 1 else 0.1,
                    "title_en": title_en,
                    "title_zh": title_zh_hint or title_en,
                    "bullets_en": bullets_en,
                    "bullets_zh": bullets_zh,
                    "image_url": _render_slide_svg_data_url(idx, total, str(s.get("deck_title") or "CSC5051 NLP"), title_en, bullets_en, glossary),
                }
            )
        wav_path = SAMPLES_CATALOG["csc5051_eval"]["wav_path"]
        return web.json_response(
            {
                "course_id": "csc5051",
                "course_title": "CSC5051 NLP & 大语言模型 · 12 页真课演练",
                "audio_url": "/api/demo/audio?course=csc5051",
                "duration_sec": _wav_duration_sec(wav_path, 118.0),
                "classroom_photo_url": "/static/demo_slides/classroom_angled_photo.svg",
                "slides": slides,
                "script": markers,
            }
        )

    slides = load_preset_decks(DEMO_SLIDES_PATH)
    script = load_preset_decks(DEMO_SCRIPT_PATH)
    return web.json_response(
        {
            "course_id": "datamining",
            "course_title": "MDS5110 Data Mining · 同步播音 Demo",
            "audio_url": "/api/demo/audio?course=datamining",
            "duration_sec": _wav_duration_sec(DEMO_AUDIO_PATH, 70.6),
            "classroom_photo_url": "/static/demo_slides/classroom_angled_photo.svg",
            "slides": slides,
            "script": script,
        }
    )


async def handle_demo_audio(request: web.Request) -> web.FileResponse:
    course = (request.query.get("course") or "datamining").strip().lower()
    target = SAMPLES_CATALOG["csc5051_eval"]["wav_path"] if course == "csc5051" else DEMO_AUDIO_PATH
    if not target.exists():
        raise web.HTTPNotFound(text=f"未找到课程音频 ({course})")
    return web.FileResponse(target, headers={"Content-Type": "audio/wav", "Cache-Control": "no-cache"})


async def handle_slide_translate(request: web.Request) -> web.Response:
    app = request.app
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    llm_key, llm_base_url, llm_model = _resolve_llm_creds(app, data)
    res = await translate_slide_text(
        title_en=str(data.get("title_en", "")),
        bullets_en=list(data.get("bullets_en") or []),
        api_key=llm_key,
        base_url=llm_base_url,
        model=llm_model,
    )
    return web.json_response(res)


async def handle_slide_upload(request: web.Request) -> web.Response:
    app = request.app
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)

    llm_key, llm_base_url, _ = _resolve_llm_creds(app, data)
    vl_default = _resolve_env(app, "ARK_VL_MODEL") or "doubao-seed-2-1-lite-260915"
    vl_model = _resolve_env(app, "LLM_VL_MODEL", str(data.get("llm_vl_model", ""))) or vl_default
    card, ocr_message = await parse_uploaded_slide(
        timestamp_sec=float(data.get("timestamp_sec", 0.0)),
        title=str(data.get("title", "")),
        slide_text=str(data.get("slide_text", "")),
        image_data_url=data.get("image_data_url"),
        manual_glossary=data.get("manual_glossary"),
        llm_api_key=llm_key,
        llm_base_url=llm_base_url,
        llm_model=vl_model,
    )
    slide_dict = {**card.to_dict(), **getattr(card, "_extra_bilingual", {})}
    session_id = str(data.get("session_id") or "").strip()
    if session_id:
        storage = app[APP_STORAGE_KEY]
        if storage.get_session_detail(session_id) is not None:
            storage.append_event(
                session_id,
                kind="slide",
                timestamp_sec=card.timestamp_sec,
                payload=slide_dict,
            )
            storage.record_telemetry(
                session_id=session_id,
                user_tag=str(data.get("user_tag", "anonymous")),
                ab_variant=str(data.get("ab_variant", "B")),
                event_name="slide_upload",
                detail={"ocr_status": card.ocr_status, "hot_words_count": len(card.hot_words)},
            )
    return web.json_response({"slide": slide_dict, "ocr_message": ocr_message})


async def handle_dict_core(request: web.Request) -> web.StreamResponse:
    """下发前端 0ms 极速核心词典包（gzip 预压缩，~1.2MB，供手机浏览器静默缓存）。"""
    if not CORE_DICT_GZ_PATH.exists():
        return web.json_response({"v": 1, "count": 0, "w": {}, "l": {}}, headers={"Cache-Control": "no-cache"})
    return web.FileResponse(
        CORE_DICT_GZ_PATH,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Content-Encoding": "gzip",
            "Cache-Control": "public, max-age=86400",
        },
    )


async def handle_lookup(request: web.Request) -> web.Response:
    app = request.app
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)

    word = str(data.get("word", "")).strip()
    if not word:
        return web.json_response({"error": "缺少查询单词 word"}, status=400)

    ecdict_store = app[APP_ECDICT_KEY]
    extra_lookup = ecdict_store.lookup if ecdict_store.available else None

    if bool(data.get("fast_only", False)):
        fast_res = lookup_word_offline(
            word,
            sentence_en=str(data.get("sentence_en", "")),
            slide_card=data.get("slide_card"),
            extra_dict_lookup=extra_lookup,
        )
        return web.json_response(fast_res)

    llm_key, llm_base_url, llm_model = _resolve_llm_creds(app, data)
    result = await explain_in_context(
        query_type="word",
        word_or_question=word,
        sentence_en=str(data.get("sentence_en", "")),
        sentence_zh=str(data.get("sentence_zh", "")),
        slide_card=data.get("slide_card"),
        llm_api_key=llm_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        extra_dict_lookup=extra_lookup,
        http_session=app.get(APP_LLM_HTTP_KEY),
    )
    app[APP_STORAGE_KEY].record_telemetry(
        session_id=str(data.get("session_id", "none")),
        user_tag=str(data.get("user_tag", "anonymous")),
        ab_variant=str(data.get("ab_variant", "B")),
        event_name="word_lookup",
        detail={"word": word, "mode": result.get("mode", "")},
    )
    return web.json_response(result)


async def handle_confusion_explain(request: web.Request) -> web.Response:
    app = request.app
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)

    llm_key, llm_base_url, llm_model = _resolve_llm_creds(app, data)
    question = str(data.get("question", "教授刚才结合这页 PPT 在讲什么？")).strip()
    result = await explain_in_context(
        query_type="confusion",
        word_or_question=question,
        sentence_en=str(data.get("context_en", "")),
        sentence_zh=str(data.get("context_zh", "")),
        slide_card=data.get("slide_card"),
        llm_api_key=llm_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        http_session=app.get(APP_LLM_HTTP_KEY),
    )
    session_id = str(data.get("session_id", "")).strip()
    mark_id = str(data.get("mark_id", "")).strip()
    if session_id and mark_id:
        app[APP_STORAGE_KEY].update_confusion_explanation(session_id, mark_id, str(result.get("explanation", "")))
        app[APP_STORAGE_KEY].record_telemetry(
            session_id=session_id,
            user_tag=str(data.get("user_tag", "anonymous")),
            ab_variant=str(data.get("ab_variant", "B")),
            event_name="confusion_explain",
            detail={"mark_id": mark_id, "mode": result.get("mode", "")},
        )
    return web.json_response(result)


async def handle_session_summary(request: web.Request) -> web.Response:
    app = request.app
    sid = request.match_info["session_id"]
    storage = app[APP_STORAGE_KEY]
    detail = storage.get_session_detail(sid)
    if detail is None:
        return web.json_response({"error": f"未找到会话 {sid}"}, status=404)
    try:
        data = await request.json()
    except Exception:
        data = {}
    llm_key, llm_base_url, llm_model = _resolve_llm_creds(app, data if isinstance(data, dict) else {})
    timeline = detail.get("timeline") or []
    segments = [ev for ev in timeline if ev.get("kind") == "subtitle"]
    slides = [ev for ev in timeline if ev.get("kind") == "slide"]
    try:
        res = await summarize_session_with_llm(
            segments=segments,
            slides=slides,
            confusion_marks=detail.get("confusion_marks") or [],
            llm_api_key=llm_key,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
        )
    except Exception as exc:
        return web.json_response({"error": f"AI 总结生成失败（课堂笔记已安全保存，可稍后重试）: {exc}"}, status=502)

    if not res.get("error"):
        storage.save_session_summary(sid, res)
    return web.json_response(res)


async def handle_preview_summary(request: web.Request) -> web.Response:
    app = request.app
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    llm_key, llm_base_url, llm_model = _resolve_llm_creds(app, data)
    res = await summarize_session_with_llm(
        segments=list(data.get("segments") or []),
        slides=list(data.get("slides") or []),
        confusion_marks=list(data.get("confusion_marks") or []),
        llm_api_key=llm_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
    )
    return web.json_response(res)


async def handle_list_sessions(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    uid = user["user_id"] if user else ""
    sessions = request.app[APP_STORAGE_KEY].list_sessions(user_id=uid)
    return web.json_response({"sessions": sessions})


async def handle_get_session(request: web.Request) -> web.Response:
    sid = request.match_info["session_id"]
    detail = request.app[APP_STORAGE_KEY].get_session_detail(sid)
    if detail is None:
        return web.json_response({"error": f"未找到会话 {sid}"}, status=404)
    return web.json_response(detail)


async def handle_rename_session(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    sid = request.match_info["session_id"]
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    title = str(data.get("title") or "").strip()
    uid = user["user_id"] if user else ""
    ok = request.app[APP_STORAGE_KEY].rename_session(sid, title, user_id=uid)
    if not ok:
        return web.json_response({"error": f"未找到会话 {sid}"}, status=404)
    return web.json_response({"ok": True, "session_id": sid, "title": title})


async def handle_delete_session(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    sid = request.match_info["session_id"]
    if sid in request.app[APP_ACTIVE_SESSIONS_KEY]:
        return web.json_response({"error": "该课堂正在录制中，请先结束后再删除", "code": "CONFLICT_ACTIVE"}, status=409)
    uid = user["user_id"] if user else ""
    ok = request.app[APP_STORAGE_KEY].delete_session(sid, user_id=uid)
    if not ok:
        return web.json_response({"error": f"未找到会话 {sid}"}, status=404)
    return web.json_response({"ok": True, "session_id": sid})


async def handle_batch_delete_sessions(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        data = await request.json()
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    ids = list(data.get("session_ids") or [])
    if not ids:
        return web.json_response({"results": []})
    active_ids = set(request.app[APP_ACTIVE_SESSIONS_KEY].keys())
    uid = user["user_id"] if user else ""
    results = request.app[APP_STORAGE_KEY].batch_delete_sessions(ids, active_session_ids=active_ids, user_id=uid)
    return web.json_response({"results": results})


async def handle_upsert_session_mark(request: web.Request) -> web.Response:
    """幂等新增或编辑卡顿标记（支持只读回放与课中时间窗绑定）。"""
    sid = request.match_info["session_id"]
    mid = request.match_info["mark_id"]
    try:
        data = await request.json() if request.can_read_body else {}
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    anchor = float(data.get("anchor_sec") if data.get("anchor_sec") is not None else data.get("timestamp_sec", 0.0))
    win_start = float(data.get("window_start") if data.get("window_start") is not None else max(0.0, anchor - 8.0))
    win_end = float(data.get("window_end") if data.get("window_end") is not None else anchor + 2.0)
    mark_obj = {
        "mark_id": mid,
        "run_id": str(data.get("run_id") or ""),
        "timestamp_sec": round(anchor, 2),
        "anchor_sec": round(anchor, 2),
        "window_start": round(win_start, 2),
        "window_end": round(win_end, 2),
        "bound_seg_id": data.get("bound_seg_id"),
        "slide_id": data.get("slide_id"),
        "context_en": str(data.get("context_en") or ""),
        "context_zh": str(data.get("context_zh") or ""),
        "ai_explanation": data.get("ai_explanation"),
    }
    saved = request.app[APP_STORAGE_KEY].upsert_confusion_mark(sid, mark_obj)
    if saved is None:
        return web.json_response({"error": f"未找到课堂 {sid}"}, status=404)
    return web.json_response({"ok": True, "mark": saved})


async def handle_delete_session_mark(request: web.Request) -> web.Response:
    """幂等移除个人卡顿标记。"""
    sid = request.match_info["session_id"]
    mid = request.match_info["mark_id"]
    ok = request.app[APP_STORAGE_KEY].delete_confusion_mark(sid, mid)
    if not ok:
        return web.json_response({"error": f"未找到课堂 {sid}"}, status=404)
    return web.json_response({"ok": True, "session_id": sid, "mark_id": mid})


def _markdown_to_clean_html(title: str, md: str, *, for_word: bool = False, auto_print: bool = False) -> str:
    """将导出的 Markdown 笔记渲染为高审美可打印 HTML（用于另存 PDF 或 Word .doc 导出）。"""
    import html as _html

    def _inline(text: str) -> str:
        s = _html.escape(text)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        return s

    out: list[str] = []
    in_ul = False
    for raw_line in (md or "").splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            if in_ul:
                out.append("</ul>")
                in_ul = False
            continue
        if line.startswith("### "):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append(f"<h3>{_inline(line[4:])}</h3>")
        elif line.startswith("## "):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("# "):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line.startswith("> "):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append(f"<blockquote>{_inline(line[2:])}</blockquote>")
        elif line.lstrip().startswith(("- ", "* ")):
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            item = line.lstrip()[2:]
            out.append(f"<li>{_inline(item)}</li>")
        elif line.strip() in ("---", "***"):
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append("<hr/>")
        else:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            out.append(f"<p>{_inline(line)}</p>")
    if in_ul:
        out.append("</ul>")

    ns = (
        ' xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:w="urn:schemas-microsoft-com:office:word"'
        if for_word
        else ""
    )
    print_bar = (
        ""
        if for_word
        else '<div class="no-print" style="position:sticky;top:0;background:#111318;color:#fff;padding:10px 18px;display:flex;justify-content:space-between;align-items:center;font-size:13px;">'
        '<span>Sona 导出预览 · 可直接存为 PDF</span>'
        '<button onclick="window.print()" style="background:#005DCC;color:#fff;border:none;border-radius:999px;padding:7px 16px;font-weight:600;cursor:pointer;">打印 / 存为 PDF</button>'
        "</div>"
    )
    auto_js = "<script>window.addEventListener('load',()=>setTimeout(()=>window.print(),350));</script>" if (auto_print and not for_word) else ""
    safe_title = _html.escape(title or "Sona 笔记")
    body_html = "\n".join(out)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"{ns}>
<head>
<meta charset="UTF-8"/>
<title>{safe_title}</title>
<style>
@page {{ margin: 16mm; }}
body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; color: #111318; line-height: 1.72; background: #fff; }}
.doc {{ max-width: 780px; margin: 24px auto 48px; padding: 0 24px; }}
h1 {{ font-size: 24px; margin: 0 0 14px; border-bottom: 1.5px solid #E5E9F0; padding-bottom: 10px; }}
h2 {{ font-size: 18px; margin: 24px 0 10px; color: #005DCC; }}
h3 {{ font-size: 15px; margin: 16px 0 6px; }}
p {{ margin: 7px 0; font-size: 14px; }}
ul {{ margin: 8px 0 12px; padding-left: 22px; font-size: 14px; }}
li {{ margin: 4px 0; }}
blockquote {{ margin: 10px 0; padding: 10px 14px; background: #F5F8FD; border-left: 3px solid #005DCC; border-radius: 6px; color: #3A4352; font-size: 13.5px; }}
code {{ font-family: Consolas, Menlo, monospace; background: #F1F4F9; padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }}
hr {{ border: none; border-top: 1px solid #E5E9F0; margin: 18px 0; }}
@media print {{ .no-print {{ display: none !important; }} .doc {{ margin: 0; max-width: none; padding: 0; }} }}
</style>
</head>
<body>
{print_bar}
<article class="doc">{body_html}</article>
{auto_js}
</body>
</html>"""


async def handle_export_session(request: web.Request) -> web.Response:
    sid = request.match_info["session_id"]
    detail = request.app[APP_STORAGE_KEY].get_session_detail(sid)
    if detail is None:
        return web.json_response({"error": f"未找到会话 {sid}"}, status=404)
    title = str((detail.get("session") or {}).get("title") or sid)
    md = export_session_markdown(
        detail["session"],
        detail["timeline"],
        detail["confusion_marks"],
    )
    fmt = (request.query.get("format") or "").lower()
    if fmt == "md":
        return web.Response(
            text=md,
            content_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="{sid}.md"'},
        )
    if fmt == "doc":
        doc_html = _markdown_to_clean_html(title, md, for_word=True)
        return web.Response(
            text=doc_html,
            content_type="application/msword",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{sid}.doc"'},
        )
    if fmt in ("html", "pdf"):
        html_doc = _markdown_to_clean_html(title, md, for_word=False, auto_print=(fmt == "pdf" or request.query.get("print") == "1"))
        return web.Response(text=html_doc, content_type="text/html", charset="utf-8")
    return web.json_response({"session_id": sid, "markdown": md})


async def handle_telemetry(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    event_name = str(data.get("event_name", "")).strip()
    if not event_name:
        return web.json_response({"error": "缺少 event_name"}, status=400)
    request.app[APP_STORAGE_KEY].record_telemetry(
        session_id=str(data.get("session_id", "none")),
        user_tag=str(data.get("user_tag", "anonymous")),
        ab_variant=str(data.get("ab_variant", "B")),
        event_name=event_name,
        detail=data.get("detail") if isinstance(data.get("detail"), dict) else {},
    )
    return web.json_response({"ok": True})


async def handle_survey(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        request.app[APP_STORAGE_KEY].record_survey(
            session_id=str(data.get("session_id", "none")),
            user_tag=str(data.get("user_tag", "anonymous")),
            ab_variant=str(data.get("ab_variant", "B")),
            disappointment=str(data.get("disappointment", "")),
            feedback=str(data.get("feedback", "")),
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception:
        return web.json_response({"error": "提交调查失败"}, status=400)
    return web.json_response({"ok": True})


async def handle_track_h_stats(request: web.Request) -> web.Response:
    stats = request.app[APP_STORAGE_KEY].get_track_h_dashboard()
    stats["billing_summary"] = request.app[APP_BILLING_KEY].get_billing_summary()
    return web.json_response(stats)


async def handle_ws_session(request: web.Request) -> web.WebSocketResponse:
    """处理实时听课、同步外放 Demo 与样音回放 WebSocket 会话。"""
    app = request.app
    storage = app[APP_STORAGE_KEY]
    ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024)
    await ws.prepare(request)

    state_machine = TranscriptStateMachine(merge_paragraphs=True)
    all_slides = list(app[APP_PRESET_SLIDES_KEY]) + list(app[APP_DEMO_SLIDES_KEY])
    slides_by_id: dict[str, dict[str, Any]] = {s["slide_id"]: s for s in all_slides if "slide_id" in s}
    active_slide: dict[str, Any] | None = None
    provider = None
    session_id: str | None = None
    run_id: str | None = None
    user_tag = "anonymous"
    user_id = ""
    ab_variant = "B"
    started_at: float | None = None
    replay_task: asyncio.Task | None = None
    persisted_seg_ids: set[int] = set()
    billing: BillingManager = app[APP_BILLING_KEY]
    audio_reservation_id: str | None = None
    audio_reserved_hold_mp = 0
    audio_billable_sec_base = 0.0
    audio_exhausted = False
    allow_reconnect = False
    paused = False
    provider_suspended = False
    paused_offset_sec = 0.0
    paused_billable_sec = 0.0
    provider_init_cfg: dict[str, Any] | None = None
    next_seq = 0
    captured_samples = 0
    used_dedup_ingest = False
    extend_lock = asyncio.Lock()

    async def _recreate_live_provider(offset_sec: float) -> BaseStreamProvider:
        """恢复暂停或断连后的上游流式识别引擎，并继承累计时间偏移与当前课件热词。"""
        if not provider_init_cfg:
            raise ProviderError("缺少语音引擎初始化配置，请重新开始听课")
        corpus = _build_corpus_for_slide(active_slide) if ab_variant == "B" else None
        new_provider = create_provider(
            provider_init_cfg["provider_name"],
            api_key=provider_init_cfg["api_key"],
            ab_variant=ab_variant,
            emit=on_provider_event,
            initial_corpus=corpus,
            translator_api_key=provider_init_cfg["translator_api_key"],
            translator_base_url=provider_init_cfg["translator_base_url"],
            translator_model=provider_init_cfg["translator_model"],
            **provider_init_cfg["extra"],
        )
        await new_provider.start()
        if offset_sec > 0:
            new_provider.set_audio_offset(offset_sec)
        return new_provider

    def _clear_active_session() -> None:
        if session_id and app[APP_ACTIVE_SESSIONS_KEY].get(session_id, {}).get("run_id") == run_id:
            app[APP_ACTIVE_SESSIONS_KEY].pop(session_id, None)

    async def send_json_safe(payload: dict[str, Any]) -> None:
        if not ws.closed:
            await ws.send_json(payload)

    async def on_provider_event(ev: dict[str, Any]) -> None:
        ev_type = ev.get("type")
        if ev_type == "subtitle":
            seg = state_machine.apply_event(
                ev["language"],
                ev.get("text", ""),
                float(ev.get("seconds", 0.0)),
                final=bool(ev.get("final", False)),
                speaker_changed=bool(ev.get("speaker_changed", False)),
                is_snapshot=bool(ev.get("is_snapshot", False)),
                zh_stable=ev.get("zh_stable"),
                zh_draft=ev.get("zh_draft"),
                utterance_id=ev.get("utterance_id"),
                skip_zh=bool(ev.get("skip_zh", False)),
            )
            if seg is not None:
                await send_json_safe({"type": "subtitle", "session_id": session_id, "segment": seg.to_dict()})
                if session_id and (seg.en_final or seg.zh_final):
                    storage.upsert_subtitle_event(
                        session_id,
                        timestamp_sec=seg.start_sec,
                        payload=seg.to_dict(),
                    )
                    if seg.en_final and seg.zh_final:
                        persisted_seg_ids.add(seg.seg_id)
                        storage.rebind_session_marks(session_id)
        else:
            await send_json_safe({**ev, "session_id": session_id} if session_id and isinstance(ev, dict) and "session_id" not in ev else ev)

    async def flush_unpersisted_segments() -> None:
        if not session_id:
            return
        for seg in state_machine.segments:
            if seg.en_text or seg.zh_text:
                storage.upsert_subtitle_event(
                    session_id,
                    timestamp_sec=seg.start_sec,
                    payload=seg.to_dict(),
                )
                persisted_seg_ids.add(seg.seg_id)
        storage.rebind_session_marks(session_id)

    async def settle_audio_reservation(billable_sec: float) -> dict[str, Any] | None:
        nonlocal audio_reservation_id, audio_reserved_hold_mp
        if not audio_reservation_id:
            return None
        rid = audio_reservation_id
        audio_reservation_id = None
        audio_reserved_hold_mp = 0
        actual_mp = max(0, int(round(billable_sec * BILLING_RATES_MP["live_audio_per_sec"])))
        if actual_mp == 0:
            return billing.refund_reservation(rid, reason="零秒有效语音，全额退回预扣点数")
        return billing.settle_reservation(
            rid,
            actual_mp=actual_mp,
            kind="consume_audio",
            title=f"实时双语听课 {round(billable_sec / 60.0, 1)} 分钟",
            meta={"session_id": session_id, "run_id": run_id, "billable_sec": round(billable_sec, 2)},
        )

    def _current_effective_sec(cur_provider: Any) -> float:
        if run_id and used_dedup_ingest:
            run_row = billing.get_audio_run(run_id)
            if run_row is not None:
                return max(0.0, float(run_row.get("effective_sec") or 0.0))
        if cur_provider is None:
            return 0.0
        return max(0.0, float(cur_provider.current_audio_sec() or 0.0) - audio_billable_sec_base)

    async def check_and_extend_audio_quota(cur_provider: Any, *, eff_sec_override: float | None = None) -> bool:
        """长课推流期间动态追加预扣点；余额耗尽时自动安全收尾并通知前端。"""
        nonlocal audio_reserved_hold_mp, audio_exhausted
        if not audio_reservation_id or cur_provider is None or audio_exhausted:
            return True
        delta_sec = eff_sec_override if eff_sec_override is not None else _current_effective_sec(cur_provider)
        used_mp = int(round(delta_sec * BILLING_RATES_MP["live_audio_per_sec"]))
        # 当剩余预扣不足 15 秒缓冲时触发续扣下一档 15 点
        if used_mp + 750 < audio_reserved_hold_mp:
            return True
        async with extend_lock:
            if not audio_reservation_id or audio_exhausted:
                return True
            delta_sec = eff_sec_override if eff_sec_override is not None else _current_effective_sec(cur_provider)
            used_mp = int(round(delta_sec * BILLING_RATES_MP["live_audio_per_sec"]))
            if used_mp + 750 < audio_reserved_hold_mp:
                return True
            ext = billing.extend_reservation(audio_reservation_id, BILLING_RATES_MP["live_audio_hold_chunk"])
            audio_reserved_hold_mp = int(ext["hold_mp"])
            if not ext["ok"]:
                # 余额彻底耗尽但未超最后缓冲区 -> 允许继续消耗到 hold_mp；若连 hold_mp 也用尽则优雅终止
                if used_mp >= audio_reserved_hold_mp:
                    audio_exhausted = True
                    await send_json_safe(
                        {
                            "type": "error",
                            "code": "INSUFFICIENT_POINTS",
                            "message": "算力点数已用完，已为你自动保存本节全部笔记，充值或兑换点数后即可继续。",
                            "balance_points": ext.get("balance_points", 0.0),
                        }
                    )
                    return False
        return True

    async def ingest_audio_bytes(
        pcm_bytes: bytes,
        *,
        seq: int | None = None,
        start_sample: int | None = None,
        sample_count: int | None = None,
    ) -> None:
        nonlocal next_seq, captured_samples, used_dedup_ingest
        if provider is None or paused or not pcm_bytes:
            return
        used_dedup_ingest = True
        sc = int(sample_count) if sample_count is not None else (len(pcm_bytes) // 2)
        eff_sec = None
        if run_id and sc > 0:
            eff_seq = int(seq) if seq is not None else (next_seq + 1)
            eff_start = int(start_sample) if start_sample is not None else captured_samples
            is_new, eff_sec = billing.record_audio_chunk_dedup(
                run_id,
                seq=eff_seq,
                start_sample=eff_start,
                sample_count=sc,
            )
            if not is_new:
                if seq is not None:
                    await send_json_safe(
                        {
                            "type": "chunk_ack",
                            "run_id": run_id,
                            "seq": eff_seq,
                            "duplicate": True,
                            "effective_sec": eff_sec,
                        }
                    )
                return
            next_seq = max(next_seq, eff_seq)
            captured_samples = max(captured_samples, eff_start + sc)

        if not await check_and_extend_audio_quota(provider, eff_sec_override=eff_sec):
            await finalize_session()
            return
        await provider.send_audio(pcm_bytes)
        if seq is not None and run_id:
            await send_json_safe(
                {
                    "type": "chunk_ack",
                    "run_id": run_id,
                    "seq": int(seq),
                    "duplicate": False,
                    "effective_sec": eff_sec if eff_sec is not None else _current_effective_sec(provider),
                }
            )

    async def run_sample_replay(sample_id: str, speed: float) -> None:
        nonlocal provider
        sample = SAMPLES_CATALOG.get(sample_id)
        if not sample or not sample["wav_path"].exists():
            await send_json_safe({"type": "error", "message": f"未找到样音 {sample_id}"})
            return
        markers = json.loads(sample["markers_path"].read_text(encoding="utf-8"))
        if isinstance(provider, MockStreamSession):
            provider.attach_markers(markers)

        with wave.open(str(sample["wav_path"]), "rb") as w:
            pcm = w.readframes(w.getnframes())

        chunk_bytes = 32000 * 80 // 1000
        t0 = time.monotonic()
        try:
            for offset in range(0, len(pcm), chunk_bytes):
                chunk = pcm[offset : offset + chunk_bytes]
                target = t0 + ((offset + len(chunk)) / 32000.0) / max(0.5, speed)
                await asyncio.sleep(max(0.0, target - time.monotonic()))
                if provider is not None:
                    await provider.send_audio(chunk)
            await finalize_session()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            await send_json_safe({"type": "error", "message": f"样音回放失败: {exc}"})

    async def finalize_session() -> None:
        nonlocal provider, session_id, started_at, paused, provider_suspended
        if provider is None and not provider_suspended:
            return
        paused = False
        was_suspended = provider_suspended
        provider_suspended = False
        cur_provider = provider
        provider = None
        if cur_provider is not None:
            try:
                usage = await cur_provider.finish()
            except Exception as exc:
                usage = {"provider": cur_provider.provider_name, "error": str(exc), "estimated_cost_cny": 0.0}
                await send_json_safe({"type": "error", "message": str(exc)})
            finally:
                await cur_provider.close()
        else:
            pname = provider_init_cfg["provider_name"] if provider_init_cfg else "unknown"
            usage = {"provider": pname, "billing": {}, "estimated_cost_cny": 0.0}

        await flush_unpersisted_segments()
        # 单一音频时钟源：优先用去重计费有效秒数 + 历史偏移，避免暂停/重连/锁屏漂移
        if cur_provider is not None:
            billable_sec = _current_effective_sec(cur_provider)
        else:
            billable_sec = (captured_samples / 16000.0) if used_dedup_ingest else paused_billable_sec
        dur_sec = audio_billable_sec_base + billable_sec
        if not used_dedup_ingest and cur_provider is not None and not was_suspended:
            provider_audio_sec = float(cur_provider.current_audio_sec() or 0.0)
            wall_sec = max(0.0, time.monotonic() - (started_at or time.monotonic()))
            dur_sec = provider_audio_sec if provider_audio_sec > 0 else wall_sec
            billable_sec = max(0.0, provider_audio_sec - audio_billable_sec_base)

        billing_settled = None
        if audio_reservation_id:
            billing_settled = await settle_audio_reservation(billable_sec)
        if session_id:
            storage.finish_session(
                session_id,
                duration_sec=dur_sec,
                cost_cny=float(usage.get("estimated_cost_cny", 0.0)),
                usage=usage,
            )
            storage.rebind_session_marks(session_id)
        _clear_active_session()
        saved_payload: dict[str, Any] = {
            "type": "session_saved",
            "session_id": session_id,
            "run_id": run_id,
            "duration_sec": round(dur_sec, 2),
            "effective_sec": round(billable_sec, 2),
            "usage": usage,
        }
        if billing_settled is not None:
            saved_payload["billing"] = billing_settled
        if user_id:
            saved_payload["wallet"] = billing.get_wallet_buckets(user_id)
        if run_id:
            saved_payload = billing.finalize_audio_run(run_id, receipt=saved_payload) or saved_payload
        await send_json_safe(saved_payload)

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if provider is not None and not paused:
                    try:
                        await ingest_audio_bytes(msg.data)
                    except Exception as exc:
                        await send_json_safe({"type": "error", "message": str(exc)})
                continue

            if msg.type != WSMsgType.TEXT:
                continue
            try:
                cmd = json.loads(msg.data)
            except Exception:
                await send_json_safe({"type": "error", "message": "控制指令必须为合法 JSON"})
                continue

            action = cmd.get("action")

            if action == "start":
                if replay_task and not replay_task.done():
                    replay_task.cancel()
                if provider is not None:
                    prev_sec = _current_effective_sec(provider)
                    await settle_audio_reservation(prev_sec)
                    await provider.close()
                    _clear_active_session()

                resume_sid = str(cmd.get("resume_session_id") or "").strip()
                resuming_existing = bool(resume_sid and storage.get_session_detail(resume_sid) is not None)
                next_seg_id = storage.get_next_seg_id(resume_sid) if resuming_existing else 1
                client_min_seg = int(cmd.get("next_seg_id") or 1)
                merge_mode = bool(cmd.get("merge_paragraphs", True))
                state_machine = TranscriptStateMachine(
                    start_seg_id=max(next_seg_id, client_min_seg),
                    merge_paragraphs=merge_mode,
                )
                persisted_seg_ids.clear()
                provider_name = str(cmd.get("provider", "demo_sync")).lower()
                ab_variant = str(cmd.get("ab_variant", "B")).upper()
                user_tag = str(cmd.get("user_tag", "anonymous")).strip() or "anonymous"
                session_title = str(cmd.get("title") or "").strip()
                session_mode = str(cmd.get("mode") or "live").strip() or "live"
                client_key = str(cmd.get("api_key", ""))
                client_app_id = str(cmd.get("volc_app_id", ""))
                req_run_id = str(cmd.get("run_id") or "").strip()
                allow_reconnect = bool(cmd.get("allow_reconnect") or req_run_id)
                paused = False
                provider_suspended = False
                paused_offset_sec = 0.0
                paused_billable_sec = 0.0
                audio_exhausted = False
                audio_reservation_id = None
                audio_reserved_hold_mp = 0
                used_dedup_ingest = False

                # 鉴权与开播预扣点数校验（带 auth_token 或开启 BILLING_ENFORCE_AUTH=1 时强制检查）
                raw_ws_token = str(cmd.get("auth_token") or request.query.get("token") or "").strip()
                user_obj = None
                if raw_ws_token:
                    user_obj = billing.authenticate_token(raw_ws_token)
                    if user_obj is None:
                        await send_json_safe({"type": "error", "code": "UNAUTHORIZED", "message": "登录状态已失效，请重新登录"})
                        continue
                elif _is_billing_enforced(app) and provider_name != "mock":
                    await send_json_safe({"type": "error", "code": "UNAUTHORIZED", "message": "请先使用邮箱登录领取体验点数后开始听课"})
                    continue

                user_id = user_obj["user_id"] if user_obj else ""
                if user_obj and not user_tag.startswith("u_"):
                    user_tag = user_obj["email"]

                existing_run = billing.get_audio_run(req_run_id) if req_run_id else None
                reconnecting = bool(
                    existing_run
                    and existing_run.get("status") == "ACTIVE"
                    and existing_run.get("session_id") == resume_sid
                )
                if reconnecting and existing_run is not None:
                    run_id = req_run_id
                    next_seq = int(existing_run.get("last_seq") or 0)
                    captured_samples = int(round(float(existing_run.get("effective_sec") or 0.0) * 16000))
                    audio_reservation_id = str(existing_run.get("reservation_id") or "") or None
                    if audio_reservation_id:
                        with billing._connect() as bconn:
                            rrow = bconn.execute(
                                "SELECT hold_mp FROM credit_reservations WHERE req_id = ?",
                                (audio_reservation_id,),
                            ).fetchone()
                            audio_reserved_hold_mp = int(rrow["hold_mp"]) if rrow else 0
                    used_dedup_ingest = True
                else:
                    run_id = req_run_id or f"run_{uuid.uuid4().hex[:12]}"
                    next_seq = 0
                    captured_samples = 0
                    billable_audio = user_obj is not None and provider_name not in ("mock",)
                    if billable_audio and user_obj is not None:
                        try:
                            res = billing.reserve_points(
                                user_obj["user_id"],
                                scene="live_audio",
                                hold_mp=BILLING_RATES_MP["live_audio_hold_chunk"],
                                min_hold_mp=BILLING_RATES_MP["live_audio_min_start"],
                            )
                            audio_reservation_id = res["req_id"]
                            audio_reserved_hold_mp = int(res["hold_mp"])
                        except InsufficientPointsError as exc:
                            await send_json_safe(
                                {
                                    "type": "error",
                                    "code": "INSUFFICIENT_POINTS",
                                    "message": str(exc),
                                    "balance_points": exc.balance_points,
                                    "required_points": exc.required_points,
                                }
                            )
                            continue

                slide_id = cmd.get("slide_id")
                if slide_id and slide_id in slides_by_id:
                    active_slide = slides_by_id[slide_id]
                    state_machine.set_active_slide(slide_id)

                initial_corpus = _build_corpus_for_slide(active_slide) if ab_variant == "B" else None
                resolved_key = _resolve_provider_key(app, provider_name, client_key)
                ark_key = _resolve_env(app, "ARK_API_KEY", str(cmd.get("ark_api_key", "")))
                ark_base = _resolve_env(app, "ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3"
                ark_model = _resolve_env(app, "ARK_MODEL") or "doubao-seed-2-1-lite-260915"
                provider_extra: dict[str, Any] = {}
                if provider_name == "volc_sauc":
                    provider_extra["app_id"] = _resolve_env(app, "VOLC_APP_ID", client_app_id)
                    provider_extra["resource_id"] = _resolve_env(app, "VOLC_SAUC_RESOURCE_ID") or "volc.seedasr.sauc.duration"

                provider_init_cfg = {
                    "provider_name": provider_name,
                    "api_key": resolved_key,
                    "translator_api_key": ark_key,
                    "translator_base_url": ark_base,
                    "translator_model": ark_model,
                    "extra": dict(provider_extra),
                }
                try:
                    provider = create_provider(
                        provider_name,
                        api_key=resolved_key,
                        ab_variant=ab_variant,
                        emit=on_provider_event,
                        initial_corpus=initial_corpus,
                        translator_api_key=ark_key,
                        translator_base_url=ark_base,
                        translator_model=ark_model,
                        **provider_extra,
                    )
                    await provider.start()
                    if reconnecting and existing_run is not None:
                        audio_billable_sec_base = float(existing_run.get("base_sec") or 0.0)
                        reconnect_offset = audio_billable_sec_base + float(existing_run.get("effective_sec") or 0.0)
                        if reconnect_offset > 0:
                            provider.set_audio_offset(reconnect_offset)
                    else:
                        start_offset = float(cmd.get("audio_offset_sec") or 0.0)
                        if start_offset > 0:
                            provider.set_audio_offset(start_offset)
                        audio_billable_sec_base = max(0.0, start_offset)
                except ProviderError as exc:
                    provider = None
                    if audio_reservation_id and not reconnecting:
                        billing.refund_reservation(audio_reservation_id, reason=str(exc))
                        audio_reservation_id = None
                    await send_json_safe({"type": "error", "message": str(exc)})
                    continue
                except Exception as exc:
                    # 显式暴露未知引擎启动异常并安全退还冻结点数，避免 WS 直接断开触发无头重连
                    traceback.print_exc()
                    provider = None
                    if audio_reservation_id and not reconnecting:
                        billing.refund_reservation(audio_reservation_id, reason=f"语音引擎启动失败：{exc}")
                        audio_reservation_id = None
                    await send_json_safe({"type": "error", "message": f"语音引擎启动失败：{exc}"})
                    continue

                started_at = time.monotonic() - float(cmd.get("audio_offset_sec") or 0.0)
                if resuming_existing:
                    session_id = resume_sid
                    if session_title:
                        storage.rename_session(session_id, session_title)
                else:
                    session_id = storage.create_session(
                        user_tag=user_tag,
                        user_id=user_id,
                        ab_variant=ab_variant,
                        provider=provider_name,
                        title=session_title,
                        mode=session_mode,
                    )
                    if active_slide:
                        storage.append_event(
                            session_id,
                            kind="slide",
                            timestamp_sec=0.0,
                            payload=active_slide,
                        )
                billing.start_or_resume_audio_run(
                    run_id,
                    session_id=session_id,
                    user_id=user_id,
                    base_sec=audio_billable_sec_base,
                    reservation_id=audio_reservation_id or "",
                )
                app[APP_ACTIVE_SESSIONS_KEY][session_id] = {"run_id": run_id, "user_id": user_id}

                started_payload: dict[str, Any] = {
                    "type": "started",
                    "session_id": session_id,
                    "run_id": run_id,
                    "resumed": resuming_existing,
                    "reconnected": reconnecting,
                    "provider": provider_name,
                    "ab_variant": ab_variant,
                    "active_slide": active_slide,
                }
                if user_obj:
                    wallet = billing.get_wallet_buckets(user_id)
                    started_payload["balance_points"] = wallet["available_points"]
                    started_payload["wallet"] = wallet
                await send_json_safe(started_payload)

            elif action == "audio_chunk":
                raw_b64 = str(cmd.get("pcm_b64") or "")
                pcm_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
                if not pcm_bytes and int(cmd.get("sample_count") or 0) > 0:
                    pcm_bytes = b"\x00\x00" * int(cmd.get("sample_count"))
                try:
                    await ingest_audio_bytes(
                        pcm_bytes,
                        seq=cmd.get("seq"),
                        start_sample=cmd.get("start_sample"),
                        sample_count=cmd.get("sample_count"),
                    )
                except Exception as exc:
                    await send_json_safe({"type": "error", "message": str(exc)})

            elif action == "pause":
                paused = True
                await flush_unpersisted_segments()
                # 云端实时流式引擎在长时间暂停无音频帧时会被上游主动断开，暂停时主动优雅收尾，续录时重建新连接
                if provider is not None and provider.provider_name in ("volc_sauc", "doubao_ast", "aliyun"):
                    paused_billable_sec = _current_effective_sec(provider)
                    paused_offset_sec = audio_billable_sec_base + paused_billable_sec
                    cur_p = provider
                    provider = None
                    provider_suspended = True
                    try:
                        await asyncio.wait_for(cur_p.finish(), timeout=2.5)
                    except Exception:
                        pass
                    try:
                        await cur_p.close()
                    except Exception:
                        pass
                await send_json_safe({"type": "paused", "session_id": session_id, "run_id": run_id})

            elif action == "resume":
                need_rebuild = provider_suspended or (
                    provider is not None
                    and provider.provider_name in ("volc_sauc", "doubao_ast", "aliyun")
                    and (
                        getattr(provider, "_fatal_error", None) is not None
                        or (getattr(provider, "_ws", None) is not None and getattr(provider, "_ws").closed)
                    )
                )
                if need_rebuild and provider_init_cfg:
                    if provider is not None:
                        try:
                            await provider.close()
                        except Exception:
                            pass
                        provider = None
                    resume_eff = (captured_samples / 16000.0) if used_dedup_ingest else paused_billable_sec
                    resume_offset = max(paused_offset_sec, audio_billable_sec_base + resume_eff)
                    try:
                        provider = await _recreate_live_provider(resume_offset)
                        provider_suspended = False
                    except Exception as exc:
                        paused = True
                        await send_json_safe({"type": "error", "message": f"恢复录音重连语音引擎失败：{exc}"})
                        continue
                paused = False
                await send_json_safe({"type": "resumed", "session_id": session_id, "run_id": run_id})

            elif action == "ping":
                await send_json_safe({"type": "pong", "ts": round(time.time(), 2)})

            elif action == "seek_offset":
                if provider is not None:
                    await provider.flush_current_utterance()
                    provider.set_audio_offset(float(cmd.get("offset_sec") or 0.0))

            elif action == "select_slide":
                slide_card = cmd.get("slide_card")
                slide_id = cmd.get("slide_id")
                if isinstance(slide_card, dict) and slide_card.get("slide_id"):
                    active_slide = slide_card
                    slides_by_id[slide_card["slide_id"]] = slide_card
                elif slide_id and slide_id in slides_by_id:
                    active_slide = slides_by_id[slide_id]
                else:
                    await send_json_safe({"type": "error", "message": f"未找到指定课件页: {slide_id}"})
                    continue

                assert active_slide is not None
                state_machine.set_active_slide(active_slide.get("slide_id"))
                elapsed = round(time.monotonic() - (started_at or time.monotonic()), 2)
                if session_id and not cmd.get("already_persisted"):
                    storage.append_event(
                        session_id,
                        kind="slide",
                        timestamp_sec=elapsed,
                        payload=active_slide,
                    )
                if provider is not None and ab_variant == "B":
                    try:
                        await provider.update_slide_corpus(_build_corpus_for_slide(active_slide))
                    except Exception as exc:
                        await send_json_safe({"type": "error", "message": f"动态更新热词失败: {exc}"})
                await send_json_safe({"type": "slide_activated", "slide": active_slide})

            elif action == "mark_confusion":
                raw_ts = cmd.get("anchor_sec") if cmd.get("anchor_sec") is not None else cmd.get("timestamp_sec")
                anchor = float(raw_ts) if raw_ts is not None else _current_effective_sec(provider)
                win_start = float(cmd.get("window_start") if cmd.get("window_start") is not None else max(0.0, anchor - 8.0))
                win_end = float(cmd.get("window_end") if cmd.get("window_end") is not None else anchor + 2.0)
                seg_dicts = [s.to_dict() for s in state_machine.segments]
                raw_mark = {
                    "mark_id": str(cmd.get("mark_id") or f"conf_{uuid.uuid4().hex[:8]}"),
                    "run_id": run_id,
                    "timestamp_sec": round(anchor, 2),
                    "anchor_sec": round(anchor, 2),
                    "window_start": round(win_start, 2),
                    "window_end": round(win_end, 2),
                    "bound_seg_id": cmd.get("bound_seg_id"),
                    "slide_id": active_slide.get("slide_id") if active_slide else None,
                    "context_en": str(cmd.get("context_en") or ""),
                    "context_zh": str(cmd.get("context_zh") or ""),
                }
                bound_mark = raw_mark if raw_mark.get("bound_seg_id") else bind_mark_to_segments(raw_mark, seg_dicts)
                if session_id:
                    persisted_mark = storage.upsert_confusion_mark(session_id, bound_mark)
                    if persisted_mark:
                        bound_mark = persisted_mark
                    storage.record_telemetry(
                        session_id=session_id,
                        user_tag=user_tag,
                        ab_variant=ab_variant,
                        event_name="confusion_mark",
                        detail={"mark_id": bound_mark["mark_id"], "anchor_sec": bound_mark["anchor_sec"]},
                    )
                await send_json_safe({"type": "confusion_marked", "mark": bound_mark})

            elif action == "unmark_confusion":
                mid = str(cmd.get("mark_id") or "").strip()
                if session_id and mid:
                    storage.delete_confusion_mark(session_id, mid)
                await send_json_safe({"type": "confusion_unmarked", "session_id": session_id, "mark_id": mid})

            elif action == "discard":
                if replay_task and not replay_task.done():
                    replay_task.cancel()
                paused = False
                provider_suspended = False
                if provider is not None:
                    cur_p = provider
                    provider = None
                    try:
                        await cur_p.close()
                    except Exception:
                        pass
                discard_sid = session_id
                _clear_active_session()
                if audio_reservation_id:
                    rid = audio_reservation_id
                    audio_reservation_id = None
                    audio_reserved_hold_mp = 0
                    billing.refund_reservation(rid, reason="user_discard_recording")
                if discard_sid and not resuming_existing:
                    storage.delete_session(discard_sid, user_id=user_id)
                session_id = None
                payload_out: dict[str, Any] = {"type": "session_discarded", "session_id": discard_sid, "run_id": run_id}
                if user_id:
                    payload_out["wallet"] = billing.get_wallet_buckets(user_id)
                await send_json_safe(payload_out)

            elif action == "replay_sample":
                if provider is None:
                    await send_json_safe({"type": "error", "message": "请先启动会话再回放样音"})
                    continue
                if replay_task and not replay_task.done():
                    replay_task.cancel()
                sample_id = str(cmd.get("sample_id", "csc5051_eval"))
                speed = float(cmd.get("speed", 1.0))
                replay_task = asyncio.create_task(run_sample_replay(sample_id, speed))

            elif action == "stop":
                if replay_task and not replay_task.done():
                    replay_task.cancel()
                req_stop_run = str(cmd.get("run_id") or run_id or "").strip()
                if provider is None and req_stop_run:
                    cached_receipt = billing.finalize_audio_run(req_stop_run)
                    if cached_receipt:
                        await send_json_safe(cached_receipt)
                        continue
                await finalize_session()

    finally:
        if replay_task and not replay_task.done():
            replay_task.cancel()
        _clear_active_session()
        if provider is not None:
            bill_sec = _current_effective_sec(provider)
            try:
                await flush_unpersisted_segments()
                if not allow_reconnect and audio_reservation_id:
                    await settle_audio_reservation(bill_sec)
            except Exception:
                if not allow_reconnect and audio_reservation_id:
                    billing.refund_reservation(audio_reservation_id, reason="disconnect_cleanup")
            await provider.close()
        elif not allow_reconnect and audio_reservation_id:
            billing.refund_reservation(audio_reservation_id, reason="disconnect_cleanup")
    return ws


@web.middleware
async def no_stale_static_middleware(request: web.Request, handler):
    resp = await handler(request)
    p = request.path
    if p in ("/", "/sw.js", "/manifest.json") or p.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
    return resp


async def handle_save_subtitle_note(request: web.Request) -> web.Response:
    """保存或更新某一句字幕下的学生课堂批注。"""
    sid = request.match_info["session_id"]
    storage = request.app[APP_STORAGE_KEY]
    if storage.get_session_detail(sid) is None:
        return web.json_response({"error": f"未找到会话 {sid}"}, status=404)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    if "seg_id" not in data:
        return web.json_response({"error": "缺少 seg_id"}, status=400)
    ok = storage.update_subtitle_note(sid, int(data["seg_id"]), str(data.get("note", "")))
    return web.json_response({"ok": ok, "session_id": sid, "seg_id": int(data["seg_id"])})


async def handle_extract_syllabus_ddl(request: web.Request) -> web.Response:
    """从课程大纲文本自动提取重要 DDL（用于课外回访与手机日历导出）。"""
    app = request.app
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    syllabus_text = str(data.get("syllabus_text") or "").strip()
    if not syllabus_text:
        return web.json_response({"error": "请先输入或载入课程大纲文本"}, status=400)
    llm_key, llm_base_url, llm_model = _resolve_llm_creds(app, data)
    res = await extract_syllabus_ddls(
        syllabus_text,
        llm_api_key=llm_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
    )
    return web.json_response(res)


# ---------- v2 统一登录认证、钱包计费、兑换码与爱发电全自动支付 ----------


async def handle_auth_send_otp(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    email = str(data.get("email") or "").strip()
    billing: BillingManager = request.app[APP_BILLING_KEY]
    try:
        code = billing.issue_otp(email, client_ip=_client_ip_from_request(request))
        res = await billing.send_otp_email(email.lower(), code, env=request.app[APP_ENV_KEY])
        return web.json_response(res)
    except (BillingValidationError, RateLimitError, AuthError) as exc:
        return _billing_error_response(exc)
    except Exception as exc:
        return web.json_response({"error": f"发送验证码失败: {exc}"}, status=500)


async def handle_auth_verify_otp(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    email = str(data.get("email") or "").strip()
    code = str(data.get("code") or "").strip()
    try:
        res = request.app[APP_BILLING_KEY].verify_otp_and_login(
            email,
            code,
            client_ip=_client_ip_from_request(request),
        )
        return web.json_response(res)
    except (BillingValidationError, RateLimitError, AuthError) as exc:
        return _billing_error_response(exc)


async def handle_auth_me(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    if user is None:
        return web.json_response(
            {
                "logged_in": False,
                "enforce_auth": _is_billing_enforced(request.app),
                "signup_bonus_points": SIGNUP_BONUS_POINTS,
            }
        )
    return web.json_response({"logged_in": True, "enforce_auth": _is_billing_enforced(request.app), "user": user})


async def handle_auth_logout(request: web.Request) -> web.Response:
    tok = _extract_auth_token(request)
    revoked = request.app[APP_BILLING_KEY].revoke_token(tok)
    return web.json_response({"ok": True, "revoked": revoked})


async def handle_billing_catalog(request: web.Request) -> web.Response:
    app = request.app
    afdian_creator_url = _resolve_env(app, "AFDIAN_CREATOR_URL")
    return web.json_response(
        {
            "exchange_rate": "1 元 = 100 点",
            "signup_bonus_points": SIGNUP_BONUS_POINTS,
            "early_bird_banner": "当前为校园内测阶段，现享早鸟 5 折特惠价（原价 2 倍）；后续功能与算力升级后将逐步恢复原价。",
            "early_bird_discount_pct": 50,
            "rates": {
                "live_audio_per_min": 3,
                "doc_page": 1,
                "photo_translate": 2,
                "word_lookup": 0,
            },
            "skus": list(RECHARGE_SKUS.values()),
            "afdian_configured": bool(_resolve_env(app, "AFDIAN_USER_ID") and _resolve_env(app, "AFDIAN_API_TOKEN")),
            "afdian_creator_url": afdian_creator_url,
            "supports_redeem_code": True,
        }
    )


async def handle_billing_orders_list(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        if user is None:
            raise AuthError("请先登录")
    except AuthError as exc:
        return _billing_error_response(exc)
    orders = request.app[APP_BILLING_KEY].get_user_orders(user["user_id"])
    return web.json_response({"orders": orders})


async def handle_billing_checkout(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        if user is None:
            raise AuthError("请先登录后再创建充值订单")
        data = await request.json()
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)

    sku_id = str(data.get("sku_id") or "").strip()
    try:
        order = request.app[APP_BILLING_KEY].create_payment_order(user["user_id"], sku_id)
    except BillingValidationError as exc:
        return _billing_error_response(exc)

    app = request.app
    # 读取对应档位在 .env 中的爱发电直达链接（如 AFDIAN_PLAN_URL_TIER_3），缺失则回退创作者主页
    env_plan_key = f"AFDIAN_PLAN_URL_{sku_id.upper()}"
    base_url = _resolve_env(app, env_plan_key) or _resolve_env(app, "AFDIAN_CREATOR_URL")
    if base_url:
        sep = "&" if "?" in base_url else "?"
        pay_url = f"{base_url}{sep}custom_order_id={order['order_id']}"
    else:
        pay_url = ""

    return web.json_response(
        {
            **order,
            "pay_url": pay_url,
            "remark_hint": f"若付款页面未自动填入订单号，请在留言备注里粘贴：{order['order_id']}",
            "afdian_configured": bool(pay_url),
        }
    )


async def handle_billing_order_sync(request: web.Request) -> web.Response:
    """用户点击「我已支付，立即刷新」时主动调用爱发电 query-order 接口核对订单，兜底防止 Webhook 漏单。"""
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        if user is None:
            raise AuthError("请先登录")
    except AuthError as exc:
        return _billing_error_response(exc)

    order_id = request.match_info["order_id"]
    billing: BillingManager = request.app[APP_BILLING_KEY]
    order = billing.get_order(order_id)
    if not order or order["user_id"] != user["user_id"]:
        return web.json_response({"error": f"未找到订单 {order_id}"}, status=404)
    if order["status"] == "PAID":
        latest_user = billing.get_user(user["user_id"])
        return web.json_response({"paid": True, "order": order, "balance_points": latest_user["balance_points"] if latest_user else 0.0})

    afd_uid = _resolve_env(request.app, "AFDIAN_USER_ID")
    afd_tok = _resolve_env(request.app, "AFDIAN_API_TOKEN")
    if not (afd_uid and afd_tok):
        return web.json_response(
            {
                "paid": False,
                "order": order,
                "message": "服务器尚未配置爱发电 API 凭证，暂无法自动查单；请等待回调或联系管理员使用兑换码补单。",
            }
        )

    try:
        orders = await billing.query_afdian_orders(
            user_id=afd_uid,
            api_token=afd_tok,
            http_session=request.app.get(APP_LLM_HTTP_KEY),
        )
        matched = None
        for o in orders:
            if str(o.get("custom_order_id") or "") == order_id or order_id in str(o.get("remark") or ""):
                matched = o
                break
        if matched and int(matched.get("status", 0)) == 2:
            res = billing.fulfill_afdian_order(
                out_trade_no=str(matched.get("out_trade_no") or ""),
                total_amount=str(matched.get("total_amount") or "0"),
                status=int(matched.get("status", 0)),
                custom_order_id=str(matched.get("custom_order_id") or ""),
                remark=str(matched.get("remark") or ""),
            )
            return web.json_response({"paid": bool(res.get("handled")), "result": res})
        return web.json_response({"paid": False, "order": order, "message": "暂未查到该订单的已付款记录，请稍候 3 秒再试。"})
    except Exception as exc:
        return web.json_response({"error": f"查单失败: {exc}"}, status=502)


async def handle_afdian_webhook(request: web.Request) -> web.Response:
    """接收爱发电异步 Webhook 推送（严格返回 `{\"ec\": 200, \"em\": \"\"}`）。"""
    app = request.app
    secret = _resolve_env(app, "AFDIAN_WEBHOOK_SECRET")
    if secret:
        got_secret = (request.query.get("token") or request.headers.get("X-Webhook-Secret") or "").strip()
        if not got_secret or not hmac.compare_digest(got_secret, secret):
            return web.json_response({"ec": 403, "em": "invalid webhook secret"}, status=403)

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ec": 400, "em": "invalid json"}, status=400)

    data_obj = payload.get("data") or {}
    if data_obj.get("type") != "order" or not isinstance(data_obj.get("order"), dict):
        return web.json_response({"ec": 200, "em": ""})

    order_info = data_obj["order"]
    out_trade_no = str(order_info.get("out_trade_no") or "").strip()
    billing: BillingManager = app[APP_BILLING_KEY]

    # 若服务端配齐了爱发电 API，则二次主动反查核验真实性，杜绝任何伪造 POST 回调
    afd_uid = _resolve_env(app, "AFDIAN_USER_ID")
    afd_tok = _resolve_env(app, "AFDIAN_API_TOKEN")
    if afd_uid and afd_tok and out_trade_no:
        try:
            remote_list = await billing.query_afdian_orders(
                user_id=afd_uid,
                api_token=afd_tok,
                out_trade_no=out_trade_no,
                http_session=app.get(APP_LLM_HTTP_KEY),
            )
            if not remote_list:
                return web.json_response({"ec": 400, "em": "order not found on afdian"}, status=400)
            order_info = remote_list[0]
        except Exception as exc:
            return web.json_response({"ec": 502, "em": f"verify failed: {exc}"}, status=502)

    try:
        billing.fulfill_afdian_order(
            out_trade_no=str(order_info.get("out_trade_no") or ""),
            total_amount=str(order_info.get("total_amount") or "0"),
            status=int(order_info.get("status", 0)),
            custom_order_id=str(order_info.get("custom_order_id") or ""),
            remark=str(order_info.get("remark") or ""),
        )
    except BillingValidationError as exc:
        return web.json_response({"ec": 400, "em": str(exc)}, status=400)
    return web.json_response({"ec": 200, "em": ""})


async def handle_billing_redeem(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        if user is None:
            raise AuthError("请先使用邮箱登录后再兑换点数")
        data = await request.json()
        res = request.app[APP_BILLING_KEY].redeem_code(
            user["user_id"],
            str(data.get("code") or ""),
            client_ip=_client_ip_from_request(request),
        )
        return web.json_response(res)
    except (AuthError, BillingValidationError, RateLimitError) as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "兑换请求体必须为合法 JSON"}, status=400)


async def handle_billing_ledger(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        if user is None:
            raise AuthError("请先登录")
    except AuthError as exc:
        return _billing_error_response(exc)
    items = request.app[APP_BILLING_KEY].get_user_ledger(user["user_id"])
    return web.json_response({"user": user, "ledger": items})


async def handle_admin_generate_codes(request: web.Request) -> web.Response:
    admin_secret = _resolve_env(request.app, "ADMIN_SECRET")
    got_secret = (request.headers.get("X-Admin-Secret") or "").strip()
    if not admin_secret or not hmac.compare_digest(got_secret, admin_secret):
        return web.json_response({"error": "无管理员权限（缺少或错误的 X-Admin-Secret）"}, status=403)
    try:
        data = await request.json()
        codes = request.app[APP_BILLING_KEY].create_redeem_codes(
            points=int(data.get("points", 300)),
            count=int(data.get("count", 5)),
            price_cny=float(data.get("price_cny", 0.0)),
            batch_tag=str(data.get("batch_tag") or "admin_api"),
        )
        return web.json_response({"ok": True, "codes": codes})
    except BillingValidationError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)


# ---------- v2 整份课件精译 & 单页拍照重排接口 ----------


async def handle_docs_upload(request: web.Request) -> web.Response:
    """上传整份课件（支持 multipart `.pptx/.docx/.pdf/.txt/.md`、base64 JSON 或前端渲染页列表）。"""
    app = request.app
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=True)
    except AuthError as exc:
        return _billing_error_response(exc)

    title = ""
    doc_type = ""
    user_tag = user["email"] if user else "anonymous"
    user_id = user["user_id"] if user else ""
    pages: list[dict[str, Any]] = []

    try:
        ctype = (request.content_type or "").lower()
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            file_bytes = b""
            filename = "courseware.pptx"
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "file":
                    filename = part.filename or filename
                    file_bytes = await part.read(decode=False)
                elif part.name == "title":
                    title = (await part.text()).strip()
                elif part.name == "user_tag" and not user:
                    user_tag = (await part.text()).strip() or "anonymous"
            if not file_bytes:
                return web.json_response({"error": "请选择并上传有效的课件文件（file 字段为空）"}, status=400)
            doc_type, pages = parse_document_bytes(filename, file_bytes)
            title = title or Path(filename).stem
        else:
            data = await request.json()
            if not user and data.get("user_tag"):
                user_tag = str(data.get("user_tag"))
            title = str(data.get("title") or "").strip()
            if isinstance(data.get("pages"), list) and data["pages"]:
                doc_type = str(data.get("doc_type") or "pdf_rendered").strip()
                pages = normalize_client_pages(data["pages"], deck_title=title)
                title = title or "已导入课件"
            elif data.get("file_base64") and data.get("filename"):
                raw_b64 = str(data["file_base64"])
                if "," in raw_b64 and raw_b64.startswith("data:"):
                    raw_b64 = raw_b64.split(",", 1)[1]
                file_bytes = base64.b64decode(raw_b64)
                filename = str(data["filename"])
                doc_type, pages = parse_document_bytes(filename, file_bytes)
                title = title or Path(filename).stem
            else:
                return web.json_response({"error": "请上传课件文件（file），或提交 pages / file_base64 数据"}, status=400)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        return web.json_response({"error": f"解析课件失败: {exc}"}, status=400)

    detail = app[APP_STORAGE_KEY].create_document(
        title=title or "未命名课件",
        doc_type=doc_type or "pptx",
        pages=pages,
        user_id=user_id,
        user_tag=user_tag,
        kind="courseware",
    )
    return web.json_response(detail)


async def handle_docs_list(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    uid = user["user_id"] if user else ""
    kind = (request.query.get("kind") or "").strip()
    docs = request.app[APP_STORAGE_KEY].list_documents(user_id=uid, kind=kind)
    return web.json_response({"documents": docs})


async def handle_docs_get(request: web.Request) -> web.Response:
    did = request.match_info["doc_id"]
    detail = request.app[APP_STORAGE_KEY].get_document_detail(did)
    if detail is None:
        return web.json_response({"error": f"未找到课件 {did}"}, status=404)
    return web.json_response(detail)


async def handle_docs_rename(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        data = await request.json()
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    did = request.match_info["doc_id"]
    uid = user["user_id"] if user else ""
    ok = request.app[APP_STORAGE_KEY].rename_document(did, str(data.get("title") or ""), user_id=uid)
    if not ok:
        return web.json_response({"error": f"未找到课件 {did}"}, status=404)
    return web.json_response({"ok": True, "doc_id": did})


async def handle_docs_delete(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    did = request.match_info["doc_id"]
    uid = user["user_id"] if user else ""
    ok = request.app[APP_STORAGE_KEY].delete_document(did, user_id=uid)
    if not ok:
        return web.json_response({"error": f"未找到课件 {did}"}, status=404)
    return web.json_response({"ok": True, "doc_id": did})


async def handle_batch_delete_docs(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
        data = await request.json()
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)
    ids = list(data.get("doc_ids") or [])
    if not ids:
        return web.json_response({"results": []})
    uid = user["user_id"] if user else ""
    results = request.app[APP_STORAGE_KEY].batch_delete_documents(ids, user_id=uid)
    return web.json_response({"results": results})


async def handle_doc_mindmap(request: web.Request) -> web.Response:
    """为课件生成或读取已缓存的知识思维导图（0 点/次，优先复用已有页标题树）。"""
    did = request.match_info["doc_id"]
    storage = request.app[APP_STORAGE_KEY]
    detail = storage.get_document_detail(did)
    if detail is None:
        return web.json_response({"error": f"未找到课件 {did}"}, status=404)
    try:
        data = await request.json() if request.can_read_body else {}
    except Exception:
        data = {}
    force = bool(data.get("force", False))
    existing = detail["document"].get("mindmap")
    if existing and not force:
        return web.json_response({"doc_id": did, "cached": True, "mindmap": existing})

    llm_key, llm_base, llm_model = _resolve_llm_creds(request.app, {})
    mm = await generate_doc_mindmap(
        doc_title=str(detail["document"].get("title") or ""),
        pages=detail.get("pages") or [],
        llm_api_key=llm_key,
        llm_base_url=llm_base,
        llm_model=llm_model,
        http_session=request.app.get(APP_LLM_HTTP_KEY),
    )
    storage.save_document_mindmap(did, mm)
    return web.json_response({"doc_id": did, "cached": False, "mindmap": mm})


async def handle_session_stop_http(request: web.Request) -> web.Response:
    """HTTP 幂等收尾兜底：当断网重连未能通过 WS 发送 stop 时，安全封账历史 run 并返回收据。"""
    sid = request.match_info["session_id"]
    storage = request.app[APP_STORAGE_KEY]
    billing = request.app[APP_BILLING_KEY]
    detail = storage.get_session_detail(sid)
    if detail is None:
        return web.json_response({"error": f"未找到课堂 {sid}"}, status=404)
    try:
        data = await request.json() if request.can_read_body else {}
    except Exception:
        data = {}
    req_run_id = str(data.get("run_id") or "").strip()
    if req_run_id:
        run_row = billing.get_audio_run(req_run_id)
        if run_row and run_row.get("status") == "STOPPED" and run_row.get("receipt_json"):
            return web.json_response(json.loads(run_row["receipt_json"]))
        if run_row and run_row.get("session_id") == sid:
            eff_sec = float(run_row.get("effective_sec") or 0.0)
            dur_sec = float(run_row.get("base_sec") or 0.0) + eff_sec
            rid = str(run_row.get("reservation_id") or "")
            settled = None
            if rid:
                actual_mp = max(0, int(round(eff_sec * BILLING_RATES_MP["live_audio_per_sec"])))
                settled = (
                    billing.refund_reservation(rid, reason="零秒有效语音，全额退回")
                    if actual_mp == 0
                    else billing.settle_reservation(
                        rid,
                        actual_mp=actual_mp,
                        kind="consume_audio",
                        title=f"实时双语听课 {round(eff_sec / 60.0, 1)} 分钟",
                        meta={"session_id": sid, "run_id": req_run_id, "billable_sec": round(eff_sec, 2)},
                    )
                )
            storage.finish_session(sid, duration_sec=dur_sec)
            storage.rebind_session_marks(sid)
            request.app[APP_ACTIVE_SESSIONS_KEY].pop(sid, None)
            receipt = {
                "type": "session_saved",
                "session_id": sid,
                "run_id": req_run_id,
                "duration_sec": round(dur_sec, 2),
                "effective_sec": round(eff_sec, 2),
                **({"billing": settled} if settled else {}),
            }
            billing.finalize_audio_run(req_run_id, receipt=receipt)
            return web.json_response(receipt)
    request.app[APP_ACTIVE_SESSIONS_KEY].pop(sid, None)
    return web.json_response({"type": "session_saved", "session_id": sid, "duration_sec": detail["session"]["duration_sec"]})


async def _translate_single_doc_page(
    app: web.Application,
    *,
    doc_id: str,
    page_num: int,
    user: dict[str, Any] | None,
    force: bool = False,
) -> tuple[dict[str, Any], int]:
    """翻译并持久化单页课件（基于页级并发锁与数据库权益锁，确保多路触发最多扣 1 点）。"""
    storage: LectureStorage = app[APP_STORAGE_KEY]
    billing: BillingManager = app[APP_BILLING_KEY]
    uid = user["user_id"] if user else "anon"
    entitlement_key = f"{uid}:{doc_id}:{int(page_num)}"
    lock = app[APP_PAGE_LOCKS_KEY].setdefault(entitlement_key, asyncio.Lock())

    async with lock:
        page = storage.get_document_page(doc_id, page_num)
        if page is None:
            raise web.HTTPNotFound(text=json.dumps({"error": f"未找到课件第 {page_num} 页"}, ensure_ascii=False))

        if page["status"] == "READY" and not force and page.get("blocks"):
            return {"page": page, "cached": True, "charged_points": 0.0}, 200

        ent = billing.acquire_translation_entitlement(uid, doc_id, page_num, force=force)
        if ent["action"] == "cached":
            return {"page": page, "cached": True, "charged_points": 0.0}, 200

        res_info: dict[str, Any] | None = None
        if user is not None:
            try:
                res_info = billing.reserve_points(
                    user["user_id"],
                    scene="doc_page",
                    hold_mp=BILLING_RATES_MP["doc_page"],
                )
            except InsufficientPointsError:
                billing.finish_translation_entitlement(entitlement_key, status="FAILED")
                raise

        llm_key, llm_base, llm_model = _resolve_llm_creds(app, {})
        try:
            reflow = await reflow_slide_content(
                title_en=page["title_en"],
                raw_text=page["raw_text"],
                raw_tables=page.get("raw_tables") or [],
                image_data_url=page["image_data_url"],
                api_key=llm_key,
                base_url=llm_base,
                model=llm_model,
                http_session=app.get(APP_LLM_HTTP_KEY),
            )
            if reflow.get("mode") == "missing_llm_key":
                updated = storage.save_page_reflow(
                    doc_id,
                    page_num,
                    reflow,
                    status="FALLBACK_DICTIONARY",
                    error_msg=str(reflow.get("error") or ""),
                )
                refund_res = billing.refund_reservation(res_info["req_id"], reason="missing_llm_key") if res_info else None
                billing.finish_translation_entitlement(entitlement_key, status="FAILED")
                return {
                    "page": updated,
                    "cached": False,
                    "charged_points": 0.0,
                    "billing": refund_res,
                    "error": reflow.get("error"),
                }, 200

            updated = storage.save_page_reflow(doc_id, page_num, reflow, status="READY", error_msg="")
            settled = (
                billing.settle_reservation(
                    res_info["req_id"],
                    actual_mp=BILLING_RATES_MP["doc_page"],
                    kind="consume_doc",
                    title=f"课件精译 P{page_num}：{reflow['title_zh'][:28]}",
                    meta={"doc_id": doc_id, "page_num": page_num},
                )
                if res_info
                else None
            )
            billing.finish_translation_entitlement(
                entitlement_key,
                status="DONE",
                req_id=(res_info["req_id"] if res_info else ""),
            )
            return {
                "page": updated,
                "cached": False,
                "charged_points": settled["charged_points"] if settled else 0.0,
                "billing": settled,
            }, 200
        except Exception as exc:
            if res_info:
                billing.refund_reservation(res_info["req_id"], reason=str(exc))
            billing.finish_translation_entitlement(entitlement_key, status="FAILED")
            storage.save_page_reflow(
                doc_id,
                page_num,
                {"blocks": [], "bullets_en": [], "bullets_zh": [], "hot_words": [], "glossary": {}},
                status="FAILED",
                error_msg=str(exc),
            )
            return {"error": f"该页重排翻译失败（已全额退点）: {exc}"}, 502


async def handle_doc_page_translate(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=True)
    except AuthError as exc:
        return _billing_error_response(exc)
    did = request.match_info["doc_id"]
    pnum = int(request.match_info["page_num"])
    try:
        data = await request.json() if request.can_read_body else {}
    except Exception:
        data = {}
    force = bool(data.get("force", False))
    try:
        body, status = await _translate_single_doc_page(request.app, doc_id=did, page_num=pnum, user=user, force=force)
        return web.json_response(body, status=status)
    except InsufficientPointsError as exc:
        return _billing_error_response(exc)
    except web.HTTPNotFound:
        return web.json_response({"error": f"未找到课件 {did} 第 {pnum} 页"}, status=404)


async def handle_doc_batch_translate(request: web.Request) -> web.Response:
    """批量并发（限制并发 3）精译指定页码列表或尚未翻译的页面。"""
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=True)
        data = await request.json() if request.can_read_body else {}
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        data = {}

    did = request.match_info["doc_id"]
    detail = request.app[APP_STORAGE_KEY].get_document_detail(did)
    if detail is None:
        return web.json_response({"error": f"未找到课件 {did}"}, status=404)

    req_pages = data.get("page_nums")
    force = bool(data.get("force", False))
    target_nums = [int(x) for x in req_pages] if isinstance(req_pages, list) and req_pages else [
        p["page_num"] for p in detail["pages"] if force or p["status"] != "READY"
    ]
    if not target_nums:
        return web.json_response({"ok": True, "translated": [], "stopped_reason": "全部页面均已精译完成"})

    sem = asyncio.Semaphore(3)
    results: list[dict[str, Any]] = []
    stopped_reason = ""

    async def _worker(pnum: int) -> dict[str, Any]:
        async with sem:
            try:
                body, status = await _translate_single_doc_page(request.app, doc_id=did, page_num=pnum, user=user, force=force)
                return {"page_num": pnum, "status": status, **body}
            except InsufficientPointsError as exc:
                return {"page_num": pnum, "status": 402, "code": "INSUFFICIENT_POINTS", "error": str(exc), "balance_points": exc.balance_points}

    batch_res = await asyncio.gather(*(_worker(n) for n in target_nums[:40]))
    for item in batch_res:
        if item.get("status") == 402 and not stopped_reason:
            stopped_reason = str(item.get("error") or "算力点数不足，剩余页面已暂停")
        results.append(item)

    latest = request.app[APP_STORAGE_KEY].get_document_detail(did)
    return web.json_response({"results": results, "stopped_reason": stopped_reason, "document": latest["document"] if latest else None})


async def handle_doc_export(request: web.Request) -> web.Response:
    did = request.match_info["doc_id"]
    detail = request.app[APP_STORAGE_KEY].get_document_detail(did)
    md = request.app[APP_STORAGE_KEY].export_document_markdown(did)
    if md is None:
        return web.json_response({"error": f"未找到课件 {did}"}, status=404)
    title = str(((detail or {}).get("document") or {}).get("title") or did)
    fmt = (request.query.get("format") or "").lower()
    if fmt == "md":
        return web.Response(
            text=md,
            content_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="{did}.md"'},
        )
    if fmt == "doc":
        doc_html = _markdown_to_clean_html(title, md, for_word=True)
        return web.Response(
            text=doc_html,
            content_type="application/msword",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{did}.doc"'},
        )
    if fmt in ("html", "pdf"):
        html_doc = _markdown_to_clean_html(title, md, for_word=False, auto_print=(fmt == "pdf" or request.query.get("print") == "1"))
        return web.Response(text=html_doc, content_type="text/html", charset="utf-8")
    return web.json_response({"doc_id": did, "markdown": md})


async def handle_photo_translate(request: web.Request) -> web.Response:
    """单页拍照 / 相册传图语义重排翻译（2 点/张，原子预扣、失败全额退点并存入拍照历史）。"""
    app = request.app
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=True)
        data = await request.json()
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)

    image_data_url = str(data.get("image_data_url") or "").strip()
    raw_text = str(data.get("raw_text") or "").strip()
    title = str(data.get("title") or "").strip()
    if not image_data_url and not raw_text:
        return web.json_response({"error": "请提供拍照图片 image_data_url 或文本 raw_text"}, status=400)

    billing: BillingManager = app[APP_BILLING_KEY]
    res_info: dict[str, Any] | None = None
    if user is not None:
        try:
            res_info = billing.reserve_points(
                user["user_id"],
                scene="photo_translate",
                hold_mp=BILLING_RATES_MP["photo_translate"],
            )
        except InsufficientPointsError as exc:
            return _billing_error_response(exc)

    llm_key, llm_base, llm_model = _resolve_llm_creds(app, {})
    vl_model = _resolve_env(app, "ARK_VL_MODEL") or _resolve_env(app, "LLM_VL_MODEL") or llm_model
    try:
        reflow = await reflow_slide_content(
            title_en=title,
            raw_text=raw_text,
            image_data_url=image_data_url or None,
            api_key=llm_key,
            base_url=llm_base,
            model=vl_model,
            http_session=app.get(APP_LLM_HTTP_KEY),
        )
        if reflow.get("mode") == "missing_llm_key":
            if res_info:
                billing.refund_reservation(res_info["req_id"], reason="missing_llm_key")
            return web.json_response({"ok": False, "charged_points": 0.0, **reflow}, status=200)

        doc_detail = app[APP_STORAGE_KEY].create_document(
            title=title or reflow["title_zh"] or reflow["title_en"] or "拍照重排笔记",
            doc_type="photo",
            pages=[
                {
                    "page_num": 1,
                    "title_en": reflow["title_en"],
                    "raw_text": raw_text or "\n".join(reflow["bullets_en"]),
                    "image_data_url": image_data_url,
                }
            ],
            user_id=user["user_id"] if user else "",
            user_tag=user["email"] if user else str(data.get("user_tag") or "anonymous"),
            kind="photo",
        )
        did = doc_detail["document"]["doc_id"]
        saved_page = app[APP_STORAGE_KEY].save_page_reflow(did, 1, reflow, status="READY", error_msg="")
        settled = (
            billing.settle_reservation(
                res_info["req_id"],
                actual_mp=BILLING_RATES_MP["photo_translate"],
                kind="consume_photo",
                title=f"拍照重排：{reflow['title_zh'][:28]}",
                meta={"doc_id": did},
            )
            if res_info
            else None
        )
        return web.json_response(
            {
                "ok": True,
                "doc_id": did,
                "page": saved_page,
                "reflow": reflow,
                "charged_points": settled["charged_points"] if settled else 0.0,
                "billing": settled,
            }
        )
    except Exception as exc:
        if res_info:
            billing.refund_reservation(res_info["req_id"], reason=str(exc))
        return web.json_response({"error": f"拍照语义重排失败（已全额退点）: {exc}"}, status=502)


async def handle_photos_list(request: web.Request) -> web.Response:
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=False)
    except AuthError as exc:
        return _billing_error_response(exc)
    uid = user["user_id"] if user else ""
    docs = request.app[APP_STORAGE_KEY].list_documents(user_id=uid, kind="photo")
    return web.json_response({"photos": docs})


async def handle_slide_reflow_preview(request: web.Request) -> web.Response:
    """直接对单页图文返回 Semantic Block Reflow 结构化 JSON（不落文档表，供调试与课中调用）。"""
    app = request.app
    try:
        user = _resolve_user_optional_or_raise(request, require_if_enforced=True)
        data = await request.json()
    except AuthError as exc:
        return _billing_error_response(exc)
    except Exception:
        return web.json_response({"error": "请求体必须为合法 JSON"}, status=400)

    billing: BillingManager = app[APP_BILLING_KEY]
    res_info = None
    if user is not None:
        try:
            res_info = billing.reserve_points(user["user_id"], scene="photo_translate", hold_mp=BILLING_RATES_MP["photo_translate"])
        except InsufficientPointsError as exc:
            return _billing_error_response(exc)

    llm_key, llm_base, llm_model = _resolve_llm_creds(app, {})
    try:
        reflow = await reflow_slide_content(
            title_en=str(data.get("title_en") or ""),
            raw_text=str(data.get("raw_text") or ""),
            raw_tables=data.get("raw_tables") or [],
            image_data_url=data.get("image_data_url"),
            api_key=llm_key,
            base_url=llm_base,
            model=_resolve_env(app, "ARK_VL_MODEL") or llm_model,
            http_session=app.get(APP_LLM_HTTP_KEY),
        )
        if res_info:
            if reflow.get("mode") == "missing_llm_key":
                billing.refund_reservation(res_info["req_id"], reason="missing_llm_key")
            else:
                settled = billing.settle_reservation(
                    res_info["req_id"],
                    actual_mp=BILLING_RATES_MP["photo_translate"],
                    kind="consume_photo",
                    title="单页图文重排",
                )
                reflow["billing"] = settled
        return web.json_response(reflow)
    except Exception as exc:
        if res_info:
            billing.refund_reservation(res_info["req_id"], reason=str(exc))
        return web.json_response({"error": f"重排失败（已全额退点）: {exc}"}, status=502)


async def handle_v2_contract(request: web.Request) -> web.Response:
    """向多端前端暴露自描述接口契约、v5.1 三桶账本与各模块在线就绪状态。"""
    app = request.app
    return web.json_response(
        {
            "version": "5.1",
            "billing_enforce_auth": _is_billing_enforced(app),
            "pricing": {
                "unit": "1 CNY = 100 points",
                "signup_bonus": SIGNUP_BONUS_POINTS,
                "early_bird_discount_pct": 50,
                "early_bird_banner": "当前为校园内测阶段，现享早鸟 5 折特惠价（原价 2 倍）；后续功能与算力升级后将逐步恢复原价。",
                "skus": list(RECHARGE_SKUS.values()),
            },
            "providers_ready": {
                "ark_llm_vlm": bool(_resolve_env(app, "ARK_API_KEY")),
                "volc_sauc_asr": bool(_resolve_env(app, "VOLC_ACCESS_TOKEN") or _resolve_env(app, "VOLC_SPEECH_API_KEY")),
                "afdian_api": bool(_resolve_env(app, "AFDIAN_USER_ID") and _resolve_env(app, "AFDIAN_API_TOKEN")),
                "smtp_email": bool(_resolve_env(app, "SMTP_HOST") and _resolve_env(app, "SMTP_USER")),
            },
            "endpoints": {
                "auth": ["/api/auth/send-otp", "/api/auth/verify-otp", "/api/auth/me", "/api/auth/logout"],
                "billing": ["/api/billing/catalog", "/api/billing/checkout", "/api/billing/orders", "/api/billing/orders/{order_id}/sync", "/api/billing/afdian/webhook", "/api/billing/redeem", "/api/billing/ledger"],
                "courseware": ["/api/docs/upload", "/api/docs", "/api/docs/{doc_id}", "/api/docs/batch-delete", "/api/docs/{doc_id}/pages/{page_num}/translate", "/api/docs/{doc_id}/translate", "/api/docs/{doc_id}/mindmap", "/api/docs/{doc_id}/export"],
                "photos": ["/api/photos/translate", "/api/photos", "/api/slides/reflow"],
                "live": ["/ws/session", "/api/sessions", "/api/sessions/batch-delete", "/api/sessions/{session_id}/marks/{mark_id}", "/api/sessions/{session_id}/stop", "/api/lookup"],
            },
        }
    )


async def _init_shared_resources(app: web.Application) -> None:
    app[APP_LLM_HTTP_KEY] = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30, connect=6),
        trust_env=False,
    )
    app[APP_BILLING_KEY].sweep_stale_reservations(max_age_sec=3600.0)


async def _cleanup_shared_resources(app: web.Application) -> None:
    http_sess = app.get(APP_LLM_HTTP_KEY)
    if http_sess is not None and not http_sess.closed:
        await http_sess.close()
    ecdict = app.get(APP_ECDICT_KEY)
    if ecdict is not None:
        ecdict.close()


def create_app(
    *,
    db_path: Path | None = None,
    decks_path: Path = DEFAULT_DECKS_PATH,
    env_file: Path = ROOT / ".env",
    ecdict_path: Path | None = None,
) -> web.Application:
    """构建 LectureLens aiohttp Application 实例。"""
    # 支持云端部署通过 LECTURELENS_DB_PATH 将 SQLite 放到独立持久卷，避免与镜像内静态数据冲突
    resolved_db = db_path or Path(os.getenv("LECTURELENS_DB_PATH") or DEFAULT_DB_PATH)
    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    resolved_ecdict = ecdict_path or Path(os.getenv("LECTURELENS_ECDICT_PATH") or DEFAULT_ECDICT_PATH)

    app = web.Application(client_max_size=32 * 1024 * 1024, middlewares=[no_stale_static_middleware])
    app[APP_ENV_KEY] = load_dotenv_file(env_file)
    app[APP_STORAGE_KEY] = LectureStorage(resolved_db)
    app[APP_BILLING_KEY] = BillingManager(resolved_db)
    app[APP_ECDICT_KEY] = EcdictStore(resolved_ecdict)
    app[APP_PRESET_SLIDES_KEY] = load_preset_decks(decks_path)
    app[APP_DEMO_SLIDES_KEY] = load_preset_decks(DEMO_SLIDES_PATH)
    app[APP_ACTIVE_SESSIONS_KEY] = {}
    app[APP_PAGE_LOCKS_KEY] = {}
    app.on_startup.append(_init_shared_resources)
    app.on_cleanup.append(_cleanup_shared_resources)

    app.router.add_get("/", handle_index)
    app.router.add_get("/health", lambda _req: web.json_response({"ok": True, "service": "sona"}))
    app.router.add_get("/manifest.json", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_static("/static/", path=WEB_DIR, name="static")

    # 系统配置与前端契约
    app.router.add_get("/api/config", handle_config)
    app.router.add_get("/api/v2/contract", handle_v2_contract)
    app.router.add_get("/api/dict/core", handle_dict_core)
    app.router.add_get("/api/demo/bundle", handle_demo_bundle)
    app.router.add_get("/api/demo/audio", handle_demo_audio)

    # 邮箱认证、点数钱包、兑换码与爱发电自动充值
    app.router.add_post("/api/auth/send-otp", handle_auth_send_otp)
    app.router.add_post("/api/auth/verify-otp", handle_auth_verify_otp)
    app.router.add_get("/api/auth/me", handle_auth_me)
    app.router.add_post("/api/auth/logout", handle_auth_logout)
    app.router.add_get("/api/billing/catalog", handle_billing_catalog)
    app.router.add_post("/api/billing/checkout", handle_billing_checkout)
    app.router.add_get("/api/billing/orders", handle_billing_orders_list)
    app.router.add_post("/api/billing/orders/{order_id}/sync", handle_billing_order_sync)
    app.router.add_post("/api/billing/afdian/webhook", handle_afdian_webhook)
    app.router.add_post("/api/billing/redeem", handle_billing_redeem)
    app.router.add_get("/api/billing/ledger", handle_billing_ledger)
    app.router.add_post("/api/billing/admin/generate-codes", handle_admin_generate_codes)

    # 整份课件上传、分页语义重排、思维导图与单页拍照翻译
    app.router.add_post("/api/docs/upload", handle_docs_upload)
    app.router.add_get("/api/docs", handle_docs_list)
    app.router.add_post("/api/docs/batch-delete", handle_batch_delete_docs)
    app.router.add_get("/api/docs/{doc_id}", handle_docs_get)
    app.router.add_patch("/api/docs/{doc_id}", handle_docs_rename)
    app.router.add_delete("/api/docs/{doc_id}", handle_docs_delete)
    app.router.add_post("/api/docs/{doc_id}/pages/{page_num}/translate", handle_doc_page_translate)
    app.router.add_post("/api/docs/{doc_id}/translate", handle_doc_batch_translate)
    app.router.add_post("/api/docs/{doc_id}/mindmap", handle_doc_mindmap)
    app.router.add_get("/api/docs/{doc_id}/export", handle_doc_export)
    app.router.add_post("/api/photos/translate", handle_photo_translate)
    app.router.add_get("/api/photos", handle_photos_list)
    app.router.add_post("/api/slides/reflow", handle_slide_reflow_preview)

    # 实时课堂与旧版兼容路由
    app.router.add_post("/api/slides/upload", handle_slide_upload)
    app.router.add_post("/api/slides/translate", handle_slide_translate)
    app.router.add_post("/api/lookup", handle_lookup)
    app.router.add_post("/api/confusion/explain", handle_confusion_explain)
    app.router.add_get("/api/sessions", handle_list_sessions)
    app.router.add_post("/api/sessions/batch-delete", handle_batch_delete_sessions)
    app.router.add_get("/api/sessions/{session_id}", handle_get_session)
    app.router.add_patch("/api/sessions/{session_id}", handle_rename_session)
    app.router.add_delete("/api/sessions/{session_id}", handle_delete_session)
    app.router.add_post("/api/sessions/{session_id}/stop", handle_session_stop_http)
    app.router.add_put("/api/sessions/{session_id}/marks/{mark_id}", handle_upsert_session_mark)
    app.router.add_delete("/api/sessions/{session_id}/marks/{mark_id}", handle_delete_session_mark)
    app.router.add_get("/api/sessions/{session_id}/export", handle_export_session)
    app.router.add_post("/api/sessions/{session_id}/note", handle_save_subtitle_note)
    app.router.add_post("/api/sessions/{session_id}/summary", handle_session_summary)
    app.router.add_post("/api/summary/preview", handle_preview_summary)
    app.router.add_post("/api/syllabus/extract_ddl", handle_extract_syllabus_ddl)
    app.router.add_post("/api/telemetry", handle_telemetry)
    app.router.add_post("/api/survey", handle_survey)
    app.router.add_get("/api/stats/track-h", handle_track_h_stats)
    app.router.add_get("/ws/session", handle_ws_session)
    return app


def _local_lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    host = os.getenv("LECTURELENS_HOST", "0.0.0.0")
    port = int(os.getenv("PORT") or os.getenv("LECTURELENS_PORT") or "8765")
    lan_ip = _local_lan_ip()
    print("LectureLens 服务已启动:")
    print(f"  本机打开:   http://127.0.0.1:{port}")
    print(f"  局域网预览: http://{lan_ip}:{port}")
    web.run_app(create_app(), host=host, port=port, print=None)
