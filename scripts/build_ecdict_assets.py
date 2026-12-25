"""下载开源 skywind3000/ECDICT（MIT 协议）并构建 LectureLens 双层极速词库。

产出两个文件：
1. data/ecdict.db：全量 ~77 万词条精简 SQLite 索引库（含不规则词形还原表 lemmas，查询 < 1ms）
2. web/dict_core.json.gz：面向手机浏览器静默缓存的 ~2.6 万核心/考纲/学术高频词包（gzip ~1.2MB，0ms 瞬弹）
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"
CACHE_ZIP = DATA_DIR / "_ecdict_master.zip"
OUT_DB = DATA_DIR / "ecdict.db"
OUT_CORE_GZ = WEB_DIR / "dict_core.json.gz"

ECDICT_ZIP_URLS = [
    "https://github.com/skywind3000/ECDICT/archive/refs/heads/master.zip",
    "https://codeload.github.com/skywind3000/ECDICT/zip/refs/heads/master",
]

# 需要进入前端 0ms 核心包的考纲/权威标签
EXAM_TAGS = {"zk", "gk", "cet4", "cet6", "ky", "toefl", "ielts", "gre"}
# 不规则词形还原前缀代码（ECDICT exchange 字段约定：p=过去式, d=过去分词, i=现在分词, 3=三单, r=比较级, t=最高级, s=复数, 0=原型）
VALID_LEMMA_CODES = {"p", "d", "i", "3", "r", "t", "s"}


def _clean_key(word: str) -> str:
    return " ".join(word.strip().split()).casefold()


def _parse_int(val: str) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _compact_zh(translation: str, max_lines: int = 4, max_chars: int = 120) -> str:
    """提炼简洁的中文释义，保留核心词性与前几条主要意思，去除冗余空白。"""
    if not translation:
        return ""
    raw_lines = [ln.strip() for ln in translation.replace("\\n", "\n").splitlines() if ln.strip()]
    picked: list[str] = []
    total_len = 0
    for ln in raw_lines:
        if len(picked) >= max_lines:
            break
        if total_len + len(ln) > max_chars and picked:
            break
        picked.append(ln)
        total_len += len(ln)
    return "\n".join(picked)


def _download_ecdict_zip(target: Path) -> None:
    if target.exists() and target.stat().st_size > 5_000_000:
        print(f"[ECDICT] 复用已下载压缩包: {target} ({target.stat().st_size / 1048576:.2f} MB)")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in ECDICT_ZIP_URLS:
        try:
            print(f"[ECDICT] 正在下载开源词库: {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "LectureLens/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                tmp = target.with_suffix(".tmp")
                downloaded = 0
                t0 = time.monotonic()
                with tmp.open("wb") as f:
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if downloaded % (5 * 1048576) < 262144:
                            print(f"  已下载 {downloaded / 1048576:.1f} MB ({time.monotonic() - t0:.1f}s)...")
                tmp.replace(target)
                print(f"[ECDICT] 下载完成: {downloaded / 1048576:.2f} MB，耗时 {time.monotonic() - t0:.1f}s")
                return
        except Exception as exc:
            last_err = exc
            print(f"[ECDICT] 下载源失败 ({url}): {exc}")
    raise RuntimeError(f"无法下载 ECDICT 词库: {last_err}")


def _extract_lemma_pairs(base_sw: str, exchange: str) -> list[tuple[str, str]]:
    """从 ECDICT exchange 字段解析变形词 -> 原型词映射（例如 matrices->matrix, ran->run）。"""
    if not exchange or not base_sw:
        return []
    pairs: list[tuple[str, str]] = []
    for part in exchange.split("/"):
        if ":" not in part:
            continue
        code, form = part.split(":", 1)
        code = code.strip()
        form_sw = _clean_key(form)
        if not form_sw or form_sw == base_sw:
            continue
        if code in VALID_LEMMA_CODES:
            pairs.append((form_sw, base_sw))
        elif code == "0":
            # 0:原型 表示当前词是该原型的变形（例如 ran 的 exchange 含 0:run）
            pairs.append((base_sw, form_sw))
    return pairs


def _should_include_in_core(
    sw: str,
    tag_str: str,
    oxford: int,
    collins: int,
    bnc: int,
    frq: int,
    translation: str,
) -> bool:
    """判定词条是否收入前端 0ms 核心包（约 2.4 万~2.8 万词，覆盖大学英文课 99.5%+ 用词）。"""
    if not translation or not sw or len(sw) > 28:
        return False
    # 排除过长的多词短语，专注高频单词与常见连字符复合词
    if " " in sw:
        return False
    if not re.fullmatch(r"[a-z][a-z\-']*", sw):
        return False
    tags = set(tag_str.split()) if tag_str else set()
    if tags & EXAM_TAGS:
        return True
    if oxford == 1 or collins >= 1:
        return True
    if (0 < frq <= 20000) or (0 < bnc <= 20000):
        return True
    return False


def build_assets(zip_path: Path = CACHE_ZIP) -> dict[str, int | float]:
    t0 = time.monotonic()
    _download_ecdict_zip(zip_path)

    tmp_db = OUT_DB.with_suffix(".db.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    conn = sqlite3.connect(tmp_db)
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA journal_mode = MEMORY")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(
        """
        CREATE TABLE stardict (
            sw TEXT PRIMARY KEY,
            word TEXT NOT NULL,
            phonetic TEXT NOT NULL,
            translation TEXT NOT NULL,
            tag TEXT NOT NULL,
            exchange TEXT NOT NULL,
            rank INTEGER NOT NULL
        ) WITHOUT ROWID
        """
    )
    conn.execute(
        """
        CREATE TABLE lemmas (
            form TEXT PRIMARY KEY,
            base_sw TEXT NOT NULL
        ) WITHOUT ROWID
        """
    )

    core_words: dict[str, list[str]] = {}
    core_lemmas: dict[str, str] = {}
    all_lemmas: dict[str, tuple[str, int]] = {}  # form -> (base_sw, rank)
    word_rows: list[tuple[str, str, str, str, str, str, int]] = []
    seen_sw: dict[str, int] = {}

    total_rows = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        csv_members = [m for m in zf.namelist() if m.endswith("ecdict.csv") or m.endswith("stardict.csv")]
        if not csv_members:
            raise RuntimeError(f"压缩包中未找到 ecdict.csv: {zf.namelist()[:10]}")
        # 选择最大的 csv（完整版 77 万词，而非 mini）
        csv_member = max(csv_members, key=lambda n: zf.getinfo(n).file_size)
        print(f"[ECDICT] 解析词典源文件: {csv_member} ({zf.getinfo(csv_member).file_size / 1048576:.2f} MB)")

        with zf.open(csv_member, "r") as raw_f:
            reader = csv.DictReader(io.TextIOWrapper(raw_f, encoding="utf-8-sig", errors="replace"))
            for row in reader:
                word = (row.get("word") or "").strip()
                translation = (row.get("translation") or "").strip()
                if not word or not translation:
                    continue
                sw = _clean_key(word)
                if not sw:
                    continue

                phonetic = (row.get("phonetic") or "").strip()
                tag = (row.get("tag") or "").strip()
                exchange = (row.get("exchange") or "").strip()
                oxford = _parse_int(row.get("oxford") or "0")
                collins = _parse_int(row.get("collins") or "0")
                bnc = _parse_int(row.get("bnc") or "0")
                frq = _parse_int(row.get("frq") or "0")
                # 综合词频秩（越小越常用，0 表示低频）
                rank_candidates = [x for x in (frq, bnc) if x > 0]
                rank = min(rank_candidates) if rank_candidates else 999999

                zh_clean = _compact_zh(translation, max_lines=5, max_chars=200)
                if not zh_clean:
                    continue

                # 同 sw 冲突时优先保留词频更高或小写常规词形
                prev_rank = seen_sw.get(sw)
                if prev_rank is not None and prev_rank <= rank:
                    continue
                seen_sw[sw] = rank
                word_rows.append((sw, word, phonetic, zh_clean, tag, exchange, rank))
                total_rows += 1

                for form_sw, base_sw in _extract_lemma_pairs(sw, exchange):
                    prev_l = all_lemmas.get(form_sw)
                    if prev_l is None or rank < prev_l[1]:
                        all_lemmas[form_sw] = (base_sw, rank)

                if _should_include_in_core(sw, tag, oxford, collins, bnc, frq, zh_clean):
                    zh_mini = _compact_zh(translation, max_lines=3, max_chars=90)
                    core_words[sw] = [phonetic, zh_mini, tag]

                if len(word_rows) >= 50000:
                    conn.executemany(
                        "INSERT OR REPLACE INTO stardict(sw, word, phonetic, translation, tag, exchange, rank) VALUES (?,?,?,?,?,?,?)",
                        word_rows,
                    )
                    word_rows.clear()

    if word_rows:
        conn.executemany(
            "INSERT OR REPLACE INTO stardict(sw, word, phonetic, translation, tag, exchange, rank) VALUES (?,?,?,?,?,?,?)",
            word_rows,
        )
        word_rows.clear()

    # 仅保留指向已收录原型的词形映射，并同步填充前端核心包的轻量变形表
    lemma_rows: list[tuple[str, str]] = []
    for form_sw, (base_sw, _r) in all_lemmas.items():
        if base_sw in seen_sw:
            lemma_rows.append((form_sw, base_sw))
            if base_sw in core_words and form_sw not in core_words and " " not in form_sw:
                core_lemmas[form_sw] = base_sw

    conn.executemany("INSERT OR REPLACE INTO lemmas(form, base_sw) VALUES (?,?)", lemma_rows)
    conn.commit()
    conn.execute("ANALYZE")
    conn.close()

    if OUT_DB.exists():
        OUT_DB.unlink()
    tmp_db.replace(OUT_DB)

    # 写出前端 0ms 极速核心包（gzip 最高压缩比）
    payload = {
        "v": 1,
        "count": len(core_words),
        "w": core_words,
        "l": core_lemmas,
    }
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT_CORE_GZ, "wb", compresslevel=9) as gz:
        gz.write(raw_json)

    # 清理临时大 zip，避免多占 ~25MB 磁盘
    try:
        zip_path.unlink()
    except OSError:
        pass

    db_mb = round(OUT_DB.stat().st_size / 1048576, 2)
    gz_mb = round(OUT_CORE_GZ.stat().st_size / 1048576, 2)
    elapsed = round(time.monotonic() - t0, 1)
    print(
        f"[ECDICT] 构建完成（耗时 {elapsed}s）！\n"
        f"  - 全量 SQLite 库: {OUT_DB} -> {len(seen_sw):,} 词条 + {len(lemma_rows):,} 词形映射 ({db_mb} MB)\n"
        f"  - 前端 0ms 核心包: {OUT_CORE_GZ} -> {len(core_words):,} 词条 + {len(core_lemmas):,} 变形 ({gz_mb} MB gzip)"
    )
    return {
        "total_words": len(seen_sw),
        "total_lemmas": len(lemma_rows),
        "core_words": len(core_words),
        "core_lemmas": len(core_lemmas),
        "db_mb": db_mb,
        "core_gz_mb": gz_mb,
    }


if __name__ == "__main__":
    build_assets()
