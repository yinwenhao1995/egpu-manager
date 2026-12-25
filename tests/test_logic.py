"""用假的 sysfs 树离线验证 main.py 的判定逻辑。

跑法：python3 tests/test_logic.py
不需要 SteamOS、不需要真显卡、不改任何系统状态。
"""

import json
import os
import shutil
import sys
import tempfile
import types
import unittest

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PLUGIN_DIR)


# ---- decky 桩 ----
decky_stub = types.ModuleType("decky")


class _Logger:
    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


decky_stub.logger = _Logger()
decky_stub.DECKY_PLUGIN_SETTINGS_DIR = tempfile.mkdtemp(prefix="egpu-settings-")
sys.modules["decky"] = decky_stub

import main  # noqa: E402


FAKE_ROOT = None
IGPU = "0000:00:02.0"
EGPU = "0000:03:00.0"
EGPU_AUDIO = "0000:03:00.1"


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content + "\n")


def build_fake_sysfs():
    global FAKE_ROOT
    FAKE_ROOT = tempfile.mkdtemp(prefix="egpu-fake-")
    pci = os.path.join(FAKE_ROOT, "pci")
    dev = os.path.join(pci, "devices")
    drv = os.path.join(pci, "drivers")

    for addr in (IGPU, EGPU, EGPU_AUDIO):
        os.makedirs(os.path.join(dev, addr), exist_ok=True)

    # 内置 iGPU
    _write(os.path.join(dev, IGPU, "class"), "0x030000")
    _write(os.path.join(dev, IGPU, "boot_vga"), "1")
    _write(os.path.join(dev, IGPU, "vendor"), "0x1002")
    _write(os.path.join(dev, IGPU, "device"), "0x15bf")

    # 显卡屋（AMD，无 boot_vga）
    _write(os.path.join(dev, EGPU, "class"), "0x030000")
    _write(os.path.join(dev, EGPU, "vendor"), "0x1002")
    _write(os.path.join(dev, EGPU, "device"), "0x73bf")
    _write(os.path.join(dev, EGPU, "mem_info_vram_total"), str(16 * 1024 ** 3))

    # 实时读数（面板的性能监控）
    _write(os.path.join(dev, EGPU, "gpu_busy_percent"), "37")
    _write(os.path.join(dev, EGPU, "mem_info_vram_used"), str(int(6.6 * 1024 ** 3)))
    _write(os.path.join(dev, EGPU, "pp_dpm_sclk"), "0: 500Mhz\n1: 2100Mhz *")
    _write(os.path.join(dev, EGPU, "hwmon", "hwmon3", "temp1_input"), "58000")
    _write(os.path.join(dev, EGPU, "hwmon", "hwmon3", "power1_average"), "145000000")

    # 显卡上的 HDMI 音频
    _write(os.path.join(dev, EGPU_AUDIO, "class"), "0x040300")
    _write(os.path.join(dev, EGPU_AUDIO, "vendor"), "0x1002")
    _write(os.path.join(dev, EGPU_AUDIO, "device"), "0xab28")

    # 驱动目录 + unbind 节点
    for name in ("amdgpu", "snd_hda_intel"):
        os.makedirs(os.path.join(drv, name), exist_ok=True)
        open(os.path.join(drv, name, "unbind"), "w").close()

    os.symlink("../../drivers/amdgpu", os.path.join(dev, IGPU, "driver"))
    os.symlink("../../drivers/amdgpu", os.path.join(dev, EGPU, "driver"))
    os.symlink("../../drivers/snd_hda_intel", os.path.join(dev, EGPU_AUDIO, "driver"))

    # DRM 节点
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "card0"))
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "card1"))
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "renderD128"))
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "renderD129"))
    # 内屏连接器：ROG Ally 这类机器的 iGPU 没有 boot_vga，只能靠 eDP 认出来
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "card0-eDP-1"))
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "card1-DP-7"))
    os.makedirs(os.path.join(FAKE_ROOT, "drm", "card1-HDMI-A-1"))
    os.symlink("../../pci/devices/" + IGPU, os.path.join(FAKE_ROOT, "drm", "card0", "device"))
    os.symlink("../../pci/devices/" + IGPU, os.path.join(FAKE_ROOT, "drm", "renderD128", "device"))
    os.symlink("../../pci/devices/" + EGPU, os.path.join(FAKE_ROOT, "drm", "card1", "device"))
    os.symlink("../../pci/devices/" + EGPU, os.path.join(FAKE_ROOT, "drm", "renderD129", "device"))

    # 雷电隧道
    tb = os.path.join(FAKE_ROOT, "thunderbolt", "devices", "0-1")
    os.makedirs(tb, exist_ok=True)
    _write(os.path.join(tb, "authorized"), "1")
    os.symlink("../../../pci/devices/" + EGPU, os.path.join(tb, "device"))

    main.PCI_DIR = dev
    main.DRM_DIR = os.path.join(FAKE_ROOT, "drm")
    main.TB_DIR = os.path.join(FAKE_ROOT, "thunderbolt", "devices")
    return FAKE_ROOT


