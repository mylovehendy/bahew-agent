import { useState } from "react";
import {
  CheckCircleOutlined,
  DownloadOutlined,
  EyeOutlined,
  ReloadOutlined,
  StopOutlined,
} from "@ant-design/icons";
import { List, useTable } from "@refinedev/antd";
import {
  Badge,
  Button,
  Drawer,
  Dropdown,
  Form,
  Input,
  Modal,
  Segmented,
  Select,
  Space,
  Switch,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { StatusTag } from "../../components/StatusTag";
import { exportRowsAsCsv, exportRowsAsJson } from "../../lib/exportData";
import { formatDateTime, formatNumber, shortId } from "../../lib/format";
import { useAuthSession } from "../../lib/useAuthSession";
import { requestAsEndUser } from "../../lib/userImpersonation";
import type { RunRecord } from "../../types/api";

interface RunStepSummary {
  run_id: string;
  status: string;
  total_events: number;
  event_counts: Record<string, number>;
  steps: Array<Record<string, unknown>>;
  usage: { prompt_tokens: number; completion_tokens: number; total_tokens: number };
}

interface RunEventRow {
  seq: number;
  event_type: string;
  payload: Record<string, unknown>;
  is_checkpoint: boolean;
  created_at: string;
}

function formatDuration(startedAt?: string | null, finishedAt?: string | null): string {
  if (!startedAt || !finishedAt) return "-";
  const ms = new Date(finishedAt).getTime() - new Date(startedAt).getTime();
  if (!Number.isFinite(ms) || ms < 0) return "-";
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

export function RunsPage() {
  const session = useAuthSession();
  const [scope, setScope] = useState<"platform" | "app">(
    session.mode === "platform" ? "platform" : "app",
  );
  const [pollInterval, setPollInterval] = useState<number>(0);
  const [inspectRun, setInspectRun] = useState<RunRecord | null>(null);
  const [stepsData, setStepsData] = useState<RunStepSummary | null>(null);
  const [eventsData, setEventsData] = useState<RunEventRow[]>([]);
  const [loadingInspect, setLoadingInspect] = useState(false);
  const [resumeTarget, setResumeTarget] = useState<RunRecord | null>(null);
  const [resumeForm] = Form.useForm();

  const { tableProps, setFilters, tableQuery } = useTable<RunRecord>({
    resource: "runs",
    meta: { scope },
    pagination: { pageSize: 15 },
    queryOptions: {
      refetchInterval: pollInterval > 0 ? pollInterval : false,
    },
  });

  const callRunUserEndpoint = async <T,>(
    run: RunRecord,
    path: string,
    method: "GET" | "POST" = "GET",
    json?: unknown,
  ): Promise<T> => {
    return requestAsEndUser<T>({
      appId: run.app_id,
      userId: run.user_id,
      path,
      method,
      json,
    });
  };

  const currentRows = (tableQuery.data?.data || []) as RunRecord[];

  const handleExportRuns = (fmt: "csv" | "json") => {
    const fileBase = `runs-${scope}-${new Date().toISOString().slice(0, 10)}`;
    if (fmt === "json") {
      exportRowsAsJson(currentRows, fileBase);
      return;
    }
    exportRowsAsCsv(
      currentRows,
      [
        { header: "Run ID", value: (r) => r.id },
        { header: "App ID", value: (r) => r.app_id },
        { header: "Agent ID", value: (r) => r.agent_id },
        { header: "User ID", value: (r) => r.user_id },
        { header: "状态", value: (r) => r.status },
        { header: "Prompt Tokens", value: (r) => r.prompt_tokens ?? 0 },
        { header: "Completion Tokens", value: (r) => r.completion_tokens ?? 0 },
        { header: "耗时", value: (r) => formatDuration(r.started_at, r.finished_at) },
        { header: "错误码", value: (r) => r.error_code || "" },
        { header: "创建时间", value: (r) => r.created_at },
      ],
      fileBase,
    );
  };

  const openInspector = async (run: RunRecord) => {
    setInspectRun(run);
    setLoadingInspect(true);
    try {
      const [steps, history] = await Promise.all([
        callRunUserEndpoint<RunStepSummary>(run, `/v1/runs/${run.id}/steps`),
        callRunUserEndpoint<RunEventRow[]>(run, `/v1/runs/${run.id}/events/history`),
      ]);
      setStepsData(steps);
      setEventsData(history);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "读取 Run 详情失败");
    } finally {
      setLoadingInspect(false);
    }
  };

  const handleCancel = async (run: RunRecord) => {
    try {
      await callRunUserEndpoint(run, `/v1/runs/${run.id}/cancel`, "POST");
      message.success("已发送取消信号");
      void tableQuery.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "取消失败");
    }
  };

  const handleResume = async (values: { confirmed: boolean; payload_json?: string }) => {
    if (!resumeTarget) return;
    let payload: Record<string, unknown> = {};
    try {
      payload = values.payload_json?.trim()
        ? (JSON.parse(values.payload_json) as Record<string, unknown>)
        : {};
    } catch {
      message.error("payload JSON 格式无效");
      return;
    }
    try {
      await callRunUserEndpoint(resumeTarget, `/v1/runs/${resumeTarget.id}/resume`, "POST", {
        confirmed: values.confirmed,
        payload,
      });
      message.success("已恢复执行 (HITL Resume)");
      setResumeTarget(null);
      resumeForm.resetFields();
      void tableQuery.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "恢复失败");
    }
  };

  return (
    <>
      <List
        title="Run 执行监控与 AG-UI 事件追踪"
        headerButtons={
          <Space>
            {session.mode === "platform" && (
              <Segmented
                value={scope}
                onChange={(v) => setScope(v as "platform" | "app")}
                options={[
                  { label: "跨应用全量 Runs", value: "platform" },
                  { label: "当前应用服务 Runs", value: "app" },
                ]}
              />
            )}
            <Select
              allowClear
              placeholder="按状态筛选"
              style={{ width: 150 }}
              onChange={(val) =>
                setFilters(val ? [{ field: "status", operator: "eq", value: val }] : [])
              }
              options={[
                { label: "queued", value: "queued" },
                { label: "running", value: "running" },
                { label: "paused (HITL)", value: "paused" },
                { label: "completed", value: "completed" },
                { label: "failed", value: "failed" },
                { label: "cancelled", value: "cancelled" },
              ]}
            />
            <Select
              value={pollInterval}
              style={{ width: 130 }}
              onChange={(val) => setPollInterval(Number(val))}
              options={[
                { label: "自动刷新: 关", value: 0 },
                { label: "每 5 秒", value: 5000 },
                { label: "每 10 秒", value: 10000 },
                { label: "每 30 秒", value: 30000 },
              ]}
            />
            {pollInterval > 0 && (
              <Badge status="processing" text="实时" />
            )}
            <Dropdown
              menu={{
                items: [
                  { key: "csv", label: "导出 CSV", onClick: () => handleExportRuns("csv") },
                  { key: "json", label: "导出 JSON", onClick: () => handleExportRuns("json") },
                ],
              }}
            >
              <Button icon={<DownloadOutlined />} disabled={currentRows.length === 0}>
                导出
              </Button>
            </Dropdown>
            <Button icon={<ReloadOutlined />} onClick={() => void tableQuery.refetch()}>
              刷新
            </Button>
          </Space>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<RunRecord>
            title="Run ID"
            dataIndex="id"
            render={(v: string) => (
              <Typography.Text code copyable={{ text: v }}>
                {shortId(v)}
              </Typography.Text>
            )}
          />
          <Table.Column<RunRecord>
            title="App / Agent"
            render={(_, r) => (
              <div style={{ fontSize: 12 }}>
                <div>App: <code>{shortId(r.app_id)}</code></div>
                <div>Agent: <code>{shortId(r.agent_id)}</code></div>
              </div>
            )}
          />
          <Table.Column<RunRecord>
            title="状态"
            dataIndex="status"
            render={(v: string) => <StatusTag value={v} />}
          />
          <Table.Column<RunRecord>
            title="Tokens (P / C)"
            render={(_, r) =>
              `${formatNumber(r.prompt_tokens)} / ${formatNumber(r.completion_tokens)}`
            }
          />
          <Table.Column<RunRecord>
            title="执行耗时"
            render={(_, r) => formatDuration(r.started_at, r.finished_at)}
          />
          <Table.Column<RunRecord>
            title="错误码"
            dataIndex="error_code"
            render={(v: string | null) => (v ? <Tag color="red">{v}</Tag> : "-")}
          />
          <Table.Column<RunRecord>
            title="创建时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<RunRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<EyeOutlined />}
                  onClick={() => void openInspector(record)}
                >
                  事件追踪
                </Button>
                {(record.status === "queued" || record.status === "running") && (
                  <Button
                    size="small"
                    danger
                    icon={<StopOutlined />}
                    onClick={() => void handleCancel(record)}
                  >
                    取消
                  </Button>
                )}
                {record.status === "paused" && (
                  <Button
                    size="small"
                    type="primary"
                    icon={<CheckCircleOutlined />}
                    onClick={() => setResumeTarget(record)}
                  >
                    恢复 (HITL)
                  </Button>
                )}
              </Space>
            )}
          />
        </Table>
      </List>

      <Drawer
        title={`Run 执行追踪 — ${shortId(inspectRun?.id)}`}
        width={780}
        open={Boolean(inspectRun)}
        onClose={() => setInspectRun(null)}
        loading={loadingInspect}
      >
        <Tabs
          items={[
            {
              key: "steps",
              label: `执行步骤 (${stepsData?.steps?.length ?? 0})`,
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  {stepsData && (
                    <Space wrap>
                      <StatusTag value={stepsData.status} />
                      <Tag>总事件: {stepsData.total_events}</Tag>
                      <Tag color="blue">总 Tokens: {formatNumber(stepsData.usage?.total_tokens)}</Tag>
                    </Space>
                  )}
                  <Table
                    size="small"
                    rowKey={(_, idx) => String(idx)}
                    dataSource={stepsData?.steps || []}
                    pagination={false}
                    columns={[
                      { title: "类型", dataIndex: "kind", render: (v: string) => <Tag>{v}</Tag> },
                      {
                        title: "名称",
                        render: (_: unknown, s: Record<string, unknown>) =>
                          String(s.name || s.tool_name || s.code || "-"),
                      },
                      {
                        title: "状态",
                        dataIndex: "status",
                        render: (v: string) => (v ? <StatusTag value={v} /> : "-"),
                      },
                      {
                        title: "Seq 范围",
                        render: (_: unknown, s: Record<string, unknown>) =>
                          s.start_seq != null ? `${s.start_seq} → ${s.end_seq ?? "..."}` : String(s.seq ?? "-"),
                      },
                    ]}
                  />
                </Space>
              ),
            },
            {
              key: "events",
              label: `AG-UI 事件流 (${eventsData.length})`,
              children: (
                <Table
                  size="small"
                  rowKey="seq"
                  dataSource={eventsData}
                  pagination={{ pageSize: 20 }}
                  columns={[
                    { title: "Seq", dataIndex: "seq", width: 70 },
                    {
                      title: "Event Type",
                      dataIndex: "event_type",
                      render: (v: string) => <Tag color="geekblue">{v}</Tag>,
                    },
                    {
                      title: "Payload",
                      dataIndex: "payload",
                      render: (p: Record<string, unknown>) => (
                        <pre style={{ margin: 0, maxHeight: 110, overflow: "auto", fontSize: 11 }}>
                          {JSON.stringify(p, null, 2)}
                        </pre>
                      ),
                    },
                  ]}
                />
              ),
            },
          ]}
        />
      </Drawer>

      <Modal
        title="人机协同恢复 (HITL Resume)"
        open={Boolean(resumeTarget)}
        onOk={() => resumeForm.submit()}
        onCancel={() => setResumeTarget(null)}
      >
        <Form
          form={resumeForm}
          layout="vertical"
          initialValues={{ confirmed: true, payload_json: "{}" }}
          onFinish={(v) => void handleResume(v)}
        >
          <Form.Item name="confirmed" label="批准继续执行" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="payload_json" label="附加恢复参数 (JSON)">
            <Input.TextArea rows={4} style={{ fontFamily: "monospace" }} />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
