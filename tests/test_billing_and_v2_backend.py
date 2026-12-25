"""LectureLens v2 商业化、高并发钱包锁、多格式课件与自然段合并全链路测试套件。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.billing import (  # noqa: E402
    MILLI_PER_POINT,
    BillingManager,
    BillingValidationError,
    InsufficientPointsError,
    RateLimitError,
    amount_cny_to_points,
    compute_afdian_sign,
)
from lecturelens.core import TranscriptStateMachine  # noqa: E402
from lecturelens.doc_parser import parse_document_bytes  # noqa: E402
from lecturelens.server import APP_BILLING_KEY, create_app  # noqa: E402


def _build_sample_pptx_bytes() -> bytes:
    """在内存中构造含标题、要点、原生表格与备注的真实结构 `.pptx` 压缩包。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "ppt/presentation.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
            <p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
              <p:sldIdLst>
                <p:sldId id="256" r:id="rId1"/>
              </p:sldIdLst>
            </p:presentation>""",
        )
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            """<?xml version="1.0" encoding="UTF-8"?>
            <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
              <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>
            </Relationships>""",
        )
        zf.writestr(
            "ppt/slides/slide1.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
            <p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                   xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <p:cSld>
                <p:spTree>
                  <p:sp>
                    <p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>
                    <p:txBody><a:p><a:r><a:t>GRPO vs PPO Memory Trade-off</a:t></a:r></a:p></p:txBody>
                  </p:sp>
                  <p:sp>
                    <p:nvSpPr><p:cNvPr id="3" name="Content"/><p:cNvSpPr/><p:nvPr><p:ph idx="1"/></p:nvPr></p:nvSpPr>
                    <p:txBody>
                      <a:p><a:r><a:t>Eliminate Critic network to save GPU HBM.</a:t></a:r></a:p>
                      <a:p><a:r><a:t>Use group-relative normalized advantage.</a:t></a:r></a:p>
                    </p:txBody>
                  </p:sp>
                  <a:tbl>
                    <a:tr>
                      <a:tc><a:txBody><a:p><a:r><a:t>Method</a:t></a:r></a:p></a:txBody></a:tc>
                      <a:tc><a:txBody><a:p><a:r><a:t>HBM</a:t></a:r></a:p></a:txBody></a:tc>
                    </a:tr>
                    <a:tr>
                      <a:tc><a:txBody><a:p><a:r><a:t>PPO-7B</a:t></a:r></a:p></a:txBody></a:tc>
                      <a:tc><a:txBody><a:p><a:r><a:t>112 GB</a:t></a:r></a:p></a:txBody></a:tc>
                    </a:tr>
                    <a:tr>
                      <a:tc><a:txBody><a:p><a:r><a:t>GRPO-7B</a:t></a:r></a:p></a:txBody></a:tc>
                      <a:tc><a:txBody><a:p><a:r><a:t>62 GB</a:t></a:r></a:p></a:txBody></a:tc>
                    </a:tr>
                  </a:tbl>
                </p:spTree>
              </p:cSld>
            </p:sld>""",
        )
    return buf.getvalue()


def _build_sample_docx_bytes() -> bytes:
    """在内存中构造含多标题与分页的真实 `.docx` Word 讲义。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body>
                <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>1. FlashAttention Basics</w:t></w:r></w:p>
                <w:p><w:r><w:t>Tiles QKV blocks inside SRAM to cut HBM traffic.</w:t></w:r></w:p>
                <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>2. PagedAttention KV Cache</w:t></w:r></w:p>
                <w:p><w:r><w:t>Eliminates contiguous memory fragmentation in vLLM.</w:t></w:r></w:p>
              </w:body>
            </w:document>""",
        )
    return buf.getvalue()


