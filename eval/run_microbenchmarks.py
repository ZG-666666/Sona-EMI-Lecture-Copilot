"""Sona 端到端组件微基准、盲标时间窗对比与单位经济核算脚本。

包含四组可复现实验（纯逻辑与实测数据驱动，无模拟假数）：
1. 双层离线词典性能：前端 0.93 MB gzip 核心包规模 + 本地 77 万 ECDICT SQLite 1,000 次查询延迟；
2. 零依赖纯标准库文档解析器（.pptx / .txt）：内存构造 5 页含表格课件的解析耗时；
3. 盲标时间窗 [-8s, +2s] vs. 屏幕尾句基线：基于真实 volc_sauc 流式事件日志模拟学生滞后打标召回率；
4. Track H 单位经济精确核算：直接读取 lecturelens/billing.py 单一数据源 SKU 与费率。
"""

from __future__ import annotations

import gzip
import io
import json
import statistics
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.billing import BILLING_RATES_MP, MILLI_PER_POINT, RECHARGE_SKUS, SIGNUP_BONUS_POINTS  # noqa: E402
from lecturelens.core import bind_mark_to_segments, lookup_word_offline, normalize_eval_text  # noqa: E402
from lecturelens.dictionary import EcdictStore  # noqa: E402
from lecturelens.doc_parser import parse_document_bytes  # noqa: E402


def _inspect_core_dict_bundle(gz_path: Path) -> dict[str, Any]:
    """统计前端压缩词库包 web/dict_core.json.gz 的精确字节数与词条规模。"""
    if not gz_path.exists():
        return {"exists": False}
    raw_gz = gz_path.read_bytes()
    decoded = json.loads(gzip.decompress(raw_gz).decode("utf-8"))
    words = decoded.get("w") or decoded.get("words") or {}
    lemmas = decoded.get("l") or decoded.get("lemmas") or {}
    return {
        "exists": True,
        "gzip_bytes": len(raw_gz),
        "gzip_mb": round(len(raw_gz) / (1024 * 1024), 3),
        "headwords": len(words),
        "lemmas": len(lemmas),
    }


def _bench_dictionary(queries: list[str], total_iters: int = 1000) -> dict[str, Any]:
    """压测双层离线查词延迟（学术内置词典 + 77 万 ECDICT SQLite）。"""
    ecdict_path = ROOT / "data" / "ecdict.db"
    store = EcdictStore(ecdict_path) if ecdict_path.exists() else None
    extra_lookup = store.lookup if (store and store.available) else None

    # 预热 SQLite 页缓存，反映课堂连续点词真实体感
    for q in queries[:10]:
        lookup_word_offline(q, extra_dict_lookup=extra_lookup)

    lat_ms: list[float] = []
    mode_counts: dict[str, int] = {}
    for i in range(total_iters):
        q = queries[i % len(queries)]
        t0 = time.perf_counter()
        res = lookup_word_offline(q, extra_dict_lookup=extra_lookup)
        lat_ms.append((time.perf_counter() - t0) * 1000.0)
        mode = str(res.get("mode", "unknown"))
        mode_counts[mode] = mode_counts.get(mode, 0) + 1

    lat_sorted = sorted(lat_ms)
    p50 = statistics.median(lat_sorted)
    p99 = lat_sorted[min(len(lat_sorted) - 1, int(0.99 * len(lat_sorted)))]
    db_size_mb = round(ecdict_path.stat().st_size / (1024 * 1024), 2) if ecdict_path.exists() else 0.0
    total_entries = None
    if store and store.available:
        try:
            total_entries = int(store.word_count())
        except Exception as exc:
            raise RuntimeError(f"读取 ECDICT 词条数失败: {exc}") from exc

    return {
        "bundle": _inspect_core_dict_bundle(ROOT / "web" / "dict_core.json.gz"),
        "ecdict_available": bool(store and store.available),
        "ecdict_db_mb": db_size_mb,
        "ecdict_words": total_entries,
        "total_queries": total_iters,
        "unique_queries": len(queries),
        "mean_ms": round(statistics.mean(lat_ms), 4),
        "median_ms": round(p50, 4),
        "p99_ms": round(p99, 4),
        "mode_counts": mode_counts,
    }


