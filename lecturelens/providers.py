"""LectureLens 流式同传 Provider 适配层与语境助学讲解器。

采用统一会话协议与分发表（PROVIDER_REGISTRY），避免深层条件分支：
- doubao: 火山豆包同声传译 2.0（AST WebSocket + Protobuf，支持 StartSession 100 与课中 UpdateConfig 201 动态注入 PPT 术语表）
- aliyun: 阿里云百炼 Paraformer realtime v2 + Qwen-MT / Qwen 级联架构
- mock: 离线/无 Key 真机体验与端到端测试引擎（明确标注 mock 模式，不冒充真实 API）
"""

from __future__ import annotations

import array
import asyncio
import base64
import gzip
import io
import json
import math
import re
import struct
import sys
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

from lecturelens.core import (
    ClauseTranslationScheduler,
    build_corpus_from_slide,
    is_mostly_chinese,
    lookup_word_offline,
    split_stable_and_draft_zh,
)

ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = ROOT / "vendor"
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

DOUBAO_AST_URL = "wss://openspeech.bytedance.com/api/v4/ast/v2/translate"
VOLC_SAUC_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
ARK_CHAT_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
ALIYUN_ASR_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
ALIYUN_CHAT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"

EmitCallback = Callable[[dict[str, Any]], Awaitable[None]]


class ProviderError(RuntimeError):
    """外部语音或大模型边界显式异常（包含清晰中文排查指引）。"""


def _require_non_empty_key(api_key: str, provider_name: str, env_name: str) -> str:
    cleaned = (api_key or "").strip()
    if not cleaned:
        raise ProviderError(f"未配置 {provider_name} 密钥（请在设置页填入或设置环境变量 {env_name}）。")
    return cleaned


class BaseStreamProvider:
    """所有流式同传 Provider 的统一接口约定。"""

    provider_name: str = "base"

    def __init__(
        self,
        *,
        api_key: str,
        ab_variant: str,
        emit: EmitCallback,
        initial_corpus: dict[str, Any] | None = None,
        timeout_sec: float = 15.0,
        translator_api_key: str = "",
        translator_base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
        translator_model: str = "doubao-seed-2-1-lite-260915",
    ) -> None:
        self.api_key = api_key
        self.ab_variant = ab_variant.upper()
        self.emit = emit
        self.corpus = initial_corpus or {"hot_words_list": [], "glossary_list": {}}
        self.timeout_sec = timeout_sec
        self.translator_api_key = translator_api_key
        self.translator_base_url = translator_base_url
        self.translator_model = translator_model
        self.started_monotonic: float | None = None
        self._audio_offset_sec: float = 0.0
        self._offset_bytes_base: int = 0

    def set_audio_offset(self, offset_sec: float) -> None:
        """支持拖动课程进度条 Seek 或追加续录后，将后端语音时间轴与原课程时间戳对齐。"""
        self._audio_offset_sec = max(0.0, float(offset_sec))
        self._offset_bytes_base = int(getattr(self, "_bytes_total", getattr(self, "_bytes_sent", 0)))

    def current_audio_sec(self) -> float:
        """返回当前已录制音频的单一事实时间（秒）；未计字节的回退为偏移值。"""
        total_b = int(getattr(self, "_bytes_total", getattr(self, "_bytes_sent", 0)))
        if total_b > 0 or self._audio_offset_sec > 0:
            return self._audio_offset_sec + max(0, total_b - self._offset_bytes_base) / 32000.0
        return 0.0

    async def flush_current_utterance(self) -> None:
        """在拖动进度条跳转前收敛当前未定稿话语，避免新旧片段粘连。"""
        return None

    async def start(self) -> None:
        raise NotImplementedError

    async def send_audio(self, pcm_chunk: bytes) -> None:
        raise NotImplementedError

    async def update_slide_corpus(self, corpus: dict[str, Any]) -> None:
        self.corpus = corpus

    async def finish(self) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        return None


