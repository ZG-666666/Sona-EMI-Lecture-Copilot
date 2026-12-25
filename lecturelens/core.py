"""LectureLens 纯逻辑核心模块（严禁任何网络、文件或数据库 IO）。

包含：
1. 核心数据结构（SubtitleSegment, SlideCard, ConfusionMark, UsageRecord）；
2. 流式双语字幕原地平滑修正状态机（TranscriptStateMachine）；
3. 课件文本术语提取与火山 corpus 1000 条上限裁剪（build_corpus_from_slide）；
4. 内置 80+ 高频 NLP/机器学习学术词典与词形还原查词（lookup_word_offline）；
5. 离线消融评测指标计算与 LaTeX booktabs 三线表渲染；
6. Track H 单位经济（Unit Economics）核算与飞书风格图文笔记导出。
"""

from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class SubtitleSegment:
    """单条双语字幕片段（支持自然段合并并在时间轴上原地更新直到双语均定稿）。"""

    seg_id: int
    start_sec: float
    end_sec: float = 0.0
    en_text: str = ""
    zh_text: str = ""
    zh_stable: str = ""
    zh_draft: str = ""
    en_final: bool = False
    zh_final: bool = False
    speaker_changed: bool = False
    slide_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SlideCard:
    """课堂中拍摄框选或预载的 PPT 卡片。"""

    slide_id: str
    timestamp_sec: float
    title: str
    bullets: list[str] = field(default_factory=list)
    image_data_url: str | None = None
    hot_words: list[str] = field(default_factory=list)
    glossary: dict[str, str] = field(default_factory=dict)
    source: str = "preset"
    ocr_status: str = "ready"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConfusionMark:
    """学生课堂点击「标记刚才」生成的音频时间窗盲标点（[-8s, +2s]）。"""

    mark_id: str
    timestamp_sec: float
    slide_id: str | None
    context_en: str
    context_zh: str
    ai_explanation: str | None = None
    anchor_sec: float | None = None
    window_start: float | None = None
    window_end: float | None = None
    bound_seg_id: int | None = None
    run_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def bind_mark_to_segments(mark: dict[str, Any], segments: list[dict[str, Any]]) -> dict[str, Any]:
    """按音频时间窗 [-8s, +2s] 将盲标点匹配并绑定到最相关的字幕段（纯函数，零 IO）。"""
    out = dict(mark)
    anchor = float(out.get("anchor_sec") if out.get("anchor_sec") is not None else out.get("timestamp_sec", 0.0))
    win_start = float(out.get("window_start") if out.get("window_start") is not None else max(0.0, anchor - 8.0))
    win_end = float(out.get("window_end") if out.get("window_end") is not None else anchor + 2.0)
    out["anchor_sec"] = round(anchor, 2)
    out["window_start"] = round(win_start, 2)
    out["window_end"] = round(win_end, 2)

    if not segments:
        return out

    # 筛选与 [window_start, window_end] 有交集的字幕段
    overlapping: list[dict[str, Any]] = []
    for seg in segments:
        s_start = float(seg.get("start_sec", 0.0))
        s_end = max(float(seg.get("end_sec") or s_start), s_start + 0.8)
        if s_start <= win_end and s_end >= win_start:
            overlapping.append(seg)

    chosen: dict[str, Any] | None = None
    if overlapping:
        # 优先选择涵盖 anchor_sec 或紧邻 anchor 之前最后一句
        prior = [s for s in overlapping if float(s.get("start_sec", 0.0)) <= anchor + 0.5]
        chosen = prior[-1] if prior else overlapping[0]
    else:
        # 退化为距离 anchor 最近的先序段
        before = [s for s in segments if float(s.get("start_sec", 0.0)) <= anchor + 0.5]
        if before:
            chosen = before[-1]

    if chosen is not None:
        out["bound_seg_id"] = int(chosen.get("seg_id", 0)) or out.get("bound_seg_id")
        out["matched_seg_ids"] = [int(s.get("seg_id", 0)) for s in overlapping if s.get("seg_id")]
        en = str(chosen.get("en_text") or "").strip()
        zh = str(chosen.get("zh_text") or "").strip()
        if en:
            out["context_en"] = en
        if zh:
            out["context_zh"] = zh
    return out


@dataclass
class UsageRecord:
    """单次会话真实消耗与计费摘要（用于 Track H 单位经济表）。"""

    provider: str
    variant: str
    duration_sec: float
    input_tokens: float = 0.0
    output_tokens: float = 0.0
    estimated_cost_cny: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_mostly_chinese(text: str) -> bool:
    """判断识别文本是否本身就是中文口语（无英文词的短中文也直接跳过翻译，允许夹杂少量缩写如 AI/PPT）。"""
    clean = (text or "").strip()
    if not clean:
        return False
    cjk_cnt = sum(1 for ch in clean if "\u4e00" <= ch <= "\u9fff")
    if cjk_cnt == 0:
        return False
    latin_words = re.findall(r"[A-Za-z]{2,}", clean)
    if not latin_words:
        return True
    latin_chars = sum(len(w) for w in latin_words)
    return cjk_cnt >= 2 and (len(latin_words) <= 2 or cjk_cnt >= latin_chars)


