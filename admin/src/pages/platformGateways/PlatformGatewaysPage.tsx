import { useEffect, useMemo, useState } from "react";
import {
  ApiOutlined,
  ArrowRightOutlined,
  AudioOutlined,
  CheckCircleFilled,
  CloudServerOutlined,
  CopyOutlined,
  DatabaseOutlined,
  DeleteOutlined,
  ExclamationCircleFilled,
  PictureOutlined,
  PlusOutlined,
  QuestionCircleOutlined,
  ReloadOutlined,
  SaveOutlined,
  SearchOutlined,
  SettingOutlined,
  ThunderboltOutlined,
  UndoOutlined,
  VideoCameraOutlined,
} from "@ant-design/icons";
import { useCustom } from "@refinedev/core";
import {
  Alert,
  AutoComplete,
  Badge,
  Button,
  Card,
  Col,
  Collapse,
  Divider,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Popover,
  Row,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Tag,
  Tooltip,
  Typography,
  message,
  theme,
} from "antd";
import { useNavigate } from "react-router";
import { hasPlatformAdminAccess } from "../../lib/adminAccess";
import { apiRequest } from "../../lib/apiClient";
import { formatDateTime } from "../../lib/format";
import {
  CATEGORY_LABELS,
  DEFAULT_GATEWAY_ENDPOINTS,
  EMBEDDING_PROVIDER_OPTIONS,
  LLM_PROVIDER_OPTIONS,
  PROVIDER_SUGGESTED_MODELS,
  REASONING_EFFORT_OPTIONS,
  REASONING_SUMMARY_OPTIONS,
  buildApimartWebhookCallbackUrl,
  buildGatewayGroupsWithFallback,
  buildGroupDraftFromSnapshot,
  buildPaymentWebhookUrl,
  buildProbePayloadForGroup,
  checkDefaultProviderReadiness,
  computeGatewayPatch,
  evaluateGatewayGroupStatus,
  findGroupIdForProvider,
  mergeSnapshotIntoDraft,
  type GatewayGroupDefinition,
  type GatewayGroupStatus,
} from "../../lib/platformGatewayHelpers";
import { getCustomData, getCustomList } from "../../lib/refineHelpers";
import { useAuthSession } from "../../lib/useAuthSession";
import type {
  LlmGatewayHealthItem,
  LlmGatewayHealthResponse,
  MediaFallbackGatewayDraft,
  MediaFallbackGatewayItem,
  MediaGatewayHealthItem,
  MediaGatewayHealthResponse,
  MediaModelRecord,
  PlatformGatewayProbeResponse,
  PlatformGatewaySettingItem,
  PlatformGatewaySettingsResponse,
} from "../../types/api";

function getGroupIcon(group: GatewayGroupDefinition) {
  if (group.category === "payment") return <SettingOutlined />;
  if (group.id === "media_image") return <PictureOutlined />;
  if (group.id === "media_video") return <VideoCameraOutlined />;
  if (group.category === "embedding") return <DatabaseOutlined />;
  if (group.id === "sandbox_e2b") return <CloudServerOutlined />;
  if (group.category === "speech_sandbox") return <AudioOutlined />;
  return <ApiOutlined />;
}

function getSourceTagColor(source: PlatformGatewaySettingItem["source"] | GatewayGroupStatus["source"]) {
  if (source === "database") return "blue";
  return "default";
}

function getSourceText(source: PlatformGatewaySettingItem["source"] | GatewayGroupStatus["source"]) {
  if (source === "database") return "后台已配置";
  return "系统默认";
}

function getDefaultLlmProviderForGroup(groupId: string): string | null {
  if (groupId === "llm_openai") return "openai_native";
  if (groupId === "llm_gemini") return "gemini";
  if (groupId === "llm_anthropic") return "anthropic_native";
  if (groupId === "llm_deepseek") return "deepseek";
  return null;
}

function copyText(text: string, label: string) {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    void navigator.clipboard.writeText(text).then(
      () => message.success(`已复制${label}`),
      () => message.error("复制失败，请手动选中复制"),
    );
    return;
  }
  message.info(text);
}