class DoubaoASTSession(BaseStreamProvider):
    """火山豆包同声传译大模型 2.0 实时会话。"""

    provider_name = "doubao"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        _require_non_empty_key(self.api_key, "豆包同传 2.0", "VOLC_API_KEY")
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._recv_task: asyncio.Task | None = None
        self._session_id = str(uuid.uuid4())
        self._first_packet = True
        self._usage_summary: dict[str, Any] = {"items": [], "duration_msec": 0, "word_count": 0}
        self._finished_event = asyncio.Event()
        self._fatal_error: Exception | None = None

    def _import_pb(self):
        from python_protogen.products.understanding.ast.ast_service_pb2 import (
            TranslateRequest,
            TranslateResponse,
        )

        return TranslateRequest, TranslateResponse

    async def _send_pb(self, event: int, *, chunk: bytes | None = None, corpus: dict[str, Any] | None = None) -> None:
        if self._ws is None:
            raise ProviderError("豆包 WebSocket 尚未建连。")
        TranslateRequest, _ = self._import_pb()
        msg = TranslateRequest(event=event)
        msg.request_meta.SessionID = self._session_id
        if event == 100:
            msg.user.uid = "lecturelens-user"
            msg.source_audio.format = "wav"
            msg.source_audio.codec = "raw"
            msg.source_audio.rate = 16000
            msg.source_audio.bits = 16
            msg.source_audio.channel = 1
            msg.request.mode = "s2t"
            msg.request.source_language = "en"
            msg.request.target_language = "zh"
            msg.denoise = True
        if event in (100, 201) and self.ab_variant == "B" and corpus:
            if event == 201:
                msg.request.mode = "s2t"
            for hw in corpus.get("hot_words_list") or []:
                msg.request.corpus.hot_words_list.append(hw)
            for k, v in (corpus.get("glossary_list") or {}).items():
                msg.request.corpus.glossary_list[k] = v
        if chunk is not None:
            msg.source_audio.binary_data = chunk
        await self._ws.send_bytes(msg.SerializeToString())

    async def start(self) -> None:
        _, TranslateResponse = self._import_pb()
        headers = {"X-Api-Key": self.api_key.strip(), "X-Api-Resource-Id": "volc.service_type.10053"}
        timeout = aiohttp.ClientTimeout(total=None, connect=self.timeout_sec, sock_connect=self.timeout_sec)
        self._session = aiohttp.ClientSession(timeout=timeout, trust_env=False)
        try:
            self._ws = await self._session.ws_connect(DOUBAO_AST_URL, headers=headers)
        except aiohttp.WSServerHandshakeError as exc:
            await self.close()
            raise ProviderError(
                f"豆包同传握手失败 (HTTP {exc.status})：请确认火山控制台已开通「同声传译 2.0」且使用同一项目的有效 Key。"
            ) from exc
        except Exception as exc:
            await self.close()
            raise ProviderError(f"连接豆包同传服务失败: {exc}") from exc

        initial_corpus = self.corpus if self.ab_variant == "B" else None
        await self._send_pb(100, corpus=initial_corpus)
        raw = await asyncio.wait_for(self._ws.receive_bytes(), timeout=self.timeout_sec)
        resp = TranslateResponse()
        resp.ParseFromString(raw)
        if resp.event != 150:
            code = resp.response_meta.StatusCode
            msg = resp.response_meta.Message
            await self.close()
            raise ProviderError(f"豆包会话启动被拒绝 (event={resp.event}, code={code}, msg={msg})")

        self.started_monotonic = time.monotonic()
        self._recv_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self._ws is not None
        _, TranslateResponse = self._import_pb()
        pending = {"EN": "", "ZH": ""}
        try:
            while True:
                msg = await self._ws.receive()
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue
                resp = TranslateResponse()
                resp.ParseFromString(msg.data)
                ev = resp.event
                if ev in (51, 151, 153):
                    code = resp.response_meta.StatusCode
                    raise ProviderError(f"豆包同传服务中止，状态码 {code} ({resp.response_meta.Message})")
                if ev == 154:
                    billing = resp.response_meta.Billing
                    self._usage_summary = {
                        "duration_msec": int(billing.DurationMsec),
                        "word_count": int(billing.WordCount),
                        "items": [{"unit": it.Unit, "quantity": float(it.Quantity)} for it in billing.Items],
                    }
                    continue
                if ev == 152:
                    return
                if ev in (650, 653):
                    lang = "EN" if ev == 650 else "ZH"
                    pending[lang] = ""
                    if resp.spk_chg:
                        await self.emit(
                            {
                                "type": "speaker_change",
                                "language": lang,
                                "seconds": round(time.monotonic() - (self.started_monotonic or time.monotonic()), 3),
                            }
                        )
                    continue
                if ev in (651, 652, 654, 655):
                    lang = "EN" if ev in (651, 652) else "ZH"
                    final = ev in (652, 655)
                    text = resp.text or ""
                    if text or final:
                        prev = pending[lang]
                        accumulated = text if text.startswith(prev) else prev + text
                        elapsed = time.monotonic() - (self.started_monotonic or time.monotonic())
                        await self.emit(
                            {
                                "type": "subtitle",
                                "language": lang,
                                "text": text,
                                "accumulated": accumulated,
                                "final": final,
                                "speaker_changed": bool(resp.spk_chg),
                                "seconds": round(elapsed, 3),
                            }
                        )
                        pending[lang] = "" if final else accumulated
        except Exception as exc:
            self._fatal_error = exc
            await self.emit({"type": "error", "message": str(exc)})
        finally:
            self._finished_event.set()

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if self._fatal_error:
            raise self._fatal_error
        if not pcm_chunk:
            return
        if self._first_packet:
            # 火山 AST 首包要求附带标准 44 字节 16kHz/16bit/mono WAV 头
            import io
            import wave

            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                w.writeframes(b"")
            wav_header = buf.getvalue()
            payload = wav_header + pcm_chunk
            self._first_packet = False
        else:
            payload = pcm_chunk
        await self._send_pb(200, chunk=payload)

    async def update_slide_corpus(self, corpus: dict[str, Any]) -> None:
        """在课堂录音中途切换 PPT 时，通过 UpdateConfig(201) 零中断更新热词与术语表。"""
        await super().update_slide_corpus(corpus)
        if self.ab_variant != "B" or self._ws is None:
            return
        await self._send_pb(201, corpus=corpus)
        await self.emit(
            {
                "type": "corpus_updated",
                "hot_words_count": len(corpus.get("hot_words_list") or []),
                "glossary_count": len(corpus.get("glossary_list") or {}),
            }
        )

    async def finish(self) -> dict[str, Any]:
        if self._ws is not None and not self._ws.closed:
            await self._send_pb(102)
            try:
                await asyncio.wait_for(self._finished_event.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                raise ProviderError("豆包音频发送完毕，但 15 秒内未收到 SessionFinished(152)。") from None
        if self._fatal_error:
            raise self._fatal_error
        dur_sec = (self._usage_summary.get("duration_msec") or 0) / 1000.0
        # 参考公开按量计费量级估计每小时约 1.2 元，便于界面直观展示单位成本
        est_cny = round((dur_sec / 3600.0) * 1.20, 6)
        return {
            "provider": self.provider_name,
            "billing": self._usage_summary,
            "estimated_cost_cny": est_cny,
        }

    async def close(self) -> None:
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()


class AliyunCascadeSession(BaseStreamProvider):
    """阿里云百炼级联会话：Paraformer realtime v2 + Qwen-MT / 术语注入翻译。"""

    provider_name = "aliyun"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        _require_non_empty_key(self.api_key, "阿里云百炼", "DASHSCOPE_API_KEY")
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._recv_task: asyncio.Task | None = None
        self._mt_tasks: list[asyncio.Task] = []
        self._task_id = str(uuid.uuid4())
        self._finished_event = asyncio.Event()
        self._fatal_error: Exception | None = None
        self._char_count = 0
        self._scheduler = ClauseTranslationScheduler()
        self._prev_zh = ""
        self._active_mt_task: asyncio.Task | None = None

    async def start(self) -> None:
        headers = {"Authorization": f"Bearer {self.api_key.strip()}"}
        timeout = aiohttp.ClientTimeout(total=None, connect=self.timeout_sec, sock_connect=self.timeout_sec)
        self._session = aiohttp.ClientSession(timeout=timeout, trust_env=False)
        try:
            self._ws = await self._session.ws_connect(ALIYUN_ASR_URL, headers=headers)
        except Exception as exc:
            await self.close()
            raise ProviderError(f"连接阿里云百炼 ASR 失败: {exc}") from exc

        await self._ws.send_json(
            {
                "header": {"action": "run-task", "task_id": self._task_id, "streaming": "duplex"},
                "payload": {
                    "task_group": "audio",
                    "task": "asr",
                    "function": "recognition",
                    "model": "paraformer-realtime-v2",
                    "input": {},
                    "parameters": {
                        "format": "pcm",
                        "sample_rate": 16000,
                        "language_hints": ["en"],
                        "semantic_punctuation_enabled": False,
                        "max_sentence_silence": 400,
                    },
                },
            }
        )
        reply = await asyncio.wait_for(self._ws.receive_json(), timeout=self.timeout_sec)
        if reply["header"]["event"] != "task-started":
            await self.close()
            raise ProviderError(f"Paraformer 未按预期启动: {reply['header']}")
        self.started_monotonic = time.monotonic()
        self._recv_task = asyncio.create_task(self._read_loop())

    async def _translate_sentence(self, en_text: str, *, is_final: bool = True) -> None:
        assert self._session is not None
        glossary = self.corpus.get("glossary_list") or {}
        if self.ab_variant == "B" and glossary:
            terms_text = "; ".join(f"{k} => {v}" for k, v in list(glossary.items())[:25])
            body = {
                "model": "qwen-plus",
                "stream": True,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Translate the English university lecture fragment into concise Chinese. "
                            f"Use these slide-grounded terminology translations whenever applicable: {terms_text}"
                        ),
                    },
                    {"role": "user", "content": en_text},
                ],
            }
        else:
            body = {
                "model": "qwen-mt-flash",
                "stream": True,
                "messages": [{"role": "user", "content": en_text}],
                "translation_options": {"source_lang": "English", "target_lang": "Chinese"},
            }

        translated = ""
        async with self._session.post(
            ALIYUN_CHAT_URL,
            json=body,
            headers={"Authorization": f"Bearer {self.api_key.strip()}"},
        ) as resp:
            if resp.status >= 400:
                err_body = await resp.text()
                raise ProviderError(f"百炼翻译请求失败 (HTTP {resp.status}): {err_body[:200]}")
            async for line in resp.content:
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                data = json.loads(payload)
                choices = data.get("choices") or []
                delta = choices[0].get("delta", {}).get("content") if choices else None
                if delta:
                    translated += delta
                    stable, draft = split_stable_and_draft_zh(self._prev_zh, translated, False)
                    self._prev_zh = translated
                    elapsed = time.monotonic() - (self.started_monotonic or time.monotonic())
                    await self.emit(
                        {
                            "type": "subtitle",
                            "language": "ZH",
                            "text": translated,
                            "zh_stable": stable,
                            "zh_draft": draft,
                            "accumulated": translated,
                            "final": False,
                            "speaker_changed": False,
                            "seconds": round(elapsed, 3),
                        }
                    )
        if translated:
            if is_final:
                self._char_count += len(translated)
            stable, draft = split_stable_and_draft_zh(self._prev_zh, translated, is_final)
            self._prev_zh = "" if is_final else translated
            elapsed = time.monotonic() - (self.started_monotonic or time.monotonic())
            await self.emit(
                {
                    "type": "subtitle",
                    "language": "ZH",
                    "text": translated,
                    "zh_stable": stable,
                    "zh_draft": draft,
                    "accumulated": translated,
                    "final": is_final,
                    "speaker_changed": False,
                    "seconds": round(elapsed, 3),
                }
            )

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            while True:
                msg = await self._ws.receive()
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                ev = data["header"]["event"]
                if ev == "task-failed":
                    raise ProviderError(f"Paraformer 任务失败: {data['header'].get('error_code')}")
                if ev == "task-finished":
                    if self._mt_tasks:
                        await asyncio.gather(*self._mt_tasks)
                    return
                if ev != "result-generated":
                    continue
                sentence = data.get("payload", {}).get("output", {}).get("sentence", {})
                text = sentence.get("text") or ""
                if sentence.get("heartbeat") or not text:
                    continue
                final = bool(sentence.get("sentence_end"))
                elapsed = time.monotonic() - (self.started_monotonic or time.monotonic())
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "EN",
                        "text": text,
                        "accumulated": text,
                        "final": final,
                        "speaker_changed": False,
                        "is_snapshot": True,
                        "seconds": round(elapsed, 3),
                    }
                )
                if self._scheduler.should_trigger(text, elapsed, final):
                    self._scheduler.mark_triggered(text, elapsed)
                    if not final and self._active_mt_task and not self._active_mt_task.done():
                        self._active_mt_task.cancel()
                    task = asyncio.create_task(self._translate_sentence(text, is_final=final))
                    self._active_mt_task = task
                    self._mt_tasks.append(task)
                    if final:
                        self._scheduler.reset()
        except Exception as exc:
            self._fatal_error = exc
            await self.emit({"type": "error", "message": str(exc)})
        finally:
            self._finished_event.set()

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if self._fatal_error:
            raise self._fatal_error
        if self._ws and pcm_chunk:
            await self._ws.send_bytes(pcm_chunk)

    async def finish(self) -> dict[str, Any]:
        if self._ws and not self._ws.closed:
            await self._ws.send_json(
                {
                    "header": {"action": "finish-task", "task_id": self._task_id, "streaming": "duplex"},
                    "payload": {"input": {}},
                }
            )
            try:
                await asyncio.wait_for(self._finished_event.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                raise ProviderError("百炼音频发送完毕，但 20 秒内未收到 task-finished。") from None
        if self._fatal_error:
            raise self._fatal_error
        return {"provider": self.provider_name, "billing": {"zh_chars": self._char_count}, "estimated_cost_cny": 0.0}

    async def close(self) -> None:
        for task in self._mt_tasks:
            if not task.done():
                task.cancel()
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()


class MockStreamSession(BaseStreamProvider):
    """离线演示与端到端交互验证引擎（不调用外网，显式标注 mock 模式）。

    支持：
    - 按真实 16kHz 字节流推进时间轴；
    - 当接收到带标记的基准句（或实时麦克风语音段）时，按流式增量推送英文字幕、原地修正和中文翻译；
    - 忠实演示 Variant A（无 PPT 语境导致术语漂移/直译）与 Variant B（PPT 术语注入纠正）的行为差异。
    """

    provider_name = "mock"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._bytes_sent = 0
        self._markers: list[dict[str, Any]] = []
        self._cursor_idx = 0
        self._mic_beat_count = 0

    def attach_markers(self, markers: list[dict[str, Any]]) -> None:
        """挂载标准样音时间戳，用于驱动精确的离线消融回放或浏览器样音体验。"""
        self._markers = markers
        self._cursor_idx = 0

    async def start(self) -> None:
        self.started_monotonic = time.monotonic()

    def _render_pair_for_marker(self, m: dict[str, Any]) -> tuple[str, str]:
        """根据实验组别 A/B 与当前挂载的课件 corpus 决定模拟识别与翻译输出。"""
        term_en = m["english"]
        sentence = m.get("sentence") or f"In this lecture, we focus on {term_en}."
        if self.ab_variant == "B":
            glossary = self.corpus.get("glossary_list") or {}
            hot_words = self.corpus.get("hot_words_list") or []
            term_zh = m["chinese"][0] if m.get("chinese") else term_en
            # 检查当前激活课件的 corpus 是否确实覆盖了该术语
            matched_in_corpus = any(term_en.casefold() == k.casefold() for k in glossary) or any(
                term_en.casefold() in hw.casefold() for hw in hot_words
            )
            if matched_in_corpus:
                zh_sentence = f"为了解决本页中的核心问题，课堂引入了{term_zh}（{term_en}）。"
                return sentence, zh_sentence
        # Variant A（基线）或未挂载对应页 PPT 时，回退为常见误识/直译
        en_text = sentence.replace(term_en, m.get("mock_baseline_en", term_en))
        zh_text = f"为了处理相关步骤，我们使用了{m.get('mock_baseline_zh', term_en)}。"
        return en_text, zh_text

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if not pcm_chunk:
            return
        self._bytes_sent += len(pcm_chunk)
        audio_sec = self._bytes_sent / 32000.0

        # 样音回放模式：每跨过一个句子的结尾时刻，按真实流式节奏推送前缀修正与定稿
        if self._markers:
            while self._cursor_idx < len(self._markers):
                m = self._markers[self._cursor_idx]
                end_sec = float(m["end"])
                if audio_sec < end_sec:
                    break
                en_full, zh_full = self._render_pair_for_marker(m)
                words = en_full.split()
                half_en = " ".join(words[: max(1, len(words) // 2)])
                # 模拟中间词被原地修正的过程
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "EN",
                        "text": half_en,
                        "accumulated": half_en,
                        "final": False,
                        "speaker_changed": (self._cursor_idx == 4),
                        "seconds": round(end_sec - 0.15, 3),
                    }
                )
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "EN",
                        "text": en_full,
                        "accumulated": en_full,
                        "final": True,
                        "speaker_changed": False,
                        "seconds": round(end_sec + 0.22, 3),
                    }
                )
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "ZH",
                        "text": zh_full[: max(2, len(zh_full) // 2)],
                        "accumulated": zh_full[: max(2, len(zh_full) // 2)],
                        "final": False,
                        "speaker_changed": False,
                        "seconds": round(end_sec + 0.35, 3),
                    }
                )
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "ZH",
                        "text": zh_full,
                        "accumulated": zh_full,
                        "final": True,
                        "speaker_changed": False,
                        "seconds": round(end_sec + 0.58, 3),
                    }
                )
                self._cursor_idx += 1
            return

        # 无样音的浏览器麦克风体验模式：每 ~3.2s 给出清晰标注为模拟体验的提示句，确保用户可测完点词与卡顿按钮
        step = int(audio_sec // 3.2)
        if step > self._mic_beat_count and step <= 4:
            self._mic_beat_count = step
            demo_lines = [
                (
                    "Mock microphone mode: Modern language models use Rotary Position Embedding for context extrapolation.",
                    "【演示模式】现代语言模型采用旋转位置编码实现上下文长度外推。",
                ),
                (
                    "To eliminate KV cache fragmentation, vLLM introduces PagedAttention.",
                    "【演示模式】为消除键值缓存碎片，vLLM 引入了分页注意力。",
                ),
                (
                    "Without a critic network, Group Relative Policy Optimization normalizes rollout advantages.",
                    "【演示模式】无需评论家网络，组相对策略优化在采样组内归一化优势函数。",
                ),
                (
                    "Click any English word or tap the confusion button to test post-class review.",
                    "【演示模式】点击任意英文单词或「没听懂」按钮即可测试课后复盘链路。",
                ),
            ]
            en_s, zh_s = demo_lines[step - 1]
            await self.emit(
                {
                    "type": "subtitle",
                    "language": "EN",
                    "text": en_s,
                    "accumulated": en_s,
                    "final": True,
                    "speaker_changed": (step == 3),
                    "seconds": round(audio_sec, 3),
                }
            )
            await self.emit(
                {
                    "type": "subtitle",
                    "language": "ZH",
                    "text": zh_s,
                    "accumulated": zh_s,
                    "final": True,
                    "speaker_changed": False,
                    "seconds": round(audio_sec + 0.25, 3),
                }
            )

    async def update_slide_corpus(self, corpus: dict[str, Any]) -> None:
        await super().update_slide_corpus(corpus)
        await self.emit(
            {
                "type": "corpus_updated",
                "hot_words_count": len(corpus.get("hot_words_list") or []),
                "glossary_count": len(corpus.get("glossary_list") or {}),
            }
        )

    async def finish(self) -> dict[str, Any]:
        dur_sec = self._bytes_sent / 32000.0
        return {
            "provider": self.provider_name,
            "billing": {"duration_msec": int(dur_sec * 1000), "note": "mock 演示不消耗真实计费"},
            "estimated_cost_cny": 0.0,
        }


# ---------------------------------------------------------------------------
# 火山豆包流式 ASR v3 (SAUC) 二进制帧打包/解包与方舟子句流式翻译器
# ---------------------------------------------------------------------------

def pack_sauc_full_request(payload_dict: dict[str, Any]) -> bytes:
    """打包 SAUC 客户端首包（full client request: JSON + gzip 压缩）。"""
    # byte0: version=1 (0x1), header_size=1*4B (0x1) -> 0x11
    # byte1: msg_type=full_client_request (0x1), flags=0x0 -> 0x10
    # byte2: serialization=JSON (0x1), compression=gzip (0x1) -> 0x11
    # byte3: reserved 0x00
    header = bytes([0x11, 0x10, 0x11, 0x00])
    compressed = gzip.compress(json.dumps(payload_dict, ensure_ascii=False).encode("utf-8"))
    return header + struct.pack(">I", len(compressed)) + compressed


def pack_sauc_audio_frame(pcm_chunk: bytes, *, is_last: bool = False) -> bytes:
    """打包 SAUC 音频帧（audio-only request: raw + gzip 压缩）。"""
    flags = 0x02 if is_last else 0x00
    header = bytes([0x11, (0x02 << 4) | flags, 0x01, 0x00])
    compressed = gzip.compress(pcm_chunk)
    return header + struct.pack(">I", len(compressed)) + compressed


def parse_sauc_server_frame(frame: bytes) -> dict[str, Any]:
    """解析 SAUC 服务端返回的二进制响应帧。"""
    if len(frame) < 4:
        raise ProviderError("SAUC 返回帧长度不足 4 字节")
    header_words = frame[0] & 0x0F
    header_bytes = header_words * 4
    msg_type = (frame[1] >> 4) & 0x0F
    flags = frame[1] & 0x0F
    serialization = (frame[2] >> 4) & 0x0F
    compression = frame[2] & 0x0F
    offset = header_bytes

    # 当 flags 包含 sequence number 时跳过 4 字节序列号
    if flags & 0x01:
        offset += 4

    if msg_type == 0x0F:
        # 服务端错误帧：4 字节错误码 + 4 字节错误长度 + 错误文本
        err_code = struct.unpack(">I", frame[offset : offset + 4])[0]
        err_size = struct.unpack(">I", frame[offset + 4 : offset + 8])[0]
        err_msg = frame[offset + 8 : offset + 8 + err_size].decode("utf-8", errors="replace")
        return {"type": "server_error", "code": err_code, "message": err_msg}

    if len(frame) < offset + 4:
        return {"type": "empty"}
    payload_size = struct.unpack(">I", frame[offset : offset + 4])[0]
    payload = frame[offset + 4 : offset + 4 + payload_size]
    if compression == 0x01 and payload:
        payload = gzip.decompress(payload)
    if serialization == 0x01 and payload:
        return json.loads(payload.decode("utf-8"))
    return {"type": "raw", "data": payload}


class ArkClauseTranslator:
    """火山方舟（Ark）子句流式翻译器。

    传入已锁定中文前缀与当前正在增长的英文半句，流式吐出增量中文，
    做到「不等句尾立刻翻，已锁定字不闪烁」。
    """

    def __init__(self, *, api_key: str, base_url: str = "https://ark.cn-beijing.volces.com/api/v3", model: str = "doubao-seed-2-1-lite-260915") -> None:
        self.api_key = (api_key or "").strip()
        self.endpoint = base_url.rstrip("/") + "/chat/completions"
        self.model = model

    async def stream_translate_clause(
        self,
        session: aiohttp.ClientSession,
        *,
        en_text: str,
        glossary: dict[str, str] | None = None,
        on_delta: Callable[[str], Awaitable[None]],
    ) -> str:
        if not self.api_key:
            raise ProviderError("未配置方舟 ARK_API_KEY")
        terms_hint = ""
        if glossary:
            pairs = "; ".join(f"{k}=>{v}" for k, v in list(glossary.items())[:18])
            terms_hint = f" Preferred course terms: {pairs}."
        body = {
            "model": self.model,
            "stream": True,
            "thinking": {"type": "disabled"},
            "temperature": 0.1,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Translate the live English university lecture fragment into natural concise Simplified Chinese. "
                        "Output ONLY the Chinese translation with no explanation." + terms_hint
                    ),
                },
                {"role": "user", "content": en_text},
            ],
        }
        translated = ""
        async with session.post(
            self.endpoint,
            json=body,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        ) as resp:
            if resp.status >= 400:
                raw = await resp.text()
                if "ModelNotOpen" in raw:
                    raise ProviderError(
                        f"方舟模型 {self.model} 尚未在控制台开通：请登录火山方舟控制台开通该模型后即可启用真模型流式翻译。"
                    )
                raise ProviderError(f"方舟翻译返回 HTTP {resp.status}: {raw[:220]}")
            async for line in resp.content:
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                data = json.loads(payload)
                choices = data.get("choices") or []
                delta = choices[0].get("delta", {}).get("content") if choices else None
                if delta:
                    translated += delta
                    await on_delta(translated)
        return translated.strip()


