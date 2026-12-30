#!/usr/bin/env python3
"""安装或更新 macOS 后台无界面 AFR 自动监听服务（LaunchAgent）。

投放文件进入研报目录后由系统后台自动触发研读、独立校读、Obsidian 发布与知识总结，
无需打开 Antigravity 桌面应用或终端窗口。支持全 Antigravity、全 Codex 或分角色混搭。
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from afr_agent import antigravity, intake, runtime, semantic  # noqa: E402
from afr_agent.library import RequestError  # noqa: E402


DEFAULT_LABEL = "local.afr.agent.workflow"
_VALID_LABEL = re.compile(r"[A-Za-z0-9._-]{3,120}")
_CODEX_APP_BIN = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")


def _detect_codex_bin(explicit=None):
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None
    found = shutil.which("codex")
    if found:
        return Path(found).resolve()
    if _CODEX_APP_BIN.is_file() and os.access(_CODEX_APP_BIN, os.X_OK):
        return _CODEX_APP_BIN
    return None


def _detect_antigravity_bin(explicit=None):
    if explicit:
        return antigravity._validate_executable(str(Path(explicit).expanduser()))
    return antigravity.executable()


def _atomic_write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        temp.chmod(mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def build_plan(args):
    """运行前置核验并生成 LaunchAgent plist 方案；不修改系统状态。"""
    errors = []
    warnings = []

    if not _VALID_LABEL.fullmatch(args.label):
        errors.append("invalid_label: 服务标识仅支持字母、数字、点号、下划线和连字符")

    # 保留虚拟环境 bin/python 的符号链接路径，避免 resolve() 跳回基础解释器导致跳过 pyvenv.cfg / site-packages。
    python_bin = Path(args.python).expanduser()
    if not python_bin.is_absolute():
        python_bin = Path.cwd() / python_bin
    python_bin = Path(os.path.normpath(str(python_bin)))
    if not python_bin.is_file() or not os.access(python_bin, os.X_OK):
        errors.append(f"python_unavailable: 找不到可执行的 Python 解释器：{python_bin}")

    workdir = Path(args.workdir).expanduser().resolve()
    if not (workdir / "afr_agent").is_dir():
        errors.append(f"invalid_workdir: 工作目录下缺少 afr_agent 包：{workdir}")

    inbox = Path(args.inbox).expanduser().resolve()
    vault = Path(args.vault).expanduser().resolve()
    if not inbox.is_dir():
        errors.append(f"inbox_missing: 研报投放目录不存在：{inbox}")
    if not vault.is_dir():
        errors.append(f"vault_missing: Obsidian 知识库目录不存在：{vault}")
    if inbox.is_dir() and vault.is_dir():
        try:
            intake.check_intake_roots(vault, inbox)
        except RequestError as exc:
            errors.append(f"invalid_roots: 投放目录与知识库目录重叠或无效（{exc}）")

    rt_config = None
    model_config_path = Path(args.model_config).expanduser().resolve() if args.model_config else None
    try:
        rt_config = runtime.load(
            model_config_path,
            runtime=args.runtime,
            model=args.model,
            effort=args.effort,
            vault=vault if vault.is_dir() else None,
            inbox=inbox if inbox.is_dir() else None,
        )
    except RequestError as exc:
        errors.append(
            f"invalid_model_config: 模型路由配置校验失败（{exc}）。请确认配置文件在投放目录和知识库之外且权限为 0600。"
        )

    required_destinations = rt_config.required_destinations() if rt_config else frozenset()

    approvals_path = Path(args.approvals).expanduser().resolve() if args.approvals else None
    if approvals_path is not None:
        for root in (vault, inbox):
            if root.is_dir() and (
                approvals_path.is_relative_to(root) or Path(args.approvals).expanduser().absolute().is_relative_to(root)
            ):
                errors.append("invalid_approval_path: 许可文件不能放在投放目录或知识库目录内")
                break
        if not approvals_path.is_file():
            errors.append(f"approvals_missing: 找不到许可文件：{approvals_path}")
        else:
            try:
                raw_policy = intake.private_json(approvals_path, 1024 * 1024)
            except (OSError, ValueError):
                errors.append(f"approvals_not_private: 许可文件须为属主独享（chmod 600）的合法 JSON：{approvals_path}")
            else:
                if rt_config is not None:
                    policy = semantic.read_approval_policy(approvals_path, destination=required_destinations)
                    if not policy:
                        needed = "、".join(sorted(required_destinations))
                        errors.append(
                            f"approvals_destination_mismatch: 许可文件未授权当前运行时所需的全部目的地（需要：{needed}）。"
                            "请在许可文件中使用 destination 或 destinations 显式授权。"
                        )
                    elif args.new_articles and raw_policy.get("allow_new_articles") is not True:
                        warnings.append(
                            "approvals_allow_new_articles_false: 已启用 --new-articles，但许可文件未设置 allow_new_articles=true，"
                            "新投放文件仅按 sha256 白名单放行。"
                        )
    elif args.new_articles:
        errors.append("approval_path_required: 启用 --new-articles 时必须同时提供 --approvals 许可文件")

    if args.new_articles and vault.is_dir():
        baseline_file = vault / ".afr/automatic-baseline.json"
        if not baseline_file.is_file():
            warnings.append(
                f"baseline_missing: 尚未初始化新投放基线（{baseline_file}）。"
                "启用前请先执行 python -m afr_agent seed-baseline --vault ... --inbox ..."
            )

    legacy_db = Path(args.legacy_db).expanduser().resolve() if args.legacy_db else None
    if legacy_db is not None and not legacy_db.is_file():
        errors.append(f"legacy_db_missing: 指定的旧库文件不存在：{legacy_db}")

    agy_bin = None
    codex_bin = None
    headless_models = {}
    if "Google Antigravity" in required_destinations:
        agy_bin = _detect_antigravity_bin(args.antigravity_bin)
        if agy_bin is None:
            errors.append(
                "antigravity_unavailable: 未找到可用的本机 Antigravity CLI（agy）。"
                "请确认已安装并通过 --antigravity-bin 或 AFR_ANTIGRAVITY_EXECUTABLE 指定路径。"
            )
        elif not args.skip_live_probe:
            previous_env = os.environ.get("AFR_ANTIGRAVITY_EXECUTABLE")
            try:
                os.environ["AFR_ANTIGRAVITY_EXECUTABLE"] = str(agy_bin)
                headless_models = antigravity.available_models(refresh=True)
            finally:
                if previous_env is None:
                    os.environ.pop("AFR_ANTIGRAVITY_EXECUTABLE", None)
                else:
                    os.environ["AFR_ANTIGRAVITY_EXECUTABLE"] = previous_env
            if not headless_models:
                errors.append(
                    "antigravity_authentication: 本机 Antigravity CLI 后台无界面探测未返回可用模型，"
                    "请先在终端运行 agy login 或在 Antigravity 中完成登录授权后重试。"
                )

    if "OpenAI Codex" in required_destinations:
        codex_bin = _detect_codex_bin(args.codex_bin)
        if codex_bin is None:
            errors.append(
                "codex_unavailable: 未找到可用的本机 Codex CLI（codex）。"
                "请确认已安装或通过 --codex-bin 指定路径。"
            )

    program_args = [
        str(python_bin), "-B", "-m", "afr_agent", "watch",
        "--inbox", str(inbox),
        "--vault", str(vault),
        "--settle-seconds", str(args.settle_seconds),
        "--interval", str(args.interval),
    ]
    if args.summary:
        program_args.append("--summary")
    if not 0 <= args.settle_seconds <= 3600 or not 0.2 <= args.interval <= 3600:
        errors.append("invalid_watch_timing: 写稳等待须为 0–3600 秒，轮询间隔须为 0.2–3600 秒")
    if args.intake_batch_size is not None:
        if 1 <= args.intake_batch_size <= 256:
            program_args.extend(["--intake-batch-size", str(args.intake_batch_size)])
        else:
            errors.append("invalid_batch_size: 每轮收录上限须为 1–256")
    if args.new_articles:
        program_args.append("--new-articles")
    if approvals_path is not None:
        program_args.extend(["--approvals", str(approvals_path)])
    if legacy_db is not None:
        program_args.extend(["--legacy-db", str(legacy_db)])
    if args.rename_generic:
        program_args.append("--rename-generic")
    if args.interpret:
        program_args.append("--interpret")
    if args.knowledge_mode:
        program_args.extend(["--knowledge-mode", args.knowledge_mode])
    if getattr(args, "workers", None) is not None:
        if not 1 <= args.workers <= 12:
            errors.append("invalid_workers: --workers 必须在 1 到 12 之间")
        else:
            program_args.extend(["--workers", str(args.workers)])
    if getattr(args, "knowledge_workers", None) is not None:
        if not 1 <= args.knowledge_workers <= 4:
            errors.append("invalid_knowledge_workers: --knowledge-workers 必须在 1 到 4 之间")
        else:
            program_args.extend(["--knowledge-workers", str(args.knowledge_workers)])
    if model_config_path is not None:
        program_args.extend(["--model-config", str(model_config_path)])
    if args.runtime:
        program_args.extend(["--runtime", args.runtime])
    if args.model:
        program_args.extend(["--model", args.model])
    if args.effort:
        program_args.extend(["--effort", args.effort])

    home = Path.home()
    path_entries = []
    for candidate in (
        codex_bin.parent if codex_bin else None,
        agy_bin.parent if agy_bin else None,
        home / ".local/bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path("/usr/bin"),
        Path("/bin"),
        Path("/usr/sbin"),
        Path("/sbin"),
    ):
        if candidate is not None:
            text = str(candidate)
            if text not in path_entries:
                path_entries.append(text)

    env_vars = {
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "PATH": ":".join(path_entries),
        "PYTHONUTF8": "1",
    }
    if agy_bin is not None:
        env_vars["AFR_ANTIGRAVITY_EXECUTABLE"] = str(agy_bin)

    log_dir = (
        Path(args.log_dir).expanduser().resolve()
        if args.log_dir
        else home / "Library/Application Support/AFR" / args.label
    )
    plist_path = (
        Path(args.plist_path).expanduser().resolve()
        if args.plist_path
        else home / "Library/LaunchAgents" / f"{args.label}.plist"
    )
    plist_spec = {
        "Label": args.label,
        "ProgramArguments": program_args,
        "WorkingDirectory": str(workdir),
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "Umask": 63,
        "StandardOutPath": str(log_dir / "watch.log"),
        "StandardErrorPath": str(log_dir / "watch.err"),
    }

    return {
        "ok": not errors,
        "label": args.label,
        "plist_path": str(plist_path),
        "log_dir": str(log_dir),
        "runtime": rt_config.to_dict() if rt_config else None,
        "executables": {
            "python": str(python_bin),
            "antigravity": str(agy_bin) if agy_bin else None,
            "codex": str(codex_bin) if codex_bin else None,
        },
        "headless_antigravity_models": sorted(headless_models),
        "errors": errors,
        "warnings": warnings,
        "plist": plist_spec,
    }


def apply_plan(plan):
    if sys.platform != "darwin":
        raise SystemExit("LaunchAgent 自动安装仅支持 macOS。")
    if not plan["ok"]:
        raise SystemExit("前置检查未通过，未修改系统服务：\n- " + "\n- ".join(plan["errors"]))
    plist_path = Path(plan["plist_path"])
    log_dir = Path(plan["log_dir"])
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.chmod(0o700)
    plist_path.parent.mkdir(parents=True, exist_ok=True)

    backup_path = None
    data = plistlib.dumps(plan["plist"])
    if plist_path.exists():
        previous = plist_path.read_bytes()
        if previous != data:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_path = plist_path.with_name(f"{plist_path.name}.backup-{stamp}-{uuid4().hex[:6]}")
            _atomic_write(backup_path, previous, mode=0o600)
    _atomic_write(plist_path, data, mode=0o600)

    uid = os.getuid()
    domain = f"gui/{uid}"
    service = f"{domain}/{plan['label']}"
    subprocess.run(["/bin/launchctl", "bootout", service], capture_output=True, text=True, check=False)
    for _ in range(12):
        unloaded = subprocess.run(["/bin/launchctl", "print", service], capture_output=True, text=True, check=False)
        if unloaded.returncode != 0:
            break
        time.sleep(0.4)
    boot = subprocess.run(
        ["/bin/launchctl", "bootstrap", domain, str(plist_path)],
        capture_output=True, text=True, check=False,
    )
    if boot.returncode != 0:
        raise SystemExit(f"launchctl bootstrap 失败：{boot.stderr.strip() or boot.stdout.strip()}")
    subprocess.run(["/bin/launchctl", "kickstart", "-k", service], capture_output=True, text=True, check=False)
    check = subprocess.run(["/bin/launchctl", "print", service], capture_output=True, text=True, check=False)
    return {
        "applied": True,
        "plist_path": str(plist_path),
        "backup_path": str(backup_path) if backup_path else None,
        "service": service,
        "launchctl_ok": check.returncode == 0,
    }


def uninstall_service(label, plist_path=None):
    if sys.platform != "darwin":
        raise SystemExit("LaunchAgent 卸载仅支持 macOS。")
    target = Path(plist_path).expanduser().resolve() if plist_path else Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    service = f"gui/{os.getuid()}/{label}"
    subprocess.run(["/bin/launchctl", "bootout", service], capture_output=True, text=True, check=False)
    backup_path = None
    if target.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = target.with_name(f"{target.name}.disabled-{stamp}-{uuid4().hex[:6]}")
        os.replace(target, backup_path)
    return {"uninstalled": True, "service": service, "backup_path": str(backup_path) if backup_path else None}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="仅做前置核验并输出 LaunchAgent 配置方案（不改系统）")
    mode.add_argument("--apply", action="store_true", help="通过核验后原子写入 plist 并启动后台 LaunchAgent 服务")
    mode.add_argument("--uninstall", action="store_true", help="停止后台 LaunchAgent 并将 plist 移入备份")

    parser.add_argument("--label", default=DEFAULT_LABEL, help=f"LaunchAgent 标识（默认 {DEFAULT_LABEL}）")
    parser.add_argument("--plist-path", type=Path, default=None, help="自定义 plist 输出路径（可选）")
    parser.add_argument("--log-dir", type=Path, default=None, help="日志目录（默认 ~/Library/Application Support/AFR/<label>）")
    parser.add_argument("--python", type=Path, default=Path(sys.executable), help="运行 afr_agent 的 Python 路径")
    parser.add_argument("--workdir", type=Path, default=REPO_ROOT, help="包含 afr_agent 包的仓库根目录")
    parser.add_argument("--inbox", type=Path, help="自动监听的研报投放目录")
    parser.add_argument("--vault", type=Path, help="本机 Obsidian 库目录")
    parser.add_argument("--approvals", type=Path, help="属主独享（0600）的出站许可文件")
    parser.add_argument("--legacy-db", type=Path, default=None, help="可选旧解析库 sqlite 路径")
    parser.add_argument("--runtime", choices=runtime.RUNTIMES, default=None, help="默认运行时：codex 或 antigravity")
    parser.add_argument("--model", default=None, help="覆盖默认运行时的模型名称")
    parser.add_argument("--effort", default=None, help="覆盖默认运行时的思考强度")
    parser.add_argument("--model-config", type=Path, default=None, help="属主独享（0600）的多运行时模型路由配置 JSON")
    parser.add_argument("--antigravity-bin", type=Path, default=None, help="显式指定 agy 可执行文件路径")
    parser.add_argument("--codex-bin", type=Path, default=None, help="显式指定 codex 可执行文件路径")
    parser.add_argument("--new-articles", action="store_true", help="按新投放基线自动授权新放入的研报")
    parser.add_argument("--rename-generic", action="store_true", help="按原件修改日期自动为未命名研报补名")
    parser.add_argument("--interpret", action="store_true", help="使用整理论述模式（默认保留完整固定原文）")
    parser.add_argument("--knowledge-mode", choices=("curator", "batch"), default="curator",
                        help="知识总结模式：curator（默认，工具驱动增量策展+差量校读）或 batch（旧批量模式）")
    parser.add_argument("--workers", type=int, default=None,
                        help="单篇研读并发工人数（默认 2，范围 1–12；大批量投放推荐 4–6）")
    parser.add_argument("--knowledge-workers", type=int, default=None,
                        help="知识策展并行泳道数（仅 curator 模式生效，默认 1，范围 1–4；大批量投放推荐 2–3）")
    parser.add_argument("--settle-seconds", type=float, default=2, help="文件写稳等待秒数")
    parser.add_argument("--interval", type=float, default=3, help="后台轮询间隔秒数")
    parser.add_argument("--intake-batch-size", type=int, help="连续监听每轮最多收录的新版本数（1–256）")
    logs = parser.add_mutually_exclusive_group()
    logs.add_argument("--summary", action="store_true", default=True, help="服务默认只记录进度数量和错误代码")
    logs.add_argument("--full-status", action="store_false", dest="summary",
                      help="在本机日志记录完整队列，包含文章路径，大批投放时日志较大")
    parser.add_argument("--skip-live-probe", action="store_true", help="跳过实时 agy models 探测（仅供离线规划/测试）")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.uninstall:
        result = uninstall_service(args.label, args.plist_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if not args.inbox or not args.vault:
        raise SystemExit("--plan 和 --apply 必须指定 --inbox 和 --vault")
    plan = build_plan(args)
    if args.plan:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0 if plan["ok"] else 2
    applied = apply_plan(plan)
    print(json.dumps({**plan, **applied}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
