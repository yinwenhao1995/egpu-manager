import React, { FC, useCallback, useEffect, useRef, useState } from "react";
import {
  ButtonItem,
  ConfirmModal,
  Field,
  PanelSection,
  PanelSectionRow,
  ToggleField,
  definePlugin,
  showModal,
  staticClasses,
} from "@decky/ui";
import { call, toaster } from "@decky/api";

interface GpuMetrics {
  busy?: number;
  temp_c?: number;
  power_w?: number;
  sclk_mhz?: number;
  vram_used_gb?: number;
}

interface Gpu {
  pci: string;
  name: string;
  driver: string | null;
  drm: string[];
  connectors?: string[];
  internal?: boolean;
  boot_vga: boolean;
  vram_gb: number | null;
  thunderbolt: { path: string; authorized: boolean } | null;
  users: { pid: number; name: string; nodes?: string[] }[];
  card_users?: { pid: number; name: string; nodes?: string[] }[];
  metrics: GpuMetrics | null;
}

interface SessionInfo {
  unit?: string | null;
  unit_source?: string | null;
  select?: string | null;
  gamescope?: boolean;
  gamescope_pid?: number | null;
  steam_pid?: number | null;
  display_manager?: string | null;
}

interface SleepEvent {
  id: number;
  kind: string;
  message: string;
  at: number;
}

interface SleepInfo {
  mode: "off" | "idle" | "always";
  monitor: boolean;
  inhibited: boolean;
  inhibitor_available: boolean;
  last_event: SleepEvent | null;
}

interface RemoteInfo {
  user: string;
  sshd_active: boolean;
  sshd_unit: string | null;
  key_installed: boolean;
  sudo_granted: boolean;
  ips: { iface: string; ip: string }[];
  command: string | null;
  steps?: Step[];
  ok?: boolean;
}

interface DelayInfo {
  installed: boolean;
  enabled: boolean;
  active: boolean;
  ok?: boolean;
  error?: string | null;
}

interface GuardInfo {
  installed: boolean;
  enabled: boolean;
  active: boolean;
  connected: boolean;
  ok?: boolean;
  error?: string | null;
}

interface Step {
  step: string;
  ok: boolean;
  error?: string | null;
}

interface State {
  ok: boolean;
  egpu: Gpu | null;
  others: Gpu[];
  internal: Gpu[];
  primary: { pci: string; name: string } | null;
  session: SessionInfo;
  sleep: SleepInfo;
  remote: RemoteInfo;
  delay: DelayInfo;
  guard: GuardInfo;
  steps?: Step[];
  dock_powered_off: boolean;
  warnings: string[];
  message?: string;
}

interface EjectResult {
  ok: boolean;
  message: string;
  steps?: { step: string; ok: boolean; error?: string }[];
}

const EVENT_TITLE: Record<string, string> = {
  sleep: "睡前已弹出显卡屋",
  skip: "本次未弹出",
  inhibit: "已阻止休眠",
  wake: "已唤醒",
  error: "睡眠处理失败",
};

const MODE_LABEL: Record<string, string> = {
  idle: "空闲时自动弹出（推荐）",
  always: "总是自动弹出",
  off: "不自动处理（可能睡死）",
};

const SLEEP_MODES = ["idle", "always", "off"];

const rowStyle = { marginTop: 4, fontSize: 12, opacity: 0.75 };

const sessionLine = (session?: SessionInfo | null): string => {
  if (!session) return "会话探测中…";
  if (session.unit) {
    return `会话单元：${session.unit}${session.unit_source ? `（${session.unit_source}）` : ""}`;
  }
  const bits = ["会话单元：未找到"];
  if (session.gamescope_pid) bits.push(`gamescope ${session.gamescope_pid}`);
  if (session.steam_pid) bits.push(`steam ${session.steam_pid}`);
  if (session.display_manager) bits.push(session.display_manager);
  if (session.select) bits.push("有 session-select");
  return bits.join(" · ");
};

const formatProbe = (probe: any): string => {
  if (!probe || probe.error) return `探测失败：${probe?.error ?? "未知"}`;
  const head = [
    `单元 ${probe.unit ?? "未找到"}${probe.unit_source ? `（${probe.unit_source}）` : ""}`,
    `gamescope ${probe.gamescope_pids?.length ? probe.gamescope_pids[0] : "—"}`,
    `steam ${probe.steam_pids?.length ? probe.steam_pids[0] : "—"}`,
    `dm ${probe.display_manager ?? "—"}`,
    `select ${probe.select ? "有" : "无"}`,
  ].join(" · ");
  const known = Object.entries(probe.known_units ?? {})
    .map(([key, value]) => `${String(key).replace(".service", "")}=${value ?? "无"}`)
    .join(" ");
  return `${head}\n候选：${known || "—"}`;
};

