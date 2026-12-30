export const COMMON_LOCAL_DEV_ORIGINS = [
  "http://localhost:3000",
  "http://localhost:5173",
  "http://127.0.0.1:5173",
  "http://localhost:8080",
] as const;

export const CORS_ALLOWED_HEADERS = [
  "Authorization",
  "Idempotency-Key",
  "Last-Event-ID",
  "Content-Type",
  "X-API-Key",
] as const;

export const CORS_EXPOSED_HEADERS = [
  "X-Run-Id",
  "X-Conversation-Id",
  "X-Request-Id",
] as const;

export const MAX_APP_CORS_ORIGINS = 50;
export const MAX_GLOBAL_CORS_ORIGINS = 100;

const PLATFORM_RESERVED_SETTINGS_KEYS = [
  "storage_quota_bytes",
  "monthly_token_limit",
  "topup_requires_app_balance",
] as const;

export interface AppCorsConfig {
  origins: string[];
  allowLocalhost: boolean;
}

export function normalizeCorsOrigin(
  raw: string,
  options?: { allowWildcard?: boolean },
): { origin?: string; error?: string } {
  const allowWildcard = options?.allowWildcard === true;
  const cleaned = raw.trim();
  if (!cleaned) {
    return { error: "Origin 不能为空" };
  }
  if (/[\s\u0000-\u001F\u007F]/.test(cleaned)) {
    return { error: `Origin 不能包含空白或控制字符: ${cleaned}` };
  }
  if (cleaned === "*") {
    if (allowWildcard) {
      return { origin: "*" };
    }
    return { error: `应用级白名单不支持通配符 '*': ${cleaned}` };
  }
  if (cleaned.includes("*")) {
    return { error: `不支持通配符模式 '*': ${cleaned}` };
  }

  const withoutTrailingSlash = cleaned.replace(/\/+$/, "");
  let parsed: URL;
  try {
    parsed = new URL(withoutTrailingSlash);
  } catch {
    return { error: `无效的 Origin URL（需包含 http:// 或 https://）: ${cleaned}` };
  }

  const protocol = parsed.protocol.toLowerCase();
  if (protocol !== "http:" && protocol !== "https:") {
    return { error: `仅支持 http:// 或 https:// 协议: ${cleaned}` };
  }
  if (parsed.username || parsed.password) {
    return { error: `Origin 不能包含账密信息: ${cleaned}` };
  }
  if (
    (parsed.pathname && parsed.pathname !== "/") ||
    parsed.search ||
    parsed.hash ||
    withoutTrailingSlash.slice(protocol.length + 2).includes("/")
  ) {
    return { error: `Origin 不能包含路径、查询参数或锚点: ${cleaned}` };
  }

  const hostname = parsed.hostname.toLowerCase();
  if (!hostname) {
    return { error: `Origin 缺少主机名: ${cleaned}` };
  }

  const rawPort = parsed.port;
  let portSuffix = "";
  if (rawPort) {
    const portNum = Number(rawPort);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      return { error: `无效端口 (1-65535): ${cleaned}` };
    }
    if (!((protocol === "http:" && portNum === 80) || (protocol === "https:" && portNum === 443))) {
      portSuffix = `:${portNum}`;
    }
  }

  const hostStr = hostname.includes(":") && !hostname.startsWith("[") ? `[${hostname}]` : hostname;
  return { origin: `${protocol}//${hostStr}${portSuffix}` };
}

export function parseCorsOriginsInput(
  raw: string,
  options?: { allowWildcard?: boolean },
): { origins: string[]; errors: string[] } {
  const parts = raw
    .split(/[\s,;]+/)
    .map((item) => item.trim())
    .filter(Boolean);
  const origins: string[] = [];
  const errors: string[] = [];
  const seen = new Set<string>();

  for (const part of parts) {
    const result = normalizeCorsOrigin(part, options);
    if (result.error) {
      errors.push(result.error);
    } else if (result.origin && !seen.has(result.origin)) {
      seen.add(result.origin);
      origins.push(result.origin);
    }
  }

  return { origins, errors };
}

export function extractAppCorsConfig(
  settings: Record<string, unknown> | null | undefined,
): AppCorsConfig {
  const rawOrigins = settings?.cors_allow_origins;
  const origins: string[] = [];
  const seen = new Set<string>();
  if (Array.isArray(rawOrigins)) {
    for (const item of rawOrigins) {
      if (typeof item !== "string") continue;
      const result = normalizeCorsOrigin(item);
      if (result.origin && !seen.has(result.origin)) {
        seen.add(result.origin);
        origins.push(result.origin);
      }
    }
  }
  const allowLocalhost = settings?.cors_allow_localhost === true;
  return { origins, allowLocalhost };
}

export function mergeAppCorsSettings(
  existingSettings: Record<string, unknown> | null | undefined,
  cors: AppCorsConfig,
  options: { isSuperadmin: boolean },
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...(existingSettings || {}) };
  if (!options.isSuperadmin && existingSettings) {
    for (const key of PLATFORM_RESERVED_SETTINGS_KEYS) {
      if (key in existingSettings) {
        next[key] = existingSettings[key];
      } else {
        delete next[key];
      }
    }
  }
  const dedupedOrigins: string[] = [];
  const seen = new Set<string>();
  for (const origin of cors.origins) {
    const normalized = normalizeCorsOrigin(origin).origin ?? origin.trim();
    if (normalized && !seen.has(normalized)) {
      seen.add(normalized);
      dedupedOrigins.push(normalized);
    }
  }
  next.cors_allow_origins = dedupedOrigins;
  next.cors_allow_localhost = Boolean(cors.allowLocalhost);
  return next;
}

export function formatAppCorsSummary(
  settings: Record<string, unknown> | null | undefined,
): string {
  const { origins, allowLocalhost } = extractAppCorsConfig(settings);
  if (allowLocalhost && origins.length > 0) {
    return `本地 + ${origins.length} 个域名`;
  }
  if (allowLocalhost) {
    return "仅本地开发";
  }
  if (origins.length > 0) {
    return `${origins.length} 个域名`;
  }
  return "未配置";
}
