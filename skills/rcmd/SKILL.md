---
name: rcmd
description: Run commands on remote telnet, ssh, serial, serial_bridge, prompt/prompt_bridge or adb devices (embedded boards, dev servers) with stateful sessions, accurate exit codes, and file push/pull, via the `rcmd` CLI. Use whenever a task involves executing shell commands on a remote device over telnet/ssh/serial/serial_bridge/prompt/adb — inspecting logs, checking status, deploying or replacing binaries on a board, running scripts on a board or server. serial_bridge reaches a serial console over a serial-bridge WebSocket gateway on another host; prompt/prompt_bridge drive prompt-only shells with no $? (RT-Thread msh/FinSH, U-Boot) using the shell prompt as the command boundary. Prefer this over raw `ssh host cmd` (no state), `sshpass`, or `tmux send-keys` (no exit code). Devices are pre-configured by name in devices.yaml; the skill ships alongside the rcmd tool.
---

# rcmd — 远程 telnet/ssh/serial/serial_bridge/adb 命令 + 文件传输

`rcmd` 让你在远程 telnet/ssh/serial/serial_bridge/adb 设备上跑命令、传文件，像本地一样：**有状态**（`cd`/env 跨调用保留）、**退出码准确透传**、多种传输方式**统一接口**。已在 `PATH` 中，直接调用 `rcmd`。

