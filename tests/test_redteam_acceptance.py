"""LectureLens v5.1 GPT 红队魔鬼验收自动化测试集（Cases 01 / 02 / 03 / 05-06 / 12）。"""

from __future__ import annotations

import asyncio
import base64
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.billing import MILLI_PER_POINT, BillingManager  # noqa: E402
from lecturelens.providers import BaseStreamProvider  # noqa: E402
from lecturelens.server import APP_ACTIVE_SESSIONS_KEY, APP_BILLING_KEY, APP_STORAGE_KEY, create_app  # noqa: E402


class _DeterministicDrillProvider(BaseStreamProvider):
    """可控延迟字幕测试引擎：先发 t=10..13s 句，滞后再发 t=18..22s 关键否定句。"""

    provider_name = "demo_sync"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._bytes_total = 0
        self._sent_early = False
        self._sent_late = False

    async def start(self) -> None:
        return None

    async def send_audio(self, pcm_chunk: bytes) -> None:
        self._bytes_total += len(pcm_chunk)
        sec = self.current_audio_sec()
        if 14.0 <= sec < 16.0 and not self._sent_early:
            self._sent_early = True
            await self.emit({"type": "subtitle", "language": "EN", "text": "Earlier definition holds on open sets.", "seconds": 12.0, "final": True})
            await self.emit({"type": "subtitle", "language": "ZH", "text": "前面的定义在开集上成立。", "seconds": 12.5, "final": True})
        if sec >= 24.0 and not self._sent_late:
            self._sent_late = True
            await self.emit({"type": "subtitle", "language": "EN", "text": "Continuity is necessary, but not sufficient, for differentiability.", "seconds": 19.5, "final": True})
            await self.emit({"type": "subtitle", "language": "ZH", "text": "连续性是可微的必要条件，但非充分条件。", "seconds": 21.0, "final": True})

    async def finish(self) -> dict:
        return {"provider": self.provider_name, "estimated_cost_cny": 0.0}


