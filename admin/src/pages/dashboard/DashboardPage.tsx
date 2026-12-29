import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  Row,
  Segmented,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
} from "antd";
import {
  ApiOutlined,
  AppstoreOutlined,
  DatabaseOutlined,
  DownloadOutlined,
  HeartOutlined,
  ReloadOutlined,
  RobotOutlined,
  TeamOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { useCustom } from "@refinedev/core";
import { useNavigate } from "react-router";
import { DonutChart, HorizontalBarChart, TrendAreaChart } from "../../components/Charts";
import { StatusTag } from "../../components/StatusTag";
import { getApiBaseUrl } from "../../lib/apiClient";
import { exportRowsAsCsv } from "../../lib/exportData";
import {
  formatBytes,
  formatDateTime,
  formatMicrosUsd,
  formatNumber,
  shortId,
} from "../../lib/format";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  AppAnalytics,
  DashboardOverview,
  RunRecord,
  SystemHealthStatus,
} from "../../types/api";

type TrendMetric = "total_tokens" | "runs" | "cost_usd_micros";

interface DailyUsagePoint {
  date: string;
  runs: number;
  total_tokens: number;
  cost_usd_micros: number;
}

export function DashboardPage() {
  const session = useAuthSession();
  const navigate = useNavigate();
  const [days, setDays] = useState<number>(30);
  const [trendMetric, setTrendMetric] = useState<TrendMetric>("total_tokens");
  const [trendView, setTrendView] = useState<"chart" | "table">("chart");
  const [appsView, setAppsView] = useState<"chart" | "table">("chart");
  const [health, setHealth] = useState<SystemHealthStatus | null>(null);
  const [checkingHealth, setCheckingHealth] = useState(false);

  const isPlatform = session.mode === "platform";

  const checkSystemHealth = useCallback(async () => {
    setCheckingHealth(true);
    const base = getApiBaseUrl();
    const started = performance.now();
    try {
      const [healthzResp, readyzResp] = await Promise.all([
        fetch(`${base}/healthz`),
        fetch(`${base}/readyz`),
      ]);
      const latencyMs = Math.round(performance.now() - started);
      let readyPayload: { status?: string; postgresql?: boolean; redis?: boolean } = {};
      try {
        readyPayload = (await readyzResp.json()) as {
          status?: string;
          postgresql?: boolean;
          redis?: boolean;
        };
      } catch {
        readyPayload = {};
      }
      setHealth({
        healthzOk: healthzResp.ok,
        readyStatus:
          readyzResp.ok && readyPayload.status === "ready" ? "ready" : "degraded",
        postgresql:
          typeof readyPayload.postgresql === "boolean"
            ? readyPayload.postgresql
            : null,
        redis:
          typeof readyPayload.redis === "boolean" ? readyPayload.redis : null,
        latencyMs,
        checkedAt: new Date().toISOString(),
      });
    } catch (err) {
      setHealth({
        healthzOk: false,
        readyStatus: "error",
        postgresql: false,
        redis: false,
        latencyMs: Math.round(performance.now() - started),
        checkedAt: new Date().toISOString(),
        error: err instanceof Error ? err.message : "健康检查失败",
      });
    } finally {
      setCheckingHealth(false);
    }
  }, []);

  useEffect(() => {
    void checkSystemHealth();
  }, [checkSystemHealth]);

  const overviewQuery = useCustom<DashboardOverview>({
    url: "/v1/platform/dashboard/overview",
    method: "get",
    config: { query: { days } },
    queryOptions: { enabled: isPlatform },
  });

  const analyticsQuery = useCustom<AppAnalytics>({
    url: `/v1/platform/dashboard/apps/${session.activeApp?.id}/analytics`,
    method: "get",
    config: { query: { days } },
    queryOptions: { enabled: isPlatform && Boolean(session.activeApp?.id) },
  });

  const recentRunsQuery = useCustom<RunRecord[]>({
    url: isPlatform ? "/v1/platform/dashboard/runs" : "/v1/runs",
    method: "get",
    config: { query: { limit: 10 } },
    meta: { plane: isPlatform ? "platform" : "app" },
  });

  const appUsageQuery = useCustom<{
    totals: {
      runs: number;
      prompt_tokens: number;
      completion_tokens: number;
      total_tokens: number;
      cost_usd_micros: number;
      tool_calls: number;
      storage_bytes: number;
    };
    breakdown: Array<{
      key: string;
      runs: number;
      total_tokens: number;
      cost_usd_micros: number;
    }>;
  }>({
    url: "/v1/usage/analytics",
    method: "get",
    config: { query: { days, group_by: "day" } },
    queryOptions: { enabled: !isPlatform && Boolean(session.activeApp?.id) },
  });

  const overview = getCustomData(overviewQuery);
  const isSuperadmin =
    session.platformUser?.role === "superadmin" || Boolean(overview?.is_superadmin);
  const appAnalytics = getCustomData(analyticsQuery);
  const recentRuns = getCustomList(recentRunsQuery);
  const appUsage = getCustomData(appUsageQuery);

  const dailyUsageRows = useMemo<DailyUsagePoint[]>(() => {
    if (isPlatform) {
      return appAnalytics?.daily_usage || [];
    }
    return (appUsage?.breakdown || []).map((row) => ({
      date: row.key,
      runs: row.runs,
      total_tokens: row.total_tokens,
      cost_usd_micros: row.cost_usd_micros,
    }));
  }, [isPlatform, appAnalytics, appUsage]);

  const trendPoints = useMemo(() => {
    return dailyUsageRows.map((row) => ({
      label: row.date,
      value: Number(row[trendMetric] ?? 0),
      detail: `Runs: ${row.runs} · Tokens: ${formatNumber(row.total_tokens)} · ${formatMicrosUsd(row.cost_usd_micros)}`,
    }));
  }, [dailyUsageRows, trendMetric]);

  const trendFormatter = useCallback(
    (v: number) => {
      if (trendMetric === "cost_usd_micros") return formatMicrosUsd(v);
      return formatNumber(Math.round(v));
    },
    [trendMetric],
  );

  const statusSegments = useMemo(() => {
    const entries = Object.entries(appAnalytics?.status_counts || {});
    return entries.map(([label, value]) => ({ label, value }));
  }, [appAnalytics]);

  const appActivityBars = useMemo(() => {
    return (overview?.apps || []).map((a) => ({
      label: a.name,
      subLabel: `(${a.slug})`,
      value: a.runs_in_window,
    }));
  }, [overview]);

  const refreshAll = () => {
    void checkSystemHealth();
    void overviewQuery.query.refetch();
    void analyticsQuery.query.refetch();
    void recentRunsQuery.query.refetch();
    void appUsageQuery.query.refetch();
  };

  const exportDailyCsv = () => {
    exportRowsAsCsv(
      dailyUsageRows,
      [
        { header: "日期", value: (r) => r.date },
        { header: "Runs", value: (r) => r.runs },
        { header: "Total Tokens", value: (r) => r.total_tokens },
        { header: "Cost USD Micros", value: (r) => r.cost_usd_micros },
        { header: "Cost USD", value: (r) => formatMicrosUsd(r.cost_usd_micros) },
      ],
      `daily-usage-${session.activeApp?.slug || "app"}-${days}d`,
    );
  };

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Row justify="space-between" align="middle" gutter={[12, 12]}>
        <Col>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {isSuperadmin ? "全局超级管理员总览" : "平台运行总览"}
          </Typography.Title>
          <Typography.Text type="secondary">
            {isPlatform
              ? isSuperadmin
                ? `全平台 ${overview?.platform_users_count ?? "-"} 位开发者 · 跨全部应用的实时用量、Run 执行状态与延迟分析`
                : "跨应用实时用量、Run 执行状态与延迟分析"
              : `当前应用: ${session.activeApp?.name || "-"}`}
          </Typography.Text>
        </Col>
        <Col>
          <Space wrap>
            <Segmented
              value={days}
              onChange={(v) => setDays(Number(v))}
              options={[
                { label: "7 天", value: 7 },
                { label: "30 天", value: 30 },
                { label: "90 天", value: 90 },
              ]}
            />
            <Button icon={<ReloadOutlined />} onClick={refreshAll}>
              刷新
            </Button>
          </Space>
        </Col>
      </Row>

      <Card size="small">
        <Row justify="space-between" align="middle" gutter={[12, 8]}>
          <Col>
            <Space size={16} wrap>
              <Space size={6}>
                <HeartOutlined style={{ color: health?.readyStatus === "ready" ? "#52c41a" : "#faad14" }} />
                <Typography.Text strong>系统健康状态</Typography.Text>
              </Space>
              <Badge
                status={health ? (health.healthzOk ? "success" : "error") : "processing"}
                text={`API (/healthz): ${health ? (health.healthzOk ? "正常" : "异常") : "检测中"}`}
              />
              <Badge
                status={
                  health?.postgresql === true
                    ? "success"
                    : health?.postgresql === false
                      ? "error"
                      : "default"
                }
                text={`PostgreSQL: ${
                  health?.postgresql === true
                    ? "就绪"
                    : health?.postgresql === false
                      ? "异常"
                      : "未知"
                }`}
              />
              <Badge
                status={
                  health?.redis === true
                    ? "success"
                    : health?.redis === false
                      ? "error"
                      : "default"
                }
                text={`Redis: ${
                  health?.redis === true
                    ? "就绪"
                    : health?.redis === false
                      ? "异常"
                      : "未知"
                }`}
              />
              {health && (
                <Tag color={health.readyStatus === "ready" ? "green" : "orange"}>
                  {health.readyStatus} · {health.latencyMs} ms
                </Tag>
              )}
            </Space>
          </Col>
          <Col>
            <Space size={8}>
              {health && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  检查于 {formatDateTime(health.checkedAt)}
                </Typography.Text>
              )}
              <Button
                size="small"
                loading={checkingHealth}
                onClick={() => void checkSystemHealth()}
              >
                重新探测
              </Button>
            </Space>
          </Col>
        </Row>
      </Card>

      {isPlatform && overview && overview.apps_count === 0 && (
        <Alert
          type="info"
          showIcon
          message="欢迎来到 SaaS Agent 管理后台"
          description="您还没有创建任何应用（App）。请先创建一个应用以获取 API Key、配置 Agent 与管理用户。"
          action={
            <Button type="primary" onClick={() => navigate("/apps")}>
              立即创建应用
            </Button>
          }
        />
      )}

      {isPlatform ? (
        <Row gutter={[16, 16]}>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title={isSuperadmin ? "全平台应用 (Apps)" : "名下应用 (Apps)"}
                value={overview?.apps_count ?? 0}
                prefix={<AppstoreOutlined />}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="活跃 Agents"
                value={overview?.agents_count ?? 0}
                prefix={<RobotOutlined />}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="终端用户总数"
                value={overview?.users_count ?? 0}
                prefix={<TeamOutlined />}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title={`近 ${days} 天 Token / 费用`}
                value={formatNumber(overview?.usage?.total_tokens)}
                suffix={`(${formatMicrosUsd(overview?.usage?.cost_usd_micros)})`}
                prefix={<ThunderboltOutlined />}
              />
            </Card>
          </Col>

          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title={`近 ${days} 天总 Runs`}
                value={overview?.runs?.total ?? 0}
                prefix={<ApiOutlined />}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="运行中 / 排队 Runs"
                value={overview?.runs?.active ?? 0}
                valueStyle={{ color: "#1677ff" }}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="失败率 / 失败数"
                value={`${((overview?.runs?.error_rate ?? 0) * 100).toFixed(2)}%`}
                suffix={`(${overview?.runs?.failed ?? 0})`}
                valueStyle={{
                  color: (overview?.runs?.failed ?? 0) > 0 ? "#cf1322" : "#3f8600",
                }}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="文件存储占用"
                value={formatBytes(overview?.storage_bytes)}
                prefix={<DatabaseOutlined />}
              />
            </Card>
          </Col>
        </Row>
      ) : (
        <Row gutter={[16, 16]}>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic title={`近 ${days} 天 Runs`} value={appUsage?.totals?.runs ?? 0} />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="总 Token 消耗"
                value={formatNumber(appUsage?.totals?.total_tokens)}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="累计费用"
                value={formatMicrosUsd(appUsage?.totals?.cost_usd_micros)}
              />
            </Card>
          </Col>
          <Col xs={24} sm={12} md={6}>
            <Card>
              <Statistic
                title="工具调用 / 存储"
                value={appUsage?.totals?.tool_calls ?? 0}
                suffix={`/ ${formatBytes(appUsage?.totals?.storage_bytes)}`}
              />
            </Card>
          </Col>
        </Row>
      )}

      {((isPlatform && session.activeApp && appAnalytics) || !isPlatform) && (
        <Row gutter={[16, 16]}>
          {isPlatform && session.activeApp && appAnalytics && (
            <Col xs={24} lg={10}>
              <Card
                title={`当前应用分析: ${session.activeApp.name} (${appAnalytics.slug})`}
              >
                <Space direction="vertical" style={{ width: "100%" }} size={16}>
                  <Row gutter={16}>
                    <Col span={12}>
                      <Statistic
                        title="平均执行延迟"
                        value={`${appAnalytics.avg_latency_ms} ms`}
                      />
                    </Col>
                    <Col span={12}>
                      <Statistic
                        title="应用错误率"
                        value={`${(appAnalytics.error_rate * 100).toFixed(2)}%`}
                      />
                    </Col>
                  </Row>
                  <div>
                    <Typography.Text type="secondary" style={{ display: "block", marginBottom: 10 }}>
                      Run 状态分布
                    </Typography.Text>
                    <DonutChart
                      data={statusSegments}
                      centerLabel="总 Runs"
                      emptyText="窗口期内暂无 Run 记录"
                    />
                  </div>
                </Space>
              </Card>
            </Col>
          )}
          <Col xs={24} lg={isPlatform && session.activeApp && appAnalytics ? 14 : 24}>
            <Card
              title="每日用量趋势"
              extra={
                <Space wrap size={8}>
                  <Segmented
                    size="small"
                    value={trendMetric}
                    onChange={(v) => setTrendMetric(v as TrendMetric)}
                    options={[
                      { label: "Tokens", value: "total_tokens" },
                      { label: "Runs", value: "runs" },
                      { label: "费用", value: "cost_usd_micros" },
                    ]}
                  />
                  <Segmented
                    size="small"
                    value={trendView}
                    onChange={(v) => setTrendView(v as "chart" | "table")}
                    options={[
                      { label: "趋势图", value: "chart" },
                      { label: "数据表", value: "table" },
                    ]}
                  />
                  <Button
                    size="small"
                    icon={<DownloadOutlined />}
                    disabled={dailyUsageRows.length === 0}
                    onClick={exportDailyCsv}
                  >
                    CSV
                  </Button>
                </Space>
              }
            >
              {trendView === "chart" ? (
                <TrendAreaChart
                  data={trendPoints}
                  height={230}
                  valueFormatter={trendFormatter}
                  emptyText="窗口期内暂无用量趋势数据"
                />
              ) : (
                <Table
                  size="small"
                  rowKey="date"
                  pagination={{ pageSize: 6 }}
                  dataSource={dailyUsageRows}
                  columns={[
                    { title: "日期", dataIndex: "date" },
                    { title: "Runs", dataIndex: "runs" },
                    {
                      title: "Tokens",
                      dataIndex: "total_tokens",
                      render: (v: number) => formatNumber(v),
                    },
                    {
                      title: "费用",
                      dataIndex: "cost_usd_micros",
                      render: (v: number) => formatMicrosUsd(v),
                    },
                  ]}
                />
              )}
            </Card>
          </Col>
        </Row>
      )}

      <Row gutter={[16, 16]}>
        {isPlatform && (
          <Col xs={24} lg={10}>
            <Card
              title={isSuperadmin ? "全平台应用窗口期活跃度" : "名下应用窗口期活跃度"}
              extra={
                <Space size={8}>
                  <Segmented
                    size="small"
                    value={appsView}
                    onChange={(v) => setAppsView(v as "chart" | "table")}
                    options={[
                      { label: "排行图", value: "chart" },
                      { label: "表格", value: "table" },
                    ]}
                  />
                  <Button size="small" type="link" onClick={() => navigate("/apps")}>
                    管理全部
                  </Button>
                </Space>
              }
            >
              {appsView === "chart" ? (
                <HorizontalBarChart
                  data={appActivityBars}
                  valueFormatter={(v) => `${formatNumber(v)} Runs`}
                  emptyText="暂无应用活跃数据"
                />
              ) : (
                <Table
                  size="small"
                  rowKey="id"
                  pagination={{ pageSize: 6 }}
                  dataSource={overview?.apps || []}
                  columns={[
                    {
                      title: "应用",
                      dataIndex: "name",
                      render: (name: string, r) => (
                        <a onClick={() => navigate(`/apps/show/${r.id}`)}>
                          {name}{" "}
                          <Typography.Text type="secondary">({r.slug})</Typography.Text>
                        </a>
                      ),
                    },
                    {
                      title: "状态",
                      dataIndex: "status",
                      render: (v: string) => <StatusTag value={v} />,
                    },
                    { title: "Runs", dataIndex: "runs_in_window" },
                  ]}
                />
              )}
            </Card>
          </Col>
        )}

        <Col xs={24} lg={isPlatform ? 14 : 24}>
          <Card
            title="最近 Runs 执行流水"
            extra={
              <Button size="small" type="link" onClick={() => navigate("/runs")}>
                查看监控
              </Button>
            }
          >
            <Table
              size="small"
              rowKey="id"
              pagination={{ pageSize: 6 }}
              loading={recentRunsQuery.query.isLoading}
              dataSource={recentRuns}
              columns={[
                {
                  title: "Run ID",
                  dataIndex: "id",
                  render: (v: string) => <code>{shortId(v)}</code>,
                },
                {
                  title: "状态",
                  dataIndex: "status",
                  render: (v: string) => <StatusTag value={v} />,
                },
                {
                  title: "Tokens",
                  render: (_: unknown, r: RunRecord) =>
                    formatNumber((r.prompt_tokens ?? 0) + (r.completion_tokens ?? 0)),
                },
                {
                  title: "错误码",
                  dataIndex: "error_code",
                  render: (v: string | null) => v || "-",
                },
                {
                  title: "创建时间",
                  dataIndex: "created_at",
                  render: (v: string) => formatDateTime(v),
                },
              ]}
            />
          </Card>
        </Col>
      </Row>
    </Space>
  );
}
