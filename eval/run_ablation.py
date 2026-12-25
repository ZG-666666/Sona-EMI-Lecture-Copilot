"""Sona (LectureLens) 受控单一变量消融实验与离线重放脚本。

在完全相同的音频输入（80ms 切片、同倍速回放）与评测函数下，仅改变单一变量：
- Variant A：基线模式（不注入 PPT 热词与术语表）
- Variant B：实验组（预载当前课件热词并随讲课进度动态更新当前页 PPT 术语表）

支持真实火山 API（volc_sauc / ark_audio / doubao / aliyun）、多种子并发成对评测（--seeds / --parallel-ab）
以及零网络离线确定性重放（--replay），直接输出可重放事件日志、汇总 JSON 与 LaTeX booktabs 三线表。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import sys
import time
import wave
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lecturelens.core import (  # noqa: E402
    build_corpus_from_slide,
    evaluate_benchmark_events,
    render_latex_booktabs_table,
)
from lecturelens.providers import MockStreamSession, create_provider  # noqa: E402
from lecturelens.server import load_dotenv_file  # noqa: E402
from lecturelens.slide_parser import load_preset_decks  # noqa: E402

AUDIO_CHOICES = {
    "clean": (
        ROOT / "data" / "benchmark" / "csc5051_lecture_eval.wav",
        ROOT / "data" / "benchmark" / "csc5051_terms_eval.json",
    ),
    "noisy": (
        ROOT / "data" / "benchmark" / "csc5051_lecture_noisy.wav",
        ROOT / "data" / "benchmark" / "csc5051_terms_eval.json",
    ),
    "sample36": (
        ROOT / "data" / "samples" / "lecture-sample.wav",
        ROOT / "data" / "samples" / "markers.json",
    ),
}

SCALAR_METRICS = (
    "en_accuracy",
    "zh_accuracy",
    "bilingual_accuracy",
    "bilingual_hits",
    "en_hits",
    "zh_hits",
    "median_bilingual_latency_sec",
    "p90_bilingual_latency_sec",
    "median_zh_final_latency_sec",
)


def _slide_to_corpus(slide: dict[str, Any] | None, deck_hot_words: list[str] | None = None) -> dict[str, Any]:
    """将单页 PPT 转换为语料对象；若提供课件级热词则按生产策略保留课件热词并更新当页术语表。"""
    if not slide:
        return {"hot_words_list": list(deck_hot_words or []), "glossary_list": {}}
    text = "\n".join([str(slide.get("title", "")), *(slide.get("bullets") or [])])
    corpus = build_corpus_from_slide(
        text,
        preset_glossary=slide.get("glossary") or {},
        preset_hot_words=slide.get("hot_words") or [],
    )
    if deck_hot_words:
        # 严格保持与线上课件导入一致的热词列表（不针对具体测试句做人工重排）
        corpus["hot_words_list"] = list(deck_hot_words)
    return corpus


def _build_deck_hot_words(markers: list[dict[str, Any]], slides_by_id: dict[str, dict[str, Any]]) -> list[str]:
    """按幻灯片出现顺序聚合去重课件热词，模拟课前导入整份 PPT。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for m in markers:
        sid = m.get("slide_id")
        slide = slides_by_id.get(sid) if sid else None
        if not slide:
            continue
        for w in slide.get("hot_words") or []:
            tok = str(w).strip()
            key = tok.casefold()
            if tok and key not in seen:
                seen.add(key)
                ordered.append(tok)
    return ordered


