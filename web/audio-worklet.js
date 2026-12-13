/* 环形缓冲 PCM 播放器：主线程把 S16LE 交错 PCM 整块发进来，这里按帧消费。 */

class PcmRingProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.capacity = 0;
    this.buffers = [];
    this.readIndex = 0;
    this.available = 0;
    this.underruns = 0;
    this.dropped = 0;
    this.channels = 0;
    this.targetFrames = 0;
    this.maxFrames = 0;
    this.sinceReport = 0;
    this.port.onmessage = (event) => this.onMessage(event.data);
  }

  configure(channels) {
    this.channels = Math.max(1, channels | 0);
    this.capacity = Math.ceil(sampleRate * 3);
    this.buffers = [];
    for (let i = 0; i < this.channels; i += 1) {
      this.buffers.push(new Float32Array(this.capacity));
    }
    this.readIndex = 0;
    this.available = 0;
    // 目标水位 120ms；超过 400ms 视为积压，丢最旧的数据以压低延迟。
    this.targetFrames = Math.floor(sampleRate * 0.12);
    this.maxFrames = Math.floor(sampleRate * 0.4);
  }

  onMessage(data) {
    if (!data || typeof data !== 'object') return;
    if (data.type === 'config') {
      this.configure(data.channels || 2);
      return;
    }
    if (data.type === 'flush') {
      this.readIndex = 0;
      this.available = 0;
      return;
    }
    if (data.type !== 'pcm') return;
    const pcm = new Int16Array(data.buffer);
    const channels = data.channels || 2;
    if (channels !== this.channels || this.capacity === 0) this.configure(channels);
    const frames = Math.floor(pcm.length / channels);
    if (frames <= 0) return;

    // 写入前先丢弃超水位部分，避免延迟无限增长。
    if (this.available + frames > this.maxFrames) {
      const excess = this.available + frames - this.maxFrames;
      this.readIndex = (this.readIndex + excess) % this.capacity;
      this.available -= excess;
      this.dropped += excess;
    }

    let writeIndex = (this.readIndex + this.available) % this.capacity;
    for (let i = 0; i < frames; i += 1) {
      for (let c = 0; c < channels; c += 1) {
        this.buffers[c][writeIndex] = pcm[i * channels + c] / 32768;
      }
      writeIndex = (writeIndex + 1) % this.capacity;
    }
    this.available += frames;
  }

  process(inputs, outputs) {
    const output = outputs[0];
    if (!output || output.length === 0) return true;
    const frames = output[0].length;
    const channels = Math.min(output.length, this.channels || output.length);

    if (this.available < frames) {
      this.underruns += 1;
    }

    for (let c = 0; c < channels; c += 1) {
      const target = output[c];
      const source = this.buffers[c];
      if (!source) {
        target.fill(0);
        continue;
      }
      let index = this.readIndex;
      for (let i = 0; i < frames; i += 1) {
        if (i < this.available) {
          target[i] = source[index];
          index = (index + 1) % this.capacity;
        } else {
          target[i] = 0;
        }
      }
    }

    const consumed = Math.min(frames, this.available);
    this.readIndex = (this.readIndex + consumed) % this.capacity;
    this.available -= consumed;

    this.sinceReport += frames;
    if (this.sinceReport >= sampleRate) {
      this.sinceReport = 0;
      this.port.postMessage({
        type: 'stats',
        available: this.available,
        underruns: this.underruns,
        dropped: this.dropped,
        sampleRate
      });
    }
    return true;
  }
}

registerProcessor('pcm-ring', PcmRingProcessor);