def _build_synthetic_pptx(num_slides: int = 5) -> bytes:
    """用标准库 zipfile 生成含标题、要点和表格的测试 PPTX 字节流（零第三方依赖）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(1, num_slides + 1):
            xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                "<p:cSld><p:spTree>"
                f"<p:sp><p:txBody><a:p><a:r><a:t>Slide {i}: Attention Efficiency &amp; GRPO</a:t></a:r></a:p>"
                "<a:p><a:r><a:t>FlashAttention tiles Q, K, V blocks inside on-chip SRAM.</a:t></a:r></a:p>"
                "<a:p><a:r><a:t>GRPO replaces the critic baseline with group normalization.</a:t></a:r></a:p>"
                "</p:txBody></p:sp>"
                "<p:graphicFrame><a:graphic><a:graphicData><a:tbl>"
                "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>Method</a:t></a:r></a:p></a:txBody></a:tc>"
                "<a:tc><a:txBody><a:p><a:r><a:t>HBM</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
                "<a:tr><a:tc><a:txBody><a:p><a:r><a:t>PPO-7B</a:t></a:r></a:p></a:txBody></a:tc>"
                "<a:tc><a:txBody><a:p><a:r><a:t>112 GB</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
                "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
                "</p:spTree></p:cSld></p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{i}.xml", xml)
    return buf.getvalue()


def _bench_doc_parser(iters: int = 50) -> dict[str, Any]:
    """压测零依赖纯标准库 PPTX 解析耗时。"""
    pptx_bytes = _build_synthetic_pptx(5)
    lat_ms: list[float] = []
    parsed_pages = 0
    for _ in range(iters):
        t0 = time.perf_counter()
        doc_type, pages = parse_document_bytes("benchmark_deck.pptx", pptx_bytes)
        lat_ms.append((time.perf_counter() - t0) * 1000.0)
        parsed_pages = len(pages)
    lat_sorted = sorted(lat_ms)
    return {
        "doc_type": doc_type,
        "slides": parsed_pages,
        "fixture_bytes": len(pptx_bytes),
        "iterations": iters,
        "mean_ms": round(statistics.mean(lat_ms), 3),
        "median_ms": round(statistics.median(lat_sorted), 3),
        "p99_ms": round(lat_sorted[min(len(lat_sorted) - 1, int(0.99 * len(lat_sorted)))], 3),
    }


def _reconstruct_segments_from_trace(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从真实 SAUC 流式事件日志重构定稿字幕段（带首现时间、定稿时间与双语文本）。"""
    by_uid: dict[str, dict[str, Any]] = {}
    fallback_seq = 0
    for ev in events:
        lang = str(ev.get("language", "")).upper()
        sec = float(ev.get("seconds", 0.0))
        txt = str(ev.get("text", "")).strip()
        fin = bool(ev.get("final", False))
        uid = ev.get("utterance_id")
        if not uid:
            if lang == "EN" and fin:
                fallback_seq += 1
            uid = f"fb_{fallback_seq}"
        rec = by_uid.setdefault(
            str(uid),
            {
                "seg_id": len(by_uid) + 1,
                "start_sec": sec,
                "end_sec": sec,
                "en_final_sec": None,
                "zh_final_sec": None,
                "en_text": "",
                "zh_text": "",
            },
        )
        rec["start_sec"] = min(rec["start_sec"], sec)
        rec["end_sec"] = max(rec["end_sec"], sec)
        if lang == "EN" and txt:
            rec["en_text"] = txt
            if fin:
                rec["en_final_sec"] = sec
        elif lang == "ZH" and txt:
            rec["zh_text"] = txt
            if fin:
                rec["zh_final_sec"] = sec

    segs = list(by_uid.values())
    segs.sort(key=lambda s: s["start_sec"])
    for idx, s in enumerate(segs, start=1):
        s["seg_id"] = idx
        if s["en_final_sec"] is None:
            s["en_final_sec"] = s["end_sec"]
    return segs


