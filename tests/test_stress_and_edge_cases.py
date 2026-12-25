"""三人组会并发会话压力与畸形边界集成测试。

模拟下午三人（zanggao / yvonne / always_k）同时连接 LectureLens 服务进行听课推流、
切页、标卡顿、写批注、查词与提取 DDL，验证 SQLite WAL 零锁死与会话严格隔离。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.server import create_app  # noqa: E402


class MultiClientConcurrencyAndBoundaryTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        return create_app(
            db_path=Path(self._tmp.name) / "stress_test.db",
            decks_path=ROOT / "data" / "slides" / "csc5051_decks.json",
            env_file=Path(self._tmp.name) / "empty.env",
        )

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def _run_student_flow(self, user_tag: str, slide_id: str, note_text: str) -> str:
        ws = await self.client.ws_connect("/ws/session")
        await ws.send_json(
            {
                "action": "start",
                "provider": "mock",
                "ab_variant": "B",
                "user_tag": user_tag,
                "slide_id": slide_id,
                "audio_offset_sec": 12.0,
            }
        )
        started = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
        self.assertEqual(started["type"], "started")
        sid = started["session_id"]

        await ws.send_json({"action": "seek_offset", "offset_sec": 25.0})
        await ws.send_json({"action": "replay_sample", "sample_id": "sample36", "speed": 60.0})

        conf_sent = False
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), timeout=10.0)
            if msg["type"] == "error":
                self.fail(f"{user_tag} 会话意外报错: {msg}")
            elif msg["type"] == "subtitle" and not conf_sent:
                conf_sent = True
                await ws.send_json({"action": "mark_confusion", "timestamp_sec": 26.5})
            elif msg["type"] == "session_saved":
                break
        await ws.close()

        r_note = await self.client.post(
            f"/api/sessions/{sid}/note",
            json={"seg_id": 1, "note": note_text},
        )
        self.assertEqual(r_note.status, 200)
        return sid

    async def test_three_students_concurrent_sessions_isolated(self) -> None:
        sids = await asyncio.gather(
            self._run_student_flow("zanggao", "lec04_s01", "组长重点批注A"),
            self._run_student_flow("yvonne", "lec06_s01", "Yvonne 重点批注B"),
            self._run_student_flow("always_k", "lec11_s02", "always_k 重点批注C"),
        )
        self.assertEqual(len(set(sids)), 3)

        # 验证 3 位成员的数据在 SQLite 中零串台
        for sid, expected_note in zip(sids, ("组长重点批注A", "Yvonne 重点批注B", "always_k 重点批注C")):
            r_exp = await self.client.get(f"/api/sessions/{sid}/export?format=md")
            self.assertEqual(r_exp.status, 200)
            md = await r_exp.text()
            self.assertIn(expected_note, md)

        # 并发 HTTP 读/算请求压测
        reqs = await asyncio.gather(
            self.client.post("/api/lookup", json={"word": "PagedAttention", "fast_only": True}),
            self.client.post("/api/syllabus/extract_ddl", json={"syllabus_text": "Poster: 2026-12-17 17:00"}),
            self.client.get("/api/stats/track-h"),
            self.client.get("/api/sessions"),
        )
        for resp in reqs:
            self.assertEqual(resp.status, 200)
        stats = await reqs[2].json()
        self.assertEqual(stats["total_sessions"], 3)
        self.assertEqual(stats["unique_users"], 3)

    async def test_malformed_http_and_ws_requests_fail_loudly(self) -> None:
        r_bad_json = await self.client.post("/api/lookup", data="not-json", headers={"Content-Type": "application/json"})
        self.assertEqual(r_bad_json.status, 400)
        r_empty_word = await self.client.post("/api/lookup", json={"word": "   "})
        self.assertEqual(r_empty_word.status, 400)
        r_missing_sess = await self.client.post("/api/sessions/does_not_exist/note", json={"seg_id": 1, "note": "hi"})
        self.assertEqual(r_missing_sess.status, 404)

        ws = await self.client.ws_connect("/ws/session")
        await ws.send_str("{broken json")
        err_msg = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
        self.assertEqual(err_msg["type"], "error")
        await ws.close()


if __name__ == "__main__":
    unittest.main()
