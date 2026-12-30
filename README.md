# Atom Flow Research · AFR

在本机收录研报、纪要和演示文稿，在 Obsidian 逐篇阅读，沿着同一问题追踪新证据。

例如，一份材料说十台机柜租出了六台，上架率为 60%。下一份把检修中的两台剔除，上架率变成 75%。租出的台数没有变化。AFR 保留两份原文、统计口径和段落位置，方便你判断是业务发生了变化，还是计算方法变了。

[快速开始](#快速开始) · [连续投放](#连续投放) · [看一份已签发的样例](#看一份已签发的样例) · [接入模型与 MCP](#接入模型与-mcp) · [性能与验收](#性能与验收) · [参与开发](CONTRIBUTING.md)

## 快速开始

在仓库根目录用 Python 3.11 或更高版本运行。这个 Markdown 示例只需 Python 标准库，无需 Obsidian、模型或 API 密钥。

```sh
demo=$(mktemp -d)
mkdir "$demo/inbox" "$demo/vault"
cp 'afr_agent/tests/fixtures/上架率小样.md' "$demo/inbox/"

python3.11 -m afr_agent watch --once --summary --settle-seconds 0 \
  --inbox "$demo/inbox" --vault "$demo/vault"
python3.11 -m afr_agent search --vault "$demo/vault" \
  --scope source --query '机柜样本42'
printf '%s\n' "$demo/vault"
```

首次输出应有 `collected=1`、`total=1`、`ready=0`。`local_only` 表示已在本机收录，尚未授权自动研读。搜索结果指向固定原文第 3 段，可核对“六成”和“七成五”的分母。再执行一次相同的 `watch` 命令，`collected=0`，库里仍只有一个版本。

搜索命中带有 `path`、`ref` 和 `revision`。回读某一段时，把这三项分别传给 `read --path`、`--ref` 和 `--revision`，就能直接核对该文件。正文变化会要求重新搜索。

在 Obsidian 中打开最后打印的目录，进入 `AFR 阅读首页.canvas`。从首页打开快速预览或固定原文，原件入口在固定原文中。材料多时，可从「资料档案」按领域查找。快速预览可在模型研读前使用，正文签发需要独立校读。

## 连续投放

沿用上面的临时目录，启动监听，再把一篇新的测试材料放入 `"$demo/inbox"`。另开终端时要使用相同目录的实际路径。

```sh
python3.11 -m afr_agent watch --summary --inbox "$demo/inbox" --vault "$demo/vault"
```

用 Ctrl+C 停止。默认等文件写稳 2 秒，常规轮询间隔 3 秒。快速开始里的零等待仅用于已经复制完成的样例。投放目录与知识库必须分开。

| 你想知道 | 在哪里看 |
| --- | --- |
| 今天的材料到哪一步了 | 首页列出最近 20 篇及全批计数。`status --summary` 只返回统计 |
| 原文已收录，为什么不在队列里 | `status --attention` 的 `not_queued` 按页列出已收录但没有队列记录的版本。先等一次完整扫描，再核对目录绑定和原件。确认需要处理时，将同一原件放回原投放目录，按原有许可续办 |
| 扫描件有几页没读到 | `status --attention` 的 `materials` 列出页码、原文位置和预览异常 |
| 哪篇还在重试，哪篇需要我来判断 | `articles` 区分等待重试、缺文字、未授权、需人工校读和索引待补 |
| 本批是否改变了已有结论 | `knowledge` 区分实际发布、没有合格增量和待核证据。打开 `00_知识动态简报.md` 追踪变化 |

```sh
python3.11 -m afr_agent status --summary --vault "$demo/vault"
python3.11 -m afr_agent status --attention --limit 10 --offset 0 --vault "$demo/vault"
```

**处理文件。** 支持 Markdown、TXT、HTML、DOCX、PDF 和 PPTX。完整依赖与可选的演示文稿解析器由 [pyproject.toml](pyproject.toml) 声明。可在独立虚拟环境内运行 `python -m pip install -e '.[all]'`。扫描页、图片中的数字、复杂跨页表格和不完整的文字层仍需核对原件。AFR 不会自动把缺失信息补成事实。

**大批量投放。** 连续监听首批最多交付 8 个新版本，之后每轮最多 256 个，可用 `--intake-batch-size` 调小。旧目录有变化时分批核对。更换机器、恢复备份或需要立即完整核查时，先停监听再运行一次 `watch --once`。日常推荐 `--summary`，完整状态会重复输出每篇资料的目录和处理记录。

## 看一份已签发的样例

下面的样例用预设研读与校读回执生成合成资料库。可从知识白板打开文章，再点引文回到原段。示例在本机开启五栏阅读台，打印的地址只在当前机器上使用。

```sh
sample=$(mktemp -d)
export AFR_SHARED_TAXONOMY_PATH="$sample/run/synthetic-taxonomy.json"
export AFR_FINANCE_DATA_DIR="$sample/synthetic-finance"
python3.11 -B scripts/make_synthetic_vault.py --output "$sample/run"
python3.11 -m afr_agent columns-sync --vault "$sample/run/vault"
python3.11 -m afr_agent workbench --vault "$sample/run/vault" --port 0
```

打开输出中的 `url`，从第一栏点进段下证据。按 ⌘K 或 Ctrl+K 搜索，回到终端按 Ctrl+C 退出。请在独立终端试用，退出终端即可结束示例环境变量的作用。迁移已有书稿前先读[五栏阅读台的导入与回退](docs/architecture/AFR-LIVING-COLUMNS.md)。

| 阅读入口 | 可检查的内容 |
| --- | --- |
| `资料档案/资料档案.canvas` | 按分类和标题找材料，超过 360 篇的分类可翻页 |
| `文章白板.canvas`、`篇内论述/` 和 `完整阅读.md` | 按文章结构读观点、条件与原文，已签发文章可以直接打开，不必等待整批 |
| `知识总结/知识总结总白板.canvas` | 找到同一对象和维度的母题，最新月份在上，沿进展、佐证、分歧与更正回查文章 |
| `知识总结/知识全局看板.base` | 按母题、来源和时间查看积累进度 |

<details>
<summary>查看既有版本的 Obsidian 实景和架构图</summary>

以下是仓库已有的示例，旧版的目录布局可与当前版本不同。当前母题保存在分类下的短名笔记及 `_白板/`，事件直接跳转原文章。

![从投放目录到单篇阅读地图](docs/assets/afr-obsidian-vault-architecture.png)
![按月份对照事件与原文](docs/assets/afr-obsidian-compute-timeline.png)
![历史版本的分类与主题白板](docs/assets/afr-obsidian-hbm.png)

[系统架构](docs/assets/afr-architecture.png) · [研读与策展分工](docs/assets/afr-two-agents.png) · [并行流程](docs/assets/afr-workflow.png)

</details>

## 接入模型与 MCP

资料默认留在本机。自动研读、校读和知识总结可按角色选择 OpenAI Codex CLI 或 Google Antigravity CLI。先核对供应商、哪些材料允许发出，以及自己的账户用量。`models` 会查询本机可用的运行时，离线试用无需执行。

1. 将[私有配置示例](docs/examples/)复制到资料库和投放目录之外，设为 `0600`，按实际需要缩小许可范围。单篇试用可只列原件 SHA-256 与一个目的地。
2. 只处理今后投放的新材料时，先做 `seed-baseline`，再结合 `--new-articles` 和许可文件中的 `allow_new_articles`。旧稿改名再投放仍按历史版本处理。[监听、重试与授权说明](afr_agent/README.md#正式投放的自动处理)
3. MCP 默认提供 16 项只读工具。`list_articles` 每页默认核对 50 个版本，[大库客户端需要跟随 `next`](afr_agent/README.md#文章列表与检索的调用变化)。`search_articles` 搜索材料，`search_knowledge` 搜索母题，`build_research_pack` 汇总相关出处。结果有 `next` 时可继续读取。部分来源未获授权时只返回许可范围内的内容。讨论读取和写入需另行启用。[MCP 使用手册](afr_agent/README.md#在-codex-或-antigravity-读取和修改)

下面的[双端策略样例](docs/examples/mcp-search-policy.example.json)覆盖两家供应商及今后所有已签发文章。仅在确实需要这一范围时配合 `--allow-signed` 使用。每次调用都会重新检查对应目的地的许可。

<details>
<summary>展开查看 Antigravity（mcp_config.json）与 Codex（config.toml）配置片段</summary>

**Antigravity**（`~/.gemini/config/mcp_config.json`）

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

**Codex**（`~/.codex/config.toml`）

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

</details>

## 性能与验收

在同一台机器上用合成资料对比 `5777bf6` 与 `4eb6864`。表中时间从已运行的监听器处理一份新稿开始，到刷新 Obsidian 首页为止，取各轮总耗时的中位数。这里没有包含文件写稳、等待轮询、模型研读和知识发布。

| 已有资料 | 对照版 | 优化后 | 提速 |
| --- | ---: | ---: | ---: |
| 500 篇签发稿、2,000 条事件 | 1042.05 ms | 12.57 ms | 83 倍 |
| 1,000 篇签发稿、4,000 条事件 | 2077.58 ms | 14.83 ms | 140 倍 |
| 500 篇，另加目录绑定、改名和历史清单 | 1317.41 ms | 16.26 ms | 81 倍 |
| 500 篇，另保留 9,500 份同字节副本 | 4713.32 ms | 29.91 ms | 158 倍 |

另一次从空库投放 **10,000 份不同的 Markdown 短稿**。在本机模式下关闭写稳等待，使用摘要日志，首轮结束时可读 8 篇，用时 86 毫秒。全部完成本地收录约 11.01 秒，对照版为 21.93 秒。这里测量原文预览和入队。详情见[完整日志开销、一万篇独立签发稿实测与复验方法](docs/research/AFR-SCALE-AND-EVIDENCE-ACCEPTANCE.md)。

对材料处理质量，检查的是可复现的错误。把负号漏掉、引文截掉一半数字、把“预计投产”改成“已投产”、把证据换到同一卡的另一观点，都有对应的回归样本。程序无法替人判断所有复杂口径，模型生成质量仍需要单独抽检。

## 参与开发

从[贡献指南](CONTRIBUTING.md)开始。装好测试依赖后，`python3.11 -B scripts/check_local.py --live` 会运行单元测试、六种文件格式对照、两套合成库、监听与恢复试验、内部链接和公开仓检查。模型回执由测试生成。

[本机运行手册](afr_agent/README.md) · [架构与模块](docs/architecture/AFR-LOCAL-AGENT.md) · [设计不变量](docs/DESIGN-INVARIANTS.md) · [本轮需求](docs/research/PRD-AFR-SCALE-AND-EVIDENCE.md) · [文章标准](afr_agent/ARTICLE-BOARD-STANDARD.md) · [知识总结标准](afr_agent/KNOWLEDGE-SUMMARY-STANDARD.md) · [MIT 许可](LICENSE)