def _bench_blind_mark_recall(trace_path: Path, markers_path: Path) -> dict[str, Any]:
    """在真实 SAUC 事件流上对比「屏幕尾句直绑基线」与「[-8s, +2s] 硬件音频时钟盲标」。"""
    if not trace_path.exists():
        return {"available": False, "reason": f"未找到真实事件日志: {trace_path}"}

    events = json.loads(trace_path.read_text(encoding="utf-8"))
    markers = json.loads(markers_path.read_text(encoding="utf-8"))
    segments = _reconstruct_segments_from_trace(events)

    delays = [-1.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    curve: list[dict[str, Any]] = []

    for dt in delays:
        naive_hits = 0
        primary_hits = 0
        window_hits = 0
        for m in markers:
            target_norm = normalize_eval_text(m["english"])
            t_tap = float(m["end"]) + dt

            # 基线：按下瞬间取屏幕上「已定稿的最后一条字幕」（无定稿则失配）
            visible_final = [s for s in segments if s["en_final_sec"] is not None and s["en_final_sec"] <= t_tap]
            if visible_final:
                last_seg = max(visible_final, key=lambda s: s["en_final_sec"])
                if target_norm in normalize_eval_text(last_seg["en_text"]):
                    naive_hits += 1

            # 实验组：按下瞬间记录音频时钟 [max(0, t_tap - 8), t_tap + 2]，待异步字幕齐备后回绑
            mark = bind_mark_to_segments(
                {
                    "mark_id": f"sim_{m['id']}_{dt}",
                    "timestamp_sec": t_tap,
                    "anchor_sec": t_tap,
                    "window_start": max(0.0, t_tap - 8.0),
                    "window_end": t_tap + 2.0,
                },
                segments,
            )
            if target_norm in normalize_eval_text(mark.get("context_en", "")):
                primary_hits += 1
            matched_ids = set(mark.get("matched_seg_ids") or [])
            win_text = " ".join(s["en_text"] for s in segments if s["seg_id"] in matched_ids)
            if target_norm in normalize_eval_text(win_text):
                window_hits += 1

        n = len(markers)
        curve.append(
            {
                "delay_sec": dt,
                "naive_tail_hits": naive_hits,
                "naive_tail_recall": round(naive_hits / n, 4),
                "primary_anchor_hits": primary_hits,
                "primary_anchor_recall": round(primary_hits / n, 4),
                "audio_clock_hits": window_hits,
                "audio_clock_recall": round(window_hits / n, 4),
                "total": n,
            }
        )

    return {
        "available": True,
        "trace_file": trace_path.relative_to(ROOT).as_posix(),
        "reconstructed_segments": len(segments),
        "total_markers": len(markers),
        "curve": curve,
    }


def _compute_unit_economics_from_billing() -> dict[str, Any]:
    """严格基于 lecturelens/billing.py 单一数据源计算单位经济表与云服务器摊销。"""
    pts_per_hour = (BILLING_RATES_MP["live_audio_per_sec"] * 3600) / MILLI_PER_POINT
    sauc_cny_per_hour = 1.00  # 火山流式语音识别 2.0 官方刊例价 1.00 元/小时
    ark_mt_cny_per_hour = 0.14  # Doubao-Seed-2.1-lite（0.0008/0.0027 元/千 tokens），按 9k 词/h 估算增量翻译+总结
    total_cogs_per_hour = round(sauc_cny_per_hour + ark_mt_cny_per_hour, 2)
    afdian_fee_rate = 0.06
    cloud_monthly_cny = 30.0  # Railway / HK 轻量容器约 ¥25-35/月

    skus_out = []
    for sku_id, sku in RECHARGE_SKUS.items():
        price = float(sku["price_cny"])
        orig_price = float(sku["original_price_cny"])
        points = int(sku["points"])
        hours = points / pts_per_hour
        gross_rev_per_h = price / hours
        net_rev_per_h = gross_rev_per_h * (1.0 - afdian_fee_rate)
        margin_per_h = (net_rev_per_h - total_cogs_per_hour) / net_rev_per_h * 100.0
        skus_out.append(
            {
                "sku_id": sku_id,
                "price_cny": price,
                "original_price_cny": orig_price,
                "points": points,
                "hours_covered": round(hours, 2),
                "gross_cny_per_hour": round(gross_rev_per_h, 2),
                "net_cny_per_hour_after_6pct": round(net_rev_per_h, 2),
                "cogs_cny_per_hour": total_cogs_per_hour,
                "gross_margin_pct": round(margin_per_h, 1),
            }
        )

    amortization = [
        {"mau": n, "fixed_cloud_per_user_cny": round(cloud_monthly_cny / n, 2)}
        for n in (10, 30, 100, 500)
    ]
    return {
        "signup_free_points": SIGNUP_BONUS_POINTS,
        "points_per_hour": pts_per_hour,
        "sauc_cny_per_hour": sauc_cny_per_hour,
        "ark_mt_summary_cny_per_hour_est": ark_mt_cny_per_hour,
        "total_variable_cogs_per_hour_cny": total_cogs_per_hour,
        "afdian_fee_rate": afdian_fee_rate,
        "cloud_monthly_fixed_cny": cloud_monthly_cny,
        "skus": skus_out,
        "hosting_amortization": amortization,
    }


def main() -> None:
    catalog_path = ROOT / "data" / "benchmark" / "csc5051_50terms_catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    queries = [str(item.get("english", "")).strip() for item in catalog if item.get("english")]
    # 补充 10 个真实学术课堂高频词以覆盖 ECDICT 全量回退层
    queries.extend(
        [
            "heterogeneous",
            "hallucination",
            "orthogonality",
            "differentiability",
            "homoscedasticity",
            "ubiquitous",
            "empirical",
            "convergence",
            "ablation",
            "amortization",
        ]
    )

    clean_b_trace = ROOT / "data" / "benchmark" / "traces" / "volc_sauc_clean_B_seed1.json"
    markers_path = ROOT / "data" / "benchmark" / "csc5051_terms_eval.json"

    summary = {
        "dictionary": _bench_dictionary(queries, total_iters=1000),
        "doc_parser": _bench_doc_parser(iters=50),
        "blind_mark_recall": _bench_blind_mark_recall(clean_b_trace, markers_path),
        "unit_economics": _compute_unit_economics_from_billing(),
    }

    out_path = ROOT / "data" / "benchmark" / "microbenchmarks_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=== 微基准与商业核算结果 ===")
    d = summary["dictionary"]
    print(f"Dict: bundle={d['bundle']['gzip_mb']} MB ({d['bundle']['headwords']} words), ecdict={d['ecdict_words']} words, mean={d['mean_ms']}ms, p99={d['p99_ms']}ms, modes={d['mode_counts']}")
    dp = summary["doc_parser"]
    print(f"DocParser: {dp['slides']}-slide PPTX mean={dp['mean_ms']}ms, p99={dp['p99_ms']}ms")
    bm = summary["blind_mark_recall"]
    if bm.get("available"):
        print(f"BlindMark ({bm['reconstructed_segments']} live segs):")
        for row in bm["curve"]:
            print(f"  dt={row['delay_sec']:+.1f}s | NaiveTail={row['naive_tail_hits']}/{row['total']} ({row['naive_tail_recall']*100:.1f}%) | PrimaryAnchor={row['primary_anchor_hits']}/{row['total']} ({row['primary_anchor_recall']*100:.1f}%) | Window[-8,+2]={row['audio_clock_hits']}/{row['total']} ({row['audio_clock_recall']*100:.1f}%)")
    else:
        print(f"BlindMark skipped: {bm.get('reason')}")
    ue = summary["unit_economics"]
    print("UnitEcon SKUs:")
    for s in ue["skus"]:
        print(f"  {s['sku_id']}: ¥{s['price_cny']:.0f} (orig ¥{s['original_price_cny']:.0f}), {s['points']} pts, net=¥{s['net_cny_per_hour_after_6pct']:.2f}/h, margin={s['gross_margin_pct']:.1f}%")
    print(f"Saved: {out_path}")


if __name__ == "__main__":
    main()
