import { useState } from "react";
import { DownloadOutlined, ReloadOutlined } from "@ant-design/icons";
import { List, useTable } from "@refinedev/antd";
import { Button, Dropdown, Input, Modal, Space, Table, Tag } from "antd";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { exportRowsAsCsv, exportRowsAsJson } from "../../lib/exportData";
import { formatDateTime, shortId } from "../../lib/format";
import type { AuditLogRecord } from "../../types/api";

export function AuditLogList() {
  const [detailLog, setDetailLog] = useState<AuditLogRecord | null>(null);
  const [actionFilter, setActionFilter] = useState("");
  const [resourceFilter, setResourceFilter] = useState("");

  const { tableProps, setFilters, tableQuery } = useTable<AuditLogRecord>({
    resource: "audit-logs",
    pagination: { pageSize: 15 },
  });

  const applyFilters = (nextAction: string, nextResource: string) => {
    const next = [];
    if (nextAction.trim()) {
      next.push({ field: "action", operator: "eq" as const, value: nextAction.trim() });
    }
    if (nextResource.trim()) {
      next.push({
        field: "resource_type",
        operator: "eq" as const,
        value: nextResource.trim(),
      });
    }
    setFilters(next, "replace");
  };

  const currentRows = (tableQuery.data?.data || []) as AuditLogRecord[];

  const handleExport = (fmt: "csv" | "json") => {
    const fileBase = `audit-logs-${new Date().toISOString().slice(0, 10)}`;
    if (fmt === "json") {
      exportRowsAsJson(currentRows, fileBase);
      return;
    }
    exportRowsAsCsv(
      currentRows,
      [
        { header: "ID", value: (r) => r.id },
        { header: "动作", value: (r) => r.action },
        { header: "资源类型", value: (r) => r.resource_type },
        { header: "资源 ID", value: (r) => r.resource_id },
        { header: "操作者 ID", value: (r) => r.actor_user_id || "" },
        { header: "来源 IP", value: (r) => r.ip_address || "" },
        { header: "详情 JSON", value: (r) => r.details },
        { header: "时间", value: (r) => r.created_at },
      ],
      fileBase,
    );
  };

  return (
    <RequireActiveApp>
      <List
        title="安全与配置审计日志 (/v1/audit-logs)"
        headerButtons={
          <Space wrap>
            <Input.Search
              allowClear
              placeholder="按 action 筛选 (如 agent.create)"
              style={{ width: 220 }}
              value={actionFilter}
              onChange={(e) => setActionFilter(e.target.value)}
              onSearch={(val) => {
                setActionFilter(val);
                applyFilters(val, resourceFilter);
              }}
            />
            <Input.Search
              allowClear
              placeholder="按 resource_type 筛选"
              style={{ width: 190 }}
              value={resourceFilter}
              onChange={(e) => setResourceFilter(e.target.value)}
              onSearch={(val) => {
                setResourceFilter(val);
                applyFilters(actionFilter, val);
              }}
            />
            <Dropdown
              menu={{
                items: [
                  { key: "csv", label: "导出 CSV", onClick: () => handleExport("csv") },
                  { key: "json", label: "导出 JSON", onClick: () => handleExport("json") },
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
          <Table.Column<AuditLogRecord>
            title="动作 (action)"
            dataIndex="action"
            render={(v: string) => <Tag color="blue">{v}</Tag>}
          />
          <Table.Column<AuditLogRecord>
            title="资源类型"
            dataIndex="resource_type"
            render={(v: string) => <Tag>{v}</Tag>}
          />
          <Table.Column<AuditLogRecord>
            title="资源 ID"
            dataIndex="resource_id"
            render={(v: string) => <code>{shortId(v)}</code>}
          />
          <Table.Column<AuditLogRecord>
            title="来源 IP"
            dataIndex="ip_address"
            render={(v: string | null) => v || "-"}
          />
          <Table.Column<AuditLogRecord>
            title="时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<AuditLogRecord>
            title="详情"
            render={(_, record) => (
              <Button size="small" onClick={() => setDetailLog(record)}>
                查看 JSON
              </Button>
            )}
          />
        </Table>
      </List>

      <Modal
        title={`审计详情 — ${detailLog?.action || ""}`}
        open={Boolean(detailLog)}
        onOk={() => setDetailLog(null)}
        onCancel={() => setDetailLog(null)}
        footer={null}
      >
        <pre style={{ margin: 0, maxHeight: 400, overflow: "auto" }}>
          {JSON.stringify(detailLog, null, 2)}
        </pre>
      </Modal>
    </RequireActiveApp>
  );
}