def _sample_docx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body>
                <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>1. Convexity &amp; Gradients</w:t></w:r></w:p>
                <w:p><w:r><w:t>First-order optimality condition requires zero gradient.</w:t></w:r></w:p>
              </w:body>
            </w:document>""",
        )
    return buf.getvalue()


class RedTeamAcceptanceTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        env_path = Path(self._tmp.name) / "rt.env"
        env_path.write_text("BILLING_ENFORCE_AUTH=1\nADMIN_SECRET=rt_adm\n", encoding="utf-8")
        return create_app(
            db_path=Path(self._tmp.name) / "redteam.db",
            decks_path=ROOT / "data" / "slides" / "csc5051_decks.json",
            env_file=env_path,
        )

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def _login_with_exact_points(self, email: str, target_points: float) -> tuple[str, str]:
        r1 = await self.client.post("/api/auth/send-otp", json={"email": email})
        otp = (await r1.json())["dev_otp_hint"]
        r2 = await self.client.post("/api/auth/verify-otp", json={"email": email, "code": otp})
        d2 = await r2.json()
        tok, uid = d2["token"], d2["user"]["user_id"]
        bm: BillingManager = self.app[APP_BILLING_KEY]
        cur_mp = bm.get_user(uid)["balance_mp"]
        target_mp = int(round(target_points * MILLI_PER_POINT))
        if cur_mp > target_mp:
            hold = bm.reserve_points(uid, scene="test_trim", hold_mp=cur_mp - target_mp)
            bm.settle_reservation(hold["req_id"], actual_mp=cur_mp - target_mp, kind="test", title="trim")
        return tok, uid

    async def test_case01_four_minute_fault_drill(self) -> None:
        """验收 01：3 点起步 -> 15s 在线 -> 断网10s+盲标 -> 重连去重补传 -> 暂停 -> 双击结束 -> 总结失败不丢笔记。"""
        tok, uid = await self._login_with_exact_points("drill01@cuhk.edu.cn", 3.0)
        bm: BillingManager = self.app[APP_BILLING_KEY]
        headers = {"Authorization": f"Bearer {tok}"}

        def _fake_factory(name: str, **kwargs):
            return _DeterministicDrillProvider(**kwargs)

        with patch("lecturelens.server.create_provider", side_effect=_fake_factory):
            ws = await self.client.ws_connect("/ws/session")
            await ws.send_json({
                "action": "start",
                "provider": "demo_sync",
                "auth_token": tok,
                "run_id": "run_drill_01",
                "allow_reconnect": True,
            })
            started = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
            self.assertEqual(started["type"], "started")
            sid = started["session_id"]
            # 3 点全冻后 available=0，但 held=3.0，playable_seconds 必须为 60s 而非误触发耗尽
            self.assertEqual(started["balance_points"], 0.0)
            self.assertEqual(started["wallet"]["held_points"], 3.0)
            self.assertEqual(started["wallet"]["playable_seconds"], 60)

            # 在线推流 15 秒（每包 1 秒 = 16000 样本）
            pcm_1s = base64.b64encode(b"\x00\x00" * 16000).decode("ascii")
            for seq in range(1, 16):
                await ws.send_json({
                    "action": "audio_chunk",
                    "seq": seq,
                    "start_sample": (seq - 1) * 16000,
                    "sample_count": 16000,
                    "pcm_b64": pcm_1s,
                })
                ack = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
                while ack["type"] != "chunk_ack":
                    ack = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
                self.assertFalse(ack["duplicate"])

            # 模拟断网（断开 WS），断网第 20 秒点击「标记刚才」（此时 18..22s 字幕尚未到来！）
            await ws.close()

            # 重连同一 run_id，绝不重扣启动门槛
            ws2 = await self.client.ws_connect("/ws/session")
            await ws2.send_json({
                "action": "start",
                "provider": "demo_sync",
                "auth_token": tok,
                "resume_session_id": sid,
                "run_id": "run_drill_01",
                "allow_reconnect": True,
            })
            started2 = await asyncio.wait_for(ws2.receive_json(), timeout=5.0)
            self.assertTrue(started2["reconnected"])
            self.assertEqual(started2["session_id"], sid)

            # 断网期间于 t=20s 落下的盲标落库，随后补传 16..25 秒（共 10 秒）
            await ws2.send_json({"action": "mark_confusion", "mark_id": "conf_blind_20", "anchor_sec": 20.0})
            for seq in range(16, 26):
                await ws2.send_json({
                    "action": "audio_chunk",
                    "seq": seq,
                    "start_sample": (seq - 1) * 16000,
                    "sample_count": 16000,
                    "pcm_b64": pcm_1s,
                })

            # 故意重复重放第 16..25 秒同一批包，必须全部判重计 0
            for seq in range(16, 26):
                await ws2.send_json({
                    "action": "audio_chunk",
                    "seq": seq,
                    "start_sample": (seq - 1) * 16000,
                    "sample_count": 16000,
                    "pcm_b64": pcm_1s,
                })

            await ws2.send_json({"action": "pause"})
            # 连续两次点击结束（幂等校验）
            await ws2.send_json({"action": "stop", "run_id": "run_drill_01"})
            saved1 = None
            while True:
                msg = await asyncio.wait_for(ws2.receive_json(), timeout=5.0)
                if msg["type"] == "session_saved":
                    saved1 = msg
                    break

            await ws2.send_json({"action": "stop", "run_id": "run_drill_01"})
            saved2 = await asyncio.wait_for(ws2.receive_json(), timeout=5.0)
            await ws2.close()

        assert saved1 is not None
        self.assertEqual(saved2["type"], "session_saved")
        self.assertTrue(saved2.get("idempotent"))
        self.assertEqual(saved1["duration_sec"], 25.0)
        self.assertEqual(saved1["billing"]["charged_points"], 1.25)
        self.assertEqual(bm.get_user(uid)["balance_points"], 1.75)
        self.assertEqual(bm.get_user(uid)["held_points"], 0.0)

        # 验证只有 1 条历史记录且盲标精准命中「必要但非充分」句
        r_list = await self.client.get("/api/sessions", headers=headers)
        sessions = (await r_list.json())["sessions"]
        self.assertEqual(len(sessions), 1)

        r_det = await self.client.get(f"/api/sessions/{sid}")
        det = await r_det.json()
        marks = det["confusion_marks"]
        self.assertEqual(len(marks), 1)
        self.assertIn("not sufficient", marks[0]["context_en"])

        # 模拟 AI 总结接口异常 502，笔记查看与导出必须依然完全可用
        with patch("lecturelens.server.summarize_session_with_llm", side_effect=RuntimeError("LLM 500 error")):
            r_sum = await self.client.post(f"/api/sessions/{sid}/summary", json={})
            self.assertEqual(r_sum.status, 502)

        r_exp = await self.client.get(f"/api/sessions/{sid}/export?format=md")
        self.assertEqual(r_exp.status, 200)
        self.assertIn("not sufficient", await r_exp.text())

    async def test_case03_three_concurrent_page_translations(self) -> None:
        """验收 03：同一未译页同时触发 3 路翻译，仅调 1 次模型、净扣 1 点。"""
        tok, uid = await self._login_with_exact_points("doc_race@cuhk.edu.cn", 10.0)
        bm: BillingManager = self.app[APP_BILLING_KEY]
        headers = {"Authorization": f"Bearer {tok}"}

        r_up = await self.client.post(
            "/api/docs/upload",
            json={"filename": "convex.docx", "file_base64": base64.b64encode(_sample_docx_bytes()).decode("ascii")},
            headers=headers,
        )
        self.assertEqual(r_up.status, 200)
        did = (await r_up.json())["document"]["doc_id"]
        # 上传只解析不扣费
        self.assertEqual(bm.get_user(uid)["balance_points"], 10.0)

        llm_calls = 0

        async def _slow_reflow(**kwargs):
            nonlocal llm_calls
            llm_calls += 1
            await asyncio.sleep(0.12)
            return {
                "title_en": "1. Convexity & Gradients",
                "title_zh": "凸性与梯度一阶最优条件",
                "summary_zh": "光滑无约束凸函数极小值点满足梯度为零。",
                "blocks": [{"type": "prose", "title_zh": "核心", "items": [{"en": "Zero gradient", "zh": "零梯度"}]}],
                "hot_words": ["Convexity"],
                "glossary": {"Convexity": "凸性"},
                "mode": "mock_test",
            }

        with patch("lecturelens.server.reflow_slide_content", side_effect=_slow_reflow):
            res_list = await asyncio.gather(
                self.client.post(f"/api/docs/{did}/pages/1/translate", json={}, headers=headers),
                self.client.post(f"/api/docs/{did}/pages/1/translate", json={}, headers=headers),
                self.client.post(f"/api/docs/{did}/translate", json={"page_nums": [1]}, headers=headers),
            )

        for r in res_list:
            self.assertEqual(r.status, 200)
        self.assertEqual(llm_calls, 1)
        self.assertEqual(bm.get_user(uid)["balance_points"], 9.0)

    async def test_case02_05_06_marks_batch_delete_and_no_resurrection(self) -> None:
        """验收 02 / 05-06：回放态幂等增删标记 + 活动课保护批删 + 迟到写入绝不复活已删课堂。"""
        storage = self.app[APP_STORAGE_KEY]
        sid_a = storage.create_session(title="Live Class A")
        sid_b = storage.create_session(title="Old Class B")
        storage.upsert_subtitle_event(
            sid_b,
            timestamp_sec=5.0,
            payload={"seg_id": 1, "start_sec": 4.0, "end_sec": 9.0, "en_text": "Eigenvalues matter.", "zh_text": "特征值很关键。", "en_final": True, "zh_final": True},
        )

        # 回放态幂等增删标记
        r_m1 = await self.client.put(f"/api/sessions/{sid_b}/marks/m_fixed", json={"anchor_sec": 7.0})
        r_m2 = await self.client.put(f"/api/sessions/{sid_b}/marks/m_fixed", json={"anchor_sec": 7.0})
        self.assertEqual(r_m1.status, 200)
        self.assertEqual(r_m2.status, 200)
        det_b = await (await self.client.get(f"/api/sessions/{sid_b}")).json()
        self.assertEqual(len(det_b["confusion_marks"]), 1)
        self.assertEqual(det_b["confusion_marks"][0]["context_en"], "Eigenvalues matter.")

        r_d1 = await self.client.delete(f"/api/sessions/{sid_b}/marks/m_fixed")
        r_d2 = await self.client.delete(f"/api/sessions/{sid_b}/marks/m_fixed")
        self.assertEqual(r_d1.status, 200)
        self.assertEqual(r_d2.status, 200)
        det_b2 = await (await self.client.get(f"/api/sessions/{sid_b}")).json()
        self.assertEqual(len(det_b2["confusion_marks"]), 0)

        # 标记 sid_a 为活跃录制课，批删 [sid_a, sid_b, missing]
        self.app[APP_ACTIVE_SESSIONS_KEY][sid_a] = {"run_id": "run_live_a", "user_id": ""}
        r_bd = await self.client.post("/api/sessions/batch-delete", json={"session_ids": [sid_a, sid_b, "lec_missing"]})
        self.assertEqual(r_bd.status, 200)
        res_map = {x["id"]: x["status"] for x in (await r_bd.json())["results"]}
        self.assertEqual(res_map[sid_a], "conflict_active")
        self.assertEqual(res_map[sid_b], "deleted")
        self.assertEqual(res_map["lec_missing"], "not_found")

        # 迟到的 AI 总结与事件回写绝不能复活 sid_b
        self.assertFalse(storage.save_session_summary(sid_b, {"core_takeaways": ["should not exist"]}))
        self.assertEqual(storage.append_event(sid_b, kind="subtitle", timestamp_sec=10.0, payload={"en_text": "ghost"}), 0)
        self.assertEqual((await self.client.get(f"/api/sessions/{sid_b}")).status, 404)
        self.assertEqual((await self.client.get(f"/api/sessions/{sid_a}")).status, 200)

    async def test_case12_held_isolation_and_16pt_rolling_settlement(self) -> None:
        """验收 12：15 点全冻结时不可挪用于拍照精译；16 点听 301 秒精确结余 0.95 点。"""
        tok_a, uid_a = await self._login_with_exact_points("hold15@cuhk.edu.cn", 15.0)
        bm: BillingManager = self.app[APP_BILLING_KEY]
        res_a = bm.reserve_points(uid_a, scene="live_audio", hold_mp=15000, min_hold_mp=3000)
        self.assertEqual(res_a["balance_points"], 0.0)
        r_photo = await self.client.post(
            "/api/photos/translate",
            json={"raw_text": "Bayes rule"},
            headers={"Authorization": f"Bearer {tok_a}"},
        )
        self.assertEqual(r_photo.status, 402)
        bm.refund_reservation(res_a["req_id"], reason="cleanup")

        _, uid_b = await self._login_with_exact_points("roll16@cuhk.edu.cn", 16.0)
        r1 = bm.reserve_points(uid_b, scene="live_audio", hold_mp=15000, min_hold_mp=3000)
        ext = bm.extend_reservation(r1["req_id"], 15000)
        self.assertTrue(ext["ok"])
        self.assertEqual(ext["hold_mp"], 16000)
        settled = bm.settle_reservation(r1["req_id"], actual_mp=301 * 50, kind="consume_audio", title="301s test")
        self.assertEqual(settled["charged_points"], 15.05)
        self.assertEqual(settled["balance_points"], 0.95)


if __name__ == "__main__":
    unittest.main()
