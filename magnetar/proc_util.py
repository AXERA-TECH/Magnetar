"""通用子进程工具：限长输出 + 完整日志落盘。

原位于 docker_util.py；Pulsar2 改为独立包后，通用命令执行与 Pulsar2 后端解耦。
"""
import subprocess
from pathlib import Path

DEFAULT_TAIL_LINES = 400


def _tail(text: str, lines: int | None, chars: int | None = None) -> str:
    if lines:
        text = "\n".join(text.splitlines()[-lines:])
    elif not text:
        return text
    if chars and len(text) > chars:
        return "…[截断] " + text[-chars:]
    return text


def run(cmd, cwd=None, timeout=600, max_tail=None, log_file=None):
    """执行命令；失败只回尾部（完整日志经 log_file 落盘）。"""
    proc = subprocess.run(
        cmd, cwd=cwd, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        timeout=timeout,
    )
    if log_file:
        p = Path(log_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(proc.stdout, encoding="utf-8")
    if proc.returncode != 0:
        detail = _tail(proc.stdout, max_tail or DEFAULT_TAIL_LINES, chars=4000)
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}): {' '.join(cmd)}\n{detail}"
            + (f"\n(完整日志: {log_file})" if log_file else "")
        )
    return _tail(proc.stdout, max_tail) if max_tail else proc.stdout