其中 `serial_bridge` 用于串口挂在**另一台主机**上的情况：那台机器跑 [serial-bridge](https://github.com/Yo-gurts/serial-bridge) 网关(独占 UART、WebSocket 暴露)，rcmd 连过去操作，用法与本地 `serial` 完全一致(需 `pip install websocket-client`；串口独占，网关侧若已有客户端占着同一口，rcmd 打开会失败)。

`prompt` / `prompt_bridge` 用于 **无 `$?` 的提示符型 shell**(RT-Thread msh/FinSH、U-Boot)——这类 shell 没有 `$?`/分号语法，用 bash 哨兵的 `serial`/`ssh` 会超时。它们改用**提示符重现**作为命令边界(正则,`prompt:` 每设备可配,默认 RT-Thread msh),退出码为启发式(输出命中 `error_pattern:` 默认 `command not found` → 127,否则 0)。`prompt` 走本地串口,`prompt_bridge` 走 serial-bridge 网关。给嵌入式板的 msh 控制台发命令用它,而不是 `serial`。

**约定（cvitek_agent 项目）：在目标设备上执行任何命令一律走 `rcmd`，绝不用裸 `ssh`/`sshpass` 跑命令。** 这是被纠正过的强约束。

## 何时用

任务涉及「在某台远程设备/板子/服务器上执行命令或传文件」时用它，而不是自己拼 `ssh`/`sshpass`/`tmux send-keys`/裸 `scp`。设备已按名字配好（如 `board` = telnet 嵌入式板，`server` = ssh 开发机）。

## 核心命令

```bash
rcmd ls                                            # 先看有哪些设备、是否已连接
rcmd exec <device> "<cmd>"                         # 主力：跑命令，rcmd 退出码 == 远程退出码
rcmd exec <device> "<cmd>" -t 60                   # 单命令超时（秒，默认 30，可用 RCMD_TIMEOUT 覆盖）
rcmd connect <device>                              # 交互式终端（ssh/telnet 自动登录，给人用）
rcmd push <device> <local> <remote>                # 推文件到设备（ssh→scp / telnet→base64 / adb→adb push）
rcmd pull <device> <remote> <local>                # 从设备拉文件（同上，按 transport 自动选路）
rcmd reset <device>                                # 会话乱了/要干净环境时重连
rcmd raw <device> "<keys>"                         # 仅交互式程序用，发原始按键（无退出码）
rcmd logs <device> [n]                             # 调试：看该会话最近原始 I/O
rcmd stop                                          # 停止 daemon
rcmd --help                                        # 完整用法
```

`rcmd connect <device>` 是**给真人用的**：复用 `devices.yaml` 的地址/凭据直接开交互式终端（ssh/telnet，免输用户名密码），登录后 `vi`/`top`/Ctrl-C 等与本地 ssh 一致，不走 daemon。AI 自身不要用 connect（会占住 TTY 不返回），仍用 `exec`；需要用户手工交互时，把 `rcmd connect <device>` 交给用户在终端里执行。

判断成败就看退出码，和本地命令一样：

```bash
rcmd exec board "test -f /etc/foo && echo yes"; echo $?
```

**超时时间可配（默认 30s，偏短）**：编译、拉流、大文件、`reboot` 后等待重连等长命令必然超过 30s，要显式放宽。两种方式，**优先 `-t`**：

- **`-t N`（逐条、实时生效，首选）**：`rcmd exec <dev> "make -j8" -t 1800`。只作用于这一条，不影响其它命令。
- **`RCMD_TIMEOUT=N`（改默认值，有坑）**：改的是「进程启动那一刻」读到的默认值，但真正跑命令的是**常驻 daemon**——它早已启动、值已定死，所以在 client 前临时加 `RCMD_TIMEOUT=120` 对**已在跑的 daemon 无效**。必须先 `rcmd stop` 杀掉 daemon，下次带新值启动的 daemon 才生效。因此想全局调大，用 `rcmd stop && RCMD_TIMEOUT=120 rcmd exec ...`；只想放宽某条命令，直接 `-t`。

**注意**：若 `rcmd ls` 报「配置目录 not a directory」，每次调用都得带 `RCMD_CONFIG` 前缀，见「上手流程」。

## 必须记住的规则（否则会卡住）

1. **`exec` 只用于会返回的命令**。交互式全屏程序（`top`、`vi`、`tail -f`、等待输入的 `sudo`）不会返回，`exec` 会**超时**（默认 30s）。
   - 要 `top` 数据 → 用 **batch 模式**：procps 用 `top -b -n1`，busybox（多数嵌入式板）用 `top -b -n1` 或带线程 `top -bH -n1`。
   - 要 `tail -f` → 改成 `tail -n 100`。
   - 真需要实时交互操控才用 `rcmd raw`（发原始字节，自己带 `\n`，读取窗口约 1s）。

2. **会话有状态**：一次 `cd`/`export` 影响后续调用。需要干净环境时先 `rcmd reset <device>`。

3. **超时/断连会自愈**：命令超时后 rcmd 自动发 Ctrl-C 并重新同步；`exec` 遇到连接被断（闲置断开、隧道抖动、设备重启）会**自动重连并重试当前命令**，一般不必手动 `reset`。命令里可安全包含 `#` 注释、管道、引号。

## 上手流程

**首次使用先确认 `rcmd` 在 `PATH` 中**（`which rcmd`）。若 `command not found`，用软链装到 `~/.local/bin/`（该目录通常已在 `PATH`；不在则往 `~/.bashrc` 加 `export PATH=$HOME/.local/bin:$PATH`）：

```bash
ln -sf /data/song.yu/cvitek_agent/tools/rcmd/rcmd.py ~/.local/bin/rcmd
grep -q '.local/bin' ~/.bashrc || echo 'export PATH=$HOME/.local/bin:$PATH' >> ~/.bashrc
```

软链指向 `rcmd.py` 本体时，`rcmd` 按脚本 realpath 解析回 `tools/rcmd/`，能自动找到同目录的 `devices.yaml`，**无需带 `RCMD_CONFIG` 前缀**。

`rcmd` 默认在「`rcmd` 可执行所在目录 / 其链接目标的同目录」找 `devices.yaml`。**再 `rcmd ls` 试一次**：

- **正常出设备清单** → 直接用。
- **报配置目录错误**（如 `无法查找 rcmd 配置文件夹：... not a directory`）→ `rcmd` 解析到一个不在配置目录的链接（典型情况：经 `PATH` 链到 `/usr/bin/rcmd`）。这时**每次调用前都显式带 `RCMD_CONFIG=<devices.yaml 的路径>`**（如 cvitek_agent 仓库里的 `tools/rcmd/devices.yaml`）；别指望某次 `export` 能被后续 Bash 调用记住——shell 环境不持久，把前缀绑在每条命令上。

```bash
RCMD_CONFIG=<devices.yaml 的路径> rcmd ls                    # 确认设备名和连通性
RCMD_CONFIG=<devices.yaml 的路径> rcmd exec <device> "命令"
```

不确定设备上是 busybox 还是 procps 工具时，先 `rcmd exec <device> "<tool> --help 2>&1 | head"` 探一下参数。

## 特殊场景：网络中转（设备够不到时）

`rcmd` 只是个客户端——它连的是 `devices.yaml` 里写的 `host:port`。当 **Server（Agent 所在机）够不到目标设备**（设备在客户/办公局域网、NAT 后，Server 只在机房），需要先用 SSH 隧道把「设备的 telnet/ssh 端口」搬到 **Server 的 `127.0.0.1:<某端口>`**，再让 rcmd 连这个本地端口即可，其余用法完全不变。

### 场景 1：设备与「用户 PC」在同一局域网，用户 PC 能 SSH 到 Server（反向隧道，最常见）

拓扑：`设备(telnet 23) ── 局域网 ── 用户 PC ──能 ssh──▶ Server(Agent/rcmd)`。Server 反过来够不到设备。

思路：既然只有「PC→Server」这一条 SSH 通道，就在 **PC 上**发起 **反向隧道 `ssh -R`**，把设备端口反向映射进 Server 的 loopback。**这条命令由用户在自己的 PC 上执行**（Agent 在 Server 上帮不了这一步，需明确告诉用户去 PC 敲）：

```bash
# 在【用户 PC】上执行（PC 与设备同网、且能 ssh 到 Server）
# 语义：Server 的 127.0.0.1:12300  ──经本隧道──▶  设备IP:23（telnet）
ssh -N -R 12300:<设备局域网IP>:23 \
    -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    <server用户>@<server地址>
```

- `-R 12300:<设备IP>:23`：在 **Server** 侧监听 `127.0.0.1:12300`，流量经隧道回到 PC，再由 PC 转给同网段的设备 23 口。映射到 loopback，**无需** Server sshd 开 `GatewayPorts`。
- `-N` 只建隧道不开 shell；`ServerAlive*` 让隧道抖动时能撑住/快速失败。要长期自愈可让用户改用 `autossh -M 0 -N -R ...`。
- 设备是 SSH 而非 telnet：把 `:23` 换成 `:22`，映射到另一个端口（如 `12200`），下面设备块 `transport` 写 `ssh`。

隧道起来后，在 **Server 的 `devices.yaml`** 里把该设备指向本地端口：

```yaml
board_via_pc:            # telnet 设备经反向隧道
  transport: telnet
  host: 127.0.0.1
  port: 12300            # 与 ssh -R 左边端口一致
  username: root
  login_prompt: "login:"
  password_prompt: "Password:"
  password: <设备密码>
```

之后照常 `rcmd exec board_via_pc "..."`。**排障口诀**：`rcmd` 报连不上，先在 Server 上 `ss -ltnp | grep 12300` 确认隧道端口在监听——不在 = 用户 PC 那条 `ssh -R` 断了或没起，让用户重连；在监听但 telnet 握手失败 = PC 到设备那一跳不通（设备 IP/telnetd）。

### 场景 2：反过来，Server 能 SSH 到 PC / 跳板（正向隧道 `ssh -L`）

若可达方向相反（Server 能 ssh 到那台与设备同网的机器 `JUMP`），在 **Server 上**发起正向隧道即可，无需动 PC：

```bash
# 在【Server】上执行；Server 的 127.0.0.1:12300 ──▶ JUMP ──▶ 设备IP:23
ssh -f -N -L 12300:<设备局域网IP>:23 <jump用户>@<jump地址>
```

`devices.yaml` 同样填 `host: 127.0.0.1` / `port: 12300`。

## 踩坑速记（来自本项目 memory）

- **部署/替换运行中二进制**：不要 `rcmd push` 直接覆盖运行中的可执行文件，会 `Text file busy`（ETXTBSY）。正确流程：推到临时名（`rcmd push dev ./app /tmp/app.new`）→ `rcmd exec dev "md5sum /tmp/app.new"` 校验 → `rcmd exec dev "mv -f /tmp/app.new /app/bin/app"` 原子替换（rename 不碰运行中 inode）→ 按需 reboot。小容量 ROOTFS 还要先 `df -h` 确认剩余空间。
- **设备无 `timeout` 命令**：嵌入式板 busybox 常没有 `timeout`，写 `timeout N <cmd>` 会 127 静默失败、命令根本没发出。限时改用 `rcmd exec -t N`（外层超时）或命令自身的限时参数。
- **别信一次性回显判断命令是否生效**：某些设备 CLI（如大核 `alios_cli` 转发小核命令）显示的"回显"是滞后的日志环形缓冲，会读到陈旧的 `cmd not found`/help。判断生效看**客观副作用**（如 `cpuusage` 看 idle%），别只看一次回显。
- **telnet 设备也能 `push`/`pull`**：telnet 没有 scp/sftp，rcmd 经 exec 通道走 **base64**（设备侧需 `base64`+`md5sum`，busybox 自带），两端 md5 自动校验。通路饱和约 57 KB/s（pty/telnet 固有，非板端瓶颈），push 默认 gzip 后再传（自动探测 `gunzip`、压缩收益 <5% 回退纯 base64），2.5MB 二进制约 33s。大文件仍优先 ssh/adb 设备。部署替换运行中二进制的临时名+`mv` 流程同样适用。
- **挂测/巡检慎用会建常驻任务的命令**：如 `alios_cli` 的 `cpuusage` 无参数会永久运行；采样要带界（`cpuusage -d 500 -t 1500`）。本仓库 memory 里有更详细的 [[alios-cli-log-mmap-is-stale-ring]]、[[device-ops-must-use-rcmd]] 可查。

## 配置

设备定义在 `devices.yaml`（含密码，已 gitignore；模板见 `devices.yaml.example`）。**`rcmd` 默认在「其链接目标的同目录」找 `devices.yaml`**——也就是 `rcmd -> /some/dir/rcmd.py` 时，找的是 `/some/dir/devices.yaml`。若 `rcmd` 经 `PATH` 链接到 `/usr/bin/rcmd` 而那里没有配置，会报 `无法查找 rcmd 配置文件夹`；此时用环境变量 **`RCMD_CONFIG=<devices.yaml 的绝对路径>`** 显式指定，或 `RCMD_TIMEOUT` 调单命令超时（默认 30s）。

加新设备就在 `devices.yaml` 加一个命名块（transport/host/port/username/password，telnet 另需 login_prompt/password_prompt；serial 需 port/baud；adb 需 serial）。环境变量：`RCMD_CONFIG`（配置路径）、`RCMD_TIMEOUT`（每条命令超时秒数）。

权威文档见 rcmd 仓库根目录的 `README.md`（含架构、配置参考表）。仓库：`git@github.com:Yo-gurts/rcmd.git`。
