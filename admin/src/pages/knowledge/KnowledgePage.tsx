import { useEffect, useState } from "react";
import {
  DeleteOutlined,
  EditOutlined,
  EyeOutlined,
  FileTextOutlined,
  InboxOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
  SyncOutlined,
} from "@ant-design/icons";
import { DeleteButton, List, useTable } from "@refinedev/antd";
import { useCreate, useUpdate } from "@refinedev/core";
import {
  Alert,
  Button,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Progress,
  Select,
  Space,
  Switch,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  Upload,
  message,
  theme,
} from "antd";
import type { UploadFile } from "antd/es/upload/interface";
import { RequireActiveApp } from "../../components/RequireActiveApp";
import { StatusTag } from "../../components/StatusTag";
import { apiRequest } from "../../lib/apiClient";
import { formatBytes, formatDateTime } from "../../lib/format";
import {
  BACKEND_CONTENT_MAX_CHARS,
  DEFAULT_MAX_UPLOAD_BYTES,
  DEFAULT_SPLIT_PART_MAX_CHARS,
  SUPPORTED_KB_FILE_ACCEPT,
  buildSplitPartMetadata,
  classifyFileForIngest,
  extractDocumentError,
  parseMetadataJsonInput,
  splitLargeDocumentText,
} from "../../lib/knowledgeIngestHelpers";
import type {
  FileRecord,
  KnowledgeBaseRecord,
  KnowledgeChunkRecord,
  KnowledgeDocumentRecord,
} from "../../types/api";

interface SearchHit {
  chunk_id?: string;
  document_id?: string;
  chunk_index?: number;
  title?: string;
  content: string;
  score?: number;
  metadata?: Record<string, unknown>;
  prev_chunk?: string;
  next_chunk?: string;
}

interface IngestProgressState {
  current: number;
  total: number;
  label: string;
}

