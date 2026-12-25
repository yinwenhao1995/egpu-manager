# 让 AI 远程帮你调试 SteamOS 掌机（SSH 通道搭建指南）

> 适用：SteamOS 3.x 掌机（Steam Deck、ROG Ally、Legion Go 等社区镜像）
> 前提：掌机和 AI 所在的设备（手机 / 电脑）在**同一个局域网**
> 版本：v1.0 ｜ 实测环境：ROG Xbox Ally X + SteamOS（kernel 7.2.7 neptune）

---

## 0. 这份文档解决什么问题

AI 在聊天窗口里只能"猜"。你把 `journalctl`、`sysfs`、`lspci` 的输出贴给它，它才能判断——但掌机上敲命令、复制长输出都很痛苦，一轮一轮贴效率极低。

开一条 SSH 通道后，AI 可以自己读日志、逐条试命令、改完立刻验证。一次会话能替代几十轮"你贴我看"。

**但先明确边界**（很重要，避免期待错位）：

| AI 能做的 | AI 做不到的 |
|---|---|
| 读 `journalctl` / `sysfs` / `/proc` / 配置文件 | 看你的屏幕（除非你截图） |
| 按你的授权执行 `systemctl`、写 sysfs、装插件 | 按物理按键、拔插线缆 |
| 分析日志定位根因、改代码、重启服务 | 机器睡死了把它救活（只能等你强制重启） |
| 生成可复现的修复和验证步骤 | 替你做登录、支付、验证码这类操作 |

---

## 1. 方案概览

```
[ 掌机 sshd ]  ←—— 同一局域网 ——→  [ AI 宿主：ssh 客户端 ]
     ↑                                      │
     └── 只接受一把指定公钥 ────────────────┘
         临时免密 sudo（可一条命令撤销）
```

三个关键设计：

1. **公钥认证**：AI 自己生成密钥对，你只看到公钥——**不要给密码**
2. **临时免密 sudo**：AI 才能读内核日志、重启服务、写 sysfs；用完一条命令撤销
3. **只开给一个密钥**：不做通配、不开密码登录（`sshd_config` 一概不动）

---

## 2. 准备（桌面模式，2 分钟）

1. 切到**桌面模式**
2. 连上 Wi-Fi，确认 IP：

```bash
ip -4 addr show scope global | awk '/inet /{print $2}'
```

拿到类似 `192.168.1.23/24` 的结果，记下 `192.168.1.23`。

3. 确认 AI 宿主和掌机能互通（在 AI 那台设备上 `ping 192.168.1.23`）。

