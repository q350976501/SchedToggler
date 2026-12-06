# -*- coding: utf-8 -*-
"""SchedToggler 后端：通过官方 steamosctl 读写 SteamOS 的 CPU 调度器。

Decky Loader 的几条硬性约定（违反任何一条插件都会静默失效）：
  1. 文件名必须是 main.py，并导出名为 Plugin 的类（plugin.json 中 api_version = 1）。
  2. 给前端调用的方法必须是 async def：loader 用 `await getattr(Plugin, method)(*args)` 调用，
     同步方法返回的普通值无法被 await，会直接抛异常。
  3. 以 "_" 开头的方法是生命周期钩子（_main / _unload / _migration / _uninstall）。
  4. 插件停止 5 秒后 loader 会 SIGKILL，所以 _unload 里的收尾必须快速、带超时。

设计要点：
  - 恢复官方调度器的参数是 "none"（不是 "default"），可用值通过 get-available-cpu-schedulers 动态获取。
  - 带 root flag 时后端本身就是 root，直接调用 steamosctl，不需要 sudoers；没拿到 root 时
    退化为 `sudo -n`（非交互），没有免密规则就立刻报错，而不是卡住等密码。
  - 可选的"Proton 游戏自动切换"：前端报告游戏启停，后端确认游戏确实跑在 Pressure-Vessel 里才切 LAVD，
    退出后恢复切换前的调度器。手动操作永远优先于自动化。
"""
import asyncio
import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import decky

try:
    import pwd  # POSIX 专有；开发机（Windows）上没有
except ImportError:  # pragma: no cover
    pwd = None  # type: ignore[assignment]

LAVD = "lavd"
STOCK = "none"  # steamosctl 用来恢复官方默认调度器的参数值

# Proton / Steam Linux Runtime 启动游戏时，容器入口进程的 argv[0] 可能是下面这些名字
PROTON_ENTRY_POINTS = (
    "pressure-vessel-wrap",
    "pressure-vessel-container",
    "_v2-entry-point",
    "_v1-entry-point",
    "steam-runtime-launcher",
)

CMD_TIMEOUT = 12       # 单次 steamosctl 调用超时（秒）；切换调度器比查询慢，留足余量
UNLOAD_TIMEOUT = 4     # _unload 内的调用超时，必须小于 loader 的 5 秒强杀窗口
DETECT_TIMEOUT = 45    # 游戏启动后最多等这么久让 Proton 容器进程出现
DETECT_INTERVAL = 2    # 轮询间隔

PROC_ROOT = "/proc"         # 进程信息目录（测试时可替换）
RUN_USER_ROOT = "/run/user"  # systemd 用户会话总线所在目录（测试时可替换）
SESSION_USERS = ("deck", "steamos")  # SteamOS 桌面用户，优先 deck


def _euid() -> int:
    """当前有效 uid；0 表示 root。"""
    try:
        return os.geteuid()
    except AttributeError:  # 非 POSIX 平台（仅在开发机上出现）
        return -1


def _steamosctl_path() -> Optional[str]:
    """定位 steamosctl；找不到说明系统版本不支持。"""
    found = shutil.which("steamosctl")
    if found:
        return found
    fallback = "/usr/bin/steamosctl"
    return fallback if os.path.exists(fallback) else None


def _user_name(uid: int) -> Optional[str]:
    """uid -> 用户名；系统里查不到就返回 None。"""
    if pwd is None:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return None


def _session_bus() -> Optional[Tuple[int, str]]:
    """找到桌面用户的会话总线 socket，返回 (uid, path)。

    steamosctl 源码里是 `Connection::session()`，只连用户会话总线。Decky 后端以 root
    运行时没有 DBUS_SESSION_BUS_ADDRESS，直接调用会报 ENOENT（截图里那个错误）。
    """
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if addr.startswith("unix:path="):
        path = addr[len("unix:path="):].split(",", 1)[0]
        if os.path.exists(path):
            return _euid(), path

    candidates: List[int] = []
    if pwd is not None:
        for name in SESSION_USERS:
            try:
                candidates.append(pwd.getpwnam(name).pw_uid)
            except KeyError:
                pass
    try:
        for entry in os.listdir(RUN_USER_ROOT):
            if entry.isdigit():
                candidates.append(int(entry))
    except OSError:
        pass

    for uid in dict.fromkeys(candidates):
        if uid <= 0:
            continue
        path = os.path.join(RUN_USER_ROOT, str(uid), "bus")
        if os.path.exists(path):
            return uid, path
    return None


