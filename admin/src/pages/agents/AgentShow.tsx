import { useState } from "react";
import {
  ArrowLeftOutlined,
  CloudUploadOutlined,
  EditOutlined,
  ExperimentOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { useCustom, useInvalidate, useOne } from "@refinedev/core";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Row,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { useNavigate, useParams } from "react-router";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { extractVisualConfigFromJson } from "../../lib/agentConfigHelpers";
import { formatDateTime } from "../../lib/format";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import type { AgentRecord, AgentVersionRecord } from "../../types/api";

const SAMPLE_EVAL_CASES = JSON.stringify(
  [
    {
      eval_id: "case_1",
      user_query: "你好，请简洁介绍一下你能做什么。",
      expected_response: "我可以回答问题并协助使用已配置的工具。",
      expected_tool_calls: [],
    },
  ],
  null,
  2,
);

const SAMPLE_PARAM_GRID = JSON.stringify(
  {
    temperature: [0.0, 0.2, 0.6],
  },
  null,
  2,
);

export function AgentShow() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const invalidate = useInvalidate();
  const [publishing, setPublishing] = useState(false);

  const [evalForm] = Form.useForm();
  const [evalRunning, setEvalRunning] = useState(false);
  const [evalResult, setEvalResult] = useState<Record<string, unknown> | null>(null);

  const [optForm] = Form.useForm();
  const [optRunning, setOptRunning] = useState(false);
  const [optResult, setOptResult] = useState<Record<string, unknown> | null>(null);

  const agentQuery = useOne<AgentRecord>({
    resource: "agents",
    id: id!,
    queryOptions: { enabled: Boolean(id) },
  });

  const versionsQuery = useCustom<AgentVersionRecord[]>({
    url: `/v1/agents/${id}/versions`,
    method: "get",
    queryOptions: { enabled: Boolean(id) },
  });

  const capabilitiesQuery = useCustom<Record<string, unknown>>({
    url: `/v1/agents/${id}/capabilities`,
    method: "get",
    queryOptions: { enabled: Boolean(id) },
  });

  const cardQuery = useCustom<Record<string, unknown>>({
    url: `/v1/agents/${id}/agent-card`,
    method: "get",
    queryOptions: { enabled: Boolean(id) },
  });

  const agent = agentQuery.result;
  const versions = getCustomList(versionsQuery);
  const capabilities = getCustomData(capabilitiesQuery);
  const agentCard = getCustomData(cardQuery);

  const handlePublish = async () => {
    if (!id) return;
    setPublishing(true);
    try {
      const ver = await apiRequest<AgentVersionRecord>(`/v1/agents/${id}/publish`, {
        method: "POST",
        plane: "app",
      });
      message.success(`已发布不可变版本快照 v${ver.version}`);
      await invalidate({ resource: "agents", invalidates: ["all"] });
      void versionsQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "发布失败");
    } finally {
      setPublishing(false);
    }
  };

  const handleEvaluate = async (values: {
    eval_set_id: string;
    num_runs: number;
    tool_trajectory_threshold: number;
    cases_json: string;
    metrics_json?: string;
  }) => {
    if (!id) return;
    let cases: unknown[];
    let metrics: unknown[] | undefined;
    try {
      const parsedCases = JSON.parse(values.cases_json);
      if (!Array.isArray(parsedCases) || parsedCases.length === 0) {
        throw new Error("cases 必须是非空 JSON 数组");
      }
      cases = parsedCases;
      if (values.metrics_json?.trim()) {
        const parsedMetrics = JSON.parse(values.metrics_json);
        if (!Array.isArray(parsedMetrics)) {
          throw new Error("metrics 必须是 JSON 数组");
        }
        metrics = parsedMetrics;
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "JSON 校验失败");
      return;
    }
    setEvalRunning(true);
    try {
      const res = await apiRequest<Record<string, unknown>>(
        `/v1/agents/${encodeURIComponent(id)}/evaluate`,
        {
          method: "POST",
          plane: "app",
          json: {
            eval_set_id: values.eval_set_id || "inline_eval_set",
            num_runs: values.num_runs || 1,
            tool_trajectory_threshold: values.tool_trajectory_threshold ?? 1.0,
            cases,
            ...(metrics ? { metrics } : {}),
          },
        },
      );
      setEvalResult(res);
      message.success("在线评测已完成");
    } catch (err) {
      message.error(err instanceof Error ? err.message : "评测执行失败");
    } finally {
      setEvalRunning(false);
    }
  };

  const handleOptimize = async (values: {
    optimizer_type: "grid_search" | "simple_prompt";
    eval_set_id: string;
    num_iterations: number;
    scheduler?: "exhaustive" | "successive_halving";
    cases_json: string;
    param_grid_json?: string;
  }) => {
    if (!id) return;
    let cases: unknown[];
    let param_grid: Record<string, unknown> | undefined;
    try {
      const parsedCases = JSON.parse(values.cases_json);
      if (!Array.isArray(parsedCases) || parsedCases.length === 0) {
        throw new Error("cases 必须是非空 JSON 数组");
      }
      cases = parsedCases;
      if (values.param_grid_json?.trim()) {
        param_grid = JSON.parse(values.param_grid_json) as Record<string, unknown>;
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "JSON 校验失败");
      return;
    }
    setOptRunning(true);
    try {
      const res = await apiRequest<Record<string, unknown>>(
        `/v1/agents/${encodeURIComponent(id)}/optimize`,
        {
          method: "POST",
          plane: "app",
          json: {
            optimizer_type: values.optimizer_type,
            eval_set_id: values.eval_set_id || "opt_eval_set",
            num_iterations: values.num_iterations || 3,
            scheduler: values.scheduler || undefined,
            cases,
            ...(param_grid ? { param_grid } : {}),
          },
        },
      );
      setOptResult(res);
      message.success("自动优化任务已完成");
    } catch (err) {
      message.error(err instanceof Error ? err.message : "优化执行失败");
    } finally {
      setOptRunning(false);
    }
  };

  return (
    <RequireActiveApp>
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Row justify="space-between" align="middle">
          <Space>
            <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/agents")}>
              返回列表
            </Button>
            <Typography.Title level={4} style={{ margin: 0 }}>
              {agent?.name || "Agent 详情"}
            </Typography.Title>
            {agent && <StatusTag value={agent.publish_status} />}
          </Space>
          <Space>
            <Button
              icon={<CloudUploadOutlined />}
              loading={publishing}
              onClick={() => void handlePublish()}
            >
              发布新版本
            </Button>
            <Button
              type="primary"
              icon={<EditOutlined />}
              onClick={() => navigate(`/agents/edit/${id}`)}
            >
              编辑配置
            </Button>
          </Space>
        </Row>

        <Card loading={agentQuery.query.isLoading}>
          {agent && (
            <Descriptions bordered size="small" column={{ xs: 1, md: 2 }}>
              <Descriptions.Item label="Agent ID">
                <code>{agent.id}</code>
              </Descriptions.Item>
              <Descriptions.Item label="Slug">
                <code>{agent.slug}</code>
              </Descriptions.Item>
              <Descriptions.Item label="模版类型">
                <Tag color="geekblue">{agent.template_type}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="模型">
                <code>
                  {agent.model_provider}/{agent.model_name}
                </code>{" "}
                (temp={agent.temperature})
              </Descriptions.Item>
              <Descriptions.Item label="版本">
                当前 v{agent.version} / 已发布 {agent.published_version ?? "-"}
              </Descriptions.Item>
              <Descriptions.Item label="长期记忆">
                {agent.memory_enabled ? "已开启" : "已关闭"}
              </Descriptions.Item>
              <Descriptions.Item label="启用工具" span={2}>
                <Space wrap>
                  {(agent.enabled_tools || []).length === 0
                    ? "-"
                    : agent.enabled_tools.map((t) => <Tag key={t}>{t}</Tag>)}
                </Space>
              </Descriptions.Item>
              {(() => {
                const cfg = (agent.config || {}) as Record<string, unknown>;
                const visual = extractVisualConfigFromJson(JSON.stringify(cfg));
                const rawProviderTools = Array.isArray(cfg.provider_tools)
                  ? cfg.provider_tools
                  : [];
                const reasoningBits = [
                  visual.reasoning_effort ? `effort=${visual.reasoning_effort}` : "",
                  visual.reasoning_summary ? `summary=${visual.reasoning_summary}` : "",
                  visual.tool_turn_reasoning_effort
                    ? `tool_effort=${visual.tool_turn_reasoning_effort}`
                    : "",
                  visual.max_tokens !== null ? `max_tokens=${visual.max_tokens}` : "",
                  visual.service_tier ? `tier=${visual.service_tier}` : "",
                ].filter(Boolean);
                const switchTags = [
                  visual.a2ui_enabled
                    ? `A2UI${visual.a2ui_mode ? ` (${visual.a2ui_mode})` : ""}`
                    : "",
                  visual.reasoning_supported ? "Reasoning" : "",
                  visual.artifacts_enabled ? "Artifacts" : "",
                  visual.compaction_enabled
                    ? `会话压缩${visual.compaction_interval ? ` (${visual.compaction_interval})` : ""}`
                    : "",
                  visual.agent_mode ? `mode=${visual.agent_mode}` : "",
                ].filter(Boolean);
                return (
                  <>
                    <Descriptions.Item label="Provider 原生工具" span={2}>
                      {rawProviderTools.length === 0 ? (
                        "-"
                      ) : (
                        <Space wrap>
                          {rawProviderTools.map((entry, idx) => {
                            if (typeof entry === "string") {
                              return (
                                <Tag key={`${entry}-${idx}`} color="cyan">
                                  {entry}
                                </Tag>
                              );
                            }
                            const obj = (entry || {}) as Record<string, unknown>;
                            const label = [
                              String(obj.type || "custom"),
                              obj.search_context_size
                                ? `depth=${String(obj.search_context_size)}`
                                : "",
                            ]
                              .filter(Boolean)
                              .join(" · ");
                            return (
                              <Tag key={`${label}-${idx}`} color="cyan">
                                {label}
                              </Tag>
                            );
                          })}
                        </Space>
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="模型推理参数">
                      {reasoningBits.length === 0 ? (
                        "-"
                      ) : (
                        <Space wrap size={4}>
                          {reasoningBits.map((b) => (
                            <Tag key={b}>{b}</Tag>
                          ))}
                        </Space>
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="高级开关">
                      {switchTags.length === 0 ? (
                        "-"
                      ) : (
                        <Space wrap size={4}>
                          {switchTags.map((s) => (
                            <Tag key={s} color="purple">
                              {s}
                            </Tag>
                          ))}
                        </Space>
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="绑定知识库 / 已注册工具" span={2}>
                      <Space wrap size={4}>
                        {visual.knowledge_base_ids.length === 0 &&
                        visual.registered_tool_slugs.length === 0 ? (
                          "-"
                        ) : (
                          <>
                            {visual.knowledge_base_ids.map((kbId) => (
                              <Tag key={`kb-${kbId}`} color="blue">
                                KB: {kbId}
                              </Tag>
                            ))}
                            {visual.registered_tool_slugs.map((slug) => (
                              <Tag key={`tool-${slug}`} color="green">
                                Tool: {slug}
                              </Tag>
                            ))}
                          </>
                        )}
                      </Space>
                    </Descriptions.Item>
                  </>
                );
              })()}
              <Descriptions.Item label="System Instruction" span={2}>
                <pre style={{ margin: 0, whiteSpace: "pre-wrap", fontFamily: "inherit" }}>
                  {agent.system_instruction}
                </pre>
              </Descriptions.Item>
            </Descriptions>
          )}
        </Card>

        <Card>
          <Tabs
            items={[
              {
                key: "versions",
                label: `发布版本历史 (${versions.length})`,
                children: (
                  <Table
                    size="small"
                    rowKey="id"
                    loading={versionsQuery.query.isLoading}
                    dataSource={versions}
                    columns={[
                      {
                        title: "版本号",
                        dataIndex: "version",
                        render: (v: number) => <Tag color="green">v{v}</Tag>,
                      },
                      {
                        title: "发布时间",
                        dataIndex: "created_at",
                        render: (v: string) => formatDateTime(v),
                      },
                      {
                        title: "快照",
                        dataIndex: "snapshot",
                        render: (snap: Record<string, unknown>) => (
                          <pre style={{ margin: 0, maxHeight: 160, overflow: "auto", fontSize: 12 }}>
                            {JSON.stringify(snap, null, 2)}
                          </pre>
                        ),
                      },
                    ]}
                  />
                ),
              },
              {
                key: "capabilities",
                label: "运行时能力 (/capabilities)",
                children: (
                  <pre style={{ margin: 0, maxHeight: 420, overflow: "auto" }}>
                    {JSON.stringify(capabilities || {}, null, 2)}
                  </pre>
                ),
              },
              {
                key: "agent-card",
                label: "A2A Agent Card",
                children: (
                  <pre style={{ margin: 0, maxHeight: 420, overflow: "auto" }}>
                    {JSON.stringify(agentCard || {}, null, 2)}
                  </pre>
                ),
              },
              {
                key: "raw-config",
                label: "完整 Config / MCP / Skills JSON",
                children: (
                  <Row gutter={16}>
                    <Col xs={24} md={12}>
                      <Typography.Text strong>config</Typography.Text>
                      <pre style={{ marginTop: 8, maxHeight: 360, overflow: "auto" }}>
                        {JSON.stringify(agent?.config || {}, null, 2)}
                      </pre>
                    </Col>
                    <Col xs={24} md={12}>
                      <Typography.Text strong>mcp_servers / skills / plugins</Typography.Text>
                      <pre style={{ marginTop: 8, maxHeight: 360, overflow: "auto" }}>
                        {JSON.stringify(
                          {
                            mcp_servers: agent?.mcp_servers || [],
                            skills: agent?.skills || [],
                            plugins: agent?.plugins || [],
                          },
                          null,
                          2,
                        )}
                      </pre>
                    </Col>
                  </Row>
                ),
              },
              {
                key: "evaluate",
                label: (
                  <span>
                    <ExperimentOutlined /> 在线评测 (/evaluate)
                  </span>
                ),
                children: (
                  <Space direction="vertical" style={{ width: "100%" }} size={16}>
                    <Form
                      form={evalForm}
                      layout="vertical"
                      initialValues={{
                        eval_set_id: "inline_eval_set",
                        num_runs: 1,
                        tool_trajectory_threshold: 1.0,
                        cases_json: SAMPLE_EVAL_CASES,
                      }}
                      onFinish={(v) => void handleEvaluate(v)}
                    >
                      <Row gutter={12}>
                        <Col xs={24} md={8}>
                          <Form.Item name="eval_set_id" label="Eval Set ID">
                            <Input />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={4}>
                          <Form.Item name="num_runs" label="运行轮数">
                            <InputNumber min={1} max={10} style={{ width: "100%" }} />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={6}>
                          <Form.Item
                            name="tool_trajectory_threshold"
                            label="工具轨迹阈值 (0–1)"
                          >
                            <InputNumber
                              min={0}
                              max={1}
                              step={0.1}
                              style={{ width: "100%" }}
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={6} style={{ display: "flex", alignItems: "center" }}>
                          <Button
                            onClick={() =>
                              evalForm.setFieldValue("cases_json", SAMPLE_EVAL_CASES)
                            }
                          >
                            填入示例用例
                          </Button>
                        </Col>
                      </Row>
                      <Form.Item
                        name="cases_json"
                        label="评测用例 (cases JSON Array)"
                        rules={[{ required: true }]}
                      >
                        <Input.TextArea rows={7} style={{ fontFamily: "monospace" }} />
                      </Form.Item>
                      <Form.Item name="metrics_json" label="自定义指标 (metrics JSON Array，可选)">
                        <Input.TextArea rows={3} style={{ fontFamily: "monospace" }} />
                      </Form.Item>
                      <Button
                        type="primary"
                        htmlType="submit"
                        icon={<ExperimentOutlined />}
                        loading={evalRunning}
                      >
                        运行在线评测
                      </Button>
                    </Form>

                    {evalResult && (
                      <Card size="small" title="评测结果">
                        <Alert
                          type="success"
                          showIcon
                          style={{ marginBottom: 12 }}
                          message="ADK LocalEvalService 评测完成"
                        />
                        <pre style={{ margin: 0, maxHeight: 420, overflow: "auto", fontSize: 12 }}>
                          {JSON.stringify(evalResult, null, 2)}
                        </pre>
                      </Card>
                    )}
                  </Space>
                ),
              },
              {
                key: "optimize",
                label: (
                  <span>
                    <ThunderboltOutlined /> 自动优化 (/optimize)
                  </span>
                ),
                children: (
                  <Space direction="vertical" style={{ width: "100%" }} size={16}>
                    <Form
                      form={optForm}
                      layout="vertical"
                      initialValues={{
                        optimizer_type: "grid_search",
                        eval_set_id: "opt_eval_set",
                        num_iterations: 3,
                        scheduler: "exhaustive",
                        cases_json: SAMPLE_EVAL_CASES,
                        param_grid_json: SAMPLE_PARAM_GRID,
                      }}
                      onFinish={(v) => void handleOptimize(v)}
                    >
                      <Row gutter={12}>
                        <Col xs={24} md={6}>
                          <Form.Item name="optimizer_type" label="优化器类型">
                            <Select
                              options={[
                                { label: "grid_search（网格搜索）", value: "grid_search" },
                                { label: "simple_prompt（提示词优化）", value: "simple_prompt" },
                              ]}
                            />
                          </Form.Item>
                        </Col>
                        <Col xs={24} md={6}>
                          <Form.Item name="eval_set_id" label="Eval Set ID">
                            <Input />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={4}>
                          <Form.Item name="num_iterations" label="迭代次数">
                            <InputNumber min={1} max={20} style={{ width: "100%" }} />
                          </Form.Item>
                        </Col>
                        <Col xs={12} md={8}>
                          <Form.Item name="scheduler" label="调度策略">
                            <Select
                              allowClear
                              options={[
                                { label: "exhaustive", value: "exhaustive" },
                                { label: "successive_halving", value: "successive_halving" },
                              ]}
                            />
                          </Form.Item>
                        </Col>
                      </Row>
                      <Form.Item
                        name="param_grid_json"
                        label="参数网格 (param_grid JSON，grid_search 模式可选)"
                      >
                        <Input.TextArea rows={4} style={{ fontFamily: "monospace" }} />
                      </Form.Item>
                      <Form.Item
                        name="cases_json"
                        label="评测用例 (cases JSON Array)"
                        rules={[{ required: true }]}
                      >
                        <Input.TextArea rows={6} style={{ fontFamily: "monospace" }} />
                      </Form.Item>
                      <Button
                        type="primary"
                        htmlType="submit"
                        icon={<ThunderboltOutlined />}
                        loading={optRunning}
                      >
                        启动优化
                      </Button>
                    </Form>

                    {optResult && (
                      <Card size="small" title="优化结果">
                        <pre style={{ margin: 0, maxHeight: 420, overflow: "auto", fontSize: 12 }}>
                          {JSON.stringify(optResult, null, 2)}
                        </pre>
                      </Card>
                    )}
                  </Space>
                ),
              },
              {
                key: "full-config",
                label: "完整配置",
                children: (
                  <Space direction="vertical" style={{ width: "100%" }} size={12}>
                    <Card size="small" title="config">
                      <pre style={{ margin: 0, maxHeight: 360, overflow: "auto", fontSize: 12 }}>
                        {JSON.stringify(agent?.config || {}, null, 2)}
                      </pre>
                    </Card>
                    <Card size="small" title="mcp_servers">
                      <pre style={{ margin: 0, maxHeight: 240, overflow: "auto", fontSize: 12 }}>
                        {JSON.stringify(agent?.mcp_servers || [], null, 2)}
                      </pre>
                    </Card>
                    <Card size="small" title="skills">
                      <pre style={{ margin: 0, maxHeight: 240, overflow: "auto", fontSize: 12 }}>
                        {JSON.stringify(agent?.skills || [], null, 2)}
                      </pre>
                    </Card>
                    <Card size="small" title="plugins">
                      <pre style={{ margin: 0, maxHeight: 240, overflow: "auto", fontSize: 12 }}>
                        {JSON.stringify(agent?.plugins || [], null, 2)}
                      </pre>
                    </Card>
                  </Space>
                ),
              },
            ]}
          />
        </Card>
      </Space>
    </RequireActiveApp>
  );
}
