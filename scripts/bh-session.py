"""堡垒机 SSH 双因素保活 —— 会话脚本（单实例）。

职责：
  1) 键盘交互式认证：密码自动、短信码从 sms-code.txt 读取（等待最长 code_timeout_seconds）
  2) 按 config.login_steps 选择目标资产、进入 shell
  3) 每 keepalive_interval_seconds 秒 echo 校验回显，收到回显才刷新 bh-session.lock
  4) 连续 3 次无回显判定会话死亡，置 dead 并退出进程（交由 supervisor 重登）
  5) 轮询 bh-cmd.txt：写入即执行，输出写 bh-out.txt，以 __EOC__ 结尾

用法：由 supervisor 以子进程方式拉起（BH_PASS 走环境变量或 bh-pass.txt），不建议手动起。
"""
import os
import sys
import time
import socket
import threading
import atexit
import json
import base64
import hashlib
import hmac
import re

import paramiko

DIR = os.path.dirname(os.path.abspath(__file__))

# 输出被重定向到文件时 Windows 默认用 GBK，遇 • 等字符会 UnicodeEncodeError 直接崩进程
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass


def load_config():
    path = os.path.join(DIR, 'bh-config.json')
    if not os.path.exists(path):
        sys.stderr.write('缺少 %s（可从 bh-config.example.json 复制）\n' % path)
        sys.exit(1)
    with open(path, encoding='utf-8') as f:
        config = json.load(f)
    fingerprint = config.get('host_key_sha256') if isinstance(config, dict) else None
    # SHA-256 的 32 字节编码后去掉 '='，末字符的低两位必须为零。
    if not isinstance(fingerprint, str) or not re.fullmatch(
        r'SHA256:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]', fingerprint
    ):
        sys.stderr.write('请在 bh-config.json 填写从可信渠道核对的 host_key_sha256（OpenSSH SHA256 指纹）\n')
        sys.exit(1)
    return config


CFG = load_config()
HOST = CFG['host']
PORT = int(CFG.get('port', 22))
USER = os.environ.get('BH_USER') or CFG['user']
ASSET = CFG.get('asset', '')
EXPECTED = CFG.get('expected_prompt', '[root@')
KA_INTERVAL = int(CFG.get('keepalive_interval_seconds', 60))
CODE_TIMEOUT = int(CFG.get('code_timeout_seconds', 1700))
LOCK_STALE = int(CFG.get('lock_stale_seconds', 180))

PASS_FILE = os.path.join(DIR, 'bh-pass.txt')
CODE_FILE = os.path.join(DIR, 'sms-code.txt')
CMD_FILE = os.path.join(DIR, 'bh-cmd.txt')
OUT_FILE = os.path.join(DIR, 'bh-out.txt')
LOG_FILE = os.path.join(DIR, 'bh-session.log')
LOCK_FILE = os.path.join(DIR, 'bh-session.lock')

PWD = os.environ.get('BH_PASS', '').strip()
if not PWD and os.path.exists(PASS_FILE):
    PWD = open(PASS_FILE, encoding='utf-8').read().strip()

state = {'busy': False, 'dead': False}


def log(msg):
    line = time.strftime('%H:%M:%S ') + str(msg)
    print(line, flush=True)
    with open(LOG_FILE, 'a', encoding='utf-8') as f:
        f.write(line + '\n')


def _cleanup_lock():
    """只在锁仍属于本进程时删除，避免旧进程误删新进程的锁。"""
    try:
        if os.path.exists(LOCK_FILE):
            if open(LOCK_FILE, encoding='utf-8').read().strip() == str(os.getpid()):
                os.remove(LOCK_FILE)
    except OSError:
        pass


