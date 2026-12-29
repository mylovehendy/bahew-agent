const MIN_DB = -55.0;
const MAX_DB = -6.0;
const DB_RANGE = MAX_DB - MIN_DB;
const SILENCE_RMS = 1e-4;
const UI_SNAP_FLOOR = 0.005;
const DECAY_SNAP_FLOOR = 0.02;

function clamp01(value: number): number {
  if (value <= 0) return 0;
  if (value >= 1) return 1;
  return value;
}

/**
 * Pure PCM16 (little-endian) RMS and perceptual UI level meter for real-time voice waveforms.
 */
export const PcmAudioMeter = {
  /**
   * Computes normalized linear RMS in `[0, 1]` for signed 16-bit little-endian PCM bytes.
   */
  computeRmsNormalized(pcm16LittleEndian: Uint8Array, length: number = pcm16LittleEndian.length): number {
    const safeLength = Math.max(0, Math.min(length, pcm16LittleEndian.length));
    const sampleCount = Math.floor(safeLength / 2);
    if (sampleCount <= 0) return 0;

    let sumSquares = 0;
    for (let i = 0; i < sampleCount; i++) {
      const offset = i * 2;
      const lo = pcm16LittleEndian[offset]!;
      const hi = pcm16LittleEndian[offset + 1]!;
      let sample = (hi << 8) | lo;
      if (sample >= 0x8000) sample -= 0x10000;
      const normalized = sample / 32768.0;
      sumSquares += normalized * normalized;
    }
    return clamp01(Math.sqrt(sumSquares / sampleCount));
  },

  /**
   * Maps linear RMS into a perceptually scaled dBFS level (`[-55 dB, -6 dB] -> [0, 1]`)
   * with fast-attack / smooth-release exponential smoothing for UI waveform rendering.
   */
  computeUiLevel(
    pcm16LittleEndian: Uint8Array,
    length: number = pcm16LittleEndian.length,
    previousLevel = 0,
  ): number {
    const rms = PcmAudioMeter.computeRmsNormalized(pcm16LittleEndian, length);
    const target =
      rms <= SILENCE_RMS ? 0 : clamp01((20.0 * Math.log10(rms) - MIN_DB) / DB_RANGE);
    const prev = clamp01(previousLevel);
    const smoothed = target >= prev ? prev * 0.35 + target * 0.65 : prev * 0.72 + target * 0.28;
    return smoothed < UI_SNAP_FLOOR ? 0 : clamp01(smoothed);
  },

  /**
   * Smoothly decays a previously displayed UI level toward `0` when playback goes idle.
   */
  decayUiLevel(previousLevel: number, factor = 0.4): number {
    const decayed = clamp01(previousLevel) * clamp01(factor);
    return decayed < DECAY_SNAP_FLOOR ? 0 : decayed;
  },
} as const;
