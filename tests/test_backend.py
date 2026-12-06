# -*- coding: utf-8 -*-
"""SchedToggler 后端（main.py）的离线测试。

不需要 Steam Deck：用假的 steamosctl / sudo / /proc / decky 模块在本机把真实的后端代码跑一遍。

运行：python -m unittest discover -s tests -v
"""
import asyncio
import importlib.util
import logging
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = HERE.parent
PYTHON = sys.executable
IS_WINDOWS = os.name == "nt"

GAME_APPID = 12345
GAME_NAME = "Fake Proton Game"


def _write_executable(path: Path, script: Path) -> None:
    """生成一个名为 path.name 的可执行入口，转发到 script（Windows 用 .cmd，其它用 sh 脚本）。"""
    if IS_WINDOWS:
        path = path.with_suffix(".cmd")
        path.write_text(
            '@echo off\r\n"%s" "%s" %%*\r\nexit /b %%ERRORLEVEL%%\r\n' % (PYTHON, script),
            encoding="utf-8",
        )
    else:
        path.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (PYTHON, script), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class _FakeDecky(types.ModuleType):
    """顶替真实的 decky 模块：提供常量、logger，并把 emit 出来的事件收集起来。"""

    def __init__(self, settings_dir: str) -> None:
        super().__init__("decky")
        self.DECKY_PLUGIN_SETTINGS_DIR = settings_dir
        self.logger = logging.getLogger("fake-decky")
        self.events = []

        async def emit(event, *args):  # noqa: ANN001 - 与真实签名一致
            self.events.append((event, args))

        self.emit = emit

    def emitted(self, name):
        return [args for event, args in self.events if event == name]


class BackendTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sched-toggler-test-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        _write_executable(self.bin / "steamosctl", HERE / "fake_steamosctl.py")
        _write_executable(self.bin / "sudo", HERE / "fake_sudo.py")

        self.state_file = self.tmp / "scheduler.state"
        self.set_system_scheduler("none")

        self.proc = self.tmp / "proc"
        self.proc.mkdir()

        settings_dir = self.tmp / "settings"
        settings_dir.mkdir()
        self.decky = _FakeDecky(str(settings_dir))

        # --- 装载真实的 main.py ---
        self._saved_decky = sys.modules.get("decky")
        sys.modules["decky"] = self.decky
        spec = importlib.util.spec_from_file_location("sched_toggler_main", PLUGIN_DIR / "main.py")
        assert spec is not None and spec.loader is not None
        self.main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.main)
        self.Plugin = self.main.Plugin

        # 测试里把等待时间缩短，否则"非 Proton 游戏"要白等 45 秒
        self.main.DETECT_TIMEOUT = 0.3
        self.main.DETECT_INTERVAL = 0.05
        self.main.PROC_ROOT = str(self.proc)

        self._env = mock.patch.dict(os.environ, {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_STATE_FILE": str(self.state_file),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop("FAKE_ROOT", None)
        os.environ.pop("FAKE_SUDO_OK", None)
        os.environ.pop("FAKE_UNSUPPORTED", None)

        self.set_uid(0)

        def restore_modules():
            sys.modules.pop("decky", None)
            if self._saved_decky is not None:
                sys.modules["decky"] = self._saved_decky

        self.addCleanup(restore_modules)

    # ------------------------------------------------------------------ 辅助

    def set_system_scheduler(self, name: str) -> None:
        self.state_file.write_text(name, encoding="utf-8")

    def system_scheduler(self) -> str:
        return self.state_file.read_text(encoding="utf-8").strip()

    def set_uid(self, uid: int) -> None:
        patcher = mock.patch.object(self.main, "_euid", return_value=uid)
        patcher.start()
        self.addCleanup(patcher.stop)
        if uid == 0:
            os.environ["FAKE_ROOT"] = "1"
        else:
            os.environ.pop("FAKE_ROOT", None)

    def add_process(self, pid: int, argv0: str, env) -> None:
        d = self.proc / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(argv0.encode() + b"\0")
        (d / "environ").write_bytes(b"\0".join(e.encode() for e in env) + b"\0")

    def add_proton_game(self, appid: int = GAME_APPID, pid: int = 4242) -> None:
        self.add_process(pid, "/home/deck/.local/share/Steam/steamapps/common/SteamLinuxRuntime_sniper/_v2-entry-point", [
            "STEAM_COMPAT_APP_ID=%d" % appid,
            "STEAM_COMPAT_TOOL_PATHS=/home/deck/.local/share/Steam/compatibilitytools.d/GE-Proton",
            "SteamAppId=%d" % appid,
        ])

    async def new_plugin(self) -> "Plugin":  # noqa: F821
        plugin = self.Plugin()
        await plugin._main()
        return plugin

    async def start_game(self, plugin, appid: int = GAME_APPID) -> None:
        await plugin.game_started(appid, GAME_NAME)
        # 等自动切换的后台任务跑完
        await asyncio.gather(*list(plugin._workers))

    def messages(self) -> str:
        return " | ".join(a[0].get("message", "") for a in self.decky.emitted("state_changed"))

    # ------------------------------------------------------------------ 用例

    async def test_state_and_toggle_as_root(self) -> None:
        """root 后端：不经过 sudo，直接读状态并来回切换。"""
        plugin = await self.new_plugin()
        state = await plugin.get_state()
        self.assertEqual(state["scheduler"], "none")
        self.assertFalse(state["is_lavd"])
        self.assertEqual(state["available"], ["none", "lavd"])
        self.assertTrue(state["supported"])
        self.assertIsNone(state["error"])
        self.assertEqual(state["euid"], 0)

        state = await plugin.toggle_scheduler()
        self.assertTrue(state["is_lavd"])
        self.assertEqual(self.system_scheduler(), "lavd")

        state = await plugin.toggle_scheduler()
        self.assertFalse(state["is_lavd"])
        self.assertEqual(self.system_scheduler(), "none")

    async def test_restore_value_is_none_not_default(self) -> None:
        """回归：恢复官方调度器的参数必须是 none；传 default 会被拒绝且不改系统状态。"""
        plugin = await self.new_plugin()
        await plugin.set_scheduler("lavd")

        state = await plugin.set_scheduler("default")
        self.assertIn("不支持", state["message"])
        self.assertEqual(self.system_scheduler(), "lavd", "非法值不应改动系统状态")

        state = await plugin.set_scheduler("none")
        self.assertEqual(self.system_scheduler(), "none")

    async def test_unsupported_system_reports_clearly(self) -> None:
        os.environ["FAKE_UNSUPPORTED"] = "1"
        plugin = await self.new_plugin()
        state = await plugin.get_state()
        self.assertFalse(state["supported"])
        self.assertIn("steamosctl", state["error"])

        state = await plugin.toggle_scheduler()
        self.assertIn("不支持", state["message"])
        self.assertEqual(self.system_scheduler(), "none")

    async def test_non_root_without_sudoers_fails_fast(self) -> None:
        """没拿到 root 也没配 sudoers：必须给出可读的错误并立刻返回，而不是卡住。"""
        self.set_uid(1000)
        plugin = await self.new_plugin()

        started = time.monotonic()
        state = await plugin.toggle_scheduler()
        elapsed = time.monotonic() - started

        # Windows 上每次启动假 steamosctl/sudo 约 0.4 秒，本用例会调用 9 次；
        # 这里只要确认没有卡在等密码即可（真等密码会撞到 CMD_TIMEOUT=12 秒）。
        self.assertLess(elapsed, 8.0)
        self.assertIn("权限不足", state["message"])
        self.assertFalse(state["is_lavd"])
        self.assertEqual(state["euid"], 1000)
        self.assertEqual(self.system_scheduler(), "none")

    async def test_non_root_with_passwordless_sudo(self) -> None:
        """没拿到 root 但配了免密 sudo：通过 sudo -n 完成切换。"""
        self.set_uid(1000)
        os.environ["FAKE_SUDO_OK"] = "1"
        plugin = await self.new_plugin()

        state = await plugin.toggle_scheduler()
        self.assertTrue(state["is_lavd"])
        self.assertEqual(self.system_scheduler(), "lavd")
        self.assertEqual(state["euid"], 1000)

    async def test_auto_switch_is_off_by_default(self) -> None:
        plugin = await self.new_plugin()
        self.add_proton_game()

        state = await plugin.get_state()
        self.assertFalse(state["auto_switch"])

        await self.start_game(plugin)
        self.assertEqual(self.system_scheduler(), "none", "未开启自动切换时不应改动系统")
        self.assertEqual(plugin._workers, set())

    async def test_auto_switch_for_proton_game_and_restore(self) -> None:
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()

        await self.start_game(plugin)
        state = await plugin.get_state()
        self.assertEqual(self.system_scheduler(), "lavd")
        self.assertTrue(state["auto_active"])
        self.assertEqual(state["saved_scheduler"], "none")
        self.assertEqual(state["running_game"], GAME_APPID)
        self.assertEqual(state["game_name"], GAME_NAME)

        await plugin.game_stopped()
        state = await plugin.get_state()
        self.assertEqual(self.system_scheduler(), "none")
        self.assertFalse(state["auto_active"])
        self.assertIsNone(state["saved_scheduler"])
        self.assertIsNone(state["running_game"])
        self.assertIn("已恢复", self.messages())

    async def test_auto_switch_waits_for_proton_to_spawn(self) -> None:
        """游戏刚启动时 Proton 容器还没起来：要轮询等待，而不是立刻判定为非 Proton。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)

        async def spawn_later():
            await asyncio.sleep(0.15)
            self.add_proton_game()

        asyncio.get_running_loop().create_task(spawn_later())
        await self.start_game(plugin)
        self.assertEqual(self.system_scheduler(), "lavd")

    async def test_auto_switch_skips_native_game(self) -> None:
        """原生 Linux 游戏：有 SteamAppId，但不是从 Pressure-Vessel 启动的，不切换。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_process(777, "/home/deck/.local/share/Steam/steamapps/common/NativeGame/game.x86_64", [
            "SteamAppId=%d" % GAME_APPID, "SteamGameId=%d" % GAME_APPID,
        ])

        await self.start_game(plugin)
        self.assertEqual(self.system_scheduler(), "none")
        self.assertFalse((await plugin.get_state())["auto_active"])
        self.assertEqual(self.decky.emitted("auto_result")[0][0]["status"], "skipped")

    async def test_auto_switch_ignores_other_apps_proton_container(self) -> None:
        """别的 app（例如 Steam 客户端自己的运行时容器）在跑，不代表当前游戏是 Proton。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_process(1, "/home/deck/.local/share/Steam/steamapps/common/SteamLinuxRuntime_sniper/_v2-entry-point", [
            "STEAM_COMPAT_APP_ID=16283530", "SteamAppId=16283530",
        ])

        await self.start_game(plugin)
        self.assertEqual(self.system_scheduler(), "none")
        self.assertEqual(self.decky.emitted("auto_result")[0][0]["status"], "skipped")

    async def test_proton_process_appearing_after_game_start_counts(self) -> None:
        """旧版 SteamLinuxRuntime 用 pressure-vessel-wrap 作为入口名，同样要认。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_process(99, "/usr/bin/pressure-vessel-wrap", ["SteamAppId=%d" % GAME_APPID])

        await self.start_game(plugin)
        self.assertEqual(self.system_scheduler(), "lavd")

    async def test_quick_exit_before_switch(self) -> None:
        """游戏在自动切换发生前就退出：不应该再切，也不应该乱恢复。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()

        await plugin.game_started(GAME_APPID, GAME_NAME)
        await plugin.game_stopped()
        await asyncio.gather(*list(plugin._workers))

        self.assertEqual(self.system_scheduler(), "none")
        self.assertFalse(plugin._auto_active)

    async def test_quick_exit_right_after_switch(self) -> None:
        """游戏在"刚切到 LAVD"的瞬间退出（game_stopped 当时还不知道是自动切的）：必须自己恢复。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()

        original_ctl = plugin._ctl
        fired = []

        async def racy_ctl(*args, privileged=False):
            rc, out, err = await original_ctl(*args, privileged=privileged)
            if args[:2] == ("set-cpu-scheduler", "lavd") and not fired:
                fired.append(True)
                await plugin.game_stopped()
            return rc, out, err

        plugin._ctl = racy_ctl
        await self.start_game(plugin)

        self.assertTrue(fired, "测试没有触发出预期的竞态")
        self.assertEqual(self.system_scheduler(), "none")
        self.assertFalse(plugin._auto_active)

    async def test_manual_switch_takes_over_from_auto(self) -> None:
        """自动切换后用户手动切回：以手动为准，退出游戏时不再做任何恢复。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()
        await self.start_game(plugin)
        self.assertTrue(plugin._auto_active)

        await plugin.set_scheduler("none")
        self.assertFalse(plugin._auto_active)

        await plugin.game_stopped()
        self.assertEqual(self.system_scheduler(), "none")

    async def test_manual_lavd_is_kept_after_game_exit(self) -> None:
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        await plugin.set_scheduler("lavd")  # 用户手动开的 LAVD
        self.add_proton_game()

        await self.start_game(plugin)
        self.assertFalse(plugin._auto_active)
        self.assertEqual(self.decky.emitted("auto_result")[0][0]["status"], "already_lavd")

        await plugin.game_stopped()
        self.assertEqual(self.system_scheduler(), "lavd", "手动开的 LAVD 不应被自动恢复")

    async def test_disabling_auto_switch_restores(self) -> None:
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()
        await self.start_game(plugin)

        state = await plugin.set_auto_switch(False)
        self.assertFalse(state["auto_switch"])
        self.assertFalse(state["auto_active"])
        self.assertEqual(self.system_scheduler(), "none")

    async def test_unload_restores_scheduler(self) -> None:
        """插件被停用 / 卸载时不能把系统留在 LAVD。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()
        await self.start_game(plugin)
        self.assertEqual(self.system_scheduler(), "lavd")

        started = time.monotonic()
        await plugin._unload()
        self.assertLess(time.monotonic() - started, 4.0, "_unload 必须在 loader 的 5 秒强杀窗口内返回")
        self.assertEqual(self.system_scheduler(), "none")
        self.assertFalse(plugin._auto_active)

    async def test_auto_switch_setting_persists(self) -> None:
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)

        # 模拟 Deck 重启后插件重新加载
        self.set_uid(0)
        reloaded = await self.new_plugin()
        state = await reloaded.get_state()
        self.assertTrue(state["auto_switch"])
        self.assertFalse(state["auto_active"])

    async def test_notify_setting_defaults_on_and_persists(self) -> None:
        """Steam 通知开关：默认开启，关闭后重启仍保持关闭，且不影响调度器和自动切换。"""
        plugin = await self.new_plugin()
        state = await plugin.get_state()
        self.assertTrue(state["notify"], "通知默认应开启")

        await plugin.set_auto_switch(True)
        state = await plugin.set_notify(False)
        self.assertFalse(state["notify"])
        self.assertIn("已关闭", state["message"])
        self.assertEqual(self.system_scheduler(), "none", "改通知设置不应动调度器")

        reloaded = await self.new_plugin()
        state = await reloaded.get_state()
        self.assertFalse(state["notify"])
        self.assertTrue(state["auto_switch"], "通知与自动切换两个设置互不影响")

        state = await reloaded.set_notify(True)
        self.assertTrue(state["notify"])

    async def test_same_game_reported_twice_is_idempotent(self) -> None:
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game()

        await plugin.game_started(GAME_APPID, GAME_NAME)
        await plugin.game_started(GAME_APPID, GAME_NAME)
        await asyncio.gather(*list(plugin._workers))

        self.assertEqual(self.system_scheduler(), "lavd")
        self.assertTrue(plugin._auto_active)

    async def test_switching_between_games(self) -> None:
        """从游戏 A 直接切到游戏 B：先结束 A（恢复），再开始 B（再切）。"""
        plugin = await self.new_plugin()
        await plugin.set_auto_switch(True)
        self.add_proton_game(appid=111, pid=1)
        self.add_proton_game(appid=222, pid=2)

        await self.start_game(plugin, appid=111)
        self.assertEqual(self.system_scheduler(), "lavd")

        await plugin.game_stopped()
        self.assertEqual(self.system_scheduler(), "none")

        await self.start_game(plugin, appid=222)
        self.assertEqual(self.system_scheduler(), "lavd")
        self.assertEqual(plugin._saved_scheduler, "none")
    async def test_session_bus_env_injected_for_deck_user(self) -> None:
        """steamosctl 只连用户会话总线：后端为桌面用户时必须补上总线环境变量。"""
        run = self.tmp / "run"
        bus = run / "1000" / "bus"
        bus.parent.mkdir(parents=True)
        bus.write_text("")  # 测试替身只检查 socket 路径存在

        self.set_uid(1000)
        with mock.patch.object(self.main, "RUN_USER_ROOT", str(run)), \
             mock.patch.dict(os.environ, {"FAKE_REQUIRE_DBUS": "1", "DBUS_SESSION_BUS_ADDRESS": ""}):
            plugin = await self.new_plugin()
            state = await plugin.get_state()

        self.assertEqual(state["scheduler"], "none", state)
        self.assertIsNone(state["error"], state)

    def test_root_runs_steamosctl_as_session_user_with_bus_env(self) -> None:
        """root 后端要通过 sudo -u 切到桌面用户，并把会话总线地址传进去。"""
        run = self.tmp / "run"
        bus = run / "1000" / "bus"
        bus.parent.mkdir(parents=True)
        bus.write_text("")

        with mock.patch.object(self.main, "RUN_USER_ROOT", str(run)), \
             mock.patch.object(self.main, "_euid", return_value=0), \
             mock.patch.object(self.main, "_user_name", return_value="deck"), \
             mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": ""}):
            built = self.Plugin._build_cmd(("get-cpu-scheduler",), False)

        self.assertIsNotNone(built)
        cmd, env = built  # type: ignore[misc]
        self.assertEqual(cmd[1:4], ["-n", "-u", "deck"])
        self.assertEqual(cmd[4], "env")
        self.assertIn(f"DBUS_SESSION_BUS_ADDRESS=unix:path={bus}", cmd)
        self.assertIn(f"XDG_RUNTIME_DIR={bus.parent}", cmd)
        self.assertEqual(cmd[-1], "get-cpu-scheduler")
        self.assertIsNone(env)

    async def test_missing_session_bus_gives_actionable_error(self) -> None:
        """没有会话总线时，ENOENT 要翻译成可操作的提示，而不是甩原始英文报错。"""
        run = self.tmp / "run"
        run.mkdir()

        with mock.patch.object(self.main, "RUN_USER_ROOT", str(run)), \
             mock.patch.dict(os.environ, {"FAKE_REQUIRE_DBUS": "1", "DBUS_SESSION_BUS_ADDRESS": ""}):
            plugin = await self.new_plugin()
            state = await plugin.get_state()

        self.assertIn("无法连接 SteamOS 用户会话总线", state["error"] or "")
        self.assertIsNone(state["scheduler"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
