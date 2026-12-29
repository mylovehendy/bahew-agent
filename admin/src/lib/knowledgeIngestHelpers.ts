/**
 * Pure helper utilities for large knowledge-base document ingestion.
 * Kept free of React / Ant Design imports so it can be unit-tested in Node.
 */

/** Matches backend `IngestDocumentRequest.content` `max_length=1_000_000`. */
export const BACKEND_CONTENT_MAX_CHARS = 1_000_000;

/** Default target max characters per split document part for reliable async indexing & RAG. */
export const DEFAULT_SPLIT_PART_MAX_CHARS = 200_000;

/** Matches backend `SAAS_AGENT_MAX_UPLOAD_BYTES` default (10 MiB). */
export const DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

/** File extensions accepted by the Knowledge Base upload picker. */
export const SUPPORTED_KB_FILE_ACCEPT =
  ".txt,.md,.markdown,.pdf,.docx,.html,.htm,.csv,.json,.png,.jpg,.jpeg,.webp";

const PLAIN_TEXT_EXTENSIONS = [
  ".txt",
  ".md",
  ".markdown",
  ".csv",
  ".json",
  ".html",
  ".htm",
  ".log",
  ".xml",
  ".yaml",
  ".yml",
] as const;

export interface SplitDocumentPart {
  index: number;
  total: number;
  title: string;
  content: string;
  charCount: number;
}

export type FileIngestRoute = "file_upload" | "client_text_split" | "too_large_binary";

export function buildPartTitle(baseTitle: string, index: number, total: number): string {
  const safeBase = (baseTitle || "").trim() || "Untitled Document";
  if (total <= 1) {
    return safeBase.slice(0, 255);
  }
  const suffix = ` (Part ${index}/${total})`;
  const maxBaseLen = Math.max(1, 255 - suffix.length);
  return `${safeBase.slice(0, maxBaseLen)}${suffix}`;
}

function collectMarkdownHeadingOffsets(text: string): number[] {
  const offsets: number[] = [];
  let inCodeFence = false;
  let pos = 0;
  const len = text.length;

  while (pos < len) {
    let lineEnd = text.indexOf("\n", pos);
    if (lineEnd === -1) {
      lineEnd = len;
    }
    const line = text.slice(pos, lineEnd);
    const trimmed = line.trimStart();
    if (trimmed.startsWith("```")) {
      inCodeFence = !inCodeFence;
    } else if (!inCodeFence && /^#{1,3}\s+/.test(trimmed)) {
      offsets.push(pos);
    }
    pos = lineEnd + 1;
  }

  return offsets;
}

function findLastHeadingInWindow(
  headingOffsets: number[],
  minSplit: number,
  maxSplit: number,
): number {
  let candidate = -1;
  // Binary search could be used, but linear scan over headings is tiny and crystal clear.
  for (let i = 0; i < headingOffsets.length; i += 1) {
    const off = headingOffsets[i];
    if (off > maxSplit) break;
    if (off >= minSplit) {
      candidate = off;
    }
  }
  return candidate;
}

