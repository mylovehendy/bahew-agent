import Foundation

/// Pure PCM16 (little-endian) RMS and perceptual UI level meter for voice waveforms.
public enum PcmAudioMeter {
    private static let minDb: Double = -55.0
    private static let maxDb: Double = -6.0
    private static let dbRange: Double = maxDb - minDb
    private static let silenceRms: Double = 1e-4
    private static let uiSnapFloor: Double = 0.005
    private static let decaySnapFloor: Double = 0.02

    private static func clamp01(_ value: Double) -> Double {
        if value <= 0 { return 0 }
        if value >= 1 { return 1 }
        return value
    }

    public static func computeRmsNormalized(_ pcm16LittleEndian: Data, length: Int? = nil) -> Double {
        let safeLen = max(0, min(length ?? pcm16LittleEndian.count, pcm16LittleEndian.count))
        let sampleCount = safeLen / 2
        guard sampleCount > 0 else { return 0 }

        var sumSquares = 0.0
        pcm16LittleEndian.withUnsafeBytes { raw in
            guard let ptr = raw.baseAddress?.assumingMemoryBound(to: UInt8.self) else { return }
            for i in 0..<sampleCount {
                let offset = i * 2
                let lo = Int(ptr[offset])
                let hi = Int(ptr[offset + 1])
                var sample = (hi << 8) | lo
                if sample >= 0x8000 { sample -= 0x10000 }
                let normalized = Double(sample) / 32768.0
                sumSquares += normalized * normalized
            }
        }
        return clamp01(sqrt(sumSquares / Double(sampleCount)))
    }

    public static func computeUiLevel(
        _ pcm16LittleEndian: Data,
        length: Int? = nil,
        previousLevel: Double = 0
    ) -> Double {
        let rms = computeRmsNormalized(pcm16LittleEndian, length: length)
        let target = rms <= silenceRms ? 0 : clamp01((20.0 * log10(rms) - minDb) / dbRange)
        let prev = clamp01(previousLevel)
        let smoothed = target >= prev ? (prev * 0.35 + target * 0.65) : (prev * 0.72 + target * 0.28)
        return smoothed < uiSnapFloor ? 0 : clamp01(smoothed)
    }

    public static func decayUiLevel(_ previousLevel: Double, factor: Double = 0.4) -> Double {
        let decayed = clamp01(previousLevel) * clamp01(factor)
        return decayed < decaySnapFloor ? 0 : decayed
    }
}
