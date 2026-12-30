# AFR 核心设计不变量（DESIGN-INVARIANTS）

> 本文固化 AFR 不可违背的 **10 条产品与工程铁律**。任何需求规划、重构、UI/白板调整或 AI 自动化改动，除非经用户显式批准修订本文，否则不得突破以下任何一条。

---

## 一、白板五级架构与四段式卡片固定标准

1. **五级白板拓扑**（`anchor-tree-v1` 模式）：
   - `AFR 阅读首页.canvas` → `资料档案/资料档案.canvas`（按领域）或 `知识总结/知识总结总白板.canvas`
   - `知识总结/<分类>/_白板/<分类>总览.canvas`（两列等高，按最新更新倒序）
   - `知识总结/<分类>/_白板/<短母题>.canvas`（**最新月份置顶**，`材料时间待核` 固定置底；每行最多两张，同行对齐）
   - `资料档案/<领域>/<文章>/文章白板.canvas`（顶部挂 `afr-knowledge-links` 反向母题卡）
   - `资料档案/<领域>/<文章>/篇内论述/*.canvas` → `固定原文.md#^eN`
2. **母题白板事件卡四段式文法（严禁简化或复读）**：
   - **第一层 · 大标题（`##` 23px）**：去报道腔的纯粹主张句（≤50 字，剥离「作者认为 / 发言者称 / 《xxx》讲述者称」等句首套话；状态前缀：`🌱` 延伸 / `⚡ 分歧：` / `🔄 更正：` / `🔄 撤回：`）。点标题直接打开原文章对应的 `篇内论述/*.canvas`（无独立篇内论述时回退 `完整阅读.md#^topic-N`）。
   - **第二层 · 核心凭据与测算（17px）**：回答「凭什么成立」（优先 `reading_reason.steps`，其次 `context` + 非重复 `claim`，历史缺省从固定原文提取含因果词解释句）。有 `estimate` 时单列 `📊 **测算口径**：...`。**严禁正文与标题同句复读，严禁半句话生硬截断**（须对齐句号边界）。
   - **第三层 · 成立边界与待核（17px）**：有实质内容时单列 `⚠️ **边界与待核**：...`，自动过滤空泛「待观察后续发展」。
   - **第四层 · 归属元数据与四向直连底栏**：斜体归属行（`*材料日期 · 来源（《文章短题名》） · 阶段·性质 [· 关系] [· 🌱 延伸分支]*`）+ 一行直连按钮：`🎯 篇内论述 · 🗺️ 文章白板 · 📄 原文第 N 段 · 📝 母题笔记`（有分歧/进展/更正时附 `⚡ 对照另一判断` / `⏮ 此前记录` / `🔄 被修订记录`；有 `evidence_links` 时附 `+N 份佐证`）。
3. **分类总览白板卡片**：保留 `category_card`（`title`、`scope`、`picks`）并融合最新事件；标题链接母题脉络白板，代表记录直链 `篇内论述/*.canvas`（或 `完整阅读.md#^topic-N`），底栏同时给 `脉络白板` 与 `图文结论页`。

## 二、知识 ⇄ 文章双向联动铁律

- 每条知识事件必须保留并可经 `afr_agent/locations.py` 解析 `card_path` 与 `source_path`。
- **正向**：知识侧卡片必须直链对应文章的 `篇内论述/*.canvas`（多段锚点 `-pNNN` 允许回退同组 `-p001.canvas`，无篇内论述时回退 `完整阅读.md#^topic-N`）、`文章白板.canvas` 与 `固定原文.md#^eN`。严禁删改已签发的 `篇内论述/*.canvas`。
- **反向**：由 `anchor_views.sync_article_backlinks` 在已关联 `文章白板.canvas` 顶部（`min_y` 之上，绝不移动现有论点卡）无侵入维护 `id="afr-knowledge-links"` 节点，经 `.afr/article-backlinks.json` 校验节点哈希以保护手工编辑。
- **零死链底线**：全库 `.md` / `.canvas` / `.base` 内部链接与块锚点经 `scripts/check_vault_release.py` 校验必须 **0 新增死链、0 断锚**。

## 三、母题底座与延伸演进（`anchor-tree-v1`）

