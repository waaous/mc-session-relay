"""Application entry point for MC 会话中继."""

from __future__ import annotations

import argparse


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MC 会话中继")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="运行无需网络和账号的打包/安装自检后退出",
    )
    parser.add_argument(
        "--report",
        metavar="PATH",
        help="把自检结果写入指定 UTF-8 文本文件",
    )
    parser.add_argument(
        "--gui-smoke-test",
        action="store_true",
        help="在隐藏窗口中构建真实主界面并检查控件后退出（无需网络）",
    )
    args, _unknown = parser.parse_known_args(argv)
    if args.self_test:
        from mc_relay.self_test import run_self_test

        return run_self_test(args.report)
    if args.gui_smoke_test:
        from mc_relay.self_test import run_gui_smoke_test

        return run_gui_smoke_test(args.report)
    from mc_relay.gui import main as gui_main

    gui_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
