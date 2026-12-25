"""v59 Web 端五项修复回归测试：多格式导出、逐句标记撤销与放弃录音退还冻结。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from lecturelens.server import APP_BILLING_KEY, APP_STORAGE_KEY, create_app


class WebFixesV59Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        env_path = tmp_path / ".env"
        env_path.write_text("ENFORCE_AUTH=0\n", encoding="utf-8")
        self.app = create_app(db_path=tmp_path / "sona.db", env_file=env_path)
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        self._tmp.cleanup()

    async def _login_test_user(self, email: str = "tester@cuhk.edu.cn") -> tuple[str, dict]:
        resp = await self.client.post("/api/auth/send-otp", json={"email": email})
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        code = data["dev_otp_hint"]
        resp2 = await self.client.post("/api/auth/verify-otp", json={"email": email, "code": code})
        self.assertEqual(resp2.status, 200)
        v = await resp2.json()
        return v["token"], v["user"]

    async def test_export_formats_md_doc_pdf_for_session_and_doc(self) -> None:
        storage = self.app[APP_STORAGE_KEY]
        sid = storage.create_session(title="Week 8 GRPO", provider="mock", ab_variant="B", user_tag="u1")
        storage.upsert_subtitle_event(
            sid,
            timestamp_sec=3.0,
            payload={
                "seg_id": 1,
                "start_sec": 3.0,
                "end_sec": 8.0,
                "en_text": "Group relative policy optimization removes the critic network.",
                "zh_text": "组相对策略优化移除了评论家网络。",
                "is_final": True,
            },
        )
        for fmt, expected_ct, marker in [
            ("md", "text/markdown", "组相对策略优化移除了评论家网络"),
            ("doc", "application/msword", "xmlns:w=\"urn:schemas-microsoft-com:office:word\""),
            ("pdf", "text/html", "window.print()"),
        ]:
            resp = await self.client.get(f"/api/sessions/{sid}/export?format={fmt}")
            self.assertEqual(resp.status, 200)
            self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))
            body = await resp.text()
            self.assertIn(marker, body)

        doc_det = storage.create_document(
            title="Lecture12",
            doc_type="pdf_rendered",
            pages=[{"page_num": 1, "title_en": "Intro", "raw_text": "Hello GRPO"}],
            user_id="",
            user_tag="u1",
            kind="courseware",
        )
        did = doc_det["document"]["doc_id"]
        for fmt, expected_ct in [("md", "text/markdown"), ("doc", "application/msword"), ("pdf", "text/html")]:
            resp = await self.client.get(f"/api/docs/{did}/export?format={fmt}")
            self.assertEqual(resp.status, 200)
            self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))

    async def test_ws_mark_unmark_and_discard_refunds_hold(self) -> None:
        token, user = await self._login_test_user("discard@cuhk.edu.cn")
        start_balance = float(user["balance_points"])

        async with self.client.ws_connect("/ws/session") as ws:
            await ws.send_json({
                "action": "start",
                "provider": "mock",
                "auth_token": token,
                "title": "Draft To Discard",
            })
            started = await ws.receive_json(timeout=5)
            self.assertEqual(started["type"], "started")
            sid = started["session_id"]

            # 1) 绑定特定 seg_id 标记并随后通过 WS unmark_confusion 撤销
            await ws.send_json({
                "action": "mark_confusion",
                "mark_id": "mark_seg_42",
                "anchor_sec": 12.0,
                "window_start": 4.0,
                "window_end": 14.0,
                "bound_seg_id": 42,
                "context_en": "Test sentence",
                "context_zh": "测试句子",
            })
            marked = await ws.receive_json(timeout=5)
            self.assertEqual(marked["type"], "confusion_marked")
            self.assertEqual(marked["mark"]["bound_seg_id"], 42)

            await ws.send_json({"action": "unmark_confusion", "mark_id": "mark_seg_42"})
            unmarked = await ws.receive_json(timeout=5)
            self.assertEqual(unmarked["type"], "confusion_unmarked")
            self.assertEqual(unmarked["mark_id"], "mark_seg_42")

            # 2) 放弃本次录音：应退还全部冻结点数并删除未保存草稿
            await ws.send_json({"action": "discard", "run_id": started["run_id"]})
            discarded = await ws.receive_json(timeout=5)
            self.assertEqual(discarded["type"], "session_discarded")
            self.assertAlmostEqual(float(discarded["wallet"]["available_points"]), start_balance, places=2)
            self.assertAlmostEqual(float(discarded["wallet"]["held_points"]), 0.0, places=2)

        # 草稿会话已彻底删除，不留空记录
        det = self.app[APP_STORAGE_KEY].get_session_detail(sid)
        self.assertIsNone(det)

    async def test_extract_json_object_repairs_latex_backslashes(self) -> None:
        from lecturelens.slide_parser import extract_json_object

        raw_llm = (
            '```json\n'
            '{"title_zh": "趋势估计\\n时间序列", '
            '"latex_single": "Y_t, t = 1, \\cdots, T; \\frac{1}{T}\\sum_{t=1}^T \\beta_t \\theta_t + \\rho \\nabla \\upsilon", '
            '"latex_double": "Y_t, t = 1, \\\\cdots, T", '
            '"unicode": "\\u4e2d\\u6587", '
            '"quoted": "say \\"hi\\""}\n'
            '```'
        )
        parsed = extract_json_object(raw_llm)
        self.assertEqual(parsed["title_zh"], "趋势估计\n时间序列")
        self.assertEqual(
            parsed["latex_single"],
            r"Y_t, t = 1, \cdots, T; \frac{1}{T}\sum_{t=1}^T \beta_t \theta_t + \rho \nabla \upsilon",
        )
        self.assertEqual(parsed["latex_double"], r"Y_t, t = 1, \cdots, T")
        self.assertEqual(parsed["unicode"], "中文")
        self.assertEqual(parsed["quoted"], 'say "hi"')


if __name__ == "__main__":
    unittest.main()