def teardown_fake_sysfs():
    if FAKE_ROOT:
        shutil.rmtree(FAKE_ROOT, ignore_errors=True)


class CgroupParseTest(unittest.TestCase):
    def test_parses_service(self):
        self.assertEqual(
            main._parse_cgroup_unit("0::/system.slice/gamescope-session-plus@gamescope.service\n"),
            "gamescope-session-plus@gamescope.service",
        )

    def test_parses_scope_and_rejects_garbage(self):
        self.assertEqual(
            main._parse_cgroup_unit("0::/user.slice/user-1000.slice/session-2.scope"),
            "session-2.scope",
        )
        self.assertIsNone(main._parse_cgroup_unit(""))
        self.assertIsNone(main._parse_cgroup_unit("0::/"))


class RestartSessionTest(unittest.TestCase):
    """回归：按钮曾经因为用 list-unit-files 判断模板实例而直接失败。"""

    def setUp(self):
        self.launched = []
        self._orig = (
            main._discover_session_unit,
            main._launch_detached,
            main._which,
            main._unit_state,
        )
        main._discover_session_unit = lambda: (None, None)
        main._launch_detached = lambda command: self.launched.append(command)
        main._which = lambda name: None
        main._unit_state = lambda unit: None

    def tearDown(self):
        (
            main._discover_session_unit,
            main._launch_detached,
            main._which,
            main._unit_state,
        ) = self._orig

    def test_fast_restarts_discovered_unit(self):
        main._discover_session_unit = lambda: (
            "gamescope-session-plus@gamescope.service",
            "cgroup:gamescope",
        )
        result = main._restart_session("fast")
        self.assertTrue(result["ok"], result)
        self.assertIn("systemctl restart gamescope-session-plus@gamescope.service", self.launched[0])

    def test_fast_without_anything_fails_loudly(self):
        result = main._restart_session("fast")
        self.assertFalse(result["ok"])
        self.assertIn("没找到", result["message"])
        self.assertEqual(self.launched, [])

    def test_roundtrip_prefers_session_select(self):
        main._which = lambda name: "/usr/bin/steamos-session-select"
        main._unit_state = lambda unit: "active" if unit == "sddm.service" else None
        result = main._restart_session("roundtrip")
        self.assertTrue(result["ok"], result)
        self.assertIn("steamos-session-select plasma", self.launched[0])
        self.assertIn("on-active=12", self.launched[0])
        self.assertIn("systemctl restart sddm.service", self.launched[0])

    def test_roundtrip_without_return_path_refuses(self):
        # 找不到回程手段就不能把人扔进桌面模式
        main._which = lambda name: "/usr/bin/steamos-session-select"
        result = main._restart_session("roundtrip")
        self.assertFalse(result["ok"])
        self.assertEqual(self.launched, [])

    def test_fast_prefers_display_manager(self):
        # ROG Ally 上会话由 sddm 拉起，重启 sddm 才是对的
        main._discover_session_unit = lambda: ("gamescope-session.service", "known")
        main._unit_state = lambda unit: "active" if unit == "sddm.service" else None
        result = main._restart_session("fast")
        self.assertTrue(result["ok"], result)
        self.assertIn("systemctl restart sddm.service", self.launched[0])

    def test_roundtrip_falls_back_to_unit(self):
        main._discover_session_unit = lambda: ("steam-session.service", "known")
        result = main._restart_session("roundtrip")
        self.assertTrue(result["ok"], result)
        self.assertIn("systemctl restart steam-session.service", self.launched[0])

    def test_display_manager_fallback(self):
        main._unit_state = lambda unit: "active" if unit == "sddm.service" else None
        result = main._restart_session("fast")
        self.assertTrue(result["ok"], result)
        self.assertIn("systemctl restart sddm.service", self.launched[0])


