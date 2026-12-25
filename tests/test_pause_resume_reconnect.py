"""暂停后续录自动重建上游流式引擎 & 暂停态直接结束结算专项测试。"""

from __future__ import annotations

import base64
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.providers import BaseStreamProvider  # noqa: E402
from lecturelens.server import create_app  # noqa: E402


class _FakeCloudSaucProvider(BaseStreamProvider):
    """模拟火山 SAUC 2.0 流式引擎：记录实例化次数、偏移继承、收尾与暂停后重连。"""

    provider_name = "volc_sauc"
    instances: list["_FakeCloudSaucProvider"] = []

    def __init__(self, **kwargs):
        kwargs.pop("app_id", None)
        kwargs.pop("resource_id", None)
        super().__init__(**kwargs)
        self.started = False
        self.finished = False
        self.closed = False
        self.received_bytes = 0
        self.initial_offset = 0.0
        self._bytes_total = 0
        _FakeCloudSaucProvider.instances.append(self)

    def set_audio_offset(self, offset_sec: float) -> None:
        super().set_audio_offset(offset_sec)
        self.initial_offset = float(offset_sec)

    async def start(self) -> None:
        self.started = True

    async def send_audio(self, pcm_chunk: bytes) -> None:
        if self.closed:
            raise RuntimeError("sending to closed upstream socket")
        self.received_bytes += len(pcm_chunk)
        self._bytes_total += len(pcm_chunk)
        idx = len(_FakeCloudSaucProvider.instances)
        await self.emit(
            {
                "type": "subtitle",
                "language": "EN",
                "text": f"Chunk from provider #{idx}",
                "seconds": round(self.current_audio_sec(), 2),
                "final": True,
            }
        )

    async def finish(self) -> dict:
        self.finished = True
        return {"provider": self.provider_name, "estimated_cost_cny": 0.0}

    async def close(self) -> None:
        self.closed = True


class PauseResumeReconnectTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        env_path = Path(self._tmp.name) / "pr.env"
        env_path.write_text("BILLING_ENFORCE_AUTH=0\nVOLC_SPEECH_API_KEY=dummy_key\n", encoding="utf-8")
        return create_app(
            db_path=Path(self._tmp.name) / "pause_resume.db",
            decks_path=ROOT / "data" / "slides" / "csc5051_decks.json",
            env_file=env_path,
        )

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def test_pause_closes_and_resume_rebuilds_cloud_provider_then_stop_while_paused(self):
        _FakeCloudSaucProvider.instances.clear()
        pcm_1s = base64.b64encode(b"\x00\x00" * 16000).decode("ascii")

        def _fake_create(name, **kwargs):
            return _FakeCloudSaucProvider(**kwargs)

        with patch("lecturelens.server.create_provider", side_effect=_fake_create):
            async with self.client.ws_connect("/ws/session") as ws:
                await ws.send_json({"action": "start", "provider": "volc_sauc", "run_id": "run_pr_1"})
                started = await ws.receive_json()
                self.assertEqual(started["type"], "started")
                self.assertEqual(len(_FakeCloudSaucProvider.instances), 1)

                # 1) 暂停前发 1 秒音频
                await ws.send_json({"action": "audio_chunk", "seq": 1, "start_sample": 0, "sample_count": 16000, "pcm_b64": pcm_1s})
                seen_sub_1 = False
                for _ in range(4):
                    ev = await ws.receive_json()
                    if ev["type"] == "subtitle" and "#1" in ev["segment"]["en_text"]:
                        seen_sub_1 = True
                    if ev["type"] == "chunk_ack":
                        break
                self.assertTrue(seen_sub_1)

                # 2) 暂停：应优雅关闭第一个上游实例，防止火山静音超时
                await ws.send_json({"action": "pause"})
                paused_ev = await ws.receive_json()
                self.assertEqual(paused_ev["type"], "paused")
                p1 = _FakeCloudSaucProvider.instances[0]
                self.assertTrue(p1.finished and p1.closed)

                # 3) 恢复：应自动重建第二个上游实例并继承 >=1.0s 偏移
                await ws.send_json({"action": "resume"})
                resumed_ev = await ws.receive_json()
                self.assertEqual(resumed_ev["type"], "resumed")
                self.assertEqual(len(_FakeCloudSaucProvider.instances), 2)
                p2 = _FakeCloudSaucProvider.instances[1]
                self.assertTrue(p2.started and not p2.closed)
                self.assertGreaterEqual(p2.initial_offset, 1.0)

                # 4) 恢复后再发 1 秒音频，应由新实例正常出字
                await ws.send_json({"action": "audio_chunk", "seq": 2, "start_sample": 16000, "sample_count": 16000, "pcm_b64": pcm_1s})
                seen_sub_2 = False
                for _ in range(4):
                    ev = await ws.receive_json()
                    if ev["type"] == "subtitle" and "#2" in ev["segment"]["en_text"]:
                        seen_sub_2 = True
                    if ev["type"] == "chunk_ack":
                        break
                self.assertTrue(seen_sub_2)
                self.assertEqual(p2.received_bytes, 32000)

                # 5) 再次暂停后直接点结束：即使上游已挂起也能正常结算并发送 session_saved
                await ws.send_json({"action": "pause"})
                paused_ev2 = await ws.receive_json()
                self.assertEqual(paused_ev2["type"], "paused")
                await ws.send_json({"action": "stop", "run_id": "run_pr_1"})
                saved_ev = await ws.receive_json()
                self.assertEqual(saved_ev["type"], "session_saved")
                self.assertAlmostEqual(float(saved_ev["effective_sec"]), 2.0, delta=0.1)


if __name__ == "__main__":
    unittest.main()
