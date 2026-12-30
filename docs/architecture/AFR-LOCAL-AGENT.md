# AFR 本机 Agent 架构

AFR 保留研究资料的身份和证据，组织文件收录、签发与故障恢复。通过统一运行时适配层，已获许可的结构化语义工作可在 OpenAI Codex CLI（默认）与 Google Antigravity CLI（`agy`）之间自由选择或分角色混搭。Obsidian 展示本机 Markdown 和 Canvas，Autoloop 用本机接口在工单里找资料并回查出处，Codex 与 Antigravity 会话均可通过本机 MCP 读取获准的文章与知识总结。

## 模块与职责

| 模块 | 持有的状态与行为 | 实现入口 |
| --- | --- | --- |
| 投放与去重 | 检查写稳和目录身份，按原件 SHA-256 复用已收录版本，分批接收积压 | [intake.py](../../afr_agent/intake.py) · [inbox_delta.py](../../afr_agent/inbox_delta.py) · [watch_inventory.py](../../afr_agent/watch_inventory.py) |
| 材料解析 | 提取原文、表格、文字层与脚注，保留缺页、长段和上下文位置 | [PDF](../../afr_agent/pdf_intake.py) · [HTML](../../afr_agent/html_intake.py) · [DOCX](../../afr_agent/_docx/document_representation/adapters/native_docx.py) · [PPTX](../../afr_agent/pptx_intake.py) · [分段](../../afr_agent/material_text.py) · [质量计数](../../afr_agent/material_quality.py) |
| 实体别名归一 | 提供常见中英文研究实体别名映射，增强跨篇召回与知识检索 | [entities.py](../../afr_agent/entities.py) |
| 本机存储 | 统一 SQLite 连接与 `busy_timeout`，核对文件身份与内容，保护并发编辑 | [storage.py](../../afr_agent/storage.py) · [native_files.py](../../afr_agent/native_files.py) |
| 知识账本 | 分段读取 JSON、按需选择事件字段、检测旧快照与中断写入 | [ledger_io.py](../../afr_agent/ledger_io.py) |
| 本机工作流 | 保存各固定版本的阶段、失败退避与重试。文章和知识分别限并发。授权暂停不消耗重试次数 | [workflow.py](../../afr_agent/workflow.py) · [article_queue.py](../../afr_agent/article_queue.py) · [progress.py](../../afr_agent/progress.py) |
| 文章处理（一次萃取） | 归纳全文主题、标准化观点（含实体/日期/阶段/领域）与长文全局大纲并行分区，结合引文纠偏、数值核对提示与锁定已过审卡局部复核逐篇签发 | [semantic.py](../../afr_agent/semantic.py) · [presentation.py](../../afr_agent/presentation.py) |
| 引文检查 | 逐字引文边界、数字与方向、原段和观点归属校验 | [evidence_quality.py](../../afr_agent/evidence_quality.py) |
| 知识策展与总结 | 在获准范围内排序与预读旧主题，分段整理、校读和续跑，按签发观点继承证据，提交时核对并发变更。兼容旧批量模式 | [curator.py](../../afr_agent/curator.py) · [curator_context.py](../../afr_agent/curator_context.py) · [knowledge_access.py](../../afr_agent/knowledge_access.py) · [knowledge.py](../../afr_agent/knowledge.py) |
| 阅读入口 | 组合已发生的进度与计时，更新受影响的目录分册，保留手动编辑 | [watch_home.py](../../afr_agent/watch_home.py) · [dashboard.py](../../afr_agent/dashboard.py) · [reading_canvas.py](../../afr_agent/reading_canvas.py) · [catalog_publication.py](../../afr_agent/catalog_publication.py) |
| 历史研究问题 | 兼容历史候选研究问题采纳、版本读取与讨论归档 | [reconcile.py](../../afr_agent/reconcile.py) · [questions.py](../../afr_agent/questions.py) |
| 多运行时路由 | 解析 `--runtime`/`--model`/`--effort` 与 `0600` 私有 `--model-config`，按角色分配运行时与出站目的地 | [runtime.py](../../afr_agent/runtime.py) |
| Codex 适配 | 调用已登录的 `codex exec`，经 JSON Schema 接收结构化结果，限定临时运行目录、禁用外部工具与响应分类 | [codex.py](../../afr_agent/codex.py) |
| Antigravity 适配 | 调用本机 `agy`（macOS 下经 Seatbelt 沙箱 + 严格禁工具配置 + `stream-json` 握手核验），复用系统 Keychain 无界面认证 | [antigravity.py](../../afr_agent/antigravity.py) |
| 后台监听部署 | 预检目录、许可与无界面模型认证，原子安装 macOS LaunchAgent（放文件即自动运行，无需打开桌面应用） | [install_afr_watch.py](../../scripts/install_afr_watch.py) |
| 本机检索 | 解析当前可见的 Markdown，返回段落标识 `ref`、正文版本 `revision` 和可打开位置 | [library.py](../../afr_agent/library.py) · [命令入口](../../afr_agent/__main__.py) |
| MCP 研究会话 | 通过本机 MCP 向 Codex 或 Antigravity 暴露 `search_articles`、`search_knowledge`、`get_workflow_status` 及固定文章/观点/知识主题读取，支持 `--allow-signed` 与 `--new-articles` 双重门锁授权 | [mcp.py](../../afr_agent/mcp.py) · [mcp_articles.py](../../afr_agent/mcp_articles.py) · [MCP 配置](../../afr_agent/README.md#在-codex-或-antigravity-读取和修改) |

## 从新增一篇到首页可读

1. 监听器在同一进程内保留投放目录的文件标识和未读顺序。已有路径分批轮查，新增文件从当前目录描述符重新读取。遇到文件未写稳、消失或被同名替换时，以实际打开的文件为准。首轮最多接收 8 个新版本，积压按先后顺序续收。单轮 200 毫秒的让出时间在文件边界检查，单文件耗时不受这个数字限制。
2. 固定原文、快速预览、文章队列各有恢复入口。预览失败单独排队，不能因重试预览覆盖手改或重复签发。收录和工作流的 SQLite 各自提交。启动或核对发现队列回退时，由固定版本补全缺项。
3. 监听进程只缓存可跳过的工作。`source_time_revision` 追踪原件日期变更，`admission_revision` 追踪影响入队身份的变更。其他进程写入知识回执时，下一轮仍读取工作流新状态，投放目录无需因此重扫。更换库文件、基线、目录或相关版本失配会触发重新核验。许可判断始终以当次调用为准。
4. 一篇校读通过就发布文章并补索引。知识任务可以继续等待其他来源。首页进度、历史知识摘要和分类目录分别更新。分类超过 360 篇时，先写分册再写分类首页，写入前后核对内容。若页面已被手改，保留用户版本，必要时让上一级入口展开目录。
5. 程序重启会丢弃进程内的投放与布局缓存。原件、签发记录、阶段回执与知识账本仍在本机。需要全量核验时，在没有其他监听器占用的情况下执行 `watch --once`。只更新视图时按[项目约定](../../AGENTS.md)执行 `refresh-views` 与 `dashboard`。

## 大库读写与并发编辑

知识账本仍是标准 JSON。新写入的事件每 256 条分段，单行上限 128 MiB。旧格式和外部重新排版过的文件可回到完整解析，上限 512 MiB。只读查询可以只留下所需字段，读取时仍会检查全文件。裁剪过的快照禁止写回。更新必须基于同一代完整账本，逐段核对，没有变化时保留文件时间。上传单件的限制独立生效。

发布前在同一目录写好临时件并刷盘。支持文件交换时，交换后复核原件，若发现用户刚刚保存过，只有在新件仍未被改动时才换回。文件系统不支持交换时，先保留旧件，再以不覆盖现有文件的硬链接发布，期间原路径可能短暂不可见。无法核实的版本保留在 `.afr-write-*`，发布检查会报错。若账本消失且存在中断文件，读写会停止，不能按空库初始化。先停止写入、备份整个库，再对照恢复点、原路径与暂存件。保存时已打开旧文件描述符的程序可能继续写入旧文件，迁移前需要先退出这类编辑器。

`list_articles` 的版本范围、许可和批量收录回执只用于当次 MCP 请求。每次翻页从许可文件重新确定范围，并检查归档位置、迁入清单和已经读过的迁入稿。发生 `revision_changed` 时丢弃本轮已拼接的结果，重新从第一页读取。每页核对的版本数可能大于可展示文章数，按照 [MCP 分页说明](../../afr_agent/README.md#文章列表与检索的调用变化)处理 `next` 与异常项。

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
    A->>L: 带 ref 和 revision 回读，可附 path 直达文件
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
