"""构建 LectureLens CSC5051 离线课件库与语音消融评测基准（100% 本地离线生成）。

依据本地已抓取的课程大纲（Lecture 4/6/11）与 Lecture 8 课件，生成：
1. data/slides/csc5051_decks.json —— 12 张核心课程 PPT 结构化卡片；
2. data/benchmark/csc5051_50terms_catalog.json —— 50 个核心易错术语表（供组员人工核验）；
3. data/benchmark/csc5051_terms_eval.json —— 12 句句末带目标术语的流式评测集及精确时间戳；
4. data/benchmark/csc5051_lecture_eval.wav —— 16kHz/16-bit/mono 干净英文讲课合成音频；
5. data/benchmark/csc5051_lecture_noisy.wav —— 教室混响与底噪退化版（SNR≈12dB），用于失效边界分析。
"""

from __future__ import annotations

import array
import json
import math
import random
import subprocess
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SLIDES_DIR = ROOT / "data" / "slides"
BENCH_DIR = ROOT / "data" / "benchmark"

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2
PAUSE_SECONDS = 2.2
SEED = 20261203

# 12 张结构化课件页（基于 CSC5051 Fall 2026 课程主页大纲及 Lecture 8 课件）
DECK_SLIDES = [
    {
        "slide_id": "lec04_s01",
        "deck_title": "Lecture 4: Transformer and Beyond",
        "page_hint": "Slide 1",
        "title": "Scaled Dot-Product & Multi-Head Attention",
        "bullets": [
            "Compute query-key similarity scaled by sqrt(d_k) to prevent softmax saturation",
            "Multi-Head Attention projects Q, K, V into parallel representation subspaces",
            "Residual connections and Layer Normalization stabilize deep Transformer training",
        ],
        "hot_words": ["Multi-Head Attention", "Scaled Dot-Product Attention", "Layer Normalization", "softmax"],
        "glossary": {
            "Multi-Head Attention": "多头注意力",
            "Scaled Dot-Product Attention": "缩放点积注意力",
            "Layer Normalization": "层归一化",
            "residual connection": "残差连接",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 4: Transformer and Beyond)",
    },
    {
        "slide_id": "lec04_s02",
        "deck_title": "Lecture 4: Transformer and Beyond",
        "page_hint": "Slide 2",
        "title": "Position Embeddings: Sinusoidal vs RoPE",
        "bullets": [
            "Self-attention is permutation-equivariant without explicit position encoding",
            "Rotary Position Embedding (RoPE) rotates Q and K vectors by relative offset",
            "Enables length extrapolation beyond pre-training context window",
        ],
        "hot_words": ["Rotary Position Embedding", "RoPE", "length extrapolation", "context window"],
        "glossary": {
            "Rotary Position Embedding": "旋转位置编码",
            "RoPE": "旋转位置编码",
            "position embedding": "位置编码",
            "context window": "上下文窗口",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 4: On Position Embeddings)",
    },
    {
        "slide_id": "lec04_s03",
        "deck_title": "Lecture 4: Transformer and Beyond",
        "page_hint": "Slide 3",
        "title": "Empirical Scaling Laws & Perplexity",
        "bullets": [
            "Validation perplexity scales as a smooth power-law in compute, data, and parameters",
            "Chinchilla-optimal training balances model size against training tokens",
            "Emergent abilities appear sharply on downstream reasoning benchmarks",
        ],
        "hot_words": ["Scaling Laws", "perplexity", "Chinchilla", "emergent abilities"],
        "glossary": {
            "Scaling Laws": "缩放定律",
            "perplexity": "困惑度",
            "autoregressive": "自回归",
            "tokenization": "分词",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 4: Scaling Laws)",
    },
    {
        "slide_id": "lec06_s01",
        "deck_title": "Lecture 6: RL for LLM Post-Training",
        "page_hint": "Slide 1",
        "title": "InstructGPT Pipeline & Reward Hacking",
        "bullets": [
            "Three stages: SFT, Reward Model (RM) training, and PPO reinforcement learning",
            "Reward hacking occurs when policy exploits flaws in a learned proxy reward",
            "KL divergence penalty keeps policy close to the reference SFT distribution",
        ],
        "hot_words": ["InstructGPT", "Reward Model", "Reward Hacking", "KL divergence penalty", "PPO"],
        "glossary": {
            "reward hacking": "奖励黑客",
            "KL divergence penalty": "KL散度惩罚",
            "Proximal Policy Optimization": "近端策略优化",
            "reward model": "奖励模型",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 6: RL for LLM Post-Training)",
    },
    {
        "slide_id": "lec06_s02",
        "deck_title": "Lecture 6: RL for LLM Post-Training",
        "page_hint": "Slide 2",
        "title": "Direct Preference Optimization (DPO)",
        "bullets": [
            "Eliminates explicit reward modeling and online RL sampling loop",
            "Reparameterizes reward in terms of policy and reference log-ratio",
            "Optimizes directly on chosen vs rejected preference pairs",
        ],
        "hot_words": ["Direct Preference Optimization", "DPO", "preference pairs", "RLHF"],
        "glossary": {
            "Direct Preference Optimization": "直接偏好优化",
            "DPO": "直接偏好优化",
            "RLHF": "基于人类反馈的强化学习",
            "reference policy": "参考策略",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 6: DPO)",
    },
    {
        "slide_id": "lec06_s03",
        "deck_title": "Lecture 6: RL for LLM Post-Training",
        "page_hint": "Slide 3",
        "title": "GRPO, DeepSeek-R1 & Reasoning RL",
        "bullets": [
            "Group Relative Policy Optimization (GRPO) removes the critic network",
            "Normalizes advantages within a group of sampled rollouts per prompt",
            "DAPO and DeepSeek-R1 use verifiable rule rewards for long chain-of-thought",
        ],
        "hot_words": ["GRPO", "Group Relative Policy Optimization", "DeepSeek-R1", "DAPO", "verifiable reward"],
        "glossary": {
            "Group Relative Policy Optimization": "组相对策略优化",
            "GRPO": "组相对策略优化",
            "chain of thought": "思维链",
            "policy gradient": "策略梯度",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 6: GRPO & DeepSeek-R1)",
    },
    {
        "slide_id": "lec08_s01",
        "deck_title": "Lecture 8: Final Projects & Research Sharing",
        "page_hint": "Slide 24-27",
        "title": "Domain LLMs & Hybrid Feedback (HuatuoGPT / Soundwave)",
        "bullets": [
            "HuatuoGPT combines distilled instruction data with real-world doctor data",
            "RLMF aligns medical LLMs using mixed feedback from ChatGPT and physicians",
            "Soundwave aligns speech and text with 1/50 training data via CTC loss",
        ],
        "hot_words": ["HuatuoGPT", "RLMF", "Soundwave", "CTC loss", "AceGPT"],
        "glossary": {
            "mixed feedback": "混合反馈",
            "distilled data": "蒸馏数据",
            "CTC loss": "CTC损失",
            "vocabulary expansion": "词表扩展",
        },
        "source": "Lecture08_Final_Projects_and_Research_Sharing.pdf (pp. 24-27)",
    },
    {
        "slide_id": "lec08_s02",
        "deck_title": "Lecture 8: Final Projects & Research Sharing",
        "page_hint": "Slide 46-47",
        "title": "Track H: AI Entrepreneurship & Unit Economics",
        "bullets": [
            "Problem before product: 10 Mom Test interviews about past behaviour",
            "AI unit economics: cost per active user vs ARPU and CAC",
            "PMF signals: retention curves and Sean Ellis test >= 40% very disappointed",
        ],
        "hot_words": ["Mom Test", "Lean Canvas", "unit economics", "Sean Ellis test", "ARPU", "CAC"],
        "glossary": {
            "unit economics": "单位经济效益",
            "retention curve": "留存曲线",
            "willingness to pay": "付费意愿",
            "product market fit": "产品市场契合度",
        },
        "source": "Lecture08_Final_Projects_and_Research_Sharing.pdf (pp. 46-47)",
    },
    {
        "slide_id": "lec11_s01",
        "deck_title": "Lecture 11: Efficiency in LLMs",
        "page_hint": "Slide 1",
        "title": "FlashAttention & IO-Aware Exact Attention",
        "bullets": [
            "Standard attention materializes N x N attention matrix in slow HBM",
            "FlashAttention uses tiling and online softmax inside fast SRAM",
            "Achieves exact attention output with linear memory complexity",
        ],
        "hot_words": ["FlashAttention", "HBM", "SRAM", "tiling", "online softmax"],
        "glossary": {
            "FlashAttention": "FlashAttention高效注意力",
            "memory bandwidth": "内存带宽",
            "tiling": "分块计算",
            "kernel fusion": "算子融合",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 11: FlashAttention)",
    },
    {
        "slide_id": "lec11_s02",
        "deck_title": "Lecture 11: Efficiency in LLMs",
        "page_hint": "Slide 2",
        "title": "vLLM Serving & PagedAttention",
        "bullets": [
            "Autoregressive decoding caches past keys and values (KV Cache)",
            "Contiguous KV allocation wastes memory via internal fragmentation",
            "PagedAttention manages KV blocks non-contiguously like OS virtual memory",
        ],
        "hot_words": ["PagedAttention", "vLLM", "KV cache", "Key Value Cache", "memory fragmentation"],
        "glossary": {
            "PagedAttention": "分页注意力",
            "Key Value Cache": "键值缓存",
            "KV cache": "键值缓存",
            "continuous batching": "连续批处理",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 11: vLLM PagedAttention)",
    },
    {
        "slide_id": "lec11_s03",
        "deck_title": "Lecture 11: Efficiency in LLMs",
        "page_hint": "Slide 3",
        "title": "Speculative Decoding",
        "bullets": [
            "Small draft model proposes K candidate tokens autoregressively",
            "Target model verifies all K tokens in one parallel forward pass",
            "Lossless rejection sampling preserves the exact target distribution",
        ],
        "hot_words": ["Speculative Decoding", "draft model", "target model", "rejection sampling"],
        "glossary": {
            "speculative decoding": "投机解码",
            "draft model": "草稿模型",
            "rejection sampling": "拒绝采样",
            "time to first token": "首字延迟",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 11: Speculative Decoding)",
    },
    {
        "slide_id": "lec11_s04",
        "deck_title": "Lecture 11: Efficiency in LLMs",
        "page_hint": "Slide 4",
        "title": "Parameter-Efficient Fine-Tuning & Sparse MoE",
        "bullets": [
            "Low-Rank Adaptation (LoRA) freezes base weights and injects low-rank matrices",
            "QLoRA combines 4-bit NormalFloat quantization with LoRA adapters",
            "Mixture of Experts (MoE) activates sparse top-k experts per token",
        ],
        "hot_words": ["Low-Rank Adaptation", "LoRA", "QLoRA", "Mixture of Experts", "MoE", "ZeRO"],
        "glossary": {
            "low rank adaptation": "低秩自适应",
            "quantization": "量化",
            "mixture of experts": "混合专家模型",
            "load balancing": "负载均衡",
        },
        "source": "CSC5051 Fall 2026 Syllabus (Lecture 11: LoRA, QLoRA, Switch Transformers)",
    },
]

