# -*- coding: utf-8 -*-
"""测试替身：假的 `sudo -n`。

  FAKE_SUDO_OK=1   等价于配好了免密 sudoers，原样执行后面的命令并提升为"root"
  否则              像真 sudo 一样立刻报 "a password is required" 并以非零退出（不会卡住）
"""
import os
import subprocess
import sys


def main() -> int:
    args = sys.argv[1:]
    if args[:1] != ["-n"]:
        print("fake sudo: only -n is supported", file=sys.stderr)
        return 2
    if os.environ.get("FAKE_SUDO_OK") != "1":
        print("sudo: a password is required", file=sys.stderr)
        return 1
    env = dict(os.environ, FAKE_ROOT="1")
    return subprocess.run(args[1:], env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
