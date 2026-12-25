# Sona (formerly LectureLens)

**Slide-Grounded Live Lecture Translation and Confusion Anchoring for EMI Classrooms**  
*CUHK-Shenzhen CSC5051 / CSC6052 / MDS5110 Natural Language Processing, Fall 2026 — Track H (AI Entrepreneurship)*

> **Research Question:** Can grounding a streaming speech-to-Chinese cascade in the active lecture slide improve technical terminology accuracy and tail latency for non-native EMI students—at a sustainable cost below ¥1.25 per lecture hour?

- **Public Repository:** https://github.com/ZG-666666/Sona-EMI-Lecture-Copilot
- **Live Cloud Demo:** https://sona-web-production-218d6730.up.railway.app
- **Authors:** Zang Gao (`226040198`) · Siying Chen (`225040309`) · Ziyu Kuang (`225040349`)
- **Final Report PDF:** [`report/Sona_Final_Report.pdf`](report/Sona_Final_Report.pdf) (compiled from [`report/main.tex`](report/main.tex))

---

## Headline Results (Live Volcengine APIs, 2 Seeds, Dec 24, 2026)

Controlled single-variable ablation on the frozen CSC5051 benchmark (`118.62 s`, 16 kHz mono PCM, 12 syllabus-aligned terms, 12 slides; `volc.seedasr.sauc.duration` + `doubao-seed-2-1-lite-260915`):

| Audio Condition | Variant | EN Final | ZH Any-Stream | ZH Final-Only | Bilingual Hit | Median Lat. | P90 Lat. |
| --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| Clean | A (No Slide Baseline) | 75.0% | 75.0% | 75.0% | 9.0/12 | +1.46 s | +1.98 s |
| Clean | B (+Slide Corpus) | 75.0% | **91.7%**† | 75.0% | 9.0/12 | **+1.09 s** | **+1.80 s** |
| Noisy (12 dB SNR) | A (No Slide Baseline) | **83.3%** | 66.7% [58.3–75.0] | 66.7% | 8.0/12 | **+1.13 s** | +2.29 s |
| Noisy (12 dB SNR) | B (+Slide Corpus) | 75.0% | **75.0%** | **75.0%** | **9.0/12** | +1.14 s | **+1.49 s** |

†*Audit note:* On clean audio, Variant B's two extra Chinese hits (`Rotary Position Embedding`, `Scaling Laws`) appeared only in intermediate streaming drafts before SAUC finalized truncated/misheard English (`final-only` parity at 75.0%). Under 12 dB reverberation, Variant B achieved a durable +8.3 pp finalized ZH gain with zero draft-only mismatch and cut P90 tail latency by 0.80 s.

Additional verified metrics:
- **Blind-mark window `[-8s, +2s]`** (`matched_seg_ids`): `9/12` (100% of ASR-recognized terms) across all reaction delays `Δt ∈ [-1.0, +6.0] s` vs. `0/12` for naive last-finalized subtitle binding at `Δt = -1.0 s`.
- **Two-tier offline dictionary:** `0.93 MB` client gzip bundle (`26,950` headwords, `25,015` inflections) + optional `770,238`-entry ECDICT SQLite (`1.74 ms` mean / `2.64 ms` P99 lookup).
- **Zero-dep document parser:** 5-slide PPTX with table parsed in `1.09 ms` mean (`4.03 ms` P99) using Python stdlib only.
- **Unit economics:** `¥1.14/h` estimated variable API COGS (`¥1.00/h` SAUC 2.0 + `¥0.14/h` Ark MT/summary); `25.9%–32.6%` gross margin across deployed early-bird SKUs (`¥5 / 500 pts`, `¥12 / 1,300 pts`, `¥20 / 2,200 pts`) after Afdian's 6% fee.
- **Mom Test & Campus Usability Study (`N = 10` across 7 majors):** `60.0% (6/10)` answered *"very disappointed"* if Sona stopped (exceeding Track H's 40% PMF threshold; `40%` somewhat, `0%` not disappointed), and `80.0% (8/10)` expressed willingness to pay (`40%` entry trial, `40%` `¥10–¥20+` course/exam packs; full anonymized records in Appendix C of [`report/Sona_Final_Report.pdf`](report/Sona_Final_Report.pdf)).
- **Automated reliability suite:** `38/38` unit, integration, and red-team concurrency/billing fault-drill tests passing.

---

## Environment & Exact Model Versions

- **Runtime:** Python 3.10+ (`pip install -r requirements.txt`; core dependencies: `aiohttp`, `protobuf`)
- **ASR endpoint:** Volcengine Seed-ASR SAUC 2.0 (`volc.seedasr.sauc.duration`, `end_window_size=800`, evaluated Dec 24, 2026)
- **MT / Reflow / Explain model:** Volcengine Ark `doubao-seed-2-1-lite-260915` (evaluated Dec 24, 2026)
- **Note on optional ECDICT SQLite:** `data/ecdict.db` (~69 MB) is omitted from Git to keep the repo light; rebuild it anytime via `python scripts/build_ecdict_assets.py` (MIT-licensed `skywind3000/ECDICT`). The `0.93 MB` frontend core bundle `web/dict_core.json.gz` is included.

---

## 1-Command Deterministic Replay (No API Key Required)

Recompute the exact Table 1 metrics and LaTeX `booktabs` tables from the committed live-API traces in under 1 second:

```bash
pip install -r requirements.txt
python eval/run_ablation.py --replay data/benchmark/volc_sauc_clean_ablation.json
python eval/run_ablation.py --replay data/benchmark/volc_sauc_noisy_ablation.json
```

Run the component micro-benchmarks (dictionary, stdlib PPTX parser, blind-mark delay sweep, unit economics) and full 38-test suite (including all 5 red-team fault drills):

```bash
python eval/run_microbenchmarks.py
python -m unittest discover -s tests -v
```

---

## Live API Reproduction (Optional)

Copy `.env.example` to `.env`, set `VOLC_SPEECH_API_KEY` and `ARK_API_KEY`, then run:

```bash
python eval/run_ablation.py --provider volc_sauc --audio clean --seeds 2 --parallel-ab --output data/benchmark/volc_sauc_clean_ablation.json
python eval/run_ablation.py --provider volc_sauc --audio noisy --seeds 2 --parallel-ab --output data/benchmark/volc_sauc_noisy_ablation.json
```

To start the web app locally:

```bash
python -m lecturelens.server
# Open http://127.0.0.1:8765
```

---

## Repository Structure

```text
lecturelens/          Backend Fast/Slow cascade, billing ledger, doc/slide parsers, storage
web/                  Minimalist PWA frontend (AudioWorklet, Perspective crop, 0.93 MB dict_core)
eval/                 Benchmark generator, live/replay ablation harness, micro-benchmarks
tests/                38 unit, integration, concurrency, and red-team acceptance tests
data/slides/          Frozen 12-slide CSC5051 deck fixture
data/benchmark/       16 kHz evaluation audio, term markers, live SAUC traces & summaries
scripts/              Asset builder (ECDICT) & billing admin helpers
report/               Official NeurIPS-2026-style LaTeX report, figures & compiled PDF
```

## License & Compliance

Educational course prototype for CUHK-Shenzhen CSC5051/CSC6052/MDS5110. No API secrets, user audio recordings, personal identifiers, or copyrighted instructor slide decks are distributed in this repository.
