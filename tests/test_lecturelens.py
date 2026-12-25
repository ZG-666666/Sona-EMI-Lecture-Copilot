"""LectureLens 单元测试与端到端服务集成测试套件。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.core import (  # noqa: E402
    ClauseTranslationScheduler,
    TranscriptStateMachine,
    build_corpus_from_slide,
    calculate_unit_economics,
    evaluate_benchmark_events,
    export_session_markdown,
    lookup_word_offline,
    render_latex_booktabs_table,
    split_stable_and_draft_zh,
)
from lecturelens.dictionary import EcdictStore, format_ecdict_tags
from lecturelens.providers import (  # noqa: E402
    ArkAudioStreamSession,
    DemoSyncStreamSession,
    DoubaoASTSession,
    ProviderError,
    build_sauc_auth_headers,
    create_provider,
    pack_sauc_audio_frame,
    pack_sauc_full_request,
    parse_bilingual_stream_output,
    parse_sauc_server_frame,
    pcm_rms_energy,
    pcm_to_wav_base64,
)
from lecturelens.server import create_app  # noqa: E402
from lecturelens.slide_parser import parse_uploaded_slide  # noqa: E402
from lecturelens.storage import LectureStorage  # noqa: E402


class CoreLogicTests(unittest.TestCase):
    def test_transcript_state_machine_in_place_and_speaker_switch(self) -> None:
        sm = TranscriptStateMachine()
        sm.set_active_slide("lec06_s01")
        s1 = sm.apply_event("EN", "Today we discuss", 1.1, final=False, speaker_changed=True)
        self.assertIsNotNone(s1)
        self.assertTrue(s1.speaker_changed)
        self.assertEqual(s1.slide_id, "lec06_s01")

        # 原地修正而非新开一段
        s1_upd = sm.apply_event("EN", "Today we discuss Reward Hacking.", 1.6, final=True)
        self.assertEqual(s1_upd.seg_id, s1.seg_id)
        self.assertTrue(s1_upd.en_final)

        # 中文译文自动对齐到同一句
        s1_zh = sm.apply_event("ZH", "今天我们讨论奖励黑客。", 1.9, final=True)
        self.assertEqual(s1_zh.seg_id, s1.seg_id)
        self.assertEqual(len(sm.segments), 1)

    def test_build_corpus_enforces_1000_limit(self) -> None:
        huge_glossary = {f"Term{i}": f"术语{i}" for i in range(1200)}
        huge_hot = [f"HotWord{i}" for i in range(300)]
        corpus = build_corpus_from_slide(
            "PagedAttention and Rotary Position Embedding",
            preset_glossary=huge_glossary,
            preset_hot_words=huge_hot,
            max_items=1000,
        )
        total = len(corpus["hot_words_list"]) + len(corpus["glossary_list"])
        self.assertLessEqual(total, 1000)
        self.assertEqual(len(corpus["glossary_list"]), 1000)

    def test_lookup_word_offline_stemming_and_slide_hit(self) -> None:
        slide = {
            "title": "Empirical Scaling Laws & Perplexity",
            "bullets": ["Validation perplexity scales smoothly."],
            "glossary": {"perplexity": "困惑度"},
        }
        res = lookup_word_offline("perplexity", sentence_en="We measure perplexity.", slide_card=slide)
        self.assertTrue(res["found_in_dict"])
        self.assertIn("困惑度", res["zh_meaning"])
        self.assertEqual(len(res["slide_bullets"]), 1)

        # 测试复数词形还原：hallucinations -> hallucination 与复合词空格保留
        res2 = lookup_word_offline("hallucinations")
        self.assertTrue(res2["found_in_dict"])
        self.assertIn("幻觉", res2["zh_meaning"])

        res3 = lookup_word_offline(
            "Z-score standardization",
            slide_card={"title": "Prep", "glossary": {"Z-score": "Z分数标准化"}, "bullets": ["Z-score scaling"]},
        )
        self.assertEqual(res3["matched_term"], "Z-score standardization")
        self.assertTrue(res3["found_in_dict"])

    def test_benchmark_evaluation_and_latex_table(self) -> None:
        markers = [
            {"id": "t1", "start": 1.0, "end": 4.0, "english": "PagedAttention", "chinese": ["分页注意力"]}
        ]
        events = [
            {"seconds": 4.2, "language": "EN", "final": True, "text": "vLLM uses PagedAttention."},
            {"seconds": 4.6, "language": "ZH", "final": True, "text": "vLLM 使用分页注意力。"},
        ]
        metrics = evaluate_benchmark_events(events, markers)
        self.assertEqual(metrics["bilingual_hits"], 1)
        self.assertAlmostEqual(metrics["median_bilingual_latency_sec"], 0.6, places=2)

        tex = render_latex_booktabs_table([{"label": "Variant B", **metrics}])
        self.assertIn(r"\toprule", tex)
        self.assertIn(r"\midrule", tex)
        self.assertIn(r"\bottomrule", tex)

    def test_unit_economics_and_markdown_export(self) -> None:
        ue = calculate_unit_economics()
        self.assertGreater(ue["cost_breakdown_cny"]["total_monthly_cost"], 0)
        md = export_session_markdown(
            {"session_id": "lec_test", "ab_variant": "B", "provider": "mock", "duration_sec": 30.0},
            [
                {"kind": "slide", "timestamp_sec": 0.0, "title": "RoPE", "bullets": ["Rotates Q/K"], "glossary": {"RoPE": "旋转位置编码"}},
                {"kind": "subtitle", "timestamp_sec": 2.0, "speaker_changed": True, "en_text": "RoPE works.", "zh_text": "旋转位置编码有效。"},
            ],
            [{"timestamp_sec": 3.0, "context_en": "RoPE works.", "context_zh": "旋转位置编码有效。", "ai_explanation": "通过旋转向量编码相对位置。"}],
        )
        self.assertIn("PPT：RoPE", md)
        self.assertIn("发言人切换", md)
        self.assertIn("卡顿点", md)

    def test_clause_scheduler_and_stable_prefix_split(self) -> None:
        sched = ClauseTranslationScheduler(min_new_words=4, min_interval_sec=0.65)
        self.assertFalse(sched.should_trigger("", 0.1, False))
        # 新出现逗号意群边界立即触发（不足 4 词也触发）
        self.assertTrue(sched.should_trigger("Welcome back,", 0.2, False))
        sched.mark_triggered("Welcome back,", 0.2)
        # 相同内容不重复触发
        self.assertFalse(sched.should_trigger("Welcome back,", 0.3, False))
        # 新增 >= 4 词立即触发
        self.assertTrue(sched.should_trigger("Welcome back, today we start data mining", 0.4, False))

        stable, draft = split_stable_and_draft_zh("欢迎回到数据挖掘课，今天我们", "欢迎回到数据挖掘课，今天我们从预处理讲起", False)
        self.assertEqual(stable, "欢迎回到数据挖掘课，今天我们")
        self.assertEqual(draft, "从预处理讲起")
        stable_f, draft_f = split_stable_and_draft_zh(stable, "欢迎回到数据挖掘课，今天我们从预处理讲起。", True)
        self.assertEqual(draft_f, "")
        self.assertTrue(stable_f.endswith("。"))

    def test_datamining_dictionary_hits(self) -> None:
        for word in ("Apriori", "centroids", "overfitting", "ROC-AUC"):
            res = lookup_word_offline(word)
            self.assertTrue(res["found_in_dict"], f"缺少数据挖掘词典词条: {word}")

    def test_sauc_binary_frame_pack_and_parse(self) -> None:
        import gzip
        import struct

        req_bytes = pack_sauc_full_request({"request": {"model_name": "bigmodel"}})
        self.assertEqual(req_bytes[0], 0x11)
        self.assertEqual(req_bytes[1], 0x10)
        aud_bytes = pack_sauc_audio_frame(b"\x00\x01" * 100, is_last=True)
        self.assertEqual(aud_bytes[1], 0x22)

        # 构造模拟服务端 gzip+JSON 响应帧并验证解包
        payload = gzip.compress(json.dumps({"result": {"text": "data mining"}}).encode("utf-8"))
        srv_frame = bytes([0x11, 0x90, 0x11, 0x00]) + struct.pack(">I", len(payload)) + payload
        parsed = parse_sauc_server_frame(srv_frame)
        self.assertEqual(parsed["result"]["text"], "data mining")

        # 验证 SAUC 2.0 AppID+Token、冒号拼接与单 Key 三种鉴权头构造
        h1 = build_sauc_auth_headers("tok_abc", app_id="123456")
        self.assertEqual(h1["X-Api-App-Key"], "123456")
        self.assertEqual(h1["X-Api-Access-Key"], "tok_abc")
        h2 = build_sauc_auth_headers("998877:tok_xyz")
        self.assertEqual(h2["X-Api-App-Key"], "998877")
        self.assertEqual(h2["X-Api-Access-Key"], "tok_xyz")
        h3 = build_sauc_auth_headers("single_api_key")
        self.assertEqual(h3["X-Api-Key"], "single_api_key")

        async def _noop(_):
            return None

        prov = create_provider(
            "volc_sauc",
            api_key="test-key",
            ab_variant="B",
            emit=_noop,
            app_id="app123",
            resource_id="volc.seedasr.sauc.duration",
        )
        self.assertEqual(prov._app_id, "app123")
        self.assertEqual(prov._resource_id, "volc.seedasr.sauc.duration")

    def test_demo_sync_streams_clauses_before_sentence_end(self) -> None:
        received = []

        async def collect(ev):
            received.append(ev)

        async def run():
            prov = DemoSyncStreamSession(api_key="", ab_variant="B", emit=collect)
            await prov.start()
            # 模拟发送 10 秒 16kHz 音频分块（覆盖第 1 句中途到结束）
            chunk = b"\x00\x00" * 1600  # 50ms
            for _ in range(200):
                await prov.send_audio(chunk)
            await prov.finish()
            await prov.close()

        asyncio.run(run())
        en_drafts = [e for e in received if e.get("language") == "EN" and not e.get("final")]
        zh_drafts = [e for e in received if e.get("language") == "ZH" and not e.get("final")]
        self.assertGreater(len(en_drafts), 3)
        self.assertGreater(len(zh_drafts), 0)
        # 验证在第一句结束前中文就已经先出过至少一次子句
        first_en_final_t = min(e["seconds"] for e in received if e.get("language") == "EN" and e.get("final"))
        first_zh_t = min(e["seconds"] for e in received if e.get("language") == "ZH")
        self.assertLessEqual(first_zh_t, first_en_final_t)

    def test_ark_audio_helpers_and_missing_key_check(self) -> None:
        import struct

        silent = b"\x00\x00" * 100
        self.assertEqual(pcm_rms_energy(silent), 0.0)
        loud = struct.pack("<100h", *([2000] * 100))
        self.assertAlmostEqual(pcm_rms_energy(loud), 2000.0, delta=1.0)

        b64 = pcm_to_wav_base64(loud)
        self.assertTrue(len(b64) > 50)

        en1, zh1 = parse_bilingual_stream_output("EN: Hello data mining\nZH: 你好数据挖掘")
        self.assertEqual(en1, "Hello data mining")
        self.assertEqual(zh1, "你好数据挖掘")
        en2, zh2 = parse_bilingual_stream_output("EN: Welcome back")
        self.assertEqual(en2, "Welcome back")
        self.assertEqual(zh2, "")

        async def noop(_):
            return None

        with self.assertRaises(ProviderError):
            ArkAudioStreamSession(api_key="", translator_api_key="", ab_variant="B", emit=noop)

    def test_ark_audio_adaptive_noise_floor_vad(self) -> None:
        import struct

        async def noop(_):
            return None

        async def run():
            # 1. 教室稳态空调底噪（RMS=280）：应快速自适应抬高阈值，不误把空调声当人声
            sess_noisy = ArkAudioStreamSession(api_key="dummy-key", ab_variant="B", emit=noop)
            hum_chunk = struct.pack("<1600h", *([280] * 1600))  # 100ms
            for _ in range(12):
                await sess_noisy.send_audio(hum_chunk)
            self.assertGreater(sess_noisy.speech_threshold(), 450.0)
            self.assertFalse(sess_noisy._speech_seen)

            # 教室里教授开口（RMS=1400）：立刻触发人声采集
            voice_chunk = struct.pack("<1600h", *([1400] * 1600))
            await sess_noisy.send_audio(voice_chunk)
            self.assertTrue(sess_noisy._speech_seen)

            # 2. 安静教室（RMS=20）：阈值保持低位（180），远场轻声（RMS=240）依然能灵敏触发
            sess_quiet = ArkAudioStreamSession(api_key="dummy-key", ab_variant="B", emit=noop)
            quiet_chunk = struct.pack("<1600h", *([20] * 1600))
            for _ in range(10):
                await sess_quiet.send_audio(quiet_chunk)
            self.assertAlmostEqual(sess_quiet.speech_threshold(), 180.0, delta=1.0)
            soft_voice = struct.pack("<1600h", *([240] * 1600))
            await sess_quiet.send_audio(soft_voice)
            self.assertTrue(sess_quiet._speech_seen)

        asyncio.run(run())

    def test_ark_audio_resume_offset_and_finish_clock(self) -> None:
        import struct

        emitted: list[dict] = []

        async def collect(ev):
            emitted.append(ev)

        async def run():
            sess = ArkAudioStreamSession(api_key="dummy-key", ab_variant="B", emit=collect)
            # 模拟追加续录：从 75.0 秒接着录 1.0 秒人声，验证音频时钟始终等于 76.0s（而非掉回 1.0s）
            sess.set_audio_offset(75.0)
            captured_sec: list[float] = []

            async def fake_infer(pcm_bytes, *, is_final, audio_sec, is_first_of_utterance):
                captured_sec.append(audio_sec)

            sess._infer_snapshot = fake_infer  # type: ignore[method-assign]
            voice = struct.pack("<1600h", *([1500] * 1600))  # 100ms
            for _ in range(5):
                await sess.send_audio(voice)  # 0.5s (< 0.6s first_hit, 留在 _utterance_pcm 等待 finish)
            self.assertAlmostEqual(sess.current_audio_sec(), 75.5, delta=0.05)
            await sess.finish()
            self.assertEqual(len(captured_sec), 1)
            self.assertAlmostEqual(captured_sec[0], 75.5, delta=0.05)

        asyncio.run(run())

    def test_ecdict_store_lookup_lemmas_and_speed(self) -> None:
        import time

        db_path = ROOT / "data" / "ecdict.db"
        if not db_path.exists():
            # 68.8 MB 全量 ECDICT SQLite 不随 Git 仓库分发，需先运行 scripts/build_ecdict_assets.py 构建
            self.skipTest("可选资产 data/ecdict.db 未构建；可运行 python scripts/build_ecdict_assets.py 生成。")
        store = EcdictStore(db_path)
        try:
            self.assertGreater(store.word_count(), 700000)

            hit = store.lookup("significant")
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertTrue(hit["phonetic"])
            self.assertIn("重要", hit["zh"])
            self.assertIn("四级", hit["tags"])

            # 验证不规则复数与纯变形释义自动补全原型词义（matrices / ran -> run）
            mat = store.lookup("matrices")
            self.assertIsNotNone(mat)
            assert mat is not None
            self.assertIn("矩阵", mat["zh"])

            ran = store.lookup("ran")
            self.assertIsNotNone(ran)
            assert ran is not None
            self.assertIn("原型 run", ran["zh"])

            # 100 次查询总耗时应低于 0.5s（单次平均 < 5ms，热缓存 < 1ms）
            words = ["distribution", "evaluate", "threshold", "convergence", "matrices", "assumption", "approximate", "hypothesis", "inference", "variable"] * 10
            t0 = time.perf_counter()
            for w in words:
                self.assertIsNotNone(store.lookup(w))
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.50)
            self.assertEqual(format_ecdict_tags("cet4 toefl gre"), ["四级", "托福", "GRE"])
        finally:
            store.close()


class BoundaryAndStorageTests(unittest.TestCase):
    def test_doubao_missing_key_raises_explicit_error(self) -> None:
        async def noop(_):
            return None

        with self.assertRaises(ProviderError):
            DoubaoASTSession(api_key="   ", ab_variant="B", emit=noop)

    def test_slide_upload_without_llm_key_is_honest(self) -> None:
        card, msg = asyncio.run(
            parse_uploaded_slide(
                timestamp_sec=12.5,
                title="手拍板书",
                slide_text="PagedAttention",
                image_data_url="data:image/jpeg;base64,ZmFrZQ==",
                llm_api_key="",
            )
        )
        self.assertEqual(card.ocr_status, "missing_llm_key")
        self.assertIsNotNone(msg)
        self.assertIn("LLM_API_KEY", msg)
        self.assertEqual(card.image_data_url, "data:image/jpeg;base64,ZmFrZQ==")
        self.assertIn("PagedAttention", card.hot_words)

    def test_storage_track_h_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = LectureStorage(Path(tmp) / "test.db")
            s1 = st.create_session(user_tag="u1", ab_variant="A", provider="mock")
            st.finish_session(s1, duration_sec=60.0)
            s2 = st.create_session(user_tag="u1", ab_variant="B", provider="mock")
            st.finish_session(s2, duration_sec=90.0)
            st.record_survey(session_id=s2, user_tag="u1", ab_variant="B", disappointment="very_disappointed")
            st.record_telemetry(session_id=s2, user_tag="u1", ab_variant="B", event_name="paywall_click")

            dash = st.get_track_h_dashboard()
            self.assertEqual(dash["total_sessions"], 2)
            self.assertEqual(dash["repeat_users"], 1)
            self.assertEqual(dash["sean_ellis"]["very_disappointed_pct"], 100.0)
            self.assertEqual(dash["paywall_fake_door"]["conversion_pct"], 100.0)


class ServerIntegrationTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        return create_app(
            db_path=Path(self._tmp.name) / "srv_test.db",
            decks_path=ROOT / "data" / "slides" / "csc5051_decks.json",
            env_file=Path(self._tmp.name) / "nonexistent.env",
        )

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def test_http_and_websocket_end_to_end(self) -> None:
        # 1. 页面与配置接口
        r_idx = await self.client.get("/")
        self.assertEqual(r_idx.status, 200)
        r_cfg = await self.client.get("/api/config")
        self.assertEqual(r_cfg.status, 200)
        cfg = await r_cfg.json()
        self.assertEqual(len(cfg["slides"]), 12)

        # 2. 上传裁剪图（无 Key 诚实报错并保留图片）
        r_up = await self.client.post(
            "/api/slides/upload",
            json={
                "timestamp_sec": 0.0,
                "title": "Test Slide",
                "slide_text": "Speculative Decoding",
                "image_data_url": "data:image/jpeg;base64,ZmFrZQ==",
            },
        )
        self.assertEqual(r_up.status, 200)
        up_data = await r_up.json()
        self.assertEqual(up_data["slide"]["ocr_status"], "missing_llm_key")
        self.assertIsNotNone(up_data["ocr_message"])

        # 3. WebSocket 完整会话链路：start -> select_slide -> replay_sample (36s 样音 50x 速) -> mark_confusion -> stop
        ws = await self.client.ws_connect("/ws/session")
        await ws.send_json(
            {
                "action": "start",
                "provider": "mock",
                "ab_variant": "B",
                "user_tag": "tester_01",
                "slide_id": "lec11_s02",
            }
        )
        started = await ws.receive_json()
        self.assertEqual(started["type"], "started")
        session_id = started["session_id"]

        await ws.send_json({"action": "select_slide", "slide_id": "lec06_s01"})
        # 接收 corpus_updated 与 slide_activated
        seen_types = set()
        for _ in range(2):
            m = await ws.receive_json()
            seen_types.add(m["type"])
        self.assertIn("slide_activated", seen_types)

        # 回放 36s 样音（50x 倍速仅耗时 < 1 秒）
        await ws.send_json({"action": "replay_sample", "sample_id": "sample36", "speed": 60.0})

        subtitles_received = 0
        saved_msg = None
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), timeout=8.0)
            if msg["type"] == "error":
                self.fail(f"WebSocket 返回错误: {msg}")
            elif msg["type"] == "subtitle":
                subtitles_received += 1
                if subtitles_received == 2:
                    await ws.send_json({"action": "mark_confusion", "timestamp_sec": 5.0})
            elif msg["type"] == "session_saved":
                saved_msg = msg
                break

        self.assertGreater(subtitles_received, 4)
        self.assertIsNotNone(saved_msg)
        await ws.close()

        # 4. 点词查义、导出笔记与 Track H 看板验证
        r_lk = await self.client.post(
            "/api/lookup",
            json={"session_id": session_id, "word": "PagedAttention", "sentence_en": "vLLM uses PagedAttention."},
        )
        self.assertEqual(r_lk.status, 200)
        lk = await r_lk.json()
        self.assertTrue(lk["found_in_dict"])

        r_exp = await self.client.get(f"/api/sessions/{session_id}/export?format=md")
        self.assertEqual(r_exp.status, 200)
        md_text = await r_exp.text()
        self.assertIn("LectureLens 课堂双语笔记", md_text)
        self.assertIn("卡顿点", md_text)

        # Module 2: 验证单句课堂批注写入与 Markdown 导出留痕
        r_note = await self.client.post(
            f"/api/sessions/{session_id}/note",
            json={"seg_id": 1, "note": "这里考前重点复习公式推导"},
        )
        self.assertEqual(r_note.status, 200)
        r_exp2 = await self.client.get(f"/api/sessions/{session_id}/export?format=md")
        md_text2 = await r_exp2.text()
        self.assertIn("我的批注：这里考前重点复习公式推导", md_text2)

        r_stats = await self.client.get("/api/stats/track-h")
        self.assertEqual(r_stats.status, 200)
        stats = await r_stats.json()
        self.assertEqual(stats["total_sessions"], 1)

        # 5. 验证会话重命名、丰富历史列表字段、续录（resume_session_id）以及删除接口
        r_ren = await self.client.patch(
            f"/api/sessions/{session_id}",
            json={"title": "MDS5110 第4讲 聚类与降维"},
        )
        self.assertEqual(r_ren.status, 200)
        r_list = await self.client.get("/api/sessions")
        self.assertEqual(r_list.status, 200)
        sessions = (await r_list.json())["sessions"]
        self.assertEqual(sessions[0]["title"], "MDS5110 第4讲 聚类与降维")
        self.assertGreater(sessions[0]["subtitle_count"], 0)
        self.assertTrue(sessions[0].get("preview_en"))

        ws2 = await self.client.ws_connect("/ws/session")
        await ws2.send_json(
            {
                "action": "start",
                "provider": "mock",
                "ab_variant": "B",
                "resume_session_id": session_id,
            }
        )
        started2 = await ws2.receive_json()
        self.assertEqual(started2["session_id"], session_id)
        self.assertTrue(started2.get("resumed"))
        await ws2.send_json({"action": "stop"})
        saved2 = await ws2.receive_json()
        self.assertEqual(saved2["type"], "session_saved")
        await ws2.close()

        r_del = await self.client.delete(f"/api/sessions/{session_id}")
        self.assertEqual(r_del.status, 200)
        r_after = await self.client.get("/api/sessions")
        self.assertEqual(len((await r_after.json())["sessions"]), 0)

    async def test_demo_bundle_audio_and_slide_translate_endpoints(self) -> None:
        r_bundle = await self.client.get("/api/demo/bundle")
        self.assertEqual(r_bundle.status, 200)
        bundle = await r_bundle.json()
        self.assertEqual(len(bundle["slides"]), 4)
        self.assertEqual(len(bundle["script"]), 8)

        # Module 1: 验证 CSC5051 NLP 12 页真课切换数据包与音频接口
        r_nlp = await self.client.get("/api/demo/bundle?course=csc5051")
        self.assertEqual(r_nlp.status, 200)
        nlp_bundle = await r_nlp.json()
        self.assertEqual(nlp_bundle["course_id"], "csc5051")
        self.assertEqual(len(nlp_bundle["slides"]), 12)
        self.assertTrue(nlp_bundle["slides"][0]["image_url"].startswith("data:image/svg+xml"))

        r_nlp_aud = await self.client.get("/api/demo/audio?course=csc5051")
        self.assertEqual(r_nlp_aud.status, 200)

        r_aud = await self.client.get("/api/demo/audio")
        self.assertEqual(r_aud.status, 200)
        aud_bytes = await r_aud.read()
        self.assertGreater(len(aud_bytes), 500000)

        r_tr = await self.client.post(
            "/api/slides/translate",
            json={"title_en": "K-Means Clustering", "bullets_en": ["Minimize WCSS across centroids."]},
        )
        self.assertEqual(r_tr.status, 200)
        tr = await r_tr.json()
        self.assertEqual(tr["mode"], "missing_key")
        self.assertTrue(len(tr["bullets_zh"]) == 1)

        # Round 3: 快速查词 fast_only 与 AI 总纲离线兜底接口测试
        r_fast = await self.client.post(
            "/api/lookup",
            json={
                "word": "Apriori",
                "fast_only": True,
                "sentence_en": "We apply Apriori pruning.",
                "slide_card": {"title": "Association Rules", "glossary": {"Apriori": "先验算法"}, "bullets": ["Apriori property"]},
            },
        )
        self.assertEqual(r_fast.status, 200)
        fast_d = await r_fast.json()
        self.assertTrue(fast_d["found_in_dict"])

        # 验证 /api/dict/core 前端 0ms 极速包与 77 万 SQLite 兜底查询
        r_core = await self.client.get("/api/dict/core")
        self.assertEqual(r_core.status, 200)
        core_d = await r_core.json()
        self.assertGreater(core_d.get("count", 0), 20000)
        self.assertIn("significant", core_d.get("w", {}))

        r_ec = await self.client.post(
            "/api/lookup",
            json={"word": "matrices", "fast_only": True, "sentence_en": "Multiply two sparse matrices."},
        )
        self.assertEqual(r_ec.status, 200)
        ec_d = await r_ec.json()
        if (ROOT / "data" / "ecdict.db").exists():
            self.assertTrue(ec_d["found_in_dict"])
            self.assertEqual(ec_d["mode"], "ecdict_sqlite")
            self.assertIn("矩阵", ec_d["zh_meaning"])
            self.assertTrue(ec_d.get("phonetic"))
        else:
            # 未构建可选 68.8 MB ECDICT 时，接口必须诚实返回 offline_fallback，不伪造释义
            self.assertEqual(ec_d["mode"], "offline_fallback")

        r_sum = await self.client.post(
            "/api/summary/preview",
            json={
                "slides": [{"title": "PCA", "glossary": {"PCA": "主成分分析"}, "bullets": ["Maximize variance."]}],
                "segments": [{"start_sec": 2.0, "en_text": "PCA projects features.", "zh_text": "主成分分析投影特征。"}],
                "confusion_marks": [{"timestamp_sec": 2.0, "context_en": "PCA projects features."}],
            },
        )
        self.assertEqual(r_sum.status, 200)
        sum_d = await r_sum.json()
        self.assertEqual(sum_d["mode"], "offline_summary")
        self.assertGreaterEqual(len(sum_d["core_takeaways"]), 1)
        self.assertTrue(any(t["term"] == "PCA" for t in sum_d["key_terms"]))

        r_sum_404 = await self.client.post("/api/sessions/nonexistent_sid/summary", json={})
        self.assertEqual(r_sum_404.status, 404)

        # Module 4: 课程大纲提取 DDL（空输入报错 + 正常离线正则提取）
        r_ddl_bad = await self.client.post("/api/syllabus/extract_ddl", json={"syllabus_text": "   "})
        self.assertEqual(r_ddl_bad.status, 400)
        r_ddl = await self.client.post(
            "/api/syllabus/extract_ddl",
            json={"syllabus_text": "Final Poster: 2026-12-17 17:00 (10%)\nFinal Report: 2026-12-25 23:59"},
        )
        self.assertEqual(r_ddl.status, 200)
        ddl_d = await r_ddl.json()
        self.assertEqual(ddl_d["mode"], "offline_regex")
        self.assertEqual(len(ddl_d["items"]), 2)


if __name__ == "__main__":
    unittest.main()
