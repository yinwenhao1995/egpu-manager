#!/usr/bin/env python3
"""开机时把外接显卡"推迟"到游戏模式会话起来之后再接入。

原因：gamescope 只要看到 eGPU 存在就抢它当主显卡（card1），
而内屏 eDP 挂在核显（card0）上 → 屏幕全黑。
所以要在 gamescope 启动前把外接卡从驱动上摘掉，等它稳定后再绑回去。

用法：
  egpu-delay.py            正常执行（开机服务用）
  egpu-delay.py --dry-run  只打印会做什么，不动物件
  egpu-delay.py --now      不管会话，立刻摘掉（调试用）
"""

import glob
import os
import subprocess
import sys
import time

PCI = "/sys/bus/pci/devices"
DRM = "/sys/class/drm"

MAX_WAIT = 180      # 最多等这么久就让步，避免永久卡住
POLL = 0.5


def out(message):
    print("[egpu-delay] %s" % message, flush=True)


def read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def display_devices():
    """返回 [(addr, is_internal, nodes)]"""
    found = []
    for entry in glob.glob(os.path.join(PCI, "*")):
        addr = os.path.basename(entry)
        cls = read(os.path.join(entry, "class"))
        if not cls or not cls.startswith("0x03"):
            continue
        try:
            base = os.path.realpath(entry)
        except OSError:
            continue
        nodes = []
        for card in glob.glob(os.path.join(DRM, "card[0-9]*")):
            try:
                if os.path.realpath(os.path.join(card, "device")) == base:
                    nodes.append(os.path.basename(card))
            except OSError:
                pass
        # 内建判据：挂着 eDP（本机内屏）连接器，或者 boot_vga=1
        internal = read(os.path.join(entry, "boot_vga")) == "1" or any(
            glob.glob(os.path.join(DRM, node + "-eDP*")) for node in nodes
        )
        found.append((addr, internal, nodes))
    return found


def external_devices():
    return [item for item in display_devices() if not item[1]]


def has_internal():
    return any(item[1] for item in display_devices())


def driver_of(addr):
    link = os.path.join(PCI, addr, "driver")
    if not os.path.islink(link):
        return None
    try:
        return os.path.realpath(link)
    except OSError:
        return None


def bind_state(addr):
    return "bound" if driver_of(addr) else "unbound"


def unbind(addr, dry):
    driver = driver_of(addr)
    if not driver:
        return False
    if dry:
        out("would unbind %s from %s" % (addr, os.path.basename(driver)))
        return True
    try:
        with open(os.path.join(driver, "unbind"), "w", encoding="utf-8") as handle:
            handle.write(addr)
    except OSError as exc:
        out("unbind %s failed: %s" % (addr, exc))
        return False
    out("unbound %s from %s" % (addr, os.path.basename(driver)))
    return True


def bind(addr, dry):
    if driver_of(addr):
        return True
    path = os.path.join(PCI, addr, "driver_override")
    candidates = ["amdgpu"]
    if not dry:
        # driver_override 让内核用指定驱动 probe
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(candidates[0])
        except OSError:
            pass
    for driver in candidates:
        node = "/sys/bus/pci/drivers/%s/bind" % driver
        if not os.path.exists(node):
            continue
        if dry:
            out("would bind %s to %s" % (addr, driver))
            return True
        try:
            with open(node, "w", encoding="utf-8") as handle:
                handle.write(addr)
            out("bound %s to %s" % (addr, driver))
            return True
        except OSError as exc:
            out("bind %s to %s failed: %s" % (addr, driver, exc))
    return False


def gamescope_running():
    code = subprocess.run(["pgrep", "-x", "gamescope-wl"], capture_output=True).returncode
    if code == 0:
        return True
    return subprocess.run(["pgrep", "-x", "gamescope"], capture_output=True).returncode == 0


def main():
    dry = "--dry-run" in sys.argv
    ignore_session = "--now" in sys.argv

    if not has_internal():
        out("没有内建显卡，什么都没做")
        return 0

    initial = external_devices()
    if not initial:
        out("没有外接显卡，什么都没做")
        return 0
    out("外接显示设备: %s" % ", ".join("%s(%s)" % (a, ",".join(n) or "-") for a, _, n in initial))

    # 阶段一：会话起来之前，持续把外接卡从驱动上摘掉
    if not ignore_session:
        deadline = time.time() + MAX_WAIT
        while time.time() < deadline:
            if gamescope_running():
                break
            for addr, _, _ in external_devices():
                unbind(addr, dry)
            time.sleep(POLL)
        else:
            out("等 gamescope 超时，仍会继续绑定外接卡")

    # 阶段二：会话稳定后绑回去
    time.sleep(3)
    for addr, _, _ in external_devices():
        bind(addr, dry)

    out("完成，外接卡状态: %s" % ", ".join(
        "%s=%s" % (addr, bind_state(addr)) for addr, _, _ in external_devices()
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