# 完整 50 个 CSC5051 核心术语表（供 always_k 对照 Blackboard 原版课件核验签字）
CATALOG_50_TERMS = [
    # Lecture 4 (16 词)
    ("Transformer", "lec04_s01", ["Transformer", "变换器"], "直译为变压器"),
    ("Scaled Dot-Product Attention", "lec04_s01", ["缩放点积注意力"], "漏译“缩放”或拆碎"),
    ("Multi-Head Attention", "lec04_s01", ["多头注意力"], "误识为 multi-hat 译成多帽"),
    ("Query Key Value", "lec04_s01", ["查询键和值", "QKV"], "直译为询问钥匙价值"),
    ("Layer Normalization", "lec04_s01", ["层归一化", "层标准化"], "译成层次正常化"),
    ("Residual Connection", "lec04_s01", ["残差连接"], "译成剩余连接"),
    ("Self-Attention", "lec04_s02", ["自注意力"], "一般能命中"),
    ("Rotary Position Embedding", "lec04_s02", ["旋转位置编码", "RoPE"], "误识为 rope 译成绳子位置嵌入"),
    ("Context Window", "lec04_s02", ["上下文窗口"], "译成语境窗户"),
    ("Length Extrapolation", "lec04_s02", ["长度外推"], "译成长度推断"),
    ("Autoregressive", "lec04_s03", ["自回归"], "误识为 auto aggressive"),
    ("Perplexity", "lec04_s03", ["困惑度"], "误译为复杂性"),
    ("Tokenization", "lec04_s03", ["分词", "词元化"], "直译为代币化"),
    ("Byte Pair Encoding", "lec04_s03", ["字节对编码", "BPE"], "音译或错译"),
    ("Scaling Laws", "lec04_s03", ["缩放定律", "尺度定律"], "误译为攀爬法则或比例法律"),
    ("Emergent Abilities", "lec04_s03", ["涌现能力"], "误译为紧急能力"),
    # Lecture 6 (17 词)
    ("Supervised Fine-Tuning", "lec06_s01", ["监督微调", "有监督微调"], "译成监管精细调整"),
    ("Reward Model", "lec06_s01", ["奖励模型"], "译成报酬模式"),
    ("Reward Hacking", "lec06_s01", ["奖励黑客", "奖励作弊", "奖励篡改"], "直译为报酬砍杀"),
    ("Proximal Policy Optimization", "lec06_s01", ["近端策略优化", "PPO"], "误译为近距离政策最佳化"),
    ("KL Divergence Penalty", "lec06_s01", ["KL散度惩罚"], "漏译散度或 KL 听写错误"),
    ("Reference Policy", "lec06_s02", ["参考策略"], "译成参照政策"),
    ("RLHF", "lec06_s02", ["基于人类反馈的强化学习"], "缩写未展开或识别成字母乱码"),
    ("Direct Preference Optimization", "lec06_s02", ["直接偏好优化", "DPO"], "译成直接喜好最佳化"),
    ("Preference Pairs", "lec06_s02", ["偏好对", "偏好样本对"], "译成喜欢的一双"),
    ("Alignment", "lec06_s02", ["对齐"], "译成排列/校准"),
    ("Group Relative Policy Optimization", "lec06_s03", ["组相对策略优化", "GRPO"], "译成团体关系政策优化"),
    ("Advantage Estimation", "lec06_s03", ["优势估计"], "译成优点评估"),
    ("Critic Network", "lec06_s03", ["评论家网络", "价值网络"], "译成批评者网"),
    ("Chain of Thought", "lec06_s03", ["思维链", "CoT"], "直译为思考链条"),
    ("Verifiable Reward", "lec06_s03", ["可验证奖励"], "译成能核实的报酬"),
    ("Policy Gradient", "lec06_s03", ["策略梯度"], "译成政策斜率"),
    ("Process Reward", "lec06_s03", ["过程奖励"], "译成程序报酬"),
    # Lecture 11 + Lecture 8 (17 词)
    ("FlashAttention", "lec11_s01", ["FlashAttention", "闪存注意力"], "听写为 flesh attention"),
    ("Kernel Fusion", "lec11_s01", ["算子融合", "内核融合"], "直译为核心融化"),
    ("Tiling", "lec11_s01", ["分块", "分块计算"], "直译为铺瓷砖"),
    ("Online Softmax", "lec11_s01", ["在线 Softmax"], "softmax 被吞音"),
    ("Memory Bandwidth", "lec11_s01", ["内存带宽", "显存带宽"], "译成记忆频宽"),
    ("Key Value Cache", "lec11_s02", ["键值缓存", "KV缓存"], "直译为关键价值隐藏处"),
    ("PagedAttention", "lec11_s02", ["分页注意力"], "听写为 page attention 译成页面注意"),
    ("Memory Fragmentation", "lec11_s02", ["内存碎片", "显存碎片"], "译成记忆破碎"),
    ("Continuous Batching", "lec11_s02", ["连续批处理"], "译成持续成批"),
    ("Speculative Decoding", "lec11_s03", ["投机解码", "推测解码"], "直译为猜测破译"),
    ("Draft Model", "lec11_s03", ["草稿模型"], "译成草案模特或征兵模型"),
    ("Rejection Sampling", "lec11_s03", ["拒绝采样"], "译成排斥抽样"),
    ("Time to First Token", "lec11_s03", ["首字延迟", "首词元延迟"], "直译为到第一个代币的时间"),
    ("Low-Rank Adaptation", "lec11_s04", ["低秩自适应", "LoRA"], "误译为低排名适应"),
    ("Quantization", "lec11_s04", ["量化"], "误识或译成数量化"),
    ("Mixture of Experts", "lec11_s04", ["混合专家", "混合专家模型", "MoE"], "译成专家混合物"),
    ("Unit Economics", "lec08_s02", ["单位经济", "单位经济效益"], "译成单元经济学"),
]

