"""通过已登录的堡垒机 shell 会话执行一条命令。

用法:
    python bh-run.py "id -un; ss -lntp"
    python bh-run.py -f D:/path/to/cmd.txt     # 命令含多层引号时用文件，避开 shell 转义

约束（踩坑总结，勿改）:
  - bh-cmd.txt 必须原子写入，否则会话可能读到半截命令
  - 命令必须单行、短，长复合命令会卡在 PS2 提示符
  - 避免使用 % （printf 格式符）
  - 禁止交互式命令（sqlite3 无 SQL 参数、裸 python/node REPL、top/less 等），
    这类命令会接管 pty 把会话占死；输出尾部出现 sqlite3 续行符 "   ...>" 等
    提示时会给出恢复指引（2026-11-26 事故后新增）
  - 输出由会话写到 bh-out.txt，以 __EOC__ 结尾
"""
import os
import re
import sys
import time
import tempfile

# 2026-11-26 事故：sqlite3 只给数据库路径、漏了 SQL 参数，进程进入交互模式接管 pty，
# 之后 40 分钟里所有命令都被当 SQL 吃掉（提示符是 sqlite3 的续行符 "   ...>"，不是 bash PS2）。
# 这里在发送前直接拦死，宁可误报，也不再让会话被吞。
_FULLSCREEN = {'top', 'htop', 'less', 'more', 'vi', 'vim', 'nvim', 'nano', 'man', 'watch'}
_REPL = {'python', 'python2', 'python3', 'node', 'nodejs', 'irb', 'ruby', 'perl'}
_SHELL_INTERACTIVE = {'mysql', 'psql', 'redis-cli'}
# 带值选项：跳过它本身和下一个 token，避免把选项值误算成位置参数
_TAKES_VALUE = {'-separator', '-cmd', '-init', '-u', '-p', '-h', '-P', '-D', '-e', '-c', '-m', '-A', '-port', '-host', '-user', '-password'}
# 这些选项意味着"执行完就退出"，不算 REPL
_SAFE_EXPR = ('-c', '-m', '-e', '--test', '--eval', '--print')
_INTERACTIVE_HINT = re.compile(r'(?:^|\n)\s*(?:\.\.\.>|sqlite>|>>>|\?{2,}>)\s*$')


def split_segments(cmd):
    """按 ; & | 把一行命令切成若干段，忽略引号内的分隔符。"""
    segments, cur, quote, prev = [], [], None, ''
    for ch in cmd:
        if quote:
            cur.append(ch)
            if ch == quote and prev != '\\':
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            cur.append(ch)
        elif ch in ';|&':
            if cur:
                segments.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
        prev = ch
    if cur:
        segments.append(''.join(cur))
    return [s.strip() for s in segments if s.strip()]


def segment_tokens(segment):
    """取一段命令的程序名与全部 token（去掉重定向、赋值、包装命令）。"""
    tokens = []
    for raw in re.findall(r'"[^"]*"|\'[^\']*\'|\S+', segment):
        if raw.startswith(('>', '>>', '<', '2>', '1>')) or re.match(r'^\w+=', raw):
            continue
        tokens.append(raw.strip('"\''))
    while tokens and tokens[0] in ('sudo', 'env', 'nohup', 'timeout', 'nice'):
        tokens = tokens[1:]
        while tokens and tokens[0].startswith('-'):
            tokens = tokens[1:]
    if not tokens:
        return None, []
    return os.path.basename(tokens[0]), tokens


def positional_args(tokens):
    """去掉选项及其值后的位置参数。"""
    result, i = [], 1
    while i < len(tokens):
        t = tokens[i]
        if t in _TAKES_VALUE:
            i += 2
            continue
        if t.startswith('-'):
            i += 1
            continue
        result.append(t)
        i += 1
    return result


def check_interactive(cmd):
    """返回 (程序名, 原因)；安全时返回 None。"""
    for segment in split_segments(cmd):
        name, tokens = segment_tokens(segment)
        if not name:
            continue
        if name in _FULLSCREEN:
            return name, '全屏/分页程序会接管终端'
        if name == 'sqlite3':
            if len(positional_args(tokens)) < 2:
                return name, '缺少 SQL 参数会进入交互模式（正确写法：sqlite3 <库路径> "SQL"）'
        elif name in _SHELL_INTERACTIVE:
            if not any(t == '-e' or t.startswith('-e') or t == '-c' or t.startswith('-c') for t in tokens[1:]):
                return name, '不带 -e/-c 会进入交互模式'
        elif name in _REPL:
            has_expr = any(t.startswith(_SAFE_EXPR) for t in tokens[1:])
            if not positional_args(tokens) and not has_expr:
                return name, '不带脚本/表达式会进入 REPL，接管标准输入'
    return None

DIR = os.path.dirname(os.path.abspath(__file__))
CMD_FILE = os.path.join(DIR, 'bh-cmd.txt')
OUT_FILE = os.path.join(DIR, 'bh-out.txt')
TIMEOUT = 120


def main():
    if len(sys.argv) < 2:
        print('用法: python bh-run.py "<单行命令>"  或  python bh-run.py -f <命令文件>')
        return 2
    if sys.argv[1] == '-f':
        if len(sys.argv) < 3:
            print('用法: python bh-run.py -f <命令文件>')
            return 2
        cmd = open(sys.argv[2], encoding='utf-8').read().strip()
        from_file = True
    else:
        cmd = sys.argv[1].strip()
        from_file = False
    if '\n' in cmd:
        print('拒绝执行：命令必须是单行（多行会卡在 PS2）')
        return 2
    # 命令行模式下 % 可能被外层 shell 当格式符处理；文件模式不经过 shell 展开，允许
    # （SQL 的 strftime('%Y-...') 需要 %）
    if '%' in cmd and not from_file:
        print('拒绝执行：命令含 % ，请改用 -f 命令文件方式')
        return 2
    danger = check_interactive(cmd)
    if danger:
        print('拒绝执行：%s —— %s' % danger)
        print('这类命令会把 shell 会话占死，请改写后再发。')
        return 2
    if not os.path.exists(os.path.join(DIR, 'bh-session.lock')):
        print('没有发现 bh-session.lock，会话可能未启动')
        return 2

    # 记录发送前 bh-out.txt 的 mtime，用于判断输出是否是本次命令的
    before = os.path.getmtime(OUT_FILE) if os.path.exists(OUT_FILE) else 0
    fd, tmp = tempfile.mkstemp(dir=DIR, prefix='.bh-cmd-')
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
        f.write(cmd)
    os.replace(tmp, CMD_FILE)

    start = time.time()
    while time.time() - start < TIMEOUT:
        time.sleep(1)
        if os.path.exists(CMD_FILE):
            continue  # 会话还没取走
        if not os.path.exists(OUT_FILE):
            continue
        if os.path.getmtime(OUT_FILE) <= before:
            continue
        text = open(OUT_FILE, encoding='utf-8', errors='replace').read()
        if '__EOC__' not in text:
            continue
        # 去掉末行标记，输出结果
        result = text.replace('__EOC__', '').rstrip()
        print(result)
        if _INTERACTIVE_HINT.search(result):
            print('\n!!! 警告：输出尾部疑似交互式程序提示符（sqlite3/REPL），会话可能已被接管。')
            print('!!! 恢复：连续两次 python bh-run.py "CTRL-C"（间隔 ≥5 秒），再发送 ".quit" 或 Ctrl-D。')
        return 0
    print('超时 %d 秒，未拿到输出' % TIMEOUT)
    return 1


if __name__ == '__main__':
    sys.exit(main())
