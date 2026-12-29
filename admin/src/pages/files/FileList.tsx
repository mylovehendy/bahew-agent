import { useState } from "react";
import { DownloadOutlined, UploadOutlined } from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useInvalidate } from "@refinedev/core";
import { Button, Space, Table, Tag, Upload, message } from "antd";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { getApiBaseUrl } from "../../lib/apiClient";
import { authStore } from "../../lib/authStore";
import { formatBytes, formatDateTime, shortId } from "../../lib/format";
import type { FileRecord } from "../../types/api";

export function FileList() {
  const invalidate = useInvalidate();
  const [uploading, setUploading] = useState(false);

  const { tableProps } = useTable<FileRecord>({
    resource: "files",
    pagination: { pageSize: 10 },
  });

  const buildAuthHeaders = (): Record<string, string> => {
    const st = authStore.getState();
    if (st.mode === "api_key" && st.directApiKey) {
      return { "X-API-Key": st.directApiKey };
    }
    if (st.activeApp?.appToken) {
      return { Authorization: `Bearer ${st.activeApp.appToken}` };
    }
    return {};
  };

  const handleUpload = async (file: File) => {
    setUploading(true);
    try {
      const formData = new FormData();
      formData.append("file", file);
      formData.append("purpose", "attachment");
      const resp = await fetch(`${getApiBaseUrl()}/v1/files`, {
        method: "POST",
        headers: buildAuthHeaders(),
        body: formData,
      });
      if (!resp.ok) {
        throw new Error(await resp.text());
      }
      message.success(`文件 ${file.name} 上传成功`);
      await invalidate({ resource: "files", invalidates: ["list"] });
    } catch (err) {
      message.error(err instanceof Error ? err.message : "上传失败");
    } finally {
      setUploading(false);
    }
  };

  const handleDownload = async (rec: FileRecord) => {
    try {
      const resp = await fetch(`${getApiBaseUrl()}/v1/files/${rec.id}/content`, {
        headers: buildAuthHeaders(),
      });
      if (!resp.ok) {
        throw new Error(`下载失败 (${resp.status})`);
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = rec.filename;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "下载失败");
    }
  };

  return (
    <RequireActiveApp>
      <List
        title="文件存储管理 (/v1/files)"
        headerButtons={
          <Upload
            showUploadList={false}
            beforeUpload={(file) => {
              void handleUpload(file);
              return false;
            }}
          >
            <Button type="primary" icon={<UploadOutlined />} loading={uploading}>
              上传文件
            </Button>
          </Upload>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<FileRecord>
            title="文件名"
            dataIndex="filename"
            render={(v: string, r) => (
              <div>
                <strong>{v}</strong>
                <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                  <code>{shortId(r.id)}</code>
                </div>
              </div>
            )}
          />
          <Table.Column<FileRecord> title="Content-Type" dataIndex="content_type" />
          <Table.Column<FileRecord>
            title="大小"
            dataIndex="size_bytes"
            render={(v: number) => formatBytes(v)}
          />
          <Table.Column<FileRecord>
            title="存储后端"
            dataIndex="storage_backend"
            render={(v: string) => <Tag>{v}</Tag>}
          />
          <Table.Column<FileRecord> title="用途" dataIndex="purpose" />
          <Table.Column<FileRecord>
            title="上传时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<FileRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<DownloadOutlined />}
                  onClick={() => void handleDownload(record)}
                >
                  下载
                </Button>
                <DeleteButton hideText size="small" recordItemId={record.id} />
              </Space>
            )}
          />
        </Table>
      </List>
    </RequireActiveApp>
  );
}