# 12 句自动化语音评测句（每句将目标术语放在句末，便于精确测量首次命中与双语延迟）
EVAL_SENTENCES = [
    {
        "id": "term_01",
        "slide_id": "lec04_s01",
        "sentence": "To attend to information from different representation subspaces at the same time, the Transformer uses Multi-Head Attention.",
        "english": "Multi-Head Attention",
        "chinese": ["多头注意力"],
        "mock_baseline_en": "multi hat attention",
        "mock_baseline_zh": "多帽注意",
    },
    {
        "id": "term_02",
        "slide_id": "lec04_s02",
        "sentence": "Modern open language models replace absolute positional encodings with Rotary Position Embedding.",
        "english": "Rotary Position Embedding",
        "chinese": ["旋转位置编码"],
        "mock_baseline_en": "rope tree position embedding",
        "mock_baseline_zh": "绳树位置嵌入",
    },
    {
        "id": "term_03",
        "slide_id": "lec04_s03",
        "sentence": "Before training a flagship model, researchers predict its validation loss using Scaling Laws.",
        "english": "Scaling Laws",
        "chinese": ["缩放定律", "尺度定律"],
        "mock_baseline_en": "scaling laws",
        "mock_baseline_zh": "攀爬法律",
    },
    {
        "id": "term_04",
        "slide_id": "lec06_s01",
        "sentence": "When a policy exploits loopholes in the proxy score without improving helpfulness, we call it Reward Hacking.",
        "english": "Reward Hacking",
        "chinese": ["奖励黑客", "奖励作弊", "奖励篡改"],
        "mock_baseline_en": "reward hacking",
        "mock_baseline_zh": "报酬砍杀",
    },
    {
        "id": "term_05",
        "slide_id": "lec06_s01",
        "sentence": "To prevent the updated policy from drifting too far from the reference model, we add a KL Divergence Penalty.",
        "english": "KL Divergence Penalty",
        "chinese": ["KL散度惩罚", "KL 散度惩罚"],
        "mock_baseline_en": "k l divergence penalty",
        "mock_baseline_zh": "KL分歧罚款",
    },
    {
        "id": "term_06",
        "slide_id": "lec06_s02",
        "sentence": "Instead of fitting a separate reward model first, we can optimize human preferences with Direct Preference Optimization.",
        "english": "Direct Preference Optimization",
        "chinese": ["直接偏好优化"],
        "mock_baseline_en": "direct preference optimization",
        "mock_baseline_zh": "直接喜好最佳化",
    },
    {
        "id": "term_07",
        "slide_id": "lec06_s03",
        "sentence": "DeepSeek drops the critic network by estimating relative advantages inside each rollout batch using Group Relative Policy Optimization.",
        "english": "Group Relative Policy Optimization",
        "chinese": ["组相对策略优化"],
        "mock_baseline_en": "group relative policy optimization",
        "mock_baseline_zh": "团体关系政策优化",
    },
    {
        "id": "term_08",
        "slide_id": "lec11_s01",
        "sentence": "By keeping intermediate attention blocks inside fast SRAM via tiling, GPUs accelerate training with FlashAttention.",
        "english": "FlashAttention",
        "chinese": ["FlashAttention", "闪存注意力"],
        "mock_baseline_en": "flesh attention",
        "mock_baseline_zh": "肉体注意",
    },
    {
        "id": "term_09",
        "slide_id": "lec11_s02",
        "sentence": "During long autoregressive generation, storing past attention states avoids recomputation through a Key Value Cache.",
        "english": "Key Value Cache",
        "chinese": ["键值缓存", "KV缓存"],
        "mock_baseline_en": "key value cash",
        "mock_baseline_zh": "关键价值现金",
    },
    {
        "id": "term_10",
        "slide_id": "lec11_s02",
        "sentence": "Inspired by virtual memory pages in operating systems, vLLM eliminates memory fragmentation using PagedAttention.",
        "english": "PagedAttention",
        "chinese": ["分页注意力"],
        "mock_baseline_en": "page attention",
        "mock_baseline_zh": "页面注意",
    },
    {
        "id": "term_11",
        "slide_id": "lec11_s03",
        "sentence": "To speed up decoding without changing the output distribution, a fast draft model proposes tokens for Speculative Decoding.",
        "english": "Speculative Decoding",
        "chinese": ["投机解码", "推测解码"],
        "mock_baseline_en": "speculative decoding",
        "mock_baseline_zh": "猜测破译",
    },
    {
        "id": "term_12",
        "slide_id": "lec11_s04",
        "sentence": "When GPU memory is tight, we freeze the pretrained weights and fine tune small rank matrices via Low-Rank Adaptation.",
        "english": "Low-Rank Adaptation",
        "chinese": ["低秩自适应", "低秩适配"],
        "mock_baseline_en": "low rank adaptation",
        "mock_baseline_zh": "低排名适应",
    },
]


