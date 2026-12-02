# AFR 本机 Agent 架构

AFR 保留研究资料的身份和证据，组织文件收录、签发与故障恢复。通过统一运行时适配层，已获许可的结构化语义工作可在 OpenAI Codex CLI（默认）与 Google Antigravity CLI（`agy`）之间自由选择或分角色混搭。Obsidian 展示本机 Markdown 和 Canvas，Autoloop 用本机接口在工单里找资料并回查出处，Codex 与 Antigravity 会话均可通过本机 MCP 读取获准的文章与知识总结。

## 模块与职责

| 模块 | 持有的状态与行为 | 实现入口 |
| --- | --- | --- |
| 投放收录 | 检查文件写稳，按原件 SHA-256 去重，支持 PDF 表格转 Markdown 与双栏阅读序，固定可读段落与解析缺口 | [intake.py](../../afr_agent/intake.py) |
| 实体别名归一 | 提供常见中英文研究实体别名映射，增强跨篇召回与知识检索 | [entities.py](../../afr_agent/entities.py) |
| 本机存储与原子写 | 统一 SQLite 连接与 `busy_timeout` 并发锁控制，提供同卷原子文件投影写入 | [storage.py](../../afr_agent/storage.py) |
| 本机工作流 | 保存各固定版本的处理状态、失败退避与重试，支持单篇并发（`--workers 1–12`）与按实体/领域不重叠拆分的知识策展多泳道并行调度（`--knowledge-workers 1–4`） | [workflow.py](../../afr_agent/workflow.py) |
| 文章处理（一次萃取） | 归纳全文主题、标准化观点（含实体/日期/阶段/领域）与长文全局大纲并行分区，结合引文纠偏、数值核对提示与锁定已过审卡局部复核逐篇签发 | [semantic.py](../../afr_agent/semantic.py) · [presentation.py](../../afr_agent/presentation.py) |
| 知识策展与总结 | 默认采用工具驱动增量策展（首轮预装 Top-3 高相关老主题 + 无锁只读全库检索 + `viewpoint_id` 确定性继承 + 独立差量校读 + 乐观短锁提交与跨泳道冲突自动重合并），并兼容旧批量模式与多泳道实时进度投影 | [curator.py](../../afr_agent/curator.py) · [knowledge.py](../../afr_agent/knowledge.py) · [dashboard.py](../../afr_agent/dashboard.py) |
| 历史研究问题 | 兼容历史候选研究问题采纳、版本读取与讨论归档 | [reconcile.py](../../afr_agent/reconcile.py) · [questions.py](../../afr_agent/questions.py) |
| 多运行时路由 | 解析 `--runtime`/`--model`/`--effort` 与 `0600` 私有 `--model-config`，按角色分配运行时与出站目的地 | [runtime.py](../../afr_agent/runtime.py) |
| Codex 适配 | 调用已登录的 `codex exec`，经 JSON Schema 接收结构化结果，限定临时运行目录、禁用外部工具与响应分类 | [codex.py](../../afr_agent/codex.py) |
| Antigravity 适配 | 调用本机 `agy`（macOS 下经 Seatbelt 沙箱 + 严格禁工具配置 + `stream-json` 握手核验），复用系统 Keychain 无界面认证 | [antigravity.py](../../afr_agent/antigravity.py) |
| 后台监听部署 | 预检目录、许可与无界面模型认证，原子安装 macOS LaunchAgent（放文件即自动运行，无需打开桌面应用） | [install_afr_watch.py](../../scripts/install_afr_watch.py) |
| 本机检索 | 解析当前可见的 Markdown，返回段落标识 `ref`、正文版本 `revision` 和可打开位置 | [library.py](../../afr_agent/library.py) · [命令入口](../../afr_agent/__main__.py) |
| MCP 研究会话 | 通过本机 MCP 向 Codex 或 Antigravity 暴露 `search_articles`、`search_knowledge`、`get_workflow_status` 及固定文章/观点/知识主题读取，支持 `--allow-signed` 与 `--new-articles` 双重门锁授权 | [mcp.py](../../afr_agent/mcp.py) · [MCP 配置](../../afr_agent/README.md#在-codex-或-antigravity-读取和修改) |

## 证据与恢复

原件 SHA-256 标识输入文件。固定段落和白板话题分别提供对应的锚点，阅读页重新排版时继续使用同一话题定位。研究问题使用独立 ID 和修订版本，保留来源当时的关系与讨论。搜索使用当前笔记；若内容已修改，旧命中读回会报告版本变化，操作者可重新检索后复核。

```mermaid
sequenceDiagram
    participant A as Autoloop 工单
    participant L as AFR 本机查询
    participant O as Obsidian 资料与问题笔记
    A->>L: 搜索关键词和范围
    L->>O: 查询当前 Markdown
    L-->>A: ref、revision、摘录与位置
    A->>L: 带 ref 和 revision 回读
    alt 版本相同
        L-->>A: 返回完整段落和出处
    else 内容版本已变
        L-->>A: 返回 revision_changed
        A->>L: 重新查询
    end
```

工作流签发前验证阅读计划对应的固定证据。读入失败保留原件及到达的状态。重新启动监听可续跑；用户手工改过的已发表文件受到冲突保护。数据迁移使用本机备份与写前校验。日常运行、退避、人工重试、隔离复验和恢复命令见 [AFR 本机使用说明](../../afr_agent/README.md)。

## 权限边界

- 本机收录、检索和固定原文对照无需模型许可。原件正文进入自动研读前由 AFR 按出站目的地检查准入范围，每次真实模型调用前重新读取许可文件（`destination` 或 `destinations` 必须覆盖当前角色所选供应商）。历史版本仍可在本机检索与阅读。
- 文章角色与知识总结角色可独立配置为 Codex CLI（`codex_exec`）或 Google Antigravity CLI（`antigravity_cli`）。两个适配器均使用临时隔离目录、禁止外部工具调用并强制校验 JSON Schema 结构化输出；Antigravity CLI 在 macOS 下额外受 Seatbelt 沙箱保护，仅放行可执行程序与 `/usr/bin/security`（Keychain），无需打开桌面应用即可在后台运行。程序验证返回结构及来源范围后才保存签发结果。
- MCP 只读工具按 `--runtime`/`--destination` 对应的会话许可严格过滤文章、研究问题与知识总结来源；混合来源的知识主题仅在全部来源均获授权时暴露跨事件综合文案。写入讨论使用显式配置与版本校验。

[知识总结设计](../research/AFR-KNOWLEDGE-SUMMARY-DESIGN.md) · [配置样例](../examples/)