export function splitLargeDocumentText(
  text: string,
  options: { baseTitle: string; maxPartChars?: number },
): SplitDocumentPart[] {
  const cleaned = (text || "").trim();
  if (!cleaned) {
    return [];
  }

  const requestedMax = options.maxPartChars ?? DEFAULT_SPLIT_PART_MAX_CHARS;
  const maxPartChars = Math.max(
    1000,
    Math.min(BACKEND_CONTENT_MAX_CHARS, Math.floor(requestedMax)),
  );

  if (cleaned.length <= maxPartChars) {
    return [
      {
        index: 1,
        total: 1,
        title: buildPartTitle(options.baseTitle, 1, 1),
        content: cleaned,
        charCount: cleaned.length,
      },
    ];
  }

  const headingOffsets = collectMarkdownHeadingOffsets(cleaned);
  const rawPieces: string[] = [];
  const totalLen = cleaned.length;
  let start = 0;

  while (start < totalLen) {
    // Skip leading whitespace before computing the next window so pieces align cleanly.
    while (start < totalLen && /\s/.test(cleaned[start])) {
      start += 1;
    }
    if (start >= totalLen) break;

    if (totalLen - start <= maxPartChars) {
      const tail = cleaned.slice(start).trim();
      if (tail) rawPieces.push(tail);
      break;
    }

    const maxSplit = start + maxPartChars;
    const minSplit = start + Math.floor(maxPartChars * 0.4);

    let splitAt = findLastHeadingInWindow(headingOffsets, minSplit, maxSplit);
    if (splitAt === -1) {
      const paraBreak = cleaned.lastIndexOf("\n\n", maxSplit);
      if (paraBreak >= minSplit) {
        splitAt = paraBreak;
      }
    }
    if (splitAt === -1) {
      const lineBreak = cleaned.lastIndexOf("\n", maxSplit);
      if (lineBreak >= minSplit) {
        splitAt = lineBreak;
      }
    }
    if (splitAt === -1) {
      const spaceBreak = cleaned.lastIndexOf(" ", maxSplit);
      if (spaceBreak >= minSplit) {
        splitAt = spaceBreak;
      }
    }

    let end = splitAt > start ? splitAt : maxSplit;
    end = Math.max(start + 1, Math.min(totalLen, end));

    const piece = cleaned.slice(start, end).trim();
    if (piece) {
      rawPieces.push(piece);
    }
    start = end;
  }

  const total = rawPieces.length;
  return rawPieces.map((content, idx) => ({
    index: idx + 1,
    total,
    title: buildPartTitle(options.baseTitle, idx + 1, total),
    content,
    charCount: content.length,
  }));
}

export function isPlainTextFile(file: { name: string; type?: string }): boolean {
  const lowerName = (file.name || "").trim().toLowerCase();
  if (PLAIN_TEXT_EXTENSIONS.some((ext) => lowerName.endsWith(ext))) {
    return true;
  }
  const lowerType = (file.type || "").trim().toLowerCase().split(";", 1)[0];
  return lowerType.startsWith("text/") || lowerType === "application/json";
}

export function classifyFileForIngest(
  file: { name: string; size: number; type?: string },
  maxUploadBytes: number = DEFAULT_MAX_UPLOAD_BYTES,
): FileIngestRoute {
  if (file.size <= maxUploadBytes) {
    return "file_upload";
  }
  if (isPlainTextFile(file)) {
    return "client_text_split";
  }
  return "too_large_binary";
}

export function parseMetadataJsonInput(raw?: string): Record<string, unknown> {
  const trimmed = (raw || "").trim();
  if (!trimmed) {
    return {};
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    throw new Error('元数据必须是合法的 JSON 对象，例如 {"category": "manual"}');
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error('元数据必须是合法的 JSON 对象，例如 {"category": "manual"}');
  }
  return parsed as Record<string, unknown>;
}

export function buildSplitPartMetadata(
  baseMeta: Record<string, unknown>,
  opts: {
    splitGroupId: string;
    sourceTitle: string;
    partIndex: number;
    partTotal: number;
    sourceFilename?: string;
  },
): Record<string, unknown> {
  const next: Record<string, unknown> = {
    ...baseMeta,
    split_group_id: opts.splitGroupId,
    source_title: opts.sourceTitle,
    split_part_index: opts.partIndex,
    split_part_total: opts.partTotal,
  };
  if (opts.sourceFilename) {
    next.source_filename = opts.sourceFilename;
  }
  return next;
}

export function extractDocumentError(doc: {
  metadata?: Record<string, unknown> | null;
}): string | null {
  const meta = doc.metadata;
  if (!meta || typeof meta !== "object") {
    return null;
  }
  for (const key of ["error", "last_reindex_error"] as const) {
    const val = meta[key];
    if (typeof val === "string") {
      const trimmed = val.trim();
      if (trimmed) return trimmed;
    }
  }
  return null;
}
