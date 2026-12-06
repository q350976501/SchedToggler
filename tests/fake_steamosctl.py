# -*- coding: utf-8 -*-
"""测试替身：假的 steamosctl。

行为由环境变量控制：
  FAKE_STATE_FILE   保存"当前调度器"的文件路径（必填）
  FAKE_ROOT=1       调用方拥有 root 权限（只有这时才允许 set-cpu-scheduler）
  FAKE_UNSUPPORTED=1 模拟老系统：不认识 cpu-scheduler 子命令
  FAKE_REQUIRE_DBUS=1 模拟 steamosctl 的 Connection::session()：必须能连上用户会话总线
"""
import os
import sys

VALID = ("none", "lavd")


def main() -> int:
    args = sys.argv[1:]

    if os.environ.get("FAKE_REQUIRE_DBUS") == "1":
        addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        path = addr.split("unix:path=", 1)[1].split(",", 1)[0] if addr.startswith("unix:path=") else ""
        if not path or not os.path.exists(path):
            print(
                "Error: I/O error: No such file or directory (os error 2)\n"
                "Caused by:\n    No such file or directory (os error 2)",
                file=sys.stderr,
            )
            return 1

    if os.environ.get("FAKE_UNSUPPORTED") == "1":
        print("error: unrecognized subcommand '%s'" % (args[0] if args else ""), file=sys.stderr)
        return 2

    if not args:
        return 1

    state_file = os.environ["FAKE_STATE_FILE"]
    with open(state_file, "r", encoding="utf-8") as f:
        current = f.read().strip()

    cmd, rest = args[0], args[1:]
    if cmd == "get-cpu-scheduler":
        print(current)
    elif cmd == "get-available-cpu-schedulers":
        print("none lavd")
    elif cmd == "set-cpu-scheduler":
        if os.environ.get("FAKE_ROOT") != "1":
            print("error: setting the cpu scheduler requires root", file=sys.stderr)
            return 1
        if len(rest) != 1 or rest[0] not in VALID:
            print(
                "error: invalid value '%s' for '<scheduler>'\n  [possible values: none, lavd]"
                % " ".join(rest),
                file=sys.stderr,
            )
            return 2
        with open(state_file, "w", encoding="utf-8") as f:
            f.write(rest[0])
    else:
        print("error: unrecognized subcommand '%s'" % cmd, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