def synthesize_sentences_powershell(sentences: list[dict], out_dir: Path) -> list[Path]:
    """调用 Windows PowerShell SAPI 为每句生成独立的 16kHz 16-bit mono WAV 文件。"""
    ps_lines = [
        "Add-Type -AssemblyName System.Speech",
        "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer",
        "$voices = $synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'en-*' }",
        "if ($voices) { $synth.SelectVoice($voices[0].VoiceInfo.Name) }",
        "$synth.Rate = 0",
        "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)",
    ]
    wav_paths: list[Path] = []
    for item in sentences:
        p = out_dir / f"{item['id']}.wav"
        wav_paths.append(p)
        escaped = item["sentence"].replace("'", "''")
        ps_lines.append(f"$synth.SetOutputToWaveFile('{str(p)}', $fmt)")
        ps_lines.append(f"$synth.Speak('{escaped}')")
        ps_lines.append("$synth.SetOutputToNull()")

    ps_script = out_dir / "synth.ps1"
    ps_script.write_text("\n".join(ps_lines), encoding="utf-8-sig")
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script)],
        check=True,
    )
    return wav_paths


def build_clean_and_noisy_wav(wav_paths: list[Path], sentences: list[dict]) -> tuple[list[dict], Path, Path]:
    """拼接每句音频并按真实 PCM 帧长回算起止秒数，同时合成混响+底噪教室版本。"""
    silence_frames = int(SAMPLE_RATE * PAUSE_SECONDS)
    silence_bytes = b"\x00" * (silence_frames * SAMPLE_WIDTH)
    leading_silence_sec = 0.5
    leading_bytes = b"\x00" * (int(SAMPLE_RATE * leading_silence_sec) * SAMPLE_WIDTH)

    pcm_parts = [leading_bytes]
    cursor_sec = leading_silence_sec
    markers = []

    for item, wav_path in zip(sentences, wav_paths):
        with wave.open(str(wav_path), "rb") as w:
            if w.getframerate() != SAMPLE_RATE or w.getnchannels() != CHANNELS or w.getsampwidth() != SAMPLE_WIDTH:
                raise RuntimeError(
                    f"合成音频格式不符合 16kHz/1ch/16bit: {wav_path} -> "
                    f"rate={w.getframerate()}, ch={w.getnchannels()}, width={w.getsampwidth()}"
                )
            frames = w.readframes(w.getnframes())

        duration_sec = len(frames) / (SAMPLE_RATE * SAMPLE_WIDTH)
        start_sec = round(cursor_sec, 3)
        end_sec = round(cursor_sec + duration_sec, 3)

        markers.append(
            {
                "id": item["id"],
                "slide_id": item["slide_id"],
                "start": start_sec,
                "end": end_sec,
                "sentence": item["sentence"],
                "english": item["english"],
                "chinese": item["chinese"],
                "mock_baseline_en": item["mock_baseline_en"],
                "mock_baseline_zh": item["mock_baseline_zh"],
            }
        )
        pcm_parts.append(frames)
        pcm_parts.append(silence_bytes)
        cursor_sec += duration_sec + PAUSE_SECONDS

    clean_pcm = b"".join(pcm_parts)
    clean_path = BENCH_DIR / "csc5051_lecture_eval.wav"
    with wave.open(str(clean_path), "wb") as out_wav:
        out_wav.setnchannels(CHANNELS)
        out_wav.setsampwidth(SAMPLE_WIDTH)
        out_wav.setframerate(SAMPLE_RATE)
        out_wav.writeframes(clean_pcm)

    # 构造教室远场混响 + 背景底噪音频（固定随机种子，确保可复现）
    samples = array.array("h")
    samples.frombytes(clean_pcm)
    rng = random.Random(SEED)
    delay_echo1 = int(0.032 * SAMPLE_RATE)  # 32ms 早期墙面反射
    delay_echo2 = int(0.071 * SAMPLE_RATE)  # 71ms 二次反射
    noisy = array.array("h", [0] * len(samples))

    # 估计信号有效均方根，用于按 SNR=12dB 添加高斯底噪
    non_zero = [float(x) for x in samples if abs(x) > 50]
    rms_signal = math.sqrt(sum(x * x for x in non_zero) / max(1, len(non_zero)))
    noise_std = rms_signal / (10 ** (12.0 / 20.0))

    for idx, s in enumerate(samples):
        val = float(s) * 0.78
        if idx >= delay_echo1:
            val += 0.24 * float(samples[idx - delay_echo1])
        if idx >= delay_echo2:
            val += 0.14 * float(samples[idx - delay_echo2])
        val += rng.gauss(0.0, noise_std)
        clipped = max(-32768, min(32767, int(round(val))))
        noisy[idx] = clipped

    noisy_path = BENCH_DIR / "csc5051_lecture_noisy.wav"
    with wave.open(str(noisy_path), "wb") as out_wav:
        out_wav.setnchannels(CHANNELS)
        out_wav.setsampwidth(SAMPLE_WIDTH)
        out_wav.setframerate(SAMPLE_RATE)
        out_wav.writeframes(noisy.tobytes())

    return markers, clean_path, noisy_path


