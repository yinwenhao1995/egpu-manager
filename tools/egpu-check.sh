#!/usr/bin/env bash
# =============================================================================
# 显卡屋管家 · 掌机端一键检查（默认只读，不改任何状态）
#
# 用法（桌面模式终端）：
#   bash egpu-check.sh              # 只打印报告
#   bash egpu-check.sh --install    # 打印报告 + 用同目录的 egpu-manager.zip 升级插件
#
# 说明：
#   * 全程不需要 sudo（--install 里重启 plugin_loader 那一步会用 sudo）
#   * 报告直接整段复制给我就行，没有隐私内容（只有设备名和 PCI 地址）
# =============================================================================

ZIP="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/egpu-manager.zip"
STAMP="$(date '+%F %T')"

say() { printf '%s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

say "===== 显卡屋检查 $STAMP ====="

# --------------------------------------------------------------------------
say ""
say "[系统]"
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release 2>/dev/null
  say "  ${PRETTY_NAME:-unknown}"
fi
say "  kernel $(uname -r 2>/dev/null)"
if [ -r /sys/power/mem_sleep ]; then
  say "  mem_sleep: $(cat /sys/power/mem_sleep)"
fi

# --------------------------------------------------------------------------
say ""
say "[显示设备]"
gpu_count=0
egpu_addr=""
for d in /sys/bus/pci/devices/*/; do
  cls="$(cat "$d/class" 2>/dev/null)" || continue
  case "$cls" in
    0x03*) ;;
    *) continue ;;
  esac
  gpu_count=$((gpu_count + 1))
  addr="$(basename "$d")"
  drv=""
  if [ -L "$d/driver" ]; then
    drv="$(basename "$(readlink -f "$d/driver" 2>/dev/null)" 2>/dev/null)"
  fi
  boot="$(cat "$d/boot_vga" 2>/dev/null)"
  name=""
  if have lspci; then
    name="$(lspci -s "$addr" 2>/dev/null | cut -d' ' -f2-)"
  fi
  printf '  %s  boot_vga=%s  driver=%s  %s\n' \
    "$addr" "${boot:--}" "${drv:--}" "${name:-?}"
done
if [ "$gpu_count" -eq 0 ]; then
  say "  (一个显示设备都没找到，这不正常)"
fi

# --------------------------------------------------------------------------
say ""
say "[雷电 / USB4]"
tb_count=0
tb_unauth=0
for t in /sys/bus/thunderbolt/devices/*/; do
  [ -r "$t/authorized" ] || continue
  tb_count=$((tb_count + 1))
  auth="$(cat "$t/authorized" 2>/dev/null)"
  [ "$auth" = "0" ] && tb_unauth=$((tb_unauth + 1))
  printf '  %s  authorized=%s\n' "$(basename "$t")" "${auth:-?}"
done
if [ "$tb_count" -eq 0 ]; then
  say "  (没有雷电设备节点 —— 坞很可能已被去授权或断电)"
fi

# --------------------------------------------------------------------------
say ""
say "[DRM 节点]"
drm_count=0
for c in /sys/class/drm/card[0-9]*; do
  [ -e "$c" ] || continue
  drm_count=$((drm_count + 1))
  dev=""
  if [ -e "$c/device" ]; then
    dev="$(basename "$(readlink -f "$c/device" 2>/dev/null)" 2>/dev/null)"
  fi
  printf '  %s -> %s\n' "$(basename "$c")" "${dev:-?}"
done
[ "$drm_count" -eq 0 ] && say "  (没有 card 节点)"

# --------------------------------------------------------------------------
say ""
say "[会话 / 谁在管游戏模式]"
if have pgrep; then
  for p in $(pgrep -x gamescope 2>/dev/null); do
    unit="$(tail -1 "/proc/$p/cgroup" 2>/dev/null | sed 's|.*/||')"
    printf '  gamescope pid %s -> %s\n' "$p" "${unit:-?}"
  done
  first_steam="$(pgrep -x steam 2>/dev/null | head -1)"
  if [ -n "$first_steam" ]; then
    unit="$(tail -1 "/proc/$first_steam/cgroup" 2>/dev/null | sed 's|.*/||')"
    printf '  steam pid %s -> %s\n' "$first_steam" "${unit:-?}"
  fi
fi
for tool in steamos-session-select steam-session-select; do
  if have "$tool"; then
    say "  $tool: $(command -v "$tool")"
  else
    say "  $tool: 无"
  fi
done
say "  匹配到的 systemd 单元:"
systemctl list-units --all --no-pager 2>/dev/null \
  | grep -Ei 'gamescope|steam-session|steam-installer' \
  | head -8 | sed 's/^/    /'
[ -z "$(systemctl list-units --all --no-pager 2>/dev/null | grep -Ei 'gamescope|steam-session' | head -1)" ] \
  && say "    (没有匹配的单元)"

# --------------------------------------------------------------------------
say ""
say "[本次启动的雷电/amdgpu 日志]"
if have journalctl; then
  journalctl -b -k --no-pager 2>/dev/null \
    | grep -Ei 'thunderbolt|amdgpu' | tail -12 | sed 's/^/  /'
  say ""
  say "[上一次启动的内核尾部（睡死取证用）]"
  prev="$(journalctl -b -1 -k --no-pager 2>/dev/null | tail -8)"
  if [ -n "$prev" ]; then
    printf '%s\n' "$prev" | sed 's/^/  /'
  else
    say "  (没有上一次启动的记录)"
  fi
fi

# --------------------------------------------------------------------------
say ""
say "[结论]"
if [ "$gpu_count" -le 1 ] && [ "$tb_unauth" -gt 0 ]; then
  say "  坞被去授权了 → 先物理拔插一次坞，再重新检查"
elif [ "$gpu_count" -le 1 ] && [ "$tb_count" -eq 0 ]; then
  say "  完全看不到坞 → 检查线缆/坞供电，或先拔插一次"
elif [ "$gpu_count" -le 1 ]; then
  say "  只看到内置 GPU → 坞在，但显卡没枚举出来（内核层没通）"
else
  say "  显卡在总线上 → 剩下的问题在图形会话层（gamescope/Steam 没接管）"
fi

# --------------------------------------------------------------------------
# 可选：顺手升级插件
# --------------------------------------------------------------------------
if [ "${1:-}" = "--install" ]; then
  say ""
  say "[升级插件]"
  if [ ! -f "$ZIP" ]; then
    say "  找不到 $ZIP"
    say "  请把 egpu-manager.zip 和本脚本放在同一个目录再跑"
    exit 1
  fi
  mkdir -p "$HOME/homebrew/plugins"
  rm -rf "$HOME/homebrew/plugins/egpu-manager"
  if have unzip; then
    unzip -oq "$ZIP" -d "$HOME/homebrew/plugins/"
  else
    python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" \
      "$ZIP" "$HOME/homebrew/plugins/" || exit 1
  fi
  say "  已解压到 $HOME/homebrew/plugins/egpu-manager"
  sudo systemctl restart plugin_loader && say "  plugin_loader 已重启，回游戏模式打开面板"
else
  say ""
  say "[手动升级插件的命令]"
  say "  rm -rf ~/homebrew/plugins/egpu-manager"
  say "  unzip -o ~/egpu-manager.zip -d ~/homebrew/plugins/"
  say "  sudo systemctl restart plugin_loader"
  say ""
  say "或者把本脚本和 zip 放同一目录，直接：bash egpu-check.sh --install"
fi

say ""
say "===== 结束：以上内容整段复制给我 ====="
