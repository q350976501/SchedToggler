# -*- coding: utf-8 -*-
"""把插件打包成可通过 Decky「从 Zip 安装」安装的压缩包。

Decky Loader 从 zip 安装时的硬性要求（见 decky-loader backend/decky_loader/browser.py）：
zip 里必须恰好有一个"一层目录下的 plugin.json"，即结构为  SchedToggler/plugin.json。
如果把文件平铺在 zip 根目录，会报 "No plugin.json found in plugin ZIP"。

运行前请先 npm run build 生成 dist/index.js。

用法：python tools/package.py [输出路径]
"""
import json
import os
import sys
import zipfile

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDER = "SchedToggler"  # zip 内的顶层目录名
DEFAULT_OUTPUT = os.path.join(os.path.dirname(PLUGIN_DIR), f"{FOLDER}.zip")

# 运行插件所需的全部文件（源码、node_modules、tests、sourcemap 都不需要）
PAYLOAD = ("plugin.json", "package.json", "main.py", os.path.join("dist", "index.js"), "README.md")


def package(output: str) -> str:
    # 打包前按 loader 的方式校验一遍，避免装到机器上才发现问题
    with open(os.path.join(PLUGIN_DIR, "plugin.json"), "r", encoding="utf-8") as f:
        manifest = json.load(f)
    for key in ("name", "author", "flags"):
        if key not in manifest:
            raise SystemExit(f"plugin.json 缺少必填字段 {key!r}，loader 加载时会直接报错")
    if manifest.get("api_version", 0) < 1:
        raise SystemExit("plugin.json 的 api_version 必须 >= 1，否则 loader 会用旧方式调用后端方法")

    missing = [p for p in PAYLOAD if not os.path.isfile(os.path.join(PLUGIN_DIR, p))]
    if missing:
        raise SystemExit("缺少文件：" + ", ".join(missing) + "\n（dist/index.js 需要先执行 npm run build 生成）")

    os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in PAYLOAD:
            zf.write(os.path.join(PLUGIN_DIR, rel), f"{FOLDER}/{rel}")

    # 复刻 loader 的检查：恰好一个 count("/") == 1 的 plugin.json
    with zipfile.ZipFile(output) as zf:
        names = zf.namelist()
        found = [n for n in names if n.endswith("/plugin.json") and n.count("/") == 1]
        if len(found) != 1:
            raise SystemExit(f"zip 结构不符合 Decky 要求：{names}")

    return output


if __name__ == "__main__":
    target = package(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_OUTPUT)
    size = os.path.getsize(target)
    print(f"已生成 {target}（{size / 1024:.1f} KB）")
    with zipfile.ZipFile(target) as zf:
        for info in zf.infolist():
            print(f"  {info.file_size:>8}  {info.filename}")
