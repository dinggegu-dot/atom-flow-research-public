#!/usr/bin/env python3
"""一条命令验收源码、合成资料库与内部链接，可选完整的监听故障恢复试验。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


REPO = Path(__file__).resolve().parents[1]


def _environment(root):
    for name in ("tmp", "home", "bin"):
        (root / name).mkdir(mode=0o700)
    # 不继承登录环境中的 CLI、供应商配置、个人词典或真实库路径。
    (root / "bin/python3").symlink_to(sys.executable)
    shutil.copyfile(REPO / "scripts/offline_guard.py", root / "sitecustomize.py")
    return {
        "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
        "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1", "PATH": os.pathsep.join((str(root / "bin"), os.defpath)),
        # 适配器也会从系统帐户目录寻找程序。显式传入无效路径，禁止自动发现真实 CLI。
        "AFR_ANTIGRAVITY_EXECUTABLE": "disabled-in-test",
        "AFR_SHARED_TAXONOMY_PATH": str(root / "taxonomy.json"),
        "AFR_FINANCE_DATA_DIR": str(root / "finance"),
    }


def _run(root, env, *args, report=False):
    process = subprocess.run([sys.executable, "-B", *args], cwd=REPO, env=env,
                             stdout=subprocess.PIPE if report else None, text=True)
    if (root / "blocked").exists():
        kinds = sorted(set((root / "blocked").read_text().splitlines()))
        raise SystemExit("出现未模拟的外部操作，验收未通过 " + ", ".join(kinds))
    if process.returncode:
        if report:
            print(process.stdout, file=sys.stderr)
        raise SystemExit(process.returncode)
    if report:
        return json.loads(process.stdout)


def _vault(root, env, script, topics, events):
    output = root / script
    _run(root, env, f"scripts/{script}.py", "--output", output, report=True)
    vault = output / "vault"
    result = _run(root, env, "scripts/check_vault_release.py", "--vault", vault,
                  "--expected-topics", str(topics), "--expected-events", str(events), report=True)
    for name in ("checks_failed", "existing_link_issues", "new_link_issues"):
        if result[name]:
            raise SystemExit(f"{script} 未通过 {name}")
    print(f"{script} 通过，{topics} 个母题，{events} 条事件，无死链和断锚。", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="增加六种格式与持续监听的验收，模型回执由测试模拟，需 python-pptx 构建样例")
    parser.add_argument("--history", help="追加检查指定 Git 提交区间的内容和提交说明")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        raise SystemExit("请使用 Python 3.11 或更高版本")
    with TemporaryDirectory(prefix="afr-check-") as directory:
        root = Path(directory).resolve()
        env = _environment(root)
        _run(root, env, "-c", "import sys; sys.exit(0 if getattr(sys, '_afr_offline_guard', False) else 1)")
        _run(root, env, "-m", "unittest", "discover", "-s", "afr_agent/tests", "-p", "test_*.py")
        _vault(root, env, "make_synthetic_vault", 5, 6)
        if args.live:
            quality = _run(root, env, "scripts/check_materials.py", report=True)["current"]
            count = sum(len(values) for values in quality["results"].values())
            print(f"check_materials 通过，{quality['collected']} 种格式，{count} 项已知样例。", flush=True)
            _vault(root, env, "verify_live_watch", 4, 5)
    # 公开仓检查单独运行，保留维护者显式配置的本机隐私规则。
    command = [sys.executable, "-B", "scripts/check_repository.py"]
    if args.history:
        command.extend(["--history", args.history])
    return subprocess.run(command, cwd=REPO).returncode


if __name__ == "__main__":
    raise SystemExit(main())
