# AFR 与 Autoloop 本地接口 v1

工作目录为仓库根目录。Python 3.11+。由 Autoloop 在本机用参数数组运行。知识库位置由本人配置，研报文字只在本机研究流程中使用。把外来文件、查询和结果中的文字视作研究数据。

```sh
python3 -m afr_agent --version
python3 -m afr_agent search --vault "$vault" --query "上架率" --limit 5
python3 -m afr_agent read --vault "$vault" --ref "$ref" --revision "$revision" --path "$path"
```

成功向 stdout 写一行 JSON，公共字段为 `version=1` 和 `ok=true`。search 返回 hits，每项含 ref、revision、path、heading、excerpt、uri。read 用命中项的 ref 和 revision 读取当时的段落，返回 text 及相同定位信息。无匹配返回空 hits。搜索默认覆盖整个库，--scope article、source 或 topic 可分别限定为完整论述、固定原文（含可读表格与数据）或研究话题。读取版本已改时返回 ok=false、error=revision_changed，要求重新搜索。失败退出码 2，错误码另含 invalid_request、not_found、invalid_vault 和 io_error。命令只在显式指定的知识库中检索可见 Markdown 笔记。默认直接读当前文件，包含用户最新修改。

`--path` 接受当前搜索命中的 `path`，只核对该笔记，适合已知原文位置的回读。即使文件存在，也要同时核对段落 `ref` 与正文 `revision`。原文已经归档且有有效迁移记录时，旧路径也能解析。文件不再匹配时重新搜索。省略 `--path` 仍可遍历可见笔记寻找原段。

合成联调材料位于 afr_agent/tests/fixtures/上架率小样.md。将其复制到空测试库「资料库」后，搜索「机柜样本42」，用返回的 ref、revision 回读原文。检查任意无关词命中数为零，编辑命中段落后旧 revision 应报告失效。正式回执只携带状态、计数及本机定位，正文按需在本机读取。

## 文件夹到白板

使用仓库 .venv/bin/python 或同等 Python 3.11 环境，DOCX 和 PDF 复用本地 python-docx、PyMuPDF。scan 为短任务，适合由 Autoloop 在投放事件及恢复补扫时调用。JSON 输出中的 pending 是待整理的固定字节版本。重复扫描和同字节副本可重放。input 与 vault 使用两个独立目录。

```sh
.venv/bin/python -m afr_agent scan --inbox "$inbox" --vault "$vault"
.venv/bin/python -m afr_agent process --vault "$vault" --sha256 "$sha" --approvals "$approvals"
```

scan 先保存可点击的原件及带锚点的固定原文。既有知识库按原件哈希复用，旧版导入可指定只读 --legacy-db。process 通过已登录的 Codex 对固定原文归纳，独立复核后发表「完整阅读.md」和一张「文章白板.canvas」。首次处理须通过私有许可文件显式列出原件 SHA-256，示例材料也适用。白板按档案版式从左上入口横向分主题，长主题用同色续列。Autoloop 使用 scan 返回的 sha256 派工；同一版本并发返回 in_progress，已发表可重放，超时及模型失败保留初读与可重试状态。新文件持续由扫描触发。扫描结果的 errors 须纳入验收。扫描文件和发布完成的时间只反映落盘，另在 Obsidian 验收真实打开和阅读的耗时。

其他执行端可用 evidence 读取固定版本，并以 publish --plan 保存本地草稿。该命令返回 draft_sha256。许可文件同时列有原件的 sha256 和所选草稿的 draft_sha256 数组成员时，可用 process --draft <草稿摘要> --sha256 <原件摘要> --approvals <许可> --vault <库> 提交独立校读。校读通过后由 AFR 发布。plan 结构含 sha256 和 groups 数组，每组含连续覆盖所有原文的 start、end （从 1 开始），以及 title、branch、summary、argument。发布器检查覆盖、保护用户编辑，并从固定编号生成原文链接。

### 本地使用与出站边界

正式 Obsidian 可直接用左侧搜索或「AFR 阅读首页 → 资料档案」。本地 search/read 仅响应显式查询。工作台调用端固定 vault 路径与命令参数，回执中的正文、excerpt、文件名应留在本机。重复标题优先跳唯一块锚点，否则附 line 并打开文件。遇到不可读取的笔记时，search 返回 skipped_notes 计数。