> 不在同一局域网？见 [第 8 节](#8-进阶)。

---

## 3. 三步开通

### 第 1 步：让 AI 生成密钥对并给你公钥

你对 AI 说：

> 给我一对 ed25519 密钥，私钥你自己留着，把公钥（一行 `ssh-ed25519 AAAA...`）发我。

公钥可以随意公开，**私钥必须留在 AI 那台设备上**。

### 第 2 步：一键授权（推荐）

把下面脚本存成 `ai-ssh-grant.sh`，或者直接用附件，然后：

```bash
sudo bash ai-ssh-grant.sh 'ssh-ed25519 AAAAC3Nza... ai-debug'
```

它会做三件事并逐条报告：

1. `systemctl enable --now sshd`（自动识别 `sshd.service` / `ssh.service`）
2. 把这条公钥追加进 `~/.ssh/authorized_keys`（权限、属主一并修好）
3. 往 `/etc/sudoers` 写一个**带标记块**的免密规则：先备份 → `visudo -cf` 校验 → 失败自动还原

成功输出长这样：

```
== 第 1 步：开启 sshd ==
  ✔ sshd.service
== 第 2 步：写入公钥 ==
  已追加到 /home/deck/.ssh/authorized_keys
== 第 3 步：临时免密 sudo ==
  ✔ sudoers 校验通过

== 完成 ==
  本机 IP: 192.168.1.23
  连接串 : ssh deck@192.168.1.23
  撤销   : sudo bash ai-ssh-revoke.sh
```

### 第 3 步（等价的手动版，不想用脚本时）

```bash
# 1) 开 sshd
sudo systemctl enable --now sshd
systemctl is-active sshd          # 应该是 active

# 2) 装公钥
mkdir -p ~/.ssh && chmod 700 ~/.ssh
echo 'ssh-ed25519 AAAAC3Nza... ai-debug' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys

# 3) 免密 sudo（带备份和校验，失败自动还原）
sudo cp -a /etc/sudoers /etc/sudoers.ai-backup
sudo sh -c 'printf "\n# >>> ai-ssh >>>\ndeck ALL=(root) NOPASSWD: ALL\n# <<< ai-ssh <<<\n" >> /etc/sudoers'
sudo visudo -cf /etc/sudoers && echo "校验通过" || sudo cp -a /etc/sudoers.ai-backup /etc/sudoers
```

> **为什么直接改 `/etc/sudoers` 而不是 `/etc/sudoers.d/`？**
> 部分 SteamOS 镜像的 `/etc/sudoers` 里没有 `#includedir /etc/sudoers.d`，写进去的文件会被静默忽略。实测遇到过：文件写成功、`sudo -n true` 依然要密码。
> 直接改主文件 + 标记块 + 校验，最稳；标记块也方便用 `sed` 精确删除。

---

## 4. 把连接信息交给 AI

直接发这一行：

```
ssh deck@192.168.1.23
```

AI 侧的建议用法（让它不要卡在主机指纹确认上）：

```bash
ssh -i ~/.ssh/<私钥> \
    -o BatchMode=yes \
    -o StrictHostKeyChecking=accept-new \
    -o UserKnownHostsFile=/dev/null \
    -o ConnectTimeout=8 \
    deck@192.168.1.23 'echo connected; hostname; uname -r'
```

`BatchMode=yes` 的好处：连不上会立刻失败而不是卡在密码提示，便于 AI 判断连通性。

---

## 5. AI 常用的只读命令（可以直接喂给它）

把这段作为"允许的操作范围"交给 AI，能显著减少来回确认：

```bash
# 系统与内核
. /etc/os-release; echo "$PRETTY_NAME / $(uname -r)"
cat /sys/power/mem_sleep

# 显卡拓扑
lspci -nn | grep -Ei 'vga|3d|display'
for d in /sys/bus/pci/devices/*/; do
  cls=$(cat "$d/class" 2>/dev/null) || continue
  case "$cls" in 0x03*) echo "$(basename $d) class=$cls boot_vga=$(cat $d/boot_vga 2>/dev/null) drv=$(basename $(readlink -f $d/driver 2>/dev/null) 2>/dev/null)";; esac
done

# 雷电 / USB4 链路
for t in /sys/bus/thunderbolt/devices/*/; do
  [ -r "$t/authorized" ] && echo "$(basename $t) authorized=$(cat $t/authorized)"
done

# 会话（谁在管游戏模式）
pgrep -x gamescope-wl | while read p; do echo "gamescope $p -> $(tail -1 /proc/$p/cgroup | sed 's|.*/||')"; done
systemctl --user list-units --all --no-pager | grep -Ei 'gamescope|steam-session'

# 日志（定位挂死/驱动问题）
journalctl -b -k --no-pager | tail -50
journalctl -b -1 -k --no-pager | tail -30      # 上一次启动，睡死取证用
```

---

## 6. 撤销（一条命令）

```bash
sudo bash ai-ssh-revoke.sh
```

它会：删掉当初那条公钥（按记录的指纹精确匹配）→ 删掉 `/etc/sudoers` 里的标记块并校验 → 打印剩余状态。

**手动版**：

```bash
# 删公钥（把 <公钥主体> 换成 ssh-ed25519 后面那串）
sed -i '/<公钥主体>/d' ~/.ssh/authorized_keys

# 删免密 sudo
sudo sed -i '/# >>> ai-ssh >>>/,/# <<< ai-ssh <<</d' /etc/sudoers
sudo chmod 440 /etc/sudoers && sudo visudo -cf /etc/sudoers
```

> `sed -i` 会重建文件、把权限变成 644，`sudo` 对 `/etc/sudoers` 的权限有要求，**改完一定补 `chmod 440`**。

**撤销后 AI 立刻进不来**（公钥失效），但 `sshd` 仍在跑——你自己还能用。想彻底关：`sudo systemctl disable --now sshd`。

---

## 7. 安全须知（请务必读完再发布/使用）

- **只在可信局域网**。这是给"AI 帮你修机器"用的临时通道，不是长期远程访问方案。
- **不要给密码**。公钥方案下 AI 只需要你贴一行公开信息，泄密面为零。
- **用完就撤**。`ai-ssh-revoke.sh` 一条命令，别让通道长期挂着。
- **免密 sudo = 完全 root**。这段窗口期内，能 ssh 进来的人能做任何事。所以：撤销 → 需要时再开。
- **公钥可以加限制**（可选）：
  ```
  from="192.168.1.0/24",command="/bin/false" ssh-ed25519 AAAA... ai-debug
  ```
  注意 `command=` 会让普通交互式登录失效，想保留交互就别加。
- 在公共 Wi-Fi（酒店、咖啡厅）上**不要开**。

---

## 8. 进阶

### 8.1 让 AI 的操作在桌面上可见（推荐）

不放心"AI 在黑箱里跑命令"？给它开一个进度窗口：

```bash
: > /tmp/ai-progress.log

systemd-run --user --unit=ai-progress --collect --quiet \
  konsole --title "AI 操作日志" -e sh -c 'tail -n +1 -f /tmp/ai-progress.log'
```

之后 AI 每做一步就往 `/tmp/ai-progress.log` 写一行，你在桌面上实时看着。

> 为什么用 `systemd-run --user` 而不是直接 `konsole`？
> 直接启动时如果只给了 `DISPLAY` 没给 `XAUTHORITY`，Qt 程序会连不上显示、**闪一下就退出**。`systemd-run --user` 会继承完整会话环境，稳定。

### 8.2 跨网络 / 不在同一局域网

用 **Tailscale**（两端各装一个，登录同一账号），拿到 `100.x.x.x` 地址后走完全相同的流程。公网直连不推荐。

### 8.3 一键授权（Decky 插件版）

如果机器上已经装了 Decky Loader，可以装 `egpu-manager` 插件：面板里有「一键授权远程访问 / 撤销远程访问」。

原理：**Decky 插件后端本身就是 root**，所以写公钥、开 sshd、写 sudoers 全都不用密码，一次点击完成——适合手上只有掌机、打字很痛苦的场景。

（这是本项目自带的插件，源码和安装包见同目录 `egpu-manager.zip`。）

---

## 9. 常见问题

**Q：`systemctl enable sshd` 报只读文件系统**
A：`sudo steamos-readonly disable` 后再试，装完可以 `sudo steamos-readonly enable`。注意 `/etc` 通常是 overlay 可写的，`/usr` 才是只读。

**Q：`sshd` 起不来**
A：试 `sudo systemctl start ssh.socket`（socket 激活模式），或用 `ss -ltn | grep :22` 确认端口在监听。

**Q：AI 连上了但报 `Permission denied (publickey)`**
A：三种可能：① 公钥没写进 `authorized_keys`；② `~/.ssh` 权限不是 700 或文件不是 600；③ 你用的是 root 用户而公钥装在 deck 用户下。

**Q：sudo 密码反复输错**
A：终端里输密码**不回显**（连星号都没有），掌机小键盘很容易错。建议改用脚本一次性完成，或让 AI 用公钥路径绕开密码。

**Q：AI 说连不上 / 超时**
A：① 两端是否真的在同一网段（`192.168.1.x` vs `192.168.2.x` 就是不通）；② 路由器是否开了"AP 隔离"；③ 掌机是否在睡眠（睡了网络就断）。

**Q：黑屏 / 死机了怎么办**
A：AI 救不了物理层。拔插线缆、长按电源强制重启，然后重新开通道。这也是为什么"改动危险操作前先问一句"很重要。

---

## 10. 附录：这次实战踩到的坑（值得抄作业）

| 坑 | 现象 | 解法 |
|---|---|---|
| `/etc/sudoers.d/*` 被忽略 | 文件写成功，`sudo -n true` 仍要密码 | 直接改 `/etc/sudoers` + 标记块 + `visudo -cf` 校验 |
| `sed -i` 改 sudoers | 权限变 644，sudo 行为异常 | 改完 `chmod 440 /etc/sudoers` |
| `list-unit-files` 判断模板实例 | `gamescope-session-plus@x.service` 永远查不到 | 用 `systemctl show -p LoadState` 或 `/proc/<pid>/cgroup` 反查 |
| 直接 `DISPLAY=:0 konsole` | 窗口闪一下就消失 | 用 `systemd-run --user` 继承会话环境 |
| `unbind` + `bind` 显卡驱动 | 重绑报 `EEXIST`，显卡废到重启 | 别用这对操作；要重来用「`remove` + 多次 `rescan`」或物理拔插 |
| 热插拔后 rescan 一次不成功 | 设备没回来 | 重试 2–3 次；失败了物理拔插一次坞（全新枚举最干净） |

---

> 本文可自由转载、修改、二次发布。如果它帮你省下了一晚上的排查，就够了。
