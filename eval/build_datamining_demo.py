"""生成数据挖掘英文课程测试 Demo 资产（100% 本地离线可复现）。

产出：
1. data/demo/datamining_lecture.wav —— ~65 秒连续英文数据挖掘课堂讲解音频（16kHz/16bit/mono），
   支持浏览器扬声器外放 + 按 80ms 切片实时同步上传云端 API；
2. data/demo/datamining_script.json —— 逐句起止时间、子句分段中文与对应 PPT 页码，用于同步演示和评测；
3. data/demo/datamining_slides.json —— 4 页数据挖掘课件结构化数据（原图路径、英文要点、中文译文、专业术语表）；
4. web/demo_slides/slide_01.svg .. slide_04.svg —— 高清矢量 PPT 页面（双指缩放 4 倍依然锐利）；
5. web/demo_slides/classroom_angled_photo.svg —— 昏暗教室斜拍投影幕布模拟图（用于测试自动裁剪拉正）。
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = ROOT / "data" / "demo"
SLIDE_IMG_DIR = ROOT / "web" / "demo_slides"

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2

# 4 页数据挖掘英文专业课课件（涵盖原图、原文要点、中文译文与专业术语表）
DATAMINING_SLIDES = [
    {
        "slide_id": "dm_s01",
        "page_number": 1,
        "trigger_sec": 0.0,
        "title_en": "1. Data Preprocessing & Normalization",
        "title_zh": "1. 数据预处理与特征归一化",
        "image_url": "/static/demo_slides/slide_01.svg",
        "bullets_en": [
            "Real-world datasets contain missing values, noisy records, and extreme outliers.",
            "Min-Max scaling maps features into [0, 1]; Z-score standardization centers mean=0, std=1.",
            "Distance-based models fail without feature scaling due to dominant large-range attributes.",
            "Curse of dimensionality makes Euclidean distances collapse in high-dimensional spaces.",
        ],
        "bullets_zh": [
            "真实世界数据集普遍存在缺失值、噪声记录与极端异常点。",
            "最小-最大缩放将特征映射到 [0, 1]；Z-score 标准化将均值归零、标准差归一。",
            "若不做特征缩放，大取值范围属性会主导距离计算，导致基于距离的模型失效。",
            "维度灾难会使高维空间中的欧氏距离区分度急剧退化。",
        ],
        "glossary": {
            "Data Preprocessing": "数据预处理",
            "Min-Max scaling": "最小-最大缩放",
            "Z-score standardization": "Z-score 标准化",
            "outliers": "异常值 / 离群点",
            "curse of dimensionality": "维度灾难",
            "Euclidean distance": "欧氏距离",
        },
        "hot_words": [
            "Min-Max scaling",
            "Z-score standardization",
            "outliers",
            "curse of dimensionality",
            "Euclidean distance",
        ],
    },
    {
        "slide_id": "dm_s02",
        "page_number": 2,
        "trigger_sec": 19.0,
        "title_en": "2. Association Rules & Apriori Algorithm",
        "title_zh": "2. 关联规则挖掘与 Apriori 算法",
        "image_url": "/static/demo_slides/slide_02.svg",
        "bullets_en": [
            "Goal: discover frequent itemsets and rules X => Y in market basket transactions.",
            "Metrics: Support(X,Y), Confidence(Y|X), and Lift = Conf(X=>Y) / Sup(Y).",
            "Apriori property (anti-monotonicity): all subsets of a frequent itemset must be frequent.",
            "Pruning infrequent candidates early avoids exponential combinatorial explosion.",
        ],
        "bullets_zh": [
            "目标：在购物篮交易数据中发现频繁项集与关联规则 X => Y。",
            "三大核心指标：支持度（Support）、置信度（Confidence）与提升度（Lift）。",
            "Apriori 性质（反单调性）：频繁项集的任意非空子集必定也是频繁的。",
            "提前剪枝非频繁候选项集，避免指数级的组合爆炸。",
        ],
        "glossary": {
            "Association Rules": "关联规则",
            "Apriori": "Apriori 算法",
            "frequent itemsets": "频繁项集",
            "support": "支持度",
            "confidence": "置信度",
            "lift": "提升度",
            "anti-monotonicity": "反单调性",
            "pruning": "剪枝",
        },
        "hot_words": [
            "Apriori",
            "frequent itemsets",
            "anti-monotonicity",
            "candidate itemsets",
            "lift",
        ],
    },
    {
        "slide_id": "dm_s03",
        "page_number": 3,
        "trigger_sec": 39.0,
        "title_en": "3. K-Means Clustering & Elbow Method",
        "title_zh": "3. K-Means 聚类与肘部法则",
        "image_url": "/static/demo_slides/slide_03.svg",
        "bullets_en": [
            "Objective: minimize Within-Cluster Sum of Squares (WCSS) across K partitions.",
            "Alternates two steps: assign each point to nearest centroid, then recompute centroids.",
            "K-Means++ spreads initial centroids apart to avoid poor local optima.",
            "Elbow Method plots WCSS vs K to pick K where marginal gain sharply flattens.",
        ],
        "bullets_zh": [
            "优化目标：最小化 K 个簇内的平方误差和（WCSS）。",
            "交替执行两步：将样本分配到最近质心，再重新计算各簇质心均值。",
            "K-Means++ 通过分散初始化质心，避免陷入较差的局部最优解。",
            "肘部法则绘制 WCSS 随 K 变化曲线，选择边际收益骤降的拐点作为 K。",
        ],
        "glossary": {
            "K-Means": "K均值聚类",
            "centroid": "质心 / 簇中心",
            "WCSS": "簇内平方误差和",
            "local optima": "局部最优",
            "Elbow Method": "肘部法则",
            "K-Means++": "K-Means++ 初始化",
        },
        "hot_words": [
            "K-Means",
            "K-Means++",
            "centroid",
            "WCSS",
            "Elbow Method",
            "local optima",
        ],
    },
    {
        "slide_id": "dm_s04",
        "page_number": 4,
        "trigger_sec": 58.0,
        "title_en": "4. Overfitting, Cross-Validation & ROC-AUC",
        "title_zh": "4. 过拟合、交叉验证与 ROC-AUC 评估",
        "image_url": "/static/demo_slides/slide_04.svg",
        "bullets_en": [
            "Overfitting memorizes training noise, causing low training error but high test error.",
            "k-Fold Cross-Validation averages validation scores across k rotating splits.",
            "L1 (Lasso) encourages sparsity; L2 (Ridge) shrinks weights smoothly against variance.",
            "For imbalanced classes, Precision-Recall AUC is more informative than accuracy alone.",
        ],
        "bullets_zh": [
            "过拟合是指模型死记训练噪声，表现为训练误差极低但测试泛化误差飙升。",
            "k 折交叉验证轮流划分验证集并取均值，更稳健地估计泛化能力。",
            "L1（Lasso）正则化诱导特征稀疏；L2（Ridge）平滑收缩权重抑制方差。",
            "面对类别不平衡数据时，PR-AUC 比单纯准确率更具区分信息量。",
        ],
        "glossary": {
            "overfitting": "过拟合",
            "cross-validation": "交叉验证",
            "regularization": "正则化",
            "Lasso": "L1 正则化 (Lasso)",
            "Ridge": "L2 正则化 (Ridge)",
            "imbalanced classes": "类别不平衡",
            "ROC-AUC": "ROC 曲线下面积",
        },
        "hot_words": [
            "overfitting",
            "cross-validation",
            "regularization",
            "Lasso",
            "Ridge",
            "ROC-AUC",
            "Precision-Recall",
        ],
    },
]

# 连续自然流式数据挖掘课堂讲稿（每句拆出意群子句，用于同步流式出字演示）
LECTURE_SEGMENTS = [
    {
        "id": "seg_01",
        "slide_id": "dm_s01",
        "speaker_changed": False,
        "en": "Welcome back to Data Mining, today we start with data preprocessing because raw tables are full of missing values and extreme outliers.",
        "clauses": [
            ("Welcome back to Data Mining,", "欢迎回到数据挖掘课，"),
            ("today we start with data preprocessing", "今天我们从数据预处理讲起，"),
            ("because raw tables are full of missing values and extreme outliers.", "因为原始数据表里到处都是缺失值和极端异常点。"),
        ],
        "asr_glitch": ("preprocessing", "pre processing"),
    },
    {
        "id": "seg_02",
        "slide_id": "dm_s01",
        "speaker_changed": False,
        "en": "Before computing Euclidean distance, we apply Min-Max scaling or Z-score standardization so large attributes do not dominate the model.",
        "clauses": [
            ("Before computing Euclidean distance,", "在计算欧氏距离之前，"),
            ("we apply Min-Max scaling or Z-score standardization", "我们会做最小-最大缩放或 Z-score 标准化，"),
            ("so large attributes do not dominate the model.", "避免取值范围大的属性主导整个模型。"),
        ],
        "asr_glitch": ("Euclidean", "you clidean"),
    },
    {
        "id": "seg_03",
        "slide_id": "dm_s02",
        "speaker_changed": False,
        "en": "Now let us move to association rules, where the Apriori algorithm mines frequent itemsets using support, confidence, and lift.",
        "clauses": [
            ("Now let us move to association rules,", "现在我们进入关联规则，"),
            ("where the Apriori algorithm mines frequent itemsets", "其中 Apriori 算法挖掘频繁项集，"),
            ("using support, confidence, and lift.", "并用到支持度、置信度和提升度三个指标。"),
        ],
        "asr_glitch": ("Apriori", "a priori"),
    },
    {
        "id": "seg_04",
        "slide_id": "dm_s02",
        "speaker_changed": False,
        "en": "By the anti-monotonicity property, if an itemset is infrequent, we immediately prune all of its supersets to save computation.",
        "clauses": [
            ("By the anti-monotonicity property,", "根据反单调性原理，"),
            ("if an itemset is infrequent,", "如果一个项集本身不频繁，"),
            ("we immediately prune all of its supersets to save computation.", "我们就立刻剪掉它的所有超集以节省算力。"),
        ],
        "asr_glitch": ("anti-monotonicity", "anti mono tonicity"),
    },
    {
        "id": "seg_05",
        "slide_id": "dm_s03",
        "speaker_changed": True,
        "en": "Professor, in K-Means clustering, how does K-Means plus plus prevent poor local optima when choosing initial centroids?",
        "clauses": [
            ("Professor, in K-Means clustering,", "教授，在 K-Means 聚类里，"),
            ("how does K-Means plus plus prevent poor local optima", "K-Means++ 是怎么防止陷入糟糕的局部最优，"),
            ("when choosing initial centroids?", "当它选择初始质心的时候？"),
        ],
        "asr_glitch": ("centroids", "send troy ds"),
    },
    {
        "id": "seg_06",
        "slide_id": "dm_s03",
        "speaker_changed": True,
        "en": "Great question, K-Means plus plus picks new centroids with probability proportional to squared distance, and we pick K using the Elbow Method.",
        "clauses": [
            ("Great question, K-Means plus plus picks new centroids", "好问题，K-Means++ 会选取新的质心，"),
            ("with probability proportional to squared distance,", "概率与到已有质心的距离平方成正比，"),
            ("and we pick K using the Elbow Method.", "而我们通常用肘部法则来选 K 值。"),
        ],
        "asr_glitch": ("Elbow Method", "elbow message"),
    },
    {
        "id": "seg_07",
        "slide_id": "dm_s04",
        "speaker_changed": False,
        "en": "Finally, to diagnose overfitting in supervised models, always run k-fold cross-validation and add L1 Lasso or L2 Ridge regularization.",
        "clauses": [
            ("Finally, to diagnose overfitting in supervised models,", "最后，为了诊断有监督模型的过拟合，"),
            ("always run k-fold cross-validation", "务必跑 k 折交叉验证，"),
            ("and add L1 Lasso or L2 Ridge regularization.", "并加入 L1 Lasso 或 L2 Ridge 正则化。"),
        ],
        "asr_glitch": ("overfitting", "over fitting"),
    },
    {
        "id": "seg_08",
        "slide_id": "dm_s04",
        "speaker_changed": False,
        "en": "And remember, when your fraud dataset has heavily imbalanced classes, evaluate Precision-Recall curves alongside ROC-AUC rather than accuracy alone.",
        "clauses": [
            ("And remember, when your fraud dataset has heavily imbalanced classes,", "请记住，当欺诈检测数据存在严重类别不平衡时，"),
            ("evaluate Precision-Recall curves alongside ROC-AUC", "要把精确率-召回率曲线和 ROC-AUC 结合起来评估，"),
            ("rather than accuracy alone.", "而不能只看准确率。"),
        ],
        "asr_glitch": ("ROC-AUC", "rock a u c"),
    },
]


def _escape_xml(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_svg_slide(slide: dict) -> str:
    """生成高颜值、可 4× 无损缩放的大学课程英文 PPT 矢量图。"""
    accent_map = {
        1: ("#0F3D32", "#E6F2EE", "Formula:  z = (x - μ) / σ   |   x' = (x - min) / (max - min)"),
        2: ("#1E3A5F", "#E9F1FA", "Lift(X → Y) = P(Y | X) / P(Y)   ·   Sup(A ∪ B) ≤ min(Sup(A), Sup(B))"),
        3: ("#5C2D16", "#FBF0E9", "WCSS = Σ_{k=1..K} Σ_{x ∈ C_k} || x - μ_k ||²"),
        4: ("#3B265E", "#F2ECFA", "Loss_Reg = Loss(y, ŷ) + λ₁||w||₁ + λ₂||w||₂²"),
    }
    primary, tint, formula = accent_map[slide["page_number"]]
    bullets_svg = []
    y = 185
    for b in slide["bullets_en"]:
        bullets_svg.append(
            f'<circle cx="62" cy="{y - 7}" r="5" fill="{primary}"/>'
            f'<text x="82" y="{y}" font-size="21" fill="#1F2421" font-family="Segoe UI, Arial, sans-serif">'
            f"{_escape_xml(b)}</text>"
        )
        y += 56

    chips_svg = []
    cx = 56
    for term in slide["hot_words"][:5]:
        w = max(92, len(term) * 11 + 28)
        chips_svg.append(
            f'<rect x="{cx}" y="458" width="{w}" height="34" rx="17" fill="{tint}" stroke="{primary}" stroke-opacity="0.25"/>'
            f'<text x="{cx + w / 2}" y="480" text-anchor="middle" font-size="14" font-weight="600" fill="{primary}" '
            f'font-family="Segoe UI, Arial, sans-serif">{_escape_xml(term)}</text>'
        )
        cx += w + 12

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 540" width="960" height="540">
  <rect width="960" height="540" fill="#FFFFFF"/>
  <rect width="960" height="106" fill="{primary}"/>
  <text x="56" y="42" font-size="15" fill="#CFE3DC" font-weight="600" font-family="Segoe UI, Arial, sans-serif">
    MDS5110 / DATA MINING · FALL 2026 · SLIDE {slide['page_number']} / 4
  </text>
  <text x="56" y="84" font-size="31" fill="#FFFFFF" font-weight="700" font-family="Segoe UI, Arial, sans-serif">
    {_escape_xml(slide['title_en'])}
  </text>
  {''.join(bullets_svg)}
  <rect x="56" y="394" width="848" height="46" rx="10" fill="{tint}"/>
  <text x="76" y="423" font-size="18" font-weight="700" fill="{primary}" font-family="Consolas, monospace">
    {_escape_xml(formula)}
  </text>
  {''.join(chips_svg)}
  <text x="904" y="520" text-anchor="end" font-size="13" fill="#8C938E" font-family="Segoe UI, Arial, sans-serif">
    CUHK-Shenzhen · School of Data Science
  </text>
</svg>
"""


