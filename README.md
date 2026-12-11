# bastion-ssh-keepalive

在 Windows 或 macOS 上保持经授权的堡垒机 SSH 会话。支持密码和六位短信验证码的交互式认证，以及在已登录会话上执行操作者指定的命令。

Keep an authorized SSH bastion session alive on Windows or macOS with password and SMS-based authentication.

---

## 它解决什么问题

堡垒机登录通常是 **密码 + 短信验证码**，验证码 1–3 分钟过期、无法自动化，且登录态会被对端静默断开。所以「一直在线」只能人机接力：

- **密码**：自动（存在本机文件里，脚本自己读）
- **验证码**：人来给一次，脚本每 2 秒轮询一个交接文件
- **撑住**：登录后每分钟发一次 `echo` 心跳，收到回显才认账

拿到 shell 之后，会话就变成一个可复用的命令通道，不用反复登录。

## 架构

```
Windows Scheduled Task or macOS per-user LaunchAgent
   └─ bh-supervisor.py via pythonw.exe (Windows) or Python (macOS)
         ├─ every 60s: bh-pause.flag exists? -> idle
         ├─ every 60s: bh-session.lock mtime < 120s -> alive
         └─ dead & >= 300s since last launch -> relaunch session
               └─ bh-session.py
                     ├─ verify the SSH host key before authenticating
                     ├─ keyboard-interactive auth: password + sms-code.txt (wait 1700s)
                     ├─ run login_steps to select asset -> shell
                     ├─ every 60s: echo '__KA_n__' -> utime lock only on echo
                     ├─ 3 consecutive misses -> mark dead, exit process
                     └─ poll bh-cmd.txt -> run -> write bh-out.txt (ends with __EOC__)
```

四个不能改的设计决定：

1. **用心跳回显确认会话可用。** 守护进程用锁文件判断工作进程是否仍在活动。等待验证码或处理命令时也会刷新锁。
2. **检测到断线后重新发起登录。** 重连按本地退避设置执行，操作者按要求提交新一轮验证码。
3. **等验证码期间持续刷锁。** 否则守护把「正在等码」误判为掉线，反复 kill 重登，永远等不到码。
4. **验证码文件是单向通道。** 写入后 2 秒内被读走并提交，**写入即不可撤回**。

## 快速开始

需要 Python 3.9 或更新版本，以及同一个 Python 环境中的 `paramiko`。以下步骤在本机配置，适用于两个平台。

1. 把 `scripts/` 内的文件复制到自己的固定工作目录。脚本在这个目录读写配置和运行状态。
2. 把 `bh-config.example.json` 复制为 `bh-config.json`。填入自己的 `host`、`port`、`user` 和 `asset`，再按实际菜单和目标 shell 填写 `login_steps` 与 `expected_prompt`。已有配置的用户也需要补充 `host_key_sha256`。
3. 向堡垒机管理员取得该 SSH 入口的可信主机密钥指纹，填入 `host_key_sha256`。使用 OpenSSH 显示的 `SHA256:` 指纹格式。指纹缺失或不匹配时，客户端会在发送密码和验证码前拒绝认证。
4. 在该工作目录创建仅本人可读的 `bh-pass.txt`，密码用单行、无 BOM 保存。真实配置、密码、短信验证码和运行数据保留在本机。

### Windows

用普通权限打开 PowerShell，进入工作目录。安装脚本从当前 Python 环境查找同目录下的 `pythonw.exe`。必要时用 `-PythonExe` 指定完整路径。

```powershell
python -m pip install paramiko
.\install-autostart.ps1
python bhctl.py status
```

### macOS

