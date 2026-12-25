"""显卡屋管家 (eGPU Manager) — Decky Loader 后端。

场景：AMD eGPU + USB4/雷电 的 SteamOS 掌机。
插上坞之后内核其实已经枚举（lspci 可见），真正卡住的是用户态图形会话：
已经在跑的 gamescope 不会重新接管新出现的 DRM 设备。
所以核心动作是「重启图形会话 / 自动走一遍桌面往返」，
另外提供安全弹出：解绑驱动 -> 从 PCI 总线移除 ->（可选）撤销雷电授权。

睡眠保护（监听 logind 的 PrepareForSleep）：
  * off    不自动处理，保持原样
  * idle   空闲时自动弹出再睡；有进程在用它时用 logind inhibitor 拦住睡眠
  * always 不看占用，一律弹出（游戏会被终止）
唤醒后自动 rescan，只发事件提示，不自动重启会话。

Decky 以 root 运行本后端，所以 sysfs 写入和 systemd 操作不需要额外提权。
"""

import asyncio
import glob
import json
import os
import pwd
import re
import shutil
import subprocess
import threading
import time

import decky

PCI_DIR = "/sys/bus/pci/devices"
DRM_DIR = "/sys/class/drm"
TB_DIR = "/sys/bus/thunderbolt/devices"

CLASS_DISPLAY = 0x03          # class 高字节 0x03 = 显示控制器
CLASS_AUDIO = 0x040300        # 显卡上的 HDMI 音频功能

SESSION_UNITS = (
    "gamescope-session-plus@gamescope.service",
    "gamescope-session.service",
    "steam-session.service",
)

DISPLAY_MANAGERS = ("sddm.service", "gdm.service", "lightdm.service")

# 整坞断电后（雷电授权被撤销）只有物理重插能恢复，前端要提示
_DOCK_STATE = {"powered_off": False}
_SESSION_CACHE = {"at": 0.0, "value": None}
SESSION_CACHE_TTL = 15.0

SLEEP_MODES = ("off", "idle", "always")
DEFAULT_SLEEP_MODE = "idle"

DBUS_RULE = (
    "type='signal',interface='org.freedesktop.login1.Manager',"
    "member='PrepareForSleep'"
)

PCI_ADDR_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def log(level, message):
    try:
        getattr(decky.logger, level)(message)
    except Exception:
        print("[egpu-manager] %s" % message, flush=True)


def _read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _write(path, value):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(value))


def _run(args, timeout=20):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _launch_detached(command):
    """脱离父进程执行，保证 RPC 能先回给前端，会话重启不会吞掉返回值。"""
    with open(os.devnull, "wb") as devnull:
        subprocess.Popen(
            ["/bin/sh", "-c", command],
            stdin=devnull,
            stdout=devnull,
            stderr=devnull,
            start_new_session=True,
        )


# --------------------------------------------------------------------------
# sysfs 探测
# --------------------------------------------------------------------------

def _pci_addresses():
    found = []
    for path in glob.glob(os.path.join(PCI_DIR, "*")):
        name = os.path.basename(path)
        if PCI_ADDR_RE.match(name):
            found.append(name)
    found.sort()
    return found


def _pci_class(addr):
    raw = _read(os.path.join(PCI_DIR, addr, "class"))
    if not raw:
        return None
    try:
        return int(raw, 16)
    except ValueError:
        return None


def _driver(addr):
    link = os.path.join(PCI_DIR, addr, "driver")
    try:
        if not os.path.islink(link):
            return None
        return os.path.basename(os.path.realpath(link))
    except OSError:
        return None


def _boot_vga(addr):
    return _read(os.path.join(PCI_DIR, addr, "boot_vga")) == "1"


def _name(addr):
    lspci = shutil.which("lspci") or "/usr/bin/lspci"
    code, out, _ = _run([lspci, "-D", "-mm", "-s", addr])
    if code == 0 and out:
        fields = re.findall(r'"([^"]*)"', out)
        if len(fields) >= 3:
            device = re.sub(r"\s*\[[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\]", "", fields[2]).strip()
            return ("%s %s" % (fields[1], device)).strip()
    vendor = (_read(os.path.join(PCI_DIR, addr, "vendor")) or "?").replace("0x", "")
    device = (_read(os.path.join(PCI_DIR, addr, "device")) or "?").replace("0x", "")
    return "%s:%s" % (vendor, device)


def _vram_gb(addr):
    total = _read(os.path.join(PCI_DIR, addr, "mem_info_vram_total"))
    if not total:
        return None
    try:
        return round(int(total) / float(1024 ** 3), 1)
    except ValueError:
        return None


def _first_line_match(path, pattern):
    raw = _read(path)
    if not raw:
        return None
    for line in raw.splitlines():
        found = re.search(pattern, line)
        if found:
            return found
    return None


def _hwmon_value(base, names):
    for hwmon in glob.glob(os.path.join(base, "hwmon", "hwmon*")):
        for name in names:
            raw = _read(os.path.join(hwmon, name))
            if raw and raw.lstrip("-").isdigit():
                return int(raw)
    return None


def _gpu_metrics(nodes):
    """amdgpu 的实时读数，给面板当性能监控用。"""
    card = next((node for node in nodes if node.startswith("card")), None)
    if not card:
        return None
    base = os.path.join(DRM_DIR, card, "device")
    metrics = {}

    busy = _read(os.path.join(base, "gpu_busy_percent"))
    if busy and busy.isdigit():
        metrics["busy"] = int(busy)

    temp = _hwmon_value(base, ("temp1_input",))
    if temp:
        metrics["temp_c"] = int(round(temp / 1000.0))

    power = _hwmon_value(base, ("power1_average", "power1_input"))
    if power:
        metrics["power_w"] = int(round(power / float(1000000)))

    sclk = _first_line_match(os.path.join(base, "pp_dpm_sclk"), r"(\d+)\s*Mhz\s*\*")
    if sclk:
        metrics["sclk_mhz"] = int(sclk.group(1))

    used = _read(os.path.join(base, "mem_info_vram_used"))
    if used and used.isdigit():
        metrics["vram_used_gb"] = round(int(used) / float(1024 ** 3), 1)

    return metrics or None


