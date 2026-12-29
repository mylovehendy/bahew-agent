import { useEffect, useRef, useState } from "react";
import {
  ApiOutlined,
  LockOutlined,
  MailOutlined,
  RobotOutlined,
  UserOutlined,
} from "@ant-design/icons";
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  Space,
  Tabs,
  Typography,
  message,
} from "antd";
import { useLogin, useRegister } from "@refinedev/core";
import { apiRequest } from "../../lib/apiClient";
import type { LoginVariables, RegisterVariables } from "../../providers/authProvider";

export function LoginPage() {
  const { mutate: login, isPending } = useLogin<LoginVariables>();
  const { mutate: register, isPending: isRegistering } = useRegister<RegisterVariables>();
  const [activeTab, setActiveTab] = useState("login");
  const [resetOpen, setResetOpen] = useState(false);
  const [resetTokenInfo, setResetTokenInfo] = useState<string | null>(null);
  const [authConfig, setAuthConfig] = useState<{
    turnstile_enabled: boolean;
    turnstile_site_key: string | null;
    trial_credits_micros: number;
    trial_expire_days: number;
  } | null>(null);
  const [turnstileToken, setTurnstileToken] = useState<string | undefined>(undefined);
  const turnstileRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    void apiRequest<{
      turnstile_enabled: boolean;
      turnstile_site_key: string | null;
      trial_credits_micros: number;
      trial_expire_days: number;
    }>("/v1/platform/auth/config", { method: "GET", plane: "none" })
      .then(setAuthConfig)
      .catch(() => null);
  }, []);

  useEffect(() => {
    if (
      activeTab !== "register" ||
      !authConfig?.turnstile_enabled ||
      !authConfig.turnstile_site_key ||
      !turnstileRef.current
    ) {
      return;
    }
    const container = turnstileRef.current;
    const renderWidget = () => {
      const ts = (window as unknown as { turnstile?: { render: (el: HTMLElement, opts: Record<string, unknown>) => string; remove?: (id: string) => void } }).turnstile;
      if (!ts || !container) return null;
      container.innerHTML = "";
      return ts.render(container, {
        sitekey: authConfig.turnstile_site_key,
        callback: (tok: string) => setTurnstileToken(tok),
        "expired-callback": () => setTurnstileToken(undefined),
      });
    };
    let widgetId: string | null = null;
    if ((window as unknown as { turnstile?: unknown }).turnstile) {
      widgetId = renderWidget();
    } else {
      const script = document.createElement("script");
      script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
      script.async = true;
      script.defer = true;
      script.onload = () => {
        widgetId = renderWidget();
      };
      document.head.appendChild(script);
    }
    return () => {
      const ts = (window as unknown as { turnstile?: { remove?: (id: string) => void } }).turnstile;
      if (widgetId && ts?.remove) {
        ts.remove(widgetId);
      }
    };
  }, [activeTab, authConfig]);

  const handlePasswordResetRequest = async (values: { email: string }) => {
    try {
      const res = await apiRequest<{ status: string; reset_token?: string | null }>(
        "/v1/platform/auth/password-reset/request",
        {
          method: "POST",
          plane: "none",
          json: { email: values.email },
        },
      );
      if (res.reset_token) {
        setResetTokenInfo(res.reset_token);
      }
      message.success("已发送密码重置请求（若邮箱存在）");
    } catch (err) {
      message.error(err instanceof Error ? err.message : "请求失败");
    }
  };

  const handlePasswordResetConfirm = async (values: { token: string; new_password: string }) => {
    try {
      await apiRequest("/v1/platform/auth/password-reset/confirm", {
        method: "POST",
        plane: "none",
        json: values,
      });
      message.success("密码已重置，请使用新密码登录");
      setResetOpen(false);
      setResetTokenInfo(null);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "重置失败");
    }
  };

  return (
    <div
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "linear-gradient(135deg, #0f172a 0%, #1e293b 50%, #0f172a 100%)",
        padding: 24,
      }}
    >
      <Card
        style={{ width: 440, maxWidth: "100%", borderRadius: 12, boxShadow: "0 20px 50px rgba(0,0,0,0.35)" }}
      >
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <div style={{ textAlign: "center" }}>
            <div
              style={{
                width: 48,
                height: 48,
                borderRadius: 12,
                background: "linear-gradient(135deg, #1677ff, #0958d9)",
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                color: "#fff",
                fontSize: 24,
                marginBottom: 8,
              }}
            >
              <RobotOutlined />
            </div>
            <Typography.Title level={4} style={{ margin: 0 }}>
              SaaS Agent 管理后台
            </Typography.Title>
            <Typography.Text type="secondary">
              Google ADK 2.x + AG-UI 1.0 多应用智能体基础设施
            </Typography.Text>
          </div>

          <Tabs
            activeKey={activeTab}
            onChange={setActiveTab}
            centered
            items={[
              {
                key: "login",
                label: "账号登录",
                children: (
                  <Form
                    layout="vertical"
                    onFinish={(values: { email: string; password: string }) =>
                      login({ mode: "platform", ...values })
                    }
                  >
                    <Form.Item
                      name="email"
                      label="管理员 / 开发者邮箱"
                      rules={[{ required: true, message: "请输入邮箱" }]}
                    >
                      <Input prefix={<MailOutlined />} placeholder="admin@saasagent.local" />
                    </Form.Item>
                    <Form.Item
                      name="password"
                      label="密码"
                      rules={[{ required: true, message: "请输入密码" }]}
                    >
                      <Input.Password prefix={<LockOutlined />} placeholder="请输入密码" />
                    </Form.Item>
                    <Form.Item style={{ marginBottom: 8 }}>
                      <Button type="primary" htmlType="submit" block loading={isPending}>
                        登录平台控制台
                      </Button>
                    </Form.Item>
                    <div style={{ textAlign: "right" }}>
                      <Button type="link" size="small" onClick={() => setResetOpen((v) => !v)}>
                        {resetOpen ? "收起重置密码" : "忘记密码？"}
                      </Button>
                    </div>
                  </Form>
                ),
              },
              {
                key: "register",
                label: "注册开发者",
                children: (
                  <Form
                    layout="vertical"
                    onFinish={(values: RegisterVariables) => {
                      if (authConfig?.turnstile_enabled && !turnstileToken) {
                        message.warning("请先完成人机验证");
                        return;
                      }
                      register({ ...values, turnstile_token: turnstileToken });
                    }}
                  >
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message={
                        authConfig && authConfig.trial_credits_micros > 0
                          ? `注册即赠 $${(authConfig.trial_credits_micros / 1_000_000).toFixed(2)} 开发者共享试用金（${authConfig.trial_expire_days} 天有效），配置自有 BYOK 密钥免扣平台余额。`
                          : "支持配置自有模型 API Key（BYOK），免扣平台余额。"
                      }
                    />
                    <Form.Item
                      name="display_name"
                      label="开发者名称"
                      rules={[{ required: true, message: "请输入名称" }]}
                    >
                      <Input prefix={<UserOutlined />} placeholder="例如：AI 产品团队" />
                    </Form.Item>
                    <Form.Item
                      name="email"
                      label="邮箱"
                      rules={[{ required: true, type: "email", message: "请输入有效邮箱" }]}
                    >
                      <Input prefix={<MailOutlined />} placeholder="dev@example.com" />
                    </Form.Item>
                    <Form.Item
                      name="password"
                      label="密码（至少 8 位）"
                      rules={[{ required: true, min: 8, message: "密码至少 8 位" }]}
                    >
                      <Input.Password prefix={<LockOutlined />} placeholder="至少 8 个字符" />
                    </Form.Item>
                    {authConfig?.turnstile_enabled && (
                      <div ref={turnstileRef} style={{ marginBottom: 12 }} />
                    )}
                    <Button type="primary" htmlType="submit" block loading={isRegistering}>
                      创建开发者账号并进入
                    </Button>
                  </Form>
                ),
              },
              {
                key: "api_key",
                label: "App API Key",
                children: (
                  <Form
                    layout="vertical"
                    onFinish={(values: { apiKey: string }) =>
                      login({ mode: "api_key", apiKey: values.apiKey })
                    }
                  >
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message="使用具备 app:manage 权限的 sk-app-* 密钥直接管理单个应用。"
                    />
                    <Form.Item
                      name="apiKey"
                      label="App API Key"
                      rules={[{ required: true, message: "请输入 sk-app-..." }]}
                    >
                      <Input.Password prefix={<ApiOutlined />} placeholder="sk-app-..." />
                    </Form.Item>
                    <Button type="primary" htmlType="submit" block loading={isPending}>
                      以应用密钥连接
                    </Button>
                  </Form>
                ),
              },
            ]}
          />

          {resetOpen && (
            <Card size="small" title="找回密码" style={{ background: "#fafafa" }}>
              <Form layout="vertical" onFinish={handlePasswordResetRequest}>
                <Form.Item name="email" label="注册邮箱" rules={[{ required: true }]}>
                  <Input placeholder="输入注册邮箱获取重置令牌" />
                </Form.Item>
                <Button size="small" htmlType="submit">
                  申请重置令牌
                </Button>
              </Form>
              {resetTokenInfo && (
                <Alert
                  style={{ marginTop: 8 }}
                  type="warning"
                  message={`开发模式 Reset Token: ${resetTokenInfo}`}
                />
              )}
              <Form
                layout="vertical"
                style={{ marginTop: 12 }}
                onFinish={handlePasswordResetConfirm}
              >
                <Form.Item name="token" label="重置令牌 (pr_...)" rules={[{ required: true }]}>
                  <Input placeholder="粘贴收到的重置令牌" />
                </Form.Item>
                <Form.Item
                  name="new_password"
                  label="新密码（至少 8 位）"
                  rules={[{ required: true, min: 8 }]}
                >
                  <Input.Password />
                </Form.Item>
                <Button type="primary" size="small" htmlType="submit">
                  确认重置密码
                </Button>
              </Form>
            </Card>
          )}
        </Space>
      </Card>
    </div>
  );
}