def render_angled_classroom_photo_svg() -> str:
    """生成一张模拟“昏暗教室里斜拍投影仪 PPT”的测试图，方便一键体验自动裁剪拉正！"""
    return """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 720" width="960" height="720">
  <rect width="960" height="720" fill="#1C2023"/>
  <rect x="0" y="590" width="960" height="130" fill="#14171A"/>
  <ellipse cx="190" cy="675" rx="78" ry="52" fill="#0D0F11"/>
  <circle cx="190" cy="600" r="34" fill="#0D0F11"/>
  <ellipse cx="770" cy="680" rx="85" ry="55" fill="#0D0F11"/>
  <circle cx="770" cy="606" r="35" fill="#0D0F11"/>
  <polygon points="150,110 835,88 860,520 125,492" fill="#FAFBFA"/>
  <g transform="translate(152,112) skewY(-1.8) scale(0.71)">
    <rect width="960" height="106" fill="#0F3D32"/>
    <text x="48" y="42" font-size="18" fill="#CFE3DC" font-weight="600" font-family="Segoe UI, Arial, sans-serif">
      LIVE CLASSROOM CAPTURE · DATA MINING
    </text>
    <text x="48" y="84" font-size="34" fill="#FFFFFF" font-weight="700" font-family="Segoe UI, Arial, sans-serif">
      PCA: Dimensionality Reduction
    </text>
    <text x="52" y="185" font-size="25" fill="#181C19" font-family="Segoe UI, Arial, sans-serif">
      • Project high-dimensional X onto top-k eigenvectors
    </text>
    <text x="52" y="245" font-size="25" fill="#181C19" font-family="Segoe UI, Arial, sans-serif">
      • Maximize explained variance along orthogonal axes
    </text>
    <text x="52" y="305" font-size="25" fill="#181C19" font-family="Segoe UI, Arial, sans-serif">
      • Covariance matrix:  Σ = (1/n) Xᵀ X
    </text>
    <rect x="52" y="355" width="840" height="60" rx="10" fill="#E6F2EE"/>
    <text x="76" y="394" font-size="24" font-weight="700" fill="#0F3D32" font-family="Consolas, monospace">
      SVD:  X = U · S · Vᵀ   →   Z = X · V_k
    </text>
  </g>
</svg>
"""


