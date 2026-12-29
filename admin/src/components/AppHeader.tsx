import { useEffect, useState } from "react";
import {
  AppstoreOutlined,
  BulbOutlined,
  CheckCircleOutlined,
  CrownOutlined,
  KeyOutlined,
  LogoutOutlined,
  MoonOutlined,
  ReloadOutlined,
  UserOutlined,
} from "@ant-design/icons";
import {
  Badge,
  Button,
  Dropdown,
  Input,
  Layout,
  Modal,
  Select,
  Space,
  Tag,
  Tooltip,
  Typography,
  message,
  theme,
} from "antd";
import { useInvalidate, useLogout } from "@refinedev/core";
import { isPlatformSuperadmin } from "../lib/adminAccess";
import { apiRequest, mintAppManagementToken } from "../lib/apiClient";
import { authStore } from "../lib/authStore";
import { themeStore } from "../lib/themeStore";
import { useThemeMode } from "../lib/useThemeMode";
import { useAuthSession } from "../lib/useAuthSession";
import type { AppSummary } from "../types/api";

export function AppHeader() {
  const { token } = theme.useToken();
  const themeMode = useThemeMode();
  const session = useAuthSession();
  const isSuperadmin = isPlatformSuperadmin(session);
  const invalidate = useInvalidate();
  const { mutate: logout } = useLogout();
  const [apps, setApps] = useState<AppSummary[]>([]);
  const [loadingApps, setLoadingApps] = useState(false);
  const [switchingApp, setSwitchingApp] = useState(false);
  const [adminModalOpen, setAdminModalOpen] = useState(false);
  const [adminKeyDraft, setAdminKeyDraft] = useState(session.platformAdminKey || "");

  const loadApps = async () => {
    if (session.mode !== "platform" || !session.platformAccessToken) return;
    setLoadingApps(true);
    try {
      const list = await apiRequest<AppSummary[]>("/v1/apps", { plane: "platform" });
      setApps(list);
      const currentActive = authStore.getState().activeApp;
      const matched = currentActive?.id
        ? list.find((a) => a.id === currentActive.id)
        : undefined;
      if (list.length === 0) {
        if (currentActive) {
          authStore.setActiveApp(null);
          await invalidate({ invalidates: ["all"] });
        }
      } else if (!matched) {
        const first = list.find((a) => a.status === "active") || list[0];
        await handleSwitchApp(first.id, first, { silent: true });
      } else if (
        matched.name !== currentActive!.name ||
        matched.slug !== currentActive!.slug
      ) {
        authStore.setActiveApp({
          ...currentActive!,
          name: matched.name,
          slug: matched.slug,
        });
      }
    } catch {
      // Ignore transient errors in header switcher.
    } finally {
      setLoadingApps(false);
    }
  };

  useEffect(() => {
    void loadApps();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.mode, session.platformAccessToken]);

  useEffect(() => {
    if (
      session.mode === "platform" &&
      session.platformAccessToken &&
      session.activeApp?.id &&
      apps.length > 0 &&
      !apps.some((a) => a.id === session.activeApp?.id)
    ) {
      void loadApps();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.activeApp?.id]);

  const handleSwitchApp = async (
    appId: string,
    presetApp?: AppSummary,
    options?: { silent?: boolean },
  ) => {
    const target = presetApp || apps.find((a) => a.id === appId);
    if (!target) return;
    setSwitchingApp(true);
    try {
      const tok = target.status === "active" ? await mintAppManagementToken(target.id) : null;
      authStore.setActiveApp({
        id: target.id,
        slug: target.slug,
        name: target.name,
        appToken: tok,
      });
      await invalidate({ invalidates: ["all"] });
      if (!options?.silent) {
        message.success(`已切换当前应用上下文: ${target.name} (${target.slug})`);
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "切换应用失败");
    } finally {
      setSwitchingApp(false);
    }
  };

  const handleSaveAdminKey = () => {
    authStore.setPlatformAdminKey(adminKeyDraft);
    setAdminModalOpen(false);
    message.success(
      adminKeyDraft.trim() ? "已保存平台管理员密钥 (会话内有效)" : "已清除平台管理员密钥",
    );
    void invalidate({ invalidates: ["all"] });
  };

  return (
    <Layout.Header
      style={{
        background: token.colorBgContainer,
        padding: "0 20px",
        height: 56,
        lineHeight: "56px",
        borderBottom: `1px solid ${token.colorBorderSecondary}`,
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 12,
        position: "sticky",
        top: 0,
        zIndex: 100,
      }}
    >
      <Space size={12} wrap={false}>
        <AppstoreOutlined style={{ color: "#1677ff", fontSize: 16 }} />
        <Typography.Text strong style={{ whiteSpace: "nowrap" }}>
          当前应用:
        </Typography.Text>

        {session.mode === "platform" ? (
          <>
            <Select
              style={{ minWidth: 240 }}
              placeholder={loadingApps ? "加载应用列表..." : "选择要管理的应用 (App)"}
              loading={loadingApps || switchingApp}
              value={
                apps.length > 0 && !apps.some((a) => a.id === session.activeApp?.id)
                  ? undefined
                  : session.activeApp?.id || undefined
              }
              onChange={(val) => void handleSwitchApp(val)}
              options={apps.map((a) => ({
                value: a.id,
                label: (
                  <Space size={6}>
                    <span>{a.name}</span>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      ({a.slug})
                    </Typography.Text>
                    {a.status !== "active" && <Tag color="orange">{a.status}</Tag>}
                  </Space>
                ),
              }))}
              notFoundContent="暂无应用，请先新建应用"
            />
            <Button
              size="small"
              icon={<ReloadOutlined />}
              loading={loadingApps}
              onClick={() => void loadApps()}
              title="刷新应用列表"
            />
          </>
        ) : (
          <Tag color="blue">
            {session.activeApp ? `${session.activeApp.name} (${session.activeApp.slug})` : "API Key 模式"}
          </Tag>
        )}
      </Space>

      <Space size={12}>
        <Tooltip title={themeMode === "dark" ? "切换亮色模式" : "切换暗色模式"}>
          <Button
            size="small"
            icon={themeMode === "dark" ? <BulbOutlined /> : <MoonOutlined />}
            onClick={() => themeStore.toggle()}
          />
        </Tooltip>

        {isSuperadmin && (
          <Button
            size="small"
            icon={<KeyOutlined />}
            onClick={() => {
              setAdminKeyDraft(session.platformAdminKey || "");
              setAdminModalOpen(true);
            }}
          >
            <Badge
              status="success"
              text={session.platformAdminKey ? "平台密钥已配置" : "超管已授权"}
            />
          </Button>
        )}

        {isSuperadmin && (
          <Tag color="gold" icon={<CrownOutlined />} style={{ marginInlineEnd: 0 }}>
            超级管理员
          </Tag>
        )}

        <Dropdown
          menu={{
            items: [
              {
                key: "identity",
                disabled: true,
                label: (
                  <div>
                    <div style={{ fontWeight: 600 }}>
                      {session.platformUser?.display_name || session.activeApp?.name || "开发者"}
                    </div>
                    <div style={{ fontSize: 12, color: "#8c8c8c" }}>
                      {session.platformUser?.email || "App API Key 凭证"}
                    </div>
                  </div>
                ),
              },
              { type: "divider" },
              {
                key: "logout",
                icon: <LogoutOutlined />,
                danger: true,
                label: "退出登录",
                onClick: () => logout(),
              },
            ],
          }}
        >
          <Button type="text" icon={<UserOutlined />}>
            {session.platformUser?.display_name || session.activeApp?.slug || "账户"}
          </Button>
        </Dropdown>
      </Space>

      {isSuperadmin && (
        <Modal
          title="配置平台管理员密钥 (X-Platform-Admin-Key)"
          open={adminModalOpen}
          onOk={handleSaveAdminKey}
          onCancel={() => setAdminModalOpen(false)}
          okText="保存"
          cancelText="取消"
        >
          <Space direction="vertical" style={{ width: "100%" }} size={12}>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
              当前超级管理员账号登录已具备完整平台管理权限；此处配置 <code>X-Platform-Admin-Key</code> 仅作为可选覆盖，用于访问全局计费套餐（<code>POST /v1/platform/plans</code>）与媒体模型目录/定价/网关配置（<code>/v1/platform/media/*</code>）。密钥仅保存在当前浏览器会话（sessionStorage）中。
            </Typography.Paragraph>
            <Input.Password
              placeholder="输入 SAAS_AGENT_PLATFORM_ADMIN_API_KEY"
              value={adminKeyDraft}
              onChange={(e) => setAdminKeyDraft(e.target.value)}
              prefix={<CheckCircleOutlined />}
            />
          </Space>
        </Modal>
      )}
    </Layout.Header>
  );
}
