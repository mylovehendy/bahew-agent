/* Bahew Agent — Landing Page i18n (Vanilla JS, zero dependencies, browser + Node CJS) */
(() => {
  "use strict";

  const STORAGE_KEY = "bahew_landing_lang";

  const normalizeLang = (raw) => {
    const val = String(raw || "").trim().toLowerCase();
    if (!val) return null;
    if (val.startsWith("zh")) return "zh";
    if (val.startsWith("en")) return "en";
    return null;
  };

  const detectBrowserLanguage = (nav) => {
    const target = nav === undefined ? (typeof navigator !== "undefined" ? navigator : null) : nav;
    if (!target) return "zh";
    let candidates = [];
    if (Array.isArray(target.languages) && target.languages.length > 0) {
      candidates = target.languages;
    } else if (target.language) {
      candidates = [target.language];
    } else if (target.userLanguage) {
      candidates = [target.userLanguage];
    }
    if (!candidates.length) return "zh";
    for (const item of candidates) {
      const normalized = normalizeLang(item);
      if (normalized) return normalized;
    }
    return "en";
  };

  const resolveLanguage = (options = {}) => {
    const search =
      options.search !== undefined
        ? options.search
        : typeof window !== "undefined" && window.location
          ? window.location.search
          : "";
    if (search) {
      try {
        const paramLang = normalizeLang(new URLSearchParams(search).get("lang"));
        if (paramLang) return paramLang;
      } catch {
        // Ignore malformed query strings
      }
    }

    const storage =
      options.storage !== undefined
        ? options.storage
        : typeof window !== "undefined"
          ? (() => {
              try {
                return window.localStorage;
              } catch {
                return null;
              }
            })()
          : null;
    if (storage && typeof storage.getItem === "function") {
      try {
        const storedLang = normalizeLang(storage.getItem(STORAGE_KEY));
        if (storedLang) return storedLang;
      } catch {
        // Ignore storage access errors (e.g. private browsing)
      }
    }

    return detectBrowserLanguage(options.nav);
  };

  const TRANSLATIONS = {
    zh: {
      "meta.title": "Bahew Agent — 面向多端 AI 应用的生产级 Agent 后端底座",
      "meta.description":
        "Bahew Agent（saasagent）基于 Google ADK、AG-UI 1.0 与 A2UI 构建，仅依赖 PostgreSQL (pgvector) + Redis。支持 BYOK 自带 OpenAI / DeepSeek / Gemini Key 0 门槛完整测通，原生多端 SDK、弱网断线续传、长期记忆、安全沙箱与积分计费闭环。",
      "docs.url": "https://docs.bahew.com/zh",

      "ticker.text": "Google ADK · AG-UI 1.0 · A2UI · PostgreSQL FORCE RLS · 仅需 PG + Redis 独立自托管",
      "ticker.link": "查看中文文档 →",

      "nav.aria": "主导航",
      "nav.linksAria": "页面导航",
      "nav.capabilities": "核心能力",
      "nav.console": "管理后台",
      "nav.sovereignty": "数据主权",
      "nav.comparison": "同类对比",
      "nav.guide": "选型建议",
      "nav.admin": "管理后台",
      "nav.docs": "阅读文档",
      "nav.menuAria": "打开菜单",
      "nav.drawerAria": "移动端菜单",
      "nav.drawerConsole": "真实管理后台",
      "nav.drawerSovereignty": "数据主权与 FORCE RLS",
      "nav.drawerApi": "API 参考文档",
      "nav.drawerAdmin": "进入管理后台",
      "nav.drawerDocs": "阅读文档 →",
      "nav.langSwitchAria": "切换语言",
      "nav.toggleToEnAria": "切换到英文",
      "nav.toggleToZhAria": "Switch to Chinese",

      "hero.eyebrow": "源码可用 · 支持 BYOK 自带 Key · SDK Apache-2.0",
      "hero.titleHtml": "面向多端 AI 应用的<br>生产级 Agent 底座",
      "hero.subtitle":
        "基于 Google ADK 与 AG-UI 1.0，仅需 PostgreSQL + Redis；支持 BYOK 自带 OpenAI / DeepSeek / Gemini Key，免充值 0 门槛完整测通，开箱接管多端 SDK、记忆与计费。",
      "hero.ctaDocs": "阅读开发文档",
      "hero.ctaAdmin": "进入管理后台",
      "hero.promptText":
        "阅读 https://docs.bahew.com/llms.txt，在当前项目完整接入 Bahew Agent（换票、SDK、AG-UI 流式与断点恢复）",
      "hero.promptCopy": [
        "请先阅读 https://docs.bahew.com/llms.txt，并按需抓取相关文档（重点阅读 Architecture & business boundary、Authentication、SDK overview & integration flow、Runs & streaming 以及与当前项目技术栈对应的 SDK 指南），帮我在当前项目中完整接入 Bahew Agent（https://agent.bahew.com）。",
        "",
        "接入要求：",
        "1. 严格遵守业务边界：保留当前项目自有后端的注册登录、核心业务接口与支付流程；不要让终端用户调用 /v1/platform/auth/*；严禁在前端/客户端代码包中暴露 sk-app-* 或 X-Platform-Admin-Key。",
        "2. 检查当前仓库已有的认证与用户模型，在自有后端新增一个受登录态保护的换票接口，使用环境变量 BAHEW_APP_API_KEY 调用 POST https://agent.bahew.com/v1/apps/users/exchange-token，传入稳定的用户标识 external_sub，并返回 access_token、refresh_token 与 expires_in。",
        "3. 从自托管地址 https://agent.bahew.com/downloads/sdk/ 安装与当前项目匹配的官方 SDK（不要猜测公共 npm/PyPI/Maven 包名）。",
        "4. 搭好完整的 Agent 对话与流式交互流程：",
        "   - 支持列出、创建与加载 Conversation（底层 ADK Session 轮换时保持 conversation_id 不变）。",
        "   - 发送消息时使用 Idempotency-Key 幂等创建 Run。",
        "   - 通过 AguiEventReducer 消费 AG-UI 1.0 SSE/WebSocket 事件（文本增量、思考步骤、工具调用与状态变化）。",
        "   - 启用单飞自动刷新 Token、after_seq 断线重连以及刷新/重启后的检查点恢复。",
        "   - 支持取消 Run 与 HITL 人工审批暂停/恢复。",
        "   - 正确区分 HTTP 402 错误码：USER_CREDITS_INSUFFICIENT 才提示终端用户充值/获取积分；DEVELOPER_WALLET_EXHAUSTED、APP_WALLET_EXHAUSTED、APP_BUDGET_EXCEEDED、TRIAL_MODEL_RESTRICTED、TRIAL_MEDIA_RESTRICTED 属于服务侧错误，不要误导终端用户付费。",
        "5. 在 .env.example 中添加安全占位符（BAHEW_BASE_URL=https://agent.bahew.com、BAHEW_APP_API_KEY=、BAHEW_AGENT_ID=），不要硬编码任何真实密钥。",
        "6. 补充涵盖换票、流式事件归约与 402 错误处理的测试，运行项目测试和类型检查，最后总结改动的文件与需要我手动完成的环境变量/后台配置步骤。",
      ].join("\n"),
      "hero.copyPromptIdle": "复制给 AI 接入",
      "hero.copyPromptCopied": "已复制",
      "hero.flowAria": "Bahew Agent 运行架构动画示意",
      "hero.flow0Aria": "多端 SDK 接入流程",
      "hero.flow0Title": "多端 SDK 接入",
      "hero.flow1Aria": "MCP 与长期记忆流程",
      "hero.flow1Title": "MCP 与长期记忆",
      "hero.flow2Aria": "Cron 与事件触发流程",
      "hero.flow2Title": "Cron 与事件触发",
      "hero.seqLabels": ["seq #12 接收中", "seq #14 重放中", "seq #15 弱网续传"],
      "hero.badge1": "A2UI · 安全沙箱",
      "hero.compactSub": "FORCE RLS · 行锁积分已结算",
      "hero.standardsCaption": "基于开放协议与标准基础设施构建 — 零黑盒锁定",

      "how.eyebrow": "工作原理",
      "how.title": "仅需两个组件，三步完成接入",
      "how.desc": "标准 PostgreSQL + Redis 自托管，四端 SDK 开箱直连。",
      "how.s1Check2": "35 表 FORCE RLS",
      "how.s1Title": "一键启动底座",
      "how.s1Desc": "仅需两个标准镜像，无重型微服务负担。",
      "how.s2Title": "四端 SDK 匿名接入",
      "how.s2DescHtml": "仅传匿名 UID 换票，切自托管只改 <code>baseUrl</code>。",
      "how.s3TagMem": "长期记忆",
      "how.s3TagCredits": "积分",
      "how.s3Title": "自动接管生产能力",
      "how.s3Desc": "统一托管弱网续传、记忆、沙箱与计费。",

      "cap.eyebrow": "1→100 生产能力",
      "cap.title": "告别半小时 Demo，直达生产标准",
      "cap.desc": "五大上线深水区，开箱即用。",
      "cap.ctaDocs": "阅读开发文档",
      "cap.regionAria": "五大生产级能力卡片",
      "cap.dotsAria": "切换能力卡片",
      "cap.c1Title": "弱网续传",
      "cap.c1Lead": "断网、切后台、杀进程零丢字。",
      "cap.c1Li1": "Run 与连接彻底解耦",
      "cap.c1Li2Html": "单调序号 <code>seq</code> + Redis 重放",
      "cap.c1Li3": "SQLite 检查点断点续传",
      "cap.c1Step1": "离线 @12",
      "cap.c1Step2": "重放 13..15",
      "cap.c1Step3": "0 丢字",
      "cap.c2Title": "协议与语音",
      "cap.c2Lead": "开放标准，四端交互一致。",
      "cap.c2Li1": "官方 AG-UI 1.0 事件流",
      "cap.c2Li2": "A2UI 动态卡片 Schema 校验",
      "cap.c2Li3": "Live BIDI 双向实时语音",
      "cap.c2Verified": "已校验渲染",
      "cap.c3Title": "长期记忆",
      "cap.c3Lead": "越聊越懂，不爆上下文。",
      "cap.c3Li1": "向量 + 词法混合检索",
      "cap.c3Li2": "SHA-256 去重与防投毒扫描",
      "cap.c3Li3": "Dream Review 画像合并",
      "cap.c3BadgeGuard": "防投毒 ✓",
      "cap.c3Chip1": "偏好简短回答",
      "cap.c3Chip2": "晚间复盘习惯",
      "cap.c3ProfileHtml": "<strong>UserProfile</strong> 已异步合并",
      "cap.c4Title": "审批与沙箱",
      "cap.c4Lead": "高危操作可控可恢复。",
      "cap.c4Li1": "HITL 暂停 / 恢复检查点",
      "cap.c4Li2": "租约过期孤儿任务自愈",
      "cap.c4Li3": "命令分类器 + SSRF 拦截",
      "cap.c5Title": "商业化闭环",
      "cap.c5Lead": "BYOK 0 门槛测通 + 多 App 积分防刷。",
      "cap.c5Li1": "滑动窗口 RPM / TPM 限流",
      "cap.c5Li2Html": "<code>FOR UPDATE</code> 行锁防超扣",
      "cap.c5Li3": "BYOK 自带 Key 免扣平台钱包，多网关图/视频路由",
      "cap.c5Lock": "行锁",
      "cap.c5Quota": "App 配额余额",
      "cap.c5Precharge": "预扣 12 Credits",
      "cap.c5Settled": "结算完成 ✓",

      "console.eyebrow": "真实管理后台",
      "console.title": "开箱即用的多应用运营控制台",
      "console.descHtml": "内置 Refine + Ant Design 管理后台（<code>/admin/</code>），所见即所得。",
      "console.hint": "↙ 点击切换真实界面",
      "console.tablistAria": "切换管理后台真实界面",
      "console.t1Label": "平台总览",
      "console.t1Caption": "平台总览：实时健康探测、跨应用 Token 用量与 Run 状态分布。",
      "console.t1Alt": "Bahew Agent 管理后台 — 平台总览真实界面",
      "console.t2Label": "Agent 编排",
      "console.t2Caption": "Agent 编排：版本发布、模型配置、长期记忆与 ADK 2.0 模板管理。",
      "console.t2Alt": "Bahew Agent 管理后台 — Agent 编排管理真实界面",
      "console.t3Label": "Run 监控",
      "console.t3Caption": "Run 监控追踪：逐条 AG-UI 事件回放、Token 消耗与耗时审计。",
      "console.t3Alt": "Bahew Agent 管理后台 — Run 执行监控与 AG-UI 事件真实界面",
      "console.t4Label": "模型网关",
      "console.t4Caption": "模型与媒体网关：LLM、Embedding、生图/视频与沙箱热重载直配。",
      "console.t4Alt": "Bahew Agent 管理后台 — 平台内置网关配置真实界面",
      "console.t5Label": "积分计费",
      "console.t5Caption": "积分钱包与计费：应用信用钱包、终端用户积分与媒体扣费策略。",
      "console.t5Alt": "Bahew Agent 管理后台 — 积分钱包与计费策略真实界面",
      "console.liveChip": "Live UI（已脱敏）",
      "console.ctaAdmin": "进入管理后台 →",

      "stack.eyebrow": "一套底座替代 5+ 拼凑组件",
      "stack.title": "数据主权、实体编排、SDK 与语音，一站收口",
      "stack.ribbonAria": "核心模块",
      "stack.r1": "七大核心实体",
      "stack.r2": "FORCE RLS",
      "stack.r3": "AG-UI 1.0",
      "stack.r4": "A2UI 卡片",
      "stack.r5": "Live BIDI",
      "stack.r6": "pgvector 记忆",
      "stack.r7": "E2B 沙箱",
      "stack.r8": "积分防刷",

      "sov.title": "数据主权与 FORCE ROW LEVEL SECURITY",
      "sov.desc": "4 项可核验工程保障，点击查看详情。",
      "sov.row1Label": "仅依赖 PG + Redis 独立自托管",
      "sov.row1Fact":
        "仅依赖 pgvector/pgvector:pg17 + Redis；沙箱默认 E2B（可选 OpenSandbox），记忆默认 64 维本地哈希兜底，后台可配真实 Embedding。",
      "sov.row2Label": "35 张表引擎级 FORCE RLS",
      "sov.row2Fact":
        "ALL_RLS_TABLES 全部 35 张表启用 FORCE ROW LEVEL SECURITY，非特权角色 saas_app_rls 默认 fail-closed 返回 0 行。",
      "sov.row3Label": "零 PII 接入 · 改一行 baseUrl",
      "sov.row3Fact":
        "X-User-Sub 仅传匿名 UID，无需同步 PII；从托管迁回自有 VPC 只需修改 SDK baseUrl 一行配置。",
      "sov.row4Label": "Fernet (AES+HMAC) 密钥加密",
      "sov.row4Fact": "BYOK 模型密钥与 OAuth 凭据统一经 Fernet（AES + HMAC）加密落库，业务库按权回调。",

      "tour.title": "多 Agent 编排与七大核心实体",
      "tour.desc": "业务会话与底层 ADK Session 解耦，点击圆点浏览。",
      "tour.n1Title": "App 隔离根实体",
      "tour.n1Desc": "配额、RPM/TPM、API Key 与 RLS 归属根边界。",
      "tour.n2Title": "Agent 编排定义",
      "tour.n2Desc": "指令、模型路由、MCP、Skills、记忆与版本发布。",
      "tour.n3Title": "Conversation 业务会话",
      "tour.n3Desc": "面向用户的持久会话，支持无损轮换底层 ADK Session。",
      "tour.n4Title": "Run 与 Event (seq)",
      "tour.n4Desc": "独立后台执行与单调递增事件流，支持断网重放。",
      "tour.next": "下一个 →",

      "sdk.title": "四端对等官方 SDK",
      "sdk.docsLink": "文档 →",
      "sdk.tabsAria": "切换客户端 SDK 示例",
      "sdk.copy": "复制",
      "sdk.copied": "已复制",

      "live.title": "Live BIDI 实时语音 & A2UI 卡片",
      "live.desc": "Speech-to-speech 双向流与生成式动态界面。",
      "live.userMsg": "帮我生成课程封面并扣除积分",
      "live.botMsg": "A2UI 进度卡片已推送 · 78%",

      "eco.eyebrow": "开放生态与集成",
      "eco.title": "支持 BYOK 自带 Key，与你熟悉的模型和协议无缝协同",
      "eco.desc": "手里已有 OpenAI / DeepSeek / Gemini 或兼容中转 Key？在控制台 /admin/credentials 填入即可 0 门槛完整测通——Fernet 加密存储、免扣平台钱包、解除试用限制并支持 FallbackModel。",
      "eco.aria": "支持的生态与协议",
      "eco.c1Title": "开发与架构文档",
      "eco.c1Desc": "快速启动、FORCE RLS 隔离、四端 SDK 与 Live BIDI 完整指南。",
      "eco.c2Title": "REST / SSE / WebSocket 接口参考",
      "eco.c2Desc": "OpenAPI 端点、换票认证、事件重放与错误码契约。",

      "comp.eyebrow": "2025–2026 横向对比",
      "comp.title": "轻量自托管 × 多端 SDK × 商业化闭环",
      "comp.tabsAria": "同类方案分类切换",
      "comp.tabOverview": "全景总表",
      "comp.tabCloud": "云大厂 AaaS",
      "comp.tabCode": "代码优先开源",
      "comp.tabLlmops": "可视化 LLMOps",
      "comp.tabIm": "移动 IM AI",

      "comp.thDim": "维度",
      "comp.thCloud": "云大厂 AaaS",
      "comp.thCloudSub": "Vertex / 火山 MA / 百炼",
      "comp.thLlmops": "可视化 LLMOps",
      "comp.thCode": "代码优先 Server",
      "comp.thIm": "移动 IM AI",

      "comp.r1Dim": "部署依赖",
      "comp.r1Cloud": "绑定云",
      "comp.r1Llmops": "重（Coze 6 组件）",
      "comp.r1Code": "轻～中",
      "comp.r1Im": "纯云闭源",
      "comp.r1Ours": "✓ 仅 PG + Redis",

      "comp.r2Dim": "私有化自托管",
      "comp.r2Cloud": "弱",
      "comp.r2Llmops": "✓ 强",
      "comp.r2Code": "✓ 强",
      "comp.r2Im": "— 无",
      "comp.r2Ours": "✓ Docker Compose",

      "comp.r3Dim": "原生移动端 SDK",
      "comp.r3Cloud": "◐ 仅客户端直连",
      "comp.r3Llmops": "弱",
      "comp.r3Code": "— 无",
      "comp.r3Im": "✓ 极强",
      "comp.r3Ours": "✓ 4 端内置",

      "comp.r4Dim": "弱网 seq 重放",
      "comp.r4Cloud": "需自封装",
      "comp.r4Llmops": "弱",
      "comp.r4Code": "需自封装",
      "comp.r4Im": "✓ 有",
      "comp.r4Ours": "✓ PG + Streams",

      "comp.r5Dim": "开放交互协议",
      "comp.r5Cloud": "◐ 部分",
      "comp.r5Llmops": "私有格式",
      "comp.r5Code": "需桥接",
      "comp.r5Im": "私有 IM",
      "comp.r5Ours": "✓ AG-UI / A2UI",

      "comp.r6Dim": "深度 Agent 能力",
      "comp.r6Cloud": "✓ 强",
      "comp.r6Llmops": "偏 Workflow",
      "comp.r6Code": "✓ 强",
      "comp.r6Im": "弱",
      "comp.r6Ours": "✓ ADK + 沙箱 + HITL",

      "comp.r7Dim": "C 端积分商业化",
      "comp.r7Cloud": "— 无",
      "comp.r7Llmops": "— 无",
      "comp.r7Code": "— 无",
      "comp.r7Im": "— 无",
      "comp.r7Ours": "✓ 换票 + 积分钱包",

      "comp.badgeIntl": "海外",
      "comp.badgeCn": "国内",
      "comp.badgeOss": "开源+云",
      "comp.badgeMultiTenant": "多租户",
      "comp.badgeBridge": "桥接",
      "comp.badgeSelfHost": "私有化",
      "comp.badgeMicroservice": "微服务",
      "comp.badgeImCloud": "IM 云",

      "comp.cloudVertexDesc": "ADK 全托管运行时；强绑 GCP，无自托管与 C 端计费。",
      "comp.cloudAnthropicDesc": "Claude 云沙箱与循环托管；纯云端，缺多端原生 SDK。",
      "comp.cloudOpenaiDesc": "Builder + ChatKit UI；绑定 OpenAI 生态与云端托管。",
      "comp.cloudCfDesc": "Durable Objects 边缘原生；强绑 Workers Actor 模型。",
      "comp.cloudFirebaseDesc": "移动端直连 SDK；缺服务端多 Agent 编排与沙箱。",
      "comp.cloudVolcTitle": "火山方舟 Managed Agents",
      "comp.cloudVolcDesc": "字节全托管 AaaS；公有云绑定，偏大中型企业。",
      "comp.cloudAliTitle": "阿里云百炼 / 腾讯云 ADP",
      "comp.cloudAliDesc": "企业级托管与工作空间；依赖对应公有云平台。",
      "comp.cloudAgoraTitle": "声网 Conversational AI",
      "comp.cloudAgoraDesc": "超低延迟语音交互；编排、记忆与计费需另搭。",

      "comp.codeAgnoDesc": "FastAPI 一键服务；缺原生多端 SDK、seq 重放与积分钱包。",
      "comp.codeLanggraphDesc": "图状态机标准；仍需自建多 App 隔离、SDK 与计费。",
      "comp.codeAgentfieldDesc": "概念最接近；偏 Web SaaS，不主打移动端与媒体闭环。",
      "comp.codeLettaDesc": "专注分层记忆；多端产品化、语音与计费较薄。",
      "comp.codeMastraDesc": "TS 全栈 Agent 框架；无原生移动端 SDK 与商业化底座。",
      "comp.codeBridgeTitle": "ADK + AG-UI 中间件",
      "comp.codeBridgeDesc": "仅解决协议桥接；不含记忆、沙箱、媒体与控制台。",

      "comp.llmopsDifyDesc": "拖拽工作流成熟；移动端重放、AG-UI 与积分防刷较弱。",
      "comp.llmopsCozeDesc": "需 MySQL/Redis/NSQ/ES/Milvus/MinIO，自托管较重。",
      "comp.llmopsRagDesc": "主打企业文档 RAG 问答，不针对 C 端多端 App。",
      "comp.llmopsNoteHtml": "<strong>注：</strong>Flowise 在 2025 年被 Workday 收购后开源仓库已归档停更。",

      "comp.imConvexDesc": "响应式多端支持；需迁至 Convex 专有数据库体系。",
      "comp.imStreamDesc": "原生 UI 组件成熟；闭源高价，深度 Agent 编排较浅。",
      "comp.imCopilotDesc": "React/Next.js 前端极佳；不覆盖移动端与服务端计费。",

      "guide.eyebrow": "坦诚的选型建议",
      "guide.title": "什么时候选我们，什么时候直接选别人",
      "guide.yesBadge": "推荐",
      "guide.yesTitle": "最适合 Bahew Agent",
      "guide.yes1Title": "移动 / 跨端 AI App 团队",
      "guide.yes1Desc": "一次拿下流式、弱网重连、记忆、媒体与积分防刷。",
      "guide.yes2Title": "多 AI App 产品矩阵",
      "guide.yes2DescHtml": "原生 <code>FORCE RLS</code> 强隔离、统一网关与独立配额。",
      "guide.yes3Title": "重视合规与轻量运维",
      "guide.yes3Desc": "仅需标准 PostgreSQL + Redis 快速私有化交付。",
      "guide.yes4Title": "已有模型 Key，想 0 门槛快速验证",
      "guide.yes4Desc": "填入自有 OpenAI / DeepSeek / Gemini Key（BYOK）即刻免充值完整测通全部能力。",
      "guide.noBadge": "替代",
      "guide.noTitle": "更建议选择其他方案",
      "guide.no1Title": "企业内部知识库问答",
      "guide.no1DescHtml": "直接选 <strong>FastGPT</strong> 或 <strong>MaxKB</strong>。",
      "guide.no2Title": "运营为主的拖拽工作流",
      "guide.no2DescHtml": "优先选 <strong>Dify</strong> 或 <strong>Coze</strong>。",
      "guide.no3Title": "已强绑单一公有云托管",
      "guide.no3DescHtml": "直接选 <strong>火山 MA</strong>、<strong>阿里云百炼</strong> 或 <strong>Vertex AI</strong>。",
      "guide.no4Title": "纯 React/Next.js 轻量 Copilot",
      "guide.no4DescHtml": "直接选 <strong>Vercel AI SDK + CopilotKit</strong>。",

      "cta.eyebrow": "开始构建",
      "cta.titleHtml": "把精力留给产品体验，<br>把 Agent 基础设施交给我们",
      "cta.desc": "支持 BYOK 自带 OpenAI / DeepSeek / Gemini Key 0 门槛开测——查阅完整文档，或直接登录管理后台体验。",
      "cta.docs": "阅读开发文档",
      "cta.admin": "进入管理后台",

      "footer.brandDesc":
        "面向多端 AI 应用的轻量自托管 Agent 后端底座。基于 Google ADK、AG-UI 1.0、A2UI 与 PostgreSQL (pgvector) + Redis。",
      "footer.col1Title": "文档与资源",
      "footer.col1Api": "API 参考",
      "footer.col1Admin": "管理后台 (/admin/)",
      "footer.col2Title": "产品架构",
      "footer.col2Cap": "生产级能力",
      "footer.col2Console": "真实管理后台",
      "footer.col2Sov": "数据主权与 RLS",
      "footer.col2Comp": "同类产品对比",
      "footer.col2Guide": "选型建议",
      "footer.col3Title": "关于 Bahew",
      "footer.col3Home": "Bahew 官网",
      "footer.col3Privacy": "隐私政策",
      "footer.col3Terms": "服务条款",
    },

    en: {
      "meta.title": "Bahew Agent — Production Agent Backend for Multi-Platform AI Apps",
      "meta.description":
        "Bahew Agent (saasagent) is built on Google ADK, AG-UI 1.0, and A2UI with only PostgreSQL (pgvector) + Redis. Bring your own OpenAI, DeepSeek, or Gemini API key (BYOK) for zero-friction testing, with native SDKs, stream replay, memory, sandboxes, and billing.",
      "docs.url": "https://docs.bahew.com",

      "ticker.text": "Google ADK · AG-UI 1.0 · A2UI · PostgreSQL FORCE RLS · Self-host with just PG + Redis",
      "ticker.link": "Read Docs →",

      "nav.aria": "Primary navigation",
      "nav.linksAria": "Page sections",
      "nav.capabilities": "Capabilities",
      "nav.console": "Console",
      "nav.sovereignty": "Sovereignty",
      "nav.comparison": "Compare",
      "nav.guide": "Fit Guide",
      "nav.admin": "Admin",
      "nav.docs": "Docs",
      "nav.menuAria": "Open menu",
      "nav.drawerAria": "Mobile menu",
      "nav.drawerConsole": "Live Admin Console",
      "nav.drawerSovereignty": "Sovereignty & FORCE RLS",
      "nav.drawerApi": "API Reference",
      "nav.drawerAdmin": "Open Admin",
      "nav.drawerDocs": "Read Docs →",
      "nav.langSwitchAria": "Switch language",
      "nav.toggleToEnAria": "Switch to English",
      "nav.toggleToZhAria": "Switch to Chinese",

      "hero.eyebrow": "Source Available · Zero-Markup BYOK · Apache-2.0 SDKs",
      "hero.titleHtml": "Production Agent Backend<br>for Multi-Platform AI Apps",
      "hero.subtitle":
        "Built on Google ADK and AG-UI 1.0 with just PostgreSQL + Redis. Bring your own OpenAI, DeepSeek, or Gemini API key (BYOK) for $0 platform markup and zero-friction testing—with native SDKs, memory, and billing out of the box.",
      "hero.ctaDocs": "Read Docs",
      "hero.ctaAdmin": "Open Admin",
      "hero.promptText":
        "Read https://docs.bahew.com/llms.txt and integrate Bahew Agent end to end into this project (token exchange, SDK, AG-UI streaming)",
      "hero.promptCopy": [
        "Read https://docs.bahew.com/llms.txt first, then follow the relevant guides—especially Architecture & business boundary, Authentication, SDK overview & integration flow, Runs & streaming, and the SDK guide matching this repository's stack—to integrate Bahew Agent (https://agent.bahew.com) end to end.",
        "",
        "Requirements:",
        "1. Respect the business boundary: keep existing user registration/login, core business APIs, and payments in this project's own backend. Never call /v1/platform/auth/* for end users, and never expose sk-app-* keys or X-Platform-Admin-Key in client bundles.",
        "2. Inspect this repository's existing auth/user model and add a backend token-exchange endpoint that calls POST https://agent.bahew.com/v1/apps/users/exchange-token using process.env/os.environ BAHEW_APP_API_KEY and the authenticated user's stable external_sub, returning access_token, refresh_token, and expires_in.",
        "3. Install the official self-hosted SDK from https://agent.bahew.com/downloads/sdk/ matching this project (never guess public npm/PyPI/Maven packages).",
        "4. Build the full Agent chat and streaming flow:",
        "   - List, create, and load Conversations (keep conversation_id stable across ADK Session rotations).",
        "   - Send messages with idempotent Run creation (Idempotency-Key).",
        "   - Consume AG-UI 1.0 SSE/WebSocket events through AguiEventReducer (text deltas, thinking steps, tool calls, and status transitions).",
        "   - Enable automatic single-flight refresh-token rotation, after_seq reconnection, and checkpoint recovery on reload/process restart.",
        "   - Support Run cancel and HITL approval pause/resume.",
        "   - Handle HTTP 402 errors clearly: distinguish USER_CREDITS_INSUFFICIENT (prompt the end user to earn/buy credits) from DEVELOPER_WALLET_EXHAUSTED, APP_WALLET_EXHAUSTED, APP_BUDGET_EXCEEDED, TRIAL_MODEL_RESTRICTED, and TRIAL_MEDIA_RESTRICTED (service-side errors—do not prompt end users to pay).",
        "5. Add safe placeholders to .env.example (BAHEW_BASE_URL=https://agent.bahew.com, BAHEW_APP_API_KEY=, BAHEW_AGENT_ID=) without hardcoding secrets.",
        "6. Add unit/integration tests covering token exchange, streaming event reduction, and 402 error handling, then run the project's tests and type checks and summarize all changed files and any manual setup steps left for me.",
      ].join("\n"),
      "hero.copyPromptIdle": "Copy for AI Setup",
      "hero.copyPromptCopied": "Copied",
      "hero.flowAria": "Bahew Agent runtime architecture diagram",
      "hero.flow0Aria": "Multi-platform SDK integration flow",
      "hero.flow0Title": "Native SDKs",
      "hero.flow1Aria": "MCP and long-term memory flow",
      "hero.flow1Title": "MCP & Memory",
      "hero.flow2Aria": "Cron and event trigger flow",
      "hero.flow2Title": "Cron & Triggers",
      "hero.seqLabels": ["seq #12 streaming", "seq #14 replaying", "seq #15 resumed"],
      "hero.badge1": "A2UI · Sandbox",
      "hero.compactSub": "FORCE RLS · Credits settled",
      "hero.standardsCaption": "Built on open protocols and standard infrastructure — zero black-box lock-in",

      "how.eyebrow": "How It Works",
      "how.title": "Two components. Three steps to live.",
      "how.desc": "Standard PostgreSQL + Redis self-hosting with four native SDKs.",
      "how.s1Check2": "35 tables FORCE RLS",
      "how.s1Title": "Boot the Core Stack",
      "how.s1Desc": "Just two standard images—no heavy microservice sprawl.",
      "how.s2Title": "Anonymous SDK Auth",
      "how.s2DescHtml": "Exchange anonymous UIDs for tokens; switch to self-host via <code>baseUrl</code>.",
      "how.s3TagMem": "Memory",
      "how.s3TagCredits": "Credits",
      "how.s3Title": "Production Ops Built In",
      "how.s3Desc": "Managed stream replay, memory, sandboxes, and billing.",

      "cap.eyebrow": "1→100 Production",
      "cap.title": "Skip the 30-Minute Demo. Ship Production-Grade.",
      "cap.desc": "Five hard problems solved out of the box.",
      "cap.ctaDocs": "Read Docs",
      "cap.regionAria": "Five production capability cards",
      "cap.dotsAria": "Switch capability card",
      "cap.c1Title": "Stream Replay",
      "cap.c1Lead": "Zero dropped tokens across reconnects.",
      "cap.c1Li1": "Runs decoupled from connections",
      "cap.c1Li2Html": "Monotonic <code>seq</code> + Redis replay",
      "cap.c1Li3": "SQLite checkpoint resume",
      "cap.c1Step1": "Offline @12",
      "cap.c1Step2": "Replay 13..15",
      "cap.c1Step3": "0 lost",
      "cap.c2Title": "Protocols & Voice",
      "cap.c2Lead": "Open standards across every client.",
      "cap.c2Li1": "Official AG-UI 1.0 event stream",
      "cap.c2Li2": "Schema-validated A2UI cards",
      "cap.c2Li3": "Live BIDI two-way voice",
      "cap.c2Verified": "Schema verified",
      "cap.c3Title": "Long-Term Memory",
      "cap.c3Lead": "Learns over time without bloating prompts.",
      "cap.c3Li1": "Hybrid vector + lexical retrieval",
      "cap.c3Li2": "SHA-256 dedupe & poisoning guard",
      "cap.c3Li3": "Dream Review profile merging",
      "cap.c3BadgeGuard": "Guarded ✓",
      "cap.c3Chip1": "Prefers concise replies",
      "cap.c3Chip2": "Evening recap habit",
      "cap.c3ProfileHtml": "<strong>UserProfile</strong> merged async",
      "cap.c4Title": "HITL & Sandbox",
      "cap.c4Lead": "Safe, resumable high-risk execution.",
      "cap.c4Li1": "HITL pause / resume checkpoints",
      "cap.c4Li2": "Lease-expiry orphan recovery",
      "cap.c4Li3": "Command classifier + SSRF block",
      "cap.c5Title": "Monetization",
      "cap.c5Lead": "Zero-friction BYOK + multi-app credit guards.",
      "cap.c5Li1": "Sliding-window RPM / TPM limits",
      "cap.c5Li2Html": "<code>FOR UPDATE</code> row-locked debits",
      "cap.c5Li3": "BYOK skips platform wallet charges + media gateway routing",
      "cap.c5Lock": "Row lock",
      "cap.c5Quota": "App Credit Balance",
      "cap.c5Precharge": "Hold 12 Credits",
      "cap.c5Settled": "Settled ✓",

      "console.eyebrow": "Live Admin Console",
      "console.title": "Multi-App Operations Console Out of the Box",
      "console.descHtml": "Built-in Refine + Ant Design dashboard at <code>/admin/</code>—ready on day one.",
      "console.hint": "↙ Click to switch live views",
      "console.tablistAria": "Switch admin console screenshots",
      "console.t1Label": "Overview",
      "console.t1Caption": "Overview: Live health probes, cross-app token usage, and run status distribution.",
      "console.t1Alt": "Bahew Agent Admin Console — Platform overview UI",
      "console.t2Label": "Agents",
      "console.t2Caption": "Agent Studio: Versioning, model routing, long-term memory, and ADK 2.0 templates.",
      "console.t2Alt": "Bahew Agent Admin Console — Agent orchestration UI",
      "console.t3Label": "Runs",
      "console.t3Caption": "Run Trace: Event-by-event AG-UI replay, token accounting, and latency audits.",
      "console.t3Alt": "Bahew Agent Admin Console — Run monitoring and AG-UI events UI",
      "console.t4Label": "Gateways",
      "console.t4Caption": "Model & Media Gateways: Hot-reload LLM, Embedding, image/video, and sandbox providers.",
      "console.t4Alt": "Bahew Agent Admin Console — Platform gateway settings UI",
      "console.t5Label": "Billing",
      "console.t5Caption": "Wallets & Billing: App credit wallets, end-user balances, and media pricing rules.",
      "console.t5Alt": "Bahew Agent Admin Console — Credit wallets and billing UI",
      "console.liveChip": "Live UI (Redacted)",
      "console.ctaAdmin": "Open Admin →",

      "stack.eyebrow": "Replace 5+ Stitched Services",
      "stack.title": "Sovereignty, Entities, SDKs, and Voice in One Stack",
      "stack.ribbonAria": "Core modules",
      "stack.r1": "7 Core Entities",
      "stack.r2": "FORCE RLS",
      "stack.r3": "AG-UI 1.0",
      "stack.r4": "A2UI Cards",
      "stack.r5": "Live BIDI",
      "stack.r6": "pgvector Memory",
      "stack.r7": "E2B Sandbox",
      "stack.r8": "Credit Guard",

      "sov.title": "Data Sovereignty & FORCE ROW LEVEL SECURITY",
      "sov.desc": "4 verifiable guarantees. Click any row for details.",
      "sov.row1Label": "Self-host with just PG + Redis",
      "sov.row1Fact":
        "Only requires pgvector/pgvector:pg17 + Redis. Defaults to E2B sandbox (OpenSandbox optional) and 64-d local hash fallback; configure real embeddings in Admin.",
      "sov.row2Label": "Engine-level FORCE RLS on 35 tables",
      "sov.row2Fact":
        "All 35 tables in ALL_RLS_TABLES enforce FORCE ROW LEVEL SECURITY. Unprivileged role saas_app_rls fails closed with 0 rows.",
      "sov.row3Label": "Zero-PII auth · One-line baseUrl switch",
      "sov.row3Fact":
        "X-User-Sub accepts anonymous UIDs with zero PII sync. Moving from managed cloud to your own VPC takes one SDK baseUrl change.",
      "sov.row4Label": "Fernet (AES+HMAC) key encryption",
      "sov.row4Fact": "BYOK model keys and OAuth credentials are encrypted at rest with Fernet (AES + HMAC) and scoped per app.",

      "tour.title": "Multi-Agent Orchestration & 7 Core Entities",
      "tour.desc": "Conversations stay decoupled from ADK Sessions. Click nodes to explore.",
      "tour.n1Title": "App Isolation Root",
      "tour.n1Desc": "Root boundary for quotas, RPM/TPM limits, API keys, and RLS ownership.",
      "tour.n2Title": "Agent Definition",
      "tour.n2Desc": "Instructions, model routing, MCP tools, skills, memory, and releases.",
      "tour.n3Title": "Conversation Thread",
      "tour.n3Desc": "User-facing persistent thread with seamless ADK Session rotation.",
      "tour.n4Title": "Run & Event (seq)",
      "tour.n4Desc": "Detached background execution with monotonic event replay.",
      "tour.next": "Next →",

      "sdk.title": "4 First-Class Official SDKs",
      "sdk.docsLink": "Docs →",
      "sdk.tabsAria": "Switch client SDK snippet",
      "sdk.copy": "Copy",
      "sdk.copied": "Copied",

      "live.title": "Live BIDI Voice & A2UI Cards",
      "live.desc": "Two-way speech-to-speech streaming and generative UI.",
      "live.userMsg": "Generate a course cover and deduct credits",
      "live.botMsg": "A2UI progress card pushed · 78%",

      "eco.eyebrow": "Open Ecosystem",
      "eco.title": "Bring Your Own Key (BYOK) — Works With the Models You Already Use",
      "eco.desc": "Already have an OpenAI, DeepSeek, Gemini, or compatible API key? Paste it in /admin/credentials to test everything with zero friction—Fernet-encrypted, $0 platform wallet deduction, no trial caps, and FallbackModel support.",
      "eco.aria": "Supported ecosystem and protocols",
      "eco.c1Title": "Docs & Architecture",
      "eco.c1Desc": "Quickstart, FORCE RLS isolation, 4 SDKs, and Live BIDI guides.",
      "eco.c2Title": "REST / SSE / WebSocket API",
      "eco.c2Desc": "OpenAPI endpoints, token exchange, event replay, and error contracts.",

      "comp.eyebrow": "2025–2026 Comparison",
      "comp.title": "Light Self-Host × Native SDKs × Billing Loop",
      "comp.tabsAria": "Filter comparison category",
      "comp.tabOverview": "Overview",
      "comp.tabCloud": "Cloud AaaS",
      "comp.tabCode": "Code-First OSS",
      "comp.tabLlmops": "Visual LLMOps",
      "comp.tabIm": "Mobile IM AI",

      "comp.thDim": "Dimension",
      "comp.thCloud": "Cloud AaaS",
      "comp.thCloudSub": "Vertex / Volc MA / Bailian",
      "comp.thLlmops": "Visual LLMOps",
      "comp.thCode": "Code-First Server",
      "comp.thIm": "Mobile IM AI",

      "comp.r1Dim": "Infra footprint",
      "comp.r1Cloud": "Cloud-locked",
      "comp.r1Llmops": "Heavy (6 services)",
      "comp.r1Code": "Light–Med",
      "comp.r1Im": "Closed cloud",
      "comp.r1Ours": "✓ PG + Redis only",

      "comp.r2Dim": "Self-hosting",
      "comp.r2Cloud": "Weak",
      "comp.r2Llmops": "✓ Strong",
      "comp.r2Code": "✓ Strong",
      "comp.r2Im": "— None",
      "comp.r2Ours": "✓ Docker Compose",

      "comp.r3Dim": "Native mobile SDKs",
      "comp.r3Cloud": "◐ Direct client",
      "comp.r3Llmops": "Weak",
      "comp.r3Code": "— None",
      "comp.r3Im": "✓ Strong",
      "comp.r3Ours": "✓ 4 built-in",

      "comp.r4Dim": "Seq stream replay",
      "comp.r4Cloud": "DIY wrapper",
      "comp.r4Llmops": "Weak",
      "comp.r4Code": "DIY wrapper",
      "comp.r4Im": "✓ Yes",
      "comp.r4Ours": "✓ PG + Streams",

      "comp.r5Dim": "Open UI protocol",
      "comp.r5Cloud": "◐ Partial",
      "comp.r5Llmops": "Proprietary",
      "comp.r5Code": "Needs bridge",
      "comp.r5Im": "Proprietary IM",
      "comp.r5Ours": "✓ AG-UI / A2UI",

      "comp.r6Dim": "Deep Agent ops",
      "comp.r6Cloud": "✓ Strong",
      "comp.r6Llmops": "Workflow-heavy",
      "comp.r6Code": "✓ Strong",
      "comp.r6Im": "Weak",
      "comp.r6Ours": "✓ ADK + Sandbox + HITL",

      "comp.r7Dim": "B2C credit billing",
      "comp.r7Cloud": "— None",
      "comp.r7Llmops": "— None",
      "comp.r7Code": "— None",
      "comp.r7Im": "— None",
      "comp.r7Ours": "✓ Token + Wallet",

      "comp.badgeIntl": "Global",
      "comp.badgeCn": "China",
      "comp.badgeOss": "OSS + Cloud",
      "comp.badgeMultiTenant": "Multi-tenant",
      "comp.badgeBridge": "Bridge",
      "comp.badgeSelfHost": "Self-host",
      "comp.badgeMicroservice": "Microservices",
      "comp.badgeImCloud": "IM Cloud",

      "comp.cloudVertexDesc": "Managed ADK runtime; tightly bound to GCP with no self-host or B2C billing.",
      "comp.cloudAnthropicDesc": "Managed Claude sandbox & loops; cloud-only, lacks native mobile SDKs.",
      "comp.cloudOpenaiDesc": "Builder + ChatKit UI; locked to OpenAI ecosystem and cloud hosting.",
      "comp.cloudCfDesc": "Edge-native Durable Objects; tied to the Workers actor model.",
      "comp.cloudFirebaseDesc": "Direct mobile SDKs; no server-side multi-agent orchestration or sandbox.",
      "comp.cloudVolcTitle": "Volcengine Managed Agents",
      "comp.cloudVolcDesc": "Full-managed AaaS; public-cloud locked and aimed at larger enterprises.",
      "comp.cloudAliTitle": "Alibaba Bailian / Tencent ADP",
      "comp.cloudAliDesc": "Enterprise workspaces and hosting; tied to each vendor's cloud.",
      "comp.cloudAgoraTitle": "Agora Conversational AI",
      "comp.cloudAgoraDesc": "Ultra-low-latency voice; orchestration, memory, and billing built separately.",

      "comp.codeAgnoDesc": "FastAPI agent server; lacks native SDKs, seq replay, and credit wallets.",
      "comp.codeLanggraphDesc": "Graph state-machine standard; still needs multi-app isolation, SDKs, and billing.",
      "comp.codeAgentfieldDesc": "Closest concept; focused on Web SaaS rather than mobile and media loops.",
      "comp.codeLettaDesc": "Strong layered memory; lighter on cross-platform SDKs, voice, and billing.",
      "comp.codeMastraDesc": "Full-stack TS framework; no native mobile SDKs or monetization layer.",
      "comp.codeBridgeTitle": "ADK + AG-UI Middleware",
      "comp.codeBridgeDesc": "Protocol bridge only; excludes memory, sandboxes, media, and console.",

      "comp.llmopsDifyDesc": "Mature drag-and-drop workflows; weaker mobile replay, AG-UI, and credit guards.",
      "comp.llmopsCozeDesc": "Needs MySQL/Redis/NSQ/ES/Milvus/MinIO—heavy self-host footprint.",
      "comp.llmopsRagDesc": "Built for internal document RAG rather than consumer multi-platform apps.",
      "comp.llmopsNoteHtml":
        "<strong>Note:</strong> Flowise's open-source repo was archived after its 2025 acquisition by Workday.",

      "comp.imConvexDesc": "Reactive multi-client sync; requires adopting Convex's proprietary database.",
      "comp.imStreamDesc": "Polished native UI kits; closed-source pricing with shallow agent orchestration.",
      "comp.imCopilotDesc": "Great React/Next.js DX; does not cover mobile apps or server-side billing.",

      "guide.eyebrow": "Candid Fit Guide",
      "guide.title": "When to Pick Us — and When to Pick Something Else",
      "guide.yesBadge": "Best Fit",
      "guide.yesTitle": "Built for Bahew Agent",
      "guide.yes1Title": "Mobile & Cross-Platform AI Apps",
      "guide.yes1Desc": "Streaming, offline resume, memory, media, and credit guards in one backend.",
      "guide.yes2Title": "Multi-App AI Product Portfolios",
      "guide.yes2DescHtml": "Native <code>FORCE RLS</code> isolation, shared gateways, and per-app quotas.",
      "guide.yes3Title": "Compliance & Lean Operations",
      "guide.yes3Desc": "Fast private deployment on standard PostgreSQL + Redis.",
      "guide.yes4Title": "Developers With Existing Model Keys",
      "guide.yes4Desc": "Plug in your own OpenAI, DeepSeek, or Gemini key (BYOK) to test every feature with $0 platform fees.",
      "guide.noBadge": "Alt",
      "guide.noTitle": "Better Served Elsewhere",
      "guide.no1Title": "Internal Knowledge-Base Q&A",
      "guide.no1DescHtml": "Pick <strong>FastGPT</strong> or <strong>MaxKB</strong>.",
      "guide.no2Title": "Ops-Driven Visual Workflows",
      "guide.no2DescHtml": "Pick <strong>Dify</strong> or <strong>Coze</strong>.",
      "guide.no3Title": "Single Public-Cloud Lock-In",
      "guide.no3DescHtml": "Pick <strong>Volcengine MA</strong>, <strong>Bailian</strong>, or <strong>Vertex AI</strong>.",
      "guide.no4Title": "Lightweight React/Next.js Copilot",
      "guide.no4DescHtml": "Pick <strong>Vercel AI SDK + CopilotKit</strong>.",

      "cta.eyebrow": "Start Building",
      "cta.titleHtml": "Focus on Product Experience.<br>Leave Agent Infra to Us.",
      "cta.desc": "Bring your own OpenAI, DeepSeek, or Gemini key (BYOK) for zero-friction testing—read the docs or open the Admin Console.",
      "cta.docs": "Read Docs",
      "cta.admin": "Open Admin",

      "footer.brandDesc":
        "Lightweight self-hosted Agent backend for multi-platform AI apps. Built on Google ADK, AG-UI 1.0, A2UI, PostgreSQL (pgvector), and Redis.",
      "footer.col1Title": "Docs & Resources",
      "footer.col1Api": "API Reference",
      "footer.col1Admin": "Admin Console (/admin/)",
      "footer.col2Title": "Architecture",
      "footer.col2Cap": "Capabilities",
      "footer.col2Console": "Live Admin Console",
      "footer.col2Sov": "Sovereignty & RLS",
      "footer.col2Comp": "Comparison",
      "footer.col2Guide": "Fit Guide",
      "footer.col3Title": "About Bahew",
      "footer.col3Home": "Bahew Website",
      "footer.col3Privacy": "Privacy Policy",
      "footer.col3Terms": "Terms of Service",
    },
  };

  let currentLang = "zh";

  const getLang = () => currentLang;

  const t = (key, lang = currentLang) => {
    const dict = TRANSLATIONS[lang] || TRANSLATIONS.zh;
    if (Object.prototype.hasOwnProperty.call(dict, key)) return dict[key];
    if (Object.prototype.hasOwnProperty.call(TRANSLATIONS.zh, key)) return TRANSLATIONS.zh[key];
    return key;
  };

  const applyLanguage = (lang, options = {}) => {
    const resolved = normalizeLang(lang) || "zh";
    currentLang = resolved;

    if (typeof document !== "undefined") {
      document.documentElement.lang = resolved === "en" ? "en" : "zh-CN";
      document.documentElement.dataset.lang = resolved;

      document.title = t("meta.title", resolved);
      const descMeta = document.querySelector('meta[name="description"]');
      if (descMeta) descMeta.setAttribute("content", t("meta.description", resolved));

      const applyAttr = (selector, setter) => {
        document.querySelectorAll(selector).forEach((el) => {
          const key = el.getAttribute(selector.slice(1, -1));
          if (!key) return;
          setter(el, t(key, resolved));
        });
      };

      applyAttr("[data-i18n]", (el, val) => {
        el.textContent = val;
      });
      applyAttr("[data-i18n-html]", (el, val) => {
        el.innerHTML = val;
      });
      applyAttr("[data-i18n-aria]", (el, val) => {
        el.setAttribute("aria-label", val);
      });
      applyAttr("[data-i18n-alt]", (el, val) => {
        el.setAttribute("alt", val);
      });
      applyAttr("[data-i18n-title]", (el, val) => {
        el.setAttribute("title", val);
      });
      applyAttr("[data-i18n-href]", (el, val) => {
        el.setAttribute("href", val);
      });
      applyAttr("[data-i18n-prompt]", (el, val) => {
        el.dataset.prompt = val;
      });
      applyAttr("[data-i18n-caption]", (el, val) => {
        el.dataset.caption = val;
      });
      applyAttr("[data-i18n-fact]", (el, val) => {
        el.dataset.fact = val;
      });
      applyAttr("[data-i18n-tour-title]", (el, val) => {
        el.dataset.title = val;
      });
      applyAttr("[data-i18n-tour-desc]", (el, val) => {
        el.dataset.desc = val;
      });

      document.querySelectorAll("[data-lang-choice]").forEach((btn) => {
        const active = btn.getAttribute("data-lang-choice") === resolved;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-pressed", String(active));
      });

      document.querySelectorAll("[data-lang-toggle]").forEach((btn) => {
        btn.textContent = resolved === "en" ? "中文" : "EN";
        btn.setAttribute(
          "aria-label",
          t(resolved === "en" ? "nav.toggleToZhAria" : "nav.toggleToEnAria", resolved)
        );
      });

      document.documentElement.classList.remove("i18n-pending");
    }

    if (options.persist && typeof window !== "undefined") {
      try {
        window.localStorage.setItem(STORAGE_KEY, resolved);
      } catch {
        // Ignore storage write errors
      }
    }

    if (options.syncUrl && typeof window !== "undefined" && window.location && window.history) {
      try {
        const url = new URL(window.location.href);
        if (url.searchParams.has("lang")) {
          url.searchParams.set("lang", resolved);
          window.history.replaceState(null, "", url.toString());
        }
      } catch {
        // Ignore history errors
      }
    }

    if (typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
      window.dispatchEvent(new CustomEvent("bahew:langchange", { detail: { lang: resolved } }));
    }

    return resolved;
  };

  const api = {
    STORAGE_KEY,
    TRANSLATIONS,
    normalizeLang,
    detectBrowserLanguage,
    resolveLanguage,
    getLang,
    t,
    applyLanguage,
  };

  if (typeof window !== "undefined") {
    window.BahewI18n = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
