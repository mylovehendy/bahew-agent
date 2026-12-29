export function formatMicrosUsd(micros?: number | null): string {
  const val = Number(micros ?? 0) / 1_000_000;
  return `$${val.toFixed(val >= 1 || val === 0 ? 2 : 4)}`;
}

export function formatCentsUsd(cents?: number | null): string {
  const val = Number(cents ?? 0) / 100;
  return `$${val.toFixed(2)}`;
}

export function formatBytes(bytes?: number | null): string {
  const n = Number(bytes ?? 0);
  if (n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const idx = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  const scaled = n / Math.pow(1024, idx);
  return `${scaled >= 10 || idx === 0 ? scaled.toFixed(0) : scaled.toFixed(1)} ${units[idx]}`;
}

export function formatNumber(value?: number | null): string {
  return Number(value ?? 0).toLocaleString("zh-CN");
}

export function formatDateTime(iso?: string | null): string {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function shortId(id?: string | null): string {
  if (!id) return "-";
  return id.length > 12 ? `${id.slice(0, 8)}...${id.slice(-4)}` : id;
}
