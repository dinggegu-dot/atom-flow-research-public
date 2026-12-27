# AFR 五大活书专栏与本机阅读台

研究员读过一批材料后，希望下次打开时直接看到哪些前提有变，随时能回到原文。新稿出现时，系统把同向材料收在段下，把阶段推进、异议和更正放到台前。五栏和个人阅读进度留在本机。

## 验收路径

以虚构的机柜验收为例。标记本栏已读，记录正在跟踪的「连续负载验收」。第二篇材料重复第一篇的 18 台判断，证据数增加，读后变化仍为零。第三篇将同口径数字下修到 12 台，读后变化增加一条，总编刊置顶悬念命中。点开段下纵深，对照两条证据，再点原文角标查看目标段及前后各两段。回到正文时保持原来的阅读位置。

## 范围与取舍

- 已审知识账本决定母题与事件归属，签发索引提供观点、公司和原文。五个领域各四章，稀疏章节等待真实材料。每个事件只有一个主归属，其他段落仍可引用。一个事件附带的多份佐证单独计数。
- 本机确定性流程默认不开模型。证据推进时，保留原段并给出增量条。用户显式开启局部修订、逐次通过供应商及全部来源检查，并且新文通过文风门禁后，才替换正文。正文没变时直接展示新增依据，避免伪造增删。
- 导入保留既有正文与表格。包里只有部分原子记录时，分开报告在包数量、声明总量和本地账本覆盖。未取得的部分无法重建。支持无写入预演，禁止覆盖已有书稿。
- 本机资料和外发分开。阅读台只监听 IPv4 环回地址，默认可阅读本机资料，禁止外发。启用受许可会话后逐次复核目的地与范围。批注、阅读进度和快照独立存储，不改文章、手写区或下游账本。
- 冷启动只传目录与本期摘要。正文、段下台账、原文窗口和检索结果按需读取。总编刊与主干有长度上限，底账保留全部归属，检索可分批翻完。

详见[设计不变量](../DESIGN-INVARIANTS.md)与[原生流程验收](../WORKFLOW-ACCEPTANCE.md)。

## 从一套已有书稿开始

在源码根目录执行。使用 Python 3.11 及以上、SQLite FTS5 和项目现有依赖。把 `VAULT` 指向目标库，`BUNDLE` 指向保存在本机的 v2 JSON。先在隔离副本核对段落和引用。资料包、导出文件、许可和备份都应在公开仓以外。

```sh
python3.11 -m afr_agent columns-import --vault "$VAULT" --bundle "$BUNDLE" --dry-run
python3.11 -m afr_agent columns-import --vault "$VAULT" --bundle "$BUNDLE"
python3.11 -m afr_agent workbench --vault "$VAULT" --port 18766
```

