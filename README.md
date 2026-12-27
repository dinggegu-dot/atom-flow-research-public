# Atom Flow Research · AFR

> **把研报放进本机目录，让 Obsidian 长成一座可回溯出处、可跨篇演进、可被 AI 随时检索的研究大脑。**

AFR（Atom Flow Research）是一套 **Local-First 的本机研报研究引擎**。把 PDF / DOCX / Markdown 放进投放目录，AFR 自动还原版面与固定原文锚点，经多路并行 Agent 一次萃取、独立校读并逐篇签发进 **Obsidian**；随后由多泳道并行知识策展 Agent 持续追踪「具体对象 × 跟踪维度」的进展、佐证、分歧与更正，并通过标准 **MCP 协议**无缝接入 **Google Antigravity** 与 **OpenAI Codex**。

[afr](#afr) · [文件治理与目录架构](#文件治理与四层-obsidian-目录架构) · [白板空间设计与实景](#obsidian-白板设计精髓与真实实景) · [Agent 设计](#agent-设计) · [并行流水线](#并行流水线) · [快速开始](#快速开始) · [双端 MCP 检索](#双端-mcp-即时检索)

---

## afr

**Atom · 最小的完整论述。** AFR 以能独立读懂的最小话题为单位。哪怕论述跨了几段，也把作者的观点、理由和适用条件放在一起，并留下可回查的固定原文出处（`#^eN`）。

**Flow · 同一主题的来龙去脉。** AFR 从长文的不同段落和多份材料里找出围绕同一研究主题的观点和证据，按材料时间接到同一条时间线上。新进展、独立佐证、不同分歧和后续更正各有位置。

**Research · 沿着证据继续研究。** 先读懂单条论述，再对照多份材料，判断结论在什么条件下成立、新证据是否改变了原有判断；随时在 Obsidian 中浏览白板，或在 Antigravity / Codex 对话里毫秒级检索全部观点与原文。

---

## 核心特性

| 维度 | 你会得到什么 |
| --- | --- |
| **投递即签发** | 放进 PDF / DOCX / Markdown，macOS 后台静默守护自动还原 PDF 矢量表格与双栏版面、固定段落锚点（`#^e1..N`），逐篇校读通过即在 Obsidian 可读。 |
| **双层真并行** | 单篇研读支持 **1–12 路并行**（`--workers`），知识策展支持按实体/领域不重叠拆分的 **1–4 路无锁并行**（`--knowledge-workers`）与乐观短锁落盘，批量消化几十篇研报也能高效收尾。 |
| **多运行时自由路由** | 统一路由层支持 **Google Antigravity CLI（`agy` · Gemini 4 Hydrogen High，免 API Key）**、**OpenAI Codex CLI** 或按 4 个角色自由混搭，全链路沙箱隔离与 `0600` 目的地独立授权。 |
| **双端 MCP 毫秒级检索** | 同时接入 Antigravity 与 Codex；共提供 **16 项只读 MCP 工具**，内置中英文实体别名（如 `英伟达 / NVIDIA`、`先进封装 / CoWoS`）、一步复合研究包 `build_research_pack`（`search_knowledge` ~10 ms）及 6 路脱敏结构化信号出箱，一键直达 `obsidian://` 原文。 |

---

## 文件治理与四层 Obsidian 目录架构

AFR **没有独立的云端 Web 看板**——它的入口就是你桌面的「研报」文件夹，终点就是你本机的 **Obsidian Vault**（纯 Markdown + JSON Canvas，零云端锁定）。所有文件治理、归档路径、锚点绑定与白板渲染均由确定性代码严格把关：

1. **随手投放即治理（`filing.py` + `intake.py`）**：把 PDF / DOCX / 会议纪要拖进投放目录，后台 `afr_agent watch` 在文件落稳 2 秒后以 `SHA-256` 指纹去重；自动识别 `export_1234`、`未命名文档`、`下载(1)` 等机器名并从标题/前四段提炼可读题名；按 **题名 `×20` / 小标题 `×4` / 正文 `×1`** 权重自动归入 6 大实质领域（置信不足则入 `待整理` 绝不误分），同时还原 PDF 双栏与矢量表格、刻入永久段落锚点 `## 第 N 段 ... ^eN`（读取缺口记入 `资料档案/读取核验`）。
2. **极简三入口、四层目录骨架（禁止平铺与重复入口）**：
   - **`AFR 阅读首页.canvas`**（真实白板，实时汇总 `最近投放`、`上一批的主题变化` 与 `逐篇进度与批次耗时`）
   - **`资料档案/`**（逐篇图书馆：`资料档案.canvas` → 6 大领域白板 → 每篇文章独立目录含 `原件` + `固定原文.md` + `完整阅读.md` + `文章白板.canvas` + `篇内论述/*.canvas`）
   - **`知识总结/`**（跨篇知识网络：`知识总结总白板.canvas` → 21+ 细分分类目录，每类含 `分类名总览.canvas` → 每个「具体对象 × 积累维度」议题独立目录含 **1 张问题主白板 `.canvas`** + **`论述/*.canvas`**）

![AFR 系统架构：本地 Obsidian 底座、多运行时并行引擎与双端 MCP 检索](docs/assets/afr-architecture.png)

---

## Obsidian 白板设计精髓与真实实景

AFR 的阅读体验全部原生构建在 Obsidian Canvas 上，并由程序按统一排版标准自动计算空间几何与低饱和配色（[board_style.py](afr_agent/board_style.py) + [afr-directory-pilot.css](afr_agent/afr-directory-pilot.css) 经 `color-mix(..., 14%, var(--background-primary))` 柔色渲染；**同一观点链的标签、卡片、连线和续列始终同色**）：

### 1. 研报文件夹 → 四层目录 → 单篇「阅读地图 + 分支扇出」白板

在单篇 `文章白板.canvas`（[presentation.py](afr_agent/presentation.py)）中，顶部自动生成 **文章入口与阅读地图**（每行最多 4 列，超长自动换第 2 行阅读地图，告别思维导图拉成长蛇的痛点）：顺序推导垂直成列（每列最多 4 张续列延续同色）；当同一主线下出现 2–4 个独立判断时，程序自动触发 **跨列分支扇出（Fanout）** 将独立判断并排展开。每张卡写清 3–5 句完整论证，点击标题直接钻入该论点的纵线 `篇内论述/*.canvas` 与固定原文。

![AFR 真实工作流：研报文件夹、Obsidian 四层目录与单篇阅读地图和分支扇出白板实景](docs/assets/afr-obsidian-vault-architecture.png)

### 2. 跨篇「具体对象 × 维度」主白板：远景按月 · 中景两列齐平 · 近景纵线回原文

在跨篇 `知识总结`（[knowledge.py](afr_agent/knowledge.py) + [reading_canvas.py](afr_agent/reading_canvas.py)）中，拒绝仅凭关键词建题，严格以 **「具体对象 × 积累维度」** 追踪 **新增 / 进展 / 佐证 / 转载 / 分歧 / 更正与撤回** 六种演进关系，并用三级阅读几何排布同一张问题主白板：
- **远景缩小**：按原件真实修改时间分月画组，月份标签完整写明条数与代表判断（自定义 CSS 防缩小截字）；
- **中景正常缩放**：顶部「按月选读」+ **2–4 支分论点并排**；下方时间线严格 **每行最多 2 张、按同行最高卡片自动留白齐平**，读完一行向右、下一行向下，不再被迫滚回顶部；
- **近景钻入 `论述/*.canvas`**：点击任一卡片打开单列纵线白板，按 `观点口径 → 作者理由 → 所属分论点 → 判断边界 → 固定原文依据（直链段号）→ 返程导航` 顺畅核对。后续排版升级只需本机 `refresh-views` 无模型重绘，检测人工修改即停手保护手写区。

![AFR 真实算力产能主题主白板与 6 卡纵线论述白板实景](docs/assets/afr-obsidian-compute-timeline.png)

### 3. 历史脱敏实拍对照：半导体与存储分类总览 → HBM 按月时间线 → 论述

![脱敏后的 Obsidian HBM 实拍，展示分类主题卡、双列时间线和带段号的具体论述](docs/assets/afr-obsidian-hbm.png)

---

## Agent 设计

AFR 将研究拆分为两类职责清晰、严格受控的 Agent，之间通过已签发观点 `viewpoint_id` 与固定原文段落 `#^eN` 确定性交接：

- **文章一次萃取 Agent（`semantic.py`）**：单次研读同步产出白板卡片与标准化观点（含发言者、类型、依据、适用条件、实体、事件时间、阶段与领域建议）；长文先扫提纲统一主线再最多 3 路分区并行。引入引文标点自动纠偏、数值遗漏提示与**锁卡局部复核**（返工仅复审修改卡及 ±1 边界卡）。
- **工具驱动知识策展 Agent（`curator.py`）**：每批聚焦 1–3 篇新签发文章，首轮自动预装 Top-3 高相关老主题近期事件，按需调用本机只读工具检索全库；提交时只需填 `viewpoint_id`，程序确定性还原精确原文（零抄写漂移）；独立校读者仅输出差量裁决（`approved / dropped / patched / added`），落盘瞬间以乐观短锁校验并发冲突并自动重合并。

![AFR 双 Agent 协同设计：文章一次萃取 Agent 与工具驱动知识策展 Agent](docs/assets/afr-two-agents.png)

[文章分类标准](afr_agent/ARTICLE-BOARD-STANDARD.md) · [知识总结标准](afr_agent/KNOWLEDGE-SUMMARY-STANDARD.md) · [知识总结设计细则](docs/research/AFR-KNOWLEDGE-SUMMARY-DESIGN.md)

---

## 并行流水线

投放目录内的文件按单篇进入并行队列，哪篇先通过校读哪篇立即签发可读；知识策展按实体/领域不重叠拆成多条泳道无锁并发运行，同一核心实体的文章自动串行或合批，兼顾高吞吐与时间线连贯性。

![AFR 端到端并行研报流水线：收录、逐篇并行签发、分泳道并行策展与双端 MCP 检索](docs/assets/afr-workflow.png)

---

## 技术结构与安全边界

| 层级 | 核心模块 | 职责说明 |
| --- | --- | --- |
| **收录与解析** | [intake.py](afr_agent/intake.py) · [entities.py](afr_agent/entities.py) · [storage.py](afr_agent/storage.py) | PDF 矢量表格转 Markdown 与双栏序恢复、SHA-256 去重、中英文实体别名归一、SQLite WAL 并发存储与原子写盘 |
| **单篇引擎** | [semantic.py](afr_agent/semantic.py) · [presentation.py](afr_agent/presentation.py) · [board_style.py](afr_agent/board_style.py) | 一次深度萃取、长文提纲并行分区、引文自动纠偏、锁卡局部复核、柔和浅色文章白板与分章完整阅读渲染 |
| **知识策展** | [curator.py](afr_agent/curator.py) · [knowledge.py](afr_agent/knowledge.py) · [dashboard.py](afr_agent/dashboard.py) | 首轮 Top-3 预装、受控只读工具回路、`v-id` 确定性继承、差量校读、乐观短锁提交、分类总览与首页实时进度 |
| **本机阅读台** | [columns.py](afr_agent/columns.py) · [workbench.py](afr_agent/workbench.py) · [reality.py](afr_agent/reality.py) | 五栏增量编排、读后变化、原文底账、悬念深翻、待兑现日历 |
| **调度与多运行时** | [workflow.py](afr_agent/workflow.py) · [runtime.py](afr_agent/runtime.py) · [antigravity.py](afr_agent/antigravity.py) · [codex.py](afr_agent/codex.py) | `--workers 1–12` 与 `--knowledge-workers 1–4` 并行调度、4 角色模型路由、macOS Seatbelt 沙箱与 Keychain 无界面认证 |
| **MCP 与部署** | [mcp.py](afr_agent/mcp.py) · [library.py](afr_agent/library.py) · [install_afr_watch.py](scripts/install_afr_watch.py) | Antigravity / Codex 双端 MCP 检索服务、双重门锁授权（`--allow-signed` / `--new-articles`）、macOS LaunchAgent 一键部署 |

- **严格本地隐私边界**：原件、个人知识库、运行备份与 `0600` 许可文件全部保存在本机；任何模型出站均需按目的地显式授权（`"Google Antigravity"` / `"OpenAI Codex"` 或 `"destinations"` 数组），Antigravity CLI 在 macOS 下受 Seatbelt 沙箱强制隔离且严禁外部工具调用。

---

## 快速开始

### 1. 30 秒验证本机收录与检索（无需模型与 API Key）

本机需要 Python 3.11 或更高版本。直接用仓库自带的合成 Markdown 样例验证收录、原文检索和本机模型状态：

```sh
demo=$(mktemp -d)
mkdir "$demo/inbox" "$demo/vault"
cp 'afr_agent/tests/fixtures/上架率小样.md' "$demo/inbox/"

python3 -m afr_agent scan --inbox "$demo/inbox" --vault "$demo/vault"
python3 -m afr_agent search --vault "$demo/vault" --scope source --query '机柜样本42'
python3 -m afr_agent models
```

搜索结果包含匹配段落、版本和 Obsidian 定位链接。把 `$demo/vault` 在 Obsidian 中打开即可查看收录成果。完整依赖可通过 `pyproject.toml` 一键安装（`pip install -e ".[all]"`），自动安装 `PyMuPDF`、`python-docx`、`pydantic`、`python-pptx` 并注册 `afr-agent` 与 `afr-mcp` 命令。

### 2. 开启「放文件即自动跑」后台并行监听（macOS）

复制 [model-config-hydrogen-fast.example.json](docs/examples/model-config-hydrogen-fast.example.json) 与 [approvals-antigravity.example.json](docs/examples/approvals-antigravity.example.json) 到库外目录并设 `chmod 600`，先 `--plan` 预检再 `--apply` 启动后台 LaunchAgent（支持 6 路文章并发 + 3 路知识策展并行）：

```sh
python3 scripts/install_afr_watch.py --apply \
  --python /path/to/afr/.venv/bin/python \
  --inbox "/path/to/inbox" \
  --vault "/path/to/obsidian-vault" \
  --approvals "/path/to/approvals-antigravity.json" \
  --model-config "/path/to/model-config-hydrogen-fast.json" \
  --knowledge-mode curator --workers 6 --knowledge-workers 3 \
  --new-articles --rename-generic
```

### 3. 读五栏、追踪分歧与查原文

下面的命令用虚构机柜试验建立临时库。进入阅读台后，选择第一栏，展开段下纵深，再点证据查看固定原文。整个示例不调用真实模型。

```sh
sample=$(mktemp -d)
python3.11 -B scripts/make_synthetic_vault.py --output "$sample/run"
export AFR_SHARED_TAXONOMY_PATH="$sample/run/synthetic-taxonomy.json"
python3.11 -m afr_agent columns-sync --vault "$sample/run/vault"
python3.11 -m afr_agent workbench --vault "$sample/run/vault" --port 18766
```

在本机打开 [阅读台](http://127.0.0.1:18766)，按 ⌘K 或 Ctrl+K 检索。用 Ctrl+C 退出。已有 v2 书稿时，在首次同步前先用 `columns-import`，详见[迁移、许可、性能与回退](docs/architecture/AFR-LIVING-COLUMNS.md)。

### 双端 MCP 即时检索

复制 [mcp-search-policy.example.json](docs/examples/mcp-search-policy.example.json) 到库外目录并设 `chmod 600`，即可让 **Antigravity** 与 **Codex** 自动检索全部已签发文章与知识主题（新签发文章秒级可见，未签发草稿严格隔离）：

<details>
<summary>展开查看 Antigravity（mcp_config.json）与 Codex（config.toml）配置片段</summary>

**Antigravity**（`~/.gemini/config/mcp_config.json`）：

```json
{
  "mcpServers": {
    "afr": {
      "command": "/path/to/afr/.venv/bin/python",
      "args": [
        "-B", "-m", "afr_agent.mcp",
        "--vault", "/path/to/obsidian-vault",
        "--approvals", "/path/to/mcp-search-policy.json",
        "--runtime", "antigravity",
        "--allow-signed"
      ],
      "env": { "PYTHONPATH": "/path/to/afr", "PYTHONUTF8": "1" }
    }
  }
}
```

**Codex**（`~/.codex/config.toml`）：

```toml
[mcp_servers.afr]
command = "/path/to/afr/.venv/bin/python"
args = [
  "-B", "-m", "afr_agent.mcp",
  "--vault", "/path/to/obsidian-vault",
  "--approvals", "/path/to/mcp-search-policy.json",
  "--runtime", "codex",
  "--allow-signed"
]
startup_timeout_sec = 20
tool_timeout_sec = 60

[mcp_servers.afr.env]
PYTHONPATH = "/path/to/afr"
PYTHONUTF8 = "1"
```

可用只读 MCP 工具（共 16 项）包括：
- **核心检索与复合包**：`build_research_pack`、`search_knowledge`、`search_articles`、`list_knowledge_topics`、`read_knowledge_topic`、`list_articles`、`read_topic`、`read_article`、`search_questions`、`read_question`、`get_workflow_status`
- **AFR 5.0 脱敏结构化信号与人工复核**：`list_logic_signals`、`list_rotation_signals`、`list_verifiable_claims`、`list_tech_insights`、`list_human_reviews`

详细参数见 [afr_agent/README.md](afr_agent/README.md)。

</details>

---

## 文档

- [安装、并行监听、多模型路由与 MCP 手册](afr_agent/README.md) · [本机架构与源码索引](docs/architecture/AFR-LOCAL-AGENT.md)
- [知识总结设计](docs/research/AFR-KNOWLEDGE-SUMMARY-DESIGN.md) · [配置模板目录](docs/examples/)
- [文章白板标准](afr_agent/ARTICLE-BOARD-STANDARD.md) · [知识总结标准](afr_agent/KNOWLEDGE-SUMMARY-STANDARD.md) · [Obsidian 白板与引用验收](scripts/check_vault_release.md)

### 安装包回归验证

发布前从仓库根目录运行 `python -m unittest discover -s afr_agent/tests`。将新构建的 wheel 安装到单独的 Python 3.11+ 虚拟环境后，使用该环境的解释器执行 `python -I scripts/check_installed.py`。此检查从安装包读取规范和样式，生成一份含段落与表格的 Word 样例并核对提取结果。无需真实研报、账号或模型。
