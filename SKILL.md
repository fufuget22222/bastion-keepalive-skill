---
name: bastion-ssh-keepalive
description: Use when 用户要在 Windows 或 macOS 上部署、换环境适配或排查经授权的 SSH 堡垒机会话保活，且堡垒机采用密码和六位短信验证码。也适用于查看、启动或暂停已配置的保活任务。
---

# 堡垒机 SSH 双因素保活

## 适用范围

部署端需要 Python 3.9 或更新版本，以及同一 Python 环境里的 Paramiko。Windows 使用 PowerShell 和任务计划程序，macOS 使用普通用户会话内的 LaunchAgent。随仓库提供的脚本面向 SSH 键盘交互认证，支持密码、操作者本人提交的六位短信验证码，以及登录后进入一个授权资产的 shell。先确认所在组织允许保持此会话及按策略重连。

遇到 Linux 部署端、仅浏览器 SSO、不同认证方式，或脚本无法识别的认证提示，先说明当前实现的兼容边界。菜单按键、资产标识和 shell 提示符的差异可以通过本地配置适配。认证方式或部署平台的差异需要单独适配运行脚本。

四个关键设计决定（换堡垒机/换机器都要保留）：

1. **用心跳回显确认连接可用。** 锁文件的修改时间供守护进程判断会话进程是否还在工作。等码或处理命令期间也可能更新锁。
2. **确认掉线后退出会话进程。** 守护进程按检查周期和配置的退避时间尝试重连。需要再次认证时，由操作者提供当次验证码。
3. **等验证码期间持续刷新锁**。否则守护会把"正在等码"误判成"掉线"，反复 kill 重登，永远等不到码。
4. **短信码文件是单向通道**：`sms-code.txt` 一旦写入就会被 2 秒一次的轮询读走并提交，**写入即不可撤回**。

> 确认当前会话正在等待验证码后，由操作者在本机提交当次验证码。助手只提示操作方式。密码和验证码留在本机，验证码只用于对应的登录尝试。

## 架构

下图展示示例配置中的默认时间。换环境时按本地配置和服务器策略判断。

```
Windows 计划任务（pythonw.exe）或 macOS 用户 LaunchAgent（Python）
   └─ bh-supervisor.py
         ├─ 每 60s 看 bh-pause.flag  → 存在则静默待机
         ├─ 每 60s 看 bh-session.lock mtime → <120s 视为存活
         └─ 失活且距上次拉起 ≥300s → 用 bh-pass.txt 拉起会话
               └─ bh-session.py
                     ├─ 检查 SSH 主机密钥指纹后再认证
                     ├─ paramiko 键盘交互认证：密码自动 + sms-code.txt 取码（等 1700s）
                     ├─ 按 login_steps 选资产进入 shell
                     ├─ 每 60s echo '__KA_n__' 校验回显 → 收到才 utime 锁
                     ├─ 连续 3 次无回显 → 置 dead 退出进程
                     └─ 轮询 bh-cmd.txt → 执行 → 输出写 bh-out.txt（以 __EOC__ 结尾）
```

## 首次配置或更换环境

把仓库作为 Agent Skill 安装时，使用目录名 `bastion-ssh-keepalive`，在该目录内保留 `SKILL.md` 和 `scripts/` 的相对位置。

确认本机工作目录及已有配置。缺少连接信息时，只请操作者补齐缺项。把 `scripts/` 中的脚本和 `bh-config.example.json` 保存在同一个固定目录。在该目录中把模板复制为 `bh-config.json`，按下表填写。已有 `bh-config.json` 时，保留仍适用的现有值，只改此次部署涉及的字段。

