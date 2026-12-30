import { useEffect, useState } from "react";
import {
  GlobalOutlined,
  PlusOutlined,
  ReloadOutlined,
  SaveOutlined,
  UndoOutlined,
} from "@ant-design/icons";
import { useCustom } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Divider,
  Input,
  Popconfirm,
  Space,
  Switch,
  Tag,
  Typography,
  message,
} from "antd";
import { apiRequest } from "../../lib/apiClient";
import {
  COMMON_LOCAL_DEV_ORIGINS,
  CORS_ALLOWED_HEADERS,
  CORS_EXPOSED_HEADERS,
  MAX_GLOBAL_CORS_ORIGINS,
  parseCorsOriginsInput,
} from "../../lib/corsHelpers";
import { formatDateTime } from "../../lib/format";
import { getCustomData } from "../../lib/refineHelpers";
import type { PlatformCorsSettingsResponse } from "../../types/api";

export function PlatformCorsPage() {
  const [origins, setOrigins] = useState<string[]>([]);
  const [allowLocalhost, setAllowLocalhost] = useState(false);
  const [inputVal, setInputVal] = useState("");
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);

  const corsQuery = useCustom<PlatformCorsSettingsResponse>({
    url: "/v1/platform/admin/cors",
    method: "get",
  });

  const data = getCustomData(corsQuery);

  useEffect(() => {
    if (data) {
      setOrigins(Array.isArray(data.origins) ? [...data.origins] : []);
      setAllowLocalhost(Boolean(data.allow_localhost));
    }
  }, [data]);

  const handleAddOrigins = (raw: string) => {
    const { origins: parsed, errors } = parseCorsOriginsInput(raw, { allowWildcard: true });
    if (errors.length > 0) {
      message.error(errors[0]);
      return;
    }
    if (parsed.length === 0) return;
    const next = [...origins];
    let added = 0;
    for (const item of parsed) {
      if (!next.includes(item)) {
        next.push(item);
        added += 1;
      }
    }
    if (next.length > MAX_GLOBAL_CORS_ORIGINS) {
      message.error(`全局白名单最多支持 ${MAX_GLOBAL_CORS_ORIGINS} 个域名`);
      return;
    }
    setOrigins(next);
    setInputVal("");
    if (added > 0) {
      message.success(`已添加 ${added} 个域名，请点击“保存并生效”提交`);
    }
  };

  const handleRemoveOrigin = (target: string) => {
    setOrigins((prev) => prev.filter((item) => item !== target));
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      const updated = await apiRequest<PlatformCorsSettingsResponse>("/v1/platform/admin/cors", {
        method: "PUT",
        plane: "platform_admin",
        json: { origins, allow_localhost: allowLocalhost },
      });
      setOrigins(updated.origins);
      setAllowLocalhost(updated.allow_localhost);
      message.success("全局 CORS 白名单已保存并实时热生效");
      void corsQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const handleReset = async () => {
    setResetting(true);
    try {
      const reverted = await apiRequest<PlatformCorsSettingsResponse>("/v1/platform/admin/cors", {
        method: "DELETE",
        plane: "platform_admin",
      });
      setOrigins(reverted.origins);
      setAllowLocalhost(reverted.allow_localhost);
      message.success("已恢复为服务端环境变量 .env 默认配置");
      void corsQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "恢复默认失败");
    } finally {
      setResetting(false);
    }
  };

  const hasWildcard = origins.includes("*");
  const allowedHeaders = data?.allowed_headers?.length
    ? data.allowed_headers
    : [...CORS_ALLOWED_HEADERS];
  const exposedHeaders = data?.exposed_headers?.length
    ? data.exposed_headers
    : [...CORS_EXPOSED_HEADERS];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Space align="center" style={{ justifyContent: "space-between", width: "100%" }} wrap>
        <Space>
          <GlobalOutlined style={{ fontSize: 20 }} />
          <Typography.Title level={4} style={{ margin: 0 }}>
            全局 CORS 域名白名单 (SAAS_AGENT_CORS_ALLOW_ORIGINS)
          </Typography.Title>
          {data && (
            <Tag color={data.source === "database" ? "blue" : "default"}>
              {data.source === "database" ? "后台已覆盖 (PostgreSQL)" : "环境变量默认 (.env)"}
            </Tag>
          )}
        </Space>
        <Space>
          <Button
            icon={<ReloadOutlined />}
            loading={corsQuery.query.isFetching}
            onClick={() => void corsQuery.query.refetch()}
          >
            刷新
          </Button>
          <Popconfirm
            title="确定恢复为 .env 默认配置？"
            description="将删除数据库中的全局 CORS 覆盖记录，立即回退到 SAAS_AGENT_CORS_ALLOW_ORIGINS。"
            onConfirm={() => void handleReset()}
            disabled={!data || data.source !== "database"}
          >
            <Button
              icon={<UndoOutlined />}
              loading={resetting}
              disabled={!data || data.source !== "database"}
            >
              恢复 .env 默认
            </Button>
          </Popconfirm>
          <Button
            type="primary"
            icon={<SaveOutlined />}
            loading={saving}
            onClick={() => void handleSave()}
          >
            保存并生效
          </Button>
        </Space>
      </Space>

      <Alert
        type="info"
        showIcon
        message="全局白名单同时作用于运行时接口与平台控制面接口（/v1/platform/*）"
        description={
          <div>
            <div>
              保存后通过 Redis Pub/Sub 在所有服务副本间立即热加载，<strong>无需重启服务</strong>。优先级：数据库后台配置高于服务端{" "}
              <code>.env</code> 中的 <code>SAAS_AGENT_CORS_ALLOW_ORIGINS</code>。
            </div>
            <div>
              普通开发者如需仅放行自己应用的前端域名，请在「应用管理 → 配置与绑定」中配置应用级 CORS 白名单。
            </div>
          </div>
        }
      />

      {hasWildcard && (
        <Alert
          type="warning"
          showIcon
          message="当前包含通配符 '*'"
          description="根据浏览器 CORS 规范，使用 '*' 时将自动禁用 Access-Control-Allow-Credentials，且不推荐在生产环境使用。如需带凭据跨域，请改为配置明确的前端 Origin。"
        />
      )}

      <Card title="配置内容" loading={corsQuery.query.isLoading}>
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <Space align="center" style={{ justifyContent: "space-between", width: "100%" }}>
            <div>
              <Typography.Text strong>全局允许本地开发回环地址</Typography.Text>
              <div>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  开启后全局放行 <code>localhost</code> / <code>127.0.0.1</code> /{" "}
                  <code>[::1]</code> 任意端口（便于本地开发联调平台与运行时接口）
                </Typography.Text>
              </div>
            </div>
            <Switch
              checked={allowLocalhost}
              onChange={setAllowLocalhost}
              checkedChildren="开启"
              unCheckedChildren="关闭"
            />
          </Space>

          <Divider style={{ margin: "4px 0" }} />

          <div>
            <Typography.Text strong>全局允许的 Origin 列表</Typography.Text>
            <Space.Compact style={{ width: "100%", marginTop: 8 }}>
              <Input
                value={inputVal}
                onChange={(e) => setInputVal(e.target.value)}
                onPressEnter={(e) => {
                  e.preventDefault();
                  handleAddOrigins(inputVal);
                }}
                placeholder="https://app.example.com（支持逗号/换行粘贴多个；仅超管支持单独填写 *）"
              />
              <Button icon={<PlusOutlined />} onClick={() => handleAddOrigins(inputVal)}>
                添加域名
              </Button>
            </Space.Compact>
            <Space size={[6, 6]} wrap style={{ marginTop: 8 }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                快捷添加本地常用：
              </Typography.Text>
              {COMMON_LOCAL_DEV_ORIGINS.map((origin) => (
                <Button
                  key={origin}
                  size="small"
                  type="dashed"
                  disabled={origins.includes(origin)}
                  onClick={() => handleAddOrigins(origin)}
                >
                  + {origin}
                </Button>
              ))}
            </Space>
          </div>

          <div>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              当前已生效列表（{origins.length}/{MAX_GLOBAL_CORS_ORIGINS}）
            </Typography.Text>
            <div style={{ marginTop: 8, minHeight: 32 }}>
              {origins.length === 0 ? (
                <Typography.Text type="secondary">
                  {allowLocalhost
                    ? "未指定具体域名，当前全局仅允许本地开发回环地址。"
                    : "全局列表为空（仅允许各应用独立配置的 CORS 域名）。"}
                </Typography.Text>
              ) : (
                <Space size={[6, 6]} wrap>
                  {origins.map((origin) => (
                    <Tag
                      key={origin}
                      closable
                      color={origin === "*" ? "orange" : "blue"}
                      onClose={(e) => {
                        e.preventDefault();
                        handleRemoveOrigin(origin);
                      }}
                    >
                      <code>{origin}</code>
                    </Tag>
                  ))}
                </Space>
              )}
            </div>
          </div>
        </Space>
      </Card>

      <Card title="协议头与来源信息">
        <Descriptions column={1} size="small" bordered>
          <Descriptions.Item label="配置来源">
            {data?.source === "database"
              ? `数据库覆盖 (${data.updated_at ? formatDateTime(data.updated_at) : "已保存"})`
              : "服务端环境变量 (.env)"}
          </Descriptions.Item>
          <Descriptions.Item label=".env 基线值 (SAAS_AGENT_CORS_ALLOW_ORIGINS)">
            {data?.env_origins && data.env_origins.length > 0 ? (
              <Space size={[4, 4]} wrap>
                {data.env_origins.map((origin) => (
                  <Tag key={origin}>
                    <code>{origin}</code>
                  </Tag>
                ))}
              </Space>
            ) : (
              <Typography.Text type="secondary">[]（未配置）</Typography.Text>
            )}
          </Descriptions.Item>
          <Descriptions.Item label="Allow-Credentials">
            <Tag color={hasWildcard ? "orange" : "green"}>
              {hasWildcard ? "false（通配符 * 下自动禁用）" : "true"}
            </Tag>
          </Descriptions.Item>
          <Descriptions.Item label="默认放行请求头 (Allow-Headers)">
            <Space size={[4, 4]} wrap>
              {allowedHeaders.map((h) => (
                <code key={h} style={{ marginRight: 4 }}>
                  {h}
                </code>
              ))}
            </Space>
          </Descriptions.Item>
          <Descriptions.Item label="默认暴露响应头 (Expose-Headers)">
            <Space size={[4, 4]} wrap>
              {exposedHeaders.map((h) => (
                <code key={h} style={{ marginRight: 4 }}>
                  {h}
                </code>
              ))}
            </Space>
          </Descriptions.Item>
        </Descriptions>
      </Card>
    </Space>
  );
}
