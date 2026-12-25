"""v60 体验与词典精度回归测试。"""

from __future__ import annotations

import unittest
from pathlib import Path

from lecturelens.core import TranscriptStateMachine, is_mostly_chinese, lookup_word_offline
from lecturelens.slide_parser import _REFLOW_SYSTEM_PROMPT


class TestV60UxAndDictionary(unittest.TestCase):
    """验证 NLP/AI 学科优先词库、PPT 镜像排版提示词及前端关键交互规则。"""

    def test_nlp_academic_terms_override_general_dictionary(self) -> None:
        # 模拟通用词典给出荒诞医学/日常释义，验证学科词典始终置顶且精准
        def fake_ecdict(word: str):
            return {
                "term": word,
                "phonetic": "test",
                "tags": ["gre"],
                "pos": "n.",
                "zh": "[医] 顺势疗法用药程式",
            }

        for word, expected_sub in [
            ("hallucination", "模型幻觉"),
            ("modality", "模态"),
            ("modalities", "模态"),
            ("heterogeneous", "异构"),
            ("projector", "投影层"),
            ("perplexity", "困惑度"),
            ("orthogonality", "正交"),
            ("resampler", "重采样器"),
        ]:
            res = lookup_word_offline(word, extra_dict_lookup=fake_ecdict)
            self.assertTrue(res["found_in_dict"], msg=word)
            self.assertTrue(res["is_academic_term"], msg=word)
            self.assertIn(expected_sub, res["zh_meaning"], msg=f"{word}: {res}")
            self.assertNotIn("顺势疗法", res["zh_meaning"], msg=word)

    def test_reflow_prompt_preserves_slide_order(self) -> None:
        self.assertIn("STRICT VISUAL ORDER", _REFLOW_SYSTEM_PROMPT)
        self.assertIn("NO INVENTED HEADINGS", _REFLOW_SYSTEM_PROMPT)

    def test_frontend_v60_contracts(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app_js = (root / "web" / "app.js").read_text(encoding="utf-8")
        index_html = (root / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("styles.css?v=66", index_html)
        self.assertIn("app.js?v=66", index_html)
        self.assertIn("formatPrettyLatex", app_js)
        self.assertIn("blk.intuition_en", app_js)
        self.assertIn("reflow.summary_en", app_js)
        self.assertIn("INLINE_PCM_WORKLET_CODE", app_js)
        self.assertIn("echoCancellation: true, noiseSuppression: true", app_js)
        self.assertIn('status: state.autoTranslatePhoto ? "cropping"', app_js)
        # 1) 本地核心词库兼容紧凑数组 [phonetic, zh, tags]
        self.assertIn("Array.isArray(localHit)", app_js)
        # 2) 默认纯中文，二态双语对照开关
        self.assertIn("readerBilingual: false", app_js)
        self.assertIn("仅看中文", app_js)
        self.assertIn("双语对照", app_js)
        # 3) 点击 AI 精讲后隐藏按钮（点词浮层 + 标记卡）
        self.assertIn('btn.classList.add("hidden")', app_js)
        self.assertIn('m.ai_explanation ? ""', app_js)

    def test_chinese_then_english_never_bleeds_across_rows(self) -> None:
        self.assertTrue(is_mostly_chinese("今天我们先看下 AI 和 PPT 怎么结合"))
        self.assertFalse(is_mostly_chinese("So let's tackle the real bottleneck in multimodal LLMs"))
        fsm = TranscriptStateMachine(merge_paragraphs=True)
        # 第 1 句：纯中文口语（免翻译直接封口）
        s1 = fsm.apply_event("EN", "今天我们先测试一下中文识别。", 1.0, final=True, is_snapshot=True, utterance_id="sauc_1", skip_zh=True)
        self.assertEqual(s1.seg_id, 1)
        self.assertTrue(s1.zh_final)
        self.assertEqual(s1.zh_text, "")
        # 第 2 句：紧接着说英文（必须另起第 2 段，绝不拼进纯中文段）
        s2 = fsm.apply_event("EN", "How do we align heterogeneous modalities?", 2.2, final=True, is_snapshot=True, utterance_id="sauc_2", skip_zh=False)
        self.assertEqual(s2.seg_id, 2)
        # 第 2 句的异步中文翻译到达：必须精准落入第 2 段，绝对不能串到第 1 行！
        s2_zh = fsm.apply_event("ZH", "我们如何对齐异构模态？", 3.1, final=True, zh_stable="我们如何对齐异构模态？", zh_draft="", utterance_id="sauc_2")
        self.assertEqual(s2_zh.seg_id, 2)
        self.assertEqual(fsm.segments[0].zh_text, "")
        self.assertEqual(fsm.segments[1].zh_text, "我们如何对齐异构模态？")
        # 第 3 句：1.5 秒内继续说英文，自然合并进第 2 段，各自中文有序拼接不串行
        s3 = fsm.apply_event("EN", "Look at CLIP first.", 4.0, final=True, is_snapshot=True, utterance_id="sauc_3", skip_zh=False)
        self.assertEqual(s3.seg_id, 2)
        fsm.apply_event("ZH", "先看 CLIP。", 4.8, final=True, zh_stable="先看 CLIP。", zh_draft="", utterance_id="sauc_3")
        self.assertEqual(len(fsm.segments), 2)
        self.assertIn("How do we align heterogeneous modalities? Look at CLIP first.", fsm.segments[1].en_text)
        self.assertEqual(fsm.segments[1].zh_text, "我们如何对齐异构模态？先看 CLIP。")


if __name__ == "__main__":
    unittest.main()
