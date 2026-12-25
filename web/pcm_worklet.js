/**
 * LectureLens AudioWorklet 离主线程音频采样处理器。
 *
 * 在独立 Web Audio 渲染线程中将浏览器采样率（如 44.1k / 48k）线性抽取降采样至 16kHz Int16 PCM，
 * 并同步计算块内 RMS 能量，每累计 1280 采样点（80ms）通过零拷贝 Transferable 发回主线程，
 * 避免拍照自动裁剪 Canvas 运算阻塞主线程导致声音爆音或断流。
 */
class Pcm16WorkletProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._targetRate = 16000;
    this._chunkSamples = 1280; // 80ms @ 16kHz
    this._ring = new Int16Array(this._chunkSamples);
    this._pos = 0;
    this._phase = 0.0;
    this._sumSq = 0.0;
    this._rawCount = 0;
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || !input[0].length) {
      return true;
    }
    const ch = input[0];
    const ratio = sampleRate / this._targetRate;

    for (let i = 0; i < ch.length; i++) {
      this._sumSq += ch[i] * ch[i];
      this._rawCount++;
    }

    if (ratio <= 1.001) {
      for (let i = 0; i < ch.length; i++) {
        const s = Math.max(-1, Math.min(1, ch[i]));
        this._ring[this._pos++] = s < 0 ? s * 0x8000 : s * 0x7fff;
        if (this._pos >= this._chunkSamples) {
          this._flush();
        }
      }
    } else {
      while (this._phase < ch.length) {
        const idx = Math.floor(this._phase);
        const s = Math.max(-1, Math.min(1, ch[idx]));
        this._ring[this._pos++] = s < 0 ? s * 0x8000 : s * 0x7fff;
        if (this._pos >= this._chunkSamples) {
          this._flush();
        }
        this._phase += ratio;
      }
      this._phase -= ch.length;
    }
    return true;
  }

  _flush() {
    const out = this._ring.slice(0, this._pos);
    const rms = this._rawCount > 0 ? Math.sqrt(this._sumSq / this._rawCount) : 0;
    this.port.postMessage({ pcm: out.buffer, rms }, [out.buffer]);
    this._pos = 0;
    this._sumSq = 0;
    this._rawCount = 0;
  }
}

registerProcessor("pcm16-worklet", Pcm16WorkletProcessor);
