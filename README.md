# SchedToggler

> Decky Loader 插件：在 Steam Deck 的快捷菜单里一键切换 CPU 调度器（官方默认 ↔ LAVD）。
> 只调用 SteamOS 自带的 `steamosctl`，不改 swap、不动内核参数、不安装任何补丁。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Platform: SteamOS](https://img.shields.io/badge/platform-SteamOS%203.8%2B-blueviolet)](#前置要求)
[![Decky Loader](https://img.shields.io/badge/Decky-Loader-orange)](#安装)

## 功能

- **手动切换**：面板一个按钮，在「官方默认调度器」和「LAVD」之间即时切换。
- **自动切换（可选，默认关闭）**：启动 Proton 游戏时切到 LAVD，退出后恢复成切换前的调度器；原生 Linux 游戏不受影响。
- **通知开关**：所有结果可用 Steam 通知弹出，也可关掉只看面板。
- **干净**：不修改 swap、vm、内核参数，不依赖 CryoUtilities；只通过系统原生命令操作。

## 前置要求

| 要求 | 说明 |
|---|---|
| Decky Loader | 已安装并正常运行 |
| 较新的 SteamOS | 系统需自带 `steamosctl` 且支持 `set-cpu-scheduler`。桌面终端执行 `steamosctl get-available-cpu-schedulers`，输出包含 `lavd` 即可（LAVD 支持自 SteamOS 3.8 起） |
| root 权限 | **无需配置 sudoers**。`plugin.json` 声明了 `root` flag，Decky 会以 root 运行插件后端 |
| 用户会话总线 | `steamosctl` 内部连的是**用户会话总线**（`Connection::session()`），不是系统总线。插件会自动定位 `/run/user/<uid>/bus`，并以桌面用户身份执行命令 |
| 不要与 CryoUtilities 的 LAVD 调度同时启用 | 两边会互相覆盖 |

未拿到 root 时，插件会退化为 `sudo -n steamosctl …`：配了免密 sudo 就照常工作，没配则**立即**报「权限不足」，不会卡住等密码。

## 安装

### 方式一：从 Zip 安装（推荐）

1. 先按[下方步骤](#从源码打包)生成 `SchedToggler.zip`，或取用已构建好的发布包。
2. 把 zip 拷到 Deck 上（U 盘、网盘均可）。
3. 游戏模式按 `…` 打开快捷菜单 → Decky 插件列表 → 「从 Zip 安装 / Install Plugin from ZIP」。
4. 再按 `…` → Decky 图标 → **SchedToggler**。

> zip 内必须保留顶层文件夹（`SchedToggler/plugin.json`）。若把文件平铺在压缩包根目录，Decky 会报 `No plugin.json found in plugin ZIP`。

### 方式二：从源码打包

```bash
git clone https://github.com/q350976501/SchedToggler.git
cd SchedToggler
npm install
npm run build
python tools/package.py          # 生成 ../SchedToggler.zip
```

打包脚本会按 Decky Loader 的规则校验 zip 结构，缺少 `dist/index.js` 时会直接拒绝打包。

## 使用

**手动**：面板顶部显示当前调度器和系统支持的取值，按钮在「切换到 LAVD」与「恢复官方默认调度器」之间切换，结果用 Steam 通知提示（可在「提示」区关闭）。

**自动**：在「自动化（实验性）」区打开「Proton 游戏自动切换」。规则如下，手动操作始终优先：

| 场景 | 行为 |
|---|---|
| 启动 Proton 游戏，当前是官方默认 | 切到 LAVD，并记住切换前的值 |
| 启动原生 Linux 游戏 | 不处理 |
| 游戏退出 | 恢复成切换前的值 |
| 游戏运行中你手动切换 | 以你为准，退出游戏时不再恢复 |
| 游戏启动时已经是 LAVD | 不处理，退出后也保持 LAVD |
| 关闭自动开关、停用或卸载插件时正处于自动切换状态 | 立即恢复 |

**通知**：「提示」区的「Steam 通知」开关控制所有通知（手动切换、自动切换、失败提示）。默认开启，关闭后结果只在面板里显示；设置重启后保留。

## 故障排查

- **日志**：`/home/deck/homebrew/logs/SchedToggler/plugin.log`
- **手动恢复官方调度器**（桌面模式终端）：
  ```bash
  sudo steamosctl set-cpu-scheduler none
  ```
  注意恢复值是 `none`，不是 `default`。
- **面板显示「不可用」**：按提示原文处理。多半是 SteamOS 版本太旧，`steamosctl` 不带 `cpu-scheduler` 子命令。
- **`Error: I/O error: No such file or directory (os error 2)`**：`steamosctl` 连不上用户会话总线。从插件后端（root）直接调用它会丢掉桌面用户的总线环境变量。本版本已修复：自动找到 `/run/user/<uid>/bus`，并用 `sudo -u deck env DBUS_SESSION_BUS_ADDRESS=…` 执行。若仍出现，在桌面终端确认 `echo $DBUS_SESSION_BUS_ADDRESS` 与 `ls -l /run/user/1000/bus`，并确认 `systemctl --user status steamos-manager` 正常。
- **提示「权限不足」**：说明后端没拿到 root。确认 `plugin.json` 的 `flags` 含 `"root"` 后重装插件，或配置免密 sudo。

## 验证状态

| 项目 | 状态 |
|---|---|
| 前端类型检查、`@decky/rollup` 构建 | 通过 |
| 后端逻辑（24 个离线测试，使用假的 `steamosctl` / `sudo` / `/proc` / 会话总线） | 通过 |
| zip 结构、`plugin.json` 字段 | 按 Decky Loader 源码逐项核对 |
| 真机面板加载 | 已确认（用户截图），并据此修复了会话总线导致的读取失败 |
| **真机切换与自动切换** | **本版本待复测** |

真机上仍需复测的三点：

1. 会话总线修复后，面板能否正确读出调度器并成功切换。
2. `steamosctl get-cpu-scheduler` 的实际输出。代码按「一行一个名字、取值在 `get-available-cpu-schedulers` 列表里」解析，并做了容错。
3. Proton 检测依赖容器入口进程（`pressure-vessel-wrap` 或 `_v2-entry-point` 等）的环境变量 `STEAM_COMPAT_APP_ID` / `SteamAppId`。

## 开发

```
.
├── plugin.json          # 插件清单（flags、api_version）
├── package.json         # 版本号、"type": "module" 都从这里读
├── main.py              # 后端
├── src/index.tsx        # 前端面板
├── rollup.config.js     # 官方 @decky/rollup 配置
├── tests/               # 后端离线测试
└── tools/package.py     # 打包
```

```bash
npm install
npm run typecheck                        # tsc --noEmit
npm run build                            # 生成 dist/index.js
python -m unittest discover -s tests -v  # 后端测试
python tools/package.py                  # 生成 ../SchedToggler.zip
```

改了代码想更新到 Deck：把新的 `main.py` 和 `dist/index.js` 覆盖到
`/home/deck/homebrew/plugins/SchedToggler/`，然后在 Decky 设置里重载插件（或重启 Decky Loader）；或重新打包装一次。

### 写这个插件时踩到的 Decky 约定

以后改代码时别破坏这几条，它们出问题时都不会有明显的报错：

- 后端文件必须叫 `main.py`，并导出 `class Plugin`；`plugin.json` 需要 `"api_version": 1`，且必须有 `flags` 字段。
- 给前端调用的后端方法必须是 `async def`。loader 用 `await getattr(Plugin, method)(*args)` 调用，同步方法会抛异常。
- 前端必须用 `@decky/rollup` 构建，让 React 和 `@decky/*` 保持为外部依赖，复用 Steam 自带的 React 实例。
- 插件停止 5 秒后 loader 会强杀进程，`_unload` 里的收尾要快。

## 许可证

[MIT](LICENSE) © 2026 q350976501
