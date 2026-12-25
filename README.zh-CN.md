# 显卡屋管家（Decky 插件）

[English](README.md) · [中文](README.zh-CN.md)

给 SteamOS 掌机（本机实测：ROG Xbox Ally X + WIKO Hi GT Cube 显卡屋）做这几件事：

| 功能 | 说明 |
|---|---|
| 状态 + 实时读数 | 显卡名、驱动、PCI 地址、DRM 节点、占用进程、负载/温度/功耗/频率/显存 |
| 安全弹出 | 解绑驱动 → 从 PCI 总线移除 → 撤销雷电授权（整坞断电） |
| 睡眠保护 | 睡前自动处理 / 拦住会导致睡死的睡眠 |
| 性能浮层 | 重启 mangoapp 之类浮层并让上层重新读显卡信息 |
| 远程访问 | 一键开 sshd + 装公钥 + 免密 sudo，**不需要输入密码** |

## 最重要的结论（实测）

1. **插上坞、直接启动游戏，游戏就会用显卡屋**。Vulkan 里 eGPU 是 GPU0（`Radeon RX 7600M XT`），DXVK/Proton 默认取第一张物理卡。实测游戏运行时 eGPU 占用 66–78%、功耗 65W、频率 1798MHz，核显只有 1%。
2. **不要在坞插着的情况下重启图形会话**。gamescope 只要看到 eGPU 就抢它当主显卡（`card1`），而内屏 eDP 挂在核显（`card0`）上 → **黑屏**。
3. 所以：**先回游戏模式，再插坞，再启动游戏**。要重启会话就先拔坞。

## 安装

```bash
cd ~/Downloads
unzip -o egpu-manager.zip -d ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

回游戏模式，QAM 左栏出现 🔌 **显卡屋管家**。

## 功能说明

### 远程访问

- **一键授权**：开 `sshd`、把固定公钥写进 `~/.ssh/authorized_keys`、往 `/etc/sudoers` 追加一段带标记的免密规则（写入前备份，`visudo` 校验不过自动还原）
- **撤销**：把公钥和规则都删掉
- 后端以 root 运行，所以整个过程**不需要输入密码**；面板会显示 `ssh -p 22 deck@IP` 连接串

### 性能浮层

「重启性能浮层并重读系统信息」会重启 `gamescope-mangoapp.service` 一类的用户级浮层单元，并触发一次 DRM `change` 事件，让上层重新读显卡 / 显存 / 传感器。热插拔 eGPU 之后浮层显示的还是旧卡，用这个按钮刷新。

### 睡眠保护

| 模式 | 行为 |
|---|---|
| 空闲时自动弹出（默认） | 没人在用 → 睡前弹出；有游戏在跑 → 拦睡眠并提示 |
| 总是自动弹出 | 不看占用一律弹出（游戏会被终止） |
| 不自动处理 | 不介入（插着坞睡可能睡死） |

- `systemd`/`logind`/`steam` 这类常驻进程打开 DRM 节点不算"占用"，不会误判
- 如果 **gamescope 正把这张卡当主显卡用**，绝不弹出（弹了会话立刻黑屏），改为拦睡眠并提示先拔坞


### 黑屏自愈

**问题**：从桌面模式切回游戏模式时，只要坞在总线上，gamescope 就会抢走 eGPU（`card1`）；而内屏 eDP 挂在核显（`card0`）上，坞上又没接显示器 → 屏幕全黑。

**做法**：常驻服务 `egpu-guard.service`，**只在会话启动的那一瞬间**动手：

1. 以 100ms 轮询等待 `start-gamescope-session` 出现（新会话）
2. 如果此时外接卡上**零个 `connected` 连接器**，立刻把卡从 PCI 总线摘掉
3. gamescope 只能选核显 → 画面直接正常（实测切回后 3 秒就已就绪，**没有黑屏**）
4. gamescope 起来后 `rescan` 把卡接回来（会重试，实测第 1–3 次成功）

实测日志：

```
01:52:27 [egpu-guard] 会话开始，外接卡没有显示器，先摘掉
01:52:27 [egpu-guard] 已从总线摘掉 0000:05:00.0
01:52:38 [egpu-guard] rescan 成功（第 1 次），外接卡已回来
```

**不会误伤**：坞上接了 HDMI 显示器或眼镜（眼镜挂核显 DP 上也一样）时，`card1` 有 `connected` 连接器，服务完全不动手。

**已知边界**：`rescan` 在这台机器上不稳定，偶尔要试 2–3 次（已内置重试 12 次）。万一真的没回来，**拔插一次坞**即可（物理重插是全新枚举，probe 干净）。

### 直接拔坞会怎样

- **不会损坏数据**：坞里没有存储设备，`lsblk` 里只有内置盘
- 硬件声明支持 `Surprise+` 热插拔，历史日志里拔插都是干净断开
- 正在跑的游戏会崩（Vulkan device lost），偶尔留下僵尸进程需要重启 Steam
- ⚠️ **唯一别做的**：在睡眠/唤醒过程中拔

### 安全弹出

解绑驱动 → 从 PCI 总线移除 → 撤销雷电授权。**之后要再用必须物理重插**（授权撤销后设备节点会消失，rescan 救不回来），面板会黄字提示。

## 已知问题

- **`amdgpu` 解绑后重新绑定会失败**：`probe with driver amdgpu failed with error -17 (EEXIST)`，残留的 sysfs 节点让重绑不上，显卡要**重启**才能恢复。因此"开机时先摘 eGPU 再绑回"的方案被撤掉了——别用 `unbind`/`bind` 这对操作。
- 睡眠挂起会死在 `PM: suspend entry (s2idle)`（eGPU 在位时），所以睡眠保护默认开启。
- 「重启会话」类操作已从插件移除：它们只会让 gamescope 抢卡黑屏。

## 开发

```bash
pnpm install
pnpm run build      # 产出 dist/index.js
pnpm run typecheck
python3 tests/test_logic.py   # 36 条离线逻辑测试（假 sysfs）
```

`main.py` 纯 stdlib + sysfs/systemctl；`src/index.tsx` 是 QAM 面板。

## 参考资料与相关仓库

- Decky Loader —— https://github.com/SteamDeckHomebrew/decky-loader
- `@decky/api` / `@decky/ui` —— 由 Decky Loader 提供
- gamescope —— https://github.com/ValveSoftware/gamescope
- MangoHud / mangoapp —— https://github.com/flightlessmango/MangoHud
- Linux 内核 amdgpu 驱动文档 —— https://docs.kernel.org/gpu/amdgpu/index.html
- systemd 睡眠 / logind —— https://www.freedesktop.org/software/systemd/man/latest/systemd-suspend.service.html
- 本仓库文档：`docs/ai-ssh-debug-guide.md`、`docs/video-script.md`、`docs/ai-video-production-guide.md`、`docs/narration-tts.txt`
