import type { ReactNode } from "react";
import { Button, Result } from "antd";
import { useNavigate } from "react-router";
import { hasPlatformAdminAccess } from "../lib/adminAccess";
import { useAuthSession } from "../lib/useAuthSession";

export function SuperadminGuard({ children }: { children: ReactNode }) {
  const session = useAuthSession();
  const navigate = useNavigate();

  if (!hasPlatformAdminAccess(session)) {
    return (
      <Result
        status="403"
        title="403 无权限访问"
        subTitle="该栏目仅限平台超级管理员访问，当前账号无权查看。"
        extra={
          <Button type="primary" onClick={() => navigate("/")}>
            返回平台总览
          </Button>
        }
      />
    );
  }

  return <>{children}</>;
}
