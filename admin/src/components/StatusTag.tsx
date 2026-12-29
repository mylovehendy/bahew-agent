import { Tag } from "antd";

const COLOR_MAP: Record<string, string> = {
  active: "green",
  published: "green",
  completed: "green",
  delivered: "green",
  ready: "green",
  indexed: "green",
  ok: "green",
  running: "processing",
  queued: "blue",
  processing: "blue",
  pending: "blue",
  draft: "gold",
  paused: "warning",
  cancelling: "warning",
  retrying: "warning",
  suspended: "orange",
  disabled: "red",
  failed: "red",
  cancelled: "default",
  closed: "default",
  expired: "default",
  rotated: "default",
  archived: "default",
  degraded: "orange",
  deleted: "red",
};

export function StatusTag({ value }: { value?: string | null }) {
  const text = value || "unknown";
  const color = COLOR_MAP[text.toLowerCase()] || "default";
  return <Tag color={color}>{text}</Tag>;
}