def acquire_single_instance():
    """单实例：命令通道只能有一个消费者，否则一条命令会被执行两次。"""
    if os.path.exists(LOCK_FILE):
        age = time.time() - os.path.getmtime(LOCK_FILE)
        if age < LOCK_STALE:
            log('ALREADY_RUNNING: 锁文件 %d 秒前刷新过，已有会话在运行，本进程退出' % int(age))
            sys.exit(3)
        log('STALE_LOCK: 旧锁已 %d 秒未刷新，判定旧进程已死，接管' % int(age))
    with open(LOCK_FILE, 'w', encoding='utf-8') as f:
        f.write(str(os.getpid()))
    atexit.register(_cleanup_lock)


def read_code(timeout=None):
    timeout = CODE_TIMEOUT if timeout is None else timeout
    log('>> 需要短信验证码：创建 sms-code.txt 写入验证码（%d 秒内）' % timeout)
    start = time.time()
    while time.time() - start < timeout:
        # 等码期间必须刷锁，否则 supervisor 会把"正在等码"当成"已断线"反复 kill
        try:
            os.utime(LOCK_FILE)
        except OSError:
            pass
        if os.path.exists(CODE_FILE):
            code = open(CODE_FILE, encoding='utf-8').read().strip()
            if code:
                try:
                    os.remove(CODE_FILE)
                except OSError:
                    pass
                log('>> 已读取验证码')
                return code
        time.sleep(2)
    log('>> 等验证码超时')
    return ''


def auth_handler(title, instructions, prompts):
    answers = []
    for p in prompts:
        text = p[0]
        log('PROMPT >> ' + repr(text))
        low = text.lower()
        if 'password' in low or '口令' in text:
            answers.append(PWD)
        elif 'code' in low or '验证' in text or 'otp' in low or '短信' in text:
            answers.append(read_code())
        else:
            answers.append('')
    return answers


def dump_until(chan, marker, timeout=40):
    end = time.time() + timeout
    buf = b''
    while time.time() < end:
        if chan.recv_ready():
            buf += chan.recv(65535)
            if marker and marker.encode() in buf:
                break
        else:
            time.sleep(0.1)
    return buf.decode('utf-8', errors='replace')


def drain(chan):
    while chan.recv_ready():
        chan.recv(65535)


def keepalive_loop(chan):
    n = 0
    fails = 0
    while True:
        time.sleep(KA_INTERVAL)
        if state['busy']:
            # 长命令执行中不 echo（会打断输出），但必须刷锁，否则 >120s 的命令会被判死
            try:
                os.utime(LOCK_FILE)
            except OSError:
                pass
            continue
        n += 1
        marker = '__KA__%d__' % n
        ok = False
        try:
            drain(chan)
            chan.send('echo %s\n' % marker)
            buf = b''
            end = time.time() + 8
            while time.time() < end:
                if chan.recv_ready():
                    buf += chan.recv(65535)
                    if marker.encode() in buf:
                        ok = True
                        break
                else:
                    time.sleep(0.2)
        except Exception as e:
            log('keepalive #%d EXC: %r' % (n, e))
        if ok:
            try:
                os.utime(LOCK_FILE)
            except OSError:
                pass
            if fails:
                log('keepalive #%d ok (恢复，此前连续失败 %d 次)' % (n, fails))
            else:
                log('keepalive #%d ok' % n)
            fails = 0
        else:
            fails += 1
            log('keepalive #%d MISS (%d/3)' % (n, fails))
            if fails >= 3:
                log('KEEPALIVE_DEAD: 连续 3 次无回显，判定会话已断')
                try:
                    open(OUT_FILE, 'w', encoding='utf-8').write('SESSION_CLOSED_DEAD')
                except OSError:
                    pass
                state['dead'] = True  # 主循环立即退出进程，让 supervisor 下一轮重登
                return


def run_login_steps(chan):
    """按配置下发选资产/进 shell 的按键。send 支持 \\r 表示回车。"""
    out = ''
    steps = CFG.get('login_steps') or []
    for step in steps:
        send = str(step.get('send', '')).replace('\\r', '\r')
        send = send.replace('${asset}', ASSET).replace('${expected_prompt}', EXPECTED)
        if not send:
            continue
        chan.send(send)
        wait_for = str(step.get('wait_for', '')).replace('${expected_prompt}', EXPECTED)
        out = dump_until(chan, wait_for, int(step.get('timeout', 15)))
    return out