- 活跃分类主目录只维持收敛后的核心母题底座（10–18 字短名，置于 `知识总结/<分类>/<短名>.md`，主白板收于 `_白板/`）。
- 新材料优先挂入既有母题并以 `extension_label` 标为 `🌱 产业链延伸分支`；仅当子方向沉淀 ≥5 条且跨 ≥3 篇独立来源时才派生 `tier="spinoff"` 并填写 `parent_topic_id`；完全跨界孤证进入 `知识总结/_新兴观察与个案池/新兴观察与个案池.md`（`tier="observation"`）。
- **严禁重新退回每篇新建平铺长句文件夹或生成千级 `论述/*.canvas` 碎白板**。

## 四、展示重绘零模型与稳定 ID

- 仅修改排版、样式、链接呈现或白板布局时，**严禁重跑模型、重新分类或重签历史文章**；一律通过本机 `python -m afr_agent refresh-views --vault <vault>` + `dashboard --vault <vault>` 执行。
- 永久保持 `k-...`（主题 ID）、`e-...`（事件 ID）、`v-...`（观点 ID）、`^eN`（固定原文段号）、`^topic-N`（篇内卡锚点）及 `merged_into` 旧 ID 兼容映射不变。

## 五、CSS 选择器与 Markdown 边界隐式耦合

- 正式库依赖 `afr_agent/reading_style.css`（Obsidian snippet）与 `afr-directory-pilot.css`；修改 Canvas 节点链接形式时，必须确保 `reading_style.css` 的 `.canvas-node:has(a.internal-link:...)` 选择器仍命中所有 AFR 知识/文章卡片，避免字号回退导致裁字。
- 带 YAML Frontmatter（首行 `---`）的派生笔记依赖 `knowledge._markdown_boundary` 使用前 3 行作为唯一 `opening` 锚定；修改 Frontmatter 头结构时不得破坏手写区校验（避免假 `user_edit_conflict`）。

## 六、手写区、隔离禁区与库外备份

- 永久保护 `## 自由笔记`、`<!-- MANUAL_NOTES_START -->`～`<!-- MANUAL_NOTES_END -->`、手改白板节点及同库内的非 AFR 管辖手写目录（如个人交易宪章目录）。
- 任何存量迁移、批量重绘或结构重构前，**必须在 Obsidian Vault 目录之外建立完整恢复点**，禁止在 Vault 内放置恢复点或 `.bak` 目录（会污染 Obsidian 搜索与双链图谱）。

## 七、三体裁分流（Genre Router）兼容

- 收录、提示词与出箱改动必须同时兼容 `industrial_report`（产业/公司深度研报）、`market_rotation`（大盘节奏与板块轮动，遵循 `MARKET-ROTATION-STANDARD.md`，禁止强套 `P-F-B-O-E-C` 产业订单链）与 `theory_canon`（交易方法论原典 FTS5 页码锚点）。

## 八、下游金融研究中枢只读出箱契约

- `.afr/` 下六路 SQLite（`signals-outbox`、`claims-outbox`、`tech-insights`、`rotation-signals`、`events-outbox`、`fast-index`）、共享动态词表 `shared-taxonomy.json` 与逆向反馈库 `finance-feedback.sqlite` 属于跨系统契约，Schema 变更须向后兼容（下游读取端须兼容 Python 3.9 纯标准库）。
- AFR 永远只读单向推送证据与路标，**严禁自动改写下游核心股池、实盘账本或用户定稿研判**。

## 九、双运行时隔离、许可门锁与公开仓隐私

- 未获授权的资料保持 `local_only`；每次真实模型调用与 MCP 查询必须重读 `0600` 许可文件，严格区分供应商目的地（`OpenAI Codex` / `Google Antigravity`）并支持 `--allow-signed` / `--new-articles` 双重门锁，混源主题未全量授权时自动脱敏（`partial_scope: true`）。
- Antigravity CLI 运行在隔离临时 HOME + macOS Seatbelt 沙箱 + 禁工具模式。
- 公开 Git 仓库严禁包含真实研报标题、正文、宿主机绝对路径或凭据。

## 十、发布与验收双门禁

- 变更后须在 Python 3.11+ 环境（含 `python-docx`、`PyMuPDF`、`pydantic`）跑通全量单元测试。
- 凡涉及 Obsidian 产物、白板、锚点或导航的变更，上线前须跑通 `scripts/check_vault_release.py`（退出码 `0`，`checks_failed == []`，`new_link_issues == []`）。
- 生产服务采用不可变 Release 目录 + `current` 软链原子切换，保留上一版 Release 支持快速回退。