def main() -> None:
    SLIDES_DIR.mkdir(parents=True, exist_ok=True)
    BENCH_DIR.mkdir(parents=True, exist_ok=True)

    # 1. 写入结构化课件库
    decks_path = SLIDES_DIR / "csc5051_decks.json"
    decks_path.write_text(json.dumps(DECK_SLIDES, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2. 写入 50 词完整术语表（供组员对照原版课件核验）
    catalog = [
        {
            "index": i + 1,
            "english": term,
            "slide_id": slide_id,
            "chinese_gold": zh_list,
            "common_baseline_error": err_note,
            "verified": False,
            "verified_by": "",
        }
        for i, (term, slide_id, zh_list, err_note) in enumerate(CATALOG_50_TERMS)
    ]
    catalog_path = BENCH_DIR / "csc5051_50terms_catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3. 合成干净和噪声评测音频，写入精确起止时间戳
    with tempfile.TemporaryDirectory() as tmp:
        wav_paths = synthesize_sentences_powershell(EVAL_SENTENCES, Path(tmp))
        markers, clean_wav, noisy_wav = build_clean_and_noisy_wav(wav_paths, EVAL_SENTENCES)

    eval_json_path = BENCH_DIR / "csc5051_terms_eval.json"
    eval_json_path.write_text(json.dumps(markers, ensure_ascii=False, indent=2), encoding="utf-8")

    total_sec = markers[-1]["end"] + PAUSE_SECONDS if markers else 0.0
    print(f"已生成课件页: {len(DECK_SLIDES)} 张 -> {decks_path}")
    print(f"已生成 50 词目录: {len(catalog)} 条 -> {catalog_path}")
    print(f"已生成评测集: {len(markers)} 句 (总长 {total_sec:.2f}s) -> {eval_json_path}")
    print(f"干净音频: {clean_wav} ({clean_wav.stat().st_size} bytes)")
    print(f"教室噪声音频: {noisy_wav} ({noisy_wav.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
