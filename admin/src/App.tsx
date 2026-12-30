import { useMemo } from "react";
import {
  ApiOutlined,
  AppstoreOutlined,
  AuditOutlined,
  BellOutlined,
  BookOutlined,
  ClockCircleOutlined,
  CloudServerOutlined,
  CreditCardOutlined,
  CrownOutlined,
  DashboardOutlined,
  DatabaseOutlined,
  FolderOutlined,
  GlobalOutlined,
  KeyOutlined,
  MessageOutlined,
  PictureOutlined,
  PlayCircleOutlined,
  RobotOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
  TeamOutlined,
  ToolOutlined,
} from "@ant-design/icons";
import { ErrorComponent, ThemedLayout, ThemedTitle, useNotificationProvider } from "@refinedev/antd";
import { Authenticated, Refine, type ResourceProps } from "@refinedev/core";
import routerProvider, {
  CatchAllNavigate,
  DocumentTitleHandler,
  UnsavedChangesNotifier,
} from "@refinedev/react-router";
import "@refinedev/antd/dist/reset.css";
import { App as AntdApp, ConfigProvider, theme } from "antd";
import zhCN from "antd/locale/zh_CN";
import { BrowserRouter, Outlet, Route, Routes } from "react-router";
import { AppHeader } from "./components/AppHeader";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { SuperadminGuard } from "./components/SuperadminGuard";
import { filterResourcesForSession } from "./lib/adminAccess";
import { useAuthSession } from "./lib/useAuthSession";
import { useThemeMode } from "./lib/useThemeMode";
import { AgentForm } from "./pages/agents/AgentForm";
import { AgentList } from "./pages/agents/AgentList";
import { AgentShow } from "./pages/agents/AgentShow";
import { ApiKeyList } from "./pages/apiKeys/ApiKeyList";
import { AppList } from "./pages/apps/AppList";
import { AppMediaPage } from "./pages/appMedia/AppMediaPage";
import { AppShow } from "./pages/apps/AppShow";
import { AuditLogList } from "./pages/auditLogs/AuditLogList";
import { LoginPage } from "./pages/auth/AuthPages";
import { BillingPage } from "./pages/billing/BillingPage";
import { ConversationList } from "./pages/conversations/ConversationList";
import { CredentialList } from "./pages/credentials/CredentialList";
import { DashboardPage } from "./pages/dashboard/DashboardPage";
import { FileList } from "./pages/files/FileList";
import { KnowledgePage } from "./pages/knowledge/KnowledgePage";
import { MediaAdminPage } from "./pages/mediaAdmin/MediaAdminPage";
import { MemoryList } from "./pages/memories/MemoryList";
import { PlatformCorsPage } from "./pages/platformCors/PlatformCorsPage";
import { PlatformGatewaysPage } from "./pages/platformGateways/PlatformGatewaysPage";
import { PlatformUserList } from "./pages/platformUsers/PlatformUserList";
import { RoutineList } from "./pages/routines/RoutineList";
import { RunsPage } from "./pages/runs/RunsPage";
import { SandboxList } from "./pages/sandboxes/SandboxList";
import { ToolList } from "./pages/tools/ToolList";
import { UserList } from "./pages/users/UserList";
import { WebhookList } from "./pages/webhooks/WebhookList";
import { authProvider } from "./providers/authProvider";
import { saasAgentDataProvider } from "./providers/dataProvider";
import { i18nProvider } from "./providers/i18nProvider";

function getRouterBasename(): string {
  const base = (import.meta as unknown as { env?: { BASE_URL?: string } }).env?.BASE_URL || "/";
  if (base === "/") return "/";
  return base.replace(/\/+$/, "");
}

