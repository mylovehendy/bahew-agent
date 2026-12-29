import type { AuthCoordinator, RuntimeAuthOptions } from "../auth.ts";
import {
  SaasAgentApiError,
  SaasAgentNetworkError,
  SaasAgentProtocolError,
} from "../error.ts";
import { AguiEventParser, type AguiSseFrame, type JsonObject } from "../protocol/agui.ts";

export type QueryParams = Record<string, string | number | boolean | null | undefined>;

export interface HttpRequestOptions {
  query?: QueryParams;
  headers?: Record<string, string>;
  body?: BodyInit;
  signal?: AbortSignal;
}

export interface StreamSseOptions {
  method?: string;
  query?: QueryParams;
  headers?: Record<string, string>;
  jsonBody?: unknown;
  signal?: AbortSignal;
}

export interface SaasAgentHttpClientOptions {
  baseUrl: string;
  authCoordinator: AuthCoordinator;
  authOptions?: RuntimeAuthOptions;
  platformAdminKey?: string;
  fetchImpl?: typeof fetch;
}

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

/**
 * HTTP + AG-UI SSE transport with automatic single-flight 401 refresh rotation,
 * structured error parsing, multipart uploads, and AbortSignal cancellation.
 */
export class SaasAgentHttpClient {
  readonly baseUrl: string;
  readonly authCoordinator: AuthCoordinator;
  readonly authOptions: RuntimeAuthOptions;
  private readonly platformAdminKey?: string;
  private readonly fetchFn: typeof fetch;