function makeSplitGroupId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `split-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function extractOriginFile(item: UploadFile): File | null {
  if (item.originFileObj instanceof File) {
    return item.originFileObj;
  }
  if (typeof File !== "undefined" && item instanceof File) {
    return item;
  }
  return null;
}

function stripFileExtension(filename: string): string {
  const trimmed = filename.trim();
  const dot = trimmed.lastIndexOf(".");
  return dot > 0 ? trimmed.slice(0, dot) : trimmed || "Untitled Document";
}

export function KnowledgePage() {
  const { token } = theme.useToken();
  const [kbModalOpen, setKbModalOpen] = useState(false);
  const [editingKb, setEditingKb] = useState<KnowledgeBaseRecord | null>(null);
  const [activeKb, setActiveKb] = useState<KnowledgeBaseRecord | null>(null);
  const [docs, setDocs] = useState<KnowledgeDocumentRecord[]>([]);
  const [docsLoading, setDocsLoading] = useState(false);

  const [ingestOpen, setIngestOpen] = useState(false);
  const [ingestTab, setIngestTab] = useState<"file" | "text">("file");
  const [selectedFiles, setSelectedFiles] = useState<UploadFile[]>([]);
  const [singleFileTitle, setSingleFileTitle] = useState("");
  const [textTitle, setTextTitle] = useState("");
  const [textContent, setTextContent] = useState("");
  const [autoSplit, setAutoSplit] = useState(true);
  const [asyncIngest, setAsyncIngest] = useState(true);
  const [deduplicate, setDeduplicate] = useState(true);
  const [contextualEnrichment, setContextualEnrichment] = useState(false);
  const [metadataJson, setMetadataJson] = useState("");
  const [ingesting, setIngesting] = useState(false);
  const [ingestProgress, setIngestProgress] = useState<IngestProgressState | null>(null);

  const [chunksModalOpen, setChunksModalOpen] = useState(false);
  const [chunksLoading, setChunksLoading] = useState(false);
  const [chunksDoc, setChunksDoc] = useState<KnowledgeDocumentRecord | null>(null);
  const [chunksList, setChunksList] = useState<KnowledgeChunkRecord[]>([]);

  const [editDocModalOpen, setEditDocModalOpen] = useState(false);
  const [editingDoc, setEditingDoc] = useState<KnowledgeDocumentRecord | null>(null);
  const [editDocTitle, setEditDocTitle] = useState("");
  const [editDocMetaJson, setEditDocMetaJson] = useState("");
  const [savingDoc, setSavingDoc] = useState(false);

  const [searchOpen, setSearchOpen] = useState(false);
  const [searchResults, setSearchResults] = useState<SearchHit[]>([]);
  const [searching, setSearching] = useState(false);

  const [kbForm] = Form.useForm();
  const [searchForm] = Form.useForm();

  const { tableProps } = useTable<KnowledgeBaseRecord>({
    resource: "knowledge-bases",
    pagination: { pageSize: 10 },
  });

  const { mutate: createKb, mutation: createMutation } = useCreate<KnowledgeBaseRecord>();
  const { mutate: updateKb, mutation: updateMutation } = useUpdate<KnowledgeBaseRecord>();

  const hasProcessingDocs = docs.some((d) => d.status === "processing");
  const isDocsDrawerOpen = Boolean(activeKb) && !searchOpen;

  const loadDocs = async (kb: KnowledgeBaseRecord, silent = false) => {
    setActiveKb(kb);
    if (!silent) {
      setDocsLoading(true);
    }
    try {
      const list = await apiRequest<KnowledgeDocumentRecord[]>(
        `/v1/knowledge-bases/${kb.id}/documents?limit=200`,
        { plane: "app" },
      );
      setDocs(list);
    } catch (err) {
      if (!silent) {
        message.error(err instanceof Error ? err.message : "加载文档失败");
      }
    } finally {
      if (!silent) {
        setDocsLoading(false);
      }
    }
  };

  useEffect(() => {
    if (!isDocsDrawerOpen || !activeKb?.id || !hasProcessingDocs) {
      return undefined;
    }
    const kbId = activeKb.id;
    let cancelled = false;
    let inFlight = false;

    const timer = window.setInterval(() => {
      if (inFlight || cancelled) return;
      inFlight = true;
      void apiRequest<KnowledgeDocumentRecord[]>(
        `/v1/knowledge-bases/${kbId}/documents?limit=200`,
        { plane: "app" },
      )
        .then((list) => {
          if (!cancelled) {
            setDocs(list);
          }
        })
        .catch(() => {
          // Keep polling quietly on transient network hiccups; user can click 刷新.
        })
        .finally(() => {
          inFlight = false;
        });
    }, 3000);

    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [isDocsDrawerOpen, activeKb?.id, hasProcessingDocs]);

  const openCreateKbModal = () => {
    setEditingKb(null);
    kbForm.resetFields();
    kbForm.setFieldsValue({ name: "", description: "", chunk_size: 800, chunk_overlap: 120 });
    setKbModalOpen(true);
  };

  const openEditKbModal = (kb: KnowledgeBaseRecord) => {
    setEditingKb(kb);
    kbForm.setFieldsValue({
      name: kb.name,
      description: kb.description ?? "",
      chunk_size: kb.chunk_size,
      chunk_overlap: kb.chunk_overlap,
    });
    setKbModalOpen(true);
  };

  const handleSaveKb = (values: {
    name: string;
    description?: string;
    chunk_size: number;
    chunk_overlap: number;
  }) => {
    if (editingKb) {
      updateKb(
        {
          resource: "knowledge-bases",
          id: editingKb.id,
          values,
          successNotification: { message: "知识库配置已更新", type: "success" },
        },
        {
          onSuccess: (res) => {
            if (activeKb?.id === editingKb.id && res?.data) {
              setActiveKb(res.data);
            }
            setKbModalOpen(false);
            setEditingKb(null);
            kbForm.resetFields();
          },
        },
      );
      return;
    }

    createKb(
      {
        resource: "knowledge-bases",
        values,
        successNotification: { message: "知识库创建成功", type: "success" },
      },
      {
        onSuccess: () => {
          setKbModalOpen(false);
          kbForm.resetFields();
        },
      },
    );
  };

  const resetIngestModalState = () => {
    setIngestTab("file");
    setSelectedFiles([]);
    setSingleFileTitle("");
    setTextTitle("");
    setTextContent("");
    setAutoSplit(true);
    setAsyncIngest(true);
    setDeduplicate(true);
    setContextualEnrichment(false);
    setMetadataJson("");
    setIngestProgress(null);
  };

  const handleCloseIngestModal = () => {
    if (ingesting) return;
    setIngestOpen(false);
  };

  const handleIngestSubmit = async () => {
    if (!activeKb || ingesting) return;

    let baseMetadata: Record<string, unknown>;
    try {
      baseMetadata = parseMetadataJsonInput(metadataJson);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "元数据 JSON 格式错误");
      return;
    }

    if (ingestTab === "file") {
      if (selectedFiles.length === 0) {
        message.warning("请先选择至少一个文件");
        return;
      }

      const oversizedBinary = selectedFiles.find((item) => {
        const raw = extractOriginFile(item);
        const info = raw ?? { name: item.name, size: item.size ?? 0, type: item.type };
        return classifyFileForIngest(info, DEFAULT_MAX_UPLOAD_BYTES) === "too_large_binary";
      });
      if (oversizedBinary) {
        message.error(
          `文件「${oversizedBinary.name}」超过 10 MiB 二进制上传上限，请拆分或转为 Markdown/TXT 后再导入`,
        );
        return;
      }

      setIngesting(true);
      let succeededCount = 0;
      const failedItems: string[] = [];

      try {
        for (let fIdx = 0; fIdx < selectedFiles.length; fIdx += 1) {
          const item = selectedFiles[fIdx];
          const fileObj = extractOriginFile(item);
          if (!fileObj) {
            failedItems.push(`${item.name}: 无法读取文件内容`);
            continue;
          }

          const route = classifyFileForIngest(fileObj, DEFAULT_MAX_UPLOAD_BYTES);
          const resolvedTitle =
            selectedFiles.length === 1 && singleFileTitle.trim()
              ? singleFileTitle.trim()
              : fileObj.name;

          try {
            if (route === "file_upload") {
              setIngestProgress({
                current: fIdx + 1,
                total: selectedFiles.length,
                label: `正在上传文件 ${fIdx + 1}/${selectedFiles.length}: ${fileObj.name}`,
              });
              const formData = new FormData();
              formData.append("file", fileObj);
              formData.append("purpose", "knowledge_base");
              const uploaded = await apiRequest<FileRecord>("/v1/files", {
                method: "POST",
                plane: "app",
                body: formData,
              });

              setIngestProgress({
                current: fIdx + 1,
                total: selectedFiles.length,
                label: `正在提交入库 ${fIdx + 1}/${selectedFiles.length}: ${resolvedTitle}`,
              });
              await apiRequest<KnowledgeDocumentRecord>(
                `/v1/knowledge-bases/${activeKb.id}/documents`,
                {
                  method: "POST",
                  plane: "app",
                  json: {
                    title: resolvedTitle.slice(0, 255),
                    source_file_id: uploaded.id,
                    source_type: "file",
                    async_ingest: asyncIngest,
                    deduplicate,
                    contextual_enrichment: contextualEnrichment,
                    metadata: baseMetadata,
                  },
                },
              );
              succeededCount += 1;
            } else {
              setIngestProgress({
                current: fIdx + 1,
                total: selectedFiles.length,
                label: `正在读取并拆分超大文本文件: ${fileObj.name}`,
              });
              const rawText = await fileObj.text();
              const baseSplitTitle =
                selectedFiles.length === 1 && singleFileTitle.trim()
                  ? singleFileTitle.trim()
                  : stripFileExtension(fileObj.name);
              const parts = splitLargeDocumentText(rawText, {
                baseTitle: baseSplitTitle,
                maxPartChars: DEFAULT_SPLIT_PART_MAX_CHARS,
              });
              if (parts.length === 0) {
                throw new Error("文件内容为空");
              }

              const groupId = makeSplitGroupId();
              for (let pIdx = 0; pIdx < parts.length; pIdx += 1) {
                const part = parts[pIdx];
                setIngestProgress({
                  current: pIdx + 1,
                  total: parts.length,
                  label: `正在提交「${fileObj.name}」分片 ${part.index}/${part.total}`,
                });
                await apiRequest<KnowledgeDocumentRecord>(
                  `/v1/knowledge-bases/${activeKb.id}/documents`,
                  {
                    method: "POST",
                    plane: "app",
                    json: {
                      title: part.title,
                      content: part.content,
                      source_type: "text",
                      async_ingest: true,
                      deduplicate,
                      metadata: buildSplitPartMetadata(baseMetadata, {
                        splitGroupId: groupId,
                        sourceTitle: baseSplitTitle,
                        partIndex: part.index,
                        partTotal: part.total,
                        sourceFilename: fileObj.name,
                      }),
                    },
                  },
                );
                succeededCount += 1;
              }
            }
          } catch (err) {
            failedItems.push(
              `${fileObj.name}: ${err instanceof Error ? err.message : "入库失败"}`,
            );
          }
        }

        await loadDocs(activeKb);
        if (failedItems.length === 0) {
          message.success(
            asyncIngest
              ? `已成功提交 ${succeededCount} 份文档异步入库任务`
              : `已成功导入 ${succeededCount} 份文档`,
          );
          setIngestOpen(false);
          resetIngestModalState();
        } else {
          message.warning(
            `成功 ${succeededCount} 份，失败 ${failedItems.length} 项：${failedItems[0]}`,
          );
        }
      } finally {
        setIngesting(false);
        setIngestProgress(null);
      }
      return;
    }

    // Text paste tab
    const trimmedTitle = textTitle.trim();
    const trimmedContent = textContent.trim();
    if (!trimmedTitle) {
      message.warning("请输入文档标题");
      return;
    }
    if (!trimmedContent) {
      message.warning("请输入正文内容");
      return;
    }

    const mustSplit = trimmedContent.length > BACKEND_CONTENT_MAX_CHARS;
    const shouldSplit =
      mustSplit || (autoSplit && trimmedContent.length > DEFAULT_SPLIT_PART_MAX_CHARS);

    setIngesting(true);
    try {
      if (!shouldSplit) {
        setIngestProgress({
          current: 1,
          total: 1,
          label: `正在提交文档: ${trimmedTitle}`,
        });
        await apiRequest<KnowledgeDocumentRecord>(
          `/v1/knowledge-bases/${activeKb.id}/documents`,
          {
            method: "POST",
            plane: "app",
            json: {
              title: trimmedTitle.slice(0, 255),
              content: trimmedContent,
              source_type: "text",
              async_ingest: asyncIngest,
              deduplicate,
              metadata: baseMetadata,
            },
          },
        );
        message.success(asyncIngest ? "文档异步入库任务已提交" : "文档导入成功");
        setIngestOpen(false);
        resetIngestModalState();
        await loadDocs(activeKb);
        return;
      }

      const parts = splitLargeDocumentText(trimmedContent, {
        baseTitle: trimmedTitle,
        maxPartChars: DEFAULT_SPLIT_PART_MAX_CHARS,
      });
      const groupId = makeSplitGroupId();
      let succeededCount = 0;
      const failedItems: string[] = [];

      for (let i = 0; i < parts.length; i += 1) {
        const part = parts[i];
        setIngestProgress({
          current: i + 1,
          total: parts.length,
          label: `正在提交分片 ${part.index}/${part.total}: ${part.title}`,
        });
        try {
          await apiRequest<KnowledgeDocumentRecord>(
            `/v1/knowledge-bases/${activeKb.id}/documents`,
            {
              method: "POST",
              plane: "app",
              json: {
                title: part.title,
                content: part.content,
                source_type: "text",
                async_ingest: parts.length > 1 ? true : asyncIngest,
                deduplicate,
                metadata: buildSplitPartMetadata(baseMetadata, {
                  splitGroupId: groupId,
                  sourceTitle: trimmedTitle,
                  partIndex: part.index,
                  partTotal: part.total,
                }),
              },
            },
          );
          succeededCount += 1;
        } catch (err) {
          failedItems.push(
            `Part ${part.index}/${part.total}: ${err instanceof Error ? err.message : "提交失败"}`,
          );
        }
      }

      await loadDocs(activeKb);
      if (failedItems.length === 0) {
        message.success(`已自动拆分为 ${succeededCount} 份文档并提交异步入库`);
        setIngestOpen(false);
        resetIngestModalState();
      } else {
        message.warning(
          `已提交 ${succeededCount}/${parts.length} 个分片，失败 ${failedItems.length} 个：${failedItems[0]}`,
        );
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "入库失败");
    } finally {
      setIngesting(false);
      setIngestProgress(null);
    }
  };

  const handleReindexKb = async (kb: KnowledgeBaseRecord) => {
    try {
      const res = await apiRequest<{ queued_documents: number }>(
        `/v1/knowledge-bases/${kb.id}/reindex?async_ingest=true`,
        {
          method: "POST",
          plane: "app",
        },
      );
      message.success(`已提交全库重建索引任务（共 ${res.queued_documents} 份文档）`);
      if (activeKb?.id === kb.id) {
        await loadDocs(kb);
      }
    } catch (err) {
      message.error(err instanceof Error ? err.message : "全库重建索引失败");
    }
  };

  const handleOpenChunks = async (doc: KnowledgeDocumentRecord) => {
    if (!activeKb) return;
    setChunksDoc(doc);
    setChunksList([]);
    setChunksModalOpen(true);
    setChunksLoading(true);
    try {
      const rows = await apiRequest<KnowledgeChunkRecord[]>(
        `/v1/knowledge-bases/${activeKb.id}/documents/${doc.id}/chunks?limit=200`,
        { plane: "app" },
      );
      setChunksList(rows);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "加载切片失败");
    } finally {
      setChunksLoading(false);
    }
  };

  const handleOpenEditDoc = (doc: KnowledgeDocumentRecord) => {
    setEditingDoc(doc);
    setEditDocTitle(doc.title);
    setEditDocMetaJson(JSON.stringify(doc.metadata || {}, null, 2));
    setEditDocModalOpen(true);
  };

  const handleSaveDocMeta = async () => {
    if (!activeKb || !editingDoc) return;
    let parsedMeta: Record<string, unknown>;
    try {
      parsedMeta = parseMetadataJsonInput(editDocMetaJson);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "元数据 JSON 格式错误");
      return;
    }
    setSavingDoc(true);
    try {
      await apiRequest(`/v1/knowledge-bases/${activeKb.id}/documents/${editingDoc.id}`, {
        method: "PATCH",
        plane: "app",
        json: {
          title: editDocTitle.trim() || editingDoc.title,
          metadata: parsedMeta,
        },
      });
      message.success("文档元数据已更新");
      setEditDocModalOpen(false);
      setEditingDoc(null);
      await loadDocs(activeKb);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "更新文档失败");
    } finally {
      setSavingDoc(false);
    }
  };

  const handleReindex = async (docId: string) => {
    if (!activeKb) return;
    try {
      await apiRequest(
        `/v1/knowledge-bases/${activeKb.id}/documents/${docId}/reindex?async_ingest=true`,
        {
          method: "POST",
          plane: "app",
        },
      );
      message.success("已提交异步重建索引任务");
      await loadDocs(activeKb);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "重建索引失败");
    }
  };

  const handleDeleteDoc = async (docId: string) => {
    if (!activeKb) return;
    try {
      await apiRequest(`/v1/knowledge-bases/${activeKb.id}/documents/${docId}`, {
        method: "DELETE",
        plane: "app",
      });
      message.success("文档已删除");
      await loadDocs(activeKb);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "删除失败");
    }
  };

  const handleSearch = async (values: {
    query: string;
    top_k: number;
    fusion_mode?: "weighted" | "rrf";
    score_threshold?: number;
    expand_neighbors?: boolean;
    filters_json?: string;
  }) => {
    if (!activeKb) return;
    let filters: Record<string, unknown>;
    try {
      filters = parseMetadataJsonInput(values.filters_json);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "过滤条件 JSON 格式错误");
      return;
    }

    setSearching(true);
    try {
      const payload: Record<string, unknown> = {
        query: values.query,
        top_k: values.top_k,
        fusion_mode: values.fusion_mode || "weighted",
      };
      if (typeof values.score_threshold === "number") {
        payload.score_threshold = values.score_threshold;
      }
      if (typeof values.expand_neighbors === "boolean") {
        payload.expand_neighbors = values.expand_neighbors;
      }
      if (Object.keys(filters).length > 0) {
        payload.filters = filters;
      }
      const hits = await apiRequest<SearchHit[]>(
        `/v1/knowledge-bases/${activeKb.id}/search`,
        {
          method: "POST",
          plane: "app",
          json: payload,
        },
      );
      setSearchResults(hits);
    } catch (err) {
      message.error(err instanceof Error ? err.message : "检索失败");
    } finally {
      setSearching(false);
    }
  };

  const textLen = textContent.trim().length;
  const exceedsBackendLimit = textLen > BACKEND_CONTENT_MAX_CHARS;
  const estimatedParts =
    textLen > 0 ? Math.ceil(textLen / DEFAULT_SPLIT_PART_MAX_CHARS) : 0;

  return (
    <RequireActiveApp>
      <List
        title="知识库与 RAG 管理 (/v1/knowledge-bases)"
        headerButtons={
          <Button type="primary" icon={<PlusOutlined />} onClick={openCreateKbModal}>
            新建知识库
          </Button>
        }
      >
        <Table {...tableProps} rowKey="id">
          <Table.Column<KnowledgeBaseRecord>
            title="知识库名称"
            dataIndex="name"
            render={(v: string, r) => (
              <div>
                <strong>{v}</strong>
                <div style={{ fontSize: 12, color: "#8c8c8c" }}>{r.description || "-"}</div>
              </div>
            )}
          />
          <Table.Column<KnowledgeBaseRecord>
            title="分块配置"
            render={(_, r) => (
              <Space direction="vertical" size={2}>
                <span>
                  size={r.chunk_size} / overlap={r.chunk_overlap}
                </span>
                <Tag color={r.embedding_provider && r.embedding_provider !== "local" ? "geekblue" : "default"} style={{ margin: 0, width: "fit-content" }}>
                  {r.embedding_provider || "local"}
                  {r.embedding_model ? ` · ${r.embedding_model}` : ""}
                  {r.embedding_dim ? ` (${r.embedding_dim}d)` : ""}
                </Tag>
              </Space>
            )}
          />
          <Table.Column<KnowledgeBaseRecord>
            title="状态"
            dataIndex="is_active"
            render={(v: boolean, r) => (
              <Switch
                checked={v}
                size="small"
                onChange={(checked) =>
                  updateKb({
                    resource: "knowledge-bases",
                    id: r.id,
                    values: { is_active: checked },
                  })
                }
              />
            )}
          />
          <Table.Column<KnowledgeBaseRecord>
            title="创建时间"
            dataIndex="created_at"
            render={(v: string) => formatDateTime(v)}
          />
          <Table.Column<KnowledgeBaseRecord>
            title="操作"
            render={(_, record) => (
              <Space size="small">
                <Button
                  size="small"
                  icon={<EditOutlined />}
                  onClick={() => openEditKbModal(record)}
                >
                  编辑
                </Button>
                <Button
                  size="small"
                  icon={<FileTextOutlined />}
                  onClick={() => {
                    setSearchOpen(false);
                    void loadDocs(record);
                  }}
                >
                  文档管理
                </Button>
                <Button
                  size="small"
                  icon={<SearchOutlined />}
                  onClick={() => {
                    setActiveKb(record);
                    setSearchResults([]);
                    setSearchOpen(true);
                  }}
                >
                  检索测试
                </Button>
                <Popconfirm
                  title="确认重建此知识库下的全部文档索引？"
                  onConfirm={() => void handleReindexKb(record)}
                >
                  <Button size="small" icon={<SyncOutlined />}>
                    全库重索引
                  </Button>
                </Popconfirm>
                <DeleteButton hideText size="small" recordItemId={record.id} />
              </Space>
            )}
          />
        </Table>
      </List>

      <Modal
        title={editingKb ? `编辑知识库 — ${editingKb.name}` : "新建知识库"}
        open={kbModalOpen}
        onOk={() => kbForm.submit()}
        onCancel={() => {
          setKbModalOpen(false);
          setEditingKb(null);
        }}
        confirmLoading={editingKb ? updateMutation.isPending : createMutation.isPending}
      >
        <Form
          form={kbForm}
          layout="vertical"
          initialValues={{ chunk_size: 800, chunk_overlap: 120 }}
          onFinish={handleSaveKb}
        >
          <Form.Item name="name" label="知识库名称" rules={[{ required: true }]}>
            <Input placeholder="产品帮助文档库" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input />
          </Form.Item>
          <Space size={12}>
            <Form.Item name="chunk_size" label="Chunk Size">
              <InputNumber min={100} max={8000} />
            </Form.Item>
            <Form.Item name="chunk_overlap" label="Chunk Overlap">
              <InputNumber min={0} max={2000} />
            </Form.Item>
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            提示：大文档建议 chunk_size=1200~1500，overlap=120~200（减少切片碎片与向量计算耗时）。
          </Typography.Text>
        </Form>
      </Modal>

      <Drawer
        title={
          <Space>
            <span>{`文档列表 — ${activeKb?.name || ""}`}</span>
            {hasProcessingDocs && (
              <Tag color="processing" icon={<SyncOutlined spin />}>
                后台索引中，自动刷新
              </Tag>
            )}
          </Space>
        }
        width={840}
        open={isDocsDrawerOpen}
        onClose={() => setActiveKb(null)}
        extra={
          <Space>
            <Button icon={<ReloadOutlined />} onClick={() => activeKb && void loadDocs(activeKb)}>
              刷新
            </Button>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => {
                resetIngestModalState();
                setIngestOpen(true);
              }}
            >
              导入文档
            </Button>
          </Space>
        }
      >
        <Table
          size="small"
          rowKey="id"
          loading={docsLoading}
          dataSource={docs}
          pagination={{ pageSize: 10 }}
          columns={[
            {
              title: "标题",
              dataIndex: "title",
              render: (v: string, doc: KnowledgeDocumentRecord) => {
                const errMsg = extractDocumentError(doc);
                const partTotal = Number(doc.metadata?.split_part_total);
                const partIndex = Number(doc.metadata?.split_part_index);
                const hasSplitInfo =
                  Number.isFinite(partTotal) && partTotal > 1 && Number.isFinite(partIndex);
                return (
                  <div>
                    <Space size={6} wrap>
                      <span>{v}</span>
                      {hasSplitInfo && (
                        <Tag color="purple">
                          分片 {partIndex}/{partTotal}
                        </Tag>
                      )}
                    </Space>
                    {errMsg && (
                      <div style={{ marginTop: 2 }}>
                        <Typography.Text type="danger" style={{ fontSize: 12 }}>
                          {errMsg}
                        </Typography.Text>
                      </div>
                    )}
                  </div>
                );
              },
            },
            {
              title: "来源",
              dataIndex: "source_type",
              width: 90,
              render: (v: string, doc: KnowledgeDocumentRecord) =>
                doc.source_file_id ? (
                  <Tooltip title={`source_file_id: ${doc.source_file_id}`}>
                    <Tag color="blue">{v}</Tag>
                  </Tooltip>
                ) : (
                  <Tag>{v}</Tag>
                ),
            },
            {
              title: "状态",
              dataIndex: "status",
              width: 110,
              render: (v: string, doc: KnowledgeDocumentRecord) => {
                const errMsg = extractDocumentError(doc);
                return errMsg ? (
                  <Tooltip title={errMsg}>
                    <span>
                      <StatusTag value={v} />
                    </span>
                  </Tooltip>
                ) : (
                  <StatusTag value={v} />
                );
              },
            },
            { title: "分块数", dataIndex: "chunk_count", width: 80 },
            {
              title: "更新时间",
              dataIndex: "updated_at",
              width: 160,
              render: (v: string) => formatDateTime(v),
            },
            {
              title: "操作",
              width: 240,
              render: (_: unknown, doc: KnowledgeDocumentRecord) => (
                <Space size="small">
                  <Button
                    size="small"
                    icon={<EyeOutlined />}
                    disabled={doc.chunk_count === 0}
                    onClick={() => void handleOpenChunks(doc)}
                  >
                    切片
                  </Button>
                  <Button
                    size="small"
                    icon={<EditOutlined />}
                    onClick={() => handleOpenEditDoc(doc)}
                  >
                    编辑
                  </Button>
                  <Button
                    size="small"
                    disabled={doc.status === "processing"}
                    onClick={() => void handleReindex(doc.id)}
                  >
                    重索引
                  </Button>
                  <Popconfirm title="确认删除文档？" onConfirm={() => void handleDeleteDoc(doc.id)}>
                    <Button size="small" danger icon={<DeleteOutlined />} />
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      </Drawer>

      <Modal
        title="导入文档到知识库"
        open={ingestOpen}
        onOk={() => void handleIngestSubmit()}
        onCancel={handleCloseIngestModal}
        confirmLoading={ingesting}
        maskClosable={!ingesting}
        closable={!ingesting}
        cancelButtonProps={{ disabled: ingesting }}
        okText={ingesting ? "提交中..." : "开始导入"}
        width={700}
      >
        <Tabs
          activeKey={ingestTab}
          onChange={(key) => setIngestTab(key as "file" | "text")}
          items={[
            {
              key: "file",
              label: "上传文件（推荐大文档）",
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  <Alert
                    type="info"
                    showIcon
                    message="大文档推荐走文件直传（POST /v1/files → source_file_id）"
                    description={
                      <ul style={{ margin: "4px 0 0 16px", padding: 0, fontSize: 12 }}>
                        <li>支持 TXT / Markdown / PDF / DOCX / HTML / CSV / JSON / 图片(OCR)。</li>
                        <li>
                          单文件 ≤ 10 MiB 将经 <code>/v1/files</code> 上传并绑定入库，不受 100 万字符 JSON 校验上限限制。
                        </li>
                        <li>超过 10 MiB 的纯文本/Markdown/JSON/CSV/HTML 文件将自动在前端按章节拆分为多份文档并批量异步入库。</li>
                      </ul>
                    }
                  />
                  <Upload.Dragger
                    multiple
                    disabled={ingesting}
                    accept={SUPPORTED_KB_FILE_ACCEPT}
                    fileList={selectedFiles}
                    beforeUpload={() => false}
                    onChange={({ fileList }) => setSelectedFiles(fileList)}
                    showUploadList={false}
                  >
                    <p className="ant-upload-drag-icon">
                      <InboxOutlined />
                    </p>
                    <p className="ant-upload-text">点击或拖拽文件到此区域（支持多选）</p>
                    <p className="ant-upload-hint">
                      支持 {SUPPORTED_KB_FILE_ACCEPT.replace(/,/g, " / ")}
                    </p>
                  </Upload.Dragger>

                  {selectedFiles.length > 0 && (
                    <Space direction="vertical" style={{ width: "100%" }} size={6}>
                      {selectedFiles.map((item) => {
                        const fileObj = extractOriginFile(item);
                        const info = fileObj ?? {
                          name: item.name,
                          size: item.size ?? 0,
                          type: item.type,
                        };
                        const route = classifyFileForIngest(info, DEFAULT_MAX_UPLOAD_BYTES);
                        return (
                          <div
                            key={item.uid}
                            style={{
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "space-between",
                              gap: 8,
                              padding: "6px 10px",
                              borderRadius: 6,
                              border: `1px solid ${token.colorBorderSecondary}`,
                              background: token.colorFillAlter,
                            }}
                          >
                            <div style={{ minWidth: 0, flex: 1 }}>
                              <Typography.Text ellipsis style={{ maxWidth: 320, display: "block" }}>
                                {info.name}
                              </Typography.Text>
                              <Space size={6} style={{ marginTop: 2 }}>
                                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                                  {formatBytes(info.size)}
                                </Typography.Text>
                                {route === "file_upload" && (
                                  <Tag color="blue" style={{ margin: 0 }}>
                                    文件直传 (/v1/files)
                                  </Tag>
                                )}
                                {route === "client_text_split" && (
                                  <Tag color="orange" style={{ margin: 0 }}>
                                    &gt;10 MiB，自动按章节拆分
                                  </Tag>
                                )}
                                {route === "too_large_binary" && (
                                  <Tag color="red" style={{ margin: 0 }}>
                                    超过 10 MiB 二进制上限，请拆分或转为 Markdown/TXT
                                  </Tag>
                                )}
                              </Space>
                            </div>
                            <Button
                              size="small"
                              type="text"
                              danger
                              disabled={ingesting}
                              icon={<DeleteOutlined />}
                              onClick={() =>
                                setSelectedFiles((prev) => prev.filter((f) => f.uid !== item.uid))
                              }
                            />
                          </div>
                        );
                      })}
                    </Space>
                  )}

                  {selectedFiles.length === 1 && (
                    <div>
                      <Typography.Text style={{ display: "block", marginBottom: 4 }}>
                        文档标题（可选，默认使用文件名）
                      </Typography.Text>
                      <Input
                        disabled={ingesting}
                        placeholder={selectedFiles[0].name}
                        value={singleFileTitle}
                        onChange={(e) => setSingleFileTitle(e.target.value)}
                      />
                    </div>
                  )}
                </Space>
              ),
            },
            {
              key: "text",
              label: "粘贴文本",
              children: (
                <Space direction="vertical" style={{ width: "100%" }} size={12}>
                  <div>
                    <Typography.Text style={{ display: "block", marginBottom: 4 }}>
                      <span style={{ color: token.colorError }}>*</span> 文档标题
                    </Typography.Text>
                    <Input
                      disabled={ingesting}
                      placeholder="例如：产品操作手册"
                      value={textTitle}
                      onChange={(e) => setTextTitle(e.target.value)}
                    />
                  </div>
                  <div>
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                        marginBottom: 4,
                      }}
                    >
                      <Typography.Text>
                        <span style={{ color: token.colorError }}>*</span> 正文内容
                      </Typography.Text>
                      <Typography.Text
                        type={exceedsBackendLimit ? "warning" : "secondary"}
                        style={{ fontSize: 12 }}
                      >
                        当前 {textLen.toLocaleString()} 字符
                      </Typography.Text>
                    </div>
                    <Input.TextArea
                      rows={8}
                      disabled={ingesting}
                      placeholder="粘贴 Markdown / 纯文本内容..."
                      value={textContent}
                      onChange={(e) => setTextContent(e.target.value)}
                    />
                  </div>

                  <Space align="center">
                    <Switch
                      disabled={ingesting || exceedsBackendLimit}
                      checked={exceedsBackendLimit ? true : autoSplit}
                      onChange={setAutoSplit}
                    />
                    <span>超长文本自动按章节拆分（每片约 20 万字符）</span>
                  </Space>

                  {exceedsBackendLimit && (
                    <Alert
                      type="warning"
                      showIcon
                      message={`正文超过单次接口 1,000,000 字符上限，将自动按章节拆分为约 ${estimatedParts} 份文档并批量异步入库`}
                    />
                  )}
                  {!exceedsBackendLimit &&
                    autoSplit &&
                    textLen > DEFAULT_SPLIT_PART_MAX_CHARS && (
                      <Alert
                        type="info"
                        showIcon
                        message={`正文较长，已开启自动拆分：提交时将按章节拆分为约 ${estimatedParts} 份文档并异步入库，提升索引稳定性与检索精度`}
                      />
                    )}
                </Space>
              ),
            },
          ]}
        />

        <div
          style={{
            marginTop: 16,
            paddingTop: 14,
            borderTop: `1px solid ${token.colorBorderSecondary}`,
          }}
        >
          <Space direction="vertical" style={{ width: "100%" }} size={12}>
            <Space size={24} wrap>
              <Space>
                <Switch
                  disabled={ingesting}
                  checked={asyncIngest}
                  onChange={setAsyncIngest}
                />
                <span>异步后台切分入库</span>
              </Space>
              <Space>
                <Switch
                  disabled={ingesting}
                  checked={deduplicate}
                  onChange={setDeduplicate}
                />
                <span>按内容哈希自动去重</span>
              </Space>
              <Space>
                <Switch
                  disabled={ingesting}
                  checked={contextualEnrichment}
                  onChange={setContextualEnrichment}
                />
                <span>上下文增强切块 (LLM)</span>
              </Space>
            </Space>
            <div>
              <Typography.Text style={{ display: "block", marginBottom: 4 }}>
                自定义元数据 JSON（可选，用于检索过滤）
              </Typography.Text>
              <Input.TextArea
                rows={2}
                disabled={ingesting}
                placeholder='{"category": "manual", "version": "v1"}'
                value={metadataJson}
                onChange={(e) => setMetadataJson(e.target.value)}
              />
            </div>
            {ingestProgress && (
              <div>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {ingestProgress.label}
                </Typography.Text>
                <Progress
                  percent={Math.round(
                    (ingestProgress.current / Math.max(1, ingestProgress.total)) * 100,
                  )}
                  size="small"
                  status="active"
                />
              </div>
            )}
          </Space>
        </div>
      </Modal>

      <Drawer
        title={`RAG 混合语义检索 — ${activeKb?.name || ""}`}
        width={680}
        open={Boolean(activeKb) && searchOpen}
        onClose={() => {
          setSearchOpen(false);
          setActiveKb(null);
        }}
      >
        <Form
          form={searchForm}
          layout="vertical"
          initialValues={{ top_k: 5, fusion_mode: "weighted", expand_neighbors: true }}
          onFinish={(v) => void handleSearch(v)}
          style={{ marginBottom: 16 }}
        >
          <Space.Compact style={{ width: "100%" }}>
            <Form.Item name="query" rules={[{ required: true }]} noStyle>
              <Input placeholder="输入查询问题..." />
            </Form.Item>
            <Form.Item name="top_k" noStyle>
              <InputNumber min={1} max={50} style={{ width: 90 }} addonBefore="Top" />
            </Form.Item>
            <Button type="primary" htmlType="submit" loading={searching} icon={<SearchOutlined />}>
              检索
            </Button>
          </Space.Compact>
          <Space wrap style={{ marginTop: 12 }} size={16}>
            <Form.Item name="fusion_mode" label="融合模式" style={{ marginBottom: 0 }}>
              <Select
                style={{ width: 130 }}
                options={[
                  { value: "weighted", label: "Weighted" },
                  { value: "rrf", label: "RRF" },
                ]}
              />
            </Form.Item>
            <Form.Item name="score_threshold" label="最小分数阈值" style={{ marginBottom: 0 }}>
              <InputNumber min={0} max={1} step={0.05} style={{ width: 110 }} placeholder="默认" />
            </Form.Item>
            <Form.Item
              name="expand_neighbors"
              label="扩展相邻切片"
              valuePropName="checked"
              style={{ marginBottom: 0 }}
            >
              <Switch />
            </Form.Item>
          </Space>
          <Form.Item
            name="filters_json"
            label="元数据过滤 JSON（支持 $gt/$gte/$lt/$lte/$ne/$nin）"
            style={{ marginTop: 12, marginBottom: 0 }}
          >
            <Input placeholder='{"category": "manual", "year": {"$gte": 2025}}' />
          </Form.Item>
        </Form>

        <Space direction="vertical" style={{ width: "100%" }} size={12}>
          {searchResults.map((hit, idx) => {
            const displayTitle = String(
              hit.metadata?.title || hit.title || hit.document_id || "",
            );
            return (
              <div
                key={hit.chunk_id || idx}
                style={{
                  border: `1px solid ${token.colorBorderSecondary}`,
                  borderRadius: 8,
                  padding: 12,
                  background: token.colorFillAlter,
                }}
              >
                <Space style={{ marginBottom: 6 }} wrap>
                  <Tag color="blue">#{idx + 1}</Tag>
                  {displayTitle && <Typography.Text strong>{displayTitle}</Typography.Text>}
                  {hit.chunk_index != null && <Tag>chunk {hit.chunk_index}</Tag>}
                  {hit.score != null && (
                    <Tag color="green">score: {Number(hit.score).toFixed(4)}</Tag>
                  )}
                </Space>
                {hit.prev_chunk && (
                  <Typography.Paragraph
                    type="secondary"
                    style={{ fontSize: 12, marginBottom: 6, whiteSpace: "pre-wrap" }}
                  >
                    [前文] {hit.prev_chunk.slice(0, 200)}
                  </Typography.Paragraph>
                )}
                <Typography.Paragraph style={{ margin: 0, whiteSpace: "pre-wrap" }}>
                  {hit.content}
                </Typography.Paragraph>
                {hit.next_chunk && (
                  <Typography.Paragraph
                    type="secondary"
                    style={{ fontSize: 12, marginTop: 6, marginBottom: 0, whiteSpace: "pre-wrap" }}
                  >
                    [后文] {hit.next_chunk.slice(0, 200)}
                  </Typography.Paragraph>
                )}
              </div>
            );
          })}
        </Space>
      </Drawer>

      <Modal
        title={`文档切片预览 — ${chunksDoc?.title || ""}`}
        open={chunksModalOpen}
        onCancel={() => setChunksModalOpen(false)}
        footer={null}
        width={760}
      >
        <Table<KnowledgeChunkRecord>
          loading={chunksLoading}
          dataSource={chunksList}
          rowKey="id"
          size="small"
          pagination={{ pageSize: 10 }}
          columns={[
            { title: "序号", dataIndex: "chunk_index", width: 70 },
            { title: "Token 估算", dataIndex: "token_estimate", width: 100 },
            {
              title: "内容",
              dataIndex: "content",
              render: (v: string) => (
                <Typography.Paragraph style={{ margin: 0, whiteSpace: "pre-wrap", maxHeight: 160, overflowY: "auto" }}>
                  {v}
                </Typography.Paragraph>
              ),
            },
          ]}
        />
      </Modal>

      <Modal
        title={`编辑文档元数据 — ${editingDoc?.title || ""}`}
        open={editDocModalOpen}
        onOk={() => void handleSaveDocMeta()}
        onCancel={() => {
          setEditDocModalOpen(false);
          setEditingDoc(null);
        }}
        confirmLoading={savingDoc}
      >
        <Space direction="vertical" style={{ width: "100%" }} size={12}>
          <div>
            <Typography.Text style={{ display: "block", marginBottom: 4 }}>文档标题</Typography.Text>
            <Input value={editDocTitle} onChange={(e) => setEditDocTitle(e.target.value)} />
          </div>
          <div>
            <Typography.Text style={{ display: "block", marginBottom: 4 }}>元数据 JSON</Typography.Text>
            <Input.TextArea
              rows={6}
              value={editDocMetaJson}
              onChange={(e) => setEditDocMetaJson(e.target.value)}
            />
          </div>
        </Space>
      </Modal>
    </RequireActiveApp>
  );
}
