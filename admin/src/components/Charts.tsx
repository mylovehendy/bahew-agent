import { useId, useState } from "react";
import { Empty, theme } from "antd";

export interface TrendPoint {
  label: string;
  value: number;
  detail?: string;
}

export interface DonutSegment {
  label: string;
  value: number;
  color?: string;
}

export interface BarDatum {
  label: string;
  value: number;
  subLabel?: string;
  color?: string;
}

const DEFAULT_PALETTE = [
  "#1677ff",
  "#52c41a",
  "#faad14",
  "#ff4d4f",
  "#722ed1",
  "#13c2c2",
  "#eb2f96",
  "#2f54eb",
];

function compactNumber(val: number): string {
  const abs = Math.abs(val);
  if (abs >= 1_000_000) return `${(val / 1_000_000).toFixed(1)}M`;
  if (abs >= 1_000) return `${(val / 1_000).toFixed(1)}K`;
  if (Number.isInteger(val)) return String(val);
  return val.toFixed(abs < 1 ? 3 : 1);
}

export function TrendAreaChart({
  data,
  height = 240,
  color,
  valueFormatter = compactNumber,
  emptyText = "暂无趋势数据",
}: {
  data: TrendPoint[];
  height?: number;
  color?: string;
  valueFormatter?: (v: number) => string;
  emptyText?: string;
}) {
  const { token } = theme.useToken();
  const gradientId = useId().replace(/:/g, "");
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  if (!data || data.length === 0) {
    return (
      <div
        style={{
          height,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText} />
      </div>
    );
  }

  const strokeColor = color || token.colorPrimary;
  const vbWidth = 640;
  const vbHeight = Math.max(160, height);
  const padLeft = 56;
  const padRight = 18;
  const padTop = 18;
  const padBottom = 34;
  const plotW = vbWidth - padLeft - padRight;
  const plotH = vbHeight - padTop - padBottom;

  const maxVal = Math.max(...data.map((d) => Number(d.value) || 0), 1);
  const yTicks = [0, 0.25, 0.5, 0.75, 1];

  const getX = (idx: number): number => {
    if (data.length === 1) return padLeft + plotW / 2;
    return padLeft + (idx / (data.length - 1)) * plotW;
  };
  const getY = (val: number): number => {
    const ratio = Math.max(0, Math.min(1, (Number(val) || 0) / maxVal));
    return padTop + (1 - ratio) * plotH;
  };

  const points = data.map((d, idx) => ({
    x: getX(idx),
    y: getY(d.value),
    d,
  }));

  const linePath = points
    .map((p, idx) => `${idx === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
    .join(" ");

  const areaPath =
    points.length === 1
      ? `M ${(points[0].x - 16).toFixed(1)} ${(padTop + plotH).toFixed(1)} L ${(points[0].x - 16).toFixed(1)} ${points[0].y.toFixed(1)} L ${(points[0].x + 16).toFixed(1)} ${points[0].y.toFixed(1)} L ${(points[0].x + 16).toFixed(1)} ${(padTop + plotH).toFixed(1)} Z`
      : `${linePath} L ${points[points.length - 1].x.toFixed(1)} ${(padTop + plotH).toFixed(1)} L ${points[0].x.toFixed(1)} ${(padTop + plotH).toFixed(1)} Z`;

  const maxXLabels = 6;
  const xLabelStep = Math.max(1, Math.ceil(data.length / maxXLabels));

  const hovered = hoverIdx !== null ? points[hoverIdx] : null;
  const tooltipLeftPct = hovered ? (hovered.x / vbWidth) * 100 : 0;

  return (
    <div style={{ position: "relative", width: "100%" }}>
      <svg
        viewBox={`0 0 ${vbWidth} ${vbHeight}`}
        style={{ width: "100%", height, display: "block", overflow: "visible" }}
        onMouseLeave={() => setHoverIdx(null)}
      >
        <defs>
          <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={strokeColor} stopOpacity="0.28" />
            <stop offset="100%" stopColor={strokeColor} stopOpacity="0.02" />
          </linearGradient>
        </defs>

        {yTicks.map((t) => {
          const y = padTop + (1 - t) * plotH;
          const label = valueFormatter(maxVal * t);
          return (
            <g key={t}>
              <line
                x1={padLeft}
                y1={y}
                x2={padLeft + plotW}
                y2={y}
                stroke={token.colorBorderSecondary}
                strokeDasharray={t === 0 ? undefined : "3 3"}
              />
              <text
                x={padLeft - 8}
                y={y + 4}
                textAnchor="end"
                fontSize={11}
                fill={token.colorTextTertiary}
              >
                {label}
              </text>
            </g>
          );
        })}

        <path d={areaPath} fill={`url(#${gradientId})`} />
        <path
          d={linePath}
          fill="none"
          stroke={strokeColor}
          strokeWidth={2.2}
          strokeLinejoin="round"
          strokeLinecap="round"
        />

        {hovered && (
          <line
            x1={hovered.x}
            y1={padTop}
            x2={hovered.x}
            y2={padTop + plotH}
            stroke={token.colorBorder}
            strokeDasharray="3 3"
          />
        )}

        {points.map((p, idx) => {
          const isHovered = hoverIdx === idx;
          const showXLabel =
            idx === 0 || idx === points.length - 1 || idx % xLabelStep === 0;
          const hitWidth =
            points.length === 1 ? plotW : Math.max(12, plotW / points.length);
          return (
            <g key={`${p.d.label}-${idx}`}>
              {(isHovered || points.length <= 14) && (
                <circle
                  cx={p.x}
                  cy={p.y}
                  r={isHovered ? 5 : 2.8}
                  fill={isHovered ? strokeColor : token.colorBgContainer}
                  stroke={strokeColor}
                  strokeWidth={2}
                />
              )}
              {showXLabel && (
                <text
                  x={p.x}
                  y={vbHeight - 10}
                  textAnchor={
                    idx === 0
                      ? "start"
                      : idx === points.length - 1
                        ? "end"
                        : "middle"
                  }
                  fontSize={11}
                  fill={token.colorTextTertiary}
                >
                  {p.d.label.length > 10 ? p.d.label.slice(5) : p.d.label}
                </text>
              )}
              <rect
                x={p.x - hitWidth / 2}
                y={padTop}
                width={hitWidth}
                height={plotH}
                fill="transparent"
                style={{ cursor: "crosshair" }}
                onMouseEnter={() => setHoverIdx(idx)}
              />
            </g>
          );
        })}
      </svg>

      {hovered && (
        <div
          style={{
            position: "absolute",
            top: 8,
            left: tooltipLeftPct > 68 ? undefined : `calc(${tooltipLeftPct}% + 10px)`,
            right: tooltipLeftPct > 68 ? `calc(${100 - tooltipLeftPct}% + 10px)` : undefined,
            background: token.colorBgElevated,
            border: `1px solid ${token.colorBorderSecondary}`,
            borderRadius: 6,
            padding: "6px 10px",
            boxShadow: token.boxShadowSecondary,
            pointerEvents: "none",
            fontSize: 12,
            zIndex: 10,
            whiteSpace: "nowrap",
          }}
        >
          <div style={{ color: token.colorTextSecondary, marginBottom: 2 }}>
            {hovered.d.label}
          </div>
          <div style={{ color: token.colorText, fontWeight: 600 }}>
            {valueFormatter(hovered.d.value)}
          </div>
          {hovered.d.detail && (
            <div style={{ color: token.colorTextTertiary, fontSize: 11 }}>
              {hovered.d.detail}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const STATUS_COLORS: Record<string, string> = {
  completed: "#52c41a",
  active: "#52c41a",
  running: "#1677ff",
  queued: "#36cfc9",
  paused: "#faad14",
  cancelling: "#fa8c16",
  failed: "#ff4d4f",
  cancelled: "#8c8c8c",
};

export function DonutChart({
  data,
  size = 160,
  strokeWidth = 22,
  centerLabel = "总计",
  emptyText = "暂无分布数据",
}: {
  data: DonutSegment[];
  size?: number;
  strokeWidth?: number;
  centerLabel?: string;
  emptyText?: string;
}) {
  const { token } = theme.useToken();
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  const valid = (data || []).filter((d) => Number(d.value) > 0);
  const total = valid.reduce((acc, d) => acc + Number(d.value), 0);

  if (total === 0) {
    return (
      <div
        style={{
          minHeight: size,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText} />
      </div>
    );
  }

  const radius = (size - strokeWidth) / 2;
  const circumference = 2 * Math.PI * radius;
  let cumulativeOffset = 0;

  const segments = valid.map((d, idx) => {
    const val = Number(d.value);
    const ratio = val / total;
    const segLen = ratio * circumference;
    const segOffset = -cumulativeOffset;
    cumulativeOffset += segLen;
    const color =
      d.color ||
      STATUS_COLORS[d.label.toLowerCase()] ||
      DEFAULT_PALETTE[idx % DEFAULT_PALETTE.length];
    return {
      ...d,
      val,
      pct: (ratio * 100).toFixed(1),
      segLen,
      segOffset,
      color,
    };
  });

  const activeSeg = hoverIdx !== null ? segments[hoverIdx] : null;

  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        gap: 20,
        flexWrap: "wrap",
      }}
    >
      <div style={{ position: "relative", width: size, height: size, flexShrink: 0 }}>
        <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`}>
          <circle
            cx={size / 2}
            cy={size / 2}
            r={radius}
            fill="none"
            stroke={token.colorFillTertiary}
            strokeWidth={strokeWidth}
          />
          <g transform={`rotate(-90 ${size / 2} ${size / 2})`}>
            {segments.map((seg, idx) => {
              const isActive = hoverIdx === idx;
              return (
                <circle
                  key={`${seg.label}-${idx}`}
                  cx={size / 2}
                  cy={size / 2}
                  r={radius}
                  fill="none"
                  stroke={seg.color}
                  strokeWidth={isActive ? strokeWidth + 4 : strokeWidth}
                  strokeDasharray={`${seg.segLen} ${circumference}`}
                  strokeDashoffset={seg.segOffset}
                  style={{
                    cursor: "pointer",
                    transition: "stroke-width 0.18s ease, opacity 0.18s ease",
                    opacity: hoverIdx === null || isActive ? 1 : 0.45,
                  }}
                  onMouseEnter={() => setHoverIdx(idx)}
                  onMouseLeave={() => setHoverIdx(null)}
                />
              );
            })}
          </g>
        </svg>
        <div
          style={{
            position: "absolute",
            inset: 0,
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            justifyContent: "center",
            pointerEvents: "none",
          }}
        >
          <div style={{ fontSize: 11, color: token.colorTextTertiary }}>
            {activeSeg ? activeSeg.label : centerLabel}
          </div>
          <div style={{ fontSize: 20, fontWeight: 600, color: token.colorText }}>
            {activeSeg ? activeSeg.val : total}
          </div>
          {activeSeg && (
            <div style={{ fontSize: 11, color: token.colorTextSecondary }}>
              {activeSeg.pct}%
            </div>
          )}
        </div>
      </div>

      <div style={{ flex: 1, minWidth: 140 }}>
        {segments.map((seg, idx) => {
          const isActive = hoverIdx === idx;
          return (
            <div
              key={`${seg.label}-legend-${idx}`}
              onMouseEnter={() => setHoverIdx(idx)}
              onMouseLeave={() => setHoverIdx(null)}
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                padding: "4px 6px",
                borderRadius: 4,
                cursor: "pointer",
                background: isActive ? token.colorFillTertiary : "transparent",
                fontSize: 12,
              }}
            >
              <span style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <span
                  style={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    background: seg.color,
                    display: "inline-block",
                  }}
                />
                <span style={{ color: token.colorText }}>{seg.label}</span>
              </span>
              <span style={{ color: token.colorTextSecondary }}>
                <strong style={{ color: token.colorText }}>{seg.val}</strong>{" "}
                ({seg.pct}%)
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

export function HorizontalBarChart({
  data,
  valueFormatter = compactNumber,
  maxItems = 10,
  emptyText = "暂无排行数据",
}: {
  data: BarDatum[];
  valueFormatter?: (v: number) => string;
  maxItems?: number;
  emptyText?: string;
}) {
  const { token } = theme.useToken();

  const sorted = [...(data || [])]
    .sort((a, b) => (Number(b.value) || 0) - (Number(a.value) || 0))
    .slice(0, maxItems);

  if (sorted.length === 0) {
    return (
      <div
        style={{
          minHeight: 140,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText} />
      </div>
    );
  }

  const maxVal = Math.max(...sorted.map((d) => Number(d.value) || 0), 1);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      {sorted.map((item, idx) => {
        const val = Number(item.value) || 0;
        const pct = Math.max(0, Math.min(100, (val / maxVal) * 100));
        const barColor = item.color || DEFAULT_PALETTE[idx % DEFAULT_PALETTE.length];
        return (
          <div key={`${item.label}-${idx}`} title={`${item.label}: ${valueFormatter(val)}`}>
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "baseline",
                marginBottom: 4,
                gap: 12,
                fontSize: 12,
              }}
            >
              <span
                style={{
                  color: token.colorText,
                  fontWeight: 500,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {item.label}
                {item.subLabel && (
                  <span
                    style={{
                      color: token.colorTextTertiary,
                      fontWeight: 400,
                      marginLeft: 6,
                    }}
                  >
                    {item.subLabel}
                  </span>
                )}
              </span>
              <span
                style={{
                  color: token.colorTextSecondary,
                  whiteSpace: "nowrap",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {valueFormatter(val)}
              </span>
            </div>
            <div
              style={{
                height: 8,
                width: "100%",
                borderRadius: 999,
                background: token.colorFillTertiary,
                overflow: "hidden",
              }}
            >
              <div
                style={{
                  height: "100%",
                  width: `${val > 0 ? Math.max(pct, 2) : 0}%`,
                  borderRadius: 999,
                  background: barColor,
                  transition: "width 0.25s ease",
                }}
              />
            </div>
          </div>
        );
      })}
    </div>
  );
}
