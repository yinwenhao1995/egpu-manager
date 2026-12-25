const manifest = {"name":"显卡屋管家"};
const API_VERSION = 2;
const internalAPIConnection = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;
if (!internalAPIConnection) {
    throw new Error('[@decky/api]: Failed to connect to the loader as as the loader API was not initialized. This is likely a bug in Decky Loader.');
}
let api;
try {
    api = internalAPIConnection.connect(API_VERSION, manifest.name);
}
catch {
    api = internalAPIConnection.connect(1, manifest.name);
    console.warn(`[@decky/api] Requested API version ${API_VERSION} but the running loader only supports version 1. Some features may not work.`);
}
if (api._version != API_VERSION) {
    console.warn(`[@decky/api] Requested API version ${API_VERSION} but the running loader only supports version ${api._version}. Some features may not work.`);
}
const call = api.call;
const toaster = api.toaster;

const EVENT_TITLE = {
    sleep: "睡前已弹出显卡屋",
    skip: "本次未弹出",
    inhibit: "已阻止休眠",
    wake: "已唤醒",
    error: "睡眠处理失败",
};
const MODE_LABEL = {
    idle: "空闲时自动弹出（推荐）",
    always: "总是自动弹出",
    off: "不自动处理（可能睡死）",
};
const SLEEP_MODES = ["idle", "always", "off"];
const rowStyle = { marginTop: 4, fontSize: 12, opacity: 0.75 };
const sessionLine = (session) => {
    if (!session)
        return "会话探测中…";
    if (session.unit) {
        return `会话单元：${session.unit}${session.unit_source ? `（${session.unit_source}）` : ""}`;
    }
    const bits = ["会话单元：未找到"];
    if (session.gamescope_pid)
        bits.push(`gamescope ${session.gamescope_pid}`);
    if (session.steam_pid)
        bits.push(`steam ${session.steam_pid}`);
    if (session.display_manager)
        bits.push(session.display_manager);
    if (session.select)
        bits.push("有 session-select");
    return bits.join(" · ");
};
const formatProbe = (probe) => {
    if (!probe || probe.error)
        return `探测失败：${probe?.error ?? "未知"}`;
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
const Content = () => {
    const [state, setState] = SP_REACT.useState(null);
    const [busy, setBusy] = SP_REACT.useState(null);
    const [force, setForce] = SP_REACT.useState(false);
    const [probe, setProbe] = SP_REACT.useState(null);
    const lastEventRef = SP_REACT.useRef(null);
    const refresh = SP_REACT.useCallback(async () => {
        try {
            const next = await call("get_state");
            setState(next);
            const event = next.sleep?.last_event;
            if (event) {
                if (lastEventRef.current === null) {
                    // 打开面板时不回放旧事件
                    lastEventRef.current = event.id;
                }
                else if (event.id > lastEventRef.current) {
                    lastEventRef.current = event.id;
                    toaster.toast({ title: EVENT_TITLE[event.kind] ?? "睡眠事件", body: event.message });
                }
            }
        }
        catch (err) {
            console.error("[egpu-manager] get_state failed", err);
        }
    }, []);
    SP_REACT.useEffect(() => {
        void refresh();
        const timer = window.setInterval(() => void refresh(), 3000);
        return () => window.clearInterval(timer);
    }, [refresh]);
    const run = async (tag, task, after) => {
        setBusy(tag);
        try {
            const result = await task();
            after?.(result);
        }
        catch (err) {
            toaster.toast({ title: "操作失败", body: String(err?.message ?? err) });
        }
        finally {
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
        const warn = gpu.users.length > 0
            ? `注意：${gpu.users.map((u) => `${u.name}(${u.pid})`).join("、")} 正在使用它，卸载会让它们崩溃。`
            : "当前没有进程占用这张卡。";
        const desc = [
            `将卸载 ${gpu.name}（${gpu.pci}）并从 PCI 总线移除，同时撤销雷电授权——整个坞断电。`,
            warn,
            "断电后可以直接拔线。",
        ].join("\n");
        DFL.showModal(SP_REACT.createElement(DFL.ConfirmModal, { strTitle: "\u5B89\u5168\u5F39\u51FA\u663E\u5361\u5C4B", strDescription: desc, bDestructiveWarning: true, onOK: () => run("eject", () => call("eject", false, force, gpu.pci), (result) => {
                if (result?.ok) {
                    toaster.toast({ title: "已弹出", body: "整坞已断电，可以拔线了" });
                }
                else {
                    toaster.toast({ title: "弹出失败", body: result?.message ?? "未知错误" });
                }
            }), onCancel: () => { } }));
    };
    const applyMode = (mode) => {
        void run("mode", () => call("set_sleep_mode", mode), (result) => {
            if (result?.ok) {
                toaster.toast({ title: "睡眠行为已更新", body: MODE_LABEL[mode] ?? mode });
            }
            else {
                toaster.toast({ title: "设置失败", body: result?.message ?? "未知错误" });
            }
        });
    };
    const doRemote = (enable) => {
        void run(enable ? "remote-on" : "remote-off", () => call(enable ? "remote_enable" : "remote_disable"), (result) => {
            const failed = (result?.steps ?? []).filter((step) => !step.ok);
            if (failed.length > 0) {
                toaster.toast({ title: "部分步骤失败", body: failed.map((s) => s.error ?? s.step).join("；") });
            }
            else if (enable) {
                toaster.toast({ title: "已授权", body: "远程端现在可以直接连进来（含免密 sudo）" });
            }
            else {
                toaster.toast({ title: "已撤销", body: "公钥和免密规则都删掉了" });
            }
            void refresh();
        });
    };
    const doGuard = (enable) => {
        void run(enable ? "guard-on" : "guard-off", () => call("guard_set", enable), (result) => {
            if (result?.ok) {
                toaster.toast({
                    title: enable ? "黑屏自愈已开启" : "黑屏自愈已关闭",
                    body: enable ? "只在 gamescope 跑到没有显示器的卡时出手" : "",
                });
            }
            else {
                toaster.toast({ title: "设置失败", body: result?.error ?? "未知错误" });
            }
            void refresh();
        });
    };
    const doOverlay = () => {
        void run("overlay", () => call("overlay_restart"), (result) => {
            const units = (result?.steps ?? []).map((s) => s.step).join("；");
            toaster.toast({ title: "已重启性能浮层", body: units || "已重新读取系统信息" });
            void refresh();
        });
    };
    let sleepStatus = "待命";
    if (sleep?.inhibited) {
        sleepStatus = "已阻止休眠（显卡屋正在被使用）";
    }
    else if (!sleep?.monitor) {
        sleepStatus = "自动弹出不可用（监听未就绪，拦截休眠仍有效）";
    }
    else if (!gpu) {
        sleepStatus = "没有检测到显卡屋";
    }
    else {
        sleepStatus = "待命：睡前会自动弹出";
    }
    return (SP_REACT.createElement(SP_REACT.Fragment, null,
        SP_REACT.createElement(DFL.PanelSection, { title: "\u663E\u5361\u5C4B\u72B6\u6001" },
            state?.dock_powered_off && (SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u63D0\u793A" },
                    SP_REACT.createElement("span", { style: { color: "#e0a84e" } }, "\u6574\u575E\u5DF2\u65AD\u7535\uFF1A\u9700\u8981\u7269\u7406\u91CD\u63D2\u624D\u80FD\u518D\u7528\uFF0C\u91CD\u626B\u4E0D\u4F1A\u6062\u590D\u96F7\u7535\u6388\u6743")))),
            !state ? (SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BFB\u53D6\u4E2D" }, "\u2026"))) : gpu ? (SP_REACT.createElement(SP_REACT.Fragment, null,
                SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u663E\u5361" }, gpu.name)),
                SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u9A71\u52A8" },
                        gpu.driver ?? "未绑定",
                        gpu.vram_gb ? ` · ${gpu.vram_gb} GB` : "")),
                SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u5730\u5740" }, `${gpu.pci} · ${gpu.drm.join(" / ") || "无 DRM 节点"}`)),
                SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u96F7\u7535" }, gpu.thunderbolt ? `${gpu.thunderbolt.path} · ${gpu.thunderbolt.authorized ? "已授权" : "未授权"}` : "无隧道信息")),
                SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u5360\u7528" }, gpu.users.length > 0
                        ? gpu.users.map((u) => `${u.name}(${u.pid})`).join("、") +
                            ((gpu.card_users?.length ?? 0) > 0 ? "（含合成器）" : "")
                        : "无")),
                gpu.metrics && (SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u5B9E\u65F6" }, [
                        gpu.metrics.busy != null ? `负载 ${gpu.metrics.busy}%` : null,
                        gpu.metrics.temp_c != null ? `${gpu.metrics.temp_c}°C` : null,
                        gpu.metrics.power_w != null ? `${gpu.metrics.power_w}W` : null,
                        gpu.metrics.sclk_mhz != null ? `${gpu.metrics.sclk_mhz}MHz` : null,
                    ]
                        .filter(Boolean)
                        .join(" · ") || "—"))),
                gpu.metrics?.vram_used_gb != null && (SP_REACT.createElement(DFL.PanelSectionRow, null,
                    SP_REACT.createElement(DFL.Field, { label: "\u663E\u5B58" }, `${gpu.metrics.vram_used_gb} / ${gpu.vram_gb ?? "?"} GB`))))) : (SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u72B6\u6001" }, "\u672A\u68C0\u6D4B\u5230\u663E\u5361\u5C4B"))),
            state?.primary && (SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u5408\u6210 GPU" }, `${state.primary.name}（card0）`))),
            state?.warnings?.map((warning) => (SP_REACT.createElement(DFL.PanelSectionRow, { key: warning },
                SP_REACT.createElement(DFL.Field, { label: "\u63D0\u793A" },
                    SP_REACT.createElement("span", { style: { color: "#e0a84e" } }, warning)))))),
        SP_REACT.createElement(DFL.PanelSection, { title: "\u663E\u5361\u5C4B\u63A5\u5165" },
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u600E\u4E48\u7528" },
                    SP_REACT.createElement("span", { style: rowStyle },
                        "\u63D2\u4E0A\u575E\u3001\u76F4\u63A5\u542F\u52A8\u6E38\u620F\u5C31\u884C\uFF1AVulkan \u91CC\u663E\u5361\u5C4B\u662F\u7B2C\u4E00\u5F20\u5361\uFF0C\u6E38\u620F\u4F1A\u81EA\u52A8\u7528\u5B83\u3002",
                        "\n",
                        "\u4E0D\u8981\u91CD\u542F\u4F1A\u8BDD\u2014\u2014gamescope \u4F1A\u62A2\u8D70\u663E\u5361\u5C4B\u5BFC\u81F4\u9ED1\u5C4F\u3002"))),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: () => run("refresh", () => call("refresh"), () => toaster.toast({ title: "已重新扫描", body: "看上面的状态" })) }, busy === "refresh" ? "扫描中…" : "重新扫描 PCI")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: () => run("probe", () => call("probe_session"), (result) => setProbe(formatProbe(result))) }, busy === "probe" ? "探测中…" : "诊断会话")),
            probe && (SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u63A2\u6D4B" },
                    SP_REACT.createElement("span", { style: rowStyle }, probe)))),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BF4\u660E" },
                    SP_REACT.createElement("span", { style: rowStyle }, sessionLine(state?.session))))),
        SP_REACT.createElement(DFL.PanelSection, { title: "\u7761\u7720\u4FDD\u62A4" },
            SLEEP_MODES.map((mode) => (SP_REACT.createElement(DFL.PanelSectionRow, { key: mode },
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: () => applyMode(mode) }, `${sleep?.mode === mode ? "✓ " : ""}${MODE_LABEL[mode]}`)))),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u72B6\u6001" }, sleepStatus)),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BF4\u660E" },
                    SP_REACT.createElement("span", { style: rowStyle }, sleep?.mode === "always"
                        ? "不看占用，睡前一律弹出；正在跑的游戏会被终止。"
                        : sleep?.mode === "off"
                            ? "不介入睡眠，插着显卡屋睡仍可能睡死。"
                            : "没人在用时睡前自动弹出、醒来自动重扫；有游戏占用时阻止休眠并提示你退出。")))),
        SP_REACT.createElement(DFL.PanelSection, { title: "\u8FDC\u7A0B\u8BBF\u95EE" },
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u72B6\u6001" }, [
                    state?.remote?.sshd_active ? "sshd 运行中" : "sshd 未运行",
                    state?.remote?.key_installed ? "公钥已装" : "公钥未装",
                    state?.remote?.sudo_granted ? "免密 sudo 已开" : "免密 sudo 未开",
                ].join(" · "))),
            state?.remote?.command && (SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8FDE\u63A5\u4E32" },
                    SP_REACT.createElement("span", { style: rowStyle }, state.remote.command)))),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: () => doRemote(true) }, busy === "remote-on" ? "授权中…" : "一键授权远程访问")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: () => doRemote(false) }, "\u64A4\u9500\u8FDC\u7A0B\u8BBF\u95EE")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BF4\u660E" },
                    SP_REACT.createElement("span", { style: rowStyle }, "\u540E\u7AEF\u4EE5 root \u8FD0\u884C\uFF0C\u6240\u4EE5\u4E0D\u9700\u8981\u5BC6\u7801\u3002\u6388\u6743 = \u5F00 sshd + \u88C5\u516C\u94A5 + \u5199\u514D\u5BC6\u89C4\u5219\uFF1B\u64A4\u9500\u4F1A\u5168\u90E8\u56DE\u6536\u3002")))),
        SP_REACT.createElement(DFL.PanelSection, { title: "\u6027\u80FD\u6D6E\u5C42" },
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: doOverlay }, busy === "overlay" ? "重启中…" : "重启性能浮层并重读系统信息")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BF4\u660E" },
                    SP_REACT.createElement("span", { style: rowStyle }, "\u91CD\u542F mangoapp \u8FD9\u7C7B\u6D6E\u5C42\uFF0C\u5E76\u89E6\u53D1\u4E00\u6B21 DRM \u53D8\u66F4\u4E8B\u4EF6\uFF0C\u8BA9\u5B83\u91CD\u65B0\u8BFB\u663E\u5361 / \u663E\u5B58 / \u4F20\u611F\u5668\u3002")))),
        SP_REACT.createElement(DFL.PanelSection, { title: "\u9ED1\u5C4F\u81EA\u6108" },
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u72B6\u6001" },
                    state?.guard?.enabled ? "已启用" : "未启用",
                    state?.guard?.connected ? " · 坞上接着显示器/眼镜" : " · 坞上没有显示器")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null, onClick: () => doGuard(!state?.guard?.enabled) }, busy === "guard-on" || busy === "guard-off" ? "处理中…" : state?.guard?.enabled ? "关闭黑屏自愈" : "开启黑屏自愈")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BF4\u660E" },
                    SP_REACT.createElement("span", { style: rowStyle },
                        "\u53EA\u5728 gamescope \u62A2\u5230\u4E00\u5F20\u6CA1\u6709\u4EFB\u4F55\u663E\u793A\u5668\u7684\u5361\uFF08= \u9ED1\u5C4F\uFF09\u65F6\u51FA\u624B\uFF1A\u6458\u5361 \u2192 \u91CD\u542F\u4F1A\u8BDD \u2192 \u63A5\u56DE\u3002",
                        "\n",
                        "\u575E\u4E0A\u63A5\u4E86 HDMI \u663E\u793A\u5668\u6216\u773C\u955C\u65F6\u4E0D\u5E72\u9884\u2014\u2014\u90A3\u79CD\u60C5\u51B5 gamescope \u7528 eGPU \u8F93\u51FA\u624D\u662F\u5BF9\u7684\u3002")))),
        SP_REACT.createElement(DFL.PanelSection, { title: "\u5B89\u5168\u5F39\u51FA" },
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ToggleField, { label: "\u5F3A\u5236\u5F39\u51FA", description: "\u5373\u4F7F\u6709\u8FDB\u7A0B\u5360\u7528\u4E5F\u6267\u884C\uFF0C\u53EF\u80FD\u5BFC\u81F4\u6E38\u620F\u5D29\u6E83", checked: force, onChange: setForce })),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.ButtonItem, { layout: "below", disabled: busy !== null || !gpu, onClick: doEject }, busy === "eject" ? "正在卸载…" : "安全弹出显卡屋")),
            SP_REACT.createElement(DFL.PanelSectionRow, null,
                SP_REACT.createElement(DFL.Field, { label: "\u8BF4\u660E" },
                    SP_REACT.createElement("span", { style: rowStyle },
                        "\u9000\u51FA\u6E38\u620F\u540E\u76F4\u63A5\u62D4\u4E5F\u884C\uFF0C\u4E0D\u4F1A\u635F\u574F\u6570\u636E\uFF08\u575E\u91CC\u6CA1\u6709\u5B58\u50A8\uFF09\u3002",
                        "\n",
                        "\u5F39\u51FA\u9002\u5408\u300C\u4E0D\u60F3\u62D4\u3001\u53EA\u60F3\u628A\u5361\u4ECE\u7CFB\u7EDF\u91CC\u6458\u6389\u300D\uFF1B\u5F39\u51FA\u4F1A\u64A4\u9500\u96F7\u7535\u6388\u6743\uFF0C\u4E4B\u540E\u8981\u518D\u7528\u5FC5\u987B\u7269\u7406\u91CD\u63D2\u3002",
                        "\n",
                        "\u552F\u4E00\u522B\u505A\u7684\u662F\uFF1A\u5728\u7761\u7720/\u5524\u9192\u8FC7\u7A0B\u4E2D\u62D4\u3002"))))));
};
var index = DFL.definePlugin(() => ({
    name: "显卡屋管家",
    titleView: SP_REACT.createElement("div", { className: DFL.staticClasses.Title }, "\u663E\u5361\u5C4B\u7BA1\u5BB6"),
    content: SP_REACT.createElement(Content, null),
    icon: SP_REACT.createElement("span", { style: { fontSize: 20, lineHeight: "20px" } }, "\uD83D\uDD0C"),
    onDismount() { },
}));

export { index as default };
//# sourceMappingURL=index.js.map
