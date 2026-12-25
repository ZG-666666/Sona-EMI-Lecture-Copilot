"""LectureLens 本地全量英汉词典查询引擎（基于开源 skywind3000/ECDICT SQLite）。

职责边界：
- 纯逻辑辅助：考纲标签中文映射、释义词性提取、英文词干候选生成；
- 轻量只读 IO：`EcdictStore` 封装 SQLite B-Tree 索引查询与不规则词形还原（< 1ms），无词库文件时平滑降级返回 None。
"""

from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

# ECDICT 考纲标签 -> 简洁中文徽章
_TAG_LABELS: dict[str, str] = {
    "zk": "中考",
    "gk": "高考",
    "cet4": "四级",
    "cet6": "六级",
    "ky": "考研",
    "toefl": "托福",
    "ielts": "雅思",
    "gre": "GRE",
}
_TAG_ORDER = ("cet4", "cet6", "ky", "toefl", "ielts", "gre", "gk", "zk")
_POS_PREFIX_RX = re.compile(r"^([a-z]{1,5}\.)\s*", re.IGNORECASE)
_PURE_INFLECTION_RX = re.compile(
    r"^[a-zA-Z\-\s']{1,32}的(?:过去式|过去分词|复数|现在分词|第三人称单数|比较级|最高级|变形)[，,、\s和及与过去分词现在式复数单数]*$"
)


def format_ecdict_tags(raw_tag: str) -> list[str]:
    """将 ECDICT 空格分隔标签转为有序中文考纲徽章列表。"""
    if not raw_tag:
        return []
    parts = set(raw_tag.strip().lower().split())
    return [_TAG_LABELS[k] for k in _TAG_ORDER if k in parts]


def extract_pos_summary(translation: str) -> str:
    """从 ECDICT 多行中文释义中提炼主词性标签（例如 n. / v. / adj.）。"""
    if not translation:
        return ""
    found: list[str] = []
    for line in translation.splitlines():
        m = _POS_PREFIX_RX.match(line.strip())
        if m:
            p = m.group(1).lower()
            if p not in found:
                found.append(p)
        if len(found) >= 2:
            break
    return " / ".join(found)


def generate_stem_candidates(word: str) -> list[str]:
    """针对单英文词生成常见规则词形还原候选（作为 lemmas 不规则表的补充）。"""
    if not word or " " in word:
        return []
    cands: list[str] = []
    if word.endswith("ies") and len(word) > 4:
        cands.append(word[:-3] + "y")
    if word.endswith("ied") and len(word) > 4:
        cands.append(word[:-3] + "y")
    if word.endswith("ves") and len(word) > 4:
        cands.append(word[:-3] + "f")
        cands.append(word[:-3] + "fe")
    for suffix in ("ing", "ed", "es", "s", "ly", "er", "est"):
        if word.endswith(suffix) and len(word) > len(suffix) + 2:
            stem = word[: -len(suffix)]
            cands.append(stem)
            cands.append(stem + "e")
            # 处理双写尾辅音（如 running -> run, stopped -> stop）
            if len(stem) >= 3 and stem[-1] == stem[-2]:
                cands.append(stem[:-1])
    # 去重保序
    seen: set[str] = {word}
    ordered: list[str] = []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


class EcdictStore:
    """只读 SQLite 全量 ECDICT 查询器（支持 ~77 万词条 + 不规则词形还原）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._word_count: int | None = None

    @property
    def available(self) -> bool:
        return self.db_path.exists() and self.db_path.stat().st_size > 4096

    def _get_conn(self) -> sqlite3.Connection | None:
        if not self.available:
            return None
        if self._conn is None:
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._conn.execute("PRAGMA cache_size = -8000")  # ~8MB 页缓存，常驻高频 B-Tree 节点
        return self._conn

    def word_count(self) -> int:
        with self._lock:
            if self._word_count is not None:
                return self._word_count
            conn = self._get_conn()
            if conn is None:
                return 0
            row = conn.execute("SELECT COUNT(*) FROM stardict").fetchone()
            self._word_count = int(row[0]) if row else 0
            return self._word_count

    def _query_exact(self, conn: sqlite3.Connection, sw: str) -> tuple[str, str, str, str, str] | None:
        return conn.execute(
            "SELECT sw, word, phonetic, translation, tag FROM stardict WHERE sw = ? LIMIT 1",
            (sw,),
        ).fetchone()

    def _query_lemma(self, conn: sqlite3.Connection, form: str) -> str | None:
        row = conn.execute("SELECT base_sw FROM lemmas WHERE form = ? LIMIT 1", (form,)).fetchone()
        return str(row[0]) if row else None

    def lookup(self, raw_word: str) -> dict[str, Any] | None:
        """按 精确匹配 -> 不规则词形表 -> 规则词干 顺序查询，命中返回结构化字典项。"""
        cleaned = " ".join(re.sub(r"[^a-zA-Z0-9\-\s']", " ", raw_word or "").split()).casefold().strip("-'")
        if not cleaned:
            return None

        with self._lock:
            conn = self._get_conn()
            if conn is None:
                return None

            row = self._query_exact(conn, cleaned)
            lemma_from = ""

            if row is None:
                base_sw = self._query_lemma(conn, cleaned)
                if base_sw:
                    row = self._query_exact(conn, base_sw)
                    if row is not None:
                        lemma_from = cleaned

            if row is None:
                for cand in generate_stem_candidates(cleaned):
                    row = self._query_exact(conn, cand)
                    if row is not None:
                        lemma_from = cleaned
                        break
                    base_sw = self._query_lemma(conn, cand)
                    if base_sw:
                        row = self._query_exact(conn, base_sw)
                        if row is not None:
                            lemma_from = cleaned
                            break

            if row is None:
                return None

            matched_sw, disp_word, phonetic, translation, raw_tag = row

            # 若直接命中的词条仅写着“xxx的过去式/复数”而未给出原词释义，自动补全原型释义，避免学生还要二次查原型
            if not lemma_from and len(translation) <= 40 and _PURE_INFLECTION_RX.match(translation.strip()):
                base_sw = self._query_lemma(conn, cleaned)
                if base_sw and base_sw != matched_sw:
                    base_row = self._query_exact(conn, base_sw)
                    if base_row is not None:
                        _b_sw, b_word, b_phon, b_zh, b_tag = base_row
                        translation = f"{translation.strip()}\n【原型 {b_word}】{b_zh}"
                        if not phonetic and b_phon:
                            phonetic = b_phon
                        if not raw_tag and b_tag:
                            raw_tag = b_tag

            return {
                "term": disp_word,
                "phonetic": phonetic,
                "pos": extract_pos_summary(translation),
                "zh": translation,
                "tags": format_ecdict_tags(raw_tag),
                "raw_tag": raw_tag,
                "lemma_from": lemma_from if matched_sw != cleaned else "",
                "source": "ecdict_sqlite",
            }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