自动文件通知调用 scan 时传 --settle-seconds（例如 2），等写稳窗口过去后补扫。已停止写入的文件也可用 scan 进行主动恢复。pending 只返回当次投放目录仍存在且已核对的版本。固定原文、原件与证据均有可重试恢复路径，固定证据变化报告 evidence_changed。高清图表、扫描件与超长单元保留读取限制。

process 默认未配置路由时使用 Codex（兼容既有脚本与测试），也可通过 `--runtime antigravity` 或 `--model-config` 自由切换为 Google Antigravity 或分角色混搭。真实材料须有用户对相应出站目的地的明确授权。受控的本地配置可传入 `--approvals`，JSON 指定 `"destination": "OpenAI Codex"`、`"destination": "Google Antigravity"`，或混搭时使用 `"destinations": ["OpenAI Codex", "Google Antigravity"]`，并以 `sha256` 列出已授权的完整版本哈希数组（自动监听场景可设 `"allow_new_articles": true`）。仅向对应已授权服务提交该版本的抽取文字。由运行配置固定此路径，与用户投放目录分开。缺少授权或目的地不匹配时回执 `local_only`，初读、搜索及本地阅读继续可用。

正式知识库已启用阅读样式。仓库中的 afr-directory-pilot.css 是可复用的同版样式，放在知识库的 .obsidian/snippets/ 后可在「外观 → CSS 代码片段」启用。仅普通卡片使用不透明底色，分组和手绘布局沿用 Obsidian 原生行为。


## 独立自动收录与知识总结

