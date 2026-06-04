"""
Logger — 带颜色的终端日志输出（替代 TS 的 chalk）
"""

import sys
from datetime import datetime


def _time() -> str:
    return datetime.now().strftime("%H:%M:%S")


def info(msg: str) -> None:
    print(f"\x1b[34m[{_time()}] {msg}\x1b[0m", file=sys.stderr)


def success(msg: str) -> None:
    print(f"\x1b[32m[{_time()}] {msg}\x1b[0m", file=sys.stderr)


def warn(msg: str, detail: str | None = None) -> None:
    print(f"\x1b[33m[{_time()}] {msg}\x1b[0m", file=sys.stderr)
    if detail:
        print(f"\x1b[2m  {detail}\x1b[0m", file=sys.stderr)


def error(msg: str, detail: str | None = None) -> None:
    print(f"\x1b[31m[{_time()}] {msg}\x1b[0m", file=sys.stderr)
    if detail:
        print(f"\x1b[2m  {detail}\x1b[0m", file=sys.stderr)


def user_msg(ctx: str, text: str) -> None:
    print(f"\x1b[32m[{_time()}] [{ctx}] {text}\x1b[0m", file=sys.stderr)


def bot_response(ctx: str, text: str) -> None:
    t = text[:200] + "..." if len(text) > 200 else text
    print(f"\x1b[36m[{_time()}] [{ctx}] -> {t}\x1b[0m", file=sys.stderr)
