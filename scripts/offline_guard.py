"""仅由 check_local.py 复制到临时测试目录。防止模拟遗漏时误启供应商或联网。"""
from pathlib import Path
import os
import sys


def install():
    root = Path(__file__).resolve().parent
    allowed = {Path(sys.executable).resolve(), Path("/bin/sleep").resolve()}
    fixture_root = root / "tmp"
    fakes = {"fake_agy", "fail_agy", "fake_net", "fake_crash"}

    def guard(event, args):
        if event == "subprocess.Popen":
            # 公开仓门禁的负例在临时库创建提交，只准使用本地子命令。
            if (args[0] == "git" and len(args[1]) > 1 and args[1][1] in {
                    "init", "config", "add", "commit", "ls-tree", "ls-files", "cat-file", "rev-parse",
                    "rev-list", "show"} and Path(args[2] or ".").resolve().is_relative_to(fixture_root)):
                return
            path = Path(os.fsdecode(args[0]))
            if path.is_absolute():
                executable = path.resolve()
                if executable in allowed or (
                    executable.is_relative_to(fixture_root)
                    and (executable.name in fakes or executable.name.startswith("fake-agy-"))
                ):
                    return
        elif event in ("socket.connect", "socket.bind", "socket.getaddrinfo"):
            address = args[0] if event == "socket.getaddrinfo" else args[1]
            host = address[0] if isinstance(address, tuple) else address
            if host in ("localhost", "127.0.0.1", "::1"):
                return
        elif event not in ("os.system", "os.posix_spawn", "os.exec"):
            return
        # 不记录命令行、路径、地址和原文。调用方吞掉异常也会让测试入口报错。
        with (root / "blocked").open("a", encoding="utf-8") as out:
            print(event, file=out)
        raise PermissionError(f"AFR 离线验收阻止了未模拟的操作 ({event})")

    sys.addaudithook(guard)
    sys._afr_offline_guard = True


if __name__ == "sitecustomize":
    install()