class TranscriptStateMachine:
    """流式双语字幕原地修正状态机（支持自动按停顿/翻页合并为自然段落）。

    兼容两类常见流式协议：
    - 火山同传 AST 2.0 / SAUC + 子句翻译：原文（EN）与译文（ZH）流式推进或追翻；
    - 段落模式（merge_paragraphs=True）：教授停顿 <= 1.8s 且未切换发言人/PPT 页时，
      将连续短句柔和拼入同一自然段，已定稿的前序句子彻底锁定不闪烁。
    """

    def __init__(
        self,
        start_seg_id: int = 1,
        *,
        merge_paragraphs: bool = False,
        paragraph_pause_sec: float = 1.8,
        max_paragraph_words: int = 55,
    ) -> None:
        self._next_seg_id: int = max(1, int(start_seg_id))
        self._segments: list[SubtitleSegment] = []
        # 分别记录当前尚未定稿的 EN / ZH 段索引，避免中英异步到达时错位
        self._active_idx: dict[str, int | None] = {"EN": None, "ZH": None}
        self._active_slide_id: str | None = None
        self._merge_paragraphs = bool(merge_paragraphs)
        self._paragraph_pause_sec = float(paragraph_pause_sec)
        self._max_paragraph_words = int(max_paragraph_words)
        # 每段已提交定稿的前缀文本与当前正在流式推进的最后一句缓存（防止合并续写时前文重刷）
        self._committed: dict[int, dict[str, str]] = {}
        self._utterance: dict[int, dict[str, str]] = {}
        # 基于 utterance_id 的精确归属映射（单一数据源：彻底杜绝中英混说或异步翻译串行到上一行）
        self._utt_to_seg: dict[str, int] = {}
        self._seg_utt_order: dict[int, list[str]] = {}
        self._utt_en: dict[str, str] = {}
        self._utt_zh_stable: dict[str, str] = {}
        self._utt_zh_draft: dict[str, str] = {}
        self._utt_en_final: dict[str, bool] = {}
        self._utt_zh_final: dict[str, bool] = {}
        self._utt_skip_zh: dict[str, bool] = {}

    def set_active_slide(self, slide_id: str | None) -> None:
        """更新当前课堂激活的 PPT 页 ID，后续新建字幕段自动绑定该页。"""
        self._active_slide_id = slide_id

    @property
    def segments(self) -> list[SubtitleSegment]:
        return list(self._segments)

    def _merge_stream_text(self, previous: str, incoming: str, is_snapshot: bool) -> str:
        """合并增量片段或全量快照，避免重复拼接。"""
        if not incoming:
            return previous
        if is_snapshot or not previous:
            return incoming
        if incoming.startswith(previous):
            return incoming
        # 若前一段以空格/中文标点结尾或新片段自带前导空格，直接拼接；英文词间缺失空格时补空格
        if previous.endswith((" ", "\n")) or incoming.startswith((" ", ".", ",", "?", "!", ";", ":")):
            return previous + incoming
        # 中文字符之间不需要自动加空格
        if _contains_cjk(previous[-1]) or _contains_cjk(incoming[0]):
            return previous + incoming
        return f"{previous} {incoming}"

    def _join_en_parts(self, prefix: str, tail: str) -> str:
        if not prefix:
            return tail
        if not tail:
            return prefix
        if prefix.endswith((" ", "\n")) or tail.startswith((" ", ".", ",", "?", "!", ";", ":")):
            return prefix + tail
        return f"{prefix} {tail}"

    def _join_zh_parts(self, prefix: str, tail: str) -> str:
        if not prefix:
            return tail
        if not tail:
            return prefix
        return prefix + tail

    def _can_merge_into_last(self, elapsed_sec: float, speaker_changed: bool) -> bool:
        """判断是否应继续拼入上一自然段，告别满屏细碎单句块。"""
        if not self._merge_paragraphs or not self._segments or speaker_changed:
            return False
        last = self._segments[-1]
        if last.slide_id != self._active_slide_id:
            return False
        if not (last.en_final and last.zh_final):
            return False
        gap = elapsed_sec - (last.end_sec or last.start_sec)
        if gap < -0.2 or gap > self._paragraph_pause_sec:
            return False
        if len((last.en_text or "").split()) >= self._max_paragraph_words:
            return False
        return True

    def _ensure_target_segment(self, language: str, elapsed_sec: float, speaker_changed: bool) -> SubtitleSegment:
        """为当前语种定位或创建一个可原地修改的字幕段。"""
        idx = self._active_idx[language]
        if idx is not None:
            seg = self._segments[idx]
            if speaker_changed:
                seg.speaker_changed = True
            return seg

        # 若为 ZH 且存在最新一条已出 EN 但尚未收齐 ZH 的片段，优先对齐到该片段
        if language == "ZH":
            for rev_i in range(len(self._segments) - 1, -1, -1):
                candidate = self._segments[rev_i]
                if not candidate.zh_final and (
                    not candidate.zh_text or candidate.seg_id in self._committed
                ):
                    # 段落合并场景下仅对齐「刚追加了新 EN 待翻」的那一段
                    u_state = self._utterance.get(candidate.seg_id, {})
                    if not candidate.zh_text or (not u_state.get("ZH")):
                        self._active_idx["ZH"] = rev_i
                        if speaker_changed:
                            candidate.speaker_changed = True
                        return candidate

        # 若当前是新 EN 句且满足自然段合并条件，直接续写到最后一段
        if language == "EN" and self._can_merge_into_last(elapsed_sec, speaker_changed):
            last_idx = len(self._segments) - 1
            last_seg = self._segments[last_idx]
            self._committed[last_seg.seg_id] = {
                "EN": last_seg.en_text.strip(),
                "ZH": last_seg.zh_text.strip(),
            }
            self._utterance[last_seg.seg_id] = {"EN": "", "ZH": ""}
            last_seg.en_final = False
            last_seg.zh_final = False
            self._active_idx["EN"] = last_idx
            return last_seg

        # 否则开一条新字幕段（当另一语种已经开出新段但尚未定稿且当前语种无对应文本时也可复用）
        other = "ZH" if language == "EN" else "EN"
        other_idx = self._active_idx[other]
        if other_idx is not None:
            other_seg = self._segments[other_idx]
            current_val = other_seg.en_text if language == "EN" else other_seg.zh_text
            current_fin = other_seg.en_final if language == "EN" else other_seg.zh_final
            if not current_val and not current_fin and not speaker_changed:
                self._active_idx[language] = other_idx
                return other_seg

        seg = SubtitleSegment(
            seg_id=self._next_seg_id,
            start_sec=round(elapsed_sec, 3),
            end_sec=round(elapsed_sec, 3),
            speaker_changed=speaker_changed,
            slide_id=self._active_slide_id,
        )
        self._next_seg_id += 1
        self._segments.append(seg)
        self._committed[seg.seg_id] = {"EN": "", "ZH": ""}
        self._utterance[seg.seg_id] = {"EN": "", "ZH": ""}
        self._active_idx[language] = len(self._segments) - 1
        return seg

    def _find_segment_by_id(self, seg_id: int) -> SubtitleSegment | None:
        for seg in self._segments:
            if seg.seg_id == seg_id:
                return seg
        return None

    def _rebuild_segment_from_utterances(self, seg: SubtitleSegment) -> None:
        """按段内 utterance_id 顺序重算双语文本与定稿态，确保各句互不串行。"""
        uids = self._seg_utt_order.get(seg.seg_id) or []
        en_acc = ""
        zh_stable_parts: list[str] = []
        zh_draft_tail = ""
        all_en_final = bool(uids)
        all_zh_final = bool(uids)
        for uid in uids:
            en_part = self._utt_en.get(uid, "").strip()
            if en_part:
                en_acc = self._join_en_parts(en_acc, en_part)
            if not self._utt_en_final.get(uid, False):
                all_en_final = False
            if self._utt_skip_zh.get(uid, False):
                continue
            if not self._utt_zh_final.get(uid, False):
                all_zh_final = False
            st = self._utt_zh_stable.get(uid, "").strip()
            dr = self._utt_zh_draft.get(uid, "").strip()
            if st:
                zh_stable_parts.append(st)
            if dr:
                zh_draft_tail = dr
        seg.en_text = en_acc.strip()
        seg.zh_stable = "".join(zh_stable_parts).strip()
        seg.zh_draft = "" if all_zh_final else zh_draft_tail
        seg.zh_text = (seg.zh_stable + seg.zh_draft).strip()
        seg.en_final = all_en_final
        seg.zh_final = all_zh_final

    def _can_merge_utterance_into_last(self, elapsed_sec: float, speaker_changed: bool, skip_zh: bool) -> bool:
        """按停顿与语言一致性判断是否拼入上一自然段（纯中文与英文绝不混拼进同一段）。"""
        if not self._merge_paragraphs or not self._segments or speaker_changed:
            return False
        last = self._segments[-1]
        if last.slide_id != self._active_slide_id:
            return False
        last_uids = self._seg_utt_order.get(last.seg_id) or []
        if not last_uids:
            return False
        # 语言切换（如先说中文、后说英文）强制另起一段，彻底隔离上下文
        if bool(self._utt_skip_zh.get(last_uids[-1], False)) != bool(skip_zh):
            return False
        if not last.en_final:
            return False
        gap = elapsed_sec - (last.end_sec or last.start_sec)
        if gap < -0.2 or gap > max(self._paragraph_pause_sec, 2.2):
            return False
        if len((last.en_text or "").split()) >= self._max_paragraph_words:
            return False
        return True

    def apply_event(
        self,
        language: str,
        text: str,
        elapsed_sec: float,
        *,
        final: bool = False,
        speaker_changed: bool = False,
        is_snapshot: bool = False,
        zh_stable: str | None = None,
        zh_draft: str | None = None,
        utterance_id: str | None = None,
        skip_zh: bool = False,
    ) -> SubtitleSegment | None:
        """吞入一条流式字幕事件，返回被修改或定稿的 SubtitleSegment。"""
        lang = language.upper()
        if lang not in ("EN", "ZH"):
            raise ValueError(f"不支持的字幕语种: {language}")
        if not text and not final and zh_stable is None and zh_draft is None:
            return None

        # 精确 utterance_id 路由通道：彻底消除异步翻译与中英混说时的串行风险
        if utterance_id:
            uid = str(utterance_id)
            if lang == "EN":
                seg_id = self._utt_to_seg.get(uid)
                seg = self._find_segment_by_id(seg_id) if seg_id is not None else None
                if seg is None:
                    if self._can_merge_utterance_into_last(elapsed_sec, speaker_changed, skip_zh):
                        seg = self._segments[-1]
                    else:
                        seg = SubtitleSegment(
                            seg_id=self._next_seg_id,
                            start_sec=round(elapsed_sec, 3),
                            end_sec=round(elapsed_sec, 3),
                            speaker_changed=speaker_changed,
                            slide_id=self._active_slide_id,
                        )
                        self._next_seg_id += 1
                        self._segments.append(seg)
                        self._seg_utt_order[seg.seg_id] = []
                    self._utt_to_seg[uid] = seg.seg_id
                    self._seg_utt_order.setdefault(seg.seg_id, []).append(uid)
                seg.end_sec = round(max(float(seg.end_sec or seg.start_sec), float(elapsed_sec)), 3)
                if speaker_changed:
                    seg.speaker_changed = True
                prev_en = self._utt_en.get(uid, "")
                self._utt_en[uid] = self._merge_stream_text(prev_en, text, is_snapshot=final or is_snapshot).strip()
                self._utt_en_final[uid] = bool(final)
                self._utt_skip_zh[uid] = bool(skip_zh)
                if skip_zh:
                    # 纯中文原话直接封口，不需要等待额外中文翻译
                    self._utt_zh_stable[uid] = ""
                    self._utt_zh_draft[uid] = ""
                    self._utt_zh_final[uid] = True
                self._rebuild_segment_from_utterances(seg)
                return seg

            # lang == "ZH"：严格写入对应 utterance_id 归属段，绝不串行到其他行
            seg_id = self._utt_to_seg.get(uid)
            if seg_id is None or self._utt_skip_zh.get(uid, False):
                return None
            seg = self._find_segment_by_id(seg_id)
            if seg is None:
                return None
            seg.end_sec = round(max(float(seg.end_sec or seg.start_sec), float(elapsed_sec)), 3)
            prev_zh = (self._utt_zh_stable.get(uid, "") + self._utt_zh_draft.get(uid, "")).strip()
            if zh_stable is not None or zh_draft is not None:
                cur_stable = (zh_stable or "").strip() if not final else ((zh_stable or "") + (zh_draft or "")).strip()
                cur_draft = "" if final else (zh_draft or "")
            else:
                merged_zh = self._merge_stream_text(prev_zh, text, is_snapshot=final or is_snapshot).strip()
                cur_stable, cur_draft = split_stable_and_draft_zh(prev_zh, merged_zh, final)
            self._utt_zh_stable[uid] = cur_stable
            self._utt_zh_draft[uid] = cur_draft
            self._utt_zh_final[uid] = bool(final)
            self._rebuild_segment_from_utterances(seg)
            return seg

        seg = self._ensure_target_segment(lang, elapsed_sec, speaker_changed)
        seg.end_sec = round(max(float(seg.end_sec or seg.start_sec), float(elapsed_sec)), 3)
        committed = self._committed.setdefault(seg.seg_id, {"EN": "", "ZH": ""})
        utt = self._utterance.setdefault(seg.seg_id, {"EN": "", "ZH": ""})

        if lang == "EN":
            utt["EN"] = self._merge_stream_text(utt["EN"], text, is_snapshot=final or is_snapshot).strip()
            seg.en_text = self._join_en_parts(committed["EN"], utt["EN"]).strip()
            if final:
                committed["EN"] = seg.en_text
                utt["EN"] = ""
                seg.en_final = True
                self._active_idx["EN"] = None
        else:
            prev_utt_zh = utt["ZH"]
            if zh_stable is not None or zh_draft is not None:
                cur_stable = (zh_stable or "").strip() if not final else ((zh_stable or "") + (zh_draft or "")).strip()
                cur_draft = "" if final else (zh_draft or "")
                utt["ZH"] = (cur_stable + cur_draft).strip() or text.strip()
            else:
                utt["ZH"] = self._merge_stream_text(prev_utt_zh, text, is_snapshot=final or is_snapshot).strip()
                cur_stable, cur_draft = split_stable_and_draft_zh(prev_utt_zh, utt["ZH"], final)

            seg.zh_stable = self._join_zh_parts(committed["ZH"], cur_stable).strip()
            seg.zh_draft = cur_draft
            seg.zh_text = (seg.zh_stable + seg.zh_draft).strip()
            if final:
                committed["ZH"] = seg.zh_text
                utt["ZH"] = ""
                seg.zh_final = True
                self._active_idx["ZH"] = None
        return seg


