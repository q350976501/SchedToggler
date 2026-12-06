/**
 * SchedToggler 前端：在 Decky 快捷菜单（游戏模式下按 … 键）里显示当前 CPU 调度器并一键切换。
 *
 * 构建说明：必须用 @decky/rollup 构建（见 rollup.config.js）。它把 react / @decky/ui / @decky/api
 * 声明为外部模块，运行时复用 Steam 客户端自带的 React 实例。如果用普通 webpack 直接打包，
 * 会把另一份 React 打进 bundle，运行时 hooks 会报 "Invalid hook call"。
 *
 * 自动切换的数据流：
 *   前端每 2 秒读一次 Router.MainRunningAppID（Steam 自己维护的"正在运行的游戏"）
 *     → 游戏开始：调用后端 game_started(appid)
 *     → 游戏结束：调用后端 game_stopped()
 *   是否真的是 Proton 游戏、以及实际的切换与恢复，全部在后端完成，前端只负责显示结果。
 */
import {
  ButtonItem,
  Field,
  PanelSection,
  PanelSectionRow,
  Router,
  ToggleField,
} from "@decky/ui";
import {
  addEventListener,
  callable,
  definePlugin,
  removeEventListener,
  toaster,
} from "@decky/api";
import { useEffect, useState } from "react";
import { FaGaugeHigh } from "react-icons/fa6";

/** 与 main.py 中 _build_state() 的返回值一一对应 */
interface SchedulerState {
  scheduler: string | null;
  is_lavd: boolean;
  available: string[];
  supported: boolean;
  error: string | null;
  message: string;
  auto_switch: boolean;
  notify: boolean;
  auto_active: boolean;
  saved_scheduler: string | null;
  running_game: number | null;
  game_name: string;
  euid: number;
}

/** 后端在自动切换流程中给出的阶段性结果（decky.emit("auto_result", ...)） */
interface AutoResult {
  appid: number;
  status: "skipped" | "already_lavd" | "unsupported" | "failed";
  error?: string;
}

const getState = callable<[], SchedulerState>("get_state");
const toggleScheduler = callable<[], SchedulerState>("toggle_scheduler");
const setAutoSwitch = callable<[enabled: boolean], SchedulerState>("set_auto_switch");
const setNotify = callable<[enabled: boolean], SchedulerState>("set_notify");
const gameStarted = callable<[appid: number, name: string], Record<string, never>>("game_started");
const gameStopped = callable<[], Record<string, never>>("game_stopped");

const TOAST_TITLE = "SchedToggler";
const GAME_POLL_MS = 2000;

function schedulerLabel(name: string | null): string {
  if (name === "lavd") return "LAVD";
  if (name === "none") return "官方默认";
  return name ?? "读取中…";
}

/**
 * 是否弹 Steam 通知。这个值不属于任何一个组件（自动切换的通知在面板没打开时也要受它控制），
 * 所以放在模块级，每次从后端拿到状态时同步。
 */
let notifyEnabled = true;

function applyState(next: SchedulerState) {
  notifyEnabled = next?.notify !== false;
  return next;
}

let lastToast = { body: "", at: 0 };

function toast(body: string) {
  if (!body || !notifyEnabled) return;
  // 同一条结果可能既由后端事件推送、又由本次调用的返回值带来，1 秒内的重复内容只弹一次
  const now = Date.now();
  if (body === lastToast.body && now - lastToast.at < 1000) return;
  lastToast = { body, at: now };
  toaster.toast({ title: TOAST_TITLE, body });
}