const ALL_RESOURCES: ResourceProps[] = [
  {
    name: "dashboard",
    list: "/",
    meta: { label: "平台总览", icon: <DashboardOutlined /> },
  },
  {
    name: "group_workspace",
    meta: { label: "应用与智能体", icon: <AppstoreOutlined /> },
  },
  {
    name: "apps",
    list: "/apps",
    show: "/apps/show/:id",
    meta: { label: "应用管理 (Apps)", icon: <AppstoreOutlined />, parent: "group_workspace" },
  },
  {
    name: "agents",
    list: "/agents",
    create: "/agents/create",
    edit: "/agents/edit/:id",
    show: "/agents/show/:id",
    meta: { label: "Agents 智能体", icon: <RobotOutlined />, parent: "group_workspace" },
  },
  {
    name: "app-users",
    list: "/users",
    meta: { label: "终端用户与积分", icon: <TeamOutlined />, parent: "group_workspace" },
  },
  {
    name: "api-keys",
    list: "/api-keys",
    meta: { label: "App API Keys", icon: <KeyOutlined />, parent: "group_workspace" },
  },
  {
    name: "group_capabilities",
    meta: { label: "工具、密钥与知识", icon: <ToolOutlined /> },
  },
  {
    name: "tools",
    list: "/tools",
    meta: { label: "工具与 MCP 注册表", icon: <ToolOutlined />, parent: "group_capabilities" },
  },
  {
    name: "credentials",
    list: "/credentials",
    meta: { label: "BYOK 模型密钥", icon: <SafetyCertificateOutlined />, parent: "group_capabilities" },
  },
  {
    name: "app-media",
    list: "/app-media",
    meta: { label: "媒体网关与模型", icon: <PictureOutlined />, parent: "group_capabilities" },
  },
  {
    name: "knowledge-bases",
    list: "/knowledge",
    meta: { label: "知识库与 RAG", icon: <BookOutlined />, parent: "group_capabilities" },
  },
  {
    name: "files",
    list: "/files",
    meta: { label: "文件存储", icon: <FolderOutlined />, parent: "group_capabilities" },
  },
  {
    name: "group_runtime",
    meta: { label: "会话、记忆与自动化", icon: <DatabaseOutlined /> },
  },
  {
    name: "conversations",
    list: "/conversations",
    meta: { label: "会话与 ADK Session", icon: <MessageOutlined />, parent: "group_runtime" },
  },
  {
    name: "memories",
    list: "/memories",
    meta: { label: "长期记忆管理", icon: <BookOutlined />, parent: "group_runtime" },
  },
  {
    name: "routines",
    list: "/routines",
    meta: { label: "定时任务 Routines", icon: <ClockCircleOutlined />, parent: "group_runtime" },
  },
  {
    name: "sandboxes",
    list: "/sandboxes",
    meta: { label: "沙箱环境", icon: <CloudServerOutlined />, parent: "group_runtime" },
  },
  {
    name: "webhooks",
    list: "/webhooks",
    meta: { label: "Webhooks 订阅", icon: <BellOutlined />, parent: "group_runtime" },
  },
  {
    name: "group_observability",
    meta: { label: "监控与审计", icon: <PlayCircleOutlined /> },
  },
  {
    name: "runs",
    list: "/runs",
    meta: { label: "Runs 执行监控", icon: <PlayCircleOutlined />, parent: "group_observability" },
  },
  {
    name: "audit-logs",
    list: "/audit-logs",
    meta: { label: "安全审计日志", icon: <AuditOutlined />, parent: "group_observability" },
  },
  {
    name: "group_platform",
    meta: { label: "计费与平台运营", icon: <SettingOutlined /> },
  },
  {
    name: "billing",
    list: "/billing",
    meta: { label: "计费、钱包与用量", icon: <CreditCardOutlined />, parent: "group_platform" },
  },
  {
    name: "media-admin",
    list: "/media-admin",
    meta: { label: "平台媒体目录 (超管)", icon: <PictureOutlined />, parent: "group_platform" },
  },
  {
    name: "platform-gateways",
    list: "/platform-gateways",
    meta: { label: "平台内置网关 (超管)", icon: <ApiOutlined />, parent: "group_platform" },
  },
  {
    name: "platform-cors",
    list: "/platform-cors",
    meta: { label: "全局 CORS 白名单 (超管)", icon: <GlobalOutlined />, parent: "group_platform" },
  },
  {
    name: "platform-users",
    list: "/platform-users",
    meta: { label: "平台账号管理", icon: <CrownOutlined />, parent: "group_platform" },
  },
];

