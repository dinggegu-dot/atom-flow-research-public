# AFR (Atom Flow Research) · AI 执行前必读规定

> 本文件是 AFR 仓库的**最高优先级协作入口**。任何 AI（主 Agent 或子 Agent）在规划、修改、重构或验收 AFR 之前，必须先读完本文件与 [docs/DESIGN-INVARIANTS.md](docs/DESIGN-INVARIANTS.md)。

## 架构定位

AFR 是本地优先的研报收录、结构化研读与 Obsidian 长期知识积累系统，采用双 Agent + 多运行时架构（`afr_agent/`）。**历史网页版（Web AFR / Module 1、4、7）已终止开发**，仅保留必要的解析与证据契约复用。

## 开工前必查（按改动范围阅读）

- **全局硬约束与白板规格**：[docs/DESIGN-INVARIANTS.md](docs/DESIGN-INVARIANTS.md)（十大不可违背铁律 + 白板四段式卡片标准）
- **单篇文章白板标准**：[afr_agent/ARTICLE-BOARD-STANDARD.md](afr_agent/ARTICLE-BOARD-STANDARD.md)
- **知识总结运行标准**：[afr_agent/KNOWLEDGE-SUMMARY-STANDARD.md](afr_agent/KNOWLEDGE-SUMMARY-STANDARD.md)
- **市场与板块轮动体裁标准**：[afr_agent/MARKET-ROTATION-STANDARD.md](afr_agent/MARKET-ROTATION-STANDARD.md)
- **知识总结设计**：[docs/research/AFR-KNOWLEDGE-SUMMARY-DESIGN.md](docs/research/AFR-KNOWLEDGE-SUMMARY-DESIGN.md)
- **本机 Agent 架构与接口**：[docs/architecture/AFR-LOCAL-AGENT.md](docs/architecture/AFR-LOCAL-AGENT.md) · [afr_agent/README.md](afr_agent/README.md)

## 执行前五条底线速查

1. **禁止破坏白板四段式与双向直连**：知识白板事件卡必须包含「去报道腔 H2 主张 + 凭据/测算口径正文 + 边界与待核（有则展示）+ 归属与直连底栏（直链原文章 `篇内论述/*.canvas` 或 `完整阅读.md#^topic-N`、`文章白板.canvas`、`固定原文.md#^eN`、`母题笔记#^e-...`）」，最新月份置顶；已关联 `文章白板.canvas` 顶部维护受手改保护的 `afr-knowledge-links` 反向母题卡。严禁重生成千级碎 `论述/*.canvas`。
2. **禁止重跑模型来改展示**：只调整排版、文案表达、导航或 CSS 时，必须复用本机账本运行 `refresh-views` 与 `dashboard`，零模型调用，严禁改动 `k-...`、`e-...`、`v-...`、`^eN`、`^topic-N` 与 `merged_into`。
3. **保护手写区、右厅禁区与库外备份**：严格保留 `## 自由笔记`、`<!-- MANUAL_NOTES_START/END -->`、手改白板投影，以及同库内非 AFR 管辖的手写宪章目录（如交易宪章）。**所有备份和恢复点必须放在 Obsidian Vault 目录之外**。
4. **双运行时与公开仓隐私红线**：研报默认 `local_only`；模型调用与 MCP 严格校验 `0600` 许可文件目的地（OpenAI Codex / Google Antigravity）与双重门锁；Antigravity CLI 必须在临时 HOME + 沙箱 + 禁工具模式下运行。**本仓库严禁提交任何真实研报标题/正文、宿主机绝对路径或凭据**。
5. **验收双门禁**：
   - 单元测试（Python 3.11+，含 `python-docx` / `PyMuPDF` / `pydantic`）：`python -m unittest discover -s afr_agent/tests -p 'test_*.py'`
   - 知识库发布门禁（影响 Obsidian 产物时必跑，退出码须为 `0`）：`python3.11 -B scripts/check_vault_release.py --vault <vault>`（见 [scripts/check_vault_release.md](scripts/check_vault_release.md)）
