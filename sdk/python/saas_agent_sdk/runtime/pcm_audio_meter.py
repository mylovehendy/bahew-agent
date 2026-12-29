"""Pure PCM16 (little-endian) RMS and perceptual UI level meter."""

from __future__ import annotations

import math
import struct
from typing import Optional

_MIN_DB = -55.0
_MAX_DB = -6.0
_DB_RANGE = _MAX_DB - _MIN_DB
_SILENCE_RMS = 1e-4
_UI_SNAP_FLOOR = 0.005
_DECAY_SNAP_FLOOR = 0.02


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


class PcmAudioMeter:
    """Computes normalized RMS and smoothed perceptual dBFS levels for PCM16 audio."""

    @staticmethod
    def compute_rms_normalized(pcm16_le: bytes, length: Optional[int] = None) -> float:
        safe_len = len(pcm16_le) if length is None else max(0, min(length, len(pcm16_le)))
        sample_count = safe_len // 2
        if sample_count <= 0:
            return 0.0
        samples = struct.unpack(f"<{sample_count}h", pcm16_le[: sample_count * 2])
        sum_sq = sum((s / 32768.0) ** 2 for s in samples)
        return _clamp01(math.sqrt(sum_sq / sample_count))

    @staticmethod
    def compute_ui_level(
        pcm16_le: bytes,
        length: Optional[int] = None,
        previous_level: float = 0.0,
    ) -> float:
        rms = PcmAudioMeter.compute_rms_normalized(pcm16_le, length)
        target = 0.0 if rms <= _SILENCE_RMS else _clamp01((20.0 * math.log10(rms) - _MIN_DB) / _DB_RANGE)
        prev = _clamp01(previous_level)
        smoothed = prev * 0.35 + target * 0.65 if target >= prev else prev * 0.72 + target * 0.28
        return 0.0 if smoothed < _UI_SNAP_FLOOR else _clamp01(smoothed)

    @staticmethod
    def decay_ui_level(previous_level: float, factor: float = 0.4) -> float:
        decayed = _clamp01(previous_level) * _clamp01(factor)
        return 0.0 if decayed < _DECAY_SNAP_FLOOR else decayed
