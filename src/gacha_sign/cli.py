"""多游戏社区签到服务与一次性命令的入口。"""

import argparse
import asyncio
import logging
import sys

from . import debug_log
from .config import ConfigError, load_config
from .runner import JobBusy, run


def main() -> int:
    parser = argparse.ArgumentParser(prog="gacha-sign", description="多游戏社区 APP 自动签到")
    parser.add_argument("-c", "--config", help="配置文件路径（默认 config.yaml）")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="连接 QQ 机器人并启动定时签到")
    sub.add_parser("run", help="执行签到").add_argument("--account", help="仅执行指定平台，如 kuro")
    sub.add_parser("check", help="校验账号凭证").add_argument("--account", help="仅校验指定平台，如 kuro")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    # HTTP 底层的 DEBUG 消息包含原始响应头。
    logging.getLogger("httpcore").setLevel(logging.INFO)
    try:
        config = load_config(args.config)
        debug_log.setup({"debug": config.debug}, config.path.parent)
        if args.command == "serve":
            from .service import serve
            asyncio.run(serve(config))
            return 0
        summary = run(config, account_filter=getattr(args, "account", None),
                      check_only=args.command == "check")
        print(summary.format_text())
        return 0 if summary.ok else 1
    except (ConfigError, OSError, JobBusy) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    finally:
        debug_log.teardown()