成功后打开 [本机阅读台](http://127.0.0.1:18766)。默认端口 18765。如果已占用，改用空闲端口或传 `--port 0`，以命令行打印的 URL 为准。Ctrl+C 正常退出。服务只从本机加载 HTML、CSS 和 JavaScript。首次打开未编排的库时显示空书架，不自行导入或生成书稿。

- **已有 v2**　先导入。该操作保留书名、脉络、编号、正文、要点、三线表、原母题归属和总编刊。相同包可重复执行，不同包不能覆盖已建立的专栏。预演仅在内存建表。
- **没有 v2**　对已审账本直接运行 `columns-sync`。只有确实存在的材料才生成段落。手动 `curate` 后再同步。已初始化的专栏在 `watch` 的签发或知识变更后自动本机同步，失败单独重试。
- **验收回执**　`topics` 是已映射母题数。`events = L1 + L2` 按唯一事件计数。`sources` 加上附属佐证。原生账本可能晚于 v2 包。导入保留主干，新母题可以增入既有段的纵深。`bundle_events`、`declared_events`、`unavailable` 分别为包内条数、声明总量和仍缺的数量。覆盖数量不能证明所有历史来源仍在当前库中。
- **首版来源**　导入回执中的 `baseline_sources_complete` 表示账本已对齐，能核实的首版版本数也达到包内声明数量。它不授予任何外发权限。首版来源单独保存，不能用后来新增的无关稿件补足。若来源清单缺失或不全，可在本机阅读，相关正文和特刊不向模型发送。
- **离线导出**　指定库外空目录。输出五栏和总编刊共六份 UTF-8 Markdown，文件名与原始材料无关。批注、许可和明细数据库都留在原库。

```sh
python3.11 -m afr_agent columns-sync --vault "$VAULT" --dry-run
python3.11 -m afr_agent columns-sync --vault "$VAULT"
python3.11 -m afr_agent columns-export --vault "$VAULT" --out "$EXPORT_DIR"
python3.11 -m afr_agent reality-import --vault "$VAULT" --json "$SNAPSHOT"
```

快照可以是单个对象、对象数组或带 `metrics` 数组的对象。日期采用 ISO 格式，同一指标不让旧值覆盖较新的快照。以下为虚构样例。

```json
{"metric_key":"cabinet_accepted","label":"累计验收","latest_value":12,"unit":"台","asof_date":"2026-11-30","source":"合成验收单"}
```

## 从判断回到证据

选择一栏，用「上次读后变化」筛选新段。点「对照旧版」就地看旧数字删除线和新数字下划线。标记已读只确认当前屏幕加载的版本。两个标签页乱序返回时，旧标签页不能把水位倒退。

段下「展开本段纵深」按材料日期排列细项。公司表只对产业类材料整理证据层级与兑现阶段。轮动稿使用观察期和失效条件。点原文进入右侧抽屉，能核对目标段及前后各两段。受管固定原文确实存在、版本目录匹配时才提供 Obsidian 深链。Esc 逐层返回。跨栏链接优先保留已有传导说明，自动生成的关联只指出共享环节或公司，因果方向仍需核实。回程提示保留十秒，返回时恢复筛选、对照、展开页和滚动位置。

原典和轮动稿保留原话与段号，检索与研究包均不推断产业订单阶段。PDF 采用解析时记录的实际页码。旧索引缺少页码时仍可按段阅读，下一次索引升级时从原始回执补齐。历史迁移稿仅在阅读台本机模式下从现有索引检索。命中后复核迁移清单、固定原文字节和段号。旧事件标识与新索引不一致时，还需匹配唯一归档路径及题名。按段定位只说明可打开那一段，读者仍应对照原文核验摘引。

⌘K 或 Ctrl+K 检索正文和底账。记录悬念时可另填简短的公司名和关键词。在悬念本点「翻遍全库答这一题」，先看分歧和待核，再逐页看原子事件、观点和原文。FTS5 与同义词提供候选，连续词核验排除散落的字词。摘要取有限个高相关结果，明细分页保存全部匹配的稳定引用。来源移除后标出缺口，避免 SQLite 行号复用导致串稿。新签发观点即使还没进入知识母题，也参与悬念命中。总编刊优先列出分歧和更正。

「待兑现」按月列出主张、指标、信源和轮动观察期。正文提醒优先显示证伪、逾期及 30 天内到期项。按版本和证据段双重匹配。信源优先用下游核验统计，样本不足三项时提示样本量。快照只供核对，服务和守护进程不会主动请求行情。

## 何时允许模型参与

默认 `local_only` 可在本机阅读和写入自己的进度与批注。命令行显式选择 `--revise` 并提供目的地许可，才尝试修订。先由 watch 归档、后来获准的段落也可通过同一命令续办。查看 `pending_clauses` 确认剩余数量。

```sh
python3.11 -m afr_agent columns-sync --vault "$VAULT" --revise --approvals "$APPROVALS"
python3.11 -m afr_agent workbench --vault "$VAULT" --approvals "$APPROVALS" --port 18766
```

- 许可文件须由当前用户持有，权限为 `0600`。参考[许可示例](../examples/approvals-multi-provider.example.json)。通过 `--runtime` 或 `--model-config` 选择运行时。复用 MCP 的供应商与版本许可，`--allow-signed`、`--new-articles` 还分别要求文件明确放行。新稿许可要有对应的入库基线。
- 受限会话每次请求复核范围。混合来源未全部获准时隐藏相关专栏，历史基线缺来源时不外发。受限会话不附加金融反馈。悬念本需要完整范围。只有在界面明确勾选合成时才发送悬念标题及最多八条获准证据摘要。笔记正文和快照留在本机。
- 段落补丁每次最多处理三段。先在内存预演，重读目的地和来源许可，在写事务外等待模型。通过结构和《拾象》文风检查后，按输入指纹校验并提交。文风不合格只重试一次。无许可、证据范围不全或返工失败时保留原文。模型输出仍需读者对照证据核实。

## 本机数据与接口

| 位置 | 内容及边界 |
| --- | --- |
| `.afr/columns.sqlite` | 五栏、章节、稳定段号、母题映射、事件归属、修订历史、待读修订、阅读水位和总编刊 |
| `.afr/workbench-notes.sqlite` | 个人批注、悬念和分页特刊。独立于 Markdown 手写区 |
| `.afr/reality-cache.sqlite` | 仅 `reality-import` 写入的最新快照 |
| 知识账本与 `search-index.sqlite` | 读取已审事件、签发观点与固定原文窗口。沿用原生索引，不因阅读权限缩窄而改写 |
| `claims-outbox.sqlite`、`rotation-signals.sqlite`、`finance-feedback.sqlite` | 阅读台只读。上游仍由原有发布器和下游系统维护 |

同一 `e-…` 事件只在 `clause_event_links` 有一个 L1 或 L2 主归属。跨母题出现时保留 `event_contexts`，同号异文或同一母题内重复则整体回滚。另存附属佐证和段落的历史来源集合。每次导入在提交前核对母题、事件 ID 集合、外键及输入签名，防止并发换稿。首次导入版本为 1。同向佐证不推进读后变化。明显的阶段、口径、分歧和撤回均留下依据。

同一份佐证可以挂到多个判断。`proof_contexts` 保留各自关系和父事件，原文身份只存一次。完整账本撤回一项时清理相应角标和倒排记录，保留段落曾经使用的来源约束。阅读台遇到空 WAL 会避免生成旁文件。非空 WAL 缺少共享索引时返回 `incomplete_wal_snapshot`，请等待原写入程序完成或使用包含完整事务的一致副本。切勿手动删除数据库旁文件。

| 本机接口 | 用法 |
| --- | --- |
| `GET /api/bootstrap`、`GET /api/daily` | 首屏限量目录和总编刊。超长总编刊按需加载 |
| `GET /api/columns/{id}`、`GET /api/columns/{id}/topics` | 一栏正文及其母题 |
| `GET /api/clauses/{id}/depth` | 分页细项及公司表，默认每页 30 条 |
| `GET /api/evidence?ids=…` 或 `?clause=…` | 底账、同篇佐证、原文窗口与信源记分卡 |
| `GET /api/search?q=…`、`GET /api/calendar` | 全库检索与兑现日历。支持 `offset`、`limit` |
| `GET/POST /api/watermarks`、`GET/POST /api/notes` | 读取或记录水位和个人笔记 |
| `POST /api/suspense/{id}/deep-dive` | 本机生成特刊。只有显式 `synthesize=true` 才请求受许可的合成 |
| `GET /api/suspense/{id}/deep-dive` | 按 30 的倍数传入 `offset`，读取保存的特刊 |

服务固定绑定 `127.0.0.1`。GET 按当前权限生成 ETag，接受匹配的 `If-None-Match` 返回 304。POST 只收 JSON，要求本机地址和端口完全一致的 Host 与 Origin 以及 `X-AFR-Local: 1`。只开放固定资源，拒绝路径穿越和不安全的文件链接。浏览器跨站保护不能替代主机账户隔离。请勿将端口映射到外网。

## 验收与回退

```sh
python3.11 -m unittest discover -s afr_agent/tests -p 'test_*.py'
python3.11 -B scripts/check_repository.py
python3.11 -B scripts/check_repository.py --history origin/main..HEAD
python3.11 -B scripts/check_vault_release.py --vault "$SYNTHETIC_VAULT"
python3.11 -B scripts/benchmark_lowload.py --articles 500 --rounds 20 --probe-rounds 3 --check
python3.11 -B scripts/benchmark_workbench.py --articles 500 --rounds 30
python3.11 -B scripts/check_workbench_ui.py
```

使用[合成验收库生成器](../../scripts/make_synthetic_vault.py)指定一个尚不存在的库外目录，`--stage baseline`、`support`、`full` 分别对应初版、佐证和分歧。最后一项浏览器测试复用已有 Node、Playwright 和正式 Google Chrome。每次创建临时配置和合成数据，完成后关闭本次进程。万篇检查使用数据库投影，分别记录 JS 堆、嵌入堆、DOM 节点数和各渲染进程的常驻内存。进程常驻内存包含 Chrome 自身开销，先看空白页基线。此测试没有执行万份原件的完整签发。

公开仓检查可另设 `AFR_PRIVACY_BUNDLE`、`AFR_PRIVACY_LEDGER`、`AFR_PRIVACY_TERMS`，分别指向库外 v2 包、知识账本和补充特征词表。实际资料只在本机内存比对。未提供这些输入时仍检查个人路径、凭据、许可、文件类型、数据包结构和 Python 语法。特征比对无法识别所有改写，推送前还应检查新增文件和提交差异。

性能对照可为同一脚本提供 `--source-root` 和改前源码快照，旧版对比省略 `--check`。计时与 I/O 探针分开运行。记录 Python 层文件调用、SQLite 事务和落盘页的前后字节变化。预热后每轮检查投放目录、控制队列、待稳定文件、任务状态及重试期限。保留原件时每轮另查最多 64 份文件的元数据，原地覆写可能需要多轮发现。第 501 篇的增量口径以同进程签发回执为准。进程重启、缺回执、换库、重建及词表变化时会重新核验。存量 JSON 读取随变动量增长，版本集合和数据库查询仍受库规模影响。

回退代码用 `git revert <提交号>`，每步单独回归。先从新到旧撤回涉及目标模块的后续修复，再撤对应工作包。撤底层引擎前先撤依赖它的阅读台，撤存储优化前先撤依赖它的引擎。保留隐私门禁和原有工作流说明。代码回退不会移除本机批注和专栏。涉及运行数据时，先正常停止写入进程，在库外建立一致恢复点并用隔离副本验证。