class DetectionTest(unittest.TestCase):
    def setUp(self):
        build_fake_sysfs()

    def tearDown(self):
        teardown_fake_sysfs()

    def test_identifies_egpu_and_internal(self):
        state = main._collect()
        self.assertTrue(state["ok"])
        self.assertIsNotNone(state["egpu"])
        self.assertEqual(state["egpu"]["pci"], EGPU)
        self.assertEqual(state["egpu"]["driver"], "amdgpu")
        self.assertEqual(state["egpu"]["drm"], ["card1", "renderD129"])
        self.assertEqual(state["egpu"]["vram_gb"], 16.0)
        self.assertEqual(state["egpu"]["thunderbolt"]["path"], "0-1")
        self.assertTrue(state["egpu"]["thunderbolt"]["authorized"])
        self.assertEqual([g["pci"] for g in state["internal"]], [IGPU])
        self.assertEqual(state["primary"]["pci"], IGPU)

    def test_igpu_recognized_by_edp_without_boot_vga(self):
        # ROG Ally X 的 iGPU 是 class 0x038000，内核不给 boot_vga 属性
        os.remove(os.path.join(FAKE_ROOT, "pci", "devices", IGPU, "boot_vga"))
        state = main._collect()
        self.assertEqual([g["pci"] for g in state["internal"]], [IGPU])
        self.assertTrue(state["internal"][0]["internal"])
        self.assertIn("card0-eDP-1", state["internal"][0]["connectors"])
        self.assertEqual(state["egpu"]["pci"], EGPU)

    def test_connectors_listed(self):
        state = main._collect()
        self.assertEqual(state["egpu"]["connectors"], ["card1-DP-7", "card1-HDMI-A-1"])
        self.assertFalse(state["egpu"]["internal"])

    def test_sibling_audio_detected(self):
        siblings = main._sibling_functions(EGPU)
        self.assertEqual(siblings, [(EGPU_AUDIO, "snd_hda_intel")])

    def test_lists_both_drm_nodes(self):
        self.assertEqual(main._drm_nodes(EGPU), ["card1", "renderD129"])
        self.assertEqual(main._drm_nodes(IGPU), ["card0", "renderD128"])

    def test_reads_live_metrics(self):
        state = main._collect()
        self.assertEqual(
            state["egpu"]["metrics"],
            {"busy": 37, "temp_c": 58, "power_w": 145, "sclk_mhz": 2100, "vram_used_gb": 6.6},
        )