const Content: FC = () => {
  const [state, setState] = useState<State | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [force, setForce] = useState(false);
  const [probe, setProbe] = useState<string | null>(null);
  const lastEventRef = useRef<number | null>(null);

  const refresh = useCallback(async () => {
    try {
      const next = await call<[], State>("get_state");
      setState(next);
      const event = next.sleep?.last_event;
      if (event) {
        if (lastEventRef.current === null) {
          // 打开面板时不回放旧事件
          lastEventRef.current = event.id;
        } else if (event.id > lastEventRef.current) {
          lastEventRef.current = event.id;
          toaster.toast({ title: EVENT_TITLE[event.kind] ?? "睡眠事件", body: event.message });
        }
      }
    } catch (err) {
      console.error("[egpu-manager] get_state failed", err);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 3000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const run = async (tag: string, task: () => Promise<any>, after?: (result: any) => void) => {
    setBusy(tag);
    try {
      const result = await task();
      after?.(result);
    } catch (err: any) {
      toaster.toast({ title: "操作失败", body: String(err?.message ?? err) });
    } finally {
      setBusy(null);
      window.setTimeout(() => void refresh(), 1200);
    }
  };

  const gpu = state?.egpu ?? null;
  const sleep = state?.sleep;

  const doEject = () => {
    if (!gpu) {
      toaster.toast({ title: "没有显卡屋", body: "先插上坞，等系统枚举到再试" });
      return;
    }
    const warn =
      gpu.users.length > 0
        ? `注意：${gpu.users.map((u) => `${u.name}(${u.pid})`).join("、")} 正在使用它，卸载会让它们崩溃。`
        : "当前没有进程占用这张卡。";
    const desc = [
      `将卸载 ${gpu.name}（${gpu.pci}）并从 PCI 总线移除，同时撤销雷电授权——整个坞断电。`,
      warn,
      "断电后可以直接拔线。",
    ].join("\n");

    showModal(
      <ConfirmModal
        strTitle="安全弹出显卡屋"
        strDescription={desc}
        bDestructiveWarning={true}
        onOK={() =>
          run(
            "eject",
            () => call<[boolean, boolean, string], EjectResult>("eject", false, force, gpu.pci),
            (result) => {
              if (result?.ok) {
                toaster.toast({ title: "已弹出", body: "整坞已断电，可以拔线了" });
              } else {
                toaster.toast({ title: "弹出失败", body: result?.message ?? "未知错误" });
              }
            },
          )
        }
        onCancel={() => {}}
      />,
    );
  };

  const applyMode = (mode: string) => {
    void run(
      "mode",
      () => call<[string], { ok: boolean; message?: string }>("set_sleep_mode", mode),
      (result) => {
        if (result?.ok) {
          toaster.toast({ title: "睡眠行为已更新", body: MODE_LABEL[mode] ?? mode });
        } else {
          toaster.toast({ title: "设置失败", body: result?.message ?? "未知错误" });
        }
      },
    );
  };

  const doRemote = (enable: boolean) => {
    void run(
      enable ? "remote-on" : "remote-off",
      () => call<[], State>(enable ? "remote_enable" : "remote_disable"),
      (result) => {
        const failed = (result?.steps ?? []).filter((step) => !step.ok);
        if (failed.length > 0) {
          toaster.toast({ title: "部分步骤失败", body: failed.map((s) => s.error ?? s.step).join("；") });
        } else if (enable) {
          toaster.toast({ title: "已授权", body: "远程端现在可以直接连进来（含免密 sudo）" });
        } else {
          toaster.toast({ title: "已撤销", body: "公钥和免密规则都删掉了" });
        }
        void refresh();
      },
    );
  };

  const doGuard = (enable: boolean) => {
    void run(
      enable ? "guard-on" : "guard-off",
      () => call<[boolean], GuardInfo>("guard_set", enable),
      (result) => {
        if (result?.ok) {
          toaster.toast({
            title: enable ? "黑屏自愈已开启" : "黑屏自愈已关闭",
            body: enable ? "只在 gamescope 跑到没有显示器的卡时出手" : "",
          });
        } else {
          toaster.toast({ title: "设置失败", body: result?.error ?? "未知错误" });
        }
        void refresh();
      },
    );
  };

  const doOverlay = () => {
    void run(
      "overlay",
      () => call<[], State & { steps?: Step[] }>("overlay_restart"),
      (result) => {
        const units = (result?.steps ?? []).map((s) => s.step).join("；");
        toaster.toast({ title: "已重启性能浮层", body: units || "已重新读取系统信息" });
        void refresh();
      },
    );
  };

  const doDelay = (enable: boolean) => {
    void run(
      enable ? "delay-on" : "delay-off",
      () => call<[boolean], DelayInfo>("delay_set", enable),
      (result) => {
        if (result?.ok) {
          toaster.toast({
            title: enable ? "开机保险已启用" : "开机保险已停用",
            body: enable ? "下次开机：先摘 eGPU → 会话起来 → 再绑回" : "恢复默认行为",
          });
        } else {
          toaster.toast({ title: "设置失败", body: result?.error ?? "未知错误" });
        }
        void refresh();
      },
    );
  };

  let sleepStatus = "待命";
  if (sleep?.inhibited) {
    sleepStatus = "已阻止休眠（显卡屋正在被使用）";
  } else if (!sleep?.monitor) {
    sleepStatus = "自动弹出不可用（监听未就绪，拦截休眠仍有效）";
  } else if (!gpu) {
    sleepStatus = "没有检测到显卡屋";
  } else {
    sleepStatus = "待命：睡前会自动弹出";
  }

  return (
    <>
      <PanelSection title="显卡屋状态">
        {state?.dock_powered_off && (
          <PanelSectionRow>
            <Field label="提示">
              <span style={{ color: "#e0a84e" }}>整坞已断电：需要物理重插才能再用，重扫不会恢复雷电授权</span>
            </Field>
          </PanelSectionRow>
        )}
        {!state ? (
          <PanelSectionRow>
            <Field label="读取中">…</Field>
          </PanelSectionRow>
        ) : gpu ? (
          <>
            <PanelSectionRow>
              <Field label="显卡">{gpu.name}</Field>
            </PanelSectionRow>
            <PanelSectionRow>
              <Field label="驱动">
                {gpu.driver ?? "未绑定"}
                {gpu.vram_gb ? ` · ${gpu.vram_gb} GB` : ""}
              </Field>
            </PanelSectionRow>
            <PanelSectionRow>
              <Field label="地址">{`${gpu.pci} · ${gpu.drm.join(" / ") || "无 DRM 节点"}`}</Field>
            </PanelSectionRow>
            <PanelSectionRow>
              <Field label="雷电">{gpu.thunderbolt ? `${gpu.thunderbolt.path} · ${gpu.thunderbolt.authorized ? "已授权" : "未授权"}` : "无隧道信息"}</Field>
            </PanelSectionRow>
            <PanelSectionRow>
              <Field label="占用">
                {gpu.users.length > 0
                  ? gpu.users.map((u) => `${u.name}(${u.pid})`).join("、") +
                    ((gpu.card_users?.length ?? 0) > 0 ? "（含合成器）" : "")
                  : "无"}
              </Field>
            </PanelSectionRow>
            {gpu.metrics && (
              <PanelSectionRow>
                <Field label="实时">
                  {[
                    gpu.metrics.busy != null ? `负载 ${gpu.metrics.busy}%` : null,
                    gpu.metrics.temp_c != null ? `${gpu.metrics.temp_c}°C` : null,
                    gpu.metrics.power_w != null ? `${gpu.metrics.power_w}W` : null,
                    gpu.metrics.sclk_mhz != null ? `${gpu.metrics.sclk_mhz}MHz` : null,
                  ]
                    .filter(Boolean)
                    .join(" · ") || "—"}
                </Field>
              </PanelSectionRow>
            )}
            {gpu.metrics?.vram_used_gb != null && (
              <PanelSectionRow>
                <Field label="显存">{`${gpu.metrics.vram_used_gb} / ${gpu.vram_gb ?? "?"} GB`}</Field>
              </PanelSectionRow>
            )}
          </>
        ) : (
          <PanelSectionRow>
            <Field label="状态">未检测到显卡屋</Field>
          </PanelSectionRow>
        )}
        {state?.primary && (
          <PanelSectionRow>
            <Field label="合成 GPU">{`${state.primary.name}（card0）`}</Field>
          </PanelSectionRow>
        )}
        {state?.warnings?.map((warning) => (
          <PanelSectionRow key={warning}>
            <Field label="提示">
              <span style={{ color: "#e0a84e" }}>{warning}</span>
            </Field>
          </PanelSectionRow>
        ))}
      </PanelSection>
      <PanelSection title="显卡屋接入">
        <PanelSectionRow>
          <Field label="怎么用">
            <span style={rowStyle}>
              插上坞、直接启动游戏就行：Vulkan 里显卡屋是第一张卡，游戏会自动用它。
              {"\n"}不要重启会话——gamescope 会抢走显卡屋导致黑屏。
            </span>
          </Field>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy !== null} onClick={() => run("refresh", () => call<[], State>("refresh"), () => toaster.toast({ title: "已重新扫描", body: "看上面的状态" }))}>
            {busy === "refresh" ? "扫描中…" : "重新扫描 PCI"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy !== null}
            onClick={() =>
              run("probe", () => call<[], any>("probe_session"), (result) => setProbe(formatProbe(result)))
            }
          >
            {busy === "probe" ? "探测中…" : "诊断会话"}
          </ButtonItem>
        </PanelSectionRow>
        {probe && (
          <PanelSectionRow>
            <Field label="探测">
              <span style={rowStyle}>{probe}</span>
            </Field>
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <Field label="说明">
            <span style={rowStyle}>{sessionLine(state?.session)}</span>
          </Field>
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title="睡眠保护">
        {SLEEP_MODES.map((mode) => (
          <PanelSectionRow key={mode}>
            <ButtonItem
              layout="below"
              disabled={busy !== null}
              onClick={() => applyMode(mode)}
            >
              {`${sleep?.mode === mode ? "✓ " : ""}${MODE_LABEL[mode]}`}
            </ButtonItem>
          </PanelSectionRow>
        ))}
        <PanelSectionRow>
          <Field label="状态">{sleepStatus}</Field>
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="说明">
            <span style={rowStyle}>
              {sleep?.mode === "always"
                ? "不看占用，睡前一律弹出；正在跑的游戏会被终止。"
                : sleep?.mode === "off"
                  ? "不介入睡眠，插着显卡屋睡仍可能睡死。"
                  : "没人在用时睡前自动弹出、醒来自动重扫；有游戏占用时阻止休眠并提示你退出。"}
            </span>
          </Field>
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title="远程访问">
        <PanelSectionRow>
          <Field label="状态">
            {[
              state?.remote?.sshd_active ? "sshd 运行中" : "sshd 未运行",
              state?.remote?.key_installed ? "公钥已装" : "公钥未装",
              state?.remote?.sudo_granted ? "免密 sudo 已开" : "免密 sudo 未开",
            ].join(" · ")}
          </Field>
        </PanelSectionRow>
        {state?.remote?.command && (
          <PanelSectionRow>
            <Field label="连接串">
              <span style={rowStyle}>{state.remote.command}</span>
            </Field>
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy !== null} onClick={() => doRemote(true)}>
            {busy === "remote-on" ? "授权中…" : "一键授权远程访问"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy !== null} onClick={() => doRemote(false)}>
            撤销远程访问
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="说明">
            <span style={rowStyle}>后端以 root 运行，所以不需要密码。授权 = 开 sshd + 装公钥 + 写免密规则；撤销会全部回收。</span>
          </Field>
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title="性能浮层">
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy !== null} onClick={doOverlay}>
            {busy === "overlay" ? "重启中…" : "重启性能浮层并重读系统信息"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="说明">
            <span style={rowStyle}>重启 mangoapp 这类浮层，并触发一次 DRM 变更事件，让它重新读显卡 / 显存 / 传感器。</span>
          </Field>
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title="黑屏自愈">
        <PanelSectionRow>
          <Field label="状态">
            {state?.guard?.enabled ? "已启用" : "未启用"}
            {state?.guard?.connected ? " · 坞上接着显示器/眼镜" : " · 坞上没有显示器"}
          </Field>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy !== null} onClick={() => doGuard(!state?.guard?.enabled)}>
            {busy === "guard-on" || busy === "guard-off" ? "处理中…" : state?.guard?.enabled ? "关闭黑屏自愈" : "开启黑屏自愈"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="说明">
            <span style={rowStyle}>
              只在 gamescope 抢到一张没有任何显示器的卡（= 黑屏）时出手：摘卡 → 重启会话 → 接回。
              {"\n"}坞上接了 HDMI 显示器或眼镜时不干预——那种情况 gamescope 用 eGPU 输出才是对的。
            </span>
          </Field>
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title="安全弹出">
        <PanelSectionRow>
          <ToggleField label="强制弹出" description="即使有进程占用也执行，可能导致游戏崩溃" checked={force} onChange={setForce} />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy !== null || !gpu} onClick={doEject}>
            {busy === "eject" ? "正在卸载…" : "安全弹出显卡屋"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <Field label="说明">
            <span style={rowStyle}>
              退出游戏后直接拔也行，不会损坏数据（坞里没有存储）。
              {"\n"}弹出适合「不想拔、只想把卡从系统里摘掉」；弹出会撤销雷电授权，之后要再用必须物理重插。
              {"\n"}唯一别做的是：在睡眠/唤醒过程中拔。
            </span>
          </Field>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
};

export default definePlugin(() => ({
  name: "显卡屋管家",
  titleView: <div className={staticClasses.Title}>显卡屋管家</div>,
  content: <Content />,
  icon: <span style={{ fontSize: 20, lineHeight: "20px" }}>🔌</span>,
  onDismount() {},
}));
