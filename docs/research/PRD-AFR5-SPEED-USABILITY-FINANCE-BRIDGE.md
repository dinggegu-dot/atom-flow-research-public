# PRD：AFR 5.0 极速化、易用化与金融研究中枢双向飞轮升级

## 一、背景与用户可见结果

**谁遇到了什么困难：**
个人研究与金融投研用户每天向 AFR 投放研报、策略纪要、直播文字稿与图解 PPTX 时，虽然 4.5 已解决隔离稳定性与五路出箱连通，但仍存在三类影响日常体验的瓶颈：
1. **吞吐慢且额度消耗偏高**：4 个角色统一绑定高思考强度（`high`），独立校读与二次复核 98%–99% 的输出消耗在隐式思考 token 上；策展每批仅预装 3 个既有主题，100% 跑满 4 轮且几乎零 KV Cache 命中；文章一旦出现局部措辞问题容易触发整段重复返工；`.pptx` 文件直接被拒收。
2. **等待黑盒与人工复核断点**：投放新研报后需等全流程校读完成才能在 Obsidian 看到任何结构化内容；遇到 `review_requires_human` 时只能手动翻 `.afr/analysis/` 原始 JSON，缺少一键定位与定向修复入口。
3. **金融出箱噪声与单向弱连接**：`tech-insights` 误把产业“产能放量”当成股票“量价放量”；`claims-outbox` 把到期路标日误填为发布日并顺延 +90 天；`signals-outbox` 状态泛化为 `logic_update` 且日期常显示“原件修改时间待核”；`rotation-signals` 容易抓入口语碎片；AFR 与 61580 金融研究中枢各自维护硬编码词表，且 61580 验证后的 TOPS 胜率与「★ 我的研判」尚未反哺 AFR 检索排序。

**改完后怎么用（核心验收场景）：**
1. 向收件目录投递一份 `.pptx` 或常规研报后，**15 秒内**可在 Obsidian 看到带「快速预览（待校读签发）」标记的速览白板；后台采用异构思考强度、确定性预检、局部手术修复与多轮暖会话缓存完成签发，并自动原子升级为正式白板，单篇耗时与额度消耗大幅下降，全局 `agy` 会话目录继续保持零写入。
2. 打开 `AFR 阅读首页` 或 61580 看板：五路出箱数据干净准确（零产业“放量”误报、`claims` 发布日与到期日准确、`signals` 具备精确状态机标签与真实日期、`rotation` 过滤口语噪声）；`review_requires_human` 条目可直接查看逐条校读问题并触发定向修复或经确认签发。
3. 在 61580 看板完成 TOPS 路标打分（`claim-score`）或共创定稿（`cocreate-settle`）后，脱敏回执写入只读反馈库；下一次调用 AFR `build_research_pack`（或跨系统研究包）时，自动融合「外部研报证据 + 历史来源命中率徽章 + ★ 我的已核验研判 + 61580 行业行情快照」，形成双向认知飞轮。

---

## 二、本次范围与分阶段设计

### Phase 1：5x–10x 提速、降额与五路出箱精准治理
1. **五路出箱数据质量彻底修复（`fast_index.py` / `rotation_genre.py`）**：
   - `tech_insights`：区分产业“产能/出货/商业化放量”与二级市场“股票量价放量”，要求明确盘面/技术指标上下文，排除纯基本面产业放量误报。
   - `claims-outbox`：将文章发布日（优先标题日期/入库日）与观点验证到期日解耦，绝不把原文中的未来路标日期（如 `event_date` 落在未来）误当作 `published_date` 再加 90 天；优先解析精确 YYYY-MM-DD / 季度 / 半年 / 相对期限。
   - `signals-outbox`：输出精确生命周期事件类型（`proposed` / `strengthened` / `revised` / `contested` / `invalidated`），填充真实事件/发布日期（杜绝可追溯日期却显示“原件修改时间待核”），并按 `(topic_id, event_signature)` 去重。
   - `rotation-signals`：过滤口语碎片与否定式反问（如“没有风险知道吗”），避免历史轶事误标为当前主升板块，并覆盖策略周报与市场节奏纪要。
2. **AFR ↔ 61580 共享动态词表（`shared-taxonomy.json`）**：
   - 由 61580 导出只读脱敏 `shared-taxonomy.json`（覆盖六大行业原型、全部动态板块关键词、申万二级行业名及 A 股简称 → `ts_code` 映射），存放于 Vault 之外的本机共享目录。
   - AFR `entities.py` 与 `fast_index.py`、61580 `afr_fast_bridge.py` 统一热加载该词表（缺失时安全回退内置词表，兼容 Python 3.9 纯标准库）。
3. **研读/校读/策展极速引擎（`semantic.py` / `curator.py` / `runtime.py`）**：
   - **体裁感知（Genre-aware）**：自动识别研报 / 直播口语纪要 / 市场轮动策略 / 公告，对口语纪要放宽非实质口语修辞，杜绝 6 轮无意义返工。
   - **确定性前置预检**：调用校读模型前先由 Python 毫秒级自动修复/拦截引文标点微差、空摘要、日期格式、覆盖缺口，提前拦截非实质性问题。
   - **卡片级手术修复（Card-level Surgical Repair）**：返工仅重修与复核被标出问题的单张/少数卡片并锁定已通过卡片，支持把历史人工复核提示定向注入修复。
   - **策展 1 轮直交（4 轮 → 1 轮）**：借力 FTS5 + 共享实体别名在 Python 侧预装 Top-12~15 精简老主题（控制在 ~18KB 预算内），绝大多数批次在第 1 轮直接 `commit`；保持独立差量校读不变，但通过异构思考强度与精简上下文大幅压低耗时与 thinking token 浪费。
   - **异构模型与思考强度路由**：`article_reader` / `knowledge_propose` 默认 `medium`，`article_reviewer` / `knowledge_review` 默认低思考强度轻量复核或跨池路由。