function Content() {
  const [state, setState] = useState<SchedulerState | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    getState().then(applyState).then(setState).catch((e) => console.error("[SchedToggler] get_state failed", e));
    // 后端在自动切换 / 恢复时会推送最新状态，面板开着时实时刷新
    const listener = addEventListener<[SchedulerState]>("state_changed", (next) => setState(applyState(next)));
    return () => removeEventListener("state_changed", listener);
  }, []);

  const run = async (action: () => Promise<SchedulerState>) => {
    setBusy(true);
    try {
      const next = await action();
      setState(applyState(next));
      // 手动切换 / 开关的设置结果也要通知：面板可能马上就被关掉了
      // （刚把通知关掉的那一次不会再弹，因为 applyState 已经先行生效）
      toast(next?.message);
    } catch (e) {
      console.error("[SchedToggler] backend call failed", e);
      toast(`后端调用失败：${String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const s = state;

  return (
    <>
      <PanelSection title="CPU 调度器">
        {s?.message && (
          <PanelSectionRow>
            <Field label={s.message} focusable={false} bottomSeparator="none" />
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <Field
            label="当前调度"
            description={
              s?.available.length ? `可用：${s.available.map(schedulerLabel).join(" / ")}` : undefined
            }
            focusable={false}
          >
            {/* null 状态要区分「还没读到」和「读取失败」，否则错误时一直停在「读取中…」 */}
            {s ? (s.scheduler ? schedulerLabel(s.scheduler) : "读取失败") : "读取中…"}
          </Field>
        </PanelSectionRow>

        {s && !s.supported && (
          <PanelSectionRow>
            <Field label="不可用" focusable={false}>
              {s.error ?? "当前 SteamOS 版本不支持切换 CPU 调度器"}
            </Field>
          </PanelSectionRow>
        )}

        {s?.auto_active && (
          <PanelSectionRow>
            <Field
              label="游戏自动切换中"
              description={`退出游戏后恢复为${schedulerLabel(s.saved_scheduler)}`}
              focusable={false}
            >
              LAVD
            </Field>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={!s?.supported || busy}
            description={
              s && s.euid !== 0 ? "后端未以 root 运行：切换依赖免密 sudo 配置" : undefined
            }
            onClick={() => run(toggleScheduler)}
          >
            {s?.is_lavd ? "恢复官方默认调度器" : "切换到 LAVD"}
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="自动化（实验性）">
        <PanelSectionRow>
          <ToggleField
            label="Proton 游戏自动切换"
            description="启动 Proton 游戏时切到 LAVD，退出后恢复原调度器。原生 Linux 游戏不受影响，手动切换始终优先。"
            checked={s?.auto_switch ?? false}
            disabled={busy || !s?.supported}
            onChange={(checked) => run(() => setAutoSwitch(checked))}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <Field
            label="当前游戏"
            focusable={false}
            bottomSeparator="none"
          >
            {s?.running_game ? `${s.game_name || "未知应用"} (${s.running_game})` : "未运行"}
          </Field>
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title="提示">
        <PanelSectionRow>
          <ToggleField
            label="Steam 通知"
            description="切换成功、失败以及自动切换的结果用 Steam 通知弹出。关闭后只在面板内显示。"
            checked={s?.notify ?? true}
            disabled={busy}
            onChange={(checked) => run(() => setNotify(checked))}
          />
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

export default definePlugin(() => {
  // 后端主动推送的状态变化（自动切换、恢复）在这里统一弹提示
  const stateListener = addEventListener<[SchedulerState]>("state_changed", (next) => {
    applyState(next);
    if (next?.message) toast(next.message);
  });

  // 面板没打开过之前也要知道通知开关的值，否则自动切换的提示会无视用户的设置
  getState().then(applyState).catch((e) => console.error("[SchedToggler] get_state failed", e));

  // 自动切换过程中的"没有切换"的原因：只有失败才打扰用户，其余写进控制台
  const autoListener = addEventListener<[AutoResult]>("auto_result", (result) => {
    if (result?.status === "failed") {
      toast(`自动切换到 LAVD 失败：${result.error ?? "未知错误"}`);
    } else if (result?.status === "unsupported") {
      toast(`已跳过自动切换：${result.error ?? "当前系统不支持"}`);
    } else {
      console.log("[SchedToggler] auto switch skipped", result);
    }
  });

  // 轮询 Steam 的"正在运行的游戏"。这段代码在前端启动时执行一次，不依赖面板是否打开。
  let lastAppId: number | undefined;
  const poller = setInterval(() => {
    let appId: number | undefined;
    let name = "";
    try {
      const app = Router.MainRunningApp;
      appId = Router.MainRunningAppID ?? app?.appid;
      name = app?.display_name ?? "";
    } catch (e) {
      console.warn("[SchedToggler] failed to read running app", e);
      return;
    }

    if (appId === lastAppId) return;
    const previous = lastAppId;
    lastAppId = appId;

    // 直接从游戏 A 切到游戏 B 时，先后结束 A 再开始 B
    if (previous !== undefined) {
      gameStopped().catch((e) => console.error("[SchedToggler] game_stopped failed", e));
    }
    if (appId !== undefined) {
      gameStarted(appId, name).catch((e) => console.error("[SchedToggler] game_started failed", e));
    }
  }, GAME_POLL_MS);

  return {
    name: TOAST_TITLE,
    titleView: <>{TOAST_TITLE}</>,
    content: <Content />,
    icon: <FaGaugeHigh />,
    onDismount() {
      clearInterval(poller);
      removeEventListener("state_changed", stateListener);
      removeEventListener("auto_result", autoListener);
    },
  };
});
