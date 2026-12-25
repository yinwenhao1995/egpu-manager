# eGPU Manager (显卡屋管家) — Decky plugin

[English](README.md) · [中文](README.zh-CN.md)

Utilities for SteamOS handhelds with an external GPU dock (tested on ROG Xbox Ally X + WIKO Hi GT Cube).

| Feature | Description |
|---|---|
| Status + live readings | GPU name, driver, PCI address, DRM node, processes using it, load/temperature/power/clock/VRAM |
| Safe eject | Unbind driver → remove from PCI bus → revoke Thunderbolt authorization (powers down the whole dock) |
| Sleep guard | Handles or blocks sleep that would hang the device |
| Performance overlay | Restarts overlays such as mangoapp and makes them re-read GPU info |
| Remote access | One-click sshd + key install + passwordless sudo — **no password needed** |

## Key findings (measured)

1. **With the dock attached, just launch a game — it will use the eGPU.** In Vulkan the eGPU is GPU0 (`Radeon RX 7600M XT`); DXVK/Proton picks the first physical GPU by default. Measured in game: eGPU 66–78% busy, 65W, 1798MHz; iGPU only 1%.
2. **Do not restart the graphical session while the dock is attached.** gamescope grabs the eGPU as the primary GPU (`card1`) whenever it sees it, while the internal eDP panel is on the iGPU (`card0`) → **black screen**.
3. So: **return to game mode first, then plug the dock, then launch the game**. Unplug before restarting the session.

## Install

```bash
cd ~/Downloads
unzip -o egpu-manager.zip -d ~/homebrew/plugins/
sudo systemctl restart plugin_loader
```

Back in game mode, the QAM sidebar shows 🔌 **显卡屋管家**.

## Features

### Remote access

- **Grant**: enables `sshd`, writes a fixed public key to `~/.ssh/authorized_keys`, appends a marked passwordless-sudo block to `/etc/sudoers` (backed up first; auto-restored if `visudo` validation fails)
- **Revoke**: removes both the key and the rule
- The backend runs as root, so no password prompt; the panel shows the connection string `ssh -p 22 deck@IP`

### Performance overlay

"Restart performance overlay and re-read system info" restarts user-level overlay units such as `gamescope-mangoapp.service` and triggers a DRM `change` event so overlays re-read GPU/VRAM/sensors. Use it after hot-plugging the eGPU to refresh the stale values.

### Sleep guard

| Mode | Behavior |
|---|---|
| Auto-eject while idle (default) | Nothing in use → eject before sleep; game running → block sleep and notify |
| Always auto-eject | Eject unconditionally (games are terminated) |
| Manual | No intervention (sleeping with the dock attached may hang) |

- Long-running processes such as `systemd`/`logind`/`steam` holding a DRM node do not count as "in use"
- If **gamescope is using this card as the primary GPU**, never eject (the session would go black immediately); block sleep and tell the user to unplug first instead

### Black-screen self-healing

**Problem**: switching from Desktop to Game Mode with the dock on the bus — gamescope grabs the eGPU (`card1`), internal eDP is on the iGPU (`card0`), and the dock has no display → black screen.

**Approach**: a persistent `egpu-guard.service` that acts **only at the instant the session starts**:

1. Poll every 100ms for a new `start-gamescope-session`
2. If the eGPU has **zero `connected` connectors** at that moment, remove it from the PCI bus immediately
3. gamescope then picks the iGPU → the screen is correct (measured: ready 3s after switching back, **no black screen**)
4. After gamescope starts, `rescan` brings the card back (retries; typically succeeds on tries 1–3)

Measured log:

```
01:52:27 [egpu-guard] session start, external card has no display, removing first
01:52:27 [egpu-guard] removed 0000:05:00.0 from bus
01:52:38 [egpu-guard] rescan succeeded (try 1), external card is back
```

**Won't misfire**: with an HDMI monitor or glasses connected to the dock (glasses on the iGPU's DP also count), `card1` has a `connected` connector and the service does nothing.

**Known limit**: `rescan` is flaky on this machine, sometimes needs 2–3 tries (12 retries built in). If the card really doesn't come back, **unplug and replug the dock** (a fresh enumeration probes cleanly).

### What happens if you just unplug the dock

- **No data loss**: there is no storage in the dock; `lsblk` shows only the internal disk
- The hardware declares `Surprise+` hot-plug; historical logs show clean disconnects
- A running game crashes (Vulkan device lost); occasionally leaves zombie processes and needs a Steam restart
- ⚠️ **The one thing not to do**: unplug during sleep/wake

### Safe eject

Unbind the driver → remove from PCI bus → revoke Thunderbolt authorization. **You must physically replug to use it again** (revoked authorization makes the device node disappear, rescan can't help); the panel shows a yellow warning.

## Known issues

- **Rebinding `amdgpu` after unbind fails**: `probe with driver amdgpu failed with error -17 (EEXIST)` — leftover sysfs nodes prevent rebinding, and the GPU needs a **reboot**. The "remove eGPU at boot then rebind" approach was dropped — don't use `unbind`/`bind`.
- Suspend hangs at `PM: suspend entry (s2idle)` with the eGPU present, so the sleep guard is on by default.
- "Restart session" actions were removed from the plugin: they only make gamescope grab the card and go black.

## Development

```bash
pnpm install
pnpm run build      # produces dist/index.js
pnpm run typecheck
python3 tests/test_logic.py   # 36 offline logic tests (fake sysfs)
```

`main.py` uses only stdlib + sysfs/systemctl; `src/index.tsx` is the QAM panel.

## References & related repositories

- Decky Loader — https://github.com/SteamDeckHomebrew/decky-loader
- `@decky/api` / `@decky/ui` — provided by Decky Loader
- gamescope — https://github.com/ValveSoftware/gamescope
- MangoHud / mangoapp — https://github.com/flightlessmango/MangoHud
- Linux kernel amdgpu driver docs — https://docs.kernel.org/gpu/amdgpu/index.html
- systemd suspend / logind — https://www.freedesktop.org/software/systemd/man/latest/systemd-suspend.service.html
- This repo's docs: `docs/ai-ssh-debug-guide.md`, `docs/video-script.md`, `docs/ai-video-production-guide.md`, `docs/narration-tts.txt`
