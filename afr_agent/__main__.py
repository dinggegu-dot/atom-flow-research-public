import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import sqlite3
import time

from . import library


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise library.RequestError("invalid_request")


def main():
    parser = Parser(prog="afr_agent")
    parser.add_argument("--version", action="version", version="afr_agent 1")
    actions = parser.add_subparsers(dest="action", required=True)
    search = actions.add_parser("search")
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--scope", choices=("all","article","topic","source","note"), default="all")
    read = actions.add_parser("read")
    read.add_argument("--ref", required=True)
    read.add_argument("--revision", required=True)
    scan = actions.add_parser("scan")
    scan.add_argument("--inbox", type=Path, required=True)
    scan.add_argument("--legacy-db", type=Path)
    scan.add_argument("--settle-seconds", type=float, default=0)
    evidence = actions.add_parser("evidence")
    publish = actions.add_parser("publish")
    process = actions.add_parser("process")
    process.add_argument("--approvals", type=Path)
    process.add_argument("--preserve-original", action="store_true", help="按独立审核的主题组织完整固定原文")
    process.add_argument("--draft", help="校读指定的本地草稿摘要")
    for cmd in (evidence, publish, process):
        cmd.add_argument("--sha256", required=True)
    publish.add_argument("--plan", type=Path, required=True)
    watch = actions.add_parser("watch", help="收录文件并按所选运行时（Codex 或 Antigravity）处理许可版本")
    watch.add_argument("--inbox", type=Path, required=True)
    watch.add_argument("--approvals", type=Path)
    watch.add_argument("--legacy-db", type=Path)
    watch.add_argument("--settle-seconds", type=float, default=2)
    watch.add_argument("--interval", type=float, default=3)
    watch.add_argument("--intake-batch-size", type=int, default=256,
                       help="连续监听每轮最多收录的新版本数（1–256，默认 256）。首批最多 8 篇，单次模式不限。")
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--summary", action="store_true", help="仅输出队列数量、错误代码和知识批次概况")
    watch.add_argument("--new-articles", action="store_true", help="按首次启用后的新投放自动授权")
    watch.add_argument("--auto-rebind-device", action="store_true",
                       help="macOS 重启导致 APFS 设备号顺延时，若规范路径与目录 inode 未变则自动安全重绑基线")
    watch.add_argument("--rename-generic", action="store_true", help="按原件修改日期为投放目录的未命名研报补名")
    watch.add_argument("--knowledge-mode", choices=("curator", "batch"), default="curator",
                       help="知识总结调度模式：curator（默认，工具驱动增量策展+差量校读）或 batch（旧批量模式）")
    watch.add_argument("--workers", type=int, default=None,
                       help="并发处理的文章数量（默认 2，范围 1–12）")
    watch.add_argument("--knowledge-workers", type=int, default=None,
                       help="知识策展并行泳道数（仅 curator 模式生效，默认 1，范围 1–4）")
    curate = actions.add_parser("curate", help="对 1–3 篇已签发文章手动执行工具驱动增量知识策展")
    curate.add_argument("--sha256", action="append", required=True, help="已签发文章的原件 SHA-256（可重复，最多 3 篇）")
    curate.add_argument("--approvals", type=Path)
    desk = actions.add_parser("workbench", help="只在本机环回地址提供阅读台，默认无模型调用")
    desk.add_argument("--port", type=int, default=18765)
    sync = actions.add_parser("columns-sync", help="根据已审账本增量编排五栏")
    sync.add_argument("--revise", action="store_true", help="按供应商许可尝试局部修订，默认仅在本机挂接")
    sync.add_argument("--export-markdown", type=Path, help="同步后向库外空目录写出六份 Markdown")
    load_book = actions.add_parser("columns-import", help="将本机 v2 资料包作为首版导入")
    load_book.add_argument("--bundle", type=Path, required=True)
    for cmd in (sync, load_book):
        cmd.add_argument("--dry-run", action="store_true", help="只在内存中预演，零模型、零持久化")
    for cmd in (desk, sync):
        cmd.add_argument("--approvals", type=Path, help="0600 目的地许可文件，阅读台使用受限会话")
        cmd.add_argument("--allow-signed", action="store_true", help="配合许可文件允许已签发文章")
        cmd.add_argument("--new-articles", action="store_true", help="配合许可文件允许基线后的新文章")
    export = actions.add_parser("columns-export", help="向库外空目录导出五栏和总编刊")
    export.add_argument("--out", type=Path, required=True)
    snapshot = actions.add_parser("reality-import", help="只导入本地指标快照，不请求行情")
    snapshot.add_argument("--json", type=Path, required=True)
    for cmd in (process, watch, curate, sync, desk):
        cmd.add_argument("--runtime", choices=("codex", "antigravity"), default=None,
                         help="选择执行运行时（默认 codex；可选 antigravity）")
        cmd.add_argument("--model", default=None, help="覆盖默认运行时的模型名称")
        cmd.add_argument("--effort", default=None, help="覆盖默认运行时的思考强度（如 low/medium/high/xhigh/auto）")
        cmd.add_argument("--model-config", type=Path, default=None,
                         help="属主独享（0600）的模型路由 JSON，支持全 Antigravity、全 Codex 或分角色混搭")
    models_cmd = actions.add_parser("models", help="查看本机可用的 Codex 与 Antigravity 模型及后台无界面就绪状态")
    models_cmd.add_argument("--refresh", action="store_true", help="跳过缓存重新探测实时模型目录")
    baseline = actions.add_parser("seed-baseline", help="记录已有版本，禁止新投放自动授权覆盖历史资料")
    baseline.add_argument("--inbox", type=Path, required=True)
    baseline.add_argument("--legacy-root", type=Path, action="append", default=[])
    baseline.add_argument("--legacy-db", type=Path)
    rebind = actions.add_parser("rebind-baseline", help="原投放目录设备号变化后恢复自动授权基线")
    rebind.add_argument("--inbox", type=Path, required=True)
    rebind.add_argument("--old-device", type=int, required=True)
    rebind.add_argument("--new-device", type=int, required=True)
    watch.add_argument("--interpret", action="store_true", help="试用经独立校读的整理论述")
    status = actions.add_parser("status", help="只读查看收录、签发、索引和知识总结状态")
    status_format = status.add_mutually_exclusive_group()
    status_format.add_argument("--summary", action="store_true", help="只返回统计，不输出文章标题、路径或正文")
    status_format.add_argument("--attention", action="store_true", help="同时列出需要核对的原文、文章和知识批次")
    status.add_argument("--limit", type=int, help="待办每组返回 1–100 条，默认 10")
    status.add_argument("--offset", type=int, help="待办每组跳过的条数，默认 0")
    dashboard = actions.add_parser("dashboard", help="更新 Obsidian 阅读首页")
    views = actions.add_parser("refresh-views", help="从本机知识记录重绘知识白板和时间线")
    views.add_argument("--topic", action="append", help="仅重绘指定知识主题和相关导航，可重复")
    consolidate_cmd = actions.add_parser("consolidate", help="按归并蓝图无损收敛存量研究问题为产业链母题底座（anchor-tree-v1）")
    consolidate_cmd.add_argument("--plan", type=Path, required=True, help="归并蓝图 JSON 路径")
    consolidate_cmd.add_argument("--skip-outputs", action="store_true", help="跳过 FTS5 与出箱重建")
    outputs_cmd = actions.add_parser("refresh-outputs", help="增量刷新 FTS5 索引与产业/轮动/可核验主张四路出箱")
    retry = actions.add_parser("retry", help="重排待处理版本（支持后台监听运行时热重排、批量重排与定向手术修复）")
    retry.add_argument("--sha256", default=None, help="单个待重排文章的原件 SHA-256")
    retry.add_argument("--scope", default=None, help="单个待重排知识批次的 scope 标识")
    retry.add_argument("--all-failed", action="store_true", help="批量重排全部失败的文章与知识批次（默认保留需人工判断项）")
    retry.add_argument("--include-human", action="store_true", help="配合 --all-failed 一并重排需人工复核项")
    retry.add_argument("--targeted-repair", action="store_true", help="自动附带最近一轮校读 issues 提示进行定向修复")
    retry.add_argument("--no-knowledge", action="store_true", help="配合 --all-failed 仅重排文章，不重排知识批次")
    human_reviews = actions.add_parser("human-reviews", help="查看所有停在需人工确认状态的文章及具体校读问题")
    approve_human = actions.add_parser("approve-human", help="显式人工确认带风险徽章签发指定文章")
    approve_human.add_argument("--sha256", required=True, help="待人工确认签发文章的原件 SHA-256")
    approve_human.add_argument("--confirm", action="store_true", help="显式确认接受校读提示并签发")
    approve_human.add_argument("--note", default="", help="人工确认说明（写入审计回执与风险横幅）")
    adopt = actions.add_parser("adopt-candidate", help="采纳已校读的跨篇候选研究问题")
    adopt.add_argument("--batch", required=True)
    adopt.add_argument("--position", required=True, type=int)
    for cmd in (read, search, scan, evidence, publish, process, watch, curate, baseline, rebind, status,
                dashboard, views, consolidate_cmd, outputs_cmd, retry, human_reviews, approve_human, adopt,
                load_book, sync, export, snapshot, desk):
        cmd.add_argument("--vault", type=Path, required=True)
    try:
        args = parser.parse_args()
        if args.action == "models":
            from . import runtime
            data = runtime.catalog(refresh=args.refresh)
            result = {**data, "version": 1, "ok": True}
            print(json.dumps(result, ensure_ascii=False))
            return 0
        vault = args.vault.expanduser().resolve()
        if args.action in ("workbench", "columns-sync"):
            from . import columns, runtime, workbench
            if (args.allow_signed or args.new_articles or getattr(args, "revise", False)) and not args.approvals:
                raise library.RequestError("approvals_required")
            config = runtime.load(args.model_config, runtime=args.runtime, model=args.model,
                                  effort=args.effort, vault=vault) if args.approvals else None
            options = dict(allow_new=args.new_articles, allow_signed=args.allow_signed, runtime_config=config)
            approval_file = args.approvals.expanduser() if args.approvals else None
            if args.action == "workbench":
                workbench.serve(vault, args.port, approvals=approval_file, **options)
                return 0
            if args.dry_run and (args.revise or args.export_markdown):
                raise library.RequestError("incompatible_dry_run")
            data = columns.sync_columns(vault, approval_file if args.revise else None, dry_run=args.dry_run, **options)
            if args.export_markdown:
                data.update(columns.export_markdown(vault, args.export_markdown.expanduser()))
        elif args.action == "columns-import":
            from . import columns
            data = columns.import_bundle(vault, args.bundle.expanduser(), dry_run=args.dry_run)
        elif args.action == "columns-export":
            from . import columns
            data = columns.export_markdown(vault, args.out.expanduser())
        elif args.action == "reality-import":
            from . import reality
            data = reality.import_snapshot(vault, args.json.expanduser())
        elif args.action == "search":
            data = library.search(vault, args.query, args.limit, args.scope)
        elif args.action == "scan":
            from .intake import scan as collect
            data = collect(vault, args.inbox.expanduser().resolve(), args.legacy_db,args.settle_seconds)
        elif args.action == "evidence":
            from .presentation import evidence_for
            _, data = evidence_for(vault, args.sha256)
        elif args.action == "process":
            from . import runtime
            from .semantic import process as understand
            rt_config = runtime.load(
                args.model_config, runtime=args.runtime, model=args.model, effort=args.effort, vault=vault,
            )
            data = understand(
                vault, args.sha256, args.approvals, draft_sha=args.draft,
                preserve_original=args.preserve_original,
                runtime_config=None if rt_config.is_default_codex() else rt_config,
            )
        elif args.action == "curate":
            from . import curator, runtime
            rt_config = runtime.load(
                args.model_config, runtime=args.runtime, model=args.model, effort=args.effort, vault=vault,
            )
            data = curator.run(
                vault, args.sha256, args.approvals,
                runtime_config=None if rt_config.is_default_codex() else rt_config,
            )
        elif args.action == "publish":
            from .presentation import publish as save
            data = save(vault, args.sha256, json.loads(args.plan.read_text()))
        elif args.action == "seed-baseline":
            from .workflow import seed_baseline
            data = seed_baseline(vault, args.inbox.expanduser().resolve(),
                                 legacy_roots=[p.expanduser().resolve() for p in args.legacy_root],
                                 legacy_db=args.legacy_db.expanduser().resolve() if args.legacy_db else None)
        elif args.action == "rebind-baseline":
            from .workflow import rebind_baseline
            data = rebind_baseline(vault, args.inbox.expanduser().resolve(),
                                   old_device=args.old_device, new_device=args.new_device)
        elif args.action == "watch":
            from . import dashboard, domain_index, knowledge, runtime, workflow
            if not 0.2 <= args.interval <= 3600:
                raise library.RequestError("invalid_request")
            inbox = args.inbox.expanduser().resolve()
            rt_config = runtime.load(
                args.model_config, runtime=args.runtime, model=args.model, effort=args.effort,
                vault=vault, inbox=inbox,
            )
            cycle_runtime = None if rt_config.is_default_codex() else rt_config
            article_workers = workflow.resolve_article_workers(args.workers)
            knowledge_workers = workflow.resolve_knowledge_workers(args.knowledge_workers)
            legacy_db = args.legacy_db.expanduser().resolve() if args.legacy_db else None
            with workflow.watcher_lock(vault), (
                nullcontext(None) if args.once
                else workflow.WatchJobs(article_workers=article_workers, knowledge_workers=knowledge_workers,
                                        intake_batch_size=args.intake_batch_size)
            ) as jobs:
                if not args.new_articles and legacy_db is None:
                    workflow.check_intake_roots(vault, inbox)
                    domain_index.initialize_if_empty(vault)
                view_error = startup_clock = None
                try:
                    startup_clock = knowledge.refresh_on_startup(vault)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    view_error = str(exc) if isinstance(exc, library.RequestError) else "local_io_failed"
                home_cache = dashboard.DashboardCache()
                last = dashboard_state = None
                while True:
                    data = workflow.cycle(vault, inbox, args.approvals,
                                          settle_seconds=args.settle_seconds,
                                          preserve_original=not args.interpret,
                                          new_articles=args.new_articles, legacy_db=legacy_db,
                                          rename_generic=args.rename_generic, jobs=jobs, startup_clock=startup_clock,
                                          compact=args.summary,
                                          runtime_config=cycle_runtime,
                                          knowledge_mode=args.knowledge_mode,
                                          article_workers=article_workers,
                                          auto_rebind_device=args.auto_rebind_device)
                    if view_error:
                        data["knowledge_view_error"] = view_error
                    active = frozenset(row["sha256"] for row in jobs.articles.values()) if jobs else frozenset()
                    # 首页不展示本轮收录计数，归零不需要再刷新同一批文章。
                    # 两篇互换进度时计数可以完全一致，仍要将变化反映到首页。
                    revision = workflow.watch_inventory.database_files(vault, "workflow.sqlite") if args.summary else None
                    snapshot = ({k: v for k, v in data.items() if k not in ("collected", "settling", "renamed")},
                                active, revision)
                    try:
                        if snapshot != dashboard_state or home_cache.changed(vault, active):
                            dashboard.refresh_canvas(
                                vault,
                                active=active, cache=home_cache,
                                warning=data.get("warning"), pending_files=data.get("pending_files", 0),
                                previews_pending=data.get("previews_pending", 0),
                                circuit=data.get("circuit"),
                                unsupported=data.get("unsupported") or (),
                            )
                            dashboard_state = snapshot
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        # 目录或回执暂不可读时，下一轮重试首页，不能中断文章收录。
                        dashboard_state = None
                        data["dashboard_error"] = str(exc) if isinstance(exc, library.RequestError) else "local_io_failed"
                    if args.summary:
                        from .progress import watch_summary
                        data = watch_summary(data)
                    if args.once:
                        break
                    if data != last:
                        print(json.dumps({**data, "version": 1, "ok": True}, ensure_ascii=False), flush=True)
                        last = data
                    if data.get("warning"):
                        time.sleep(args.interval)
                    else:
                        jobs.wait(args.interval)
        elif args.action == "refresh-views":
            from .knowledge import refresh_views
            protected = refresh_views(vault, force=True, selected=args.topic)
            data = {"state": "no_knowledge" if protected is None else "protected" if protected else "refreshed",
                    "protected_paths": protected or []}
        elif args.action == "consolidate":
            from . import consolidate
            plan_data = json.loads(args.plan.expanduser().resolve().read_text(encoding="utf-8"))
            data = consolidate.run(vault, plan_data, rebuild_outputs=not args.skip_outputs)
            if data.get("state") == "protected":
                print(json.dumps(dict(data, version=1, ok=False, error="user_edit_conflict"), ensure_ascii=False))
                return 2
        elif args.action == "refresh-outputs":
            from . import fast_index, legacy_mcp
            legacy = legacy_mcp.load(vault)
            data = fast_index.refresh_all_outputs(vault, legacy_articles=legacy)
        elif args.action == "dashboard":
            from .dashboard import refresh_canvas
            data = refresh_canvas(vault)
        elif args.action == "status":
            if not args.attention and (args.limit is not None or args.offset is not None):
                raise library.RequestError("invalid_request")
            if args.summary or args.attention:
                from .progress import summary
                data = summary(vault, attention=args.attention, limit=10 if args.limit is None else args.limit,
                               offset=0 if args.offset is None else args.offset)
            else:
                from .workflow import status
                data = status(vault)
        elif args.action == "retry":
            from .workflow import retry as requeue
            data = requeue(
                vault,
                args.sha256,
                all_failed=args.all_failed,
                include_knowledge=not args.no_knowledge,
                include_human=args.include_human,
                scope=args.scope,
                targeted_repair=args.targeted_repair,
            )
        elif args.action == "human-reviews":
            from .workflow import list_human_reviews
            data = list_human_reviews(vault)
        elif args.action == "approve-human":
            from .workflow import approve_human as confirm_human
            data = confirm_human(vault, args.sha256, confirm=args.confirm, note=args.note)
        elif args.action == "adopt-candidate":
            from .reconcile import adopt_candidate
            data = adopt_candidate(vault, args.batch, args.position)
        else:
            data = library.read(vault, args.ref, args.revision)
        result = {**data, "version": 1, "ok": True}
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, ImportError, KeyError, TypeError, AttributeError) as exc:
        code = str(exc) if isinstance(exc, library.RequestError) else "io_error"
        result = dict(version=1, ok=False, error=code)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