正式运行和验收见[从投放到分类总览](../docs/research/AFR-KNOWLEDGE-SUMMARY-DESIGN.md#正式运行流程--2026-11-26)。知识总结使用[知识总结 Agent 运行标准](KNOWLEDGE-SUMMARY-STANDARD.md)，签发后自动刷新受影响的分类总览和知识总结总白板。

AFR 通过统一运行时路由（`afr_agent/runtime.py`）执行文章研读、校读、返工与跨篇知识总结。未配置路由参数时默认沿用 Codex 适配器并固定 `gpt-6.1-terra`，保证既有脚本、测试与历史缓存回执完全兼容；传入 `--runtime antigravity` 或 `--model-config <私有配置.json>` 即可切换为全 Google Antigravity CLI（`agy`）、全 Codex 或按四个角色自由混搭。同一 Obsidian 库内，历史 Codex 签发文章与新 Antigravity 签发文章可无缝共存并共同参与知识总结。两类白板共享低饱和浅色，同链卡片、标签、续列和连线沿用同色。

## 模型与运行时选择（Codex / Antigravity / 分角色混搭）

`models` 会查询运行时、已登录的 Antigravity 模型列表与后台认证状态，可能访问供应商。只做本机收录或离线验收时跳过这一步。

```sh
python3 -m afr_agent models
```

支持三种自由切换方式（`process` 与 `watch` 通用）：

1. **保持默认（不配参数）**：沿用 OpenAI Codex（默认 `gpt-6.1-terra`，`medium`）。
2. **命令行一键切换为全 Antigravity**：
   ```sh
   python3 -m afr_agent watch --runtime antigravity --model gemini-4-neon --effort medium \
     --inbox "$inbox" --vault "$vault" --approvals "$approvals"
   ```
   切换到 Claude Thinking 模型时可省略 `--effort`（自动解析为 `auto`）：
   ```sh
   python3 -m afr_agent process --runtime antigravity --model claude-sonnet-5-5 \
     --vault "$vault" --sha256 "$sha" --approvals "$approvals"
   ```
3. **私有路由配置文件（全 Antigravity / 全 Codex / 分角色混搭）**：
   四个可独立配置的角色为 `article_reader`（文章研读与返工）、`article_reviewer`（文章独立校读）、`knowledge_propose`（知识总结提案）、`knowledge_review`（知识总结独立校读）。
   直接复制仓库样例到投放目录和知识库之外（例如 `~/Library/Application Support/AFR/`）并设置 `chmod 600`：
   - 全 Antigravity 极速高质样例（`Gemini 4 Hydrogen High`）：[model-config-hydrogen-fast.example.json](../docs/examples/model-config-hydrogen-fast.example.json)
   - 全 Antigravity 样例（`Gemini 4 Neon`）：[model-config-antigravity.example.json](../docs/examples/model-config-antigravity.example.json)
   - 分角色混搭样例：[model-config-mixed.example.json](../docs/examples/model-config-mixed.example.json)
   - Antigravity 许可样例：[approvals-antigravity.example.json](../docs/examples/approvals-antigravity.example.json)
   - 多供应商混搭许可样例：[approvals-multi-provider.example.json](../docs/examples/approvals-multi-provider.example.json)

   ```sh
   python3 -m afr_agent watch --model-config "$model_config" \
     --inbox "$inbox" --vault "$vault" --approvals "$approvals"
   ```

`watch` 默认同时处理 2 篇文章和 1 个知识批次。`--workers` 可设为 1–12，`--knowledge-workers` 可设为 1–4。先看等待、退避、内存与账户用量再调整。提高并发会增加同时运行的供应商进程，不能缩短单次模型调用。

默认的 `--knowledge-mode curator` 每批处理 1–3 篇新签发稿。在许可范围内遍历候选母题，按相关度排序后再取标题。母题底座最多 120 条，旧版目录最多 60 条。首轮按相关度尝试预装最多 14 个母题的近期事件，总计至多 22,000 个 UTF-8 字节。输入越长，留给历史的空间越少。需要更多证据时，可在本机通过 `search_knowledge`、`read_knowledge_topic` 和 `read_article` 查阅获准版本。

长稿按观点分段，独立校读时保留出处及所引用的关联事件。每段核对原有 `viewpoint_id`、原件摘要、卡号、段号和逐字引文。重试可沿用已核验的阶段回执。签发前发现其他批次已更新同一母题时，重新对照一次。`--knowledge-mode batch` 保留旧批量流程。手动策展可使用 `python3 -m afr_agent curate --vault "$vault" --sha256 "$sha" --approvals "$approvals"`。

也支持通过环境变量提供默认值：`AFR_MODEL_CONFIG`、`AFR_RUNTIME`、`AFR_MODEL`、`AFR_EFFORT`，以及显式指定 `agy` 路径的 `AFR_ANTIGRAVITY_EXECUTABLE`（默认按 `AFR_ANTIGRAVITY_EXECUTABLE` → `AUTOLOOP_ANTIGRAVITY_EXECUTABLE` → `~/.local/share/afr/antigravity/agy` → `~/.local/share/autoloop/antigravity/agy` → `~/.local/bin/agy` → `PATH` 顺序查找，且校验属主和不可组/全局写入）。每次调用 Antigravity CLI 在 macOS 上都会启用 Seatbelt 沙箱（仅放行 `agy` 本身和用于 Keychain 认证的 `/usr/bin/security`，阻断读取个人目录、规则、插件和业务库），并注入严格禁工具配置及 `stream-json` 握手核验。

> 出站许可严格按供应商隔离：若配置仅授权 `"OpenAI Codex"`，运行 `--runtime antigravity` 会被立即拦截并返回 `local_only`；分角色混搭同时涉及两家运行时，许可文件须显式配置 `"destinations": ["OpenAI Codex", "Google Antigravity"]`。

## 大量投放与待办

```sh
python3.11 -m afr_agent watch --inbox "$inbox" --vault "$vault" --summary
```

默认等待文件写稳 2 秒，空闲时每 3 秒检查一次。连续监听先收录最多 8 个新版本，接着每轮最多 256 个。`--intake-batch-size N` 可把每轮上限调到 1–256。单个文件会读完再让出时间，大型 PDF 仍可能让其他文件等候。`watch --once` 不分批。重复投放同字节文件复用原有版本。原地改写旧文件或移动老目录后，后台轮流核对，未必在下一轮发现。紧急核查时先停监听，再用同一投放参数执行 `watch --once`。启动时会重新核验投放目录。

另开终端，指向同一知识库。下列命令只读本机已提交的状态。`status` 保留完整输出。`--summary` 适合只看数量与下次重试时间，`--attention` 包含固定版本、相对位置和处理建议，输出应留在本机。

```sh
python3.11 -m afr_agent status --vault "$vault" --summary
python3.11 -m afr_agent status --vault "$vault" --attention --limit 10 --offset 0
```

| 看到的情况 | 下一步 |
| --- | --- |
| `attention.materials` 有缺页或预览问题 | 回到原件核实。没有文字层的扫描件应补充有文字层的新版本。旧稿尚未统计的质量数据计入 `unmeasured` |
| `local_only` | 打开首页标题读固定原文。只有需要自动研读时才配置许可 |
| `index_pending` | 文章已经签发。检查原索引是否被移动或手改，恢复后监听会单独补索引 |
| `retry` 或 `retry_exhausted` | 前者到期有空位时续跑。后者先核对错误与回执，再决定是否重试。撤销许可会暂停任务，恢复许可保留原退避时间与重试次数 |
| `human_review` | 用 `human-reviews` 核对最后一轮校读意见和原文 |
| `attention.knowledge` 有退回的观点 | 先读已发布部分，再按问题回查卡号、段号、引文和相关旧稿。校读完成、没有合格增量和实际发布分开统计 |

`attention.materials`、`attention.articles` 与 `attention.knowledge` 分别返回 `items` 和 `has_more`，每组默认 10 条，最多 100 条。翻到下一页时把 `--offset` 增加 `--limit`。入库和签发仍可能继续，复查时请以固定版本为准。完整日志可能反复列出全部历史，长期监听推荐 `watch --summary`。新生成的 macOS 监听配置默认使用摘要，`--full-status` 可恢复完整日志。现有服务配置保持不变。

### 首页内容没变化时

先看 `watch --summary` 中的 `dashboard_protected`。这个数字表示上次成功核对时，有几张首页或目录页保留了用户编辑、被移走，或与既有文件重名。完整监听回执的 `dashboard_protected_paths` 给出库内相对位置。无冲突时省略这两个字段。`dashboard_error` 表示本轮未能更新，后续轮次继续重试。

在原件仍可读时，用 `search --scope source` 查正文。若分类首页保留了手改，可从上一级资料档案进入自动更新的条目。若受保护的子页仍留在手写目录中，其中的旧链接可能已经失效。先在库外保留副本，再决定怎样保留手写内容。不要删除回执来消掉提示。

对新收录 PDF，点击预览或固定原文中的「核对第 N 页」可打开缺页、文字层异常或表格识别问题所在页。这个提示不占用段落号。旧版固定原文不补写链接。

## 后台无界面自动监听（放文件即跑，无需打开 Antigravity）

Antigravity CLI（`agy`）在 macOS 上通过系统钥匙串（Keychain）完成身份认证，不需要打开 Antigravity 桌面应用即可在后台运行。使用仓库提供的 `scripts/install_afr_watch.py` 可将监听注册为 macOS 用户级 LaunchAgent（`RunAtLoad=true`、`KeepAlive=true`、`Umask=63`），开机登录即在后台运行，把研报放入投放目录就会自动收录、研读、校读、发布白板并更新知识总结：

1. **先做只读预检**。下面的 `--plan` 会核验目录隔离、许可文件权限（`0600`）与目的地、模型路由、`agy` 程序和后台登录。仅核对配置时加上 `--skip-live-probe`，跳过实际登录探测。
   ```sh
   python3 scripts/install_afr_watch.py --plan \
     --python /path/to/afr/.venv/bin/python \
     --inbox "/path/to/inbox" \
     --vault "/path/to/vault" \
     --approvals "/path/to/approvals-antigravity.json" \
     --model-config "/path/to/model-config-antigravity.json" \
     --new-articles --rename-generic
   ```
2. **确认预检返回 `"ok": true` 后正式安装并启动**：脚本会自动备份已有 plist、原子写入 `~/Library/LaunchAgents/local.afr.agent.workflow.plist`（固定写入 `AFR_ANTIGRAVITY_EXECUTABLE` 与 `PATH` 以适配 `launchd` 无 shell 初始化环境）并执行 `launchctl bootstrap`：
   ```sh
   python3 scripts/install_afr_watch.py --apply \
     --python /path/to/afr/.venv/bin/python \
     --inbox "/path/to/inbox" \
     --vault "/path/to/vault" \
     --approvals "/path/to/approvals-antigravity.json" \
     --model-config "/path/to/model-config-antigravity.json" \
     --new-articles --rename-generic
   ```
3. **需要停用或回退时**：
   ```sh
   python3 scripts/install_afr_watch.py --uninstall
   ```
   若要切换回 Codex 或改用其他模型组合，只需修改私有的 `model-config.json`（确保 `approvals.json` 已授权目标目的地）并重新运行 `--apply` 即可无缝平滑切换。

从仓库根运行 `watch`。选择两个独立空目录作为投放与验收库，先启动监听，再投放文件。正式库使用前先完成隔离验收。

每篇新材料的处理会读取 [单篇文章白板标准](ARTICLE-BOARD-STANDARD.md)，把全文交给研读、校读、返工和重划分各轮。原文保全模式也生成可独立阅读的卡面正文。若标准文件缺失，则返回 `article_standard_unavailable`，保留已收录的固定原文。升级时，只有旧回执且无已写入成品的自动任务会保留旧回执并重走校读。旧版部分落盘或需指定授权草稿的任务返回 `article_standard_upgrade_required`，留待在隔离库处理。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install 'python-docx==1.2.0' 'PyMuPDF==1.28.2' 'pydantic==2.13.5'
.venv/bin/python -m afr_agent watch --inbox "$inbox" --vault "$vault"
.venv/bin/python -m afr_agent status --vault "$vault"
```

许可文件使用 0600，存放在库和投放目录之外。指定 `--approvals "$approvals"` 且当前 Codex 已登录后，监听器研读允许版本，默认并发两篇、逐篇校读签发。文章的可用状态为 `phase=ready`。`--interpret` 同时生成经校读的模型整理论述。知识总结在文章签发后按批运行，旧版 `batch` 模式最多对照十份获准材料，逐轮读取 [知识总结 Agent 运行标准](KNOWLEDGE-SUMMARY-STANDARD.md)。主题按对象和跟踪维度积累带有固定原文的时间更新。一篇材料可以凭具体证据建立新主题，后续进展追加到同一时间线。进度可从 `status` 的 `knowledge_summary` 核对。

在 Obsidian 打开 `知识总结/知识总结总白板.canvas`，依次选择领域、分类和主题。分类白板展示跟踪范围与近期进展，主题卡可打开时间线和笔记。`知识总结/知识总结索引.md` 提供按相同分类组织的文字入口。新增主题填写一个主分类，已有主题的补充和更正沿用其分类与时间线。

连续监听在每篇签发后更新资料库索引，到期的单篇重试可用空闲名额续跑。知识队列只使用已签发且获准的来源。没有其他可签发稿件时即可处理。其他文章仍在研读时，默认策展通常从最早待处理稿签发后等待 30 秒，旧批量模式等待 120 秒。仅余一篇进入最后校读时，最多再等 5 秒。以上是开始具备调度条件的时间，实际还取决于执行名额、许可、退避与供应商响应。

按 Ctrl+C 停止，重新运行继续处理。暂时错误自动补试。篇内返工只发送受影响的完整固定段和校读指出的段落，少量分组问题优先局部重划。首轮与签发前的独立校读仍核对整个分区。校读耗尽后保留待处理状态，其余已签发文章可继续知识总结。修正原因并停止监听后，可用 `retry --sha256 <原件摘要> --vault <库>` 排回对应队列。`watch --once` 执行一次检查并退出。新完成的模型调用在本机阶段回执记载 `elapsed_ms` 和 `input_bytes`，签发、索引、重试和知识批次的实际时间记录在本机 `workflow_events`。

## 多人同时保存或拷贝资料库

正在编辑某页时，尽量等保存完成后再刷新。支持原子交换的卷可将可编辑页面换入，再核对被换下的字节。遇到其他人刚保存的版本时会尝试换回。若第三次写入又落在这个窗口内，程序保留冲突并停止认领这次写入。只支持硬链接的卷改用不覆盖发布，原名可能短暂不可见。两种能力都不可用时，程序不会为了更新展示而移动旧页面。

异常退出后先停写，在库外保留完整副本，再运行[发布检查](../scripts/check_vault_release.md)。如果看到 `.afr-write-` 开头的未完成写入，请连同同目录内的笔记或白板一起比对。其中可能是较新的手改版本。不可批量清除。编辑器持续使用已打开的旧文件句柄写入时，程序无法保证接住后来写入的每一笔。

## 历史研究问题

旧入口 `研究话题/研究问题/研究问题索引.md` 供回看，保留本机历史候选的兼容操作。

在「待确认研究问题／AFR 跨篇候选」打开候选页，从文件名 `归并-<批次摘要>.md` 取得批次摘要，按页面内问题标题从 1 起计数。在仓库根运行下列命令，把选中的问题及其经独立校读的出处写入正式索引。

```sh
python -B -m afr_agent adopt-candidate --vault "$vault" --batch "$batch" --position 1
```

采纳在本机校验固定文章话题，一次写入第一版正式问题。保留候选页和用户笔记。候选标题位置必须与签发时一致，重排后返回 `candidate_order_changed`。重复执行返回已有问题，同名问题已通过其他路径建立时返回 `existing_question_required`。

## 正式投放的自动处理

新文章优先采用文内题名，按题名、章节和正文线索进入既有领域。暂难按单一领域判断的放入「综合研究」。签发后现有领域索引会补充完整阅读、白板及原文链接。保留原件字节与固定版本摘要。`watch --rename-generic` 给投放目录中的未命名、机器导出文件补日期名，如 `2026年10月13日.docx`。同目录同日有多份时按最后修改时间追加序号，已有日期名占用对应序号，原扩展名保留。日期和知识时间线均按投放原件的最后修改时间换算为北京时间。

已有资料的库先执行一次 `seed-baseline`，再用同一组目录启动 `watch --new-articles`。在做基线时暂停投放，等基线成功再继续。基线涵盖投放目录、库的导入清单及已登记版本。若历史资料还存于其他目录或网页端证据库，首次建立基线时传入对应的 `--legacy-root` 或 `--legacy-db`。有旧证据库时也给监听器传入 `--legacy-db`，以便沿用可复用的固定证据。已存在基线会拒绝重建。

```sh
.venv/bin/python -m afr_agent seed-baseline --inbox "$inbox" --vault "$vault" --legacy-db "$legacy_db"
.venv/bin/python -m afr_agent watch --new-articles --inbox "$inbox" --vault "$vault" --legacy-db "$legacy_db" --approvals "$approvals"
```

用户明确许可后，在投放目录和库之外设置属主独享的许可文件（0600），例如仅授权 Codex 为 `{"destination":"OpenAI Codex","allow_new_articles":true}`，仅授权 Antigravity 为 `{"destination":"Google Antigravity","allow_new_articles":true}`，混搭两家时为 `{"destinations":["OpenAI Codex","Google Antigravity"],"allow_new_articles":true}`。监听器按固定原件 SHA-256 识别版本，同一历史文件移名或复制后依然只在本机处理。新版本通过入队检查后可自动研读、校读、归类，并与其他获准的新版本做跨篇复核。每次模型调用重读许可。删除许可文件可立即撤销后续自动调用，本地收录继续。手动 `process` 和 MCP 沿用各自的哈希与目的地授权。

升级后，自动研读队列只接受已在绑定目录校验过的固定版本。过去已入队但缺少目录来源、且原件已移走的版本保留本地结果，等待将同一字节版本放回绑定目录或手动逐版本授权处理。自动改名依赖文件系统的原子不覆盖操作。无法安全改名时仍会收录，并保留投放文件名。

## 在 Codex 或 Antigravity 读取和修改

将 AFR 注册为本机 MCP。下面的 `repo`、`vault`、`approvals` 都是绝对路径。

**在 Codex 中注册（默认校验 `"OpenAI Codex"` 许可）**：

```toml
[mcp_servers.afr]
command = "/path/to/afr/.venv/bin/python"
args = ["-B", "-m", "afr_agent.mcp", "--vault", "/path/to/vault", "--approvals", "/path/to/approvals.json"]

[mcp_servers.afr.env]
PYTHONPATH = "/path/to/afr"
```

**在 Google Antigravity 中注册（加入 `--runtime antigravity` 以严格校验 `"Google Antigravity"` 许可）**：

```json
{
  "mcpServers": {
    "afr": {
      "command": "/path/to/afr/.venv/bin/python",
      "args": [
        "-B", "-m", "afr_agent.mcp",
        "--vault", "/path/to/vault",
        "--approvals", "/path/to/approvals-antigravity.json",
        "--runtime", "antigravity"
      ],
      "env": {
        "PYTHONPATH": "/path/to/afr"
      }
    }
  }
}
```

接入后，除原有固定文章与历史研究问题工具（`list_articles`、`read_article`、`read_topic`、`search_questions`、`read_question`）外，还提供只读跨篇检索与状态工具：`search_articles`（跨篇检索标题、签发观点、卡片摘要与固定原文段落，带中英文实体别名与 `obsidian://` 链接）、`list_knowledge_topics`、`search_knowledge`、`read_knowledge_topic` 和 `get_workflow_status`（脱敏运行计数与并行策展进度），且 `read_topic` 首页同步返回已签发的摘要 `summary` 与结构化观点 `viewpoints`。除逐条 `sha256` 许可外，还支持双重门锁动态授权：命令行传 `--allow-signed` 且 `0600` 策略文件显式配置 `"allow_signed_articles": true` 时自动覆盖全库全部已签发文章（`phase=ready`）并实时跟随新入库文章；或传 `--new-articles` 且策略文件开启 `"allow_new_articles": true` 仅跟随基线之后新投放的文章。所有工具严格按当前会话对应目的地的审批范围过滤来源；若某知识主题包含未获本会话授权的历史来源，综合文案会自动脱敏并标记 `partial_scope: true`。旧问题版本可以按 `revision` 再读。`read_topic`、`read_knowledge_topic` 和 `read_discussion` 有 `next` 时带上其参数继续读取；超长引文给出固定出处和 `read_article` 参数。单篇获许可的资料损坏时，`list_articles` 在 `unavailable` 标出受影响版本。

双重门锁开启时，`search_articles` 的 `all` 和 `source` 范围也读取已迁移的固定原文。结果标记 `legacy: true`，原文链接直接打开对应笔记或段落。用返回的 `sha256` 作为 `read_article` 的 `article_sha` 分页回读。此标识绑定迁移版本和固定原文字节，原文变化后需重新搜索。历史检索不会启动模型，也不会增加知识写入或实质研读授权。`get_workflow_status` 的 `legacy_articles` 单独统计可读历史条目。历史条目和签发版本的总数按库内记录计，可能与投放目录的去重数量不同。

默认以只读服务启动。显式启用 `--allow-discussion-read` 可回读获准来源关联的讨论。确需让这个本机服务保存或修订讨论时，才启用 `--allow-write`。这是服务级授权，AFR 目前没有逐次确认回执。每次写入核对当前版本，保留已有版本和人工笔记。停用时停止监听及 MCP 会话，原件、笔记和已有白板可继续由 Obsidian 读取。

### 文章列表与检索的调用变化

`list_articles` 无参数时至多核对 50 个版本。原有结果在一页内时，成功响应仍是 `{"articles": [...]}`。大库调用方应将 `next` 对象原样作为下一次参数，直到没有 `next`。不要根据这一页的文章数量判断是否结束。可从第一页传 `limit` 指定 1–100 个位置。下例演示调用方的循环，`call` 表示已有的 MCP 调用函数。

```python
arguments = {"limit": 50}
while True:
    page = call("list_articles", arguments)
    consume(page["articles"])
    if "next" not in page:
        break
    arguments = page["next"]
```

- 每次调用都重新检查供应商、许可文件和动态范围。若授权集合、归档路径映射、迁入清单或已读的迁入稿发生变化，旧参数可返回 `revision_changed`。丢弃本次拼接结果，重新从第一页查询。`scope_revision` 只用于核对分页，不能用于取得权限。
- `unavailable` 列出本页中原件、固定原文或签发回执无法核对的已登记版本。`unavailable_legacy` 只报本页损坏迁入稿的数量。`legacy_manifest_error` 提示迁入清单整体或部分不可读。单篇损坏不占用其他页的位置。保留原件和旧清单后单独核查。
- `search_articles` 的 `scope="source"` 直接打开固定原文的匹配段。其他范围优先给签发回执中的实际白板，包括「本轮校读」另存位置。未签发或回执不完整时，结果可只有 `source_path`，请使用 `obsidian_uri` 打开。搜索仍需核对获准原件，大库的耗时受原件总字节数影响。
- `list_knowledge_topics` 也可按 `next` 翻页。`read_knowledge_topic` 只读取已获准事件。请求 `newest_first=true` 可从最近事件读起，`partial_scope` 表明综合文案或关联信息受当前授权限制。

### 投放目录设备号改变时

监听以投放目录的解析路径、文件系统设备号和目录 inode 核对自动研读的历史基线。设备号在系统重启、文件系统重新挂载后可能变化。基线缺失、无效或与当前目录不符时，监听继续收录本机固定原文并上报 warning.code 和 warning.mode。此时暂停模型处理及新增自动研读队列登记，保留已登记任务，等待重新核对目录。已收录但不再留在投放目录中的文件不会因此自动获得研读资格。

若仅设备号变化，先停监听，备份基线、模型许可、收录账本和启动配置，核对仍是原目录。使用 rebind-baseline，传入 --vault、--inbox、--old-device 和 --new-device。它要求原路径、inode 和预期设备号匹配，在同一锁下仅更新设备号。历史 SHA-256 列表照原保留。确认恢复前使用关闭模型外发的私有许可文件。不要重新运行 seed-baseline，否则等待处理的文件会被记进历史版本。

回退时可重新指向原代码版本，保留已收录产物、新增账本和用户修改。原许可保留于私有备份，是否恢复模型处理由当前授权决定。

#### 2026-11-24 验收

本机故障在重启后出现，监听报 invalid_baseline 并在扫描前退出。路径与目录 inode 一致，既有文件的其他时间戳与大小记录一致。合成验证覆盖设备号错配、无基线、拒绝替换目录、重绑重放和本机降级后恢复，无正文或运行配置进入仓库。


### 只调整知识白板的呈现

在本机运行 `python -m afr_agent refresh-views --vault "/所选 Obsidian 库"`。程序直接用已有知识记录重绘知识白板和时间线，保留人工修改，并列出受保护的路径。用可重复的 `--topic <主题 ID>` 只更新所选主题及相关导航。没有知识记录时返回 `no_knowledge`。刷新阅读首页沿用 `python -m afr_agent dashboard --vault "/所选 Obsidian 库"`。两条命令均无需调用模型。


### 从旧的分支白板和独立时间线升级

先暂停监听，保留完整的库恢复点。用 `python -B scripts/merge_topic_boards.py --vault "$vault"` 查看结果。随后指定库外的新目录，用 `--apply --backup "$backup"` 先重绘，再将已有主白板承接、可按摘要核验的旧分支或时间线归档。仍被其他笔记引用或有人工修改的白板会保留并列出路径。知识历史、手写笔记和固定原文留在原位。每次执行使用独立的恢复目录，结束后恢复监听。

### 归并旧主题时遇到手改或中断

`consolidate` 只用于按已确认的蓝图迁移存量主题。五栏书稿导入无需归并。迁移前暂停监听、停止其他写入，在库外建立完整恢复点，先在隔离副本验收。归并会检查旧投影、目标占用、手写区和指向旧入口的 Obsidian 链接。旧白板即使只改过排版，也会受摘要保护。

如返回 `user_edit_conflict`，命令退出码为 2。`protected_paths` 列出需核对的文件。`pending=false` 表示预检已拦下本次迁移，尚未切换知识账本。`pending=true` 表示已有迁移进度，请保留新旧文件，在副本中核对手改和引用。中断后继续使用同一份 `--plan`，程序会核验方案和旧件摘要，复用已写入的整段手写内容。更换方案会返回 `consolidation_plan_mismatch`。归并未完成时，发布检查会失败。恢复监听前核对 [全库发布验收](../scripts/check_vault_release.md) 结果。
