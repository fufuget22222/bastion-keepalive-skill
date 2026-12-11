"""堡垒机保活控制台：status / resume / pause / code。

    python3 bhctl.py install          # macOS：为当前用户安装并启动 LaunchAgent
    python bhctl.py status
    python bhctl.py resume            # 清暂停标记 + 启用任务 + 启动（随后等用户给验证码）
    python bhctl.py pause             # 禁用任务 + 杀守护与会话 + 写暂停标记
    python bhctl.py code 123456       # 提交用户给到的 6 位验证码（只接受 6 位数字）

安全约束：code 子命令强制校验「恰好 6 位数字」。sms-code.txt 写入即被会话消费、不可撤回，
所以不允许猜码、复用旧码或用占位值。
"""
import os
import re
import sys
import json
import time
import subprocess
from datetime import datetime

DIR = os.path.dirname(os.path.abspath(__file__))
CREATE_NO_WINDOW = 0x08000000

LOCK_FILE = os.path.join(DIR, 'bh-session.lock')
OUT_FILE = os.path.join(DIR, 'bh-out.txt')
LOG_FILE = os.path.join(DIR, 'bh-session.log')
CODE_FILE = os.path.join(DIR, 'sms-code.txt')
PAUSE_FLAG = os.path.join(DIR, 'bh-pause.flag')
SUPERVISOR_PID = os.path.join(DIR, 'bh-supervisor.pid')


def cfg():
    path = os.path.join(DIR, 'bh-config.json')
    if not os.path.exists(path):
        sys.exit('缺少 bh-config.json')
    with open(path, encoding='utf-8') as f:
        return json.load(f)


CONFIG = cfg()
TASK = CONFIG.get('task_name', 'Bastion-Keepalive')
AGENT = None
if sys.platform == 'darwin':
    from bh_macos import LaunchAgent

    AGENT = LaunchAgent(DIR)


def run(args):
    try:
        p = subprocess.run(args, capture_output=True, creationflags=CREATE_NO_WINDOW)
        return p.returncode, (p.stdout + p.stderr).decode('gbk', errors='replace')
    except FileNotFoundError:
        return 127, 'command not found: %s' % args[0]
    except OSError as exc:
        return 126, 'cannot run %s: %s' % (args[0], exc)


def task_state():
    if AGENT is not None:
        return AGENT.state()
    code, out = run(['schtasks', '/query', '/tn', TASK, '/fo', 'LIST'])
    if code != 0:
        return 'NOT_INSTALLED' if code == 1 else 'UNAVAILABLE'
    for line in out.splitlines():
        line = line.strip()
        if line.startswith('Status') or line.startswith('状态'):
            return line.split(':', 1)[-1].strip()
    return 'UNKNOWN'


def pid_alive(pid):
    if AGENT is not None:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    code, out = run(['tasklist', '/FI', 'PID eq %d' % pid])
    return code == 0 and str(pid) in out


def lock_pid():
    try:
        text = open(LOCK_FILE, encoding='utf-8').read().strip()
        return int(text) if text.isdigit() else None
    except (OSError, ValueError):
        return None


def log_tail(n=5):
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE, encoding='utf-8', errors='replace') as f:
        return f.read().splitlines()[-n:]


def cmd_status():
    print('任务名        : %s' % (AGENT.label if AGENT is not None else TASK))
    state = task_state()
    print('任务状态      : %s' % state)
    if state == 'UNAVAILABLE':
        if AGENT is not None:
            print('                （请在已登录的 macOS 用户终端中查看此 LaunchAgent）')
        else:
            print('                （无法调用 schtasks；请在 PowerShell 用 Get-ScheduledTask -TaskName %s 查看）' % TASK)
    print('暂停标记      : %s' % ('存在（已暂停）' if os.path.exists(PAUSE_FLAG) else '无'))
    if os.path.exists(LOCK_FILE):
        age = int(time.time() - os.path.getmtime(LOCK_FILE))
        pid = lock_pid()
        print('会话锁        : %d 秒前刷新，PID=%s（%s）' % (age, pid, '存活' if pid and pid_alive(pid) else '进程不在'))
    else:
        print('会话锁        : 不存在（会话未运行）')
    print('验证码文件    : %s' % ('存在（等待被消费）' if os.path.exists(CODE_FILE) else '无'))
    print('最后日志      :')
    for line in log_tail():
        print('  ' + line)