def _drm_nodes(addr):
    nodes = []
    try:
        base = os.path.realpath(os.path.join(PCI_DIR, addr))
    except OSError:
        return nodes
    for entry in glob.glob(os.path.join(DRM_DIR, "*")):
        name = os.path.basename(entry)
        if not re.match(r"^(card\d+|renderD\d+)$", name):
            continue
        try:
            target = os.path.realpath(os.path.join(entry, "device"))
        except OSError:
            continue
        if target == base:
            nodes.append(name)
    return sorted(nodes)


def _connectors(nodes):
    """这张卡上挂的显示连接器（card0-DP-1 / card0-eDP-1 …）。"""
    found = []
    for node in nodes:
        if not node.startswith("card"):
            continue
        for entry in glob.glob(os.path.join(DRM_DIR, node + "-*")):
            found.append(os.path.basename(entry))
    return sorted(found)


INERT_PREFIXES = (
    "systemd",          # systemd / logind / udevd 只做会话跟踪
    "dbus-daemon",
    "steam",            # Steam 客户端常驻，占着 render 节点不代表在玩游戏
    "srt-",
    "pv-",
    "reaper",
    "pressure-vessel",
    "xalia",
)


def _is_inert(name):
    """这些进程打开 DRM 节点是常态，不代表"有人在用显卡"。"""
    return any(name.startswith(prefix) for prefix in INERT_PREFIXES)


def _dri_users(nodes):
    """谁在真正使用这张卡，按节点区分 card / render。

    cardN 的持有者通常是 DRM master（合成器），卸掉它会让会话黑屏；
    renderDN 的持有者只是拿它渲染/采集，卸掉一般只影响那个进程。
    """
    if not nodes:
        return []
    targets = {"/dev/dri/" + name: name for name in nodes}
    found = {}
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        node = targets.get(target)
        if node is None:
            continue
        try:
            pid = int(fd.split("/")[2])
        except (IndexError, ValueError):
            continue
        found.setdefault(pid, set()).add(node)
    users = []
    for pid in sorted(found):
        name = _read("/proc/%d/comm" % pid) or "?"
        if _is_inert(name):
            continue
        users.append({"pid": pid, "name": name, "nodes": sorted(found[pid])})
    return users


def _thunderbolt(addr):
    """判断设备是否挂在雷电/USB4 隧道下，并顺带拿到授权状态。"""
    try:
        real = os.path.realpath(os.path.join(PCI_DIR, addr))
    except OSError:
        return None
    for entry in sorted(glob.glob(os.path.join(TB_DIR, "[0-9]*-*"))):
        link = os.path.join(entry, "device")
        if not os.path.islink(link):
            continue
        base = os.path.realpath(link)
        if real == base or real.startswith(base + "/"):
            return {
                "path": os.path.basename(entry),
                "authorized": _read(os.path.join(entry, "authorized")) == "1",
            }
    return None


def _console_pci():
    link = "/sys/class/graphics/fb0/device"
    if os.path.exists(link):
        try:
            return os.path.basename(os.path.realpath(link))
        except OSError:
            return None
    return None


def _describe(addr, cls):
    nodes = _drm_nodes(addr)
    connectors = _connectors(nodes)
    # 内建显卡的判据：boot_vga=1，或者它挂着 eDP（本机内屏）连接器。
    # 注意：0x038000 类的设备不会有 boot_vga 属性（ROG Ally 的 iGPU 就是），
    # 所以不能只靠 boot_vga，eDP 这条是主判据。
    internal = _boot_vga(addr) or any("-eDP" in name for name in connectors)
    return {
        "pci": addr,
        "class": "0x%06x" % cls,
        "name": _name(addr),
        "vendor": _read(os.path.join(PCI_DIR, addr, "vendor")),
        "driver": _driver(addr),
        "drm": nodes,
        "connectors": connectors,
        "internal": internal,
        "boot_vga": _boot_vga(addr),
        "vram_gb": _vram_gb(addr),
        "thunderbolt": _thunderbolt(addr),
        "users": [],
        "card_users": [],
    }


def _primary_card():
    """gamescope/合成器最可能用的那张卡（card0）。"""
    device = os.path.join(DRM_DIR, "card0", "device")
    if not os.path.exists(device):
        return None
    addr = os.path.basename(os.path.realpath(device))
    return {"pci": addr, "name": _name(addr)}


def _which(name):
    return shutil.which(name)


def _uid_of(user):
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def _pids_of(name):
    code, out, _ = _run(["pgrep", "-x", name])
    if code != 0 or not out:
        return []
    return [int(line) for line in out.splitlines() if line.strip().isdigit()]


def _parse_cgroup_unit(text):
    """从 /proc/<pid>/cgroup 里抠出所属 systemd 单元名。"""
    if not text:
        return None
    for line in text.splitlines():
        path = line.split(":", 2)[-1].strip()
        if not path:
            continue
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if name.endswith(".service") or name.endswith(".scope"):
            return name
    return None


def _unit_of_pid(pid):
    return _parse_cgroup_unit(_read("/proc/%d/cgroup" % pid))


def _unit_state(unit):
    """返回 active / loaded / None（None = 单元不存在）。

    注意：不能拿 list-unit-files 判断，模板实例（foo@bar.service）不在里面。
    """
    code, out, _ = _run(["systemctl", "show", "-p", "LoadState", "--value", unit])
    if code != 0 or out.strip() != "loaded":
        return None
    code, active, _ = _run(["systemctl", "is-active", unit])
    return "active" if (code == 0 and active.strip() == "active") else "loaded"


def _list_session_units():
    code, out, _ = _run(["systemctl", "list-units", "--all", "--no-legend", "--plain"])
    if code != 0 or not out:
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        name = parts[0]
        if name.endswith(".service") and re.search(r"(gamescope|steam-session|steam-installer)", name):
            found.append(name)
    return found[:12]


