# 许可范围与使用场景

Bahew Agent 采用**分范围双轨许可**。本页用于解释常见使用场景，具体法律条款以仓库根目录的 [LICENSE](../LICENSE)、各 SDK 目录下的 `LICENSE` 以及第三方许可证为准。

## 许可范围划分

| 范围 | 目录 / 组件 | 适用协议 | 性质 |
| --- | --- | --- | --- |
| **Part A：服务端与管理后台** | `src/saas_agent/`、`admin/`、`alembic/`、`Dockerfile`、`docker-compose*.yml`、`scripts/`、文档 | **Bahew Agent Source Available License 1.0** | 源码可用（对商用分发、代部署及对外托管有限制，**不是** OSI 定义的开源协议） |
| **Part B：四端官方客户端 SDK** | `sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/` | **Apache License, Version 2.0** | 标准 OSI 开源协议，可自由集成至商业与闭源客户端应用 |
| **第三方依赖与内置 Skill** | `pyproject.toml`、`admin/package.json`、`skills/imagegen/` | 各自原始协议（见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)） | 不受 Part A 限制，保留原许可证权利 |

## 常见场景对照表（针对 Part A 服务端与管理后台）

| 场景 | 是否需要事先书面商业授权 |
| --- | --- |
| 个人自部署、学习、研究 | 不需要 |
| 公司或工作室自部署，供**本组织内部**使用 | 不需要 |
| 为本组织内部业务二次开发、修改界面、接入模型与工具 | 不需要（无需公开内部修改） |
| 在自有商业 App（iOS / Android / Web / Desktop）中集成四端 `Apache-2.0` 客户端 SDK | **不需要**（SDK 独立适用 Apache-2.0） |
| 在保留许可、版权、来源与修改说明的前提下，免费分享社区 Fork 源码或镜像 | 不需要（但不得附带受限的商业交付或对外托管服务） |
| 售卖安装包、套壳版、白标版，或将服务端作为付费产品组成部分分发 | **需要** |
| 收费替第三方安装、部署、迁移、定制交付或代运维（含单客户私有化交付） | **需要** |
| 向第三方提供对外服务（External Service）：含托管 SaaS、对外开放网页操作、账号或 API（不论收费/免费、单租户/多租户、营利/非营利） | **需要** |
| 销售独立教程、培训、一般技术咨询，或演示/指导用户合法自行部署 | 不需要 |
| 卖课同时附送已部署系统，或声称软件免费仅收取安装/部署/维护费 | **需要**（按实际交付内容判断，不得借名义规避） |

> **说明**：“本组织（Your Organization）”指同一法律实体及受其指导、仅为内部用途使用软件的人员，不自动包含客户、关联公司或其他独立实体。

## 品牌、署名与修改声明

- 请保留原有版权、许可证、`NOTICE` 与第三方声明。
- 社区修改版须清晰标注改动内容，不得冒充 Bahew Agent 官方发布版本，亦不得未经许可暗示官方背书或认证；如实说明软件来源是允许的。
- 本许可不授予商标或认证权；在合规内部使用或产出内容时不强制附加 Logo 或水印。

## 申请商业授权

如需以下授权，请发送邮件至 **[hami@bahew.com](mailto:hami@bahew.com)**，并说明业务形态、部署规模、是否涉及多租户对外服务或白标交付：

- 商业转售、白标或嵌入付费产品；
- 收费代部署、定制开发交付或代运维；
- 对外托管服务（External Service，含单/多租户及公益托管）。

> 一般咨询回复不构成正式授权，具体许可范围以双方签署的书面授权为准。

## 贡献者许可说明

- 向 **Part A**（服务端、管理后台、运维脚本与文档）有意提交的原创贡献，默认按 Part A 贡献，并依 `LICENSE` Part A 第 8 条向官方 `mylovehendy/bahew-agent` 仓库维护者授予复制、修改、分发及按 Part A 或单独商业条款再许可的非独占、永久、不可撤销、全球、免版税著作权许可；贡献者保留自身版权。
- 向 **Part B**（`sdk/python/`、`sdk/typescript/`、`sdk/android/`、`sdk/swift/`）提交的原创贡献，默认按 **Apache License, Version 2.0**（含其第 5 条）授权。
- 详见 [CONTRIBUTING.md](../CONTRIBUTING.md)。