def _label(name: Optional[str]) -> str:
    if name == LAVD:
        return "LAVD"
    if name == STOCK:
        return "官方默认"
    return name or "未知"


class Plugin:
    # 类属性作为兜底默认值：即使 _main 因故没跑完，前端的调用也不会 AttributeError
    _settings: Dict[str, Any] = {}
    _settings_path: str = ""
    _saved_scheduler: Optional[str] = None  # 自动切换前的调度器，游戏退出后恢复成它
    _auto_active: bool = False              # 当前是否处于"自动切到 LAVD"状态
    _running_game: Optional[int] = None
    _game_name: str = ""
    _game_token: int = 0                    # 每次游戏启停 +1，用来作废过期的后台任务
    _workers: set = set()                   # 进行中的自动切换任务

    # ---------------------------------------------------------------- 生命周期

    async def _main(self) -> None:
        self._settings_path = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")
        self._settings = self._read_settings()
        self._saved_scheduler = None
        self._auto_active = False
        self._running_game = None
        self._game_name = ""
        self._game_token = 0
        self._workers = set()

        # 上次运行如果被强杀，可能留下"已经切到 LAVD 却没人恢复"的状态，这里只记录日志，不擅自改
        rc, out, err = await self._query("get-cpu-scheduler")
        decky.logger.info(
            "SchedToggler started (uid=%s, steamosctl=%s, bus=%s, scheduler=%s%s)",
            _euid(), _steamosctl_path(), _session_bus(), out or "?",
            f", err={err}" if rc else "",
        )

    async def _unload(self) -> None:
        """插件被停用 / 卸载 / 重载时调用。若处于自动切换状态则恢复，避免把系统留在 LAVD。"""
        if not self._auto_active:
            return
        target = self._saved_scheduler or STOCK
        try:
            rc, _out, err = self._ctl_sync("set-cpu-scheduler", target)
            if rc == 0:
                decky.logger.info("SchedToggler unloaded, restored scheduler to %s", target)
            else:
                decky.logger.error("SchedToggler unload: restore failed: %s", err)
        except Exception as e:
            decky.logger.error(f"SchedToggler unload: restore raised {e!r}")
        self._auto_active = False
        self._saved_scheduler = None

    # ------------------------------------------------------------ steamosctl 封装

    @staticmethod
    def _build_cmd(
        args: Tuple[str, ...], privileged: bool
    ) -> Optional[Tuple[List[str], Optional[Dict[str, str]]]]:
        exe = _steamosctl_path()
        if exe is None:
            return None

        bus = _session_bus()
        if bus is not None:
            uid, path = bus
            address = f"unix:path={path}"
            runtime = os.path.join(RUN_USER_ROOT, str(uid))
            if _euid() == 0:
                # 以会话用户身份调用：steamos-manager 公开接口在用户总线上，提权由它自己的
                # root 助手完成。root 用 sudo -u 不需要密码；env 把总线地址带过去。
                sudo = shutil.which("sudo") or "sudo"
                prefix = [sudo, "-n"]
                name = _user_name(uid)
                if name:
                    prefix += ["-u", name]
                return prefix + [
                    "env",
                    f"DBUS_SESSION_BUS_ADDRESS={address}",
                    f"XDG_RUNTIME_DIR={runtime}",
                    exe, *args,
                ], None
            # 后端本身就是桌面用户：补上环境变量即可
            env = dict(os.environ)
            env["DBUS_SESSION_BUS_ADDRESS"] = address
            env["XDG_RUNTIME_DIR"] = runtime
            return [exe, *args], env

        cmd = [exe, *args]
        if privileged and _euid() != 0:
            # 后端没拿到 root：走非交互 sudo。-n 保证没有免密规则时立刻失败，而不是卡住等密码
            sudo = shutil.which("sudo") or "sudo"
            cmd = [sudo, "-n", exe, *args]
        return cmd, None

    async def _ctl(self, *args: str, privileged: bool = False) -> Tuple[int, str, str]:
        built = self._build_cmd(args, privileged)
        if built is None:
            return 127, "", "steamosctl not found"
        cmd, env = built
        try:
            proc = await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, text=True,
                timeout=CMD_TIMEOUT, env=env,
            )
        except subprocess.TimeoutExpired:
            return 124, "", "steamosctl timed out"
        except (FileNotFoundError, PermissionError) as e:
            return 127, "", str(e)
        return proc.returncode or 0, (proc.stdout or "").strip(), (proc.stderr or "").strip()

    def _ctl_sync(self, *args: str) -> Tuple[int, str, str]:
        """同步版本，仅用于 _unload（它必须在 loader 强杀前返回）。"""
        built = self._build_cmd(args, privileged=True)
        if built is None:
            return 127, "", "steamosctl not found"
        cmd, env = built
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=UNLOAD_TIMEOUT, env=env
            )
        except subprocess.TimeoutExpired:
            return 124, "", "steamosctl timed out"
        return proc.returncode or 0, (proc.stdout or "").strip(), (proc.stderr or "").strip()

    async def _query(self, *args: str) -> Tuple[int, str, str]:
        """只读查询：先按当前权限试，失败且不是 root 时再用特权方式试一次。"""
        rc, out, err = await self._ctl(*args)
        if rc != 0 and _euid() != 0:
            rc, out, err = await self._ctl(*args, privileged=True)
        return rc, out, err

    @staticmethod
    def _friendly_error(err: str) -> str:
        e = (err or "").lower()
        if "password is required" in e or "terminal is required" in e or "not allowed" in e:
            return (
                "权限不足：插件后端未以 root 运行，且 sudo 需要密码。"
                "请在 Decky 中重新安装本插件并允许 root 权限（或按 README 配置免密 sudo）"
            )
        if any(k in e for k in (
            "unknown command", "unexpected argument", "unrecognized", "invalid subcommand",
            "no such command", "unrecognized subcommand", "invalid command", "did you mean",
        )):
            return "当前 SteamOS 的 steamosctl 不支持该命令（需要自带 LAVD 支持的新版系统）"
        if "timed out" in e:
            return "steamosctl 响应超时，steamos-manager 可能未运行"
        if "no such file or directory" in e and (
            "i/o error" in e or "dbus" in e or "bus" in e
        ):
            return (
                "无法连接 SteamOS 用户会话总线：请确认已登录桌面会话，"
                "且 /run/user/<你的UID>/bus 存在（可从桌面终端运行 steamosctl 验证）"
            )
        return err or "steamosctl 执行失败"

    # ----------------------------------------------------------------- 状态读写

    def _read_settings(self) -> Dict[str, Any]:
        try:
            with open(self._settings_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_settings(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._settings_path), exist_ok=True)
            with open(self._settings_path, "w", encoding="utf-8") as f:
                json.dump(self._settings, f, indent=2, ensure_ascii=False)
        except Exception as e:
            decky.logger.error(f"Failed to write settings: {e!r}")

    async def _build_state(self, message: str = "") -> Dict[str, Any]:
        """前端唯一需要的状态快照。"""
        available: List[str] = []
        scheduler: Optional[str] = None
        error: Optional[str] = None

        if _steamosctl_path() is None:
            error = "未找到 steamosctl：当前系统不是自带 LAVD 支持的新版 SteamOS"
        else:
            rc, out, err = await self._query("get-available-cpu-schedulers")
            if rc == 0 and out:
                available = [tok.lower() for tok in out.split() if tok.strip()]

            rc, out, err = await self._query("get-cpu-scheduler")
            if rc == 0 and out:
                raw = out.splitlines()[-1].strip().lower()
                # 正常情况下只有一行；万一输出里带了别的内容，优先挑出可用列表里的那一项
                if available and raw not in available:
                    raw = next((tok for tok in out.lower().split() if tok in available), raw)
                scheduler = raw
            else:
                error = self._friendly_error(err or out or f"get-cpu-scheduler 退出码 {rc}")

        return {
            "scheduler": scheduler,
            "is_lavd": scheduler == LAVD,
            "available": available,
            "supported": scheduler is not None and (not available or LAVD in available),
            "error": error,
            "message": message,
            "auto_switch": bool(self._settings.get("auto_switch", False)),
            "notify": self._notify_enabled(),
            "auto_active": self._auto_active,
            "saved_scheduler": self._saved_scheduler,
            "running_game": self._running_game,
            "game_name": self._game_name,
            "euid": _euid(),
        }

    # ------------------------------------------------------- 前端可调用的方法

    async def get_state(self) -> Dict[str, Any]:
        return await self._build_state()

    async def set_scheduler(self, name: str) -> Dict[str, Any]:
        name = (name or "").strip().lower()
        if not name:
            return await self._build_state("未指定调度器")

        rc, out, _err = await self._query("get-available-cpu-schedulers")
        if rc == 0:
            available = [tok.lower() for tok in out.split() if tok.strip()]
            if available and name not in available:
                return await self._build_state(f"不支持的调度器 {name}（可用：{', '.join(available)}）")

        rc, out, err = await self._ctl("set-cpu-scheduler", name, privileged=True)
        if rc != 0:
            return await self._build_state(f"切换失败：{self._friendly_error(err or out)}")

        # 手动操作即接管：取消自动化留下的"恢复"动作
        self._auto_active = False
        self._saved_scheduler = None

        state = await self._build_state(f"已切换为{_label(name)}调度器")
        if state["scheduler"] is not None and state["scheduler"] != name:
            state["message"] = f"已发送切换到 {_label(name)} 的请求，但系统仍报告 {state['scheduler']}"
        return state

    async def toggle_scheduler(self) -> Dict[str, Any]:
        state = await self._build_state()
        if not state["supported"]:
            state["message"] = state["error"] or "当前系统不支持切换"
            return state

        available = state["available"]
        if state["is_lavd"]:
            target = STOCK
            if available and target not in available:
                target = next((a for a in available if a != LAVD), STOCK)
        else:
            target = LAVD
        return await self.set_scheduler(target)

    async def set_auto_switch(self, enabled: bool) -> Dict[str, Any]:
        enabled = bool(enabled)
        self._settings["auto_switch"] = enabled
        self._write_settings()

        if not enabled and self._auto_active:
            message = await self._restore_saved("已关闭自动切换")
        else:
            message = (
                "已开启：Proton 游戏启动时切到 LAVD，退出后恢复"
                if enabled else "已关闭自动切换"
            )
        return await self._build_state(message)

    def _notify_enabled(self) -> bool:
        """是否弹 Steam 通知。默认开启；关闭后结果只在面板里显示。"""
        return bool(self._settings.get("notify", True))

    async def set_notify(self, enabled: bool) -> Dict[str, Any]:
        self._settings["notify"] = bool(enabled)
        self._write_settings()
        message = "已开启 Steam 通知" if enabled else "已关闭 Steam 通知，结果只在面板内显示"
        return await self._build_state(message)

    async def game_started(self, appid: int, name: str = "") -> Dict[str, Any]:
        """前端检测到 Steam 开始运行某个 app 时调用。"""
        try:
            appid = int(appid)
        except (TypeError, ValueError):
            return {}
        if self._running_game == appid:
            return {}

        self._running_game = appid
        self._game_name = str(name or "")
        self._game_token += 1
        decky.logger.info("Game started: %s (%s)", self._game_name, appid)

        if self._settings.get("auto_switch"):
            task = asyncio.create_task(self._auto_worker(appid, self._game_token))
            self._workers.add(task)
            task.add_done_callback(self._workers.discard)
        return {}

    async def game_stopped(self) -> Dict[str, Any]:
        """前端检测到游戏退出时调用。"""
        decky.logger.info("Game stopped: %s (%s)", self._game_name, self._running_game)
        self._running_game = None
        self._game_name = ""
        self._game_token += 1  # 让还在等待的后台任务失效

        if self._auto_active:
            await self._restore_saved("游戏已退出")
        return {}

    # ------------------------------------------------------------- 自动切换逻辑

    async def _auto_worker(self, appid: int, token: int) -> None:
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + DETECT_TIMEOUT
            is_proton = False
            while True:
                is_proton = await asyncio.to_thread(self._scan_proton, appid)
                if is_proton or token != self._game_token or loop.time() >= deadline:
                    break
                await asyncio.sleep(DETECT_INTERVAL)

            if token != self._game_token:
                return  # 等待期间游戏已经退出
            if not is_proton:
                decky.logger.info("App %s is not running under Proton, skipping", appid)
                await decky.emit("auto_result", {"appid": appid, "status": "skipped"})
                return

            state = await self._build_state()
            if not state["supported"]:
                await decky.emit("auto_result", {"appid": appid, "status": "unsupported"})
                return
            if state["is_lavd"]:
                # 本来就是 LAVD（用户手动开的），退出游戏后不去动它
                await decky.emit("auto_result", {"appid": appid, "status": "already_lavd"})
                return

            previous = state["scheduler"] or STOCK
            rc, out, err = await self._ctl("set-cpu-scheduler", LAVD, privileged=True)
            if token != self._game_token:
                # 刚切完游戏就退出了：game_stopped 当时还不知道我们是自动切的，这里自己收拾
                if rc == 0:
                    await self._ctl("set-cpu-scheduler", previous, privileged=True)
                return
            if rc != 0:
                await decky.emit("auto_result", {
                    "appid": appid, "status": "failed",
                    "error": self._friendly_error(err or out),
                })
                return

            self._saved_scheduler = previous
            self._auto_active = True
            decky.logger.info("Auto-switched to LAVD for app %s (previous=%s)", appid, previous)
            await decky.emit("state_changed", await self._build_state("已为 Proton 游戏切换到 LAVD"))
        except Exception as e:
            decky.logger.error(f"Auto switch worker failed: {e!r}")

    async def _restore_saved(self, reason: str) -> str:
        target = self._saved_scheduler or STOCK
        rc, out, err = await self._ctl("set-cpu-scheduler", target, privileged=True)
        if rc == 0:
            self._auto_active = False
            self._saved_scheduler = None
            message = f"{reason}，已恢复为{_label(target)}调度器"
            decky.logger.info(message)
            await decky.emit("state_changed", await self._build_state(message))
            return message

        message = f"{reason}，但恢复调度器失败：{self._friendly_error(err or out)}"
        decky.logger.error(message)
        await decky.emit("state_changed", await self._build_state(message))
        return message

    @staticmethod
    def _scan_proton(appid: int) -> bool:
        """在 /proc 里找"由 Pressure-Vessel 启动、且属于该 appid"的进程。单次扫描应很快返回。"""
        needles = (f"STEAM_COMPAT_APP_ID={appid}".encode(), f"SteamAppId={appid}".encode())
        try:
            pids = os.listdir(PROC_ROOT)
        except OSError:
            return False

        for pid in pids:
            if not pid.isdigit():
                continue
            base = os.path.join(PROC_ROOT, pid)
            try:
                with open(f"{base}/cmdline", "rb") as f:
                    argv0 = f.read().split(b"\0", 1)[0]
                entry = os.path.basename(argv0.decode("utf-8", "replace"))
                if not entry.startswith(PROTON_ENTRY_POINTS):
                    continue
                with open(f"{base}/environ", "rb") as f:
                    env = f.read().split(b"\0")
            except (OSError, ValueError):
                continue  # 进程已退出，或无权读取
            if any(item in needles for item in env):
                return True
        return False