def split_stable_and_draft_zh(prev_zh: str, new_zh: str, is_final: bool) -> tuple[str, str]:
    """切分中文译文的「已锁定前缀」与「流式追翻尾巴」，防止屏幕闪烁。

    - 定稿时全部归入 zh_stable，zh_draft 清空；
    - 未定稿时，取新旧文本的最长公共前缀作为 zh_stable（但首次只有一条时整句先归入 draft，待下一帧稳固）。
    """
    clean_new = (new_zh or "").strip()
    if not clean_new:
        return "", ""
    if is_final:
        return clean_new, ""
    clean_prev = (prev_zh or "").strip()
    if not clean_prev:
        return "", clean_new
    prefix_len = 0
    for a, b in zip(clean_prev, clean_new):
        if a != b:
            break
        prefix_len += 1
    return clean_new[:prefix_len], clean_new[prefix_len:]


class ClauseTranslationScheduler:
    """不等句尾的子句流式翻译调度器（纯逻辑，零 IO）。

    决定在流式语音识别边说边吐英文的过程中，何时立即发起一次增量翻译：
    1. 句末定稿（is_final=True）；
    2. 相比上次翻译新增 >= 4 个英文词；
    3. 新出现逗号/分号/问号或连词意群边界；
    4. 距离上次触发 >= 0.65s 且英文文本有实质变化。
    """

    _CLAUSE_MARKERS = re.compile(r"[,;?]|(?:\b(?:and|but|because|which|while|so|where|when)\b)", re.IGNORECASE)

    def __init__(self, min_new_words: int = 4, min_interval_sec: float = 0.65) -> None:
        self.min_new_words = min_new_words
        self.min_interval_sec = min_interval_sec
        self.last_translated_en: str = ""
        self.last_translated_words: int = 0
        self.last_trigger_sec: float = -999.0
        self.last_clause_count: int = 0

    def reset(self) -> None:
        self.last_translated_en = ""
        self.last_translated_words = 0
        self.last_trigger_sec = -999.0
        self.last_clause_count = 0

    def should_trigger(self, en_text: str, now_sec: float, is_final: bool) -> bool:
        clean = " ".join((en_text or "").split())
        if not clean:
            return False
        if is_final:
            return True
        if clean == self.last_translated_en:
            return False

        word_count = len(clean.split())
        clause_count = len(self._CLAUSE_MARKERS.findall(clean))
        new_words = word_count - self.last_translated_words
        elapsed = now_sec - self.last_trigger_sec

        if new_words >= self.min_new_words:
            return True
        if clause_count > self.last_clause_count and word_count >= 3:
            return True
        if elapsed >= self.min_interval_sec and word_count >= 2:
            return True
        return False

    def mark_triggered(self, en_text: str, now_sec: float) -> None:
        clean = " ".join((en_text or "").split())
        self.last_translated_en = clean
        self.last_translated_words = len(clean.split())
        self.last_clause_count = len(self._CLAUSE_MARKERS.findall(clean))
        self.last_trigger_sec = now_sec


def _contains_cjk(ch: str) -> bool:
    return "\u3400" <= ch <= "\u9fff"


# 常见通用虚词过滤集，防止把无关停用词注入火山热词表浪费配额
_ENGLISH_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "into", "over", "under",
        "using", "used", "when", "where", "which", "while", "what", "how", "why",
        "can", "could", "will", "would", "should", "without", "within", "between",
        "through", "more", "most", "less", "than", "also", "only", "same", "each",
        "some", "many", "such", "like", "very", "just", "slide", "lecture", "page",
    }
)


def build_corpus_from_slide(
    slide_text: str,
    preset_glossary: dict[str, str] | None = None,
    preset_hot_words: list[str] | None = None,
    max_items: int = 1000,
) -> dict[str, Any]:
    """从课件文本与预设术语表中提取并组装火山 AST corpus 载荷。

    严格遵守火山官方约束：hot_words_list 与 glossary_list 总条数之和 <= max_items（默认 1000）。
    优先保留精确的双语术语对（glossary_list），剩余配额再分配给英文识别热词（hot_words_list）。
    """
    if max_items <= 0:
        return {"hot_words_list": [], "glossary_list": {}}

    glossary: dict[str, str] = {}
    if preset_glossary:
        for en_term, zh_term in preset_glossary.items():
            en_clean = " ".join(str(en_term).split()).strip()
            zh_clean = " ".join(str(zh_term).split()).strip()
            if en_clean and zh_clean:
                if len(glossary) >= max_items:
                    break
                glossary[en_clean] = zh_clean

    remaining = max_items - len(glossary)
    hot_words: list[str] = []
    seen_lower: set[str] = set()

    def _add_hot_word(candidate: str) -> None:
        cleaned = " ".join(candidate.split()).strip(".,;:()[]{}\"'")
        if len(cleaned) < 2 or cleaned.casefold() in _ENGLISH_STOPWORDS:
            return
        key = cleaned.casefold()
        if key not in seen_lower and len(hot_words) < remaining:
            seen_lower.add(key)
            hot_words.append(cleaned)

    # 先放入显式热词和术语表中的英文词条
    for term in preset_hot_words or []:
        _add_hot_word(term)
    for en_term in glossary:
        _add_hot_word(en_term)

    # 再从课件文本中提取大写缩写（如 GRPO/PPO/KV）、驼峰复合词（如 PagedAttention）及多词专有名词
    if slide_text:
        for match in re.findall(r"\b(?:[A-Z][A-Za-z0-9\-]+(?:\s+[A-Z][A-Za-z0-9\-]+){0,3}|[A-Z]{2,8}(?:-R\d+)?)\b", slide_text):
            _add_hot_word(match)
        # 若内置词典中的英文术语出现在课件文本里，同步补充其标准中文译名
        lowered_slide = slide_text.casefold()
        for dict_key, entry in ACADEMIC_DICTIONARY.items():
            if len(dict_key) >= 4 and dict_key in lowered_slide:
                _add_hot_word(entry["term"])
                if entry["term"] not in glossary and len(glossary) + len(hot_words) < max_items:
                    # 仅对多词或专有术语自动补入 glossary，避免普通词干扰
                    if " " in entry["term"] or entry["term"].isupper():
                        glossary[entry["term"]] = entry["zh"]
                        if len(glossary) + len(hot_words) > max_items and hot_words:
                            hot_words.pop()

    # 最终二次校验总容量绝对不超过 max_items
    while len(glossary) + len(hot_words) > max_items:
        if hot_words:
            hot_words.pop()
        else:
            glossary.pop(next(reversed(glossary)))

    return {
        "hot_words_list": hot_words,
        "glossary_list": glossary,
    }