def synthesize_datamining_audio() -> tuple[list[dict], Path]:
    """用本机 Windows 英文语音逐句合成 16kHz WAV，并精确写入每句和每页 PPT 的触发秒数。"""
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    SLIDE_IMG_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ps_lines = [
            "Add-Type -AssemblyName System.Speech",
            "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer",
            "$voices = $synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'en-*' }",
            "if ($voices) { $synth.SelectVoice($voices[0].VoiceInfo.Name) }",
            "$synth.Rate = 1",
            "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)",
        ]
        seg_paths = []
        for seg in LECTURE_SEGMENTS:
            p = tmp_dir / f"{seg['id']}.wav"
            seg_paths.append(p)
            escaped = seg["en"].replace("'", "''")
            ps_lines.append(f"$synth.SetOutputToWaveFile('{str(p)}', $fmt)")
            ps_lines.append(f"$synth.Speak('{escaped}')")
            ps_lines.append("$synth.SetOutputToNull()")

        ps_file = tmp_dir / "synth_dm.ps1"
        ps_file.write_text("\n".join(ps_lines), encoding="utf-8-sig")
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_file)],
            check=True,
        )

        pause_bytes = b"\x00" * (int(SAMPLE_RATE * 0.85) * SAMPLE_WIDTH)
        lead_bytes = b"\x00" * (int(SAMPLE_RATE * 0.4) * SAMPLE_WIDTH)
        pcm_parts = [lead_bytes]
        cursor = 0.4
        script_out = []
        slide_first_sec: dict[str, float] = {}

        for seg, wav_path in zip(LECTURE_SEGMENTS, seg_paths):
            with wave.open(str(wav_path), "rb") as w:
                frames = w.readframes(w.getnframes())
            dur = len(frames) / (SAMPLE_RATE * SAMPLE_WIDTH)
            start_s = round(cursor, 3)
            end_s = round(cursor + dur, 3)
            if seg["slide_id"] not in slide_first_sec:
                slide_first_sec[seg["slide_id"]] = max(0.0, round(start_s - 0.3, 2))
            script_out.append(
                {
                    **seg,
                    "start_sec": start_s,
                    "end_sec": end_s,
                }
            )
            pcm_parts.append(frames)
            pcm_parts.append(pause_bytes)
            cursor += dur + 0.85

        wav_out = DEMO_DIR / "datamining_lecture.wav"
        with wave.open(str(wav_out), "wb") as out:
            out.setnchannels(CHANNELS)
            out.setsampwidth(SAMPLE_WIDTH)
            out.setframerate(SAMPLE_RATE)
            out.writeframes(b"".join(pcm_parts))

        for sl in DATAMINING_SLIDES:
            if sl["slide_id"] in slide_first_sec:
                sl["trigger_sec"] = slide_first_sec[sl["slide_id"]]

    for sl in DATAMINING_SLIDES:
        img_path = SLIDE_IMG_DIR / f"slide_0{sl['page_number']}.svg"
        img_path.write_text(render_svg_slide(sl), encoding="utf-8")
    (SLIDE_IMG_DIR / "classroom_angled_photo.svg").write_text(
        render_angled_classroom_photo_svg(), encoding="utf-8"
    )

    (DEMO_DIR / "datamining_slides.json").write_text(
        json.dumps(DATAMINING_SLIDES, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (DEMO_DIR / "datamining_script.json").write_text(
        json.dumps(script_out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已生成数据挖掘演示音频: {wav_out} ({round(cursor, 2)}s, {wav_out.stat().st_size} bytes)")
    print(f"已生成 4 页高清矢量 PPT + 1 张斜拍教室测试图 -> {SLIDE_IMG_DIR}")
    return script_out, wav_out


if __name__ == "__main__":
    synthesize_datamining_audio()