def _discover_session_unit():
    """找现在真正在管游戏模式的 systemd 单元，返回 (unit, 来源)。"""
    for unit in SESSION_UNITS:
        if _unit_state(unit):
            return unit, "known"
    for name in ("gamescope", "steam"):
        for pid in _pids_of(name):
            unit = _unit_of_pid(pid)
            if unit and unit.endswith(".service") and not unit.startswith("user@"):
                return unit, "cgroup:" + name
    listed = _list_session_units()
    for unit in listed:
        if _unit_state(unit) == "active":
            return unit, "list-units"
    return None, None


def _session_info():
    now = time.time()
    cached = _SESSION_CACHE["value"]
    if cached and (now - _SESSION_CACHE["at"]) < SESSION_CACHE_TTL:
        return cached

    unit, source = _discover_session_unit()
    gamescope_pids = _pids_of("gamescope")
    steam_pids = _pids_of("steam")
    display_manager = next((dm for dm in DISPLAY_MANAGERS if _unit_state(dm)), None)
    info = {
        "unit": unit,
        "unit_source": source,
        "select": _which("steamos-session-select"),
        "gamescope": bool(gamescope_pids),
        "gamescope_pid": gamescope_pids[0] if gamescope_pids else None,
        "steam_pid": steam_pids[0] if steam_pids else None,
        "display_manager": display_manager,
    }
    _SESSION_CACHE.update({"at": now, "value": info})
    return info


def _collect():
    internal = []
    candidates = []
    for addr in _pci_addresses():
        cls = _pci_class(addr)
        if cls is None or ((cls >> 16) & 0xFF) != CLASS_DISPLAY:
            continue
        item = _describe(addr, cls)
        if item["internal"]:
            internal.append(item)
        else:
            candidates.append(item)

    # 优先挑带雷电链路、并且驱动已绑定的那个
    candidates.sort(key=lambda g: (0 if g["thunderbolt"] else 1, 0 if g["driver"] else 1))
    egpu = candidates[0] if candidates else None
    if egpu:
        egpu["users"] = _dri_users(egpu["drm"])
        egpu["card_users"] = [
            user
            for user in egpu["users"]
            if any(node.startswith("card") for node in (user.get("nodes") or []))
        ]
        egpu["compositor_users"] = [
            user
            for user in egpu["card_users"]
            if user["name"].startswith("gamescope")
        ]
        egpu["metrics"] = _gpu_metrics(egpu["drm"])
        _DOCK_STATE["powered_off"] = False

    warnings = []
    if egpu:
        if not egpu["driver"]:
            warnings.append("显卡已枚举但没有驱动绑定，先确认 amdgpu 是否加载")
        elif not egpu["drm"]:
            warnings.append("显卡没有 DRM 节点，图形栈还认不到它")
        if egpu["thunderbolt"] and not egpu["thunderbolt"]["authorized"]:
            warnings.append("雷电设备未授权，先跑一次 boltctl authorize 或重新插拔")

    return {
        "ok": True,
        "egpu": egpu,
        "others": candidates[1:],
        "internal": internal,
        "primary": _primary_card(),
        "session": _session_info(),
        "sleep": guard.snapshot(),
        "dock_powered_off": _DOCK_STATE["powered_off"],
        "remote": _remote_status(),
        "delay": _delay_status(),
        "guard": _guard_status(),
        "warnings": warnings,
    }


# --------------------------------------------------------------------------
# 动作：重新扫描 / 重启会话 / 安全弹出
# --------------------------------------------------------------------------

def _refresh():
    _run(["udevadm", "trigger", "--action=add", "--subsystem-match=pci"])
    try:
        _write("/sys/bus/pci/rescan", "1")
    except OSError as exc:
        log("warning", "pci rescan: %s" % exc)
    time.sleep(1.5)
    return _collect()


def _restart_session(method="fast"):
    _SESSION_CACHE["value"] = None  # 会话状态要重新探测
    display_manager = next((dm for dm in DISPLAY_MANAGERS if _unit_state(dm) == "active"), None)
    unit, source = _discover_session_unit()
    select = _which("steamos-session-select")

    if method == "roundtrip":
        if select:
            tail = None
            if display_manager:
                tail = "systemctl restart %s" % display_manager
            elif unit:
                tail = "systemctl restart %s" % unit
            if not tail:
                return {"ok": False, "message": "没有可靠的回程手段，别轻易切桌面"}
            command = "sleep 2; %s plasma; systemd-run --on-active=12 %s" % (select, tail)
            _launch_detached(command)
            return {
                "ok": True,
                "method": "roundtrip",
                "detail": "2 秒后切桌面，12 秒后重启会话回游戏模式",
            }
        if unit:
            _launch_detached("sleep 2; systemctl restart %s" % unit)
            return {
                "ok": True,
                "method": "unit",
                "detail": "这个镜像没有 steamos-session-select，改为直接重启 %s" % unit,
            }
        return {"ok": False, "message": "既没有 steamos-session-select，也没找到会话单元"}

    # 显示管理器重启会连带把整个图形会话重新拉起；SteamOS 上这是最稳的一条路
    if display_manager:
        _launch_detached("sleep 1; systemctl restart %s" % display_manager)
        return {
            "ok": True,
            "method": "dm",
            "detail": "重启 %s，会话会重新拉起（约 10 秒）" % display_manager,
        }

    if unit:
        _launch_detached("sleep 2; systemctl restart %s" % unit)
        return {
            "ok": True,
            "method": "unit",
            "detail": "重启 %s（来源 %s）" % (unit, source or "?"),
        }

    if select:
        _launch_detached("sleep 2; %s gamescope" % select)
        return {"ok": True, "method": "select", "detail": "steamos-session-select gamescope"}

    user = getattr(decky, "DECKY_USER", None)
    uid = _uid_of(user) if user else None
    if user and uid:
        _launch_detached(
            "runuser -u %s -- env XDG_RUNTIME_DIR=/run/user/%d "
            "systemctl --user stop gamescope-session.target" % (user, uid)
        )
        return {"ok": True, "method": "user", "detail": "停止用户会话 gamescope-session.target"}

    return {
        "ok": False,
        "message": "没找到任何可重启的会话单元，把面板「诊断会话」的结果发我",
    }