# 内置 85+ 高频 NLP / 机器学习 / 课程双语学术词典（离线点词即查零延迟保底）
ACADEMIC_DICTIONARY: dict[str, dict[str, str]] = {
    "transformer": {"term": "Transformer", "pos": "n.", "zh": "Transformer 架构", "note": "基于自注意力机制的序列建模架构"},
    "attention": {"term": "attention", "pos": "n.", "zh": "注意力机制", "note": "按相关性权重聚合上下文表示"},
    "multi-head": {"term": "multi-head", "pos": "adj.", "zh": "多头的", "note": "将向量投影到多个子空间并行计算注意力"},
    "softmax": {"term": "softmax", "pos": "n.", "zh": "归一化指数函数", "note": "将实数得分映射为和为 1 的概率分布"},
    "normalization": {"term": "normalization", "pos": "n.", "zh": "归一化 / 标准化", "note": "如 LayerNorm，稳定深层网络激活分布"},
    "residual": {"term": "residual", "pos": "n./adj.", "zh": "残差（连接）", "note": "跳连输入与输出以缓解梯度消失"},
    "rotary": {"term": "rotary", "pos": "adj.", "zh": "旋转的（RoPE）", "note": "通过旋转矩阵向 Q/K 注入相对位置信息"},
    "positional": {"term": "positional", "pos": "adj.", "zh": "位置的", "note": "描述 token 在序列中的顺序"},
    "embedding": {"term": "embedding", "pos": "n.", "zh": "嵌入 / 向量表示", "note": "将离散词元映射为连续低维稠密向量"},
    "extrapolation": {"term": "extrapolation", "pos": "n.", "zh": "外推", "note": "推理长度超出训练窗口时的泛化能力"},
    "context": {"term": "context", "pos": "n.", "zh": "上下文 / 语境", "note": "模型当前可见的前置输入序列"},
    "window": {"term": "window", "pos": "n.", "zh": "窗口（上下文窗口）", "note": "单次前向推理可容纳的最大 token 数"},
    "scaling": {"term": "scaling", "pos": "n./adj.", "zh": "缩放 / 尺度扩展", "note": "研究算力、数据与参数量增长对损失的影响"},
    "perplexity": {"term": "perplexity", "pos": "n.", "zh": "困惑度（PPL）", "note": "交叉熵损失的指数，衡量语言模型预测不确定性，越低越好"},
    "autoregressive": {"term": "autoregressive", "pos": "adj.", "zh": "自回归的", "note": "按从左到右逐个预测下一 token 的生成方式"},
    "token": {"term": "token", "pos": "n.", "zh": "词元", "note": "分词器切分出的最小文本处理单元"},
    "tokenization": {"term": "tokenization", "pos": "n.", "zh": "分词 / 词元化", "note": "将原始文本切分为子词或词元序列"},
    "emergent": {"term": "emergent", "pos": "adj.", "zh": "涌现的", "note": "模型规模越过阈值后突然出现的推理等能力"},
    "benchmark": {"term": "benchmark", "pos": "n.", "zh": "基准测试集", "note": "用于统一衡量模型能力的标准化数据集与指标"},
    "baseline": {"term": "baseline", "pos": "n.", "zh": "基线系统", "note": "用于对比改进效果的对照版本"},
    "ablation": {"term": "ablation", "pos": "n.", "zh": "消融实验", "note": "只改变或移除单一组件以验证其真实贡献"},
    "gradient": {"term": "gradient", "pos": "n.", "zh": "梯度", "note": "损失函数对参数的一阶偏导方向"},
    "clipping": {"term": "clipping", "pos": "n.", "zh": "裁剪（梯度裁剪）", "note": "限制梯度范数上限以防止训练发散"},
    "entropy": {"term": "entropy", "pos": "n.", "zh": "熵", "note": "概率分布不确定性的信息论度量"},
    "cross": {"term": "cross-entropy", "pos": "n.", "zh": "交叉熵", "note": "分类与语言建模最常用的分布距离损失"},
    "markov": {"term": "Markov", "pos": "n.", "zh": "马尔可夫（过程/模型）", "note": "未来状态只依赖当前状态的无后效性假设"},
    "beam": {"term": "beam search", "pos": "n.", "zh": "束搜索 / 集束搜索", "note": "每步保留得分最高的 k 条候选路径进行解码"},
    "augmentation": {"term": "augmentation", "pos": "n.", "zh": "数据增强", "note": "构造等价或扰动样本以扩充训练覆盖"},
    "supervised": {"term": "supervised", "pos": "adj.", "zh": "有监督的", "note": "使用人工或标注真值标签进行训练"},
    "fine-tuning": {"term": "fine-tuning", "pos": "n.", "zh": "微调", "note": "在预训练权重基础上针对下游任务继续训练"},
    "sft": {"term": "SFT", "pos": "abbr.", "zh": "有监督微调", "note": "Supervised Fine-Tuning，指令微调第一阶段"},
    "reward": {"term": "reward", "pos": "n.", "zh": "奖励（信号）", "note": "强化学习中评价生成结果好坏的标量反馈"},
    "hacking": {"term": "reward hacking", "pos": "n.", "zh": "奖励黑客 / 奖励作弊", "note": "策略钻代理奖励漏洞得高分但偏离真实意图"},
    "ppo": {"term": "PPO", "pos": "abbr.", "zh": "近端策略优化", "note": "Proximal Policy Optimization，通过裁剪限制策略更新幅度"},
    "proximal": {"term": "proximal", "pos": "adj.", "zh": "近端的", "note": "限制新旧策略分布不要偏离过远"},
    "policy": {"term": "policy", "pos": "n.", "zh": "策略", "note": "强化学习中决定当前状态下生成动作的模型"},
    "divergence": {"term": "divergence", "pos": "n.", "zh": "散度（如 KL 散度）", "note": "衡量两个概率分布差异的非对称指标"},
    "kl": {"term": "KL divergence", "pos": "abbr.", "zh": "KL 散度", "note": "Kullback-Leibler 散度，用于约束策略不偏离参考模型"},
    "penalty": {"term": "penalty", "pos": "n.", "zh": "惩罚项", "note": "加在目标函数中的正则约束"},
    "rlhf": {"term": "RLHF", "pos": "abbr.", "zh": "基于人类反馈的强化学习", "note": "利用人类偏好数据训练奖励模型并对齐 LLM"},
    "dpo": {"term": "DPO", "pos": "abbr.", "zh": "直接偏好优化", "note": "跳过显式奖励模型，直接在偏好对上闭式优化策略"},
    "preference": {"term": "preference", "pos": "n.", "zh": "偏好", "note": "成对回答中人类更偏爱的那一个"},
    "alignment": {"term": "alignment", "pos": "n.", "zh": "对齐", "note": "使模型行为符合人类意图、安全规范或跨模态对应"},
    "grpo": {"term": "GRPO", "pos": "abbr.", "zh": "组相对策略优化", "note": "取消 Critic 网络，同一提示词采样一组结果组内归一化优势"},
    "critic": {"term": "critic", "pos": "n.", "zh": "评论家 / 价值网络", "note": "Actor-Critic 中用于估计状态价值的辅助网络"},
    "advantage": {"term": "advantage", "pos": "n.", "zh": "优势函数", "note": "某动作相对平均基线的额外收益"},
    "rollout": {"term": "rollout", "pos": "n.", "zh": "采样轨迹 / 推演生成", "note": "强化学习中策略模型实际生成一批完整回答的过程"},
    "verifiable": {"term": "verifiable", "pos": "adj.", "zh": "可验证的", "note": "如数学或代码题可通过规则判题器客观打分"},
    "dapo": {"term": "DAPO", "pos": "abbr.", "zh": "解耦裁剪与动态采样策略优化", "note": "面向长思维链推理 RL 的改进算法"},
    "flashattention": {"term": "FlashAttention", "pos": "n.", "zh": "闪存注意力（IO 感知精确注意力）", "note": "通过分块与在线 softmax 把中间矩阵留在 SRAM，大幅省显存并提速"},
    "hbm": {"term": "HBM", "pos": "abbr.", "zh": "高带宽显存", "note": "GPU 主显存，容量大但读写带宽远低于片上 SRAM"},
    "sram": {"term": "SRAM", "pos": "abbr.", "zh": "片上静态缓存", "note": "GPU 计算单元旁极高速但容量极小的共享内存"},
    "tiling": {"term": "tiling", "pos": "n.", "zh": "分块计算", "note": "将大矩阵切为小块装入高速缓存完成计算"},
    "vllm": {"term": "vLLM", "pos": "n.", "zh": "高吞吐大模型推理引擎", "note": "提出 PagedAttention 与连续批处理的开源推理框架"},
    "pagedattention": {"term": "PagedAttention", "pos": "n.", "zh": "分页注意力", "note": "借鉴操作系统虚拟内存分页思想，非连续管理 KV Cache"},
    "kv": {"term": "KV Cache", "pos": "abbr.", "zh": "键值缓存", "note": "缓存历史 token 的 Key/Value 向量，避免解码重复计算"},
    "cache": {"term": "cache", "pos": "n.", "zh": "缓存", "note": "保存中间结果以空间换时间"},
    "fragmentation": {"term": "fragmentation", "pos": "n.", "zh": "内存碎片", "note": "预留连续显存导致的未利用浪费空间"},
    "batching": {"term": "batching", "pos": "n.", "zh": "批处理（连续批处理）", "note": "动态将不同请求的解码步合批提升 GPU 利用率"},
    "speculative": {"term": "speculative", "pos": "adj.", "zh": "投机的 / 推测的", "note": "先用小模型猜多个词，再由大模型一次并行校验"},
    "draft": {"term": "draft model", "pos": "n.", "zh": "草稿模型", "note": "投机解码中负责快速起草候选 token 的小模型"},
    "rejection": {"term": "rejection sampling", "pos": "n.", "zh": "拒绝采样", "note": "按目标与草稿概率比接收或拒绝候选 token，保证分布无损"},
    "latency": {"term": "latency", "pos": "n.", "zh": "延迟", "note": "从输入到达至结果返回所经历的耗时"},
    "throughput": {"term": "throughput", "pos": "n.", "zh": "吞吐量", "note": "单位时间内系统处理的 token 或请求总量"},
    "lora": {"term": "LoRA", "pos": "abbr.", "zh": "低秩自适应", "note": "冻结原权重，仅训练旁路低秩分解矩阵 A·B"},
    "qlora": {"term": "QLoRA", "pos": "abbr.", "zh": "量化低秩自适应", "note": "4-bit 量化基座 + LoRA 微调，显著降低微调显存门槛"},
    "quantization": {"term": "quantization", "pos": "n.", "zh": "量化", "note": "将 FP16/BF16 权重压缩为 INT8/INT4 等低精度表示"},
    "moe": {"term": "MoE", "pos": "abbr.", "zh": "混合专家模型", "note": "Mixture of Experts，每个 token 仅路由激活少数专家子网"},
    "sparse": {"term": "sparse", "pos": "adj.", "zh": "稀疏的", "note": "每次前向仅激活总参数中的一小部分"},
    "router": {"term": "router", "pos": "n.", "zh": "门控路由器", "note": "决定将当前 token 分发给哪几个 MoE 专家"},
    "hallucination": {"term": "hallucination", "pos": "n.", "zh": "模型幻觉（AI 编造与事实或图像不符的虚构内容）", "note": "在多模态与大语言模型中，指模型生成看似流畅、但原图或事实中并不存在的虚构物体或结论"},
    "retrieval": {"term": "retrieval", "pos": "n.", "zh": "检索", "note": "RAG 中从外部知识库找回相关证据段落"},
    "rag": {"term": "RAG", "pos": "abbr.", "zh": "检索增强生成", "note": "Retrieval-Augmented Generation，先检索再生成以降低幻觉"},
    "distillation": {"term": "distillation", "pos": "n.", "zh": "知识蒸馏", "note": "用强教师模型的输出训练更小的学生模型"},
    # 多模态大模型 (MLLM) 与深度学习核心术语（优先于通用词典展示，防止给出日常或医学歧义释义）
    "heterogeneous": {"term": "heterogeneous", "pos": "adj.", "zh": "异构的（不同模态或数据结构迥异的）", "note": "多模态场景下指图像像素、音频波形与离散文本在维度与分布上完全不同，需映射至统一表征空间"},
    "modality": {"term": "modality", "pos": "n.", "zh": "模态（文本、图像、音频等数据形态）", "note": "AI 领域指信息载体类型，如视觉模态、语言模态、听觉模态"},
    "multimodal": {"term": "multimodal", "pos": "adj.", "zh": "多模态的", "note": "同时理解或生成文本、图像、语音、视频等多种信息形态"},
    "contrastive": {"term": "contrastive learning", "pos": "adj.", "zh": "对比学习的", "note": "通过拉近正样本对、推远负样本对来学习跨模态语义对齐（如 CLIP）"},
    "orthogonality": {"term": "orthogonality", "pos": "n.", "zh": "正交性（向量内积为零、彼此无关）", "note": "对比学习中把错配负样本推向正交方向，使余弦相似度趋近于 0"},
    "orthogonal": {"term": "orthogonal", "pos": "adj.", "zh": "正交的（内积为零、语义互不相关）", "note": "高维嵌入空间中两向量垂直，表示无正向语义关联"},
    "cosine": {"term": "cosine similarity", "pos": "n.", "zh": "余弦相似度", "note": "两向量夹角的余弦值，衡量方向一致性而非模长，常用于检索与对比学习"},
    "backbone": {"term": "backbone", "pos": "n.", "zh": "主干网络 / 骨干模型", "note": "作为基础特征提取或语言推理底座的核心预训练模型"},
    "perceiver": {"term": "Perceiver", "pos": "n.", "zh": "感知器架构（Perceiver）", "note": "通过固定数量可学习潜在查询向量交叉注意力压缩任意长度输入"},
    "resampler": {"term": "Resampler", "pos": "n.", "zh": "重采样器（特征压缩模块）", "note": "如 Flamingo 的 Perceiver Resampler，将变长多图视觉特征压缩为固定 64 个 Token"},
    "latent": {"term": "latent", "pos": "adj.", "zh": "潜在的 / 隐空间的", "note": "神经网络内部提取的高密度隐式语义表征空间"},
    "query": {"term": "query", "pos": "n.", "zh": "查询向量（Q）", "note": "注意力机制中用于向 Key/Value 检索相关信息的向量"},
    "gated": {"term": "gated", "pos": "adj.", "zh": "门控的", "note": "通过可学习门控权重（如 tanh(α)）动态调节新旧信息流比例"},
    "cross-attention": {"term": "cross-attention", "pos": "n.", "zh": "交叉注意力", "note": "让一种模态（如文本）作为 Query 去查询并融合另一种模态（如图像）的 Key/Value"},
    "projector": {"term": "projector", "pos": "n.", "zh": "投影层 / 特征映射网络", "note": "如 LLaVA 中的轻量 MLP，将视觉编码器输出的特征维度映射到语言模型词嵌入空间"},
    "projection": {"term": "projection", "pos": "n.", "zh": "投影 / 空间映射", "note": "通过线性层或 MLP 将特征从一个向量空间变换到另一个空间"},
    "diverge": {"term": "diverge", "pos": "v.", "zh": "发散（训练损失剧烈上升、无法收敛）", "note": "梯度爆炸或初始化破坏预训练分布时，优化目标迅速恶化"},
    "converge": {"term": "converge", "pos": "v.", "zh": "收敛", "note": "迭代优化过程中损失逐渐趋于稳定极小值"},
    "frozen": {"term": "frozen", "pos": "adj.", "zh": "冻结的（参数锁定不更新）", "note": "训练多模态适配器时冻结预训练主干权重，既省显存又保留原有能力"},
    "pre-training": {"term": "pre-training", "pos": "n.", "zh": "预训练", "note": "先在海量无标注或弱标注数据上学习通用表征"},
    "pretrained": {"term": "pretrained", "pos": "adj.", "zh": "预训练的", "note": "已在大规模数据上完成底座训练、可直接迁移微调的模型权重"},
    "encoder": {"term": "encoder", "pos": "n.", "zh": "编码器", "note": "将原始图像、语音或文本转换为稠密语义特征向量的网络"},
    "decoder": {"term": "decoder", "pos": "n.", "zh": "解码器", "note": "依据上下文表征逐步自回归生成输出序列的网络"},
    "grounding": {"term": "grounding", "pos": "n.", "zh": "视觉定位 / 语义落地", "note": "将文本描述精确锚定到图像中的目标区域或外部可验证事实"},
    "logits": {"term": "logits", "pos": "n.", "zh": "未归一化对数几率", "note": "分类或词表预测头在经过 Softmax 之前的原始实数打分"},
    "manifold": {"term": "manifold", "pos": "n.", "zh": "流形", "note": "高维数据实际分布所在的低维光滑几何子空间"},
    "backpropagation": {"term": "backpropagation", "pos": "n.", "zh": "反向传播", "note": "利用链式法则从输出损失逐层向回计算各层参数梯度"},
    "stochastic": {"term": "stochastic", "pos": "adj.", "zh": "随机的（如 SGD 随机梯度下降）", "note": "每次仅用一小批采样样本估计整体梯度或概率过程"},
    "bayesian": {"term": "Bayesian", "pos": "adj.", "zh": "贝叶斯的", "note": "结合先验分布与观测似然更新后验概率的统计推断范式"},
    "inference": {"term": "inference", "pos": "n.", "zh": "推理（前向预测）", "note": "训练完成后加载模型对新输入做前向计算与生成的过程"},
    "diffusion": {"term": "diffusion model", "pos": "n.", "zh": "扩散模型", "note": "通过学习逐步去噪逆过程从高斯噪声生成高质量图像或视频"},
    "patch": {"term": "image patch", "pos": "n.", "zh": "图像分块（视觉块）", "note": "ViT 将整张图像切分为固定大小（如 14×14）的小块再映射为视觉 Token"},
    "dropout": {"term": "dropout", "pos": "n.", "zh": "随机失活", "note": "训练时随机置零部分神经元以抑制协同过拟合"},
    "pooling": {"term": "pooling", "pos": "n.", "zh": "池化（下采样聚合）", "note": "对局部区域特征取平均或最大值以降低空间分辨率"},
    "convolution": {"term": "convolution", "pos": "n.", "zh": "卷积", "note": "用局部滑动核提取图像或序列的空间/时序平移不变特征"},
    "interleaved": {"term": "interleaved", "pos": "adj.", "zh": "图文交错的", "note": "如 Flamingo 支持在一段上下文里穿插多张图像与文字交替输入"},
    "cascaded": {"term": "cascaded", "pos": "adj.", "zh": "级联的（流水线串联的）", "note": "如传统语音对话将 ASR → LLM → TTS 三模块串联，延迟高且丢失副语言信息"},
    "duplex": {"term": "full-duplex", "pos": "adj.", "zh": "全双工的", "note": "模型支持边听边说、实时打断的自然语音交互模式"},
    "initialization": {"term": "initialization", "pos": "n.", "zh": "参数初始化", "note": "训练起点设定权重初值（如 tanh(0)=0 零初始化保护预训练分布）"},
    "bottleneck": {"term": "bottleneck", "pos": "n.", "zh": "信息瓶颈", "note": "压缩通道维度以过滤冗余信息、提炼关键语义的结构设计"},
    "representation": {"term": "representation", "pos": "n.", "zh": "表征 / 特征表示", "note": "模型将原始数据编码后的高维语义向量"},
    "downstream": {"term": "downstream task", "pos": "adj.", "zh": "下游任务的", "note": "预训练之后针对具体应用场景（问答、分类等）的迁移任务"},
    "zero-shot": {"term": "zero-shot", "pos": "adj.", "zh": "零样本的", "note": "无需任何目标任务微调样例，直接凭借预训练泛化能力完成预测"},
    "few-shot": {"term": "few-shot", "pos": "adj.", "zh": "少样本的", "note": "仅在提示词中给出几个示例即可引导模型完成新任务"},
    "clip": {"term": "CLIP", "pos": "abbr.", "zh": "对比语言-图像预训练模型", "note": "Contrastive Language-Image Pre-training，用大规模图文对对齐视觉与文本嵌入"},
    "flamingo": {"term": "Flamingo", "pos": "n.", "zh": "Flamingo 多模态模型", "note": "DeepMind 提出的视觉语言模型，核心为 Perceiver Resampler 与零初始化门控跨注意力"},
    "llava": {"term": "LLaVA", "pos": "abbr.", "zh": "大型语言与视觉助手", "note": "通过轻量线性/MLP 投影层将 CLIP 视觉特征直接接入大语言模型的经典开源框架"},
    "mllm": {"term": "MLLM", "pos": "abbr.", "zh": "多模态大语言模型", "note": "Multimodal Large Language Model，具备跨模态感知与语言推理的统一大模型"},
    "vlm": {"term": "VLM", "pos": "abbr.", "zh": "视觉语言模型", "note": "Vision-Language Model，联合处理图像与文本输入的多模态模型"},
    "vit": {"term": "ViT", "pos": "abbr.", "zh": "视觉 Transformer", "note": "Vision Transformer，将图像切块为 Patch 序列后直接用 Transformer 编码"},
    "mismatched": {"term": "mismatched", "pos": "adj.", "zh": "错配的 / 不匹配的", "note": "对比学习中同一批次里非对应的图文负样本对"},
    "annotated": {"term": "hand-annotated", "pos": "adj.", "zh": "人工标注的", "note": "依赖人力逐条打标签构造的高成本监督数据"},
    "optimization": {"term": "optimization", "pos": "n.", "zh": "优化（参数寻优）", "note": "通过梯度下降等算法迭代更新模型参数以最小化损失函数"},
    "ctc": {"term": "CTC", "pos": "abbr.", "zh": "联结主义时序分类损失", "note": "用于语音帧与文本序列长度不等时的端到端对齐训练"},
    "rlmf": {"term": "RLMF", "pos": "abbr.", "zh": "混合反馈强化学习", "note": "Lecture 8 中 HuatuoGPT 结合 GPT 与真实医生反馈进行对齐"},
    "retention": {"term": "retention", "pos": "n.", "zh": "留存率", "note": "产品用户在首周后次周继续回来使用的比例"},
    "economics": {"term": "unit economics", "pos": "n.", "zh": "单位经济效益", "note": "单活跃用户月收入（ARPU）与单用户推理/获客成本对比"},
    "pareto": {"term": "Pareto frontier", "pos": "n.", "zh": "帕累托前沿", "note": "在准确率、延迟和成本间无法在不牺牲其一的前提下改善另一者的最优边界"},
    "variance": {"term": "variance", "pos": "n.", "zh": "方差 / 波动范围", "note": "多种子随机试验下结果的离散程度"},
    "heuristic": {"term": "heuristic", "pos": "n./adj.", "zh": "启发式（规则/方法）", "note": "基于经验法则的近似求解策略"},
    "amortized": {"term": "amortized", "pos": "adj.", "zh": "摊销的 / 均摊的", "note": "把一次高开销均摊到多次后续操作中"},
    "generalization": {"term": "generalization", "pos": "n.", "zh": "泛化能力", "note": "模型在未见过的留出测试集上的表现能力"},
    "overfitting": {"term": "overfitting", "pos": "n.", "zh": "过拟合", "note": "过度记住训练集特征导致留出集表现下降"},
    "subspace": {"term": "subspace", "pos": "n.", "zh": "子空间", "note": "多头注意力将表示向量切分投影到的低维空间"},
    "saturation": {"term": "saturation", "pos": "n.", "zh": "饱和", "note": "输入过大导致 softmax 梯度趋近于零的现象"},
    "loophole": {"term": "loophole", "pos": "n.", "zh": "漏洞", "note": "奖励模型中可被策略投机利用的评分缺陷"},
    "calibrated": {"term": "calibrated", "pos": "adj.", "zh": "校准的", "note": "预测概率或难度与真实正确率相一致"},
    "reparameterizes": {"term": "reparameterize", "pos": "v.", "zh": "重参数化", "note": "通过变量代换将原优化目标等价改写为更易解的形式"},
    # 数据挖掘课程高频术语
    "preprocessing": {"term": "data preprocessing", "pos": "n.", "zh": "数据预处理", "note": "对原始数据进行缺失值填充、去噪、缩放与清洗"},
    "standardization": {"term": "standardization", "pos": "n.", "zh": "标准化（Z-score）", "note": "减均值除以标准差，使特征呈零均值单位方差"},
    "outlier": {"term": "outlier", "pos": "n.", "zh": "异常值 / 离群点", "note": "显著偏离主体数据分布的观测样本"},
    "euclidean": {"term": "Euclidean distance", "pos": "n.", "zh": "欧氏距离", "note": "空间两点间各维差值平方和的平方根"},
    "dimensionality": {"term": "dimensionality", "pos": "n.", "zh": "维度（维度灾难）", "note": "特征维度过高导致样本稀疏、距离指标失效"},
    "association": {"term": "association rules", "pos": "n.", "zh": "关联规则", "note": "从交易篮数据发现 X => Y 并发关系"},
    "apriori": {"term": "Apriori", "pos": "n.", "zh": "Apriori 算法", "note": "利用反单调性逐层剪枝挖掘频繁项集的经典算法"},
    "itemset": {"term": "itemset", "pos": "n.", "zh": "项集（频繁项集）", "note": "同时出现在一笔交易中的商品或属性集合"},
    "support": {"term": "support", "pos": "n.", "zh": "支持度", "note": "包含某项集的交易占总交易数的比例"},
    "confidence": {"term": "confidence", "pos": "n.", "zh": "置信度", "note": "条件概率 P(Y|X)，衡量规则 X => Y 的可靠程度"},
    "lift": {"term": "lift", "pos": "n.", "zh": "提升度", "note": "Confidence(X=>Y)/Support(Y)，大于 1 表示正相关"},
    "monotonicity": {"term": "anti-monotonicity", "pos": "n.", "zh": "反单调性", "note": "若项集不频繁，其所有超集也一定不频繁"},
    "pruning": {"term": "pruning", "pos": "n.", "zh": "剪枝", "note": "提前剔除不可能满足阈值或无收益的搜索分支"},
    "superset": {"term": "superset", "pos": "n.", "zh": "超集", "note": "包含当前集合全部元素的更大集合"},
    "clustering": {"term": "clustering", "pos": "n.", "zh": "聚类", "note": "无监督地将相似样本划分到同一簇"},
    "kmeans": {"term": "K-Means", "pos": "n.", "zh": "K均值聚类", "note": "交替分配样本到最近质心并更新均值以最小化 WCSS"},
    "k-means": {"term": "K-Means", "pos": "n.", "zh": "K均值聚类", "note": "交替分配样本到最近质心并更新均值以最小化 WCSS"},
    "centroid": {"term": "centroid", "pos": "n.", "zh": "质心 / 簇中心", "note": "一个聚类簇内所有样本特征向量的平均值"},
    "wcss": {"term": "WCSS", "pos": "abbr.", "zh": "簇内平方误差和", "note": "Within-Cluster Sum of Squares，K-Means 的优化目标"},
    "elbow": {"term": "Elbow Method", "pos": "n.", "zh": "肘部法则", "note": "观察 WCSS 随 K 下降曲线拐点以确定聚类数 K"},
    "optima": {"term": "local optima", "pos": "n.", "zh": "局部最优", "note": "目标函数仅在邻域最优但非全局最优的收敛状态"},
    "cross-validation": {"term": "cross-validation", "pos": "n.", "zh": "交叉验证", "note": "将数据切分 k 折轮流验证以稳健评估泛化误差"},
    "regularization": {"term": "regularization", "pos": "n.", "zh": "正则化", "note": "在损失函数中加入权重惩罚项抑制过拟合"},
    "lasso": {"term": "Lasso (L1)", "pos": "n.", "zh": "L1 正则化 (Lasso)", "note": "使用绝对值惩罚诱导稀疏权重，兼具特征选择作用"},
    "ridge": {"term": "Ridge (L2)", "pos": "n.", "zh": "L2 正则化 (Ridge)", "note": "使用平方和惩罚平滑收缩权重，降低模型方差"},
    "imbalanced": {"term": "imbalanced", "pos": "adj.", "zh": "不平衡的（类别不平衡）", "note": "正负样本数量悬殊，准确率指标会严重失真"},
    "precision": {"term": "precision", "pos": "n.", "zh": "精确率", "note": "预测为正的样本中真正为正的比例"},
    "recall": {"term": "recall", "pos": "n.", "zh": "召回率", "note": "所有真正例中被成功检出的比例"},
    "roc-auc": {"term": "ROC-AUC", "pos": "abbr.", "zh": "ROC 曲线下面积", "note": "衡量二分类器跨所有阈值的排序区分能力"},
    "pca": {"term": "PCA", "pos": "abbr.", "zh": "主成分分析", "note": "Principal Component Analysis，正交投影降维保留最大方差"},
    "eigenvector": {"term": "eigenvector", "pos": "n.", "zh": "特征向量", "note": "线性变换下方向不变、协方差矩阵的主方差方向"},
    "covariance": {"term": "covariance", "pos": "n.", "zh": "协方差（矩阵）", "note": "衡量多维特征两两之间线性联动变化程度"},
    "svd": {"term": "SVD", "pos": "abbr.", "zh": "奇异值分解", "note": "Singular Value Decomposition，常用于矩阵分解与降维"},
}


