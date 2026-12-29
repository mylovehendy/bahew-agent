import { useState } from "react";
import {
  CloudUploadOutlined,
  EditOutlined,
  EyeOutlined,
  PlusOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCustom, useInvalidate } from "@refinedev/core";
import {
  Button,
  Card,
  Col,
  Form,
  Input,
  Modal,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
  theme,
} from "antd";
import { useNavigate } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime } from "../../lib/format";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  AgentPresetSummary,
  AgentRecord,
  ModelCatalogResponse,
} from "../../types/api";

function buildDefaultPresetParams(schema?: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const props =
    schema && typeof schema.properties === "object" && schema.properties
      ? (schema.properties as Record<string, Record<string, unknown>>)
      : {};
  for (const [key, def] of Object.entries(props)) {
    if (def && "default" in def) {
      out[key] = def.default;
    }
  }
  return out;
}

export function AgentList() {
  const { token } = theme.useToken();
  const session = useAuthSession();
  const navigate = useNavigate();
  const invalidate = useInvalidate();
  const [publishingId, setPublishingId] = useState<string | null>(null);
  const [presetModalOpen, setPresetModalOpen] = useState(false);
  const [selectedPreset, setSelectedPreset] = useState<AgentPresetSummary | null>(null);
  const [creatingPreset, setCreatingPreset] = useState(false);
  const [presetForm] = Form.useForm();

  const { tableProps } = useTable<AgentRecord>({
    resource: "agents",
    pagination: { pageSize: 10 },
  });

  const presetsQuery = useCustom<AgentPresetSummary[]>({
    url: "/v1/agents/presets",
    method: "get",
    queryOptions: { enabled: presetModalOpen && Boolean(session.activeApp?.id) },
  });

  const catalogQuery = useCustom<ModelCatalogResponse>({
    url: "/v1/models",
    method: "get",
    queryOptions: { enabled: presetModalOpen && Boolean(session.activeApp?.id) },
  });

  const presets = getCustomList(presetsQuery);
  const catalog = getCustomData(catalogQuery);

  const handlePublish = async (agentId: string) => {
    setPublishingId(agentId);
    try {
      const ver = await apiRequest<{ version: number }>(
        `/v1/agents/${encodeURIComponent(agentId)}/publish`,
        { method: "POST", plane: "app" },
      );
      message.success(`已发布不可变版本 v${ver.version}`);
      await invalidate({ resource: "agents", invalidates: ["list", "detail"] });
    } catch (err) {
      message.error(err instanceof Error ? err.message : "发布失败");
    } finally {
      setPublishingId(null);
    }
  };

  const handleSelectPreset = (preset: AgentPresetSummary) => {
    setSelectedPreset(preset);
    const defaultParams = buildDefaultPresetParams(preset.parameters_schema);
    presetForm.setFieldsValue({
      preset: preset.id,
      slug: `${preset.id.replace(/_/g, "-")}-v1`,
      name: preset.name,
      preset_params_json: JSON.stringify(defaultParams, null, 2),
      publish_status: "published",
    });
  };

  const handleCreateFromPreset = async (values: {
    preset: string;
    slug: string;
    name: string;
    model_provider?: string;
    model_name?: string;
    publish_status: "draft" | "published";
    preset_params_json?: string;
  }) => {
    let preset_params: Record<string, unknown> = {};
    try {
      preset_params = values.preset_params_json?.trim()
        ? (JSON.parse(values.preset_params_json) as Record<string, unknown>)
        : {};
    } catch {
      message.error("preset_params JSON 格式无效");
      return;
    }

    // Do NOT pass default template_type/system_instruction/enabled_tools/plugins/description
    // so the backend expands the preset blueprint fields cleanly.
    const body: Record<string, unknown> = {
      slug: values.slug.trim(),
      name: values.name.trim(),
      preset: values.preset,
      preset_params,
      publish_status: values.publish_status || "published",
    };
    if (values.model_provider?.trim()) {
      body.model_provider = values.model_provider.trim();
    }
    if (values.model_name?.trim()) {
      body.model_name = values.model_name.trim();
    }

    setCreatingPreset(true);
    try {
      const created = await apiRequest<AgentRecord>("/v1/agents", {
        method: "POST",
        plane: "app",
        json: body,
      });
      message.success(`已基于预设「${values.preset}」创建 Agent`);
      setPresetModalOpen(false);
      setSelectedPreset(null);
      presetForm.resetFields();
      await invalidate({ resource: "agents", invalidates: ["list"] });
      navigate(`/agents/show/${created.id}`);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "从预设创建失败");
    } finally {
      setCreatingPreset(false);
    }
  };

  return (
    <RequireActiveApp>
      <List
        title="Agent 智能体管理"
        headerButtons={
          <Space>
            <Button
              icon={<ThunderboltOutlined />}
              onClick={() => {
                setSelectedPreset(null);
                presetForm.resetFields();
                presetForm.setFieldsValue({
                  publish_status: "published",
                  preset_params_json: "{}",
                });
                setPresetModalOpen(true);
              }}
            >
              从预设蓝图创建
            </Button>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => navigate("/agents/create")}
            >
              新建 Agent
            </Button>
          </Space>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<AgentRecord>
            title="Agent 名称 / Slug"
            dataIndex="name"
            render={(name, record) => (
              <Space direction="vertical" size={0}>
                <a onClick={() => navigate(`/agents/show/${record.id}`)}>
                  <Typography.Text strong>{name}</Typography.Text>
                </a>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  <code>{record.slug}</code>
                </Typography.Text>
              </Space>
            )}
          />
          <Table.Column<AgentRecord>
            title="ADK 2.0 模版"
            dataIndex="template_type"
            render={(v: string) => <Tag color="geekblue">{v}</Tag>}
          />
          <Table.Column<AgentRecord>
            title="模型"
            render={(_, r) => (
              <code>
                {r.model_provider}/{r.model_name}
              </code>
            )}
          />
          <Table.Column<AgentRecord>
            title="发布状态 / 版本"
            render={(_, r) => (
              <Space size={6}>
                <StatusTag value={r.publish_status} />
                <Tag>v{r.version}</Tag>
                {r.published_version != null && (
                  <Tag color="green">已发布 v{r.published_version}</Tag>
                )}
              </Space>
            )}
          />
          <Table.Column<AgentRecord>
            title="长期记忆"
            dataIndex="memory_enabled"
            render={(v: boolean) => (v ? <Tag color="cyan">开启</Tag> : <Tag>关闭</Tag>)}
          />
          <Table.Column<AgentRecord>
            title="更新时间"
            dataIndex="updated_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<AgentRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<EyeOutlined />}
                  onClick={() => navigate(`/agents/show/${record.id}`)}
                >
                  详情
                </Button>
                <Button
                  size="small"
                  icon={<EditOutlined />}
                  onClick={() => navigate(`/agents/edit/${record.id}`)}
                >
                  编辑
                </Button>
                <Button
                  size="small"
                  icon={<CloudUploadOutlined />}
                  loading={publishingId === record.id}
                  onClick={() => void handlePublish(record.id)}
                >
                  发布
                </Button>
                <DeleteButton hideText size="small" recordItemId={record.id} />
              </Space>
            )}
          />
        </Table>
      </List>

      <Modal
        title="从预设蓝图创建 Agent (/v1/agents/presets)"
        open={presetModalOpen}
        onOk={() => presetForm.submit()}
        onCancel={() => setPresetModalOpen(false)}
        confirmLoading={creatingPreset}
        okButtonProps={{ disabled: !selectedPreset }}
        width={820}
      >
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <Row gutter={[12, 12]}>
            {presets.map((preset) => {
              const active = selectedPreset?.id === preset.id;
              return (
                <Col xs={24} md={12} key={preset.id}>
                  <Card
                    size="small"
                    hoverable
                    onClick={() => handleSelectPreset(preset)}
                    style={{
                      borderColor: active ? token.colorPrimary : token.colorBorderSecondary,
                      background: active ? token.colorPrimaryBg : token.colorBgContainer,
                      height: "100%",
                    }}
                  >
                    <Space direction="vertical" size={4} style={{ width: "100%" }}>
                      <Space wrap>
                        <Typography.Text strong>{preset.name}</Typography.Text>
                        <Tag color="blue">{preset.category}</Tag>
                        <Tag color="geekblue">{preset.template_type}</Tag>
                      </Space>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {preset.description}
                      </Typography.Text>
                    </Space>
                  </Card>
                </Col>
              );
            })}
          </Row>

          {selectedPreset && (
            <Form
              form={presetForm}
              layout="vertical"
              onFinish={(v) => void handleCreateFromPreset(v)}
            >
              <Form.Item name="preset" hidden>
                <Input />
              </Form.Item>
              <Row gutter={12}>
                <Col xs={24} md={8}>
                  <Form.Item name="slug" label="唯一标识 (slug)" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col xs={24} md={8}>
                  <Form.Item name="name" label="显示名称" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col xs={24} md={8}>
                  <Form.Item name="publish_status" label="初始状态">
                    <Select
                      options={[
                        { label: "published", value: "published" },
                        { label: "draft", value: "draft" },
                      ]}
                    />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={12}>
                <Col xs={24} md={12}>
                  <Form.Item name="model_provider" label="覆盖模型 Provider（可选）">
                    <Select
                      allowClear
                      showSearch
                      placeholder="留空使用应用默认"
                      options={(catalog?.providers || []).map((p) => ({
                        label: `${p.display_name} (${p.provider})`,
                        value: p.provider,
                      }))}
                    />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item name="model_name" label="覆盖模型名称（可选）">
                    <Input placeholder="留空使用应用默认" />
                  </Form.Item>
                </Col>
              </Row>
              <Form.Item
                name="preset_params_json"
                label="预设参数 (preset_params JSON)"
                extra={`支持字段: ${Object.keys(
                  ((selectedPreset.parameters_schema?.properties || {}) as Record<string, unknown>),
                ).join(", ") || "无"}`}
              >
                <Input.TextArea rows={5} style={{ fontFamily: "monospace" }} />
              </Form.Item>
            </Form>
          )}
        </Space>
      </Modal>
    </RequireActiveApp>
  );
}