def _probe_session():
    """把会话探测的原始结果回给面板，方便截图排障。"""
    _SESSION_CACHE["value"] = None
    unit, source = _discover_session_unit()
    return {
        "unit": unit,
        "unit_source": source,
        "select": _which("steamos-session-select"),
        "gamescope_pids": _pids_of("gamescope"),
        "steam_pids": _pids_of("steam"),
        "matching_units": _list_session_units(),
        "display_manager": next((dm for dm in DISPLAY_MANAGERS if _unit_state(dm)), None),
        "known_units": {candidate: _unit_state(candidate) for candidate in SESSION_UNITS},
    }


def _sibling_functions(addr):
    """同槽位的其它功能（比如显卡的 HDMI 音频），也要一起解绑。"""
    slot = addr.rsplit(".", 1)[0]
    found = []
    for other in _pci_addresses():
        if other == addr or other.rsplit(".", 1)[0] != slot:
            continue
        cls = _pci_class(other)
        if cls is None:
            continue
        if ((cls >> 16) & 0xFF) != CLASS_DISPLAY and cls != CLASS_AUDIO:
            continue
        driver = _driver(other)
        if driver:
            found.append((other, driver))
    return found


def _eject(keep_dock=False, force=False, pci=None, fast=False):
    state = _collect()
    pool = []
    if state["egpu"]:
        pool.append(state["egpu"])
    pool.extend(state["others"])
    target = None
    if pci:
        for item in pool:
            if item["pci"] == pci:
                target = item
                break
    else:
        target = state["egpu"]

    steps = []

    def step(name, action):
        try:
            action()
            steps.append({"step": name, "ok": True})
            log("info", "eject ok: %s" % name)
            return True
        except Exception as exc:  # noqa: BLE001 - 要把每步失败原因回给前端
            steps.append({"step": name, "ok": False, "error": str(exc)})
            log("error", "eject fail: %s: %s" % (name, exc))
            return False

    if not target:
        if pci:
            return {
                "ok": False,
                "message": "该设备不在可卸载的显卡屋列表里（内置显卡不允许卸载）",
                "steps": steps,
            }
        return {"ok": False, "message": "没有检测到显卡屋", "steps": steps}
    if target["boot_vga"] or target["pci"] == _console_pci():
        return {"ok": False, "message": "目标是系统主显卡，拒绝卸载", "steps": steps}
    if target["users"] and not force:
        names = "、".join("%s(%d)" % (u["name"], u["pid"]) for u in target["users"])
        return {
            "ok": False,
            "in_use": True,
            "message": "显卡屋正在被占用：%s（可勾选强制）" % names,
            "steps": steps,
        }

    addr = target["pci"]
    ok = True
    if target.get("driver"):
        ok = step(
            "解绑驱动 %s" % target["driver"],
            lambda: _write(os.path.join(PCI_DIR, addr, "driver", "unbind"), addr),
        ) and ok
    for sibling, sibling_driver in _sibling_functions(addr):
        ok = step(
            "解绑从设备 %s (%s)" % (sibling, sibling_driver),
            lambda a=sibling: _write(os.path.join(PCI_DIR, a, "driver", "unbind"), a),
        ) and ok

    if ok:
        ok = step("从 PCI 总线移除 %s" % addr, lambda: _write(os.path.join(PCI_DIR, addr, "remove"), "1"))

    if ok:
        if fast:
            time.sleep(0.15)
        else:
            step("同步磁盘缓冲", lambda: _run(["sync"]))
            time.sleep(0.4)
        if not keep_dock and target.get("thunderbolt"):
            tb_path = target["thunderbolt"]["path"]
            step(
                "撤销雷电授权 %s" % tb_path,
                lambda: _write(os.path.join(TB_DIR, tb_path, "authorized"), "0"),
            )

    if ok:
        _DOCK_STATE["powered_off"] = not keep_dock
        if keep_dock:
            message = "已移除 %s，可以拔线了" % addr
        else:
            message = "整坞已断电（雷电授权已撤销），要再用需要物理重插"
    else:
        message = "卸载未完成，看下面的步骤"
    return {"ok": ok, "message": message, "steps": steps}


# --------------------------------------------------------------------------
# 睡眠守卫：监听 PrepareForSleep，空闲自动弹出 / 占用时拦睡眠
# --------------------------------------------------------------------------