class BillingCoreAndParserTests(unittest.TestCase):
    def test_paragraph_merging_and_split_conditions(self) -> None:
        sm = TranscriptStateMachine(merge_paragraphs=True, paragraph_pause_sec=1.5, max_paragraph_words=20)
        sm.set_active_slide("slide_1")

        # 句 1：t=1.0 定稿
        s1 = sm.apply_event("EN", "Today we discuss FlashAttention.", 1.0, final=True)
        sm.apply_event("ZH", "今天我们讨论闪存注意力。", 1.3, final=True)
        self.assertIsNotNone(s1)
        assert s1 is not None

        # 句 2：仅停顿 0.8s，且词数未超上限，未换页/未换人 -> 必须合并入同一自然段，且首句中文彻底锁定
        s2_draft = sm.apply_event("EN", "It avoids quadratic HBM reads", 2.1, final=False)
        assert s2_draft is not None
        self.assertEqual(s2_draft.seg_id, s1.seg_id)
        s2 = sm.apply_event("EN", "It avoids quadratic HBM reads.", 2.3, final=True)
        assert s2 is not None
        self.assertEqual(s2.seg_id, s1.seg_id)
        s2_zh_mid = sm.apply_event("ZH", "它避免了平方级", 2.4, final=False)
        assert s2_zh_mid is not None
        self.assertTrue(s2_zh_mid.zh_stable.startswith("今天我们讨论闪存注意力。"))
        sm.apply_event("ZH", "它避免了平方级显存读写。", 2.6, final=True)
        self.assertEqual(len(sm.segments), 1)
        self.assertIn("Today we discuss FlashAttention. It avoids quadratic HBM reads.", sm.segments[0].en_text)

        # 句 3：停顿超过 1.5s（如 t=5.0） -> 必须切开新一自然段
        s3 = sm.apply_event("EN", "Now let us switch to PagedAttention.", 5.0, final=True)
        sm.apply_event("ZH", "现在我们切到分页注意力。", 5.2, final=True)
        assert s3 is not None
        self.assertEqual(len(sm.segments), 2)
        self.assertNotEqual(s3.seg_id, s1.seg_id)

        # 句 4：虽然停顿只有 0.4s，但换了 PPT 页 -> 必须新开自然段方便图文对齐
        sm.set_active_slide("slide_2")
        s4 = sm.apply_event("EN", "On this next slide we show memory.", 5.6, final=True)
        assert s4 is not None
        self.assertEqual(len(sm.segments), 3)

    def test_auth_otp_lockout_and_ip_bonus_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bm = BillingManager(Path(tmp) / "bill.db")
            code = bm.issue_otp("Alice@cuhk.edu.cn", client_ip="10.0.0.8", cooldown_sec=0)
            self.assertEqual(len(code), 6)

            # 连续输错 5 次锁定验证码
            for _ in range(5):
                with self.assertRaises(Exception):
                    bm.verify_otp_and_login("Alice@cuhk.edu.cn", "000000", client_ip="10.0.0.8")
            with self.assertRaises(RateLimitError):
                bm.verify_otp_and_login("Alice@cuhk.edu.cn", code, client_ip="10.0.0.8")

            # 重新获取并登录，首次送 300 点
            code2 = bm.issue_otp("Alice@cuhk.edu.cn", client_ip="10.0.0.8", cooldown_sec=0)
            login1 = bm.verify_otp_and_login("Alice@cuhk.edu.cn", code2, client_ip="10.0.0.8", ip_daily_bonus_cap=2)
            self.assertEqual(login1["bonus_points"], 300.0)
            self.assertEqual(login1["user"]["balance_points"], 300.0)

            # 第 3 个同 IP 新号触发防刷上限（赠送 0 点）
            c_bob = bm.issue_otp("bob@cuhk.edu.cn", client_ip="10.0.0.8", cooldown_sec=0)
            bm.verify_otp_and_login("bob@cuhk.edu.cn", c_bob, client_ip="10.0.0.8", ip_daily_bonus_cap=2)
            c_carol = bm.issue_otp("carol@cuhk.edu.cn", client_ip="10.0.0.8", cooldown_sec=0)
            login3 = bm.verify_otp_and_login("carol@cuhk.edu.cn", c_carol, client_ip="10.0.0.8", ip_daily_bonus_cap=2)
            self.assertEqual(login3["bonus_points"], 0.0)
            self.assertIn("上限", login3["bonus_note"])

    def test_afdian_signature_amount_tamper_and_idempotency(self) -> None:
        self.assertEqual(
            compute_afdian_sign("tok", '{"page":1}', 1700000000, "uid"),
            __import__("hashlib").md5(b'tokparams{"page":1}ts1700000000user_iduid').hexdigest(),
        )
        # 防篡改：选了 tier_20 但实际只付了 5.00 元 -> 严禁给 2200 点，必须按实付 500 点入账
        self.assertEqual(amount_cny_to_points("5.00", "tier_20"), 500)
        self.assertEqual(amount_cny_to_points("12.00", "tier_12"), 1300)
        self.assertEqual(amount_cny_to_points("20.00", "tier_20"), 2200)

        with tempfile.TemporaryDirectory() as tmp:
            bm = BillingManager(Path(tmp) / "bill.db")
            code = bm.issue_otp("pay@cuhk.edu.cn", cooldown_sec=0)
            uid = bm.verify_otp_and_login("pay@cuhk.edu.cn", code)["user"]["user_id"]
            order = bm.create_payment_order(uid, "tier_12")

            # 爱发电首次 Webhook + 重复推送 Webhook 必须幂等（只加 1 次 1300 点 -> 300 + 1300 = 1600）
            res1 = bm.fulfill_afdian_order(
                out_trade_no="AF202612120001",
                total_amount="12.00",
                status=2,
                custom_order_id=order["order_id"],
            )
            self.assertTrue(res1["handled"])
            self.assertFalse(res1["idempotent"])
            self.assertEqual(res1["balance_points"], 1600.0)

            res2 = bm.fulfill_afdian_order(
                out_trade_no="AF202612120001",
                total_amount="12.00",
                status=2,
                custom_order_id=order["order_id"],
            )
            self.assertTrue(res2["idempotent"])
            self.assertEqual(bm.get_user(uid)["balance_points"], 1600.0)

    def test_zero_dependency_pptx_docx_and_honest_pdf_boundary(self) -> None:
        dtype, pages = parse_document_bytes("lec12.pptx", _build_sample_pptx_bytes())
        self.assertEqual(dtype, "pptx")
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["title_en"], "GRPO vs PPO Memory Trade-off")
        self.assertEqual(len(pages[0]["raw_tables"]), 1)
        self.assertEqual(pages[0]["raw_tables"][0]["rows"][1][0], "GRPO-7B")

        dtype2, dpages = parse_document_bytes("notes.docx", _build_sample_docx_bytes())
        self.assertEqual(dtype2, "docx")
        self.assertEqual(len(dpages), 2)
        self.assertEqual(dpages[1]["title_en"], "2. PagedAttention KV Cache")

        # 加密或纯扫描空 PDF 必须显式诚实拒绝
        with self.assertRaises(ValueError):
            parse_document_bytes("locked.pdf", b"%PDF-1.7\n1 0 obj\n<< /Encrypt 2 0 R >>\nendobj")


class ServerV2CommercialAndConcurrencyTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        env_path = Path(self._tmp.name) / "v2.env"
        env_path.write_text(
            "BILLING_ENFORCE_AUTH=1\nAFDIAN_WEBHOOK_SECRET=sec_wh_test\nADMIN_SECRET=sec_adm_test\n",
            encoding="utf-8",
        )
        return create_app(
            db_path=Path(self._tmp.name) / "srv_v2.db",
            decks_path=ROOT / "data" / "slides" / "csc5051_decks.json",
            env_file=env_path,
        )

    async def test_ws_authenticated_audio_reservation_and_settlement(self) -> None:
        tok, uid = await self._login_helper("ws_user@cuhk.edu.cn")
        bm: BillingManager = self.app[APP_BILLING_KEY]
        self.assertEqual(bm.get_user(uid)["balance_points"], 300.0)

        # 用 demo_sync 测试真计费流程：开播冻结 15 点，跑 1.2s 样音后优雅结算并退回多余冻结点
        ws = await self.client.ws_connect("/ws/session")
        await ws.send_json({"action": "start", "provider": "demo_sync", "auth_token": tok})
        started = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
        self.assertEqual(started["type"], "started")
        self.assertEqual(started["balance_points"], 285.0)

        await ws.send_json({"action": "send_audio_nop"})  # 忽略未知控制帧，推送 1.2 秒静音帧
        chunk = b"\x00\x00" * 1600  # 100ms @ 16kHz
        for _ in range(12):
            await ws.send_bytes(chunk)
        await ws.send_json({"action": "stop"})

        saved = None
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
            if msg["type"] == "session_saved":
                saved = msg
                break
        await ws.close()
        self.assertIsNotNone(saved)
        assert saved is not None
        # 1.2s * 0.05 点/秒 = 0.06 点，余款应准确回到 299.94 点
        self.assertAlmostEqual(saved["billing"]["charged_points"], 0.06, places=2)
        self.assertAlmostEqual(bm.get_user(uid)["balance_points"], 299.94, places=2)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def _login_helper(self, email: str) -> tuple[str, str]:
        r1 = await self.client.post("/api/auth/send-otp", json={"email": email})
        self.assertEqual(r1.status, 200)
        otp = (await r1.json())["dev_otp_hint"]
        r2 = await self.client.post("/api/auth/verify-otp", json={"email": email, "code": otp})
        self.assertEqual(r2.status, 200)
        d2 = await r2.json()
        return d2["token"], d2["user"]["user_id"]

    async def test_concurrent_wallet_race_redeem_and_webhook_e2e(self) -> None:
        # 1. 未登录在强制鉴权模式下调用计费接口应被拦截 401
        r_unauth = await self.client.post("/api/photos/translate", json={"raw_text": "Hello"})
        self.assertEqual(r_unauth.status, 401)

        # 2. 登录领 300 点，并发 10 路争抢扣减测试（先把钱包精确设为 10 点，每次扣 2 点，只能成功 5 次！）
        tok, uid = await self._login_helper("race@cuhk.edu.cn")
        bm: BillingManager = self.app[APP_BILLING_KEY]
        # 通过一次 290 点预扣把余额精确压到 10 点
        hold = bm.reserve_points(uid, scene="test_trim", hold_mp=290 * MILLI_PER_POINT)
        bm.settle_reservation(hold["req_id"], actual_mp=290 * MILLI_PER_POINT, kind="test", title="trim")
        self.assertEqual(bm.get_user(uid)["balance_points"], 10.0)

        async def _try_reserve(i: int) -> bool:
            try:
                res = bm.reserve_points(uid, scene="photo_translate", hold_mp=2 * MILLI_PER_POINT)
                # 验证前保留已成交的扣款，最后确认正好只成功 5 笔
                return bool(res["req_id"])
            except InsufficientPointsError:
                return False

        outcomes = await asyncio.gather(*(_try_reserve(i) for i in range(10)))
        self.assertEqual(sum(1 for x in outcomes if x), 5)
        self.assertEqual(bm.get_user(uid)["balance_points"], 0.0)

        # 3. 兑换码核销 + 防重用 + 防爆破 429
        r_gen = await self.client.post(
            "/api/billing/admin/generate-codes",
            json={"points": 300, "count": 1, "price_cny": 3.0},
            headers={"X-Admin-Secret": "sec_adm_test"},
        )
        self.assertEqual(r_gen.status, 200)
        code_str = (await r_gen.json())["codes"][0]["code"]

        headers = {"Authorization": f"Bearer {tok}"}
        r_red = await self.client.post("/api/billing/redeem", json={"code": code_str.lower()}, headers=headers)
        self.assertEqual(r_red.status, 200)
        self.assertEqual((await r_red.json())["balance_points"], 300.0)

        # 重复核销同一码直接报错
        r_red2 = await self.client.post("/api/billing/redeem", json={"code": code_str}, headers=headers)
        self.assertEqual(r_red2.status, 400)

        # 4. 爱发电创建订单 + 错误 secret 拦截 403 + 正确 Webhook 到账
        r_chk = await self.client.post("/api/billing/checkout", json={"sku_id": "tier_12"}, headers=headers)
        self.assertEqual(r_chk.status, 200)
        oid = (await r_chk.json())["order_id"]

        wh_payload = {
            "ec": 200,
            "em": "ok",
            "data": {
                "type": "order",
                "order": {
                    "out_trade_no": "AF_HTTP_TEST_001",
                    "custom_order_id": oid,
                    "total_amount": "12.00",
                    "status": 2,
                },
            },
        }
        r_wh_bad = await self.client.post("/api/billing/afdian/webhook?token=wrong", json=wh_payload)
        self.assertEqual(r_wh_bad.status, 403)

        r_wh_ok = await self.client.post("/api/billing/afdian/webhook?token=sec_wh_test", json=wh_payload)
        self.assertEqual(r_wh_ok.status, 200)
        self.assertEqual((await r_wh_ok.json())["ec"], 200)

        r_me = await self.client.get("/api/auth/me", headers=headers)
        self.assertEqual((await r_me.json())["user"]["balance_points"], 1600.0)

        # 5. 上传真实 `.pptx` 课件 + 导出 Markdown + 查看账本
        r_doc = await self.client.post(
            "/api/docs/upload",
            json={
                "filename": "csc5051_grpo.pptx",
                "file_base64": base64.b64encode(_build_sample_pptx_bytes()).decode("ascii"),
            },
            headers=headers,
        )
        self.assertEqual(r_doc.status, 200)
        doc_d = await r_doc.json()
        did = doc_d["document"]["doc_id"]
        self.assertEqual(doc_d["document"]["page_count"], 1)

        # 缺少服务端 ARK_API_KEY 时翻译单页：诚实兜底且 0 扣费全额退点
        r_p1 = await self.client.post(f"/api/docs/{did}/pages/1/translate", json={}, headers=headers)
        self.assertEqual(r_p1.status, 200)
        self.assertEqual((await r_p1.json())["charged_points"], 0.0)
        self.assertEqual(bm.get_user(uid)["balance_points"], 1600.0)

        r_exp = await self.client.get(f"/api/docs/{did}/export?format=md")
        self.assertEqual(r_exp.status, 200)
        self.assertIn("GRPO vs PPO Memory Trade-off", await r_exp.text())

        r_stats = await self.client.get("/api/stats/track-h")
        stats = await r_stats.json()
        self.assertEqual(stats["billing_summary"]["afdian_revenue_cny"], 12.0)


if __name__ == "__main__":
    unittest.main()