export function App() {
  const themeMode = useThemeMode();
  const session = useAuthSession();
  const resources = useMemo(
    () => filterResourcesForSession(ALL_RESOURCES, session),
    [session],
  );

  return (
    <ConfigProvider
      locale={zhCN}
      theme={{
        algorithm: themeMode === "dark" ? theme.darkAlgorithm : theme.defaultAlgorithm,
        token: {
          colorPrimary: "#1677ff",
          borderRadius: 8,
        },
      }}
    >
      <AntdApp>
        <BrowserRouter basename={getRouterBasename()}>
          <Refine
            dataProvider={saasAgentDataProvider}
            authProvider={authProvider}
            routerProvider={routerProvider}
            notificationProvider={useNotificationProvider}
            i18nProvider={i18nProvider}
            options={{
              syncWithLocation: true,
              warnWhenUnsavedChanges: true,
              title: {
                text: "SaaS Agent Admin",
                icon: <RobotOutlined />,
              },
            }}
            resources={resources}
          >
            <Routes>
              <Route
                element={
                  <Authenticated
                    key="authenticated-routes"
                    fallback={<CatchAllNavigate to="/login" />}
                  >
                    <ThemedLayout
                      Header={AppHeader}
                      Title={({ collapsed }) => (
                        <ThemedTitle
                          collapsed={collapsed}
                          text="SaaS Agent Admin"
                          icon={<ApiOutlined />}
                        />
                      )}
                    >
                      <ErrorBoundary>
                        <Outlet />
                      </ErrorBoundary>
                    </ThemedLayout>
                  </Authenticated>
                }
              >
                <Route index element={<DashboardPage />} />
                <Route path="/apps">
                  <Route index element={<AppList />} />
                  <Route path="show/:id" element={<AppShow />} />
                </Route>
                <Route path="/agents">
                  <Route index element={<AgentList />} />
                  <Route path="create" element={<AgentForm mode="create" />} />
                  <Route path="edit/:id" element={<AgentForm mode="edit" />} />
                  <Route path="show/:id" element={<AgentShow />} />
                </Route>
                <Route path="/users" element={<UserList />} />
                <Route path="/api-keys" element={<ApiKeyList />} />
                <Route path="/tools" element={<ToolList />} />
                <Route path="/credentials" element={<CredentialList />} />
                <Route path="/app-media" element={<AppMediaPage />} />
                <Route path="/knowledge" element={<KnowledgePage />} />
                <Route path="/files" element={<FileList />} />
                <Route path="/conversations" element={<ConversationList />} />
                <Route path="/memories" element={<MemoryList />} />
                <Route path="/routines" element={<RoutineList />} />
                <Route path="/webhooks" element={<WebhookList />} />
                <Route path="/sandboxes" element={<SandboxList />} />
                <Route path="/runs" element={<RunsPage />} />
                <Route path="/billing" element={<BillingPage />} />
                <Route path="/audit-logs" element={<AuditLogList />} />
                <Route
                  path="/media-admin"
                  element={
                    <SuperadminGuard>
                      <MediaAdminPage />
                    </SuperadminGuard>
                  }
                />
                <Route
                  path="/platform-gateways"
                  element={
                    <SuperadminGuard>
                      <PlatformGatewaysPage />
                    </SuperadminGuard>
                  }
                />
                <Route
                  path="/platform-cors"
                  element={
                    <SuperadminGuard>
                      <PlatformCorsPage />
                    </SuperadminGuard>
                  }
                />
                <Route
                  path="/platform-users"
                  element={
                    <SuperadminGuard>
                      <PlatformUserList />
                    </SuperadminGuard>
                  }
                />
                <Route path="*" element={<ErrorComponent />} />
              </Route>

              <Route
                element={
                  <Authenticated key="auth-pages" fallback={<Outlet />}>
                    <CatchAllNavigate to="/" />
                  </Authenticated>
                }
              >
                <Route path="/login" element={<LoginPage />} />
              </Route>
            </Routes>
            <UnsavedChangesNotifier />
            <DocumentTitleHandler />
          </Refine>
        </BrowserRouter>
      </AntdApp>
    </ConfigProvider>
  );
}

export default App;