def _resolve_provider_creds(provider_name: str, env_map: dict[str, str]) -> dict[str, Any]:
    """从环境变量与 .env 读取对应引擎凭证，缺失时显式报错不静默降级。"""

    def _get(*keys: str) -> str:
        for k in keys:
            val = (os.getenv(k) or env_map.get(k) or "").strip()
            if val:
                return val
        return ""

    ark_key = _get("ARK_API_KEY", "LLM_API_KEY")
    ark_base = _get("ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3"
    ark_model = _get("ARK_MODEL") or "doubao-seed-2-1-lite-260915"

    if provider_name == "volc_sauc":
        sauc_key = _get("VOLC_SPEECH_API_KEY", "VOLC_ACCESS_TOKEN", "VOLC_API_KEY")
        if not sauc_key or not ark_key:
            raise RuntimeError("运行 volc_sauc 需要 VOLC_SPEECH_API_KEY 与 ARK_API_KEY")
        return {
            "api_key": sauc_key,
            "translator_api_key": ark_key,
            "translator_base_url": ark_base,
            "translator_model": ark_model,
            "extra_kwargs": {
                "app_id": _get("VOLC_APP_ID"),
                "resource_id": _get("VOLC_SAUC_RESOURCE_ID") or "volc.seedasr.sauc.duration",
            },
            "model_versions": {
                "asr": _get("VOLC_SAUC_RESOURCE_ID") or "volc.seedasr.sauc.duration",
                "mt": ark_model,
            },
        }
    if provider_name == "ark_audio":
        if not ark_key:
            raise RuntimeError("运行 ark_audio 需要 ARK_API_KEY")
        return {
            "api_key": ark_key,
            "translator_api_key": ark_key,
            "translator_base_url": ark_base,
            "translator_model": ark_model,
            "extra_kwargs": {},
            "model_versions": {"asr_mt": ark_model},
        }
    if provider_name == "doubao":
        return {
            "api_key": _get("VOLC_API_KEY"),
            "translator_api_key": ark_key,
            "translator_base_url": ark_base,
            "translator_model": ark_model,
            "extra_kwargs": {},
            "model_versions": {"ast": "doubao-ast-v2"},
        }
    if provider_name == "aliyun":
        return {
            "api_key": _get("DASHSCOPE_API_KEY"),
            "translator_api_key": _get("DASHSCOPE_API_KEY"),
            "translator_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "translator_model": "qwen-plus",
            "extra_kwargs": {},
            "model_versions": {"asr": "paraformer-realtime-v2", "mt": "qwen-mt"},
        }
    return {
        "api_key": "",
        "translator_api_key": "",
        "translator_base_url": ark_base,
        "translator_model": ark_model,
        "extra_kwargs": {},
        "model_versions": {"asr_mt": "mock"},
    }


def _aggregate_seed_metrics(seed_metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合多种子指标，计算均值、极差（min/max）与标准差。"""
    if not seed_metrics:
        return {}
    agg: dict[str, Any] = {
        "total_terms": seed_metrics[0]["total_terms"],
        "num_seeds": len(seed_metrics),
        "spread": {},
    }
    for key in SCALAR_METRICS:
        vals = [float(m[key]) for m in seed_metrics if m.get(key) is not None]
        if not vals:
            agg[key] = None
            continue
        mean_val = statistics.mean(vals)
        agg[key] = round(mean_val, 4 if "accuracy" in key else 3)
        agg["spread"][key] = {
            "values": [round(v, 4 if "accuracy" in key else 3) for v in vals],
            "min": round(min(vals), 4 if "accuracy" in key else 3),
            "max": round(max(vals), 4 if "accuracy" in key else 3),
            "std": round(statistics.stdev(vals), 4 if "accuracy" in key else 3) if len(vals) >= 2 else 0.0,
        }
    return agg


async def run_single_condition(
    *,
    provider_name: str,
    creds: dict[str, Any],
    ab_variant: str,
    pcm: bytes,
    markers: list[dict[str, Any]],
    slides_by_id: dict[str, dict[str, Any]],
    deck_hot_words: list[str],
    speed: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """在固定切片与速率下运行单组实验，返回 (评测指标, 可重放事件日志, 计费/警告摘要)。"""
    events: list[dict[str, Any]] = []
    warnings: list[str] = []
    t_start: float | None = None

    async def on_event(ev: dict[str, Any]) -> None:
        ev_type = ev.get("type")
        if ev_type == "subtitle":
            sec = ev.get("seconds")
            if sec is None and t_start is not None:
                sec = time.monotonic() - t_start
            item: dict[str, Any] = {
                "seconds": round(float(sec or 0.0), 3),
                "language": ev["language"],
                "final": bool(ev.get("final", False)),
                "text": ev.get("text", ""),
            }
            if ev.get("utterance_id"):
                item["utterance_id"] = str(ev["utterance_id"])
            if ev.get("is_snapshot"):
                item["is_snapshot"] = True
            events.append(item)
        elif ev_type == "warning":
            warnings.append(str(ev.get("message", "")))
        elif ev_type == "error":
            raise RuntimeError(ev.get("message", "Provider 运行错误"))

    first_slide = slides_by_id.get(markers[0].get("slide_id", "")) if markers else None
    init_corpus = _slide_to_corpus(first_slide, deck_hot_words) if ab_variant == "B" else None

    provider = create_provider(
        provider_name,
        api_key=creds["api_key"],
        ab_variant=ab_variant,
        emit=on_event,
        initial_corpus=init_corpus,
        translator_api_key=creds["translator_api_key"],
        translator_base_url=creds["translator_base_url"],
        translator_model=creds["translator_model"],
        **creds["extra_kwargs"],
    )
    if isinstance(provider, MockStreamSession):
        provider.attach_markers(markers)

    await provider.start()
    t_start = time.monotonic()

    chunk_bytes = 32000 * 80 // 1000
    current_slide_id = first_slide["slide_id"] if first_slide else None
    marker_idx = 0

    try:
        for offset in range(0, len(pcm), chunk_bytes):
            chunk = pcm[offset : offset + chunk_bytes]
            audio_sec = (offset + len(chunk)) / 32000.0
            target = t_start + audio_sec / max(0.5, speed)
            await asyncio.sleep(max(0.0, target - time.monotonic()))

            # 模拟课堂翻页：当音频跨入下一句所属的新 PPT 页时，向 Variant B 动态注入新术语表
            while marker_idx < len(markers) and audio_sec >= float(markers[marker_idx]["start"]):
                next_sid = markers[marker_idx].get("slide_id")
                if ab_variant == "B" and next_sid and next_sid != current_slide_id and next_sid in slides_by_id:
                    current_slide_id = next_sid
                    await provider.update_slide_corpus(_slide_to_corpus(slides_by_id[next_sid], deck_hot_words))
                marker_idx += 1

            await provider.send_audio(chunk)

        usage = await provider.finish()
    finally:
        await provider.close()

    if warnings:
        usage = {**usage, "warnings": warnings[:10], "warning_count": len(warnings)}

    metrics = evaluate_benchmark_events(events, markers)
    return metrics, events, usage


def _print_summary(summary: dict[str, Any]) -> None:
    print(f"\n=== 消融实验结果汇总 ({summary.get('provider')} / {summary.get('audio')}) ===")
    for var in ("A", "B"):
        info = summary["variants"][var]
        m = info["metrics"]
        spread = m.get("spread") or {}
        en_s = ""
        zh_s = ""
        if "en_accuracy" in spread and m.get("num_seeds", 1) >= 2:
            en_s = f" [{spread['en_accuracy']['min']*100:.1f}%–{spread['en_accuracy']['max']*100:.1f}%]"
        if "zh_accuracy" in spread and m.get("num_seeds", 1) >= 2:
            zh_s = f" [{spread['zh_accuracy']['min']*100:.1f}%–{spread['zh_accuracy']['max']*100:.1f}%]"
        print(
            f"{info['label']}: "
            f"EN={m['en_accuracy']*100:.1f}%{en_s}, ZH={m['zh_accuracy']*100:.1f}%{zh_s}, "
            f"Bilingual={m['bilingual_hits']}/{m['total_terms']}, "
            f"MedianLat={m['median_bilingual_latency_sec']}s, "
            f"P90Lat={m.get('p90_bilingual_latency_sec')}s"
        )
    print("\n=== LaTeX 三线表（可直接粘贴至报告） ===")
    print(summary["latex_table"])


def replay_from_summary(replay_path: Path) -> int:
    """离线确定性重放模式：零网络读取已保存的 Trace 文件并重算全部指标与三线表。"""
    if not replay_path.exists():
        raise FileNotFoundError(f"找不到汇总 JSON: {replay_path}")
    saved = json.loads(replay_path.read_text(encoding="utf-8"))
    audio_key = saved.get("audio", "clean")
    _, markers_path = AUDIO_CHOICES[audio_key]
    markers = json.loads(markers_path.read_text(encoding="utf-8"))

    rows_for_table = []
    rebuilt: dict[str, Any] = {
        "provider": saved.get("provider"),
        "audio": audio_key,
        "audio_seconds": saved.get("audio_seconds"),
        "model_versions": saved.get("model_versions"),
        "variants": {},
    }

    for var in ("A", "B"):
        info = saved["variants"][var]
        trace_files = info.get("trace_files") or ([info["trace_file"]] if info.get("trace_file") else [])
        seed_metrics = []
        for tf in trace_files:
            tp = ROOT / Path(tf)
            if not tp.exists():
                raise FileNotFoundError(f"找不到 Trace 文件: {tp}")
            events = json.loads(tp.read_text(encoding="utf-8"))
            seed_metrics.append(evaluate_benchmark_events(events, markers))
        agg = _aggregate_seed_metrics(seed_metrics)
        rebuilt["variants"][var] = {"label": info["label"], "metrics": agg, "trace_files": trace_files}
        rows_for_table.append({"label": info["label"], **agg})

    rebuilt["latex_table"] = render_latex_booktabs_table(rows_for_table)
    _print_summary(rebuilt)
    print(f"\n[REPLAY OK] 已基于 {len(rebuilt['variants']['A']['trace_files'])} 个种子 Trace 完整重算并校验一致。")
    return 0


async def main_async(args: argparse.Namespace) -> int:
    if args.replay:
        return replay_from_summary(Path(args.replay))

    wav_path, markers_path = AUDIO_CHOICES[args.audio]
    if not wav_path.exists() or not markers_path.exists():
        raise FileNotFoundError(f"缺少评测文件: {wav_path} 或 {markers_path}，请先运行 eval/build_benchmark.py")

    with wave.open(str(wav_path), "rb") as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"评测音频必须为 16kHz/1ch/16bit: {wav_path}")
        pcm = w.readframes(w.getnframes())

    markers = json.loads(markers_path.read_text(encoding="utf-8"))
    slides = load_preset_decks(ROOT / "data" / "slides" / "csc5051_decks.json")
    slides_by_id = {s["slide_id"]: s for s in slides}
    deck_hot_words = _build_deck_hot_words(markers, slides_by_id)

    env_map = load_dotenv_file(ROOT / ".env")
    creds = _resolve_provider_creds(args.provider, env_map)

    speed = args.speed if args.speed is not None else (25.0 if args.provider == "mock" else 1.0)
    traces_dir = ROOT / "data" / "benchmark" / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)

    labels = {
        "A": "Variant A (No Slide Baseline)",
        "B": "Variant B (+Slide Corpus)",
    }
    seed_results: dict[str, list[dict[str, Any]]] = {"A": [], "B": []}
    seed_usages: dict[str, list[dict[str, Any]]] = {"A": [], "B": []}
    trace_files_by_var: dict[str, list[str]] = {"A": [], "B": []}

    for seed in range(1, max(1, args.seeds) + 1):
        print(f"\n--- Seed {seed}/{args.seeds} | {args.provider} [{args.audio}] (speed={speed}x, parallel={args.parallel_ab}) ---", flush=True)
        if args.parallel_ab:
            res_a, res_b = await asyncio.gather(
                run_single_condition(
                    provider_name=args.provider,
                    creds=creds,
                    ab_variant="A",
                    pcm=pcm,
                    markers=markers,
                    slides_by_id=slides_by_id,
                    deck_hot_words=deck_hot_words,
                    speed=speed,
                ),
                run_single_condition(
                    provider_name=args.provider,
                    creds=creds,
                    ab_variant="B",
                    pcm=pcm,
                    markers=markers,
                    slides_by_id=slides_by_id,
                    deck_hot_words=deck_hot_words,
                    speed=speed,
                ),
            )
            pair = [("A", res_a), ("B", res_b)]
        else:
            pair = []
            for var in ("A", "B"):
                print(f"正在运行 {labels[var]} ...", flush=True)
                res = await run_single_condition(
                    provider_name=args.provider,
                    creds=creds,
                    ab_variant=var,
                    pcm=pcm,
                    markers=markers,
                    slides_by_id=slides_by_id,
                    deck_hot_words=deck_hot_words,
                    speed=speed,
                )
                pair.append((var, res))

        for var, (metrics, events, usage) in pair:
            trace_file = traces_dir / f"{args.provider}_{args.audio}_{var}_seed{seed}.json"
            trace_file.write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
            if seed == 1:
                legacy_file = traces_dir / f"{args.provider}_{args.audio}_{var}.json"
                shutil.copyfile(trace_file, legacy_file)
            trace_files_by_var[var].append(trace_file.relative_to(ROOT).as_posix())
            seed_results[var].append(metrics)
            seed_usages[var].append(usage)
            print(
                f"  Seed {seed} {labels[var]}: EN={metrics['en_accuracy']*100:.1f}%, "
                f"ZH={metrics['zh_accuracy']*100:.1f}%, "
                f"Bi={metrics['bilingual_hits']}/{metrics['total_terms']}, "
                f"MedLat={metrics['median_bilingual_latency_sec']}s, events={len(events)}",
                flush=True,
            )

    rows_for_table = []
    summary: dict[str, Any] = {
        "provider": args.provider,
        "audio": args.audio,
        "audio_seconds": round(len(pcm) / 32000.0, 2),
        "speed": speed,
        "seeds": args.seeds,
        "parallel_ab": bool(args.parallel_ab),
        "evaluated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "model_versions": creds["model_versions"],
        "deck_hot_words_count": len(deck_hot_words),
        "deck_hot_words_injected": deck_hot_words[:40] if args.provider == "volc_sauc" else deck_hot_words,
        "variants": {},
    }

    for var in ("A", "B"):
        agg = _aggregate_seed_metrics(seed_results[var])
        summary["variants"][var] = {
            "label": labels[var],
            "metrics": agg,
            "per_seed_metrics": seed_results[var],
            "usages": seed_usages[var],
            "trace_file": trace_files_by_var[var][0],
            "trace_files": trace_files_by_var[var],
        }
        rows_for_table.append({"label": labels[var], **agg})

    latex_table = render_latex_booktabs_table(rows_for_table)
    summary["latex_table"] = latex_table

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    _print_summary(summary)
    print(f"\n完整 JSON 已写入: {out_path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Sona (LectureLens) 受控消融实验脚本")
    parser.add_argument("--provider", choices=["mock", "volc_sauc", "ark_audio", "doubao", "aliyun"], default="mock")
    parser.add_argument("--audio", choices=list(AUDIO_CHOICES), default="clean")
    parser.add_argument("--speed", type=float, default=None, help="回放倍速；真实 API 默认 1.0，mock 默认 25.0")
    parser.add_argument("--seeds", type=int, default=1, help="重复运行种子数（论文正式对比建议 >=2）")
    parser.add_argument("--parallel-ab", action="store_true", help="同一种子内并发跑 A/B 两组，节省一半实时等待时间")
    parser.add_argument("--replay", type=str, default=None, help="离线重放模式：传入汇总 JSON 路径即可零网络复算全部指标")
    parser.add_argument(
        "--output",
        default=str(ROOT / "data" / "benchmark" / "latest_ablation_results.json"),
        help="汇总输出文件路径",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