def normalize_lookup_word(word: str) -> str:
    """对点击的英文单词或复合术语做轻量归一化（保留词间空格），提高词典与术语表命中率。"""
    cleaned = " ".join(re.sub(r"[^a-zA-Z0-9\-\s]", " ", word).split()).casefold().strip("-")
    if not cleaned:
        return ""
    if cleaned in ACADEMIC_DICTIONARY:
        return cleaned
    # 若为单复合词，尝试去复数 / 过去式 / 进行时后缀
    candidates = [cleaned]
    if " " not in cleaned:
        if cleaned.endswith("ies") and len(cleaned) > 4:
            candidates.append(cleaned[:-3] + "y")
        if cleaned.endswith("ied") and len(cleaned) > 4:
            candidates.append(cleaned[:-3] + "y")
        for suffix in ("ing", "ed", "es", "s"):
            if cleaned.endswith(suffix) and len(cleaned) > len(suffix) + 2:
                stem = cleaned[: -len(suffix)]
                candidates.append(stem)
                candidates.append(stem + "e")
    for cand in candidates:
        if cand in ACADEMIC_DICTIONARY:
            return cand
    return cleaned


def lookup_word_offline(
    word: str,
    sentence_en: str = "",
    slide_card: dict[str, Any] | None = None,
    extra_dict_lookup: Any = None,
) -> dict[str, Any]:
    """纯离线点词查询：优先命中内置学术词典与当页 PPT glossary，其次查询全量 77 万 ECDICT SQLite。"""
    raw_clean = " ".join(re.sub(r"[^a-zA-Z0-9\-\s']", " ", word).split()).strip("-'")
    norm_key = normalize_lookup_word(word)
    dict_hit = ACADEMIC_DICTIONARY.get(norm_key)

    slide_glossary_hits: list[str] = []
    slide_bullets: list[str] = []
    slide_title = ""
    if slide_card:
        slide_title = str(slide_card.get("title_en") or slide_card.get("title") or "")
        glossary = slide_card.get("glossary") or {}
        for k, v in glossary.items():
            kf = k.casefold()
            if norm_key and (norm_key in kf or kf in norm_key):
                slide_glossary_hits.append(f"{k} -> {v}")
        # 仅当完整词条与当页术语表都未命中时，再按子词回退查内置词典（避免把 "Z-score standardization" 截断成普通 "standardization"）
        if not dict_hit and not slide_glossary_hits and " " in norm_key:
            for tok in norm_key.split():
                tok_norm = normalize_lookup_word(tok)
                if tok_norm in ACADEMIC_DICTIONARY:
                    dict_hit = ACADEMIC_DICTIONARY[tok_norm]
                    break
        bullets_all = list(slide_card.get("bullets_en") or []) or list(slide_card.get("bullets") or [])
        for b in bullets_all:
            if norm_key and (norm_key in str(b).casefold() or any(t in str(b).casefold() for t in norm_key.split() if len(t) > 3)):
                slide_bullets.append(str(b))

    # 若外部全量词典（ECDICT）可用，同时查出音标与考纲标签，既能增强学术词展示，也能兜底全部普通词
    ecdict_hit: dict[str, Any] | None = None
    if callable(extra_dict_lookup):
        ecdict_hit = extra_dict_lookup(raw_clean or word)

    if dict_hit:
        return {
            "word": raw_clean or word,
            "matched_term": dict_hit["term"],
            "phonetic": (ecdict_hit or {}).get("phonetic", ""),
            "tags": (ecdict_hit or {}).get("tags", []),
            "pos": dict_hit["pos"],
            "zh_meaning": dict_hit["zh"],
            "context_note": dict_hit["note"],
            "slide_title": slide_title,
            "slide_glossary_hits": slide_glossary_hits,
            "slide_bullets": slide_bullets,
            "sentence_en": sentence_en,
            "found_in_dict": True,
            "is_academic_term": True,
            "mode": "offline_dictionary",
        }

    # 若当页 PPT glossary 直接命中但不在内置词典里，也给出准确释义
    if slide_glossary_hits:
        return {
            "word": raw_clean or word,
            "matched_term": raw_clean or word,
            "phonetic": (ecdict_hit or {}).get("phonetic", ""),
            "tags": (ecdict_hit or {}).get("tags", []),
            "pos": "term",
            "zh_meaning": "；".join(slide_glossary_hits),
            "context_note": "来自当前激活 PPT 页术语表。",
            "slide_title": slide_title,
            "slide_glossary_hits": slide_glossary_hits,
            "slide_bullets": slide_bullets,
            "sentence_en": sentence_en,
            "found_in_dict": True,
            "is_academic_term": True,
            "mode": "slide_glossary",
        }

    # 命中全量 ECDICT 77 万词典（普通词 / 通用学术词 / 不规则词形还原）
    if ecdict_hit:
        lemma_hint = f"词形还原自 {ecdict_hit['lemma_from']}" if ecdict_hit.get("lemma_from") else ""
        return {
            "word": raw_clean or word,
            "matched_term": ecdict_hit["term"],
            "phonetic": ecdict_hit.get("phonetic", ""),
            "tags": ecdict_hit.get("tags", []),
            "pos": ecdict_hit.get("pos") or "词典",
            "zh_meaning": ecdict_hit.get("zh", ""),
            "context_note": lemma_hint,
            "slide_title": slide_title,
            "slide_glossary_hits": slide_glossary_hits,
            "slide_bullets": slide_bullets,
            "sentence_en": sentence_en,
            "found_in_dict": True,
            "is_academic_term": False,
            "mode": "ecdict_sqlite",
        }

    return {
        "word": raw_clean or word,
        "matched_term": raw_clean or word,
        "phonetic": "",
        "tags": [],
        "pos": "",
        "zh_meaning": "本地词库未收录该专有名词或新词，将自动调用云端 AI 结合语境解析。",
        "context_note": f"当前句：{sentence_en}" if sentence_en else "",
        "slide_title": slide_title,
        "slide_glossary_hits": slide_glossary_hits,
        "slide_bullets": slide_bullets,
        "sentence_en": sentence_en,
        "found_in_dict": False,
        "is_academic_term": False,
        "mode": "offline_fallback",
    }


