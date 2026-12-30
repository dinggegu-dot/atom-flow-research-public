# 参与 AFR 开发

最有帮助的改动往往从一份能复现问题的合成材料开始。比如，让一张表的第一列跨两行，第二列出现 `−8%` 和 `+8%`。写明你从哪个入口投放、哪一段应该保留负号，以及在何处看到了错误。请把可公开的最小样本放进测试，真实文档、笔记、运行回执、机器路径和许可文件留在本机。

## 先跑通一个例子

1. 按[快速开始](README.md#快速开始)收录一份 Markdown，再次收录同一份原件。确认只有一个版本，搜索能回到第 3 段。
2. 读[项目约定](AGENTS.md)和[设计不变量](docs/DESIGN-INVARIANTS.md)，再按[模块表](docs/architecture/AFR-LOCAL-AGENT.md#模块与职责)找到入口。文章、知识与展示各有独立回执。只改展示时从本机账本重建即可。
3. 在 Python 3.11 或更高版本的独立环境中准备依赖。按需安装，完整格式验收需要 `python-pptx` 生成样本。示例适用于 macOS 或 Linux 的 shell，Antigravity 实际调用依赖 macOS。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[all]'
.venv/bin/python -B scripts/check_local.py
```

`check_local.py` 运行全量 `unittest`，构建一份合成库，检查文章和母题链接、手写区与公开仓内容。部分测试需要本机回环端口。脚本使用临时 HOME、隔离的资料路径和模拟回执。Python 审计钩子会拒绝意外调用供应商程序和非本机连接，并在拦截后判定整轮失败。这是防止测试误调用的措施，无法代替操作系统沙箱。

## 选一条最接近改动的验证路径

| 变化 | 怎么验证 | 看什么 |
| --- | --- | --- |
| 文档解析、段号、引文 | `.venv/bin/python -B -m unittest afr_agent.tests.test_material_extraction afr_agent.tests.test_evidence_quality` | 原件不变，缺页可见，负号、小数、范围和引文归属正确 |
| 六种格式的真实投放 | `.venv/bin/python -B scripts/check_materials.py` | 同一批原件的 28 项已知检查点，包括空白页入口与表注 |
| 搜索与 MCP 翻页 | `.venv/bin/python -B scripts/benchmark_lookup.py --relocated --check` | 迁移后定位、原文版本、首屏核验次数和完整遍历 |
| 签发、重试、授权、知识增量 | `.venv/bin/python -B scripts/check_local.py --live` | 真实计时的监听从投放到可读，其他稿件可在退避期间签发，恢复后不重复入账 |
| 目录增量和大批投放 | `.venv/bin/python -B scripts/benchmark_growth.py --bound --interleaved --check` 和 `.venv/bin/python -B scripts/benchmark_burst.py --articles 1000 --summary --check` | 审核工作量、版本总数和首次可读耗时。改前改后用相同脚本和输入 |
| 首页、白板和双向链接 | 下面的隔离复验 | 有效出处、原有手改和锚点都保留，旧坏链和新坏链分别计数 |

在独立终端运行以下命令。用新目录生成一份合成库，基线放在库外。命令无需真实供应商、系统服务或登录态。

```sh
trial=$(mktemp -d)
export AFR_SHARED_TAXONOMY_PATH="$trial/run/synthetic-taxonomy.json"
export AFR_FINANCE_DATA_DIR="$trial/synthetic-finance"
.venv/bin/python -B scripts/make_synthetic_vault.py --output "$trial/run"
vault="$trial/run/vault"
cp -pR "$vault" "$trial/before"
.venv/bin/python -B -m afr_agent refresh-views --vault "$vault"
.venv/bin/python -B -m afr_agent dashboard --vault "$vault"
.venv/bin/python -B scripts/check_vault_release.py --vault "$vault" \
  --baseline "$trial/before" --expected-topics 5 --expected-events 6
```

检查退出码为 0，`checks_failed`、`existing_link_issues` 和 `new_link_issues` 三项都为空。脚本说明见[发布验收](scripts/check_vault_release.md)。时间测量和模拟边界见[规模与质量验收](docs/research/AFR-SCALE-AND-EVIDENCE-ACCEPTANCE.md)。

## 验证安装包

在独立的 Python 3.11+ 环境中安装待测 wheel 后，从仓库根目录用该环境的解释器执行 `python -I scripts/check_installed.py`。它会从安装包中读取三个标准、样式和五栏阅读台资源，再生成含段落和表格的 Word 样例，检查内容与顺序。隔离模式可以避免源码目录掩盖安装包漏文件的问题。无需真实资料、账号或模型。

## 提交与评审

从目标分支单独开分支。修改核心行为时先写明谁遇到问题、改完从哪里操作、可观察到什么结果。把测试与相应实现放在可一起回退的提交里。可复用仓库中的 [PR 模板](.github/pull_request_template.md)。

推送前核对真实目标分支。下例以 `origin/main` 为例，叠加在另一条 PR 上时把它换成那条 PR 的来源分支。

```sh
base=origin/main
git diff --check "$base"...HEAD
git status --short
.venv/bin/python -B scripts/check_local.py --live --history "$base"..HEAD
```

仔细检查文件、提交说明和作者邮箱。通用检查无法识别每一种私有内容。需要额外匹配词时，使用 [check_repository.py](scripts/check_repository.py) 的库外 `--deny-list`。不要把异常堆栈、完整状态日志、真实库和备份直接贴到公开 Issue 或 PR。

评审说明里写明实测输入、基线、结果、模拟部分、未验部分与回退办法。已共享的代码用反向提交回退。涉及运行数据时，先停写，在库外保留含隐藏账本的完整副本和当前许可、绑定，再在隔离副本验证。保留升级后新增的原件、签发稿和手写内容，勿直接以旧库覆盖。发布、迁移与真实模型运行分别确认范围。