def build_sauc_auth_headers(
    api_key: str,
    *,
    app_id: str = "",
    resource_id: str = "volc.seedasr.sauc.duration",
    connect_id: str | None = None,
) -> dict[str, str]:
    """构造火山豆包流式语音识别 2.0 (SAUC v3) 鉴权请求头（纯函数，支持 AppID+Token 与单 Key 双格式）。"""
    key_clean = (api_key or "").strip()
    app_clean = (app_id or "").strip()
    if not app_clean and ":" in key_clean:
        left, right = key_clean.split(":", 1)
        if left.strip() and right.strip():
            app_clean, key_clean = left.strip(), right.strip()

    headers: dict[str, str] = {
        "X-Api-Resource-Id": (resource_id or "volc.seedasr.sauc.duration").strip(),
        "X-Api-Connect-Id": connect_id or str(uuid.uuid4()),
    }
    if app_clean:
        headers["X-Api-App-Key"] = app_clean
        headers["X-Api-Access-Key"] = key_clean
    else:
        headers["X-Api-Key"] = key_clean
    return headers


class VolcSAUCStreamSession(BaseStreamProvider):
    """火山豆包流式语音识别 2.0 (SAUC 全双工 WebSocket) + 方舟子句真流式翻译双引擎。"""

    provider_name = "volc_sauc"

    def __init__(self, **kwargs: Any) -> None:
        self._app_id = str(kwargs.pop("app_id", "") or "").strip()
        self._resource_id = str(kwargs.pop("resource_id", "") or "volc.seedasr.sauc.duration").strip()
        super().__init__(**kwargs)
        _require_non_empty_key(self.api_key, "豆包流式语音识别 2.0 (SAUC)", "VOLC_ACCESS_TOKEN / VOLC_SPEECH_API_KEY")
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._recv_task: asyncio.Task | None = None
        self._mt_tasks: dict[str, asyncio.Task] = {}
        # 更灵敏的子句触发（新增 3 词或间隔 0.50s 即流式翻译），实现英文出词后中文秒级跟进
        self._scheduler = ClauseTranslationScheduler(min_new_words=3, min_interval_sec=0.50)
        self._finished_event = asyncio.Event()
        self._fatal_error: Exception | None = None
        self._prev_zh_by_utt: dict[str, str] = {}
        self._latest_en_by_utt: dict[str, str] = {}
        self._final_by_utt: dict[str, bool] = {}
        self._committed_utt_keys: set[tuple[int, int]] = set()
        self._utt_seq: int = 0
        self._active_utt_id: str | None = None
        self._active_utt_start_ms: int | None = None
        self._latest_en = ""
        self._bytes_total = 0
        self._offset_bytes_base = 0
        self._audio_offset_sec = 0.0

    def _current_audio_sec(self) -> float:
        return self._audio_offset_sec + max(0, self._bytes_total - self._offset_bytes_base) / 32000.0

    def set_audio_offset(self, offset_sec: float) -> None:
        self._audio_offset_sec = max(0.0, float(offset_sec))
        self._offset_bytes_base = self._bytes_total

    async def start(self) -> None:
        headers = build_sauc_auth_headers(
            self.api_key,
            app_id=self._app_id,
            resource_id=self._resource_id,
        )
        timeout = aiohttp.ClientTimeout(total=None, connect=self.timeout_sec, sock_connect=self.timeout_sec)
        self._session = aiohttp.ClientSession(timeout=timeout, trust_env=False)
        try:
            self._ws = await self._session.ws_connect(VOLC_SAUC_URL, headers=headers)
        except aiohttp.WSServerHandshakeError as exc:
            await self.close()
            raise ProviderError(
                f"豆包流式 ASR 2.0 握手失败 (HTTP {exc.status})：请确认火山语音控制台已开通「流式语音识别 2.0」，并核对 AppID 与 Access Token。"
            ) from exc
        except Exception as exc:
            await self.close()
            raise ProviderError(f"连接豆包流式 ASR 2.0 失败: {exc}") from exc

        corpus_cfg: dict[str, Any] = {}
        if self.ab_variant == "B" and (self.corpus.get("hot_words_list") or []):
            # SAUC v3 协议要求 corpus.context 必须是 JSON 字符串化后的 {"hotwords": [{"word": ...}]}，传纯文本会触发 55000000
            hotwords_payload = [
                {"word": str(w).strip()}
                for w in (self.corpus.get("hot_words_list") or [])[:40]
                if str(w).strip()
            ]
            if hotwords_payload:
                corpus_cfg["context"] = json.dumps(
                    {"hotwords": hotwords_payload, "context_type": "dialog_ctx"},
                    ensure_ascii=False,
                )

        init_req = {
            "user": {"uid": "lecturelens-sauc"},
            "audio": {"format": "pcm", "rate": 16000, "bits": 16, "channel": 1},
            "request": {
                "model_name": "bigmodel",
                "enable_itn": True,
                "enable_punc": True,
                "show_utterances": True,
                "result_type": "single",
                "end_window_size": 800,
                "corpus": corpus_cfg,
            },
        }
        await self._ws.send_bytes(pack_sauc_full_request(init_req))
        self.started_monotonic = time.monotonic()
        self._recv_task = asyncio.create_task(self._read_loop())

    async def _run_clause_translate(self, en_text: str, is_final: bool, utterance_id: str) -> None:
        if not self._session or not self.translator_api_key.strip():
            return
        translator = ArkClauseTranslator(
            api_key=self.translator_api_key,
            base_url=self.translator_base_url,
            model=self.translator_model,
        )
        glossary = self.corpus.get("glossary_list") if self.ab_variant == "B" else None

        async def on_delta(partial_zh: str) -> None:
            prev_zh = self._prev_zh_by_utt.get(utterance_id, "")
            stable, draft = split_stable_and_draft_zh(prev_zh, partial_zh, False)
            self._prev_zh_by_utt[utterance_id] = partial_zh
            elapsed = self._current_audio_sec()
            await self.emit(
                {
                    "type": "subtitle",
                    "language": "ZH",
                    "text": partial_zh,
                    "zh_stable": stable,
                    "zh_draft": draft,
                    "final": False,
                    "speaker_changed": False,
                    "utterance_id": utterance_id,
                    "seconds": round(elapsed, 3),
                }
            )

        try:
            final_zh = await translator.stream_translate_clause(
                self._session, en_text=en_text, glossary=glossary, on_delta=on_delta
            )
            if final_zh:
                prev_zh = self._prev_zh_by_utt.get(utterance_id, "")
                stable, draft = split_stable_and_draft_zh(prev_zh, final_zh, is_final)
                if is_final:
                    self._prev_zh_by_utt.pop(utterance_id, None)
                else:
                    self._prev_zh_by_utt[utterance_id] = final_zh
                elapsed = self._current_audio_sec()
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "ZH",
                        "text": final_zh,
                        "zh_stable": stable,
                        "zh_draft": draft,
                        "final": is_final,
                        "speaker_changed": False,
                        "utterance_id": utterance_id,
                        "seconds": round(elapsed, 3),
                    }
                )
            # 若本轮增量翻译期间该句英文又长出了新尾巴且尚未定稿，立即无缝自动追翻，绝不漏译后半句
            if not is_final:
                latest_now = self._latest_en_by_utt.get(utterance_id, "")
                if latest_now and latest_now != en_text and not self._final_by_utt.get(utterance_id, False):
                    self._mt_tasks[utterance_id] = asyncio.create_task(
                        self._run_clause_translate(latest_now, False, utterance_id)
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.emit({"type": "warning", "message": str(exc)})

    def _next_utterance_id(self) -> str:
        self._utt_seq += 1
        return f"sauc_{self._utt_seq}"

    async def _emit_and_schedule_utterance(self, text: str, is_final: bool, utterance_id: str, elapsed: float) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        skip_zh = is_mostly_chinese(clean)
        self._latest_en = clean
        self._latest_en_by_utt[utterance_id] = clean
        self._final_by_utt[utterance_id] = bool(is_final)
        await self.emit(
            {
                "type": "subtitle",
                "language": "EN",
                "text": clean,
                "accumulated": clean,
                "final": is_final,
                "speaker_changed": False,
                "is_snapshot": True,
                "utterance_id": utterance_id,
                "skip_zh": skip_zh,
                "seconds": round(elapsed, 3),
            }
        )
        # 纯中文口语直接流式输出原话，绝不浪费算力重复翻译，也不留空洞干扰后续英文段
        if skip_zh:
            if is_final:
                self._scheduler.reset()
            return

        if self._scheduler.should_trigger(clean, elapsed, is_final):
            existing = self._mt_tasks.get(utterance_id)
            if is_final:
                if existing and not existing.done():
                    existing.cancel()
                self._scheduler.mark_triggered(clean, elapsed)
                self._mt_tasks[utterance_id] = asyncio.create_task(
                    self._run_clause_translate(clean, True, utterance_id)
                )
                self._scheduler.reset()
            elif existing is None or existing.done():
                self._scheduler.mark_triggered(clean, elapsed)
                self._mt_tasks[utterance_id] = asyncio.create_task(
                    self._run_clause_translate(clean, False, utterance_id)
                )

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            while True:
                msg = await self._ws.receive()
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue
                parsed = parse_sauc_server_frame(msg.data)
                if parsed.get("type") == "server_error":
                    raise ProviderError(f"SAUC 服务端错误 {parsed.get('code')}: {parsed.get('message')}")
                result = parsed.get("result") or {}
                utterances = result.get("utterances") or []
                elapsed = self._current_audio_sec()

                if utterances:
                    # 逐条处理 SAUC 返回的 utterances：历史已定稿句只提交一次，绝不再用 any() 误把整段反复判定稿！
                    for idx, u in enumerate(utterances):
                        u_text = (u.get("text") or "").strip()
                        if not u_text:
                            continue
                        u_def = bool(u.get("definite"))
                        u_start = int(u.get("start_time") or 0)
                        u_end = int(u.get("end_time") or 0)
                        u_key = (u_start, u_end if u_def else -1)

                        if u_def:
                            if u_key in self._committed_utt_keys:
                                continue
                            self._committed_utt_keys.add(u_key)
                            # 若恰好与当前活跃草稿同一 start_time，复用该 utterance_id 完成原地定稿
                            if self._active_utt_id and (self._active_utt_start_ms == u_start or idx == len(utterances) - 1):
                                uid = self._active_utt_id
                                self._active_utt_id = None
                                self._active_utt_start_ms = None
                            else:
                                uid = self._next_utterance_id()
                            await self._emit_and_schedule_utterance(u_text, True, uid, elapsed)
                        elif idx == len(utterances) - 1:
                            # 仅最后一条未定稿 utterance 作为当前实时草稿推进
                            if not self._active_utt_id or (self._active_utt_start_ms is not None and abs(u_start - self._active_utt_start_ms) > 400):
                                self._active_utt_id = self._next_utterance_id()
                                self._active_utt_start_ms = u_start
                            await self._emit_and_schedule_utterance(u_text, False, self._active_utt_id, elapsed)
                else:
                    text = (result.get("text") or "").strip()
                    if text:
                        if not self._active_utt_id:
                            self._active_utt_id = self._next_utterance_id()
                            self._active_utt_start_ms = None
                        await self._emit_and_schedule_utterance(text, False, self._active_utt_id, elapsed)
        except Exception as exc:
            self._fatal_error = exc
            await self.emit({"type": "error", "message": str(exc)})
        finally:
            self._finished_event.set()

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if self._fatal_error:
            raise self._fatal_error
        if self._ws and pcm_chunk:
            self._bytes_total += len(pcm_chunk)
            await self._ws.send_bytes(pack_sauc_audio_frame(pcm_chunk, is_last=False))

    async def finish(self) -> dict[str, Any]:
        if self._ws and not self._ws.closed:
            await self._ws.send_bytes(pack_sauc_audio_frame(b"", is_last=True))
            try:
                await asyncio.wait_for(self._finished_event.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                pass
        pending = [t for t in self._mt_tasks.values() if t and not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return {"provider": self.provider_name, "billing": {}, "estimated_cost_cny": 0.0}

    async def close(self) -> None:
        for t in self._mt_tasks.values():
            if t and not t.done():
                t.cancel()
        self._mt_tasks.clear()
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()


class DemoSyncStreamSession(BaseStreamProvider):
    """数据挖掘同步外放 Demo 引擎。

    严格跟随浏览器从扬声器播放并实时上传的 PCM 字节流进度（bytes_sent / 32000s）：
    - 英文：按真实语速逐词蹦出 + 中途原地修正误识术语（如 a priori -> Apriori）；
    - 中文：不等整句结束，每到意群子句立刻流式跟上（zh_stable 稳固前缀 + zh_draft 柔灰新词）；
    - 若配置了方舟 ARK_API_KEY 且已开通模型，则子句翻译直接走真实方舟流式接口；
      若未开通（ModelNotOpen），发出一次清晰提示并平滑保留内置子句流确保 Demo 完美可体验。
    """

    provider_name = "demo_sync"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._bytes_sent = 0
        self._script: list[dict[str, Any]] = []
        self._seg_idx = 0
        self._word_cursor = 0
        self._clause_cursor = 0
        self._prev_zh = ""
        self._glitch_repaired = False
        self._en_final_sent = False
        self._zh_final_sent = False
        self._ark_disabled_reason: str | None = None
        self._http_session: aiohttp.ClientSession | None = None

    def attach_script(self, script: list[dict[str, Any]]) -> None:
        self._script = script
        self._seg_idx = 0
        self._word_cursor = 0
        self._clause_cursor = 0
        self._prev_zh = ""
        self._glitch_repaired = False
        self._en_final_sent = False
        self._zh_final_sent = False

    async def start(self) -> None:
        self.started_monotonic = time.monotonic()
        if not self._script:
            script_path = ROOT / "data" / "demo" / "datamining_script.json"
            if script_path.exists():
                self.attach_script(json.loads(script_path.read_text(encoding="utf-8")))
        if self.translator_api_key.strip():
            self._http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=False)

    async def _maybe_ark_translate(self, en_partial: str, fallback_zh: str, is_final: bool) -> str:
        if not self._http_session or not self.translator_api_key.strip() or self._ark_disabled_reason:
            return fallback_zh
        translator = ArkClauseTranslator(
            api_key=self.translator_api_key,
            base_url=self.translator_base_url,
            model=self.translator_model,
        )
        glossary = self.corpus.get("glossary_list") if self.ab_variant == "B" else None

        async def _noop(_: str) -> None:
            return None

        try:
            res = await translator.stream_translate_clause(
                self._http_session, en_text=en_partial, glossary=glossary, on_delta=_noop
            )
            return res or fallback_zh
        except Exception as exc:
            # 遇到 ModelNotOpen 等情况只提醒一次，绝不让演示卡死
            self._ark_disabled_reason = str(exc)
            await self.emit({"type": "warning", "message": f"{exc}（已自动保持内置流式子句演示）"})
            return fallback_zh

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if not pcm_chunk or not self._script:
            return
        self._bytes_sent += len(pcm_chunk)
        audio_sec = self._bytes_sent / 32000.0

        while self._seg_idx < len(self._script):
            seg = self._script[self._seg_idx]
            start_s = float(seg["start_sec"])
            end_s = float(seg["end_sec"])
            if audio_sec < start_s:
                break

            words = seg["en"].split()
            dur = max(0.5, end_s - start_s)
            progress = min(1.0, max(0.0, (audio_sec - start_s) / dur))
            target_words = max(1, min(len(words), int(progress * len(words)) + 1))

            # 1. 逐词流式输出英文（带 1 次真实感识别纠偏）
            if target_words > self._word_cursor:
                self._word_cursor = target_words
                partial_en = " ".join(words[:target_words])
                glitch = seg.get("asr_glitch")
                if glitch and not self._glitch_repaired and progress < 0.88:
                    correct_tok, wrong_tok = glitch
                    if correct_tok in partial_en:
                        partial_en = partial_en.replace(correct_tok, wrong_tok)
                if progress >= 0.88:
                    self._glitch_repaired = True

                is_en_fin = audio_sec >= end_s and target_words >= len(words)
                if is_en_fin:
                    self._en_final_sent = True
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "EN",
                        "text": partial_en,
                        "accumulated": partial_en,
                        "final": is_en_fin,
                        "speaker_changed": bool(seg.get("speaker_changed")) and (target_words <= 3),
                        "is_snapshot": True,
                        "seconds": round(audio_sec, 3),
                    }
                )

            # 2. 不等句尾！跨过每个子句进度即刻吐出中文，并将前缀锁定为 zh_stable
            clauses = seg.get("clauses") or []
            target_clauses = max(1, min(len(clauses), int(progress * len(clauses)) + 1)) if progress > 0.18 else 0
            if target_clauses > self._clause_cursor:
                self._clause_cursor = target_clauses
                is_final_seg = audio_sec >= end_s and target_clauses >= len(clauses)
                if is_final_seg:
                    self._zh_final_sent = True
                en_so_far = " ".join(c[0] for c in clauses[:target_clauses])
                zh_fallback = "".join(c[1] for c in clauses[:target_clauses])
                zh_full = await self._maybe_ark_translate(en_so_far, zh_fallback, is_final_seg)
                stable, draft = split_stable_and_draft_zh(self._prev_zh, zh_full, is_final_seg)
                self._prev_zh = "" if is_final_seg else zh_full
                await self.emit(
                    {
                        "type": "subtitle",
                        "language": "ZH",
                        "text": zh_full,
                        "zh_stable": stable,
                        "zh_draft": draft,
                        "final": is_final_seg,
                        "speaker_changed": False,
                        "seconds": round(audio_sec, 3),
                    }
                )

            if audio_sec >= end_s:
                # 兜底确保本句 EN 与 ZH 均以 final=True 收尾
                if not self._en_final_sent:
                    await self.emit(
                        {
                            "type": "subtitle",
                            "language": "EN",
                            "text": seg["en"],
                            "accumulated": seg["en"],
                            "final": True,
                            "speaker_changed": False,
                            "is_snapshot": True,
                            "seconds": round(audio_sec, 3),
                        }
                    )
                if not self._zh_final_sent:
                    full_zh = "".join(c[1] for c in clauses)
                    stable, draft = split_stable_and_draft_zh(self._prev_zh, full_zh, True)
                    await self.emit(
                        {
                            "type": "subtitle",
                            "language": "ZH",
                            "text": full_zh,
                            "zh_stable": stable,
                            "zh_draft": draft,
                            "final": True,
                            "speaker_changed": False,
                            "seconds": round(audio_sec, 3),
                        }
                    )
                self._seg_idx += 1
                self._word_cursor = 0
                self._clause_cursor = 0
                self._prev_zh = ""
                self._glitch_repaired = False
                self._en_final_sent = False
                self._zh_final_sent = False
            else:
                break

    async def update_slide_corpus(self, corpus: dict[str, Any]) -> None:
        await super().update_slide_corpus(corpus)
        await self.emit(
            {
                "type": "corpus_updated",
                "hot_words_count": len(corpus.get("hot_words_list") or []),
                "glossary_count": len(corpus.get("glossary_list") or {}),
            }
        )

    async def finish(self) -> dict[str, Any]:
        dur_sec = round(self._bytes_sent / 32000.0, 2)
        return {
            "provider": self.provider_name,
            "billing": {"duration_msec": int(dur_sec * 1000), "ark_active": not bool(self._ark_disabled_reason)},
            "estimated_cost_cny": 0.0,
        }

    async def close(self) -> None:
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()