def normalize_eval_text(text: str) -> str:
    """统一评测匹配文本格式（仅保留小写字母、数字和汉字），与初版 benchmark.py 保持一致口径。"""
    return "".join(re.findall(r"[a-z0-9\u3400-\u9fff]", text.casefold()))


def evaluate_benchmark_events(
    events: list[dict[str, Any]],
    markers: list[dict[str, Any]],
    trailing_allowance: float = 12.0,
) -> dict[str, Any]:
    """根据回放字幕事件时间线与标准术语区间，计算精度与延迟指标。

    沿用 benchmark.py 的严格时间窗规则：marker['start'] <= seconds <= marker['end'] + trailing_allowance。
    """
    matches: dict[int, dict[str, float]] = defaultdict(dict)
    accumulated_by_lang = {"EN": "", "ZH": ""}

    for ev in events:
        elapsed = float(ev["seconds"])
        lang = str(ev["language"]).upper()
        final = bool(ev.get("final", False))
        text = str(ev.get("text", ""))
        if not text.strip():
            continue

        prev = accumulated_by_lang.get(lang, "")
        accumulated = text if text.startswith(prev) else prev + text
        candidates = (normalize_eval_text(text), normalize_eval_text(accumulated))
        accumulated_by_lang[lang] = "" if final else accumulated

        for idx, marker in enumerate(markers):
            if not (float(marker["start"]) <= elapsed <= float(marker["end"]) + trailing_allowance):
                continue
            terms = [marker["english"]] if lang == "EN" else marker["chinese"]
            if any(normalize_eval_text(t) in cand for t in terms for cand in candidates):
                matches[idx].setdefault(lang, elapsed - float(marker["end"]))
                if final:
                    matches[idx].setdefault(f"{lang}_final", elapsed - float(marker["end"]))

    per_term = []
    bilingual_latencies: list[float] = []
    zh_final_latencies: list[float] = []
    en_hits = 0
    zh_hits = 0

    for idx, marker in enumerate(markers):
        row = matches[idx]
        en_lat = row.get("EN")
        zh_lat = row.get("ZH")
        zh_fin = row.get("ZH_final")
        both_lat = max(en_lat, zh_lat) if (en_lat is not None and zh_lat is not None) else None
        if en_lat is not None:
            en_hits += 1
        if zh_lat is not None:
            zh_hits += 1
        if both_lat is not None:
            bilingual_latencies.append(both_lat)
        if zh_fin is not None:
            zh_final_latencies.append(zh_fin)

        per_term.append(
            {
                "id": marker.get("id", f"term_{idx+1:02d}"),
                "english": marker["english"],
                "en_hit": en_lat is not None,
                "zh_hit": zh_lat is not None,
                "bilingual_hit": both_lat is not None,
                "en_latency_sec": round(en_lat, 3) if en_lat is not None else None,
                "zh_latency_sec": round(zh_lat, 3) if zh_lat is not None else None,
                "bilingual_latency_sec": round(both_lat, 3) if both_lat is not None else None,
                "zh_final_latency_sec": round(zh_fin, 3) if zh_fin is not None else None,
            }
        )

    total = max(1, len(markers))
    sorted_bi = sorted(bilingual_latencies)
    p90_bi = sorted_bi[min(len(sorted_bi) - 1, math.ceil(0.9 * len(sorted_bi)) - 1)] if sorted_bi else None

    return {
        "total_terms": len(markers),
        "en_hits": en_hits,
        "zh_hits": zh_hits,
        "bilingual_hits": len(bilingual_latencies),
        "en_accuracy": round(en_hits / total, 4),
        "zh_accuracy": round(zh_hits / total, 4),
        "bilingual_accuracy": round(len(bilingual_latencies) / total, 4),
        "median_bilingual_latency_sec": round(statistics.median(bilingual_latencies), 3) if bilingual_latencies else None,
        "p90_bilingual_latency_sec": round(p90_bi, 3) if p90_bi is not None else None,
        "median_zh_final_latency_sec": round(statistics.median(zh_final_latencies), 3) if zh_final_latencies else None,
        "per_term": per_term,
    }