export function PlatformGatewaysPage() {
  const { token } = theme.useToken();
  const session = useAuthSession();
  const navigate = useNavigate();
  const hasAdminAccess = hasPlatformAdminAccess(session);

  // Filters & view state
  const [selectedCategory, setSelectedCategory] = useState<string>("all");
  const [statusFilter, setStatusFilter] = useState<"all" | "configured" | "unconfigured">("all");
  const [searchKeyword, setSearchKeyword] = useState<string>("");

  // Drawer & explicit draft state (isolated per group, never overwrites unmounted fields)
  const [activeGroupId, setActiveGroupId] = useState<string | null>(null);
  const [draft, setDraft] = useState<Record<string, unknown>>({});
  const [syncGlobalMediaBindings, setSyncGlobalMediaBindings] = useState(true);
  const [modelFilterText, setModelFilterText] = useState("");
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});

  // Async operation state
  const [saving, setSaving] = useState(false);
  const [probingAll, setProbingAll] = useState(false);
  const [probingTarget, setProbingTarget] = useState<string | null>(null);
  const [busyFieldKey, setBusyFieldKey] = useState<string | null>(null);
  const [resettingChannelId, setResettingChannelId] = useState<string | null>(null);
  const [fallbackModelMapDrafts, setFallbackModelMapDrafts] = useState<
    Record<string, { logicKey: string; upstreamKey: string }>
  >({});
  const [probeResults, setProbeResults] = useState<
    Record<string, PlatformGatewayProbeResponse>
  >({});
  const [fallbackProbeResults, setFallbackProbeResults] = useState<
    Record<string, PlatformGatewayProbeResponse>
  >({});

  const settingsQuery = useCustom<PlatformGatewaySettingsResponse>({
    url: "/v1/platform/admin/gateways",
    method: "get",
    queryOptions: { enabled: hasAdminAccess },
  });

  const mediaModelsQuery = useCustom<MediaModelRecord[]>({
    url: "/v1/platform/media/models",
    method: "get",
    queryOptions: { enabled: hasAdminAccess },
  });

  const mediaHealthQuery = useCustom<MediaGatewayHealthResponse>({
    url: "/v1/platform/admin/gateways/media-health",
    method: "get",
    queryOptions: { enabled: hasAdminAccess },
  });

  const llmHealthQuery = useCustom<LlmGatewayHealthResponse>({
    url: "/v1/platform/admin/gateways/llm-health",
    method: "get",
    queryOptions: { enabled: hasAdminAccess },
  });

  const snapshot = getCustomData(settingsQuery);
  const mediaModels = getCustomList(mediaModelsQuery);
  const mediaHealth = getCustomData(mediaHealthQuery);
  const llmHealth = getCustomData(llmHealthQuery);

  const healthByChannelId = useMemo(() => {
    const map: Record<string, MediaGatewayHealthItem | LlmGatewayHealthItem> = {};
    for (const h of mediaHealth?.items ?? []) {
      map[h.channel_id] = h;
    }
    for (const h of llmHealth?.items ?? []) {
      map[h.channel_id] = h;
    }
    return map;
  }, [mediaHealth?.items, llmHealth?.items]);

  const itemsByKey = useMemo(() => {
    const map: Record<string, PlatformGatewaySettingItem> = {};
    for (const item of snapshot?.items ?? []) {
      map[item.key] = item;
    }
    return map;
  }, [snapshot?.items]);

  const groups = useMemo(
    () => buildGatewayGroupsWithFallback(snapshot?.items ?? []),
    [snapshot?.items],
  );

  const groupsById = useMemo(() => {
    const map: Record<string, GatewayGroupDefinition> = {};
    for (const g of groups) {
      map[g.id] = g;
    }
    return map;
  }, [groups]);

  const activeGroup = activeGroupId ? groupsById[activeGroupId] ?? null : null;

  const groupStatuses = useMemo(() => {
    const map: Record<string, GatewayGroupStatus> = {};
    for (const g of groups) {
      map[g.id] = evaluateGatewayGroupStatus(g, itemsByKey);
    }
    return map;
  }, [groups, itemsByKey]);

  const activePatch = useMemo(() => {
    if (!activeGroup) {
      return { values: {}, changedKeys: [] as string[] };
    }
    return computeGatewayPatch(itemsByKey, draft, activeGroup.keys);
  }, [activeGroup, draft, itemsByKey]);

  const dirtyKeySet = useMemo(
    () => new Set(activePatch.changedKeys),
    [activePatch.changedKeys],
  );

  const isDrawerDirty = activePatch.changedKeys.length > 0;

  // Keep non-dirty draft fields synced whenever snapshot refreshes
  useEffect(() => {
    if (!activeGroup || !snapshot?.items) return;
    setDraft((prev) => {
      if (Object.keys(prev).length === 0) {
        return buildGroupDraftFromSnapshot(activeGroup, itemsByKey);
      }
      return mergeSnapshotIntoDraft(prev, dirtyKeySet, itemsByKey, []);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshot?.version, activeGroup?.id]);

  // Overview derived stats
  const summaryStats = useMemo(() => {
    const defaultProvider = String(itemsByKey["default_model_provider"]?.value ?? "").trim();
    const defaultModel = String(itemsByKey["default_model_name"]?.value ?? "").trim();
    const llmReadiness = checkDefaultProviderReadiness(defaultProvider, itemsByKey);

    const defaultImageModel = String(itemsByKey["default_image_model"]?.value ?? "").trim();
    const defaultVideoModel = String(itemsByKey["default_video_model"]?.value ?? "").trim();
    const imageReady = Boolean(itemsByKey["image_gateway_api_key"]?.is_configured);
    const videoReady = Boolean(itemsByKey["video_gateway_api_key"]?.is_configured);

    const embProvider = String(itemsByKey["embedding_provider"]?.value ?? "local").trim();
    const embModel = String(itemsByKey["embedding_model"]?.value ?? "").trim();
    const embStatus = groupStatuses["embedding_main"];

    const gatewayGroups = groups.filter((g) => !g.isPolicyCard);
    const configuredCount = gatewayGroups.filter((g) => groupStatuses[g.id]?.configured).length;
    const dbOverrideCount = (snapshot?.items ?? []).filter((i) => i.source === "database").length;
    const defaultCount = (snapshot?.items ?? []).length - dbOverrideCount;

    return {
      defaultProvider,
      defaultModel,
      llmReadiness,
      defaultImageModel,
      defaultVideoModel,
      imageReady,
      videoReady,
      embProvider,
      embModel,
      embStatus,
      configuredCount,
      totalGatewayCount: gatewayGroups.length,
      dbOverrideCount,
      defaultCount,
    };
  }, [groups, groupStatuses, itemsByKey, snapshot?.items]);

  const categoryCounts = useMemo(() => {
    const counts: Record<string, { configured: number; total: number }> = {
      all: { configured: 0, total: 0 },
    };
    for (const g of groups) {
      counts.all.total += 1;
      if (groupStatuses[g.id]?.configured) counts.all.configured += 1;
      if (!counts[g.category]) {
        counts[g.category] = { configured: 0, total: 0 };
      }
      counts[g.category].total += 1;
      if (groupStatuses[g.id]?.configured) counts[g.category].configured += 1;
    }
    return counts;
  }, [groups, groupStatuses]);

  const filteredGroups = useMemo(() => {
    const kw = searchKeyword.trim().toLowerCase();
    return groups.filter((g) => {
      if (selectedCategory !== "all" && g.category !== selectedCategory) {
        return false;
      }
      const st = groupStatuses[g.id];
      if (statusFilter === "configured" && !st?.configured) return false;
      if (statusFilter === "unconfigured" && st?.configured) return false;
      if (kw) {
        const hay = [
          g.title,
          g.subtitle,
          g.id,
          ...g.keys,
          ...g.keys.map((k) => {
            const it = itemsByKey[k];
            return it ? `${it.label} ${k} ${it.is_secret ? "" : String(it.value ?? "")}` : "";
          }),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }, [groups, groupStatuses, itemsByKey, searchKeyword, selectedCategory, statusFilter]);

  if (!hasAdminAccess) {
    return (
      <Card title="平台内置网关配置">
        <Alert
          type="warning"
          showIcon
          message="无权限访问"
          description="该栏目仅限平台超级管理员访问。"
        />
      </Card>
    );
  }

  const refetchSnapshot = async () => {
    const result = await settingsQuery.query.refetch();
    void mediaHealthQuery.query.refetch();
    void llmHealthQuery.query.refetch();
    return result.data?.data as PlatformGatewaySettingsResponse | undefined;
  };

  const handleResetLlmHealth = async (channelId?: string) => {
    setResettingChannelId(channelId || "__all_llm__");
    try {
      const res = await apiRequest<LlmGatewayHealthResponse>(
        "/v1/platform/admin/gateways/llm-health/reset",
        {
          method: "POST",
          plane: "platform_admin",
          json: channelId ? { channel_id: channelId } : {},
        },
      );
      message.success(
        channelId
          ? "已重置该语言模型网关熔断冷却状态"
          : `已重置全部语言模型网关熔断状态（清除 ${res.cleared_count ?? 0} 条）`,
      );
      void llmHealthQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "重置熔断失败");
    } finally {
      setResettingChannelId(null);
    }
  };

  const handleResetMediaHealth = async (channelId?: string) => {
    setResettingChannelId(channelId || "__all__");
    try {
      const res = await apiRequest<MediaGatewayHealthResponse>(
        "/v1/platform/admin/gateways/media-health/reset",
        {
          method: "POST",
          plane: "platform_admin",
          json: channelId ? { channel_id: channelId } : {},
        },
      );
      message.success(
        channelId
          ? "已重置该网关熔断冷却状态"
          : `已重置全部媒体网关熔断状态（清除 ${res.cleared_count ?? 0} 条）`,
      );
      void mediaHealthQuery.query.refetch();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "重置熔断失败");
    } finally {
      setResettingChannelId(null);
    }
  };

  const handleProbeFallback = async (
    target: "image_gateway" | "video_gateway" | "openai" | "gemini" | "anthropic" | "deepseek",
    entry: MediaFallbackGatewayDraft,
    requireApiBase: boolean,
  ) => {
    if (requireApiBase && !entry.api_base?.trim()) {
      message.warning("请先填写备用网关 Base URL");
      return;
    }
    const probeKey = `${target}:${entry.id}`;
    setProbingTarget(probeKey);
    try {
      const payload: Record<string, unknown> = { target };
      if (entry.api_base?.trim()) {
        payload.api_base = entry.api_base.trim().replace(/\/+$/, "");
      }
      if (entry.has_api_key) {
        payload.fallback_id = entry.id;
      }
      if (entry.api_key?.trim()) {
        payload.api_key = entry.api_key.trim();
      }
      const res = await apiRequest<PlatformGatewayProbeResponse>(
        "/v1/platform/admin/gateways/probe",
        {
          method: "POST",
          plane: "platform_admin",
          json: payload,
        },
      );
      setFallbackProbeResults((prev) => ({ ...prev, [probeKey]: res }));
      if (res.ok) {
        message.success(
          `备用网关「${entry.name || entry.id}」连通正常（${res.latency_ms}ms，发现 ${res.discovered_models.length} 个模型）`,
        );
      } else {
        message.error(
          `备用网关「${entry.name || entry.id}」探测失败：${res.error || res.error_type || `HTTP ${res.status_code ?? "-"}`}`,
        );
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "探测失败");
    } finally {
      setProbingTarget(null);
    }
  };

  const toItemsMap = (snap?: PlatformGatewaySettingsResponse) => {
    const map: Record<string, PlatformGatewaySettingItem> = {};
    for (const item of snap?.items ?? []) {
      map[item.key] = item;
    }
    return map;
  };

  const openGroupDrawer = (
    groupId: string,
    prefill?: Record<string, unknown>,
    forceDiscard = false,
  ) => {
    const targetGroup = groupsById[groupId];
    if (!targetGroup) return;

    const doOpen = () => {
      const nextDraft = buildGroupDraftFromSnapshot(targetGroup, itemsByKey);
      if (prefill) {
        Object.assign(nextDraft, prefill);
      }
      setActiveGroupId(groupId);
      setDraft(nextDraft);
      setFieldErrors({});
      setModelFilterText("");
      setSyncGlobalMediaBindings(true);
    };

    if (activeGroupId && activeGroupId !== groupId && isDrawerDirty && !forceDiscard) {
      Modal.confirm({
        title: "存在未保存的修改",
        content: `当前「${activeGroup?.title ?? ""}」有 ${activePatch.changedKeys.length} 项改动未保存，确定放弃并切换到「${targetGroup.title}」吗？`,
        okText: "放弃并切换",
        cancelText: "继续编辑",
        okButtonProps: { danger: true },
        onOk: doOpen,
      });
      return;
    }

    doOpen();
  };

  const closeDrawer = () => {
    if (isDrawerDirty) {
      Modal.confirm({
        title: "放弃未保存的修改？",
        content: `当前有 ${activePatch.changedKeys.length} 项修改尚未保存，关闭后将丢失。`,
        okText: "放弃修改",
        cancelText: "继续编辑",
        okButtonProps: { danger: true },
        onOk: () => {
          setActiveGroupId(null);
          setDraft({});
          setFieldErrors({});
          setModelFilterText("");
        },
      });
      return;
    }
    setActiveGroupId(null);
    setDraft({});
    setFieldErrors({});
    setModelFilterText("");
  };

  const handleFieldChange = (key: string, value: unknown) => {
    setDraft((prev) => ({ ...prev, [key]: value }));
    if (fieldErrors[key]) {
      setFieldErrors((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  };

  const validateDraft = (group: GatewayGroupDefinition) => {
    const errors: Record<string, string> = {};
    for (const key of group.keys) {
      const item = itemsByKey[key];
      if (!item) continue;
      if (item.value_type === "gateway_endpoint_list") {
        const list = Array.isArray(draft[key]) ? (draft[key] as MediaFallbackGatewayDraft[]) : [];
        const seenIds = new Set<string>();
        for (let i = 0; i < list.length; i += 1) {
          const entry = list[i];
          const label = entry.name?.trim() || entry.id || `备用网关 #${i + 1}`;
          if (!entry.id || seenIds.has(entry.id)) {
            errors[key] = `备用网关 ID 重复或为空：${label}`;
            break;
          }
          seenIds.add(entry.id);
          const base = (entry.api_base || "").trim();
          const isMediaFb =
            key === "image_gateway_fallbacks" || key === "video_gateway_fallbacks";
          if (isMediaFb && (!base || !/^https?:\/\/.+/i.test(base))) {
            errors[key] = `备用网关「${label}」需要有效的 http(s):// Base URL`;
            break;
          }
          if (!isMediaFb && base && !/^https?:\/\/.+/i.test(base)) {
            errors[key] = `备用网关「${label}」Base URL 必须以 http:// 或 https:// 开头`;
            break;
          }
          if (!entry.has_api_key && !(entry.api_key || "").trim()) {
            errors[key] = `新增备用网关「${label}」必须填写 API Key`;
            break;
          }
          if (entry.adapter_config_text && entry.adapter_config_text.trim()) {
            try {
              const parsed = JSON.parse(entry.adapter_config_text);
              if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
                errors[key] = `备用网关「${label}」的 adapter_config 必须是 JSON 对象`;
                break;
              }
            } catch {
              errors[key] = `备用网关「${label}」的 adapter_config JSON 格式无效`;
              break;
            }
          }
        }
        continue;
      }
      if (item.is_secret) continue;
      const raw = draft[key];
      if (item.required) {
        const strVal = typeof raw === "string" ? raw.trim() : raw == null ? "" : String(raw).trim();
        if (!strVal) {
          errors[key] = `${item.label}不能为空`;
        }
      }
      if (item.value_type === "url" && typeof raw === "string" && raw.trim()) {
        const trimmed = raw.trim();
        if (!/^https?:\/\/.+/i.test(trimmed) && !/^wss?:\/\/.+/i.test(trimmed)) {
          errors[key] = "请输入有效的 http(s):// 或 ws(s):// 地址";
        }
      }
      if ((item.value_type === "int" || item.value_type === "float") && raw != null && raw !== "") {
        const num = Number(raw);
        if (Number.isNaN(num)) {
          errors[key] = "请输入有效数字";
        } else if (item.min_value != null && num < item.min_value) {
          errors[key] = `不能小于 ${item.min_value}`;
        } else if (item.max_value != null && num > item.max_value) {
          errors[key] = `不能大于 ${item.max_value}`;
        }
      }
    }
    setFieldErrors(errors);
    return Object.keys(errors).length === 0;
  };

  const handleSaveDrawer = async () => {
    if (!activeGroup) return;
    if (!validateDraft(activeGroup)) {
      message.warning("请先修正表单中的校验错误");
      return;
    }
    const { values, changedKeys } = computeGatewayPatch(
      itemsByKey,
      draft,
      activeGroup.keys,
    );
    if (changedKeys.length === 0) {
      message.info("当前分组没有需要保存的改动");
      return;
    }
    setSaving(true);
    try {
      const res = await apiRequest<PlatformGatewaySettingsResponse>(
        "/v1/platform/admin/gateways",
        {
          method: "PATCH",
          plane: "platform_admin",
          json: {
            values,
            sync_global_media_bindings: activeGroup.supportsMediaBindingSync
              ? syncGlobalMediaBindings
              : false,
          },
        },
      );
      const syncHint =
        res.synced_media_bindings && res.synced_media_bindings > 0
          ? `，已同步更新 ${res.synced_media_bindings} 条全局媒体绑定`
          : "";
      message.success(`「${activeGroup.title}」已保存并热生效（v${res.version}）${syncHint}`);
      const nextMap = toItemsMap(res);
      setDraft(buildGroupDraftFromSnapshot(activeGroup, nextMap));
      setFieldErrors({});
      await refetchSnapshot();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };

  const handleClearSecret = async (item: PlatformGatewaySettingItem) => {
    setBusyFieldKey(item.key);
    try {
      const res = await apiRequest<PlatformGatewaySettingsResponse>(
        "/v1/platform/admin/gateways",
        {
          method: "PATCH",
          plane: "platform_admin",
          json: {
            values: {
              [item.key]: item.value_type === "secret_str_list" ? [] : "",
            },
          },
        },
      );
      message.success(`已清空「${item.label}」`);
      const nextMap = toItemsMap(res);
      setDraft((prev) =>
        mergeSnapshotIntoDraft(prev, dirtyKeySet, nextMap, [item.key]),
      );
      await refetchSnapshot();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "清空失败");
    } finally {
      setBusyFieldKey(null);
    }
  };

  const handleResetKeys = async (keys: string[], label: string) => {
    if (keys.length === 0) return;
    setBusyFieldKey(keys.length === 1 ? keys[0] : "__group__");
    try {
      const res = await apiRequest<PlatformGatewaySettingsResponse>(
        "/v1/platform/admin/gateways",
        {
          method: "PATCH",
          plane: "platform_admin",
          json: { reset_keys: keys },
        },
      );
      message.success(`已恢复「${label}」为系统默认值`);
      const nextMap = toItemsMap(res);
      setDraft((prev) =>
        mergeSnapshotIntoDraft(prev, dirtyKeySet, nextMap, keys),
      );
      await refetchSnapshot();
    } catch (err) {
      message.error(err instanceof Error ? err.message : "恢复失败");
    } finally {
      setBusyFieldKey(null);
    }
  };

  const handleProbeGroup = async (
    group: GatewayGroupDefinition,
    useDraft: boolean,
  ): Promise<PlatformGatewayProbeResponse | null> => {
    if (!group.probeTarget) return null;
    const probeDraft = useDraft
      ? draft
      : buildGroupDraftFromSnapshot(group, itemsByKey);
    const built = buildProbePayloadForGroup(group, probeDraft, itemsByKey);
    if (!built) return null;

    setProbingTarget(group.probeTarget);
    try {
      const res = await apiRequest<PlatformGatewayProbeResponse>(
        "/v1/platform/admin/gateways/probe",
        {
          method: "POST",
          plane: "platform_admin",
          json: built.payload,
        },
      );
      setProbeResults((prev) => ({ ...prev, [group.probeTarget!]: res }));
      if (!probingAll) {
        if (res.ok) {
          const hint = built.usingDraftCredentials ? "（基于当前未保存输入）" : "";
          message.success(
            `${group.title} 连通正常${hint}（${res.latency_ms}ms，发现 ${res.discovered_models.length} 个模型）`,
          );
        } else {
          message.error(
            `${group.title} 探测失败：${res.error || res.error_type || `HTTP ${res.status_code ?? "-"}`}`,
          );
        }
      }
      return res;
    } catch (err) {
      if (!probingAll) {
        message.error(err instanceof Error ? err.message : "探测异常");
      }
      return null;
    } finally {
      setProbingTarget(null);
    }
  };

  const handleProbeAllConfigured = async () => {
    const candidates = groups.filter((g) => {
      if (!g.probeTarget) return false;
      if (g.id === "embedding_main") {
        const prov = String(itemsByKey["embedding_provider"]?.value ?? "local")
          .trim()
          .toLowerCase();
        if (prov === "local") return false;
      }
      return groupStatuses[g.id]?.configured;
    });
    if (candidates.length === 0) {
      message.info("当前没有已配置的远端网关可探测");
      return;
    }
    setProbingAll(true);
    try {
      let okCount = 0;
      let failCount = 0;
      const results = await Promise.all(
        candidates.map(async (g) => {
          const built = buildProbePayloadForGroup(
            g,
            buildGroupDraftFromSnapshot(g, itemsByKey),
            itemsByKey,
          );
          if (!built) return null;
          try {
            const res = await apiRequest<PlatformGatewayProbeResponse>(
              "/v1/platform/admin/gateways/probe",
              {
                method: "POST",
                plane: "platform_admin",
                json: built.payload,
              },
            );
            return { target: g.probeTarget!, res };
          } catch {
            return null;
          }
        }),
      );
      const nextMap: Record<string, PlatformGatewayProbeResponse> = {};
      for (const entry of results) {
        if (!entry) {
          failCount += 1;
          continue;
        }
        nextMap[entry.target] = entry.res;
        if (entry.res.ok) okCount += 1;
        else failCount += 1;
      }
      setProbeResults((prev) => ({ ...prev, ...nextMap }));
      if (failCount === 0) {
        message.success(`全部探测完成：${okCount} 个网关连通正常`);
      } else {
        message.warning(`探测完成：${okCount} 个正常，${failCount} 个失败`);
      }
    } finally {
      setProbingAll(false);
    }
  };

  // Suggestions for model autocomplete inside drawer
  const getModelSuggestions = (group: GatewayGroupDefinition) => {
    const seen = new Set<string>();
    const options: Array<{ value: string; label: string }> = [];
    const push = (value: string, sourceLabel: string) => {
      const v = value.trim();
      if (!v || seen.has(v)) return;
      seen.add(v);
      options.push({ value: v, label: `${v}  ·  ${sourceLabel}` });
    };

    if (group.id === "llm_defaults") {
      const draftProvider = String(draft["default_model_provider"] ?? "").trim();
      const targetGroupId = findGroupIdForProvider(draftProvider);
      const targetProbe = targetGroupId ? groupsById[targetGroupId]?.probeTarget : undefined;
      if (targetProbe && probeResults[targetProbe]?.discovered_models?.length) {
        for (const m of probeResults[targetProbe].discovered_models) {
          push(m, "网关发现");
        }
      }
      const norm = draftProvider.toLowerCase().replace(/-/g, "_");
      for (const m of PROVIDER_SUGGESTED_MODELS[norm] ?? []) {
        push(m, "推荐");
      }
      return options;
    }

    if (group.mediaModality) {
      if (group.probeTarget && probeResults[group.probeTarget]?.discovered_models?.length) {
        for (const m of probeResults[group.probeTarget].discovered_models) {
          push(m, "网关发现");
        }
      }
      for (const mm of mediaModels) {
        if (mm.modality === group.mediaModality) {
          push(mm.model_key, mm.display_name || "媒体目录");
        }
      }
      return options;
    }

    if (group.probeTarget && probeResults[group.probeTarget]?.discovered_models?.length) {
      for (const m of probeResults[group.probeTarget].discovered_models) {
        push(m, "网关发现");
      }
    }
    return options;
  };

  const renderCardSummary = (group: GatewayGroupDefinition) => {
    const probeRes = group.probeTarget ? probeResults[group.probeTarget] : undefined;

    const kvRow = (label: string, content: React.ReactNode) => (
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 12,
          padding: "5px 0",
          fontSize: 13,
        }}
      >
        <Typography.Text type="secondary" style={{ flexShrink: 0 }}>
          {label}
        </Typography.Text>
        <div
          style={{
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
            textAlign: "right",
          }}
        >
          {content}
        </div>
      </div>
    );

    if (group.id === "llm_defaults") {
      const provider = String(itemsByKey["default_model_provider"]?.value ?? "").trim();
      const model = String(itemsByKey["default_model_name"]?.value ?? "").trim();
      const effort = String(itemsByKey["default_reasoning_effort"]?.value ?? "").trim();
      const summary = String(itemsByKey["default_reasoning_summary"]?.value ?? "").trim();
      const readiness = checkDefaultProviderReadiness(provider, itemsByKey);
      return (
        <div>
          {kvRow("默认 Provider", <Tag style={{ marginInlineEnd: 0 }}>{provider || "未设置"}</Tag>)}
          {kvRow(
            "默认模型",
            <Typography.Text code style={{ fontSize: 12 }}>
              {model || "未设置"}
            </Typography.Text>,
          )}
          {kvRow(
            "推理策略",
            <span>
              {effort || "默认"} / {summary || "默认"}
            </span>,
          )}
          {kvRow(
            "故障冷却时间",
            <span>{String(itemsByKey["llm_gateway_cooldown_seconds"]?.value ?? 60)} 秒</span>,
          )}
          {!readiness.ready && (
            <Alert
              type="warning"
              showIcon
              style={{ marginTop: 8, padding: "6px 10px" }}
              message={
                <Space size={8} wrap>
                  <span style={{ fontSize: 12 }}>{readiness.reason}</span>
                  {readiness.targetGroupId && (
                    <Button
                      size="small"
                      type="link"
                      style={{ padding: 0, height: "auto", fontSize: 12 }}
                      onClick={() => openGroupDrawer(readiness.targetGroupId!)}
                    >
                      去配置密钥 <ArrowRightOutlined />
                    </Button>
                  )}
                </Space>
              }
            />
          )}
        </div>
      );
    }

    if (group.id === "media_webhook") {
      const baseVal =
        typeof itemsByKey["apimart_webhook_base_url"]?.value === "string"
          ? (itemsByKey["apimart_webhook_base_url"].value as string).trim()
          : "";
      const callbackUrl = buildApimartWebhookCallbackUrl(baseVal);
      const secretItem = itemsByKey["apimart_webhook_secrets"];
      return (
        <div>
          {kvRow(
            "回调基址",
            baseVal ? (
              <Typography.Text code style={{ fontSize: 12 }}>
                {baseVal}
              </Typography.Text>
            ) : (
              <Typography.Text type="secondary">未配置</Typography.Text>
            ),
          )}
          {kvRow(
            "签名密钥",
            secretItem?.is_configured ? (
              <Tag color="green" style={{ marginInlineEnd: 0 }}>
                已配置 {secretItem.secret_count ?? 0} 个 · {secretItem.masked_value}
              </Tag>
            ) : (
              <Tag style={{ marginInlineEnd: 0 }}>未配置</Tag>
            ),
          )}
          {callbackUrl &&
            kvRow(
              "完整回调地址",
              <Space size={4}>
                <Tooltip title={callbackUrl}>
                  <Typography.Text
                    code
                    ellipsis
                    style={{ maxWidth: 220, fontSize: 11, display: "inline-block" }}
                  >
                    {callbackUrl}
                  </Typography.Text>
                </Tooltip>
                <Button
                  type="text"
                  size="small"
                  icon={<CopyOutlined />}
                  onClick={() => copyText(callbackUrl, "回调 URL")}
                />
              </Space>,
            )}
        </div>
      );
    }

    const renderProbeStrip = (res: PlatformGatewayProbeResponse) => (
      <div
        style={{
          marginTop: 10,
          padding: "6px 10px",
          borderRadius: token.borderRadiusSM,
          background: res.ok ? token.colorSuccessBg : token.colorErrorBg,
          border: `1px solid ${res.ok ? token.colorSuccessBorder : token.colorErrorBorder}`,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          fontSize: 12,
        }}
      >
        <Space size={6} style={{ minWidth: 0 }}>
          {res.ok ? (
            <CheckCircleFilled style={{ color: token.colorSuccess }} />
          ) : (
            <ExclamationCircleFilled style={{ color: token.colorError }} />
          )}
          <Typography.Text ellipsis style={{ fontSize: 12 }}>
            {res.ok
              ? `HTTP ${res.status_code ?? 200} · ${res.latency_ms}ms · 发现 ${res.discovered_models.length} 个模型`
              : `探测失败 · ${res.error || res.error_type || `HTTP ${res.status_code ?? "-"}`}`}
          </Typography.Text>
        </Space>
        {res.ok && res.discovered_models.length > 0 && (
          <Button
            type="link"
            size="small"
            style={{ padding: 0, height: "auto", fontSize: 12, flexShrink: 0 }}
            onClick={() => openGroupDrawer(group.id)}
          >
            查看模型
          </Button>
        )}
      </div>
    );

    if (group.id === "embedding_main") {
      const prov = String(itemsByKey["embedding_provider"]?.value ?? "local").trim();
      const isLocal = prov.toLowerCase() === "local";
      const modelVal = String(itemsByKey["embedding_model"]?.value ?? "").trim();
      const baseVal = String(itemsByKey["embedding_api_base"]?.value ?? "").trim();
      const keyItem = itemsByKey["embedding_api_key"];
      return (
        <div>
          {kvRow("提供商", <Tag color={isLocal ? "green" : "blue"} style={{ marginInlineEnd: 0 }}>{prov}</Tag>)}
          {isLocal ? (
            kvRow(
              "运行模式",
              <Typography.Text type="secondary">本地内置哈希向量（无需外部 API 与密钥）</Typography.Text>,
            )
          ) : (
            <>
              {kvRow(
                "嵌入模型",
                <Typography.Text code style={{ fontSize: 12 }}>
                  {modelVal || "默认"}
                </Typography.Text>,
              )}
              {kvRow(
                "接口地址",
                <Typography.Text code style={{ fontSize: 12 }}>
                  {baseVal || `复用默认 (${DEFAULT_GATEWAY_ENDPOINTS.embedding_api_base})`}
                </Typography.Text>,
              )}
              {kvRow(
                "密钥状态",
                keyItem?.is_configured ? (
                  <Tag color="green" style={{ marginInlineEnd: 0 }}>
                    {keyItem.masked_value}
                  </Tag>
                ) : (
                  <Typography.Text type="secondary">未单独配置（将尝试复用平台密钥）</Typography.Text>
                ),
              )}
            </>
          )}
          {probeRes && !isLocal && renderProbeStrip(probeRes)}
        </div>
      );
    }

    // Standard gateway cards
    const baseKey = group.baseUrlKey;
    const baseVal = baseKey && typeof itemsByKey[baseKey]?.value === "string"
      ? (itemsByKey[baseKey].value as string).trim()
      : "";
    const defaultEndpoint = baseKey ? DEFAULT_GATEWAY_ENDPOINTS[baseKey] : undefined;
    const secretItem = group.primarySecretKey ? itemsByKey[group.primarySecretKey] : undefined;
    const modelVal = group.modelKey
      ? String(itemsByKey[group.modelKey]?.value ?? "").trim()
      : "";

    return (
      <div>
        {baseKey &&
          kvRow(
            "接口地址",
            baseVal ? (
              <Tooltip title={baseVal}>
                <Typography.Text code style={{ fontSize: 12 }}>
                  {baseVal}
                </Typography.Text>
              </Tooltip>
            ) : defaultEndpoint ? (
              <Typography.Text type="secondary">
                官方默认 ({defaultEndpoint})
              </Typography.Text>
            ) : (
              <Typography.Text type="secondary">未配置</Typography.Text>
            ),
          )}
        {secretItem &&
          kvRow(
            "API Key",
            secretItem.is_configured ? (
              <Tag color="green" style={{ marginInlineEnd: 0 }}>
                {secretItem.masked_value}
              </Tag>
            ) : (
              <Typography.Text type="secondary">未配置</Typography.Text>
            ),
          )}
        {group.modelKey &&
          kvRow(
            "默认模型",
            <Typography.Text code style={{ fontSize: 12 }}>
              {modelVal || "未设置"}
            </Typography.Text>,
          )}
        {(group.id === "llm_openai" ||
          group.id === "llm_gemini" ||
          group.id === "llm_anthropic" ||
          group.id === "llm_deepseek") &&
          (() => {
            const llmMeta: Record<string, { fbKey: string; family: string }> = {
              llm_openai: { fbKey: "openai_api_fallbacks", family: "openai" },
              llm_gemini: { fbKey: "google_api_fallbacks", family: "gemini" },
              llm_anthropic: { fbKey: "anthropic_api_fallbacks", family: "anthropic" },
              llm_deepseek: { fbKey: "deepseek_api_fallbacks", family: "deepseek" },
            };
            const { fbKey, family } = llmMeta[group.id];
            const fbs = Array.isArray(itemsByKey[fbKey]?.value)
              ? (itemsByKey[fbKey].value as MediaFallbackGatewayItem[])
              : [];
            const enabledCount = fbs.filter((e) => e.enabled !== false && e.has_api_key).length;
            const cooldownItems = (llmHealth?.items ?? []).filter(
              (h) => h.family === family && h.status === "cooldown",
            );
            return kvRow(
              "容灾备用池",
              <Space size={6}>
                <Tag color={enabledCount > 0 ? "blue" : "default"} style={{ marginInlineEnd: 0 }}>
                  {enabledCount} / {fbs.length} 已启用
                </Tag>
                {cooldownItems.length > 0 && (
                  <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                    {cooldownItems.length} 冷却中
                  </Tag>
                )}
              </Space>,
            );
          })()}
        {group.id === "media_image" &&
          (() => {
            const fbs = Array.isArray(itemsByKey["image_gateway_fallbacks"]?.value)
              ? (itemsByKey["image_gateway_fallbacks"].value as MediaFallbackGatewayItem[])
              : [];
            const enabledCount = fbs.filter((e) => e.enabled !== false && e.has_api_key).length;
            const cooldownItems = (mediaHealth?.items ?? []).filter(
              (h) => h.modality === "image" && h.status === "cooldown",
            );
            return (
              <>
                {kvRow(
                  "请求超时",
                  <span>{String(itemsByKey["image_request_timeout_seconds"]?.value ?? "-")} 秒</span>,
                )}
                {kvRow(
                  "容灾备用池",
                  <Space size={6}>
                    <Tag color={enabledCount > 0 ? "blue" : "default"} style={{ marginInlineEnd: 0 }}>
                      {enabledCount} / {fbs.length} 已启用
                    </Tag>
                    {cooldownItems.length > 0 && (
                      <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                        {cooldownItems.length} 冷却中
                      </Tag>
                    )}
                  </Space>,
                )}
              </>
            );
          })()}
        {group.id === "media_video" &&
          (() => {
            const fbs = Array.isArray(itemsByKey["video_gateway_fallbacks"]?.value)
              ? (itemsByKey["video_gateway_fallbacks"].value as MediaFallbackGatewayItem[])
              : [];
            const enabledCount = fbs.filter((e) => e.enabled !== false && e.has_api_key).length;
            const cooldownItems = (mediaHealth?.items ?? []).filter(
              (h) => h.modality === "video" && h.status === "cooldown",
            );
            return (
              <>
                {kvRow(
                  "轮询 / 总超时",
                  <span>
                    {String(itemsByKey["media_task_poll_interval_seconds"]?.value ?? "-")}s /{" "}
                    {String(itemsByKey["media_task_timeout_seconds"]?.value ?? "-")}s
                  </span>,
                )}
                {kvRow(
                  "容灾备用池",
                  <Space size={6}>
                    <Tag color={enabledCount > 0 ? "blue" : "default"} style={{ marginInlineEnd: 0 }}>
                      {enabledCount} / {fbs.length} 已启用
                    </Tag>
                    {cooldownItems.length > 0 && (
                      <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                        {cooldownItems.length} 冷却中
                      </Tag>
                    )}
                  </Space>,
                )}
              </>
            );
          })()}
        {probeRes && renderProbeStrip(probeRes)}
      </div>
    );
  };

  const renderDrawerField = (key: string) => {
    const item = itemsByKey[key];
    if (!item || !activeGroup) return null;

    const isDirty = dirtyKeySet.has(key);
    const isBusy = busyFieldKey === key;
    const isLocalEmbedding =
      activeGroup.id === "embedding_main" &&
      String(draft["embedding_provider"] ?? "local").trim().toLowerCase() === "local";
    const disabledByLocalEmbedding =
      isLocalEmbedding &&
      (key === "embedding_api_base" || key === "embedding_api_key" || key === "embedding_model");

    const tooltipContent = (
      <div style={{ maxWidth: 320 }}>
        <div>{item.description}</div>
        <div style={{ marginTop: 6, opacity: 0.85, fontSize: 12 }}>
          配置键：<code>{item.key}</code>
        </div>
        {item.updated_at && (
          <div style={{ marginTop: 2, opacity: 0.85, fontSize: 12 }}>
            最近更新：{formatDateTime(item.updated_at)}
          </div>
        )}
      </div>
    );

    const headerRow = (
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
          marginBottom: 6,
        }}
      >
        <Space size={6}>
          <Typography.Text strong>
            {item.required && <span style={{ color: token.colorError, marginRight: 4 }}>*</span>}
            {item.label}
          </Typography.Text>
          <Tooltip title={tooltipContent}>
            <QuestionCircleOutlined style={{ color: token.colorTextTertiary, cursor: "help" }} />
          </Tooltip>
          {isDirty && <Tag color="processing" style={{ marginInlineEnd: 0 }}>未保存</Tag>}
        </Space>
        <Space size={4}>
          <Tag color={getSourceTagColor(item.source)} style={{ marginInlineEnd: 0 }}>
            {getSourceText(item.source)}
          </Tag>
          {item.source === "database" && (
            <Popconfirm
              title={`恢复「${item.label}」为系统默认值？`}
              onConfirm={() => void handleResetKeys([item.key], item.label)}
            >
              <Button
                size="small"
                type="link"
                icon={<UndoOutlined />}
                loading={isBusy}
                style={{ padding: "0 4px", height: 22 }}
              >
                恢复默认
              </Button>
            </Popconfirm>
          )}
        </Space>
      </div>
    );

    let control: React.ReactNode = null;

    if (item.value_type === "gateway_endpoint_list") {
      const fbPoolMeta: Record<
        string,
        {
          isLlm: boolean;
          isImage: boolean;
          family?: "openai" | "gemini" | "anthropic" | "deepseek";
          probeTarget: "image_gateway" | "video_gateway" | "openai" | "gemini" | "anthropic" | "deepseek";
          idPrefix: string;
          defaultProvider: string;
          primaryChannelId: string;
          fallbackChannelPrefix: string;
          cooldownKey: string;
          cooldownGroupId: string;
          basePlaceholder: string;
          protocolOptions?: Array<{ value: string; label: string }>;
        }
      > = {
        image_gateway_fallbacks: {
          isLlm: false,
          isImage: true,
          probeTarget: "image_gateway",
          idPrefix: "img-gw",
          defaultProvider: "openai_images",
          primaryChannelId: "platform_primary:image",
          fallbackChannelPrefix: "platform_fallback:",
          cooldownKey: "media_gateway_cooldown_seconds",
          cooldownGroupId: "media_webhook",
          basePlaceholder: "https://backup-image.example/v1",
        },
        video_gateway_fallbacks: {
          isLlm: false,
          isImage: false,
          probeTarget: "video_gateway",
          idPrefix: "vid-gw",
          defaultProvider: "openai_async_videos",
          primaryChannelId: "platform_primary:video",
          fallbackChannelPrefix: "platform_fallback:",
          cooldownKey: "media_gateway_cooldown_seconds",
          cooldownGroupId: "media_webhook",
          basePlaceholder: "https://backup-video.example/v1",
          protocolOptions: [
            { value: "openai_async_videos", label: "openai_async_videos（APIMart 等 /videos/generations）" },
            { value: "openai_videos", label: "openai_videos（OpenAI 官方 /videos）" },
          ],
        },
        openai_api_fallbacks: {
          isLlm: true,
          isImage: false,
          family: "openai",
          probeTarget: "openai",
          idPrefix: "oai-gw",
          defaultProvider: "",
          primaryChannelId: "platform_primary:openai",
          fallbackChannelPrefix: "platform_fallback:openai:",
          cooldownKey: "llm_gateway_cooldown_seconds",
          cooldownGroupId: "llm_defaults",
          basePlaceholder: "留空使用官方默认 (https://api.openai.com/v1)",
          protocolOptions: [
            { value: "", label: "跟随主协议（默认）" },
            { value: "openai_native", label: "openai_native（Chat Completions）" },
            { value: "openai_responses", label: "openai_responses（Responses API）" },
            { value: "azure_openai_responses", label: "azure_openai_responses（Azure Responses）" },
            { value: "openai", label: "openai（LiteLLM）" },
            { value: "openai_compatible", label: "openai_compatible（通用兼容）" },
          ],
        },
        google_api_fallbacks: {
          isLlm: true,
          isImage: false,
          family: "gemini",
          probeTarget: "gemini",
          idPrefix: "gem-gw",
          defaultProvider: "",
          primaryChannelId: "platform_primary:gemini",
          fallbackChannelPrefix: "platform_fallback:gemini:",
          cooldownKey: "llm_gateway_cooldown_seconds",
          cooldownGroupId: "llm_defaults",
          basePlaceholder: "留空使用官方默认 (https://generativelanguage.googleapis.com)",
          protocolOptions: [
            { value: "", label: "跟随主协议（默认）" },
            { value: "gemini", label: "gemini（Native）" },
            { value: "gemma", label: "gemma（Gemini API）" },
            { value: "openai_native", label: "openai_native（OpenAI 兼容中转）" },
            { value: "openai_compatible", label: "openai_compatible（通用兼容）" },
          ],
        },
        anthropic_api_fallbacks: {
          isLlm: true,
          isImage: false,
          family: "anthropic",
          probeTarget: "anthropic",
          idPrefix: "ant-gw",
          defaultProvider: "",
          primaryChannelId: "platform_primary:anthropic",
          fallbackChannelPrefix: "platform_fallback:anthropic:",
          cooldownKey: "llm_gateway_cooldown_seconds",
          cooldownGroupId: "llm_defaults",
          basePlaceholder: "留空使用官方默认 (https://api.anthropic.com)",
          protocolOptions: [
            { value: "", label: "跟随主协议（默认）" },
            { value: "anthropic_native", label: "anthropic_native（Messages API）" },
            { value: "anthropic", label: "anthropic（LiteLLM）" },
            { value: "openai_native", label: "openai_native（OpenAI 兼容中转）" },
            { value: "openai_compatible", label: "openai_compatible（通用兼容）" },
          ],
        },
        deepseek_api_fallbacks: {
          isLlm: true,
          isImage: false,
          family: "deepseek",
          probeTarget: "deepseek",
          idPrefix: "ds-gw",
          defaultProvider: "",
          primaryChannelId: "platform_primary:deepseek",
          fallbackChannelPrefix: "platform_fallback:deepseek:",
          cooldownKey: "llm_gateway_cooldown_seconds",
          cooldownGroupId: "llm_defaults",
          basePlaceholder: "留空使用官方默认 (https://api.deepseek.com/v1)",
          protocolOptions: [
            { value: "", label: "跟随主协议（默认）" },
            { value: "deepseek", label: "deepseek（DeepSeek）" },
            { value: "openai_native", label: "openai_native（OpenAI 兼容中转）" },
            { value: "openai_compatible", label: "openai_compatible（通用兼容）" },
          ],
        },
      };
      const meta = fbPoolMeta[key] ?? fbPoolMeta.image_gateway_fallbacks;
      const isLlm = meta.isLlm;
      const probeTarget = meta.probeTarget;
      const list = Array.isArray(draft[key]) ? (draft[key] as MediaFallbackGatewayDraft[]) : [];
      const cooldownSeconds = Number(itemsByKey[meta.cooldownKey]?.value ?? 60);
      const primaryHealth = healthByChannelId[meta.primaryChannelId];
      const resetChannelHealth = (cid: string) =>
        isLlm ? handleResetLlmHealth(cid) : handleResetMediaHealth(cid);

      const updateList = (nextList: MediaFallbackGatewayDraft[]) => {
        handleFieldChange(key, nextList);
      };

      const addFallback = () => {
        const rand = Math.random().toString(36).slice(2, 8);
        const newId = `${meta.idPrefix}-${rand}`;
        const nextPriority = list.reduce((m, e) => Math.max(m, Number(e.priority || 200)), 190) + 10;
        updateList([
          ...list,
          {
            id: newId,
            name: `备用网关 ${list.length + 1}`,
            gateway_provider: meta.defaultProvider,
            api_base: "",
            api_key: "",
            priority: nextPriority,
            enabled: true,
            model_map: {},
            adapter_config: {},
            adapter_config_text: "",
            has_api_key: false,
            masked_api_key: null,
          },
        ]);
      };

      control = (
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          <Alert
            type={primaryHealth?.status === "cooldown" ? "warning" : "info"}
            showIcon
            style={{ padding: "8px 12px" }}
            message={
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  flexWrap: "wrap",
                  gap: 8,
                  fontSize: 12,
                }}
              >
                <span>
                  {primaryHealth?.status === "cooldown"
                    ? `主网关熔断冷却中（剩余 ${primaryHealth.cooldown_remaining_seconds}s，连续失败 ${primaryHealth.fail_count} 次），新请求将自动优先使用备用网关`
                    : `主网关失败时按优先级自动故障切换，当前冷却时间 ${cooldownSeconds}s`}
                </span>
                <Space size={6}>
                  {primaryHealth?.status === "cooldown" && (
                    <Button
                      size="small"
                      loading={resettingChannelId === primaryHealth.channel_id}
                      onClick={() => void resetChannelHealth(primaryHealth.channel_id)}
                    >
                      重置主网关熔断
                    </Button>
                  )}
                  <Button
                    size="small"
                    type="link"
                    style={{ padding: 0, height: "auto", fontSize: 12 }}
                    onClick={() => openGroupDrawer(meta.cooldownGroupId)}
                  >
                    调整冷却时间
                  </Button>
                </Space>
              </div>
            }
          />

          {list.length === 0 ? (
            <div
              style={{
                padding: 16,
                textAlign: "center",
                borderRadius: token.borderRadiusSM,
                border: `1px dashed ${token.colorBorder}`,
                color: token.colorTextSecondary,
                fontSize: 12,
              }}
            >
              尚未配置备用网关，点击下方按钮添加容灾网关。
            </div>
          ) : (
            list.map((entry, idx) => {
              const fbHealth = healthByChannelId[`${meta.fallbackChannelPrefix}${entry.id}`];
              const fbProbeKey = `${probeTarget}:${entry.id}`;
              const fbProbeRes = fallbackProbeResults[fbProbeKey];
              const mapDraft = fallbackModelMapDrafts[entry.id] ?? {
                logicKey: "",
                upstreamKey: "",
              };
              const mapEntries = Object.entries(entry.model_map || {});

              const patchEntry = (patch: Partial<MediaFallbackGatewayDraft>) => {
                const next = list.slice();
                next[idx] = { ...entry, ...patch };
                updateList(next);
              };

              return (
                <Card
                  key={entry.id}
                  size="small"
                  style={{ background: token.colorFillAlter }}
                  title={
                    <Space size={8} wrap>
                      <Tag color="geekblue" style={{ marginInlineEnd: 0 }}>
                        #{entry.priority}
                      </Tag>
                      <Typography.Text strong style={{ fontSize: 13 }}>
                        {entry.name || entry.id}
                      </Typography.Text>
                      {fbHealth?.status === "cooldown" ? (
                        <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                          冷却中 {fbHealth.cooldown_remaining_seconds}s
                        </Tag>
                      ) : entry.enabled ? (
                        <Tag color="success" style={{ marginInlineEnd: 0 }}>
                          健康
                        </Tag>
                      ) : (
                        <Tag style={{ marginInlineEnd: 0 }}>已停用</Tag>
                      )}
                    </Space>
                  }
                  extra={
                    <Space size={6}>
                      <Switch
                        size="small"
                        checked={entry.enabled}
                        onChange={(checked) => patchEntry({ enabled: checked })}
                      />
                      {fbHealth?.status === "cooldown" && (
                        <Button
                          size="small"
                          type="link"
                          style={{ padding: 0, height: "auto" }}
                          loading={resettingChannelId === fbHealth.channel_id}
                          onClick={() => void resetChannelHealth(fbHealth.channel_id)}
                        >
                          重置熔断
                        </Button>
                      )}
                      <Button
                        size="small"
                        danger
                        type="text"
                        icon={<DeleteOutlined />}
                        onClick={() => updateList(list.filter((_, i) => i !== idx))}
                      />
                    </Space>
                  }
                >
                  <Space direction="vertical" size={8} style={{ width: "100%" }}>
                    <Row gutter={8}>
                      <Col span={14}>
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          备用网关名称
                        </Typography.Text>
                        <Input
                          size="small"
                          value={entry.name}
                          placeholder={isLlm ? "例如：OpenAI 备用中转" : "例如：APIMart 备用"}
                          onChange={(e) => patchEntry({ name: e.target.value })}
                        />
                      </Col>
                      <Col span={10}>
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          优先级（越小越优先）
                        </Typography.Text>
                        <InputNumber
                          size="small"
                          min={1}
                          style={{ width: "100%" }}
                          value={entry.priority}
                          onChange={(v) => patchEntry({ priority: Number(v || 200) })}
                        />
                      </Col>
                    </Row>

                    {meta.protocolOptions && (
                      <div>
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          {isLlm ? "协议覆写（可选）" : "视频协议类型"}
                        </Typography.Text>
                        <Select
                          size="small"
                          style={{ width: "100%" }}
                          value={isLlm ? (entry.gateway_provider ?? "") : (entry.gateway_provider || meta.defaultProvider)}
                          onChange={(v) => patchEntry({ gateway_provider: v })}
                          options={meta.protocolOptions}
                        />
                      </div>
                    )}

                    <div>
                      <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                        Base URL{isLlm ? "（可选）" : ""}
                      </Typography.Text>
                      <Input
                        size="small"
                        value={entry.api_base}
                        placeholder={meta.basePlaceholder}
                        onChange={(e) => patchEntry({ api_base: e.target.value })}
                      />
                    </div>

                    <div>
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                        }}
                      >
                        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                          API Key（Fernet 加密存储）
                        </Typography.Text>
                        {entry.has_api_key && entry.masked_api_key && (
                          <Typography.Text code style={{ fontSize: 11 }}>
                            已存：{entry.masked_api_key}
                          </Typography.Text>
                        )}
                      </div>
                      <Input.Password
                        size="small"
                        autoComplete="new-password"
                        value={entry.api_key}
                        placeholder={
                          entry.has_api_key
                            ? "留空保持现有密钥不变，输入新值可覆盖"
                            : "输入该备用网关的 API Key"
                        }
                        onChange={(e) => patchEntry({ api_key: e.target.value })}
                      />
                    </div>

                    {/* Per-gateway model_map editor */}
                    <div
                      style={{
                        padding: 8,
                        borderRadius: token.borderRadiusSM,
                        background: token.colorBgContainer,
                        border: `1px solid ${token.colorBorderSecondary}`,
                      }}
                    >
                      <Typography.Text strong style={{ fontSize: 12 }}>
                        模型名映射（可选）
                      </Typography.Text>
                      <Typography.Text
                        type="secondary"
                        style={{ fontSize: 11, display: "block", marginBottom: 6 }}
                      >
                        留空则按原模型名透传；键填 <code>*</code> 可作为该备用网关的兜底模型名。
                      </Typography.Text>

                      {mapEntries.length > 0 && (
                        <Space wrap size={[6, 6]} style={{ marginBottom: 8 }}>
                          {mapEntries.map(([logicKey, upstreamKey]) => (
                            <Tag
                              key={logicKey}
                              closable
                              style={{ marginInlineEnd: 0 }}
                              onClose={(e) => {
                                e.preventDefault();
                                const nextMap = { ...(entry.model_map || {}) };
                                delete nextMap[logicKey];
                                patchEntry({ model_map: nextMap });
                              }}
                            >
                              <code>{logicKey}</code> → <code>{upstreamKey}</code>
                            </Tag>
                          ))}
                        </Space>
                      )}

                      <Space.Compact size="small" style={{ width: "100%" }}>
                        <Input
                          placeholder="逻辑模型 Key（或 *）"
                          value={mapDraft.logicKey}
                          onChange={(e) =>
                            setFallbackModelMapDrafts((prev) => ({
                              ...prev,
                              [entry.id]: { ...mapDraft, logicKey: e.target.value },
                            }))
                          }
                        />
                        <Input
                          placeholder="备用上游模型名"
                          value={mapDraft.upstreamKey}
                          onChange={(e) =>
                            setFallbackModelMapDrafts((prev) => ({
                              ...prev,
                              [entry.id]: { ...mapDraft, upstreamKey: e.target.value },
                            }))
                          }
                        />
                        <Button
                          onClick={() => {
                            const lk = mapDraft.logicKey.trim();
                            const uk = mapDraft.upstreamKey.trim();
                            if (!lk || !uk) return;
                            patchEntry({
                              model_map: { ...(entry.model_map || {}), [lk]: uk },
                            });
                            setFallbackModelMapDrafts((prev) => ({
                              ...prev,
                              [entry.id]: { logicKey: "", upstreamKey: "" },
                            }));
                          }}
                        >
                          添加
                        </Button>
                      </Space.Compact>
                    </div>

                    {!isLlm && (
                      <Collapse
                        size="small"
                        ghost
                        items={[
                          {
                            key: "adapter_cfg",
                            label: (
                              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                                高级协议字段映射（adapter_config JSON，可选）
                              </Typography.Text>
                            ),
                            children: (
                              <Input.TextArea
                                rows={3}
                                style={{ fontFamily: "monospace", fontSize: 12 }}
                                value={entry.adapter_config_text ?? ""}
                                placeholder='{"submit_path":"/images/generations","field_map":{"duration":"seconds"}}'
                                onChange={(e) => {
                                  const textVal = e.target.value;
                                  if (!textVal.trim()) {
                                    patchEntry({
                                      adapter_config_text: "",
                                      adapter_config: {},
                                    });
                                    return;
                                  }
                                  try {
                                    const parsed = JSON.parse(textVal);
                                    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
                                      patchEntry({
                                        adapter_config_text: textVal,
                                        adapter_config: parsed as Record<string, unknown>,
                                      });
                                      return;
                                    }
                                  } catch {
                                    // keep raw text so validateDraft flags it on save
                                  }
                                  patchEntry({ adapter_config_text: textVal });
                                }}
                              />
                            ),
                          },
                        ]}
                      />
                    )}

                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 8,
                      }}
                    >
                      <Button
                        size="small"
                        icon={<ThunderboltOutlined />}
                        loading={probingTarget === fbProbeKey}
                        onClick={() => void handleProbeFallback(probeTarget, entry, !isLlm)}
                      >
                        测试连通性
                      </Button>
                      {fbProbeRes && (
                        <Typography.Text
                          type={fbProbeRes.ok ? "success" : "danger"}
                          style={{ fontSize: 12 }}
                          ellipsis
                        >
                          {fbProbeRes.ok
                            ? `正常 · ${fbProbeRes.latency_ms}ms · ${fbProbeRes.discovered_models.length} 模型`
                            : `失败 · ${fbProbeRes.error || fbProbeRes.status_code || "未知错误"}`}
                        </Typography.Text>
                      )}
                    </div>
                  </Space>
                </Card>
              );
            })
          )}

          <Button type="dashed" block icon={<PlusOutlined />} onClick={addFallback}>
            添加备用网关
          </Button>
        </Space>
      );
    } else if (item.value_type === "secret_str" || item.value_type === "secret_str_list") {
      const secretStatusBar = (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            padding: "6px 10px",
            marginBottom: 8,
            borderRadius: token.borderRadiusSM,
            background: token.colorFillAlter,
            border: `1px solid ${token.colorBorderSecondary}`,
            fontSize: 12,
          }}
        >
          <Space size={6}>
            <Typography.Text type="secondary">当前状态：</Typography.Text>
            {item.is_configured ? (
              <Typography.Text code style={{ fontSize: 12 }}>
                {item.value_type === "secret_str_list"
                  ? `${item.secret_count ?? 0} 个密钥 (${item.masked_value ?? ""})`
                  : item.masked_value}
              </Typography.Text>
            ) : (
              <Typography.Text type="secondary">未配置</Typography.Text>
            )}
          </Space>
          {item.is_configured && (
            <Popconfirm
              title={`确定清空「${item.label}」吗？`}
              description="清空后将移除数据库中保存的密钥并立即热生效。"
              onConfirm={() => void handleClearSecret(item)}
            >
              <Button
                size="small"
                type="link"
                danger
                icon={<DeleteOutlined />}
                loading={isBusy}
                disabled={disabledByLocalEmbedding}
                style={{ padding: 0, height: "auto", fontSize: 12 }}
              >
                清空密钥
              </Button>
            </Popconfirm>
          )}
        </div>
      );

      control = (
        <div>
          {secretStatusBar}
          {item.value_type === "secret_str_list" ? (
            <Input.TextArea
              rows={3}
              value={typeof draft[key] === "string" ? (draft[key] as string) : ""}
              onChange={(e) => handleFieldChange(key, e.target.value)}
              placeholder={
                item.is_configured
                  ? "留空保持现有密钥不变；输入新密钥（每行一个）将替换全部"
                  : "输入 Webhook HMAC 签名密钥（每行一个或逗号分隔）"
              }
            />
          ) : /private_key|public_key/.test(key) ? (
            <Input.TextArea
              rows={4}
              value={typeof draft[key] === "string" ? (draft[key] as string) : ""}
              onChange={(e) => handleFieldChange(key, e.target.value)}
              placeholder="粘贴 PEM 或裸 Base64 内容；留空保存则保留原有密钥"
              style={{ fontFamily: "monospace", fontSize: 12 }}
            />
          ) : (
            <Input.Password
              autoComplete="new-password"
              disabled={disabledByLocalEmbedding}
              value={typeof draft[key] === "string" ? (draft[key] as string) : ""}
              onChange={(e) => handleFieldChange(key, e.target.value)}
              placeholder={
                disabledByLocalEmbedding
                  ? "local 模式无需 API Key"
                  : item.is_configured
                    ? "留空保持现有密钥不变，输入新值可覆盖"
                    : "输入新的 API Key（保存后 Fernet 加密存储）"
              }
            />
          )}
        </div>
      );
    } else if (key === "default_model_provider") {
      const val = typeof draft[key] === "string" ? (draft[key] as string) : "";
      const readiness = checkDefaultProviderReadiness(val, itemsByKey);
      control = (
        <div>
          <AutoComplete
            style={{ width: "100%" }}
            value={val}
            onChange={(v) => handleFieldChange(key, v)}
            placeholder="选择或输入默认 Provider"
            filterOption={(input, option) => {
              const q = input.trim().toLowerCase();
              if (!q) return true;
              return (
                String(option?.value ?? "").toLowerCase().includes(q) ||
                String(option?.searchText ?? "").toLowerCase().includes(q)
              );
            }}
            options={LLM_PROVIDER_OPTIONS.map((opt) => ({
              value: opt.value,
              searchText: `${opt.label} ${opt.description ?? ""}`,
              label: (
                <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
                  <span>{opt.label}</span>
                  <Typography.Text type="secondary" code style={{ fontSize: 11 }}>
                    {opt.value}
                  </Typography.Text>
                </div>
              ),
            }))}
          />
          <div style={{ marginTop: 6 }}>
            {readiness.ready ? (
              <Typography.Text type="success" style={{ fontSize: 12 }}>
                <CheckCircleFilled style={{ marginRight: 4 }} />
                {readiness.reason}
              </Typography.Text>
            ) : (
              <Space size={8} wrap>
                <Typography.Text type="warning" style={{ fontSize: 12 }}>
                  <ExclamationCircleFilled style={{ marginRight: 4 }} />
                  {readiness.reason}
                </Typography.Text>
                {readiness.targetGroupId && (
                  <Button
                    size="small"
                    type="link"
                    style={{ padding: 0, height: "auto", fontSize: 12 }}
                    onClick={() => openGroupDrawer(readiness.targetGroupId!)}
                  >
                    去配置「{readiness.targetGroupLabel}」
                  </Button>
                )}
              </Space>
            )}
          </div>
        </div>
      );
    } else if (
      key === "default_model_name" ||
      key === "default_image_model" ||
      key === "default_video_model" ||
      key === "embedding_model"
    ) {
      const val = typeof draft[key] === "string" ? (draft[key] as string) : "";
      const options = getModelSuggestions(activeGroup);
      control = (
        <AutoComplete
          style={{ width: "100%" }}
          disabled={disabledByLocalEmbedding}
          value={val}
          allowClear={!item.required}
          onChange={(v) => handleFieldChange(key, v)}
          placeholder={
            disabledByLocalEmbedding
              ? "local 模式使用内置哈希向量"
              : options.length > 0
                ? "选择推荐/发现的模型，或手动输入模型 ID"
                : "输入模型 ID"
          }
          options={options}
          filterOption={(input, option) =>
            String(option?.value ?? "")
              .toLowerCase()
              .includes(input.trim().toLowerCase())
          }
        />
      );
    } else if (key === "embedding_provider") {
      const val = typeof draft[key] === "string" ? (draft[key] as string) : "local";
      control = (
        <div>
          <Select
            style={{ width: "100%" }}
            value={val}
            onChange={(v) => handleFieldChange(key, v)}
            options={EMBEDDING_PROVIDER_OPTIONS.map((o) => ({
              value: o.value,
              label: o.label,
            }))}
          />
          {val.toLowerCase() === "local" && (
            <Alert
              type="info"
              showIcon
              style={{ marginTop: 8, padding: "6px 10px" }}
              message="已选择本地内置哈希向量（local），无需配置远端 Base URL、模型或 API Key。"
            />
          )}
        </div>
      );
    } else if (key === "default_reasoning_effort" || key === "default_reasoning_summary") {
      const opts =
        key === "default_reasoning_effort"
          ? REASONING_EFFORT_OPTIONS
          : REASONING_SUMMARY_OPTIONS;
      control = (
        <Select
          style={{ width: "100%" }}
          allowClear
          value={typeof draft[key] === "string" ? (draft[key] as string) : undefined}
          onChange={(v) => handleFieldChange(key, v ?? null)}
          placeholder="使用系统默认"
          options={opts}
        />
      );
    } else if (item.allowed_values && item.allowed_values.length > 0) {
      control = (
        <Select
          style={{ width: "100%" }}
          allowClear={!item.required}
          value={typeof draft[key] === "string" ? (draft[key] as string) : undefined}
          onChange={(v) => handleFieldChange(key, v ?? null)}
          options={item.allowed_values.map((v) => ({ value: v, label: v }))}
        />
      );
    } else if (item.value_type === "bool") {
      const paymentNotifyUrl =
        key === "alipay_enabled"
          ? buildPaymentWebhookUrl(
              "alipay",
              itemsByKey["billing_checkout_base_url"]?.value as string | undefined,
              typeof window !== "undefined" ? window.location.origin : "",
            )
          : key === "wechat_pay_enabled"
            ? buildPaymentWebhookUrl(
                "wechat_pay",
                itemsByKey["billing_checkout_base_url"]?.value as string | undefined,
                typeof window !== "undefined" ? window.location.origin : "",
              )
            : null;
      control = (
        <Space direction="vertical" size={6} style={{ width: "100%" }}>
          <Space size={8}>
            <Switch
              checked={Boolean(draft[key])}
              checkedChildren="已开启"
              unCheckedChildren="已关闭"
              onChange={(checked) => handleFieldChange(key, checked)}
            />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {item.description}
            </Typography.Text>
          </Space>
          {paymentNotifyUrl && (
            <Space size={6} wrap>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                异步回调地址：
              </Typography.Text>
              <Typography.Text code style={{ fontSize: 12 }}>
                {paymentNotifyUrl}
              </Typography.Text>
              <Button
                size="small"
                icon={<CopyOutlined />}
                onClick={() => copyText(paymentNotifyUrl, "异步回调地址")}
              >
                复制
              </Button>
            </Space>
          )}
        </Space>
      );
    } else if (item.value_type === "int" || item.value_type === "float") {
      const rangeHint =
        item.min_value != null && item.max_value != null
          ? `${item.min_value}–${item.max_value}`
          : undefined;
      control = (
        <InputNumber
          style={{ width: "100%" }}
          min={item.min_value ?? undefined}
          max={item.max_value ?? undefined}
          step={item.value_type === "int" ? 1 : 0.5}
          addonAfter={rangeHint}
          value={
            draft[key] === undefined || draft[key] === null || draft[key] === ""
              ? undefined
              : Number(draft[key])
          }
          onChange={(v) => handleFieldChange(key, v ?? null)}
        />
      );
    } else {
      const defaultEndpoint = DEFAULT_GATEWAY_ENDPOINTS[key];
      const val = typeof draft[key] === "string" ? (draft[key] as string) : "";
      const isWebhookBase = key === "apimart_webhook_base_url";
      const previewCallback = isWebhookBase
        ? buildApimartWebhookCallbackUrl(val)
        : null;
      control = (
        <div>
          <Input
            disabled={disabledByLocalEmbedding}
            value={val}
            allowClear={!item.required}
            onChange={(e) => handleFieldChange(key, e.target.value)}
            placeholder={
              disabledByLocalEmbedding
                ? "local 模式无需远端地址"
                : defaultEndpoint
                  ? `留空使用官方默认：${defaultEndpoint}`
                  : item.value_type === "url"
                    ? "https://..."
                    : "请输入"
            }
          />
          {isWebhookBase && (
            <div style={{ marginTop: 6 }}>
              <Space wrap size={8} style={{ width: "100%", justifyContent: "space-between" }}>
                <Button
                  size="small"
                  onClick={() => {
                    if (typeof window !== "undefined") {
                      handleFieldChange(key, window.location.origin);
                    }
                  }}
                >
                  填入当前站点地址
                </Button>
                {previewCallback && (
                  <Space size={4}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      回调地址：
                    </Typography.Text>
                    <Typography.Text code style={{ fontSize: 11 }}>
                      {previewCallback}
                    </Typography.Text>
                    <Button
                      size="small"
                      type="text"
                      icon={<CopyOutlined />}
                      onClick={() => copyText(previewCallback, "回调 URL")}
                    />
                  </Space>
                )}
              </Space>
            </div>
          )}
        </div>
      );
    }

    return (
      <div
        key={key}
        style={{
          paddingBottom: 16,
          marginBottom: 16,
          borderBottom: `1px solid ${token.colorSplit}`,
        }}
      >
        {headerRow}
        {control}
        {fieldErrors[key] && (
          <Typography.Text type="danger" style={{ fontSize: 12, marginTop: 4, display: "block" }}>
            {fieldErrors[key]}
          </Typography.Text>
        )}
      </div>
    );
  };

  const renderDrawerProbeSection = () => {
    if (!activeGroup?.probeTarget) return null;
    const probeRes = probeResults[activeGroup.probeTarget];
    const isLocalEmb =
      activeGroup.id === "embedding_main" &&
      String(draft["embedding_provider"] ?? "local").trim().toLowerCase() === "local";
    const builtProbe = buildProbePayloadForGroup(activeGroup, draft, itemsByKey);
    const llmDefaultProvider = getDefaultLlmProviderForGroup(activeGroup.id);

    const allModels = probeRes?.discovered_models ?? [];
    const modelQuery = modelFilterText.trim().toLowerCase();
    const visibleModels = modelQuery
      ? allModels.filter((m) => m.toLowerCase().includes(modelQuery))
      : allModels;

    return (
      <Card
        size="small"
        style={{ marginTop: 4, background: token.colorFillAlter }}
        title={
          <Space size={8}>
            <ThunderboltOutlined />
            <span>连通性探测与模型发现</span>
            {builtProbe?.usingDraftCredentials && !isLocalEmb && (
              <Tag color="processing" style={{ marginInlineEnd: 0 }}>
                含未保存输入
              </Tag>
            )}
          </Space>
        }
        extra={
          <Button
            size="small"
            type="primary"
            ghost
            icon={<ThunderboltOutlined />}
            disabled={isLocalEmb}
            loading={probingTarget === activeGroup.probeTarget}
            onClick={() => void handleProbeGroup(activeGroup, true)}
          >
            {isLocalEmb ? "本地模式无需探测" : "测试当前配置"}
          </Button>
        }
      >
        {!probeRes ? (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {isLocalEmb
              ? "local 嵌入模式直接运行在进程内，无需发起网络连通性测试。"
              : "建议保存前先测试当前输入；如果密钥框留空，后端会复用当前已保存的密钥。"}
          </Typography.Text>
        ) : (
          <Space direction="vertical" size={8} style={{ width: "100%" }}>
            <Alert
              showIcon
              type={probeRes.ok ? "success" : "error"}
              message={
                probeRes.ok
                  ? `连通正常 · HTTP ${probeRes.status_code ?? 200} · ${probeRes.latency_ms}ms`
                  : `探测失败 · HTTP ${probeRes.status_code ?? "-"} · ${probeRes.latency_ms}ms`
              }
              description={
                <div style={{ fontSize: 12 }}>
                  <div>
                    探测地址：<code>{probeRes.probe_url}</code>
                  </div>
                  {!probeRes.ok && (
                    <div style={{ marginTop: 4 }}>
                      错误详情：{probeRes.error || probeRes.error_type || "未知错误"}
                    </div>
                  )}
                </div>
              }
            />
            {probeRes.ok && allModels.length > 0 && (
              <div>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 8,
                    marginBottom: 8,
                  }}
                >
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    发现 {allModels.length} 个可用模型
                    {activeGroup.modelKey
                      ? "（点击标签填入默认模型）"
                      : llmDefaultProvider
                        ? "（点击设为平台默认语言模型）"
                        : ""}
                  </Typography.Text>
                  <Input
                    size="small"
                    allowClear
                    prefix={<SearchOutlined />}
                    placeholder="过滤模型..."
                    style={{ width: 160 }}
                    value={modelFilterText}
                    onChange={(e) => setModelFilterText(e.target.value)}
                  />
                </div>
                <div
                  style={{
                    maxHeight: 160,
                    overflowY: "auto",
                    padding: 6,
                    borderRadius: token.borderRadiusSM,
                    background: token.colorBgContainer,
                    border: `1px solid ${token.colorBorderSecondary}`,
                  }}
                >
                  {visibleModels.length === 0 ? (
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      无匹配模型
                    </Typography.Text>
                  ) : (
                    <Space wrap size={[6, 6]}>
                      {visibleModels.map((modelId) => {
                        const clickable = Boolean(activeGroup.modelKey || llmDefaultProvider);
                        return (
                          <Tag
                            key={modelId}
                            color={clickable ? "blue" : "default"}
                            style={{
                              cursor: clickable ? "pointer" : "default",
                              marginInlineEnd: 0,
                            }}
                            onClick={() => {
                              if (activeGroup.modelKey) {
                                handleFieldChange(activeGroup.modelKey, modelId);
                                message.success(`已填入模型：${modelId}`);
                              } else if (llmDefaultProvider) {
                                openGroupDrawer("llm_defaults", {
                                  default_model_provider: llmDefaultProvider,
                                  default_model_name: modelId,
                                });
                              }
                            }}
                          >
                            {modelId}
                          </Tag>
                        );
                      })}
                    </Space>
                  )}
                </div>
              </div>
            )}
          </Space>
        )}
      </Card>
    );
  };

  const activeDbKeys = activeGroup
    ? activeGroup.keys.filter((k) => itemsByKey[k]?.source === "database")
    : [];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      {/* Header Bar */}
      <Card styles={{ body: { padding: "16px 20px" } }}>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 12,
          }}
        >
          <Space size={10} wrap>
            <ApiOutlined style={{ fontSize: 20, color: token.colorPrimary }} />
            <Typography.Title level={4} style={{ margin: 0 }}>
              平台内置网关配置
            </Typography.Title>
            {snapshot && <Tag color="geekblue">v{snapshot.version}</Tag>}
            <Popover
              title="后台直配与安全机制"
              content={
                <div style={{ maxWidth: 340, fontSize: 13 }}>
                  <p style={{ margin: "0 0 8px" }}>
                    <strong>后台直配：</strong>所有平台内置网关均在后台直接配置并持久化到 PostgreSQL，不依赖 <code>.env</code> 文件。
                  </p>
                  <p style={{ margin: "0 0 8px" }}>
                    <strong>加密存储：</strong>所有 API Key 与 HMAC 签名密钥均使用 Fernet 对称加密存入数据库，接口永不回传明文。
                  </p>
                  <p style={{ margin: 0 }}>
                    <strong>即时热生效：</strong>保存后立即重载运行时配置，并通过 Redis 在多 Worker 间广播刷新，无需重启服务。
                  </p>
                </div>
              }
            >
              <Button type="text" size="small" icon={<QuestionCircleOutlined />}>
                说明
              </Button>
            </Popover>
          </Space>

          <Space wrap>
            <Button
              icon={<ThunderboltOutlined />}
              loading={probingAll}
              onClick={() => void handleProbeAllConfigured()}
            >
              全部探测
            </Button>
            <Button
              icon={<ReloadOutlined />}
              onClick={async () => {
                const nextSnap = await refetchSnapshot();
                if (activeGroup && nextSnap) {
                  setDraft((prev) =>
                    mergeSnapshotIntoDraft(prev, dirtyKeySet, toItemsMap(nextSnap), []),
                  );
                }
                message.success("已刷新最新配置");
              }}
            >
              刷新
            </Button>
          </Space>
        </div>
      </Card>

      {/* 4 Overview Stat Cards */}
      <Row gutter={[12, 12]}>
        <Col xs={24} sm={12} xl={6}>
          <Card size="small" style={{ height: "100%" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                默认语言模型
              </Typography.Text>
              <Badge
                status={summaryStats.llmReadiness.ready ? "success" : "warning"}
                text={summaryStats.llmReadiness.ready ? "密钥就绪" : "缺密钥"}
              />
            </div>
            <div style={{ marginTop: 6, fontSize: 15, fontWeight: 600 }}>
              <Typography.Text ellipsis style={{ maxWidth: "100%" }}>
                {summaryStats.defaultProvider || "未设置"} / {summaryStats.defaultModel || "未设置"}
              </Typography.Text>
            </div>
            <div style={{ marginTop: 6 }}>
              <Button
                type="link"
                size="small"
                style={{ padding: 0, height: "auto" }}
                onClick={() =>
                  openGroupDrawer(
                    !summaryStats.llmReadiness.ready && summaryStats.llmReadiness.targetGroupId
                      ? summaryStats.llmReadiness.targetGroupId
                      : "llm_defaults",
                  )
                }
              >
                {summaryStats.llmReadiness.ready ? "修改默认策略" : "去配置对应密钥"} →
              </Button>
            </div>
          </Card>
        </Col>

        <Col xs={24} sm={12} xl={6}>
          <Card size="small" style={{ height: "100%" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                默认媒体模型
              </Typography.Text>
              <Space size={6}>
                <Badge status={summaryStats.imageReady ? "success" : "default"} text="图" />
                <Badge status={summaryStats.videoReady ? "success" : "default"} text="视频" />
              </Space>
            </div>
            <div style={{ marginTop: 6, fontSize: 13 }}>
              <div style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                生图：<code>{summaryStats.defaultImageModel || "未设置"}</code>
              </div>
              <div style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis", marginTop: 2 }}>
                视频：<code>{summaryStats.defaultVideoModel || "未设置"}</code>
              </div>
            </div>
          </Card>
        </Col>

        <Col xs={24} sm={12} xl={6}>
          <Card size="small" style={{ height: "100%" }}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              已配置网关进度
            </Typography.Text>
            <div style={{ marginTop: 6, fontSize: 22, fontWeight: 600, lineHeight: 1.2 }}>
              {summaryStats.configuredCount}
              <Typography.Text type="secondary" style={{ fontSize: 14, fontWeight: 400 }}>
                {" "}
                / {summaryStats.totalGatewayCount}
              </Typography.Text>
            </div>
            <Typography.Text type="secondary" style={{ fontSize: 12, marginTop: 6, display: "block" }}>
              后台已保存 {summaryStats.dbOverrideCount} 项 · 系统默认 {summaryStats.defaultCount} 项
            </Typography.Text>
          </Card>
        </Col>

        <Col xs={24} sm={12} xl={6}>
          <Card size="small" style={{ height: "100%" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                向量嵌入模式
              </Typography.Text>
              <Badge
                status={
                  summaryStats.embStatus?.tone === "success"
                    ? "success"
                    : summaryStats.embStatus?.tone === "warning"
                      ? "warning"
                      : "default"
                }
                text={summaryStats.embStatus?.badgeText ?? "未配置"}
              />
            </div>
            <div style={{ marginTop: 6, fontSize: 15, fontWeight: 600 }}>
              {summaryStats.embProvider}
            </div>
            <Typography.Text type="secondary" style={{ fontSize: 12, marginTop: 4, display: "block" }} ellipsis>
              {summaryStats.embProvider.toLowerCase() === "local"
                ? "本地内置哈希向量（零依赖）"
                : summaryStats.embModel || "使用默认嵌入模型"}
            </Typography.Text>
          </Card>
        </Col>
      </Row>

      {/* Filter & Navigation Bar */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 12,
        }}
      >
        <Segmented
          value={selectedCategory}
          onChange={(v) => setSelectedCategory(String(v))}
          options={[
            {
              value: "all",
              label: `全部 (${categoryCounts.all?.configured ?? 0}/${categoryCounts.all?.total ?? 0})`,
            },
            {
              value: "llm",
              label: `${CATEGORY_LABELS.llm} (${categoryCounts.llm?.configured ?? 0}/${categoryCounts.llm?.total ?? 0})`,
            },
            {
              value: "media",
              label: `${CATEGORY_LABELS.media} (${categoryCounts.media?.configured ?? 0}/${categoryCounts.media?.total ?? 0})`,
            },
            {
              value: "embedding",
              label: `${CATEGORY_LABELS.embedding} (${categoryCounts.embedding?.configured ?? 0}/${categoryCounts.embedding?.total ?? 0})`,
            },
            {
              value: "speech_sandbox",
              label: `${CATEGORY_LABELS.speech_sandbox} (${categoryCounts.speech_sandbox?.configured ?? 0}/${categoryCounts.speech_sandbox?.total ?? 0})`,
            },
          ]}
        />

        <Space wrap>
          <Select
            style={{ width: 112 }}
            value={statusFilter}
            onChange={(v) => setStatusFilter(v)}
            options={[
              { value: "all", label: "全部状态" },
              { value: "configured", label: "已配置" },
              { value: "unconfigured", label: "未配置" },
            ]}
          />
          <Input
            allowClear
            prefix={<SearchOutlined />}
            placeholder="搜索网关 / 模型 / 配置项"
            style={{ width: 220 }}
            value={searchKeyword}
            onChange={(e) => setSearchKeyword(e.target.value)}
          />
          <Button icon={<PictureOutlined />} onClick={() => navigate("/media-admin")}>
            平台媒体目录
          </Button>
        </Space>
      </div>

      {/* Main 2-Column Equal-Height Card Grid */}
      {settingsQuery.query.isLoading && !snapshot ? (
        <Card>
          <div style={{ textAlign: "center", padding: 64 }}>
            <Spin size="large" />
          </div>
        </Card>
      ) : filteredGroups.length === 0 ? (
        <Card>
          <Empty description="没有匹配的网关或配置卡片" />
        </Card>
      ) : (
        <Row gutter={[16, 16]}>
          {filteredGroups.map((group) => {
            const st = groupStatuses[group.id];
            const isLocalEmb =
              group.id === "embedding_main" &&
              String(itemsByKey["embedding_provider"]?.value ?? "local")
                .trim()
                .toLowerCase() === "local";

            return (
              <Col xs={24} lg={12} key={group.id} style={{ display: "flex" }}>
                <Card
                  hoverable
                  style={{
                    width: "100%",
                    display: "flex",
                    flexDirection: "column",
                  }}
                  styles={{
                    body: {
                      flex: 1,
                      display: "flex",
                      flexDirection: "column",
                      padding: "16px 20px",
                    },
                  }}
                >
                  {/* Card Header */}
                  <div
                    style={{
                      display: "flex",
                      alignItems: "flex-start",
                      justifyContent: "space-between",
                      gap: 12,
                      marginBottom: 12,
                    }}
                  >
                    <Space align="start" size={10} style={{ minWidth: 0 }}>
                      <div
                        style={{
                          width: 34,
                          height: 34,
                          borderRadius: token.borderRadius,
                          background: token.colorFillTertiary,
                          color: token.colorPrimary,
                          display: "flex",
                          alignItems: "center",
                          justifyContent: "center",
                          fontSize: 16,
                          flexShrink: 0,
                        }}
                      >
                        {getGroupIcon(group)}
                      </div>
                      <div style={{ minWidth: 0 }}>
                        <Typography.Text strong style={{ fontSize: 15, display: "block" }}>
                          {group.title}
                        </Typography.Text>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {group.subtitle}
                        </Typography.Text>
                      </div>
                    </Space>
                    <Space size={6} style={{ flexShrink: 0 }}>
                      <Badge
                        status={st?.tone ?? "default"}
                        text={<span style={{ fontSize: 12 }}>{st?.badgeText ?? "未配置"}</span>}
                      />
                      <Tag
                        color={getSourceTagColor(st?.source ?? "default")}
                        style={{ marginInlineEnd: 0 }}
                      >
                        {st?.sourceLabel ?? "默认值"}
                      </Tag>
                    </Space>
                  </div>

                  {/* Card Body Summary */}
                  <div style={{ flex: 1 }}>{renderCardSummary(group)}</div>

                  {/* Card Footer */}
                  <Divider style={{ margin: "12px 0 10px" }} />
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                    }}
                  >
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {st?.latestUpdatedAt
                        ? `更新于 ${formatDateTime(st.latestUpdatedAt)}`
                        : `${group.keys.length} 项配置`}
                    </Typography.Text>
                    <Space size={8}>
                      {group.probeTarget && (
                        <Tooltip title={isLocalEmb ? "local 模式无需联网探测" : undefined}>
                          <Button
                            size="small"
                            icon={<ThunderboltOutlined />}
                            disabled={isLocalEmb}
                            loading={probingTarget === group.probeTarget}
                            onClick={() => void handleProbeGroup(group, false)}
                          >
                            测试连通性
                          </Button>
                        </Tooltip>
                      )}
                      <Button
                        size="small"
                        type="primary"
                        icon={<SettingOutlined />}
                        onClick={() => openGroupDrawer(group.id)}
                      >
                        配置
                      </Button>
                    </Space>
                  </div>
                </Card>
              </Col>
            );
          })}
        </Row>
      )}

      {/* Focused Right-side Config Drawer */}
      <Drawer
        open={Boolean(activeGroup)}
        width={580}
        onClose={closeDrawer}
        destroyOnClose={false}
        title={
          activeGroup && (
            <Space size={8}>
              {getGroupIcon(activeGroup)}
              <span>{activeGroup.title}</span>
              {isDrawerDirty && (
                <Tag color="processing">未保存 {activePatch.changedKeys.length} 项</Tag>
              )}
            </Space>
          )
        }
        footer={
          activeGroup && (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 12,
              }}
            >
              <div>
                {activeDbKeys.length > 0 && (
                  <Popconfirm
                    title={`恢复「${activeGroup.title}」全部 ${activeDbKeys.length} 项为系统默认？`}
                    description="将删除数据库中保存的自定义配置，恢复为系统默认值。"
                    onConfirm={() => void handleResetKeys(activeDbKeys, activeGroup.title)}
                  >
                    <Button
                      icon={<UndoOutlined />}
                      loading={busyFieldKey === "__group__"}
                    >
                      本组恢复默认 ({activeDbKeys.length})
                    </Button>
                  </Popconfirm>
                )}
              </div>
              <Space>
                <Button onClick={closeDrawer}>
                  {isDrawerDirty ? "放弃修改" : "关闭"}
                </Button>
                <Button
                  type="primary"
                  icon={<SaveOutlined />}
                  loading={saving}
                  disabled={!isDrawerDirty}
                  onClick={() => void handleSaveDrawer()}
                >
                  {isDrawerDirty
                    ? `保存并热生效 (${activePatch.changedKeys.length})`
                    : "保存并热生效"}
                </Button>
              </Space>
            </div>
          )
        }
      >
        {activeGroup && (
          <div>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 16 }}>
              {activeGroup.subtitle}
            </Typography.Paragraph>

            {activeGroup.keys.map((key) => renderDrawerField(key))}

            {activeGroup.supportsMediaBindingSync && (
              <div
                style={{
                  padding: "10px 12px",
                  marginBottom: 16,
                  borderRadius: token.borderRadiusSM,
                  background: token.colorFillAlter,
                  border: `1px solid ${token.colorBorderSecondary}`,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 12,
                }}
              >
                <div style={{ fontSize: 13 }}>
                  <div>同步更新平台全局媒体绑定</div>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    修改网关 Base URL 时，同步更新匹配的 <code>app_id IS NULL</code> 绑定记录
                  </Typography.Text>
                </div>
                <Switch
                  checked={syncGlobalMediaBindings}
                  onChange={setSyncGlobalMediaBindings}
                />
              </div>
            )}

            {renderDrawerProbeSection()}
          </div>
        )}
      </Drawer>
    </Space>
  );
}