class EjectTest(unittest.TestCase):
    def setUp(self):
        build_fake_sysfs()
        self.drv = os.path.join(FAKE_ROOT, "pci", "drivers")
        self.dev = os.path.join(FAKE_ROOT, "pci", "devices")

    def tearDown(self):
        teardown_fake_sysfs()

    def _unbind_calls(self, driver):
        path = os.path.join(self.drv, driver, "unbind")
        with open(path, "r", encoding="utf-8") as handle:
            return [line for line in handle.read().split("\n") if line]

    def test_eject_orders_unbind_then_remove(self):
        result = main._eject(keep_dock=True, fast=True)
        self.assertTrue(result["ok"], result)
        # 音频先解绑，然后显卡
        self.assertEqual(self._unbind_calls("snd_hda_intel"), [EGPU_AUDIO])
        self.assertEqual(self._unbind_calls("amdgpu"), [EGPU])
        self.assertTrue(os.path.exists(os.path.join(self.dev, EGPU, "remove")))

    def test_keep_dock_leaves_thunderbolt_authorized(self):
        main._eject(keep_dock=True, fast=True)
        tb = os.path.join(FAKE_ROOT, "thunderbolt", "devices", "0-1", "authorized")
        with open(tb, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), "1")

    def test_default_eject_is_full_poweroff(self):
        # 坞上没别的接口，默认就该整坞断电
        result = main._eject(fast=True)
        self.assertTrue(result["ok"], result)
        tb = os.path.join(FAKE_ROOT, "thunderbolt", "devices", "0-1", "authorized")
        with open(tb, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), "0")
        self.assertTrue(main._DOCK_STATE["powered_off"])
        self.assertIn("物理重插", result["message"])

    def test_keep_dock_does_not_mark_powered_off(self):
        main._eject(keep_dock=True, fast=True)
        self.assertFalse(main._DOCK_STATE["powered_off"])

    def test_full_eject_revokes_thunderbolt(self):
        main._eject(keep_dock=False, fast=True)
        tb = os.path.join(FAKE_ROOT, "thunderbolt", "devices", "0-1", "authorized")
        with open(tb, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), "0")

    def test_refuses_when_in_use_without_force(self):
        original = main._dri_users
        main._dri_users = lambda nodes: [{"pid": 1234, "name": "steamwebhelper"}]
        try:
            result = main._eject(keep_dock=True, fast=True)
        finally:
            main._dri_users = original
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("in_use"))
        self.assertEqual(self._unbind_calls("amdgpu"), [])

    def test_force_overrides_in_use(self):
        original = main._dri_users
        main._dri_users = lambda nodes: [{"pid": 1234, "name": "game"}]
        try:
            result = main._eject(keep_dock=True, force=True, fast=True)
        finally:
            main._dri_users = original
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._unbind_calls("amdgpu"), [EGPU])

    def test_internal_gpu_not_selectable(self):
        # 内置显卡根本不在候选池里，传地址也选不中
        result = main._eject(keep_dock=True, pci=IGPU, fast=True)
        self.assertFalse(result["ok"])
        self.assertIn("不在可卸载", result["message"])
        self.assertEqual(self._unbind_calls("amdgpu"), [])

    def test_console_guard_blocks_eject(self):
        # 防御性检查：万一目标成了控制台 fb0 的卡，硬拒绝
        original = main._console_pci
        main._console_pci = lambda: EGPU
        try:
            result = main._eject(keep_dock=True, fast=True)
        finally:
            main._console_pci = original
        self.assertFalse(result["ok"])
        self.assertIn("主显卡", result["message"])
        self.assertEqual(self._unbind_calls("amdgpu"), [])

    def test_unbind_failure_skips_remove(self):
        # 把 amdgpu 的 unbind 变成目录，写入必然失败
        glitch = os.path.join(self.drv, "amdgpu", "unbind")
        os.remove(glitch)
        os.makedirs(glitch)
        result = main._eject(keep_dock=True, fast=True)
        self.assertFalse(result["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.dev, EGPU, "remove")))


class SleepGuardTest(unittest.TestCase):
    def setUp(self):
        self.guard = main.SleepGuard()
        self.guard.load()
        self.events = []
        self.eject_calls = []
        self.refresh_calls = []
        self._orig = (main._collect, main._eject, main._refresh)

    def tearDown(self):
        main._collect, main._eject, main._refresh = self._orig

    def _fake_state(self, users=None):
        gpu = {
            "pci": EGPU,
            "name": "AMD eGPU",
            "driver": "amdgpu",
            "drm": ["card1"],
            "boot_vga": False,
            "users": users or [],
            "card_users": [],
        }
        return {"ok": True, "egpu": gpu, "others": [], "internal": [], "primary": None,
                "session": {}, "warnings": []}

    def _install(self, state):
        main._collect = lambda: state
        main._refresh = lambda: state

        def fake_eject(**kwargs):
            self.eject_calls.append(kwargs)
            return {"ok": True, "message": "ok", "steps": []}

        main._eject = fake_eject

    def test_mode_off_does_nothing(self):
        self.guard.set_mode("off")
        self._install(self._fake_state())
        before = self.guard.event_id
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(self.eject_calls, [])
        self.assertEqual(self.guard.event_id, before)

    def test_idle_and_free_ejects_before_sleep(self):
        self.guard.set_mode("idle")
        self._install(self._fake_state())
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(len(self.eject_calls), 1)
        self.assertTrue(self.eject_calls[0]["keep_dock"])
        self.assertFalse(self.eject_calls[0]["force"])
        self.assertEqual(self.guard.last_event["kind"], "sleep")

    def test_idle_and_busy_skips_with_event(self):
        self.guard.set_mode("idle")
        self._install(self._fake_state(users=[{"pid": 42, "name": "proton"}]))
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(self.eject_calls, [])
        self.assertEqual(self.guard.last_event["kind"], "skip")
        self.assertIn("proton(42)", self.guard.last_event["message"])

    def test_compositor_holding_card_never_gets_ejected(self):
        # gamescope 把这张卡当主显卡（持有 cardN）：弹出会让整个会话黑屏
        self.guard.set_mode("always")
        state = self._fake_state(users=[{"pid": 7314, "name": "gamescope-wl", "nodes": ["card1"]}])
        state["egpu"]["card_users"] = [{"pid": 7314, "name": "gamescope-wl", "nodes": ["card1"]}]
        state["egpu"]["compositor_users"] = [{"pid": 7314, "name": "gamescope-wl", "nodes": ["card1"]}]
        self._install(state)
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(self.eject_calls, [])
        self.assertEqual(self.guard.last_event["kind"], "skip")
        self.assertIn("合成器", self.guard.last_event["message"])

    def test_inert_holders_are_not_counted(self):
        # systemd / steam 常驻占用不算"有人在用"
        self.assertTrue(main._is_inert("systemd-logind"))
        self.assertTrue(main._is_inert("steamwebhelper"))
        self.assertTrue(main._is_inert("reaper"))
        self.assertFalse(main._is_inert("kwin_wayland"))
        self.assertFalse(main._is_inert("GameThread"))

    def test_always_ejects_even_when_busy(self):
        self.guard.set_mode("always")
        self._install(self._fake_state(users=[{"pid": 42, "name": "proton"}]))
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(len(self.eject_calls), 1)
        self.assertTrue(self.eject_calls[0]["force"])

    def test_no_egpu_before_sleep_is_quiet(self):
        self.guard.set_mode("idle")
        state = self._fake_state()
        state["egpu"] = None
        self._install(state)
        before = self.guard.event_id
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(self.eject_calls, [])
        self.assertEqual(self.guard.event_id, before)

    def test_wake_refreshes_and_reports(self):
        self.guard.set_mode("idle")
        self._install(self._fake_state())
        self.guard._on_prepare_for_sleep(False)
        self.assertEqual(self.guard.last_event["kind"], "wake")

    def test_eject_failure_marks_error(self):
        self.guard.set_mode("idle")
        state = self._fake_state()

        def failing_eject(**kwargs):
            return {"ok": False, "message": "解绑失败", "steps": []}

        main._collect = lambda: state
        main._eject = failing_eject
        self.guard._on_prepare_for_sleep(True)
        self.assertEqual(self.guard.last_event["kind"], "error")
        self.assertIn("解绑失败", self.guard.last_event["message"])

    def test_set_mode_validates_and_persists(self):
        self.assertTrue(self.guard.set_mode("always"))
        with open(self.guard._settings_path(), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["sleep_mode"], "always")
        self.assertFalse(self.guard.set_mode("bogus"))
        self.assertEqual(self.guard.sleep_mode, "always")

    def test_snapshot_shape(self):
        snap = self.guard.snapshot()
        for key in ("mode", "monitor", "inhibited", "inhibitor_available", "last_event"):
            self.assertIn(key, snap)


if __name__ == "__main__":
    unittest.main(verbosity=2)
