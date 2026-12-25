#!/usr/bin/env bash
# =============================================================================
# ai-ssh-grant.sh — 给指定的 AI 公钥开放 SSH 访问 + 临时免密 sudo
#
# 适用：SteamOS 3.x 掌机（Steam Deck / ROG Ally / Legion Go 等）
# 用法： sudo bash ai-ssh-grant.sh 'ssh-ed25519 AAAA... ai-debug'
# 撤销： sudo bash ai-ssh-revoke.sh
#
# 说明：
#   * 只认你传入的这一条公钥，不做任何通配
#   * /etc/sudoers 改动带标记块，先备份、再用 visudo 校验，失败自动还原
#   * 不修改 /etc/ssh/sshd_config，不动密码登录策略
# =============================================================================
set -euo pipefail

KEY="${1:-}"
if [ -z "$KEY" ]; then
  echo "用法: sudo bash $0 'ssh-ed25519 AAAA... 备注'"
  exit 1
fi
case "$KEY" in
  ssh-*|ecdsa-*) ;;
  *) echo "✘ 这看起来不是一条 SSH 公钥（应以 ssh-ed25519 / ssh-rsa / ecdsa- 开头）"; exit 1 ;;
esac

[ "$(id -u)" = "0" ] || { echo "需要 root，请用 sudo 运行"; exit 1; }

USER_NAME="${SUDO_USER:-deck}"
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$HOME_DIR" ] || { echo "✘ 找不到用户 $USER_NAME 的家目录"; exit 1; }
SSH_DIR="$HOME_DIR/.ssh"
KEYS="$SSH_DIR/authorized_keys"
BODY="$(echo "$KEY" | awk '{print $2}')"

echo "== 第 1 步：开启 sshd =="
if systemctl enable --now sshd.service >/dev/null 2>&1; then
  echo "  ✔ sshd.service"
elif systemctl enable --now ssh.service >/dev/null 2>&1; then
  echo "  ✔ ssh.service"
else
  echo "  ✘ 两个单元都没起来；SteamOS 上试：sudo steamos-readonly disable 后再运行"
  exit 1
fi

echo "== 第 2 步：写入公钥 =="
mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"
touch "$KEYS"
if grep -qF "$BODY" "$KEYS"; then
  echo "  公钥已存在，跳过"
else
  printf '%s\n' "$KEY" >> "$KEYS"
  echo "  已追加到 $KEYS"
fi
chmod 600 "$KEYS"
chown -R "$USER_NAME":"$USER_NAME" "$SSH_DIR"
printf '%s' "$BODY" > "$SSH_DIR/.ai-ssh-body"
echo "  （公钥指纹已记录，便于撤销）"

echo "== 第 3 步：临时免密 sudo =="
BACKUP="/etc/sudoers.ai-backup"
[ -f "$BACKUP" ] || cp -a /etc/sudoers "$BACKUP"
if grep -q '# >>> ai-ssh >>>' /etc/sudoers; then
  echo "  规则已存在，跳过"
else
  # 注意：部分 SteamOS 镜像的 /etc/sudoers 没有 include /etc/sudoers.d，
  #      所以这里直接写进 /etc/sudoers，并用标记块便于删除
  printf '\n# >>> ai-ssh >>>\n%s ALL=(root) NOPASSWD: ALL\n# <<< ai-ssh <<<\n' "$USER_NAME" >> /etc/sudoers
  echo "  已追加标记块"
fi
if visudo -cf /etc/sudoers >/dev/null 2>&1; then
  echo "  ✔ sudoers 校验通过"
else
  cp -a "$BACKUP" /etc/sudoers
  echo "  ✘ 校验失败，已还原 /etc/sudoers"; exit 1
fi

echo
echo "== 完成 =="
IPS="$(ip -4 addr show scope global 2>/dev/null | awk '/inet /{print $2}' | cut -d/ -f1 | head -3 | tr '\n' ' ')"
echo "  本机 IP: ${IPS:-（没检测到，检查 Wi-Fi）}"
echo "  连接串 : ssh ${USER_NAME}@<上面的 IP>"
echo "  撤销   : sudo bash ai-ssh-revoke.sh"
