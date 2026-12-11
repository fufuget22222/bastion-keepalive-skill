"""堡垒机 SSH 双因素保活 —— Windows 由 pythonw.exe 启动，macOS 由 launchd 前台托管。

逻辑：
  - 单实例（文件锁）
  - 每 check 秒：
      * bh-pause.flag 存在 → 静默待机
      * bh-session.lock mtime < stale_seconds → 会话存活，待机
      * 距上次拉起不足 relaunch_backoff_seconds → 待机（避免撞限流）
      * 否则停止旧会话，用密码重新拉起会话脚本（验证码仍需人给）
"""
import os
import signal
import sys
import time
import json
import subprocess
from datetime import datetime

IS_WINDOWS = sys.platform == 'win32'
if IS_WINDOWS:
    import msvcrt
else:
    import fcntl

DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(DIR, 'bh-config.json')
LOG_DIR = os.path.join(DIR, 'logs')


def load_config():
    if not os.path.exists(CFG_PATH):
        sys.exit(1)
    with open(CFG_PATH, encoding='utf-8') as f:
        return json.load(f)


CFG = load_config()
SESSION_SCRIPT = os.path.join(DIR, 'bh-session.py')
PASS_FILE = os.path.join(DIR, 'bh-pass.txt')
PAUSE_FLAG = os.path.join(DIR, 'bh-pause.flag')
LOCK_FILE = os.path.join(DIR, 'bh-session.lock')
SUPERVISOR_PID = os.path.join(DIR, 'bh-supervisor.pid')

STALE_SECONDS = int(CFG.get('supervisor_stale_seconds', 120))
CHECK_INTERVAL = 60
RELAUNCH_BACKOFF = int(CFG.get('relaunch_backoff_seconds', 300))
CREATE_NO_WINDOW = 0x08000000

PYTHON_EXE = sys.executable
if IS_WINDOWS:
    # Windows 的监督器用 pythonw.exe，会话用同目录的 python.exe。
    console_python = os.path.join(os.path.dirname(sys.executable), 'python.exe')
    if os.path.exists(console_python):
        PYTHON_EXE = console_python


def log(msg):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        logfile = os.path.join(LOG_DIR, 'bh-supervisor-%s.log' % datetime.now().strftime('%Y-%m-%d'))
        with open(logfile, 'a', encoding='utf-8') as f:
            f.write('%s %s\n' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg))
    except Exception:
        pass


def session_alive():
    if not os.path.exists(LOCK_FILE):
        return False
    try:
        return (time.time() - os.path.getmtime(LOCK_FILE)) < STALE_SECONDS
    except OSError:
        return False


def kill_recorded_pid():
    if not os.path.exists(LOCK_FILE):
        return
    try:
        pid_text = open(LOCK_FILE, encoding='utf-8').read().strip()
        if not pid_text.isdigit():
            return
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(0x0001, False, int(pid_text))
        if h:
            kernel32.TerminateProcess(h, 0)
            kernel32.CloseHandle(h)
    except Exception:
        pass


def remove_child_lock(pid):
    try:
        with open(LOCK_FILE, encoding='utf-8') as lock:
            owned = os.fstat(lock.fileno())
            if lock.read().strip() != str(pid):
                return
        current = os.stat(LOCK_FILE)
        if os.path.samestat(owned, current) and owned.st_mtime_ns == current.st_mtime_ns:
            os.remove(LOCK_FILE)
    except (OSError, UnicodeError):
        pass


def stop_child(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    remove_child_lock(child.pid)


def main():
    lock_handle = open(SUPERVISOR_PID, 'a+b')
    try:
        if IS_WINDOWS:
            lock_handle.seek(0)
            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_handle.close()
        sys.exit(0)

    child = None
    stop_requested = False

    def request_stop(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    def wait_for_next_check():
        if IS_WINDOWS:
            time.sleep(CHECK_INTERVAL)
            return
        # SIGTERM 只登记停止请求，让 Popen 完成并交回子进程句柄。
        for _ in range(CHECK_INTERVAL):
            if stop_requested:
                break
            time.sleep(1)

    try:
        if not IS_WINDOWS:
            signal.signal(signal.SIGTERM, request_stop)
        lock_handle.seek(0)
        lock_handle.truncate()
        lock_handle.write(str(os.getpid()).encode())
        lock_handle.flush()

        if not os.path.exists(SESSION_SCRIPT):
            log('会话脚本不存在: %s' % SESSION_SCRIPT)
            sys.exit(1)
        if not os.path.exists(PASS_FILE):
            log('密码文件不存在: %s' % PASS_FILE)
            sys.exit(1)
        with open(PASS_FILE, encoding='utf-8') as f:
            password = f.read().strip()
        if not password:
            log('密码文件为空')
            sys.exit(1)

        log('Supervisor started; PID=%d' % os.getpid())
        last_launch = 0
        creation_options = {'creationflags': CREATE_NO_WINDOW} if IS_WINDOWS else {}
        while not stop_requested:
            if os.path.exists(PAUSE_FLAG):
                wait_for_next_check()
                continue
            if not IS_WINDOWS and child is not None and child.poll() is not None:
                remove_child_lock(child.pid)
                child = None
            if session_alive():
                wait_for_next_check()
                continue
            if time.time() - last_launch < RELAUNCH_BACKOFF:
                wait_for_next_check()
                continue

            if IS_WINDOWS:
                kill_recorded_pid()
            elif child is not None:
                stop_child(child)
                child = None
            if not IS_WINDOWS and (stop_requested or os.path.exists(PAUSE_FLAG)):
                continue
            log('Session stale/dead; relaunching login (password auto, SMS code required).')
            stamp = datetime.now().strftime('%Y-%m-%d-%H%M%S-%f')[:-3]
            out_file = os.path.join(LOG_DIR, 'bh-session-%s-out.log' % stamp)
            err_file = os.path.join(LOG_DIR, 'bh-session-%s-err.log' % stamp)
            env = dict(os.environ)
            env['BH_PASS'] = password
            try:
                with open(out_file, 'w', encoding='utf-8') as fo, open(err_file, 'w', encoding='utf-8') as fe:
                    child = subprocess.Popen(
                        [PYTHON_EXE, SESSION_SCRIPT],
                        cwd=DIR,
                        env=env,
                        stdout=fo,
                        stderr=fe,
                        **creation_options,
                    )
                log('Login process launched; SMS code -> %s' % os.path.join(DIR, 'sms-code.txt'))
            except Exception as e:
                log('Failed to launch session: %s' % e)

            last_launch = time.time()
            wait_for_next_check()
    except Exception as e:
        log('Supervisor failed: %s' % e)
    finally:
        try:
            if not IS_WINDOWS and child is not None:
                stop_child(child)
        finally:
            lock_handle.close()


if __name__ == '__main__':
    main()