class SleepGuard:
    def __init__(self):
        self.lock = threading.Lock()
        self.sleep_mode = DEFAULT_SLEEP_MODE
        self.event_id = 0
        self.last_event = None
        self.monitor_ok = False
        self.inhibit_notified = False

        self._monitor_thread = None
        self._tick_thread = None
        self._started = False
        self._stop_event = threading.Event()
        self._monitor = None
        self._inhibitor = None
        self._busy = False

    # ---- 设置持久化 ----
    @staticmethod
    def _settings_path():
        base = getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", None)
        if not base:
            base = "/var/tmp/egpu-manager"
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            base = "/var/tmp"
        return os.path.join(base, "settings.json")

    def load(self):
        try:
            with open(self._settings_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = {}
        mode = data.get("sleep_mode")
        if mode not in SLEEP_MODES:
            mode = DEFAULT_SLEEP_MODE
        self.sleep_mode = mode

    def save(self):
        try:
            with open(self._settings_path(), "w", encoding="utf-8") as handle:
                json.dump({"sleep_mode": self.sleep_mode}, handle)
        except OSError as exc:
            log("warning", "save settings failed: %s" % exc)

    def set_mode(self, mode):
        if mode not in SLEEP_MODES:
            return False
        self.sleep_mode = mode
        self.save()
        if mode == "off":
            self._release_inhibitor()
        else:
            self._tick()
        return True

    # ---- 状态快照（给前端） ----
    def snapshot(self):
        with self.lock:
            return {
                "mode": self.sleep_mode,
                "monitor": self.monitor_ok,
                "inhibited": self._inhibitor_alive(),
                "inhibitor_available": bool(shutil.which("systemd-inhibit")),
                "last_event": self.last_event,
            }

    def _inhibitor_alive(self):
        return self._inhibitor is not None and self._inhibitor.poll() is None

    def _set_event(self, kind, message):
        with self.lock:
            self.event_id += 1
            self.last_event = {
                "id": self.event_id,
                "kind": kind,
                "message": message,
                "at": int(time.time()),
            }
        log("info", "sleep event %s: %s" % (kind, message))

    # ---- 生命周期 ----
    def start(self):
        self.load()
        if self._started:
            return
        self._started = True
        self._stop_event.clear()
        # 两条独立的线程：dbus-monitor 只在有事件时才吐行，巡检不能挂在它上面
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, name="egpu-sleep-monitor", daemon=True
        )
        self._tick_thread = threading.Thread(
            target=self._tick_loop, name="egpu-sleep-tick", daemon=True
        )
        self._monitor_thread.start()
        self._tick_thread.start()

    def stop(self):
        self._stop_event.set()
        self._release_inhibitor()
        monitor = self._monitor
        if monitor is not None:
            try:
                monitor.terminate()
            except OSError:
                pass

    # ---- 主循环：dbus-monitor 监听 + 定时巡检 ----
    def _tick_loop(self):
        while not self._stop_event.wait(5):
            self._safe_tick()

    def _monitor_loop(self):
        monitor = shutil.which("dbus-monitor")
        if not monitor:
            log("warning", "dbus-monitor 不存在，睡眠自动处理不可用（拦截休眠仍然有效）")
            self.monitor_ok = False
            return
        while not self._stop_event.is_set():
            try:
                self._monitor = subprocess.Popen(
                    [monitor, "--system", DBUS_RULE],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
            except OSError as exc:
                log("error", "dbus-monitor 启动失败: %s" % exc)
                self.monitor_ok = False
                self._stop_event.wait(30)
                continue

            self.monitor_ok = True
            self._watch_loop(self._monitor)

            if not self._stop_event.is_set():
                # dbus 重启或 monitor 意外退出，等一下再来
                self.monitor_ok = False
                self._stop_event.wait(5)

    def _watch_loop(self, monitor):
        pending = False
        for line in iter(monitor.stdout.readline, ""):
            if self._stop_event.is_set():
                break
            if "member=PrepareForSleep" in line:
                pending = True
                continue
            if pending and line.strip().startswith("boolean"):
                pending = False
                try:
                    self._on_prepare_for_sleep("true" in line)
                except Exception as exc:  # noqa: BLE001
                    log("error", "处理睡眠事件失败: %s" % exc)

    def _safe_tick(self):
        try:
            self._tick()
        except Exception as exc:  # noqa: BLE001
            log("error", "tick 失败: %s" % exc)

    def _tick(self):
        """空闲时释放拦截；有进程占用 eGPU 时保持拦截状态。"""
        if self.sleep_mode == "off":
            self._release_inhibitor()
            self.inhibit_notified = False
            return
        try:
            state = _collect()
        except Exception as exc:  # noqa: BLE001
            log("error", "tick collect 失败: %s" % exc)
            return
        gpu = state["egpu"]
        if not gpu:
            self._release_inhibitor()
            self.inhibit_notified = False
            return
        busy = bool(gpu["users"])
        if busy and self.sleep_mode == "idle":
            if self._hold_inhibitor("显卡屋正在跑游戏"):
                if not self.inhibit_notified:
                    self.inhibit_notified = True
                    names = "、".join("%s(%d)" % (u["name"], u["pid"]) for u in gpu["users"])
                    self._set_event("inhibit", "显卡屋正在被 %s 使用，已阻止休眠。退出游戏后再睡。" % names)
        else:
            self._release_inhibitor()
            self.inhibit_notified = False

    # ---- logind 拦截锁 ----
    def _hold_inhibitor(self, reason):
        if self._inhibitor_alive():
            return True
        if not shutil.which("systemd-inhibit"):
            return False
        try:
            self._inhibitor = subprocess.Popen(
                [
                    "systemd-inhibit",
                    "--what=sleep",
                    "--mode=block",
                    "--who=egpu-manager",
                    "--why=" + reason,
                    "sleep",
                    "infinity",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            log("error", "systemd-inhibit 启动失败: %s" % exc)
            return False
        log("info", "已拦截休眠：%s" % reason)
        return True

    def _release_inhibitor(self):
        inhibitor = self._inhibitor
        self._inhibitor = None
        if inhibitor is None:
            return
        try:
            inhibitor.terminate()
            inhibitor.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            try:
                inhibitor.kill()
            except OSError:
                pass
        log("info", "休眠拦截已释放")

    # ---- PrepareForSleep 实际处理 ----
    def _on_prepare_for_sleep(self, entering):
        if self._busy:
            return
        if self.sleep_mode == "off":
            return

        self._busy = True
        try:
            if entering:
                self._before_sleep()
            else:
                self._after_wake()
        finally:
            self._busy = False

    def _before_sleep(self):
        try:
            state = _collect()
        except Exception as exc:  # noqa: BLE001
            log("error", "睡前探测失败: %s" % exc)
            return
        gpu = state["egpu"]
        if not gpu:
            self._release_inhibitor()
            return

        users = gpu["users"]
        compositor = gpu.get("compositor_users") or []

        # gamescope 正把这张卡当主显卡用：弹出 = 整个会话黑屏，不弹 = 可能睡死。
        # 两个都别自作主张，拦住睡眠并说清怎么办。
        if compositor:
            self._hold_inhibitor("显卡屋正在当合成器用")
            names = "、".join("%s(%d)" % (u["name"], u["pid"]) for u in compositor)
            self._set_event(
                "skip",
                "合成器（%s）正把这张卡当主显卡用，睡前弹出会让整个会话黑屏。"
                "先拔掉坞，或先点「重启游戏模式」让会话回到核显，再睡。" % names,
            )
            return

        if users and self.sleep_mode != "always":
            # 有进程拿它渲染/采集：不弹出，把拦截锁补上，尽量拖住这次睡眠
            self._hold_inhibitor("显卡屋正在跑游戏")
            names = "、".join("%s(%d)" % (u["name"], u["pid"]) for u in users)
            self._set_event("skip", "显卡屋正在被 %s 使用，本次未弹出（睡眠可能仍会失败）" % names)
            return

        # 睡眠路径坚持保留隧道：撤销雷电授权后，设备节点会消失，
        # 醒来必须重新插拔才能找回来；手动弹出才做整坞断电。
        result = _eject(keep_dock=True, force=bool(users), pci=gpu["pci"], fast=True)
        self._release_inhibitor()
        self.inhibit_notified = False
        if result.get("ok"):
            tail = "（正在运行的游戏会被终止）" if users else ""
            self._set_event("sleep", "睡前已安全弹出显卡屋%s。醒来会自动重新扫描。" % tail)
        else:
            self._hold_inhibitor("显卡屋弹出失败")
            self._set_event("error", "睡前弹出失败：%s" % result.get("message", "未知错误"))

    def _after_wake(self):
        try:
            state = _refresh()
        except Exception as exc:  # noqa: BLE001
            log("error", "唤醒后扫描失败: %s" % exc)
            return
        gpu = state["egpu"]
        if gpu:
            self._set_event("wake", "已唤醒，显卡屋重新出现在总线上；需要点「重启游戏模式」才能用。")
        else:
            self._set_event("wake", "已唤醒，但没有发现显卡屋（可能已拔线）。")


guard = SleepGuard()


# --------------------------------------------------------------------------
# 远程访问：一键授权（Decky 后端本来就是 root，所以不需要输入密码）
# --------------------------------------------------------------------------

PUBKEY = (
    "ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAINBHloP6uOu94y+RXvr2TKmlYbBzaBelMa7SIJt4max3 "
    "dsh-remote-test"
)
KEY_BODY = PUBKEY.split()[1]
SUDO_BEGIN = "# >>> dsh-remote-test >>>"
SUDO_END = "# <<< dsh-remote-test <<<"
SUDOERS = "/etc/sudoers"
SUDOERS_BACKUP = "/etc/sudoers.dsh-backup"


def _deck_user():
    return getattr(decky, "DECKY_USER", None) or "deck"


def _home_of(user):
    home = getattr(decky, "DECKY_USER_HOME", None)
    if home:
        return home
    try:
        return pwd.getpwnam(user).pw_dir
    except KeyError:
        return "/home/%s" % user


def _ipv4():
    found = []
    code, out, _ = _run(["ip", "-4", "-o", "addr", "show", "scope", "global"])
    if code == 0 and out:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                found.append({"iface": parts[1], "ip": parts[3].split("/")[0]})
        return found
    code, out, _ = _run(["hostname", "-I"])
    if code == 0 and out:
        for token in out.split():
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", token) and not token.startswith("127."):
                found.append({"iface": "?", "ip": token})
    return found


def _sshd_unit():
    for unit in ("sshd.service", "ssh.service"):
        if _unit_state(unit):
            return unit
    return None


def _authorized_keys(user):
    return os.path.join(_home_of(user), ".ssh", "authorized_keys")


def _key_installed(user):
    return KEY_BODY in (_read(_authorized_keys(user)) or "")


def _sudo_granted():
    return SUDO_BEGIN in (_read(SUDOERS) or "")


def _remote_status():
    user = _deck_user()
    unit = _sshd_unit()
    ips = _ipv4()
    address = ips[0]["ip"] if ips else None
    return {
        "user": user,
        "sshd_active": bool(unit) and _unit_state(unit) == "active",
        "sshd_unit": unit,
        "key_installed": _key_installed(user),
        "sudo_granted": _sudo_granted(),
        "ips": ips,
        "command": ("ssh -p 22 %s@%s" % (user, address)) if address else None,
    }


def _write_key(user, install):
    path = _authorized_keys(user)
    ssh_dir = os.path.dirname(path)
    if not install and not os.path.exists(path):
        return
    lines = [line for line in (_read(path) or "").splitlines() if line.strip() and KEY_BODY not in line]
    if install:
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        os.chmod(ssh_dir, 0o700)
        lines.append(PUBKEY)
    with open(path, "w", encoding="utf-8") as handle:
        if lines:
            handle.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    try:
        info = pwd.getpwnam(user)
        os.chown(ssh_dir, info.pw_uid, info.pw_gid)
        os.chown(path, info.pw_uid, info.pw_gid)
    except (KeyError, OSError):
        pass


def _apply_sudoers(lines):
    with open(SUDOERS, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    code, _, err = _run(["visudo", "-cf", SUDOERS])
    if code != 0:
        if os.path.exists(SUDOERS_BACKUP):
            shutil.copy2(SUDOERS_BACKUP, SUDOERS)
        raise RuntimeError("visudo 校验失败，已还原：%s" % err)


def _sudo_set(grant):
    content = _read(SUDOERS)
    if content is None:
        raise RuntimeError("读不到 %s" % SUDOERS)
    if not os.path.exists(SUDOERS_BACKUP):
        shutil.copy2(SUDOERS, SUDOERS_BACKUP)
    out = []
    skipping = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped == SUDO_BEGIN:
            skipping = True
            continue
        if stripped == SUDO_END:
            skipping = False
            continue
        if not skipping:
            out.append(line)
    if grant:
        out.extend([SUDO_BEGIN, "%s ALL=(root) NOPASSWD: ALL" % _deck_user(), SUDO_END])
    _apply_sudoers(out)
    return _sudo_granted()


def _remote_enable():
    steps = []
    unit = _sshd_unit()
    if unit is None:
        for candidate in ("sshd.service", "ssh.service"):
            code, _, err = _run(["systemctl", "enable", "--now", candidate], timeout=60)
            steps.append({"step": "启用 %s" % candidate, "ok": code == 0, "error": None if code == 0 else err})
            if code == 0:
                break
    else:
        code, _, err = _run(["systemctl", "enable", "--now", unit], timeout=60)
        steps.append({"step": "启用 %s" % unit, "ok": code == 0, "error": None if code == 0 else err})

    try:
        _write_key(_deck_user(), True)
        steps.append({"step": "写入 SSH 公钥", "ok": True})
    except Exception as exc:  # noqa: BLE001
        steps.append({"step": "写入 SSH 公钥", "ok": False, "error": str(exc)})

    try:
        ok = _sudo_set(True)
        steps.append({"step": "写入免密 sudo 规则", "ok": ok})
    except Exception as exc:  # noqa: BLE001
        steps.append({"step": "写入免密 sudo 规则", "ok": False, "error": str(exc)})

    state = _remote_status()
    state["steps"] = steps
    state["ok"] = all(step["ok"] for step in steps)
    return state


def _remote_disable():
    steps = []
    try:
        _write_key(_deck_user(), False)
        steps.append({"step": "移除 SSH 公钥", "ok": True})
    except Exception as exc:  # noqa: BLE001
        steps.append({"step": "移除 SSH 公钥", "ok": False, "error": str(exc)})
    try:
        _sudo_set(False)
        steps.append({"step": "移除免密 sudo 规则", "ok": True})
    except Exception as exc:  # noqa: BLE001
        steps.append({"step": "移除免密 sudo 规则", "ok": False, "error": str(exc)})
    state = _remote_status()
    state["steps"] = steps
    state["ok"] = all(step["ok"] for step in steps)
    return state


# --------------------------------------------------------------------------
# 性能浮层：重启并让上层重新读取 GPU / 系统信息
# --------------------------------------------------------------------------

OVERLAY_UNITS = ("gamescope-mangoapp.service", "mangoapp.service", "mangohud.service")


def _userctl(*args, timeout=30):
    user = _deck_user()
    uid = _uid_of(user) or 1000
    command = [
        "runuser", "-u", user, "--", "env",
        "XDG_RUNTIME_DIR=/run/user/%d" % uid,
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus" % uid,
        "systemctl", "--user",
    ] + list(args)
    return _run(command, timeout=timeout)


def _overlay_status():
    units = []
    for unit in OVERLAY_UNITS:
        code, out, _ = _userctl("show", "-p", "LoadState", "-p", "ActiveState", "--value", unit)
        parts = out.split()
        if len(parts) >= 2 and parts[0] == "loaded":
            units.append({"unit": unit, "state": parts[1]})
    return {"units": units, "gamescope": bool(_pids_of("gamescope-wl"))}


def _overlay_restart():
    steps = []
    restarted = 0
    for unit in OVERLAY_UNITS:
        code, out, _ = _userctl("show", "-p", "LoadState", "--value", unit)
        if code != 0 or out.strip() != "loaded":
            continue
        rc, _, err = _userctl("restart", unit)
        steps.append({"step": "重启 %s" % unit, "ok": rc == 0, "error": None if rc == 0 else err})
        if rc == 0:
            restarted += 1
    if restarted == 0:
        steps.append({"step": "没有 mangoapp 这类浮层单元（可能用的是 Steam 自带浮层）", "ok": True})
    # 让上层重新读一次 GPU / DRM 信息
    _run(["udevadm", "trigger", "--subsystem-match=drm", "--action=change"])
    state = _collect()
    state["steps"] = steps
    state["ok"] = all(step["ok"] for step in steps)
    return state


# --------------------------------------------------------------------------
# 开机保险：会话起来之前先摘掉外接显卡，起来后再绑回
# --------------------------------------------------------------------------

DELAY_UNIT_PATH = "/etc/systemd/system/egpu-delay.service"

DELAY_SCRIPT = r'''#!/usr/bin/env python3
"""开机时把外接显卡推迟到游戏模式会话起来之后（防止 gamescope 抢卡黑屏）。"""
import glob
import os
import subprocess
import sys
import time

PCI = "/sys/bus/pci/devices"
DRM = "/sys/class/drm"


def read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


def devices():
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
        found.append((addr, internal))
    return found


def driver_of(addr):
    link = PCI + "/" + addr + "/driver"
    return os.path.realpath(link) if os.path.islink(link) else None


def unbind(addr):
    driver = driver_of(addr)
    if not driver:
        return
    try:
        with open(os.path.join(driver, "unbind"), "w") as handle:
            handle.write(addr)
        print("[egpu-delay] unbind " + addr, flush=True)
    except OSError as exc:
        print("[egpu-delay] unbind fail %s: %s" % (addr, exc), flush=True)


def bind(addr):
    if driver_of(addr):
        return
    node = "/sys/bus/pci/drivers/amdgpu/bind"
    if not os.path.exists(node):
        return
    try:
        with open(node, "w") as handle:
            handle.write(addr)
        print("[egpu-delay] bind " + addr, flush=True)
    except OSError as exc:
        print("[egpu-delay] bind fail %s: %s" % (addr, exc), flush=True)


def gamescope_running():
    for name in ("gamescope-wl", "gamescope"):
        if subprocess.run(["pgrep", "-x", name], capture_output=True).returncode == 0:
            return True
    return False


def main():
    found = devices()
    if "--dry-run" in sys.argv:
        for addr, internal in found:
            print("[egpu-delay] %s internal=%s driver=%s" % (addr, internal, driver_of(addr)), flush=True)
        return
    if not any(internal for _, internal in found):
        print("[egpu-delay] 没有内建显卡，跳过", flush=True)
        return
    if not any(not internal for _, internal in found):
        print("[egpu-delay] 没有外接显卡，跳过", flush=True)
        return

    deadline = time.time() + 180
    while time.time() < deadline:
        if gamescope_running():
            break
        for addr, internal in devices():
            if not internal:
                unbind(addr)
        time.sleep(0.5)
    time.sleep(3)
    for addr, internal in devices():
        if not internal:
            bind(addr)
    print("[egpu-delay] 完成", flush=True)


main()
'''


def _delay_script_path():
    return os.path.join(_home_of(_deck_user()), ".local", "share", "egpu-delay", "egpu-delay.py")


def _delay_status():
    code, enabled_out, _ = _run(["systemctl", "is-enabled", "egpu-delay.service"])
    code2, active_out, _ = _run(["systemctl", "is-active", "egpu-delay.service"])
    return {
        "installed": os.path.exists(DELAY_UNIT_PATH),
        "enabled": enabled_out.strip() in ("enabled", "enabled-runtime"),
        "active": active_out.strip() == "active",
    }


def _delay_install():
    script = _delay_script_path()
    os.makedirs(os.path.dirname(script), exist_ok=True)
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(DELAY_SCRIPT)
    os.chmod(script, 0o755)
    unit = (
        "[Unit]\n"
        "Description=Delay external GPU until the game mode session is up\n"
        "After=systemd-udevd.service\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "ExecStart=/usr/bin/python3 %s\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    ) % script
    with open(DELAY_UNIT_PATH, "w", encoding="utf-8") as handle:
        handle.write(unit)
    os.chmod(DELAY_UNIT_PATH, 0o644)
    _run(["systemctl", "daemon-reload"])
    code, _, err = _run(["systemctl", "enable", "egpu-delay.service"])
    status = _delay_status()
    status["ok"] = code == 0
    status["error"] = None if code == 0 else err
    return status


def _delay_uninstall():
    _run(["systemctl", "disable", "--now", "egpu-delay.service"], timeout=60)
    for path in (DELAY_UNIT_PATH, _delay_script_path()):
        try:
            os.unlink(path)
        except OSError:
            pass
    _run(["systemctl", "daemon-reload"])
    status = _delay_status()
    status["ok"] = True
    return status


# --------------------------------------------------------------------------
# 黑屏自愈：gamescope 跑到"没有任何显示器"的显卡上时自动纠正
# --------------------------------------------------------------------------

GUARD_UNIT_PATH = "/etc/systemd/system/egpu-guard.service"

GUARD_SCRIPT = r'''#!/usr/bin/env python3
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
'''


def _guard_script_path():
    return os.path.join(_home_of(_deck_user()), ".local", "share", "egpu-guard", "egpu-guard.py")


def _guard_status():
    code, enabled_out, _ = _run(["systemctl", "is-enabled", "egpu-guard.service"])
    code2, active_out, _ = _run(["systemctl", "is-active", "egpu-guard.service"])
    addr = _current_egpu_addr()
    card = next((node for node in _drm_nodes(addr) if node.startswith("card")), None) if addr else None
    return {
        "installed": os.path.exists(GUARD_UNIT_PATH),
        "enabled": enabled_out.strip() in ("enabled", "enabled-runtime"),
        "active": active_out.strip() == "active",
        "connected": bool(card) and _connected_connectors(card) > 0,
    }


def _current_egpu_addr():
    for addr in _pci_addresses():
        cls = _pci_class(addr)
        if cls is None or ((cls >> 16) & 0xFF) != CLASS_DISPLAY:
            continue
        if not _boot_vga(addr):
            connectors = _connectors(_drm_nodes(addr))
            if not any("-eDP" in name for name in connectors):
                return addr
    return None


def _connected_connectors(card):
    count = 0
    for status in glob.glob(os.path.join(DRM_DIR, card + "-*/status")):
        if _read(status) == "connected":
            count += 1
    return count


def _guard_install():
    script = _guard_script_path()
    os.makedirs(os.path.dirname(script), exist_ok=True)
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(GUARD_SCRIPT)
    os.chmod(script, 0o755)
    unit = (
        "[Unit]\n"
        "Description=Fix gamescope running on a GPU with no connected display\n"
        "After=multi-user.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "ExecStart=/usr/bin/python3 %s\n"
        "Restart=on-failure\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    ) % script
    with open(GUARD_UNIT_PATH, "w", encoding="utf-8") as handle:
        handle.write(unit)
    os.chmod(GUARD_UNIT_PATH, 0o644)
    _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", "egpu-guard.service"])
    code, _, err = _run(["systemctl", "restart", "egpu-guard.service"], timeout=60)
    status = _guard_status()
    status["ok"] = code == 0
    status["error"] = None if code == 0 else err
    return status


def _guard_uninstall():
    _run(["systemctl", "disable", "--now", "egpu-guard.service"], timeout=60)
    for path in (GUARD_UNIT_PATH, _guard_script_path()):
        try:
            os.unlink(path)
        except OSError:
            pass
    _run(["systemctl", "daemon-reload"])
    status = _guard_status()
    status["ok"] = True
    return status


# --------------------------------------------------------------------------
# Decky 入口
# --------------------------------------------------------------------------

class Plugin:
    async def _main(self):
        guard.start()
        log("info", "egpu-manager loaded, sleep mode=%s" % guard.sleep_mode)

    async def _unload(self):
        guard.stop()
        log("info", "egpu-manager unloaded")

    async def get_state(self):
        try:
            return await asyncio.to_thread(_collect)
        except Exception as exc:  # noqa: BLE001
            log("error", "get_state: %s" % exc)
            return {
                "ok": False,
                "egpu": None,
                "others": [],
                "internal": [],
                "primary": None,
                "session": {},
                "sleep": guard.snapshot(),
                "warnings": [],
                "message": str(exc),
            }

    async def refresh(self):
        try:
            return await asyncio.to_thread(_refresh)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def restart_session(self, method="fast"):
        try:
            return await asyncio.to_thread(_restart_session, method)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def eject(self, keep_dock=False, force=False, pci=None):
        try:
            return await asyncio.to_thread(_eject, keep_dock, force, pci)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc), "steps": []}

    async def set_sleep_mode(self, mode):
        try:
            ok = await asyncio.to_thread(guard.set_mode, mode)
            return {"ok": ok, "sleep": guard.snapshot()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc), "sleep": guard.snapshot()}

    async def probe_session(self):
        try:
            return await asyncio.to_thread(_probe_session)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    async def remote_status(self):
        try:
            return await asyncio.to_thread(_remote_status)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def remote_enable(self):
        try:
            return await asyncio.to_thread(_remote_enable)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def remote_disable(self):
        try:
            return await asyncio.to_thread(_remote_disable)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def overlay_restart(self):
        try:
            return await asyncio.to_thread(_overlay_restart)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def delay_status(self):
        try:
            return await asyncio.to_thread(_delay_status)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def delay_set(self, enabled=True):
        # 实测结论：amdgpu 解绑后再绑会残留 sysfs 节点，probe 报 EEXIST，
        # 显卡要重启才能恢复。这个功能不再对外提供，只保留状态查询。
        return {
            "ok": False,
            "error": "已禁用：解绑/重绑会让 amdgpu 报 EEXIST，显卡得重启才能恢复",
        }

    async def guard_status(self):
        try:
            return await asyncio.to_thread(_guard_status)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": str(exc)}

    async def guard_set(self, enabled=True):
        try:
            worker = _guard_install if enabled else _guard_uninstall
            return await asyncio.to_thread(worker)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