  constructor(options: SaasAgentHttpClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, "");
    this.authCoordinator = options.authCoordinator;
    this.authOptions = options.authOptions ?? {};
    this.platformAdminKey = options.platformAdminKey;
    this.fetchFn = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
  }

  buildUrl(path: string, query?: QueryParams): string {
    const normalizedPath = path.startsWith("/") ? path : `/${path}`;
    const url = new URL(`${this.baseUrl}${normalizedPath}`);
    if (query) {
      for (const [k, v] of Object.entries(query)) {
        if (v !== undefined && v !== null) {
          url.searchParams.set(k, String(v));
        }
      }
    }
    return url.toString();
  }

  private buildHeaders(
    accessToken: string | null,
    extra?: Record<string, string>,
  ): Record<string, string> {
    const headers: Record<string, string> = {};
    if (accessToken) {
      headers["Authorization"] = `Bearer ${accessToken}`;
    }
    if (this.authOptions.appId) {
      headers["X-App-Id"] = this.authOptions.appId;
    }
    if (this.authOptions.appSlug) {
      headers["X-App-Slug"] = this.authOptions.appSlug;
    }
    if (this.platformAdminKey) {
      headers["X-Platform-Admin-Key"] = this.platformAdminKey;
    }
    if (extra) {
      Object.assign(headers, extra);
    }
    return headers;
  }

  parseApiError(statusCode: number, rawBody: string): SaasAgentApiError {
    let code = "HTTP_ERROR";
    let message = rawBody.trim().length > 0 ? rawBody : `HTTP ${statusCode}`;
    try {
      const parsed = JSON.parse(rawBody) as {
        error?: { code?: unknown; message?: unknown };
        detail?: unknown;
      };
      if (parsed && typeof parsed === "object") {
        if (parsed.error && typeof parsed.error === "object") {
          if (typeof parsed.error.code === "string" && parsed.error.code.length > 0) {
            code = parsed.error.code;
          }
          if (typeof parsed.error.message === "string" && parsed.error.message.length > 0) {
            message = parsed.error.message;
          }
        } else if (typeof parsed.detail === "string" && parsed.detail.trim().length > 0) {
          message = parsed.detail;
        }
      }
    } catch {
      // Keep raw response text
    }
    return new SaasAgentApiError({ statusCode, code, message });
  }

  private async safeFetch(url: string, init: RequestInit): Promise<Response> {
    try {
      return await this.fetchFn(url, init);
    } catch (err) {
      if (isAbortError(err)) {
        throw err;
      }
      const msg = err instanceof Error ? err.message : String(err);
      throw new SaasAgentNetworkError(`Network failure: ${msg}`, { cause: err });
    }
  }

  private async executeWithAuthRetry(
    method: string,
    path: string,
    options?: HttpRequestOptions,
  ): Promise<Response> {
    const url = this.buildUrl(path, options?.query);
    const tokenBefore = await this.authCoordinator.currentAccessToken();

    const firstResp = await this.safeFetch(url, {
      method,
      headers: this.buildHeaders(tokenBefore, options?.headers),
      body: options?.body,
      signal: options?.signal,
    });

    if (firstResp.status !== 401) {
      if (!firstResp.ok) {
        const errBody = await firstResp.text();
        throw this.parseApiError(firstResp.status, errBody);
      }
      return firstResp;
    }

    const firstBody = await firstResp.text();
    let refreshedToken: string | null = null;
    try {
      refreshedToken = await this.authCoordinator.refreshAfterUnauthorized(tokenBefore);
    } catch {
      refreshedToken = null;
    }

    if (!refreshedToken) {
      throw this.parseApiError(401, firstBody);
    }

    const retryResp = await this.safeFetch(url, {
      method,
      headers: this.buildHeaders(refreshedToken, options?.headers),
      body: options?.body,
      signal: options?.signal,
    });
    if (!retryResp.ok) {
      const retryBody = await retryResp.text();
      throw this.parseApiError(retryResp.status, retryBody);
    }
    return retryResp;
  }

  async getJson<T>(path: string, options?: Omit<HttpRequestOptions, "body">): Promise<T> {
    const raw = await this.requestRaw("GET", path, options);
    return this.decodeJson<T>(raw);
  }

  async postJson<T>(
    path: string,
    body?: unknown,
    options?: Omit<HttpRequestOptions, "body">,
  ): Promise<T> {
    const headers: Record<string, string> = { ...(options?.headers ?? {}) };
    let serialized: BodyInit | undefined;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      serialized = JSON.stringify(body);
    }
    const raw = await this.requestRaw("POST", path, { ...options, headers, body: serialized });
    return this.decodeJson<T>(raw);
  }

  async patchJson<T>(
    path: string,
    body: unknown,
    options?: Omit<HttpRequestOptions, "body">,
  ): Promise<T> {
    const headers: Record<string, string> = {
      ...(options?.headers ?? {}),
      "Content-Type": "application/json",
    };
    const raw = await this.requestRaw("PATCH", path, {
      ...options,
      headers,
      body: JSON.stringify(body),
    });
    return this.decodeJson<T>(raw);
  }

  async putJson<T>(
    path: string,
    body: unknown,
    options?: Omit<HttpRequestOptions, "body">,
  ): Promise<T> {
    const headers: Record<string, string> = {
      ...(options?.headers ?? {}),
      "Content-Type": "application/json",
    };
    const raw = await this.requestRaw("PUT", path, {
      ...options,
      headers,
      body: JSON.stringify(body),
    });
    return this.decodeJson<T>(raw);
  }

  async delete(path: string, options?: Omit<HttpRequestOptions, "body">): Promise<void> {
    await this.requestRaw("DELETE", path, options);
  }

  async postMultipartFile<T>(
    path: string,
    input: {
      filename: string;
      contentType: string;
      data: Blob | Uint8Array;
      purpose?: string;
      metadataJson?: string;
      signal?: AbortSignal;
    },
  ): Promise<T> {
    const form = new FormData();
    const blob =
      input.data instanceof Blob
        ? input.data
        : new Blob([input.data as BlobPart], { type: input.contentType || "application/octet-stream" });
    form.append("file", blob, input.filename);
    form.append("purpose", input.purpose ?? "attachment");
    if (input.metadataJson && input.metadataJson.trim().length > 0) {
      form.append("metadata_json", input.metadataJson);
    }
    const raw = await this.requestRaw("POST", path, { body: form, signal: input.signal });
    return this.decodeJson<T>(raw);
  }

  async downloadBytes(path: string, options?: Omit<HttpRequestOptions, "body">): Promise<Uint8Array> {
    const resp = await this.executeWithAuthRetry("GET", path, options);
    const buf = await resp.arrayBuffer();
    return new Uint8Array(buf);
  }

  /**
   * Unauthenticated JSON POST (used internally by `/v1/auth/refresh`).
   */
  async postUnauthenticatedJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
    const url = this.buildUrl(path);
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (this.authOptions.appId) {
      headers["X-App-Id"] = this.authOptions.appId;
    }
    if (this.authOptions.appSlug) {
      headers["X-App-Slug"] = this.authOptions.appSlug;
    }
    const resp = await this.safeFetch(url, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      signal,
    });
    const rawText = await resp.text();
    if (!resp.ok) {
      throw this.parseApiError(resp.status, rawText);
    }
    return this.decodeJson<T>(rawText);
  }

  async requestRaw(method: string, path: string, options?: HttpRequestOptions): Promise<string> {
    const resp = await this.executeWithAuthRetry(method, path, options);
    if (resp.status === 204) {
      return "";
    }
    return resp.text();
  }

  decodeJson<T>(raw: string): T {
    if (raw.trim().length === 0) {
      return undefined as T;
    }
    try {
      return JSON.parse(raw) as T;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      throw new SaasAgentProtocolError(`Failed to decode JSON response: ${msg}`, { cause: err });
    }
  }

  async *streamSse<T = Record<string, unknown>>(
    path: string,
    options?: StreamSseOptions,
  ): AsyncGenerator<AguiSseFrame<T>> {
    const method = options?.method ?? "GET";
    const headers: Record<string, string> = {
      Accept: "text/event-stream",
      ...(options?.headers ?? {}),
    };
    let body: BodyInit | undefined;
    if (options?.jsonBody !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.jsonBody);
    }

    const resp = await this.executeWithAuthRetry(method, path, {
      query: options?.query,
      headers,
      body,
      signal: options?.signal,
    });

    if (!resp.body) {
      throw new SaasAgentProtocolError(`SSE response missing body for ${path}`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let currentId: number | null = null;
    let dataLines: string[] = [];

    const flushFrame = (): AguiSseFrame<T> | null => {
      if (dataLines.length === 0) {
        currentId = null;
        return null;
      }
      const payload = dataLines.join("\n");
      const seq = currentId;
      currentId = null;
      dataLines = [];

      let data: T;
      let event;
      try {
        const parsed = JSON.parse(payload) as JsonObject;
        data = parsed as unknown as T;
        event = AguiEventParser.parse(parsed);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        throw new SaasAgentProtocolError(`Invalid AG-UI SSE JSON frame: ${msg}`, { cause: err });
      }

      return {
        seq,
        id: seq,
        event,
        data,
        rawJson: payload,
      };
    };

    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        for (const raw of lines) {
          const line = raw.replace(/\r$/, "");
          if (line.length === 0) {
            const frame = flushFrame();
            if (frame) yield frame;
            continue;
          }
          if (line.startsWith(":")) continue;
          if (line.startsWith("id:")) {
            const num = Number.parseInt(line.slice(3).trim(), 10);
            if (Number.isFinite(num)) {
              currentId = num;
            }
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trimStart());
          }
        }
      }
      buffer += decoder.decode();
      if (buffer.trim().length > 0) {
        const line = buffer.replace(/\r$/, "");
        if (line.startsWith("id:")) {
          const num = Number.parseInt(line.slice(3).trim(), 10);
          if (Number.isFinite(num)) currentId = num;
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trimStart());
        }
      }
      const lastFrame = flushFrame();
      if (lastFrame) yield lastFrame;
    } catch (err) {
      if (isAbortError(err) || err instanceof SaasAgentProtocolError) {
        throw err;
      }
      const msg = err instanceof Error ? err.message : String(err);
      throw new SaasAgentNetworkError(`SSE stream interrupted: ${msg}`, { cause: err });
    } finally {
      try {
        reader.releaseLock();
      } catch {
        // Ignore already released reader
      }
    }
  }
}
