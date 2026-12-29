import { useState } from "react";
import { ClockCircleOutlined, FileSearchOutlined, ReloadOutlined } from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCustom, useInvalidate } from "@refinedev/core";
import { Alert, Badge, Button, Drawer, Space, Switch, Table, Tag, message } from "antd";
import { useNavigate } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime, shortId } from "../../lib/format";
import { getCustomList } from "../../lib/refineHelpers";
import type { AuditLogRecord, CredentialRecord, SandboxRecord } from "../../types/api";

export function SandboxList() {
  const navigate = useNavigate();
  const invalidate = useInvalidate();
  const [auditSandbox, setAuditSandbox] = useState<SandboxRecord | null>(null);
  const [logs, setLogs] = useState<AuditLogRecord[]>([]);
  const [loadingLogs, setLoadingLogs] = useState(false);

  const [autoRefresh, setAutoRefresh] = useState(false);

  const credsQuery = useCustom<CredentialRecord[]>({
    url: "/v1/credentials",
    method: "get",
  });
  const creds = getCustomList(credsQuery);
  const hasE2bByok = creds.some(
    (c) => (c.provider === "e2b" || c.provider === "e2b_sandbox") && c.is_active,
  );

  const { tableProps, tableQuery } = useTable<SandboxRecord>({
    resource: "sandboxes",
    pagination: { pageSize: 10 },
    queryOptions: {
      refetchInterval: autoRefresh ? 10000 : false,
    },
  });

  const handleRenew = async (id: string) => {
    try {
      await apiRequest(`/v1/sandboxes/${id}/renew`, {
        method: "POST",
        plane: "app",
        json: { ttl_seconds: 600 },
      });
      message.success("沙箱 TTL 已续期 600 秒");
      await invalidate({ resource: "sandboxes", invalidates: ["list"] });
    } catch (err) {
      message.error(err instanceof Error ? err.message : "续期失败");
    }
  };

  const openLogs = async (sb: SandboxRecord) => {
    setAuditSandbox(sb);
    setLoadingLogs(true);
    try {
      const list = await apiRequest<AuditLogRecord[]>(
        `/v1/sandboxes/${sb.id}/audit-logs?limit=100`,
        { plane: "app" },
      );
      setLogs(list);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载审计日志失败");
    } finally {
      setLoadingLogs(false);
    }
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        <Alert
          type={hasE2bByok ? "success" : "info"}
          showIcon
          message={
            hasE2bByok
              ? "已启用当前应用的 E2B Sandbox BYOK 自有密钥"
              : "支持配置自有 E2B Sandbox API Key（免扣平台沙箱时长费）"
          }
          description={
            hasE2bByok
              ? "当前应用创建或续期的 E2B 代码沙箱将优先使用您在「BYOK 凭据」中配置的 e2b 密钥，不扣减平台信用钱包。"
              : "未配置 BYOK 时将使用平台内置 E2B 沙箱并按实际活跃时长计费。您可在「BYOK 凭据」中添加 Provider = e2b 的密钥切换为自有沙箱账户。"
          }
          action={
            <Button size="small" onClick={() => navigate("/credentials")}>
              {hasE2bByok ? "管理 E2B 密钥" : "配置 E2B BYOK"}
            </Button>
          }
        />
        <List
        title="沙箱与安全执行环境 (/v1/sandboxes)"
        headerButtons={
          <Space>
            {autoRefresh && <Badge status="processing" text="10s" />}
            <Switch
              checked={autoRefresh}
              checkedChildren="自动刷新"
              unCheckedChildren="手动"
              onChange={setAutoRefresh}
            />
            <Button icon={<ReloadOutlined />} onClick={() => void tableQuery.refetch()}>
              刷新
            </Button>
          </Space>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<SandboxRecord>
            title="Sandbox ID"
            dataIndex="id"
            render={(v: string, r) => (
              <div>
                <code>{shortId(v)}</code>
                <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                  {r.backend_type} / {r.scope}
                </div>
              </div>
            )}
          />
          <Table.Column<SandboxRecord>
            title="状态"
            dataIndex="status"
            render={(v: string) => <StatusTag value={v} />}
          />
          <Table.Column<SandboxRecord>
            title="镜像 / 工作目录"
            render={(_, r) => (
              <span>
                <Tag>{r.image || "default"}</Tag> <code>{r.working_dir}</code>
              </span>
            )}
          />
          <Table.Column<SandboxRecord>
            title="过期时间"
            dataIndex="expires_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<SandboxRecord>
            title="恢复次数"
            dataIndex="recovery_count"
          />
          <Table.Column<SandboxRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<ClockCircleOutlined />}
                  disabled={record.status === "closed"}
                  onClick={() => void handleRenew(record.id)}
                >
                  续期
                </Button>
                <Button
                  size="small"
                  icon={<FileSearchOutlined />}
                  onClick={() => void openLogs(record)}
                >
                  命令审计
                </Button>
                <DeleteButton
                  hideText
                  size="small"
                  recordItemId={record.id}
                  confirmTitle="确认强制关闭该沙箱？"
                />
              </Space>
            )}
          />
        </Table>
      </List>
      </Space>

      <Drawer
        title={`沙箱命令审计日志 — ${shortId(auditSandbox?.id)}`}
        width={720}
        open={Boolean(auditSandbox)}
        onClose={() => setAuditSandbox(null)}
      >
        <Table
          size="small"
          rowKey="id"
          loading={loadingLogs}
          dataSource={logs}
          pagination={{ pageSize: 10 }}
          columns={[
            { title: "动作", dataIndex: "action", render: (v: string) => <Tag>{v}</Tag> },
            {
              title: "详情",
              dataIndex: "details",
              render: (d: Record<string, unknown>) => (
                <pre style={{ margin: 0, maxHeight: 120, overflow: "auto", fontSize: 12 }}>
                  {JSON.stringify(d, null, 2)}
                </pre>
              ),
            },
            { title: "时间", dataIndex: "created_at", render: (v: string) => formatDateTime(v) },
          ]}
        />
      </Drawer>
    </RequireActiveApp>
  );
}