def render_latex_booktabs_table(rows: list[dict[str, Any]]) -> str:
    """将消融实验汇总结果直接渲染为符合课程规范的 LaTeX 三线表（booktabs）。"""
    lines = [
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\begin{tabular}{lcccc}",
        r"\toprule",
        r"Condition & EN Term Acc. & ZH Term Acc. & Bilingual Hit & Median Lat. (s) \\",
        r"\midrule",
    ]
    for r in rows:
        label = str(r["label"]).replace("_", r"\_")
        en_acc = f"{r['en_accuracy'] * 100:.1f}\\%"
        zh_acc = f"{r['zh_accuracy'] * 100:.1f}\\%"
        bi_hit = f"{r['bilingual_hits']}/{r['total_terms']}"
        med = f"{r['median_bilingual_latency_sec']:+.2f}" if r.get("median_bilingual_latency_sec") is not None else "--"
        lines.append(f"{label} & {en_acc} & {zh_acc} & {bi_hit} & {med} \\\\")
    lines.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            r"\caption{Controlled ablation on CSC5051 lecture terminology: baseline (Variant A) vs.\ slide-grounded corpus injection (Variant B).}",
            r"\label{tab:ablation}",
            r"\end{table}",
        ]
    )
    return "\n".join(lines)


def calculate_unit_economics(
    monthly_audio_hours_per_user: float = 16.0,
    asr_cny_per_hour: float = 1.20,
    monthly_llm_tokens_k: float = 120.0,
    llm_cny_per_1k_tokens: float = 0.002,
    hosting_cny_per_user: float = 1.50,
    price_tiers_cny: tuple[float, ...] = (9.9, 19.9),
) -> dict[str, Any]:
    """按课程 Track H 公式计算单活跃用户月度成本与不同定价档位的毛利率。"""
    audio_cost = monthly_audio_hours_per_user * asr_cny_per_hour
    llm_cost = monthly_llm_tokens_k * llm_cny_per_1k_tokens
    total_cost = round(audio_cost + llm_cost + hosting_cny_per_user, 2)

    tiers = []
    for price in price_tiers_cny:
        margin = round((price - total_cost) / price, 4) if price > 0 else 0.0
        tiers.append(
            {
                "price_cny": price,
                "gross_profit_cny": round(price - total_cost, 2),
                "gross_margin_pct": round(margin * 100, 1),
            }
        )

    return {
        "assumptions": {
            "monthly_audio_hours_per_user": monthly_audio_hours_per_user,
            "asr_cny_per_hour": asr_cny_per_hour,
            "monthly_llm_tokens_k": monthly_llm_tokens_k,
            "llm_cny_per_1k_tokens": llm_cny_per_1k_tokens,
            "hosting_cny_per_user": hosting_cny_per_user,
        },
        "cost_breakdown_cny": {
            "audio_translation": round(audio_cost, 2),
            "llm_explain": round(llm_cost, 2),
            "hosting": round(hosting_cny_per_user, 2),
            "total_monthly_cost": total_cost,
        },
        "pricing_tiers": tiers,
        "points_pricing_model": {
            "exchange_rate": "1 元 = 100 点（永不过期统一算力池）",
            "signup_free_points": 300,
            "early_bird_discount_pct": 50,
            "early_bird_note": "校园内测阶段现享早鸟 5 折特惠价（原价 2 倍），后续功能与算力升级后将逐步恢复原价",
            "cloud_server_fixed_cost": {
                "monthly_cny": 30.0,
                "plan_example": "轻量云服务器（如阿里云香港 Lighthouse / Zeabur ~¥25-35/月，学生认证券首年可降为 ¥0）",
                "per_user_at_30_mau_cny": 1.0,
                "per_user_at_100_mau_cny": 0.3,
            },
            "recharge_tiers": [
                {"sku_id": "tier_3", "price_cny": 3.0, "original_price_cny": 6.0, "points": 300, "net_cny_per_hour_after_6pct_fee": 1.69},
                {"sku_id": "tier_10", "price_cny": 10.0, "original_price_cny": 20.0, "points": 1050, "net_cny_per_hour_after_6pct_fee": 1.61},
                {"sku_id": "tier_20", "price_cny": 20.0, "original_price_cny": 40.0, "points": 2200, "net_cny_per_hour_after_6pct_fee": 1.54},
            ],
            "unit_rates": {
                "live_audio_per_min": {"points": 3, "cost_cny": 0.018, "gross_margin_pct": 40.0},
                "doc_slide_reflow_per_page": {"points": 1, "cost_cny": 0.0015, "gross_margin_pct": 85.0},
                "photo_reflow_per_image": {"points": 2, "cost_cny": 0.0028, "gross_margin_pct": 86.0},
                "word_lookup": {"points": 0, "cost_cny": 0.0, "gross_margin_pct": 100.0},
            },
        },
    }


