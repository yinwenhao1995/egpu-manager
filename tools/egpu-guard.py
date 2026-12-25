#!/usr/bin/env python3
"""黑屏守卫。

问题：从桌面切回游戏模式时，只要 eGPU 在总线上，gamescope 就会抢它当主显卡
（card1），而内屏 eDP 挂在核显（card0）上 —— 如果坞上没接显示器，屏幕就全黑。

做法：
1. 主动：会话开始的瞬间（start-gamescope-session 进程出现）就把"没有任何显示器"
   的外接卡从 PCI 总线摘掉，gamescope 只能选核显，于是根本不会黑屏。
2. 会话稳定后 rescan 把外接卡接回来 —— 画面在核显上，渲染照样能用 eGPU。
3. 兜底：万一还是被抢到了没有显示器的卡，摘卡 + 重启会话 + 接回。

安全条件：只在"外接卡上零个 connected 连接器"时动手。接了 HDMI 显示器或
AR/XR 眼镜（挂在核显的 DP 上也一样）时完全不动手。
"""
import glob
import os
import subprocess
import time

PCI = "/sys/bus/pci/devices"
DRM = "/sys/class/drm"
STATE = "/run/egpu-guard.attempts"
MAX_ATTEMPTS = 2
POLL = 0.1


def read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


def comm_of(pid):
    return read("/proc/%s/comm" % pid) or ""


def session_script_pids():
    """start-gamescope-session 的进程集合（它整个会话期间都活着，用新 pid 判断新会话）。"""
    found = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        if comm_of(entry) in ("start-gamescope", "start-gamescope-session"):
            found.add(entry)
    return found


def pids_of(name):
    result = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True)
    return {int(x) for x in result.stdout.split() if x.isdigit()}


def gamescope_pids():
    return pids_of("gamescope-wl") | pids_of("gamescope")


def held_cards(processes):
    cards = set()
    for pid in processes:
        for fd in glob.glob("/proc/%d/fd/*" % pid):
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("/dev/dri/card"):
                cards.add(os.path.basename(target))
    return cards


def connected_count(card):
    total = 0
    for status in glob.glob(DRM + "/" + card + "-*/status"):
        if read(status) == "connected":
            total += 1
    return total


def display_devices():
    """[(addr, internal, [cardN...])]"""
    found = []
    for entry in glob.glob(PCI + "/*"):
        addr = os.path.basename(entry)
        cls = read(entry + "/class")
        if not cls or not cls.startswith("0x03"):
            continue
        base = os.path.realpath(entry)
        nodes = []
        for card in glob.glob(DRM + "/card[0-9]*"):
            try:
                if os.path.realpath(card + "/device") == base:
                    nodes.append(os.path.basename(card))
            except OSError:
                pass
        internal = read(entry + "/boot_vga") == "1" or any(
            glob.glob(DRM + "/" + node + "-eDP*") for node in nodes
        )
        found.append((addr, internal, nodes))
    return found


def external_without_display():
    """外接卡里，没有任何 connected 连接器的那几张。"""
    result = []
    for addr, internal, nodes in display_devices():
        if internal:
            continue
        if not nodes:
            result.append((addr, nodes))
            continue
        if all(connected_count(node) == 0 for node in nodes):
            result.append((addr, nodes))
    return result


def remove_devices(targets):
    removed = []
    for addr, _nodes in targets:
        try:
            with open("%s/%s/remove" % (PCI, addr), "w") as handle:
                handle.write("1")
            print("[egpu-guard] 已从总线摘掉 %s" % addr, flush=True)
            removed.append(addr)
        except OSError as exc:
            print("[egpu-guard] 摘掉 %s 失败: %s" % (addr, exc), flush=True)
    return removed


def rescan(addrs, tries=12):
    """rescan 一次不一定回来（实测经常要第二次），所以重试到设备出现为止。"""
    for attempt in range(1, tries + 1):
        try:
            with open("/sys/bus/pci/rescan", "w") as handle:
                handle.write("1")
        except OSError as exc:
            print("[egpu-guard] rescan 失败: %s" % exc, flush=True)
            return False
        time.sleep(2)
        if not addrs or all(os.path.exists(PCI + "/" + addr) for addr in addrs):
            print("[egpu-guard] rescan 成功（第 %d 次），外接卡已回来" % attempt, flush=True)
            return True
    print("[egpu-guard] rescan %d 次仍未回来，可能需要手动插拔坞" % tries, flush=True)
    return False


def attempts():
    try:
        return int(read(STATE) or "0")
    except ValueError:
        return 0


def set_attempts(value):
    try:
        with open(STATE, "w") as handle:
            handle.write(str(value))
    except OSError:
        pass


def reactive_fix(bad_cards):
    """兜底：gamescope 已经抢到没有显示器的卡了。"""
    if attempts() >= MAX_ATTEMPTS:
        return
    set_attempts(attempts() + 1)
    print("[egpu-guard] 兜底：gamescope 在 %s 上但没有任何显示器" % ", ".join(sorted(bad_cards)), flush=True)
    removed = remove_devices(external_without_display())
    subprocess.run(["systemctl", "restart", "sddm.service"])
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(2)
        if gamescope_pids():
            break
    time.sleep(6)
    rescan(removed)


def main():
    print("[egpu-guard] 启动：会话开始时主动摘卡，会话稳定后接回；另有兜底纠正", flush=True)
    # 先记基线：启动时已经在跑的会话脚本不算"新会话"，否则会误摘一次
    seen_scripts = session_script_pids()
    pending_rescan = []
    ticks = 0

    while True:
        time.sleep(POLL)
        ticks += 1

        # —— 主动阶段：检测到新的会话脚本进程 ——
        scripts = session_script_pids()
        fresh = scripts - seen_scripts
        seen_scripts = scripts

        if fresh and not pending_rescan:
            targets = external_without_display()
            if targets:
                print("[egpu-guard] 会话开始，外接卡没有显示器，先摘掉", flush=True)
                removed = remove_devices(targets)
                if removed:
                    pending_rescan = removed
                    continue

        # —— 接回：gamescope 起来且稳定后再 rescan ——
        if pending_rescan:
            if ticks % 10 == 0 and gamescope_pids():
                time.sleep(3)
                rescan(pending_rescan)
                pending_rescan = []
                set_attempts(0)
            continue

        # 兜底路径已移除：在 gamescope 占着卡的时候摘设备会让之后
        # 的 re-probe 失败（sysfs 残留 / 固件加载 -4），卡一直不可用。
        # 这里只做观察，不主动干预。


main()
