import { Alert, Button, Card, Space, Typography } from "antd";
import { AppstoreAddOutlined } from "@ant-design/icons";
import { useNavigate } from "react-router";
import { useAuthSession } from "../lib/useAuthSession";

export function RequireActiveApp({
  children,
}: {
  children: React.ReactNode;
}) {
  const session = useAuthSession();
  const navigate = useNavigate();

  if (session.activeApp?.id) {
    return <>{children}</>;
  }

  return (
    <Card>
      <Alert
        type="info"
        showIcon
        message="尚未选择应用（App）"
        description="当前页面属于应用级管理空间。请先在顶部应用切换器选择一个应用，或前往「应用管理」创建一个新应用。"
        action={
          <Space>
            <Button
              type="primary"
              icon={<AppstoreAddOutlined />}
              onClick={() => navigate("/apps")}
            >
              前往应用管理
            </Button>
          </Space>
        }
      />
      <Typography.Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
        每个应用（App）在数据库与 ADK Runtime 层均有严格隔离边界（RLS + app_name 命名空间）。
      </Typography.Paragraph>
    </Card>
  );
}
