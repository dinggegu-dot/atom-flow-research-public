# AFR 全库发布验收

在源码根目录用 Python 3.11 或更高版本运行。将 `--vault` 指向验收副本或正式库，将 `--baseline` 指向发布前的完整恢复点。如果副本保留指向正式库的 Obsidian 绝对链接，填写 `--vault-alias`。

```bash
release="/path/to/afr-release-check"
python3.11 -B scripts/check_vault_release.py \
  --vault "$release/验收副本/研究知识库" \
  --baseline "$release/本机恢复点/原知识库" \
  --vault-alias "/path/to/active-obsidian-vault" \
  --expected-topics 2 --expected-events 5 \
  > "$release/全库上线审计.json"
```

示例中的主题数和记录数按验收样本填写，也可省略计数参数。脚本只读。它会自动识别账本模式：
- 在旧版模式中，逐一核对主题索引、时间线标题、论述白板入口及返回链。
- 在 `anchor-tree-v1` 母题底座模式中，核对 `00_知识动态简报.md`、`知识全局看板.base`、分类结论总表与总览白板、零遗留知识碎 `论述/*.canvas`、库内无备份目录残留，并逐卡检验母题脉络白板的四段式结构（非复读正文、H2 主张标题、直连原文章 `篇内论述/*.canvas` 或 `完整阅读.md#^topic-N`、`文章白板.canvas`、`固定原文.md#^eN`、`母题笔记#^e-...`）以及已关联文章白板顶部的 `afr-knowledge-links` 反向母题卡。

文章白板按已有论点卡核对篇内论述、返回主板及完整阅读锚点。如果提供迁移前副本，还会逐卡比对标题和阅读段是否与旧入口一致。

链接扫描遍历可见的 Markdown、Canvas 和 Base，解析 Obsidian 内部链接、相对路径、库内完整路径和 Obsidian 打开链接，检查 Markdown 标题、块 ID、Canvas 节点及 PDF 页码片段格式。它不读取 PDF 页数，也不作 Obsidian 实点验收。旧入口检查同时覆盖已退役文件与 Obsidian 工作区。

普通 Markdown 中指向本地 `.md`、`.canvas`、`.base` 的行内链接及引用式定义也纳入检查。检查器只在所选库内定位目标，不访问外部网址或库外文件。归档原件自带的相对链接可能依赖原来的目录。发现这类问题时保留原件，使用同一版本的检查器对照库外恢复点，区分原有缺链和本次新增缺链。知识账本若留有未完成的归并记录，先按[原方案续跑](../afr_agent/README.md#归并旧主题时遇到手改或中断)，再验收。

JSON 的 `existing_link_issues` 记录在同一文件、同一链接上沿用的缺链，`new_link_issues` 记录此次才出现的缺链，`resolved_link_issues` 记录仍在库内且缺链已消失的历史页面。未提供基线时，当前缺链均计入 `new_link_issues`。有结构检查失败或新的缺链时退出码为 1。

检查前应停止写入。若 `checks_failed` 报告 `.afr-write-` 开头的未完成写入，请先在库外保存完整副本。该文件可能包含交换时刚保存的手改，尤其是在另一个编辑器也同时写入、进程异常退出或无法回换时。请在隔离副本逐项比对当前页面和未完成写入，保留手写内容并确认归属。检查程序只报告位置，不自动清理或选择其一。