def cmd_resume():
    if os.path.exists(PAUSE_FLAG):
        os.remove(PAUSE_FLAG)
        print('- 已清除暂停标记')
    code_enable, _ = run(['schtasks', '/change', '/tn', TASK, '/enable'])
    code_run, _ = run(['schtasks', '/run', '/tn', TASK])
    if code_enable != 0 or code_run != 0:
        print('- 警告：schtasks 返回异常（enable=%d, run=%d）。请用 PowerShell 确认任务已启用。' % (code_enable, code_run))
    print('- 任务已启用并启动，等待会话停在验证码提示…')
    for _ in range(30):
        time.sleep(2)
        if any('需要短信验证码' in l for l in log_tail(20)):
            print('- 会话已在等待验证码。请向用户索取 6 位短信验证码，再用 `bhctl.py code <码>` 提交。')
            return 0
    print('- 30 秒内未看到要码提示，执行 status 查看详情。')
    return 1


def cmd_pause():
    code_disable, _ = run(['schtasks', '/change', '/tn', TASK, '/disable'])
    killed = []
    for label, pidfile in (('supervisor', SUPERVISOR_PID), ('session', LOCK_FILE)):
        try:
            text = open(pidfile, encoding='utf-8').read().strip()
            pid = int(text)
        except (OSError, ValueError):
            continue
        if pid_alive(pid):
            run(['taskkill', '/PID', str(pid), '/F'])
            killed.append('%s(PID=%d)' % (label, pid))
    with open(PAUSE_FLAG, 'w', encoding='utf-8') as f:
        f.write('paused %s\n' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    print('- 任务已禁用' if code_disable == 0 else '- 警告：schtasks 禁用返回 %d，请用 PowerShell 确认。' % code_disable)
    print('- 已终止: %s' % ('、'.join(killed) if killed else '无运行中进程'))
    print('- 暂停标记已写入')
    return 0


def cmd_code(code):
    code = (code or '').strip()
    if not re.fullmatch(r'\d{6}', code):
        print('拒绝：验证码必须是 6 位数字（收到 %r）。不要猜码或复用旧码。' % code)
        return 2
    if not any('需要短信验证码' in l for l in log_tail(30)):
        print('警告：最近日志里没有「需要短信验证码」，仍然提交？先确认会话状态（bhctl.py status）。')
    with open(CODE_FILE, 'w', encoding='utf-8', newline='') as f:
        f.write(code)
    print('- 已提交，等待登录结果…')
    for _ in range(25):
        time.sleep(2)
        lines = log_tail(10)
        if any('SESSION_READY' in l for l in lines):
            print('- 登录成功（SESSION_READY）')
            return 0
        if any('AUTH_FAILED' in l or '等验证码超时' in l for l in lines):
            print('- 登录失败，见日志尾部。')
            return 1
    print('- 50 秒内未见 SESSION_READY，执行 status 查看详情。')
    return 1


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    action = sys.argv[1].lower()
    if AGENT is not None:
        try:
            if action == 'install':
                AGENT.install(CONFIG)
                print('- 已安装并加载 LaunchAgent。用 status 查看登录进度。')
                return 0
            if action == 'resume':
                AGENT.resume()
                print('- LaunchAgent 已加载。用 status 查看登录进度。')
                return 0
            if action == 'pause':
                AGENT.pause()
                print('- LaunchAgent 已暂停。')
                return 0
            if action == 'status':
                cmd_status()
                return 0
        except (OSError, RuntimeError, ValueError) as exc:
            print(f'- {exc}', file=sys.stderr)
            return 1
    if action == 'status':
        cmd_status()
        return 0
    if action == 'resume':
        return cmd_resume()
    if action == 'pause':
        return cmd_pause()
    if action == 'code':
        return cmd_code(sys.argv[2] if len(sys.argv) > 2 else '')
    print('未知动作: %s' % action)
    return 2


if __name__ == '__main__':
    sys.exit(main())
