import type { SaasAgentClient } from "../client.ts";
import { SaasAgentError } from "../error.ts";
import type { JsonObject } from "../protocol/agui.ts";
import type { FileMetadata } from "../protocol/models.ts";

export const DEFAULT_MAX_UPLOAD_BYTES = 10 * 1024 * 1024; // Matches SAAS_AGENT_MAX_UPLOAD_BYTES

export interface AttachmentOptions {
  purpose?: string;
  maxUploadBytes?: number;
  maxImageDimensionPx?: number;
  jpegQuality?: number;
  metadata?: JsonObject;
  signal?: AbortSignal;
}

export interface PreparedAttachmentPayload {
  filename: string;
  mimeType: string;
  data: Blob;
}

function defaultFilenameForMime(mime: string): string {
  if (mime === "image/jpeg") return "upload.jpg";
  if (mime === "image/png") return "upload.png";
  if (mime === "application/pdf") return "upload.pdf";
  if (mime.startsWith("audio/")) return "upload.m4a";
  if (mime.startsWith("video/")) return "upload.mp4";
  return "upload.bin";
}

function normalizeJpegFilename(filename: string): string {
  const dotIdx = filename.lastIndexOf(".");
  if (dotIdx > 0) {
    return `${filename.slice(0, dotIdx)}.jpg`;
  }
  return `${filename}.jpg`;
}

async function compressImageIfPossible(
  filename: string,
  mimeType: string,
  blob: Blob,
  maxUploadBytes: number,
  maxImageDimensionPx: number,
  jpegQuality: number,
): Promise<PreparedAttachmentPayload> {
  if (typeof globalThis.createImageBitmap !== "function") {
    return { filename, mimeType, data: blob };
  }

  let bitmap: ImageBitmap | null = null;
  try {
    bitmap = await globalThis.createImageBitmap(blob);
    const maxSide = Math.max(bitmap.width, bitmap.height);
    const needsResize = maxImageDimensionPx > 0 && maxSide > maxImageDimensionPx;
    const needsReencode =
      blob.size > maxUploadBytes || mimeType === "image/heic" || mimeType === "image/heif";
    if (!needsResize && !needsReencode) {
      return { filename, mimeType, data: blob };
    }

    const scale = needsResize ? maxImageDimensionPx / maxSide : 1;
    const targetWidth = Math.max(1, Math.round(bitmap.width * scale));
    const targetHeight = Math.max(1, Math.round(bitmap.height * scale));
    const quality = Math.max(0.1, Math.min(1, jpegQuality));

    let encoded: Blob | null = null;
    if (typeof OffscreenCanvas !== "undefined") {
      const canvas = new OffscreenCanvas(targetWidth, targetHeight);
      const ctx = canvas.getContext("2d");
      if (ctx) {
        ctx.drawImage(bitmap, 0, 0, targetWidth, targetHeight);
        encoded = await canvas.convertToBlob({ type: "image/jpeg", quality });
      }
    } else if (typeof document !== "undefined" && typeof document.createElement === "function") {
      const canvas = document.createElement("canvas");
      canvas.width = targetWidth;
      canvas.height = targetHeight;
      const ctx = canvas.getContext("2d");
      if (ctx) {
        ctx.drawImage(bitmap, 0, 0, targetWidth, targetHeight);
        encoded = await new Promise<Blob | null>((resolve) =>
          canvas.toBlob((b) => resolve(b), "image/jpeg", quality),
        );
      }
    }

    if (!encoded) {
      return { filename, mimeType, data: blob };
    }
    return {
      filename: normalizeJpegFilename(filename),
      mimeType: "image/jpeg",
      data: encoded,
    };
  } catch {
    return { filename, mimeType, data: blob };
  } finally {
    bitmap?.close();
  }
}

/**
 * Browser multimodal attachment pre-processor & uploader targeting `POST /v1/files`.
 *
 * Downscales large non-GIF images client-side (when Canvas/ImageBitmap APIs exist)
 * and enforces `maxUploadBytes` before hitting the network.
 */
export class BrowserAttachmentProcessor {
  private readonly client: SaasAgentClient;

  constructor(client: SaasAgentClient) {
    this.client = client;
  }

  async uploadFile(
    file: File | Blob,
    options?: AttachmentOptions & { filename?: string },
  ): Promise<FileMetadata> {
    const payload = await this.preparePayload(file, options);
    return this.client.files.upload({
      filename: payload.filename,
      contentType: payload.mimeType,
      data: payload.data,
      purpose: options?.purpose ?? "attachment",
      metadata: options?.metadata,
      signal: options?.signal,
    });
  }

  async preparePayload(
    file: File | Blob,
    options?: AttachmentOptions & { filename?: string },
  ): Promise<PreparedAttachmentPayload> {
    const maxUploadBytes = options?.maxUploadBytes ?? DEFAULT_MAX_UPLOAD_BYTES;
    const maxImageDimensionPx = options?.maxImageDimensionPx ?? 2048;
    const jpegQuality = options?.jpegQuality ?? 0.85;

    const rawMime = file.type || "application/octet-stream";
    const fileNameFromObj =
      typeof (file as File).name === "string" && (file as File).name.length > 0
        ? (file as File).name
        : undefined;
    const rawName = options?.filename ?? fileNameFromObj ?? defaultFilenameForMime(rawMime);

    if (file.size === 0) {
      throw new SaasAgentError(`Selected attachment is empty: ${rawName}`);
    }

    const prepared =
      rawMime.startsWith("image/") &&
      rawMime !== "image/gif" &&
      (file.size > maxUploadBytes || maxImageDimensionPx > 0)
        ? await compressImageIfPossible(
            rawName,
            rawMime,
            file,
            maxUploadBytes,
            maxImageDimensionPx,
            jpegQuality,
          )
        : { filename: rawName, mimeType: rawMime, data: file };

    if (prepared.data.size > maxUploadBytes) {
      throw new SaasAgentError(
        `Attachment '${prepared.filename}' (${prepared.data.size} bytes) exceeds maxUploadBytes (${maxUploadBytes})`,
      );
    }
    return prepared;
  }
}
