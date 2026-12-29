/**
 * Zero-dependency Web Standard encoding, UUID, and webhook signature helpers.
 * Safe in browsers, Node 20+, Deno, and edge runtimes.
 */

const BASE64_CHUNK_SIZE = 8192;
const textEncoder = new TextEncoder();

export function uint8ArrayToBase64(bytes: Uint8Array): string {
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += BASE64_CHUNK_SIZE) {
    const chunk = bytes.subarray(i, Math.min(i + BASE64_CHUNK_SIZE, bytes.length));
    let binary = "";
    for (let j = 0; j < chunk.length; j++) {
      binary += String.fromCharCode(chunk[j]!);
    }
    parts.push(binary);
  }
  return btoa(parts.join(""));
}

export function base64ToUint8Array(base64: string): Uint8Array {
  const binary = atob(base64);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

export function generateUuid(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") {
    return c.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (c && typeof c.getRandomValues === "function") {
    c.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i++) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6]! & 0x0f) | 0x40;
  bytes[8] = (bytes[8]! & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
  return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10, 16).join("")}`;
}

function bytesToHex(bytes: Uint8Array): string {
  let hex = "";
  for (let i = 0; i < bytes.length; i++) {
    hex += bytes[i]!.toString(16).padStart(2, "0");
  }
  return hex;
}

function timingSafeEqualHex(a: string, b: string): boolean {
  const normA = a.toLowerCase();
  const normB = b.toLowerCase();
  if (normA.length !== normB.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < normA.length; i++) {
    diff |= normA.charCodeAt(i) ^ normB.charCodeAt(i);
  }
  return diff === 0;
}

export interface VerifyWebhookSignatureInput {
  secret: string;
  signatureHeader: string;
  timestampHeader: string | number;
  rawBody: string | Uint8Array;
  toleranceSeconds?: number;
  nowEpochSeconds?: number;
}

/**
 * Verifies HMAC-SHA256 webhook signature header `t=<ts>,v1=<hex>` using Web Crypto (`crypto.subtle`),
 * matching `saas_agent.event_engine.webhooks.sign_webhook_payload`.
 */
export async function verifyWebhookSignature(input: VerifyWebhookSignatureInput): Promise<boolean> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    throw new Error("Web Crypto API (crypto.subtle) is required for verifyWebhookSignature");
  }

  const ts = typeof input.timestampHeader === "number"
    ? Math.trunc(input.timestampHeader)
    : Number.parseInt(input.timestampHeader.trim(), 10);
  if (!Number.isFinite(ts)) {
    return false;
  }

  if (input.toleranceSeconds !== undefined && input.toleranceSeconds >= 0) {
    const now = input.nowEpochSeconds ?? Math.floor(Date.now() / 1000);
    if (Math.abs(now - ts) > input.toleranceSeconds) {
      return false;
    }
  }

  let candidateV1: string | null = null;
  const trimmedHeader = input.signatureHeader.trim();
  if (trimmedHeader.includes("=")) {
    for (const part of trimmedHeader.split(",")) {
      const idx = part.indexOf("=");
      if (idx <= 0) continue;
      const key = part.slice(0, idx).trim();
      const val = part.slice(idx + 1).trim();
      if (key === "v1" && val) {
        candidateV1 = val;
        break;
      }
    }
  } else if (trimmedHeader.length > 0) {
    candidateV1 = trimmedHeader;
  }
  if (!candidateV1) {
    return false;
  }

  const prefixBytes = textEncoder.encode(`${ts}.`);
  const bodyBytes = typeof input.rawBody === "string" ? textEncoder.encode(input.rawBody) : input.rawBody;
  const signedBytes = new Uint8Array(prefixBytes.length + bodyBytes.length);
  signedBytes.set(prefixBytes, 0);
  signedBytes.set(bodyBytes, prefixBytes.length);

  const key = await subtle.importKey(
    "raw",
    textEncoder.encode(input.secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sigBuf = await subtle.sign("HMAC", key, signedBytes);
  const expectedHex = bytesToHex(new Uint8Array(sigBuf));
  return timingSafeEqualHex(expectedHex, candidateV1);
}
