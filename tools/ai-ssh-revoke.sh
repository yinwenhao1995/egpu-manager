#!/usr/bin/env bash
# =============================================================================
# ai-ssh-revoke.sh — 撤销 AI 的 SSH 访问与免密 sudo
#
# 用法： sudo bash ai-ssh-revoke.sh
#
# 会做三件事：
#   1. 从 authorized_keys 里删掉当初那条公钥（按记录的指纹精确匹配）
#   2. 从 /etc/sudoers 里删掉标记块，并校验
#   3. 打印剩余状态
#
# 不会停 sshd —— 你自己可能还要用。想关：sudo systemctl disable --now sshd
# =============================================================================
set -euo pipefail

[ "$(id -u)" = "0" ] || exec sudo bash "$0" "$@"

USER_NAME="${SUDO_USER:-deck}"
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
SSH_DIR="$HOME_DIR/.ssh"
KEYS="$SSH_DIR/authorized_keys"
BODY_FILE="$SSH_DIR/.ai-ssh-body"

echo "== 1/2 移除公钥 =="
if [ -f "$BODY_FILE" ] && [ -f "$KEYS" ]; then
  BODY="$(cat "$BODY_FILE")"
  if [ -n "$BODY" ]; then
    grep -vF "$BODY" "$KEYS" > "$KEYS.tmp" || true
    mv "$KEYS.tmp" "$KEYS"
    chmod 600 "$KEYS"
    chown "$USER_NAME":"$USER_NAME" "$KEYS"
    echo "  ✔ 已删除对应公钥"
  fi
  rm -f "$BODY_FILE"
else
  echo "  没有记录的公钥指纹（可能已撤销过）"
fi

echo "== 2/2 移除免密 sudo =="
if grep -q '# >>> ai-ssh >>>' /etc/sudoers; then
  sed -i '/# >>> ai-ssh >>>/,/# <<< ai-ssh <<</d' /etc/sudoers
  chown root:root /etc/sudoers
  chmod 440 /etc/sudoers
  if visudo -cf /etc/sudoers >/dev/null 2>&1; then
    echo "  ✔ 已删除规则，校验通过"
  else
    if [ -f /etc/sudoers.ai-backup ]; then
      cp -a /etc/sudoers.ai-backup /etc/sudoers
      chown root:root /etc/sudoers; chmod 440 /etc/sudoers
      echo "  ⚠ 校验失败，已从备份还原"
    else
      echo "  ✘ 校验失败且没有备份，请手动检查 /etc/sudoers"
    fi
  fi
else
  echo "  没有找到标记块（可能已撤销过）"
fi

echo
echo "== 当前状态 =="
echo "  authorized_keys 行数: $(wc -l < "$KEYS" 2>/dev/null || echo 0)"
echo "  免密规则: $(grep -q '# >>> ai-ssh >>>' /etc/sudoers && echo 仍在 || echo 已移除)"
echo "  sshd: $(systemctl is-active sshd.service 2>/dev/null || systemctl is-active ssh.service 2>/dev/null || echo 未知)"