| 本地字段 | 如何确定 |
|---|---|
| `host` | 堡垒机的实际 SSH 主机名或 IP。 |
| `port` | 堡垒机的实际 SSH 端口，用整数填写。省略时为 `22`。 |
| `user` | 自己获得授权的堡垒机账号。若本机设置了 `BH_USER`，以该值为准。 |
| `asset` | 堡垒机菜单中用于选择目标资产的标识，可为名称、别名或地址。选取哪个值由实际菜单决定。 |
| `host_key_sha256` | 由堡垒机管理员通过可信渠道提供的 SSH 主机密钥指纹，采用 OpenSSH 的 `SHA256:` 格式。已有配置在升级时也需补充此字段。 |
| `login_steps` | 按一次经授权的手动登录记录资产菜单顺序，逐步填入要发送的 `send`、要等待的提示文本 `wait_for` 和超时秒数 `timeout`。 |
| `expected_prompt` | 进入正确资产后能稳定识别 shell 的一段实际提示文本。使用普通账号时填普通账号对应的值，例如 `ops@target`。 |
| `task_name` | Windows 计划任务名称。已有同名任务时，为此部署选一个不冲突的名称。macOS 按工作目录识别 LaunchAgent。 |

`login_steps` 中，`send` 支持 `${asset}` 和 `${expected_prompt}`，JSON 字符串中的 `\\r` 会作为回车发送。`wait_for` 支持 `${expected_prompt}`，按文本匹配。现有脚本等待超时后仍会继续后续步骤，所以先核对手工菜单顺序，避免把示例按键发到不同界面。用 `expected_prompt` 检查最终进入的 shell，并核对实际资产与账号。菜单或提示文本不同，优先修改 `bh-config.json`。

示例值供参考。把真实配置、密码、短信验证码、命令输入输出和日志都留在本地工作目录。适配时可以提供已脱敏的菜单文字或提示符片段。

## 安装与检查