4. **原生 `.pptx` 收录支持（`intake.py` + `afr_fast_bridge.py`）**：
   - 纯标准库 `zipfile` + `xml.etree.ElementTree` 提取每页幻灯片标题、正文段落、表格（Markdown）与演讲者备注，零新增第三方依赖，自动纳入收件监听。

### Phase 2：15 秒体感提速、暖会话缓存、额度自愈与人工复核闭环
1. **两阶段渐进式发布（快读预览 → 后台正式签发）**：
   - 证据冻结完成、尚未签发前，立即生成带显著「快速预览（未校读，不入知识账本）」徽章的 `快速预览.md` 并在首页提供秒级入口；正式签发后原子替换并清理预览草稿。未校读内容严禁进入知识总结账本与正式出箱。
2. **单隔离进程多轮暖会话复用（`AntigravitySession`）**：
   - 基于真机验证的 `agy --print= --input-format stream-json --output-format stream-json --json-schema` 多轮能力，在同一隔离临时 HOME 与 Seatbelt 沙箱内支持多轮对话复用（实测第二轮 `cache_read_tokens` 翻倍、完整保持结构化 JSON Schema 约束），用于策展多轮工具查询，消除冷启动并显著提升 KV Cache 命中率。
3. **额度感知调度与跨池自动容灾（`antigravity.py` / `runtime.py` / `workflow.py`）**：
   - 缓存解析 `agy usage`（Gemini 5h/周余量 vs Claude/GPT 5h/周余量）；路由配置支持可选 `fallback`（例如 Gemini 5h 余量低于阈值或连续限流时，高优角色平滑切换至已授权的备用模型池如 `claude-sonnet-5-5`），并限制低优回填并发。
4. **`review_requires_human` 闭环体验（`workflow.py` / `mcp.py` / `__main__.py` / 61580）**：
   - 提供只读检查接口 `list_human_reviews`（CLI / MCP / 61580 桥接），直接列出待人工判断文章及其具体校读 issues；提供定向带提示修复（`retry --sha256 ... --targeted-repair`）与显式用户确认带风险徽章签发（`approve-human --sha256 ... --confirm`）。

### Phase 3：原生金融语义总线与 AFR ↔ 61580 双向认知飞轮
1. **萃取期原生金融语义增强（`semantic.py` -> `fast_index.py`）**：
   - 利用 `shared-taxonomy.json` 在入库与出箱阶段自动补齐 `chain_node`、A 股 `company_claims`（含精确 `ts_code` 映射）、`pfboec_stage`（P/F/B/O/E/C 兑现阶段）及结构化 `due_date`，同时严格向后兼容既有签发计划 Schema。
2. **事件驱动 `AFR -> 61580` 增量推送总线（严格守住只读红线）**：
   - AFR 刷新五路出箱时同步写入 `.afr/events-outbox.sqlite`（含增量信号、预览卡片载荷、精确到期路标与实验室 1-click dry-run 预设）。
   - 61580 通过新接口消费该事件队列：在 `?view=chains` 显示板块新证据角标与 5D/20D 预期差，在 `?view=rotation` 提供只读预览卡，在 `?view=lab` 提供 1-click 干跑卡。**绝不自动改写 A 轨核心股池、实盘账本或未确认观点**。
3. **逆向认知反哺（`61580 -> AFR`）**：
   - 61580 执行 `claim-score`（TOPS 复核）或 `cocreate-settle`（`★ 我的研判` 定稿）时，自动把脱敏验证回执同步到只读反馈库（`.afr/finance-feedback.sqlite`）。
   - AFR `build_research_pack` 自动读取反馈库：为来源附带历史命中率/证伪提示徽章，优先排序高准确度来源，并将「外部研报证据」与「★ 我的已核验研判」分区返回。
4. **跨系统统一研究包入口**：
   - 增强 `build_research_pack`（支持可选 `include_finance_context`），单次调用合并 AFR 知识时间线/原文锚点 + 来源历史胜率 + ★ 我的研判 + 61580 本地行情/板块象限只读快照（未挂载 61580 时优雅降级）。

---

## 三、关键取舍与红线约束

1. **质量底线不可妥协**：独立校读与差量校读保留在正式签发路径上；快速预览明确标注未校读且永不入知识账本；`approve-human` 必须由用户显式确认且永久携带风险徽章。
2. **三端归位与数据安全**：61580 仍坚守「讨论期纯只读（0 写入）、定稿期用户确认分账、A 轨/实盘严禁自动修改」；公开仓库严禁包含真实研报正文、宿主机绝对路径与凭据。
3. **兼容性与可回退**：保持 AFR 既有 229 条单测与 61580 既有 101 条单测 100% 通过（含 61580 Python 3.9 纯标准库回退）；保留旧 Release 与本机回滚快照。
