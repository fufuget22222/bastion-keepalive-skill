"""Install and control this working directory's per-user macOS LaunchAgent."""

import hashlib
import importlib.util
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path


class LaunchAgent:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.domain = f'gui/{os.getuid()}'
        identity = hashlib.sha256(os.fsencode(self.root)).hexdigest()[:16]
        self.label = f'local.bastion-ssh-keepalive.{identity}'
        self.target = f'{self.domain}/{self.label}'
        self.plist = Path.home() / 'Library' / 'LaunchAgents' / f'{self.label}.plist'
        self.pause_flag = self.root / 'bh-pause.flag'

    def _run(self, *args):
        return subprocess.run(['/bin/launchctl', *args], capture_output=True, encoding='utf-8', errors='replace')

    def _check(self, *args):
        result = self._run(*args)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise RuntimeError(f'launchctl {args[0]}: {detail or result.returncode}')

    def _loaded(self):
        return self._run('print', self.target).returncode == 0

    def _unload(self):
        self._check('bootout', self.target)
        deadline = time.monotonic() + 30
        # launchctl can acknowledge bootout before the old service disappears.
        while self._loaded():
            if time.monotonic() >= deadline:
                raise RuntimeError('等待 LaunchAgent 退出超时，请确认状态后再重试。')
            time.sleep(0.25)

    def state(self):
        if not self.plist.is_file():
            return 'NOT_INSTALLED'
        if self._loaded():
            return 'LOADED'
        if self.pause_flag.is_file():
            return 'PAUSED'
        return 'NOT_LOADED' if self._run('print', self.domain).returncode == 0 else 'UNAVAILABLE'

    def install(self, config):
        if os.getuid() == 0:
            raise ValueError('请在已登录的 macOS 用户终端安装，使用普通用户权限。')
        key = config.get('host_key_sha256')
        if not isinstance(key, str) or not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]', key):
            raise ValueError('请在 bh-config.json 中设置可信的 host_key_sha256。')
        worker = self.root / 'bh-supervisor.py'
        if not worker.is_file() or not (self.root / 'bh-pass.txt').is_file():
            raise ValueError('工作目录需要 bh-supervisor.py 和本地 bh-pass.txt。')
        if importlib.util.find_spec('paramiko') is None:
            raise ValueError('当前 Python 环境缺少 Paramiko。')
        self._check('print', self.domain)

        logs = self.root / 'logs'
        logs.mkdir(exist_ok=True)
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        content = plistlib.dumps({
            'Label': self.label,
            'ProgramArguments': [sys.executable, str(worker)],
            'WorkingDirectory': str(self.root),
            'RunAtLoad': True,
            'KeepAlive': True,
            'ThrottleInterval': 60,
            'StandardOutPath': str(logs / 'launch-agent-out.log'),
            'StandardErrorPath': str(logs / 'launch-agent-err.log'),
        })
        if not self.plist.is_file() or self.plist.read_bytes() != content:
            with tempfile.TemporaryDirectory(prefix='.', dir=self.plist.parent) as staging:
                pending = Path(staging) / self.plist.name
                pending.write_bytes(content)
                if self._loaded():
                    self._unload()
                pending.replace(self.plist)
        self.resume()

    def resume(self):
        if not self.plist.is_file():
            raise ValueError('请先运行 python3 bhctl.py install。')
        self._check('enable', self.target)
        try:
            if not self._loaded():
                self._check('bootstrap', self.domain, str(self.plist))
        except (OSError, RuntimeError):
            if self.pause_flag.is_file():
                self._run('disable', self.target)
            raise
        self.pause_flag.unlink(missing_ok=True)

    def pause(self):
        if not self.plist.is_file():
            raise ValueError('请先运行 python3 bhctl.py install。')
        self.pause_flag.touch()
        self._check('disable', self.target)
        if self._loaded():
            self._unload()