1. 检查本地 JSON，核对连接字段、目标资产及来自可信渠道的 `host_key_sha256`。会话脚本在发送密码和验证码前校验指纹。若指纹不匹配，停在认证前并向管理员核对。
2. 确认运行环境可以导入 `paramiko`。由操作者在工作目录创建仅本人可读的 `bh-pass.txt`，密码用单行、无 BOM 保存。
3. **Windows** 使用普通权限 PowerShell 运行 `.\install-autostart.ps1`。`python.exe` 和 `pythonw.exe` 应来自同一个环境。查找不到时用 `-PythonExe` 指定 `pythonw.exe` 的完整路径。Windows 安装和控制命令使用同一个 `task_name`。
4. **macOS** 在已登录的用户终端、工作目录内运行 `python3 bhctl.py install`。使用已安装 Paramiko 的解释器，虚拟环境的部署示例见 [README](README.md#macos)。安装会为当前用户加载 LaunchAgent，并使用安装时的 Python 路径。
5. 在对应平台执行 `bhctl.py status` 检查任务和会话。安装会启动后台任务。任务启用或 `LOADED` 表示任务已注册，连接结果以登录日志和心跳为准。

## 日常操作（口令 → 动作）

以下命令在工作目录运行。Windows 使用 `python`，macOS 使用安装时的 `python3` 环境。

| 用户说 | 执行 | 成功判据 |
|---|---|---|
| 「登录」 | `python bhctl.py resume` | 日志出现「需要短信验证码」时，提示操作者本地提交 |
| 提交当次验证码 | 操作者在本机运行 `python bhctl.py code <验证码>`，把占位符换成当前六位数字 | 日志 `SESSION_READY` + `keepalive #1 ok` |
| 「取消保活」 | `python bhctl.py pause` | Windows 任务禁用，或 macOS 状态为 `PAUSED` |
| 「现在什么状态」 | `python bhctl.py status` | 锁新鲜度 / 最后心跳 / 任务状态 |

`bhctl.py code` 会强制校验"恰好 6 位数字"，不合规直接拒绝，避免把坏值写进单向通道。

## 在会话上执行命令

仅在操作者明确指定命令和已授权的目标资产后，使用当前会话。下面以查看当前登录用户名为例。

```powershell
python bh-run.py "id -un"                      # 单行、短命令
python bh-run.py -f ./cmd.txt                   # 含多层引号 / % 时用文件模式
```

约束（违反会占死 pty，只能重登）：
- 必须**单行**且尽量短，多行会卡在 PS2 提示符；
- 禁用交互式程序：`sqlite3` 必须「库路径 + SQL」一体；`python/node` 不带 `-c/-m/脚本`；禁 `less/top/vi/mysql` 裸跑；
- 命令行模式禁 `%`（改用 `-f`）；
- **上传/长命令脚本运行期间，严禁并发发任何 `bh-run.py` 命令**——两边抢同一个 `bh-cmd.txt`，会把命令块覆盖掉（实证：上传少一块、SHA 不符）。

## 首次验收与更换环境后的复查

| # | 动作 | 通过判据 |
|---|---|---|
| 1 | `python bhctl.py status` | Windows 任务已启用，或 macOS 状态为 `LOADED`。锁和暂停标记符合预期 |
| 2 | 操作者完成当次认证 | 日志出现 `SESSION_READY`，随后按 `keepalive_interval_seconds` 观察到成功心跳 |
| 3 | 在支持 `id` 的目标 shell 中执行 `python bh-run.py "id -un"` | 回显与该资产上获准使用的实际账号一致 |
| 4 | 在允许中断的测试会话中关闭会话并观察 | 守护进程按本地退避配置重新尝试。需要短信认证时，提示操作者处理当次验证码 |
| 5 | 暂停后再恢复任务 | 暂停停止当前运行，恢复后任务重新加载，连接按当次认证流程建立 |

## 已知坑

| 现象 | 根因 | 处置 |
|---|---|---|
| 每次轮询都弹 PowerShell 窗口，关不掉 | 默认终端是 Windows Terminal，`powershell.exe` 属控制台子系统被强制托管显示，`-WindowStyle Hidden` 无效 | 守护进程改用 **pythonw.exe**（GUI 子系统），计划任务 Action 直接 pythonw |
| 登录成功瞬间进程崩、日志截断 | Windows 重定向输出默认 GBK，资产列表含 `•` 等字符触发 `UnicodeEncodeError` | 脚本开头把 stdout/stderr `reconfigure(encoding='utf-8', errors='replace')` |
| 反复重登、永远等不到码 | 等码期间不刷锁 → 守护(120s) 判死 kill → 新进程又等码死循环 | 等码循环内每轮 `os.utime(LOCK_FILE)`；两处阈值要一致（守护 120s ≤ 会话 180s） |
| 上传/长命令中途被判死杀掉 | keepalive 在 `busy` 时直接 `continue`，不刷锁，超过 120s 即被误判 | 模板已在 busy 分支 `utime` 锁；旧脚本需调用方在等待循环里 touch |
| 断线后多次重连失败 | 堡垒机报 `OperationTooFrequent` 时，当前重连节奏可能触发了限流 | 暂停重试并核对管理员的限流策略。需要调整时，在 `bh-config.json` 中修改 `relaunch_backoff_seconds` |
| 命令莫名其妙没执行/输出错乱 | 两个进程同时操作 `bh-cmd.txt`，或并发的检查命令覆盖了 printf 分块 | 严格单实例锁 + 上传期间串行；不要用 Write 工具直接写 `bh-cmd.txt`（写入即提交） |
| 会话被 sqlite3 吞掉，后续命令全变 SQL | 只给库路径没给 SQL，进入交互模式接管 pty | 发送前用 `bh-run.py` 的交互式检查拦截；恢复：连发两次 `CTRL-C` 再 `.quit` |
| `.ps1` 报「意外的标记 / 字符串缺少终止符」 | Windows PowerShell 5.1 把无 BOM 的 UTF-8 当 ANSI 读，中文注释的字节把字符串切断 | 安装脚本保持**纯 ASCII**（本技能模板已如此）；非 ASCII 内容一律只写在 `SKILL.md` 里 |