def export_session_markdown(
    session_meta: dict[str, Any],
    timeline_items: list[dict[str, Any]],
    confusion_marks: list[dict[str, Any]],
) -> str:
    """将课堂时间轴（字幕 + 发言人切换 + 拍下的 PPT 卡片 + 卡顿标记）导出为飞书风格 Markdown 笔记。"""
    lines = [
        f"# LectureLens 课堂双语笔记 · {session_meta.get('session_id', 'unknown')}",
        "",
        f"- **实验组别**：Variant {session_meta.get('ab_variant', 'B')} | **语音引擎**：`{session_meta.get('provider', 'mock')}`",
        f"- **记录时间**：{session_meta.get('created_at', '')} | **累计时长**：{float(session_meta.get('duration_sec', 0.0)):.1f}s",
        "",
        "## 一、课堂图文时间轴",
        "",
    ]

    speaker_idx = 1
    for item in timeline_items:
        kind = item.get("kind")
        ts = float(item.get("timestamp_sec", 0.0))
        mm_ss = f"{int(ts // 60):02d}:{int(ts % 60):02d}"

        if kind == "slide":
            title = item.get("title", "课堂 PPT 卡片")
            lines.append(f"### [{mm_ss}] 📄 PPT：{title}")
            for b in item.get("bullets") or []:
                lines.append(f"- {b}")
            glossary = item.get("glossary") or {}
            if glossary:
                pairs = " · ".join(f"`{k}`={v}" for k, v in list(glossary.items())[:8])
                lines.append(f"- **本页术语表**：{pairs}")
            lines.append("")
        elif kind == "subtitle":
            if item.get("speaker_changed"):
                speaker_idx += 1
                lines.append(f"> **发言人切换（Speaker {speaker_idx}）**")
            en_text = item.get("en_text", "").strip()
            zh_text = item.get("zh_text", "").strip()
            if en_text or zh_text:
                lines.append(f"**[{mm_ss}]** {en_text}")
                if zh_text:
                    lines.append(f"-> {zh_text}")
                if item.get("student_note"):
                    lines.append(f"- ✏️ 我的批注：{item['student_note']}")
                lines.append("")

    lines.extend(["## 二、课堂「卡顿点」集中复盘", ""])
    if not confusion_marks:
        lines.append("本次听课未标记卡顿点。")
    else:
        for i, mark in enumerate(confusion_marks, 1):
            ts = float(mark.get("timestamp_sec", 0.0))
            mm_ss = f"{int(ts // 60):02d}:{int(ts % 60):02d}"
            lines.append(f"### {i}. 卡顿点 [{mm_ss}]")
            if mark.get("context_en"):
                lines.append(f"- **英文原句**：{mark['context_en']}")
            if mark.get("context_zh"):
                lines.append(f"- **参考译文**：{mark['context_zh']}")
            if mark.get("ai_explanation"):
                lines.append(f"- **课后精讲**：{mark['ai_explanation']}")
            lines.append("")

    return "\n".join(lines).strip() + "\n"