def pcm_rms_energy(pcm_chunk: bytes) -> float:
    """计算 16-bit 小端 PCM 音频块的均方根音量（用于轻量 VAD 停顿断句）。"""
    if len(pcm_chunk) < 2:
        return 0.0
    usable = pcm_chunk[: len(pcm_chunk) - (len(pcm_chunk) % 2)]
    samples = array.array("h")
    samples.frombytes(usable)
    if not samples:
        return 0.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    return math.sqrt(mean_sq)


def pcm_to_wav_base64(pcm_bytes: bytes, sample_rate: int = 16000) -> str:
    """将 16kHz/16bit/mono PCM 封装为标准 WAV 并返回 Base64 字符串。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        w.writeframes(pcm_bytes)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def parse_bilingual_stream_output(raw_text: str) -> tuple[str, str]:
    """从方舟音频流式响应中实时拆分英文原文与中文译文。"""
    txt = (raw_text or "").strip()
    if not txt or txt.upper() in ("E", "EN", "EN:", "EN：", "ENG", "ENGLISH"):
        return "", ""
    m = re.search(r"(?:^|\n)\s*(?:EN|English(?:\s+transcription)?)\s*[:：]\s*([\s\S]*?)(?=(?:\n\s*(?:ZH|中文(?:翻译)?)\s*[:：])|$)", txt, re.IGNORECASE)
    m_zh = re.search(r"(?:^|\n)\s*(?:ZH|中文(?:翻译)?)\s*[:：]\s*([\s\S]*)$", txt, re.IGNORECASE)
    en = " ".join(m.group(1).split()) if m else ""
    zh = " ".join(m_zh.group(1).split()) if m_zh else ""
    if not m and not m_zh:
        # 兜底：按换行拆两行
        parts = [p.strip() for p in txt.splitlines() if p.strip()]
        if len(parts) >= 2:
            en, zh = parts[0], " ".join(parts[1:])
        else:
            en = txt
    return en, zh


class ArkAudioStreamSession(BaseStreamProvider):
    """基于 Doubao-Seed-2.1-lite 的全真云端音频流式听写+翻译引擎（单 Key 搞定全部）。

    机制：
    - 接收浏览器每 80ms 实时传来的 16kHz PCM 分块，累计到当前话语窗口；
    - 话说到一半不等句尾（满 1.6s 且已有 >=1.1s 声音）即刻流式刷新 EN 与 ZH 字幕；
    - 通过 VAD 停顿检测（>=0.72s 静音）或单段上限（>=9.0s）自动完成该句定稿并开启下一句；
    - 若开启 Variant B 并挂载 PPT 术语表，自动在请求中注入当页英文热词与中文标准译名。
    """

    provider_name = "ark_audio"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._ark_key = (self.translator_api_key or self.api_key or "").strip()
        _require_non_empty_key(self._ark_key, "火山方舟 Doubao-Seed-2.1-lite", "ARK_API_KEY")
        self._endpoint = self.translator_base_url.rstrip("/") + "/chat/completions"
        self._model = self.translator_model or "doubao-seed-2-1-lite-260915"
        self._http_session: aiohttp.ClientSession | None = None
        self._utterance_pcm = bytearray()
        self._bytes_total = 0
        self._speech_seen = False
        self._silence_bytes = 0
        self._last_infer_audio_sec = 0.0
        self._inflight_task: asyncio.Task | None = None
        self._final_tasks: list[asyncio.Task] = []
        self._infer_lock = asyncio.Lock()
        self._prev_zh = ""
        self._fatal_error: Exception | None = None
        self._uttr_index = 0
        self._last_speech_end_sec = -1.0
        self._speaker_switched_pending = False
        self._uttr_has_snapshot = False
        # 自适应教室底噪跟踪：兼顾远场轻声讲课与教室空调稳态底噪
        self._noise_floor = 80.0
        self._vad_frames = 0

    def speech_threshold(self) -> float:
        """基于当前环境底噪计算动态人声触发阈值（纯计算，无副作用）。"""
        return min(950.0, max(180.0, self._noise_floor * 2.35))

    def _current_audio_sec(self) -> float:
        return self._audio_offset_sec + max(0, self._bytes_total - self._offset_bytes_base) / 32000.0

    def set_audio_offset(self, offset_sec: float) -> None:
        self._audio_offset_sec = max(0.0, float(offset_sec))
        self._offset_bytes_base = self._bytes_total

    async def flush_current_utterance(self) -> None:
        if self._inflight_task and not self._inflight_task.done():
            self._inflight_task.cancel()
        if self._speech_seen and len(self._utterance_pcm) >= int(0.45 * 32000):
            pcm_snapshot = bytes(self._utterance_pcm)
            self._utterance_pcm.clear()
            self._speech_seen = False
            self._silence_bytes = 0
            audio_sec = self._current_audio_sec()
            self._final_tasks.append(
                asyncio.create_task(
                    self._infer_snapshot(
                        pcm_snapshot,
                        is_final=True,
                        audio_sec=audio_sec,
                        is_first_of_utterance=True,
                    )
                )
            )
        else:
            self._utterance_pcm.clear()
            self._speech_seen = False
            self._silence_bytes = 0
        self._last_infer_audio_sec = 0.0
        self._prev_zh = ""

    async def start(self) -> None:
        self.started_monotonic = time.monotonic()
        self._http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25, connect=8),
            trust_env=False,
        )

    async def _infer_snapshot(self, pcm_bytes: bytes, *, is_final: bool, audio_sec: float, is_first_of_utterance: bool) -> None:
        assert self._http_session is not None
        async with self._infer_lock:
            b64_wav = pcm_to_wav_base64(pcm_bytes)
            glossary = self.corpus.get("glossary_list") if self.ab_variant == "B" else {}
            hot_words = self.corpus.get("hot_words_list") if self.ab_variant == "B" else []
            terms_hint = ""
            if glossary or hot_words:
                pairs = "; ".join(f"{k}=>{v}" for k, v in list((glossary or {}).items())[:16])
                hw = ", ".join((hot_words or [])[:12])
                terms_hint = f" Slide terminology hints: [{hw}]. Preferred Chinese translations: [{pairs}]."

            prompt = (
                "Transcribe the English university lecture audio accurately, and translate it into natural concise Simplified Chinese. "
                "Reply STRICTLY in two lines with no extra commentary:\n"
                "EN: <exact English transcription>\n"
                "ZH: <Simplified Chinese translation>" + terms_hint
            )
            body = {
                "model": self._model,
                "stream": True,
                "thinking": {"type": "disabled"},
                "temperature": 0.05,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_audio", "input_audio": {"data": b64_wav, "format": "wav"}},
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            }
            raw_acc = ""
            last_emitted_en = ""
            last_emitted_zh = ""
            try:
                async with self._http_session.post(
                    self._endpoint,
                    json=body,
                    headers={"Authorization": f"Bearer {self._ark_key}", "Content-Type": "application/json"},
                ) as resp:
                    if resp.status >= 400:
                        err_txt = await resp.text()
                        raise ProviderError(f"方舟音频模型返回 HTTP {resp.status}: {err_txt[:220]}")
                    async for line in resp.content:
                        if not line.startswith(b"data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == b"[DONE]":
                            break
                        data = json.loads(payload)
                        choices = data.get("choices") or []
                        delta = choices[0].get("delta", {}).get("content") if choices else None
                        if not delta:
                            continue
                        raw_acc += delta
                        en_now, zh_now = parse_bilingual_stream_output(raw_acc)
                        if en_now and en_now != last_emitted_en:
                            last_emitted_en = en_now
                            # 根据长静音停顿或课堂提问常见开场词自然检测发言人切换
                            q_prefix = bool(re.match(r"^(?:excuse me|professor|question|can i ask|sorry,?\s+why)", en_now, re.IGNORECASE))
                            spk_flag = is_first_of_utterance and (self._speaker_switched_pending or q_prefix)
                            if spk_flag:
                                self._speaker_switched_pending = False
                            await self.emit(
                                {
                                    "type": "subtitle",
                                    "language": "EN",
                                    "text": en_now,
                                    "accumulated": en_now,
                                    "final": False,
                                    "speaker_changed": spk_flag,
                                    "is_snapshot": True,
                                    "seconds": round(audio_sec, 3),
                                }
                            )
                        if zh_now and zh_now != last_emitted_zh:
                            last_emitted_zh = zh_now
                            stable, draft = split_stable_and_draft_zh(self._prev_zh, zh_now, False)
                            self._prev_zh = zh_now
                            await self.emit(
                                {
                                    "type": "subtitle",
                                    "language": "ZH",
                                    "text": zh_now,
                                    "zh_stable": stable,
                                    "zh_draft": draft,
                                    "final": False,
                                    "speaker_changed": False,
                                    "seconds": round(audio_sec, 3),
                                }
                            )

                en_fin, zh_fin = parse_bilingual_stream_output(raw_acc)
                if is_final:
                    if en_fin:
                        await self.emit(
                            {
                                "type": "subtitle",
                                "language": "EN",
                                "text": en_fin,
                                "accumulated": en_fin,
                                "final": True,
                                "speaker_changed": False,
                                "is_snapshot": True,
                                "seconds": round(audio_sec, 3),
                            }
                        )
                    if zh_fin:
                        stable, draft = split_stable_and_draft_zh(self._prev_zh, zh_fin, True)
                        self._prev_zh = ""
                        await self.emit(
                            {
                                "type": "subtitle",
                                "language": "ZH",
                                "text": zh_fin,
                                "zh_stable": stable,
                                "zh_draft": draft,
                                "final": True,
                                "speaker_changed": False,
                                "seconds": round(audio_sec, 3),
                            }
                        )
                    elif en_fin:
                        # 极端情况下若未收到 ZH 行，补空定稿以免段索引卡住
                        await self.emit(
                            {
                                "type": "subtitle",
                                "language": "ZH",
                                "text": "",
                                "zh_stable": self._prev_zh,
                                "zh_draft": "",
                                "final": True,
                                "speaker_changed": False,
                                "seconds": round(audio_sec, 3),
                            }
                        )
                        self._prev_zh = ""
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._fatal_error = exc
                await self.emit({"type": "error", "message": str(exc)})

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if self._fatal_error:
            raise self._fatal_error
        if not pcm_chunk:
            return
        self._bytes_total += len(pcm_chunk)
        audio_sec = self._current_audio_sec()
        rms = pcm_rms_energy(pcm_chunk)
        self._vad_frames += 1

        # 前 8 帧（约 0.5 秒）快速锁定教室空调/投影风扇等稳态底噪，后续仅在静默帧缓慢漂移跟踪
        if self._vad_frames <= 8 and rms < 450.0:
            self._noise_floor = 0.72 * self._noise_floor + 0.28 * rms
        thresh = self.speech_threshold()
        if rms < thresh:
            alpha = 0.08 if rms <= self._noise_floor * 1.4 else 0.03
            self._noise_floor = (1.0 - alpha) * self._noise_floor + alpha * min(rms, 420.0)
            thresh = self.speech_threshold()

        if rms >= thresh:
            if not self._speech_seen:
                self._speech_seen = True
                self._uttr_index += 1
                self._uttr_has_snapshot = False
                # 若两段有效发言之间停顿 >= 2.1s（常见教授停下等待同学提问或话题切换），标记换人提示
                if self._last_speech_end_sec > 0 and (audio_sec - self._last_speech_end_sec) >= 2.1:
                    self._speaker_switched_pending = True
            self._silence_bytes = 0
            self._utterance_pcm.extend(pcm_chunk)
        else:
            if self._speech_seen:
                self._silence_bytes += len(pcm_chunk)
                self._utterance_pcm.extend(pcm_chunk)

        if not self._speech_seen:
            return

        uttr_len = len(self._utterance_pcm)
        # 若仅出现极短桌面敲击/底噪脉冲（有效人声不足 0.30s 即恢复静默），直接丢弃，避免空呼云端
        if self._silence_bytes >= int(0.50 * 32000) and uttr_len < int(0.75 * 32000):
            self._utterance_pcm.clear()
            self._speech_seen = False
            self._silence_bytes = 0
            return

        vad_pause = self._silence_bytes >= int(0.50 * 32000) and uttr_len >= int(0.75 * 32000)
        max_len_hit = uttr_len >= int(7.5 * 32000)

        if vad_pause or max_len_hit:
            if self._inflight_task and not self._inflight_task.done():
                self._inflight_task.cancel()
            pcm_snapshot = bytes(self._utterance_pcm)
            self._utterance_pcm.clear()
            self._speech_seen = False
            self._silence_bytes = 0
            self._last_speech_end_sec = audio_sec
            self._last_infer_audio_sec = audio_sec
            t = asyncio.create_task(
                self._infer_snapshot(pcm_snapshot, is_final=True, audio_sec=audio_sec, is_first_of_utterance=True)
            )
            self._final_tasks.append(t)
            return

        # 压低单 Key 兜底延迟：首次满 0.60s 立刻出字，随后每 0.85s 流式刷新，不等整句说完
        first_hit = (not self._uttr_has_snapshot) and uttr_len >= int(0.60 * 32000)
        repeat_hit = self._uttr_has_snapshot and (audio_sec - self._last_infer_audio_sec) >= 0.85
        if (first_hit or repeat_hit) and (self._inflight_task is None or self._inflight_task.done()):
            self._uttr_has_snapshot = True
            self._last_infer_audio_sec = audio_sec
            pcm_snapshot = bytes(self._utterance_pcm)
            self._inflight_task = asyncio.create_task(
                self._infer_snapshot(pcm_snapshot, is_final=False, audio_sec=audio_sec, is_first_of_utterance=first_hit)
            )

    async def update_slide_corpus(self, corpus: dict[str, Any]) -> None:
        await super().update_slide_corpus(corpus)
        await self.emit(
            {
                "type": "corpus_updated",
                "hot_words_count": len(corpus.get("hot_words_list") or []),
                "glossary_count": len(corpus.get("glossary_list") or {}),
            }
        )

    async def finish(self) -> dict[str, Any]:
        if self._inflight_task and not self._inflight_task.done():
            self._inflight_task.cancel()
        if self._speech_seen and len(self._utterance_pcm) >= int(0.45 * 32000):
            pcm_snapshot = bytes(self._utterance_pcm)
            self._utterance_pcm.clear()
            self._final_tasks.append(
                asyncio.create_task(
                    self._infer_snapshot(
                        pcm_snapshot,
                        is_final=True,
                        audio_sec=self._current_audio_sec(),
                        is_first_of_utterance=True,
                    )
                )
            )
        if self._final_tasks:
            await asyncio.gather(*self._final_tasks, return_exceptions=True)
        if self._fatal_error:
            raise self._fatal_error
        dur_sec = round(self._bytes_total / 32000.0, 2)
        # Doubao-Seed-2.1-lite 音频输入 0.012元/千tokens（约 25 tokens/秒 ≈ 1.08元/小时，前期 50 万免费额度全额抵扣）
        est_cny = round((dur_sec / 3600.0) * 1.15, 6)
        return {
            "provider": self.provider_name,
            "billing": {"duration_msec": int(dur_sec * 1000), "model": self._model},
            "estimated_cost_cny": est_cny,
        }

    async def close(self) -> None:
        if self._inflight_task and not self._inflight_task.done():
            self._inflight_task.cancel()
        for t in self._final_tasks:
            if not t.done():
                t.cancel()
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()


# 统一分发表：新增 Provider 只需在此注册
PROVIDER_REGISTRY: dict[str, type[BaseStreamProvider]] = {
    "ark_audio": ArkAudioStreamSession,
    "demo_sync": DemoSyncStreamSession,
    "volc_sauc": VolcSAUCStreamSession,
    "doubao": DoubaoASTSession,
    "aliyun": AliyunCascadeSession,
    "mock": MockStreamSession,
}


def create_provider(
    provider_name: str,
    *,
    api_key: str,
    ab_variant: str,
    emit: EmitCallback,
    initial_corpus: dict[str, Any] | None = None,
    translator_api_key: str = "",
    translator_base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    translator_model: str = "doubao-seed-2-1-lite-260915",
    **extra_kwargs: Any,
) -> BaseStreamProvider:
    cls = PROVIDER_REGISTRY.get(provider_name.lower())
    if cls is None:
        raise ProviderError(f"不支持的语音引擎 '{provider_name}'，可选项：{', '.join(PROVIDER_REGISTRY)}")
    return cls(
        api_key=api_key,
        ab_variant=ab_variant,
        emit=emit,
        initial_corpus=initial_corpus,
        translator_api_key=translator_api_key,
        translator_base_url=translator_base_url,
        translator_model=translator_model,
        **extra_kwargs,
    )


# 语境精讲轻量 LRU 缓存（同一堂课重复点词直接 <1ms 命中，不重复消耗云端额度）
_LLM_EXPLAIN_CACHE: dict[tuple[str, str, str, str], str] = {}
_LLM_EXPLAIN_CACHE_MAX = 256


async def explain_in_context(
    *,
    query_type: str,
    word_or_question: str,
    sentence_en: str = "",
    sentence_zh: str = "",
    slide_card: dict[str, Any] | None = None,
    llm_api_key: str = "",
    llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
    llm_model: str = "qwen-plus",
    extra_dict_lookup: Any = None,
    http_session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    """点词详解或课堂「卡顿点」AI 助学追问。

    - 有 LLM Key 时：复用连接池 + LRU 缓存，结合当页 PPT 与前后句生成直觉化解释；
    - 无 LLM Key 时：回退离线学术词典 + 77 万 ECDICT SQLite + 当页课件要点，并标明 mode。
    """
    offline = (
        lookup_word_offline(
            word_or_question,
            sentence_en=sentence_en,
            slide_card=slide_card,
            extra_dict_lookup=extra_dict_lookup,
        )
        if query_type == "word"
        else None
    )
    key = (llm_api_key or "").strip()

    if not key:
        if query_type == "word" and offline is not None:
            return offline
        slide_title = (slide_card or {}).get("title", "当前未绑定 PPT")
        bullets = (slide_card or {}).get("bullets") or []
        bullet_summary = "；".join(bullets[:2]) if bullets else "暂无本页 PPT 要点"
        return {
            "mode": "offline_context",
            "explanation": (
                f"【离线课件关联（未配置 LLM_API_KEY）】教授在这句话（\"{sentence_en}\"）中正围绕"
                f"「{slide_title}」展开，核心要点：{bullet_summary}。"
                "如在设置页填入 LLM Key，可获取针对该卡顿点的进一步推演解释。"
            ),
        }

    slide_title = (slide_card or {}).get("title", "未指定 PPT")
    cache_key = (
        query_type,
        word_or_question.strip().casefold(),
        str(slide_title).strip()[:60],
        sentence_en.strip()[:90],
    )
    cached_ans = _LLM_EXPLAIN_CACHE.get(cache_key)
    if cached_ans:
        if offline is not None:
            cleaned = dict(offline)
            if not cleaned.get("found_in_dict"):
                cleaned["zh_meaning"] = ""
                cleaned["pos"] = cleaned.get("pos") or "AI 语境术语"
            return {**cleaned, "ai_explanation": cached_ans, "mode": "llm_context_cached"}
        return {"mode": "llm_context_cached", "explanation": cached_ans}

    slide_bullets = "\n".join(f"- {b}" for b in ((slide_card or {}).get("bullets") or []))
    system_prompt = (
        "You are an insightful bilingual university teaching assistant (following Bastani et al., PNAS 2025: "
        "explain intuition and reasoning steps clearly rather than dumping vague buzzwords). "
        "Answer in 2-3 crisp Chinese sentences."
    )
    user_prompt = (
        f"Query type: {query_type}\n"
        f"Target word/question: {word_or_question}\n"
        f"Lecture sentence (EN): {sentence_en}\n"
        f"Lecture translation (ZH): {sentence_zh}\n"
        f"Current Slide Title: {slide_title}\n"
        f"Current Slide Bullets:\n{slide_bullets}"
    )
    endpoint = llm_base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": llm_model,
        "temperature": 0.2,
        "thinking": {"type": "disabled"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        own_session = http_session is None or http_session.closed
        sess = http_session if not own_session else aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=False)
        try:
            async with sess.post(
                endpoint,
                json=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    raise ProviderError(f"语境讲解模型返回 HTTP {resp.status}: {raw[:200]}")
                data = json.loads(raw)
        finally:
            if own_session:
                await sess.close()
        answer = data["choices"][0]["message"]["content"].strip()
        if len(_LLM_EXPLAIN_CACHE) >= _LLM_EXPLAIN_CACHE_MAX:
            _LLM_EXPLAIN_CACHE.pop(next(iter(_LLM_EXPLAIN_CACHE)))
        _LLM_EXPLAIN_CACHE[cache_key] = answer
        if offline is not None:
            cleaned = dict(offline)
            if not cleaned.get("found_in_dict"):
                cleaned["zh_meaning"] = ""
                cleaned["pos"] = cleaned.get("pos") or "AI 语境术语"
            return {**cleaned, "ai_explanation": answer, "mode": "llm_context"}
        return {"mode": "llm_context", "explanation": answer}
    except Exception as exc:
        # 出错时不吞异常，在结果中明确附带错误说明
        if offline is not None:
            return {**offline, "mode": "offline_fallback_on_error", "error": str(exc)}
        return {"mode": "error", "explanation": f"AI 追问调用失败：{exc}"}


def _build_offline_summary(
    *,
    segments: list[dict[str, Any]],
    slides: list[dict[str, Any]],
    confusion_marks: list[dict[str, Any]],
) -> dict[str, Any]:
    """无云端 LLM Key 时的本地结构化课堂总纲兜底。"""
    takeaways: list[str] = []
    for s in slides[:3]:
        title = s.get("title_zh") or s.get("title") or s.get("title_en") or ""
        bullets = s.get("bullets_zh") or s.get("bullets") or []
        if title:
            takeaways.append(f"{title}：{bullets[0]}" if bullets else title)
    if not takeaways and segments:
        takeaways = [str(seg.get("zh_text") or seg.get("en_text") or "") for seg in segments[:3] if seg.get("zh_text") or seg.get("en_text")]
    if not takeaways:
        takeaways = ["本节暂未累积足够字幕，可先播放一轮课程后再生成总纲。"]

    key_terms: list[dict[str, str]] = []
    seen_terms: set[str] = set()
    for s in slides:
        for en_t, zh_t in (s.get("glossary") or {}).items():
            if en_t not in seen_terms and len(key_terms) < 6:
                seen_terms.add(en_t)
                key_terms.append({"term": str(en_t), "zh": str(zh_t), "intuition": f"来自课件「{s.get('title_zh') or s.get('title') or ''}」核心术语。"})

    confusion_recap = (
        f"本节课共标记 {len(confusion_marks)} 处卡顿点，建议先对照对应时间戳的 PPT 卡片逐一追问 AI。"
        if confusion_marks
        else "本节课暂未标记卡顿点，可重点回顾公式与边界条件。"
    )
    return {
        "mode": "offline_summary",
        "core_takeaways": takeaways[:3],
        "key_terms": key_terms,
        "exam_hints": ["重点梳理每页 PPT 中的核心公式定义与约束条件。", "关注算法前提假设与常见失效场景。"],
        "confusion_recap": confusion_recap,
    }


async def summarize_session_with_llm(
    *,
    segments: list[dict[str, Any]],
    slides: list[dict[str, Any]],
    confusion_marks: list[dict[str, Any]],
    llm_api_key: str = "",
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    llm_model: str = "doubao-seed-2-1-lite-260915",
) -> dict[str, Any]:
    """结合整节课实时字幕、实拍/课件 PPT 与卡顿标记，生成结构化课后 AI 总纲。"""
    offline = _build_offline_summary(segments=segments, slides=slides, confusion_marks=confusion_marks)
    key = (llm_api_key or "").strip()
    if not key:
        return offline

    slide_lines = []
    for idx, s in enumerate(slides[:12], start=1):
        t = s.get("title") or s.get("title_en") or f"Slide {idx}"
        b = "; ".join(str(x) for x in (s.get("bullets") or s.get("bullets_en") or [])[:4])
        slide_lines.append(f"P{idx} {t}: {b}")
    seg_lines = []
    for seg in segments[-35:]:
        en_t = str(seg.get("en_text") or "").strip()
        zh_t = str(seg.get("zh_text") or "").strip()
        if en_t or zh_t:
            seg_lines.append(f"[{seg.get('start_sec', 0)}s] {en_t} | {zh_t}")
    conf_lines = [
        f"[{m.get('timestamp_sec', 0)}s] {m.get('context_en', '')}"
        for m in confusion_marks[:8]
    ]

    prompt = (
        "Summarize this university English lecture into structured Simplified Chinese study notes. "
        "Return STRICT JSON with keys:\n"
        '{"core_takeaways": ["3 concise Chinese takeaways"], '
        '"key_terms": [{"term": "EN term", "zh": "中文名", "intuition": "1-sentence intuitive explanation"}], '
        '"exam_hints": ["2 concrete exam/formula checkpoints"], '
        '"confusion_recap": "1-2 sentences addressing student confusion points"}\n\n'
        f"Slides:\n{chr(10).join(slide_lines) or 'None'}\n\n"
        f"Transcript:\n{chr(10).join(seg_lines) or 'None'}\n\n"
        f"Confusion marks:\n{chr(10).join(conf_lines) or 'None'}"
    )
    endpoint = llm_base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": llm_model,
        "temperature": 0.2,
        "thinking": {"type": "disabled"},
        "messages": [
            {"role": "system", "content": "You are an expert bilingual university TA. Reply ONLY with valid JSON."},
            {"role": "user", "content": prompt},
        ],
    }
    try:
        timeout = aiohttp.ClientTimeout(total=25, connect=8)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.post(
                endpoint,
                json=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    raise ProviderError(f"AI 总纲接口返回 HTTP {resp.status}: {raw[:200]}")
                data = json.loads(raw)
        content = data["choices"][0]["message"]["content"].strip()
        from lecturelens.slide_parser import extract_json_object
        parsed = extract_json_object(content)
        return {
            "mode": "llm_summary",
            "core_takeaways": list(parsed.get("core_takeaways") or offline["core_takeaways"])[:4],
            "key_terms": list(parsed.get("key_terms") or offline["key_terms"])[:6],
            "exam_hints": list(parsed.get("exam_hints") or offline["exam_hints"])[:4],
            "confusion_recap": str(parsed.get("confusion_recap") or offline["confusion_recap"]),
        }
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        return {**offline, "mode": "offline_fallback_on_error", "error": err_msg}


def _extract_ddls_regex(syllabus_text: str) -> list[dict[str, str]]:
    """无云端 LLM Key 时，从课程大纲/通知中用正则提取日期与任务行作为诚实兜底。"""
    items: list[dict[str, str]] = []
    date_rx = re.compile(
        r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?|"
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s*\d{4})?(?:\s+\d{1,2}:\d{2})?)",
        re.IGNORECASE,
    )
    for raw_line in (syllabus_text or "").splitlines():
        line = raw_line.strip(" -•*\t")
        if not line:
            continue
        m = date_rx.search(line)
        if m:
            due = m.group(1).replace("年", "-").replace("月", "-").replace("日", "").strip()
            cat = "Exam" if re.search(r"exam|quiz|midterm|final report", line, re.I) else ("Poster" if "poster" in line.lower() else "Task")
            weight_m = re.search(r"(\d{1,2}\s*%|\d{1,2}\s*pts?)", line, re.I)
            items.append(
                {
                    "title": line[:60],
                    "due_date": due,
                    "weight": weight_m.group(1) if weight_m else "",
                    "category": cat,
                    "tip": "建议提前 24 小时完成提交或检查格式。",
                }
            )
    if not items and syllabus_text.strip():
        items.append(
            {
                "title": syllabus_text.strip().splitlines()[0][:50],
                "due_date": "2026-12-25 23:59",
                "weight": "",
                "category": "Task",
                "tip": "未识别到明确日期格式，请补充 YYYY-MM-DD 后重试。",
            }
        )
    return items[:10]


async def extract_syllabus_ddls(
    syllabus_text: str,
    *,
    llm_api_key: str = "",
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    llm_model: str = "doubao-seed-2-1-lite-260915",
) -> dict[str, Any]:
    """调用 Doubao-Seed-2.1-lite 从课程大纲文本自动结构化提取作业/海报/考试 DDL 节点。"""
    fallback = _extract_ddls_regex(syllabus_text)
    key = (llm_api_key or "").strip()
    if not key:
        return {"mode": "offline_regex", "items": fallback}

    prompt = (
        "Extract every graded deadline, presentation, poster, quiz, or exam from the university course syllabus below.\n"
        "Return STRICT JSON:\n"
        '{"items": [{"title": "Short Chinese+EN event name", "due_date": "YYYY-MM-DD HH:MM (use 2026 if year omitted)", '
        '"weight": "percentage or points if mentioned else empty string", '
        '"category": "Poster|Pitch|Report|Exam|Assignment", '
        '"tip": "1 short actionable prep tip in Chinese"}]}\n\n'
        f"Syllabus text:\n{syllabus_text.strip()[:3000]}"
    )
    endpoint = llm_base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": llm_model,
        "temperature": 0.1,
        "thinking": {"type": "disabled"},
        "messages": [
            {"role": "system", "content": "Reply ONLY with valid JSON. Be accurate on dates and times."},
            {"role": "user", "content": prompt},
        ],
    }
    try:
        timeout = aiohttp.ClientTimeout(total=20, connect=8)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.post(
                endpoint,
                json=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    raise ProviderError(f"DDL 提取接口返回 HTTP {resp.status}: {raw[:200]}")
                data = json.loads(raw)
        content = data["choices"][0]["message"]["content"].strip()
        from lecturelens.slide_parser import extract_json_object
        parsed = extract_json_object(content)
        items = list(parsed.get("items") or fallback)[:12]
        return {"mode": "llm_ddl", "items": items}
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        return {"mode": "offline_fallback_on_error", "error": err_msg, "items": fallback}


async def generate_doc_mindmap(
    *,
    doc_title: str,
    pages: list[dict[str, Any]],
    llm_api_key: str = "",
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
    llm_model: str = "doubao-seed-2-1-lite-260915",
    http_session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    """为整份课件构建章节思维导图（优先复用已有页标题生成确定性目录树，有 Key 时智能归并章节）。"""
    branches: list[dict[str, Any]] = []
    for p in pages[:40]:
        pnum = int(p.get("page_num") or 1)
        t = str(p.get("title_zh") or p.get("title_en") or f"第 {pnum} 页").strip()
        sub_txt = str(p.get("summary_zh") or "").strip()
        children = [{"title": sub_txt[:42], "page_num": pnum}] if sub_txt else []
        branches.append({"title": f"P{pnum} · {t[:42]}", "page_num": pnum, "children": children})

    fallback = {
        "mode": "offline_tree",
        "root": doc_title or "课件知识导图",
        "branches": branches[:16],
    }
    key = (llm_api_key or "").strip()
    if not key or not pages:
        return fallback

    outline_lines = []
    for p in pages[:30]:
        pnum = int(p.get("page_num") or 1)
        t = str(p.get("title_zh") or p.get("title_en") or f"Page {pnum}")
        sm = str(p.get("summary_zh") or p.get("raw_text") or "")[:90].replace("\n", " ")
        outline_lines.append(f"P{pnum}: {t} | {sm}")

    prompt = (
        f"Build a concise Simplified Chinese mindmap for this university lecture deck titled '{doc_title}'. "
        "Group adjacent pages into 3-6 logical modules, keeping accurate integer `page_num` anchors.\n"
        "Return STRICT JSON:\n"
        '{"root": "Concise deck title in Chinese", '
        '"branches": [{"title": "Module name", "page_num": 1, "children": [{"title": "Subtopic", "page_num": 2}]}]}\n\n'
        f"Pages:\n{chr(10).join(outline_lines)}"
    )
    endpoint = llm_base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": llm_model,
        "temperature": 0.1,
        "thinking": {"type": "disabled"},
        "messages": [
            {"role": "system", "content": "Reply ONLY with valid JSON. Every branch and child must carry a valid integer page_num."},
            {"role": "user", "content": prompt},
        ],
    }
    try:
        own_sess = http_session is None or http_session.closed
        sess = http_session if not own_sess else aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=False)
        try:
            async with sess.post(
                endpoint,
                json=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    raise ProviderError(f"导图生成返回 HTTP {resp.status}: {raw[:160]}")
                data = json.loads(raw)
        finally:
            if own_sess:
                await sess.close()
        content = data["choices"][0]["message"]["content"].strip()
        from lecturelens.slide_parser import extract_json_object
        parsed = extract_json_object(content)
        raw_branches = list(parsed.get("branches") or [])[:8]
        if not raw_branches:
            return fallback
        return {
            "mode": "llm_mindmap",
            "root": str(parsed.get("root") or fallback["root"]),
            "branches": raw_branches,
        }
    except Exception as exc:
        return {**fallback, "error": str(exc) or type(exc).__name__}