def main():
    acquire_single_instance()
    if not PWD:
        log('缺少密码：设置环境变量 BH_PASS 或写入 bh-pass.txt')
        sys.exit(1)

    sock = socket.create_connection((HOST, PORT), timeout=20)
    t = paramiko.Transport(sock)
    t.auth_timeout = 1800
    t.start_client(timeout=20)
    server_key = t.get_remote_server_key().asbytes()
    digest = hashlib.sha256(server_key).digest()
    fingerprint = 'SHA256:' + base64.b64encode(digest).decode('ascii').rstrip('=')
    if not hmac.compare_digest(CFG['host_key_sha256'], fingerprint):
        t.close()
        log('HOST_KEY_MISMATCH: 堡垒机主机密钥指纹与配置不符，请通过可信渠道核对')
        sys.exit(1)
    t.set_keepalive(15)  # SSH 协议层保活，兜住长时间无数据
    log('banner: ' + str(t.remote_version))

    t.auth_interactive(USER, auth_handler)
    if not t.is_authenticated():
        log('AUTH_FAILED')
        sys.exit(2)
    log('AUTH_OK')

    chan = t.open_session()
    chan.get_pty()
    chan.invoke_shell()
    time.sleep(4)
    log('--- 登录界面 ---')
    log(dump_until(chan, '', 8))

    out = run_login_steps(chan)
    if EXPECTED not in out:
        extra = dump_until(chan, EXPECTED, 15)
        out += extra
        log('--- 补充输出 ---')
        log(extra)

    if EXPECTED not in out:
        log('LOGIN_TARGET_FAILED: 未看到期望提示符 %r，请检查 login_steps / expected_prompt' % EXPECTED)
        try:
            chan.close()
        except Exception:
            pass
        sys.exit(4)

    open(OUT_FILE, 'w', encoding='utf-8').write('SESSION_READY\n' + out)
    log('>> SESSION_READY')

    threading.Thread(target=keepalive_loop, args=(chan,), daemon=True).start()

    while True:
        if state.get('dead'):
            log('>> 心跳判定会话已断，进程退出交由守护重登')
            break
        try:
            if os.path.exists(CMD_FILE):
                try:
                    cmd = open(CMD_FILE, encoding='utf-8').read().strip()
                    os.remove(CMD_FILE)
                except OSError:
                    cmd = ''
                if cmd == 'EXIT':
                    open(OUT_FILE, 'w', encoding='utf-8').write('SESSION_CLOSED')
                    log('>> EXIT，会话关闭')
                    try:
                        chan.close()
                    except Exception:
                        pass
                    break
                elif cmd == 'CTRL-C':
                    chan.send('\x03')
                    time.sleep(0.5)
                    drain(chan)
                    open(OUT_FILE, 'w', encoding='utf-8').write('CTRL-C_SENT')
                    log('>> CTRL-C 已发送')
                elif cmd:
                    state['busy'] = True
                    try:
                        log('>>> 执行: ' + cmd)
                        # 先 Ctrl+C 清理可能的 PS2 残留（未闭合引号等）
                        chan.send('\x03')
                        time.sleep(0.4)
                        drain(chan)
                        # __EOC"__" 在回显里是 __EOC"__"，只有真实输出才是 __EOC__，避免回显竞态截断
                        chan.send(cmd + ' ; echo __EOC"__"\n')
                        out = dump_until(chan, '__EOC__', 90)
                        open(OUT_FILE, 'w', encoding='utf-8').write(out)
                        log('<<< 完成，输出 %d 字节' % len(out))
                    finally:
                        state['busy'] = False
            time.sleep(1)
        except (EOFError, OSError) as e:
            log('SESSION_DEAD: ' + repr(e))
            open(OUT_FILE, 'w', encoding='utf-8').write('SESSION_CLOSED')
            break


if __name__ == '__main__':
    main()