在已登录的 macOS 用户会话里打开终端，进入工作目录。使用普通用户权限运行。下面用工作目录内的虚拟环境安装依赖，LaunchAgent 会记录该环境的解释器路径。

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install paramiko
chmod 600 bh-pass.txt
python3 bhctl.py install
python3 bhctl.py status
```

`install` 为当前用户安装并加载 LaunchAgent。后续登录 macOS 时它会随用户会话启动。`pause` 会停止并禁用该任务，`resume` 会重新启用。工作目录及虚拟环境应保留在安装时的位置，`logs/` 保存后台任务日志。

### 查看、暂停和恢复

以下命令在工作目录运行。Windows 使用 `python`，macOS 使用安装时的 `python3` 环境。

| 操作 | 命令 | 成功判据 |
|---|---|---|
| 恢复保活 | `python bhctl.py resume` | 任务已启用。需要短信时，当前会话日志显示「需要短信验证码」 |
| 提交当次短信验证码 | 操作者在本机执行 `python bhctl.py code <验证码>`，把占位符替换成当次六位数字 | 查看日志 `SESSION_READY` 和首次成功心跳 |
| 暂停 | `python bhctl.py pause` | Windows 任务禁用，或 macOS 状态显示 `PAUSED` |
| 查看状态 | `python bhctl.py status` | 查看任务、会话锁和最后日志。macOS 的 `LOADED` 表示任务已加载，连接结果由会话日志确认 |

`bhctl.py code` 只接受恰好 6 位数字，写错格式直接拒绝。

## 在会话上执行命令

```bash
python bh-run.py "id -un"
python bh-run.py -f ./cmd.txt    # 含多层引号 / % 时用文件模式
```

约束（违反会占死 pty，只能重登）：

- 单行、尽量短；多行会卡在续行提示符。
- 禁交互式程序：`sqlite3` 必须「库路径 + SQL」一次给全；`python/node` 不能裸跑；`less/top/vi/mysql` 不能裸跑。
- 命令行模式不要出现 `%`（printf 格式符），改用 `-f` 文件模式。
- 上传或长命令运行期间，不要并发再发命令——两边抢同一个 `bh-cmd.txt` 会互相覆盖。

## 换环境要改的地方

| 位置 | 说明 |
|---|---|
| `bh-config.json` 的 `login_steps` | 按实际手动登录时的资产菜单顺序填写 `send`、`wait_for` 和 `timeout` |
| `bh-config.json` 的 `expected_prompt` | 填目标资产上实际 shell 提示符的稳定片段 |
| `bh-config.json` 的 `host_key_sha256` | SSH 主机或主机密钥更换时，向管理员核实新指纹后更新 |
| Windows 的 `task_name` | Windows 计划任务名在本地 JSON 中配置，以便安装器和控制台识别同一任务 |

## 已知坑（都是踩过的）

| 现象 | 根因 | 处置 |
|---|---|---|
| 每分钟弹控制台窗口、关不掉 | 默认终端是 Windows Terminal，`powershell.exe` 属控制台子系统被托管显示，`-WindowStyle Hidden` 无效 | 守护进程用 **`pythonw.exe`**（GUI 子系统），计划任务 Action 直接指向它 |
| 登录成功瞬间崩、日志截断 | 重定向输出默认 GBK，资产列表含 `•` 等字符触发 `UnicodeEncodeError` | 脚本开头把 stdout/stderr `reconfigure(encoding='utf-8', errors='replace')` |
| 反复重登、永远等不到码 | 等码期间不刷锁 → 守护判死 kill → 新进程又等码，死循环 | 等码循环内每轮 `os.utime(lock)`；守护阈值必须小于会话阈值 |
| 长命令中途被杀 | keepalive 在 busy 时 `continue` 不刷锁，超过阈值被误判 | 模板已在 busy 分支刷锁 |
| 断线后空窗几十分钟 | 重登触发限流（`OperationTooFrequent`），按退避反复重试且每轮空等验证码 | 连续限流就调大 `relaunch_backoff_seconds` |
| `.ps1` 报「意外的标记 / 缺少终止符」 | PowerShell 5.1 把无 BOM 的 UTF-8 当 ANSI 读，中文注释字节切断字符串 | **安装脚本保持纯 ASCII**，中文只写在 Markdown 里 |

## 使用边界

- **一个堡垒机账号只能有一个人保活。** 同账号第二次登录会踢掉前一个会话，短信码也只发到绑定的手机号，多人共用不成立。
- **验证码必须由账号本人在当次会话里给出。** 本项目不实现、也不建议实现任何形式的验证码代收。
- **状态文件里会有明文密码**（`bh-pass.txt`）。本仓库的 `.gitignore` 已排除它，请勿提交、勿外传、勿放共享盘。
- 本工具只改变「会话维持方式」，不改变堡垒机自身的认证、审计与授权策略。**在受管环境使用前，请确认符合你所在组织的安全规定**；是否允许长时间保持会话，由机器的所有者和你单位的制度决定。

## License

MIT，见 [LICENSE](LICENSE)。
