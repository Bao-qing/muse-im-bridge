#!/usr/bin/env python3
"""Main entry point for Muse Bridge.

Coordinates configuration loading, credential resolution, and concurrent
adapter lifecycle management.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys

from muse_bridge.config.models import ConfigLoader, LoggingConfig
from muse_bridge.engine import BridgeEngine
from muse_bridge.network import resolve_route, validate_app_network
from muse_bridge.observability import configure_logging, get_logger, safe_error


logger = get_logger(__name__)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Muse Bridge Multi-Platform Runner")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to user config file (default: config.json or credentials.json)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate configuration and credentials without connecting to live gateways",
    )
    parser.add_argument(
        "--setup",
        "--manage",
        dest="setup",
        action="store_true",
        help="Run interactive management console / setup wizard (manage.py)",
    )
    login_modes = parser.add_mutually_exclusive_group()
    login_modes.add_argument(
        "--wechat-login", action="store_true",
        help="Explicitly log in to WeChat iLink and save the active local account",
    )
    login_modes.add_argument(
        "--wechat-status", action="store_true",
        help="Show redacted local WeChat status without network access",
    )
    login_modes.add_argument(
        "--login",
        action="store_true",
        help="Run interactive pure-protocol login to acquire new cookies.json",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)

    # Standalone WeChat commands must not load Muse credentials or detect IP.
    if args.wechat_login or args.wechat_status:
        configure_logging(LoggingConfig(file=""))
        try:
            from muse_bridge.adapters.wechat.cli import run_login, run_status
            wechat_config = ConfigLoader.load_wechat(args.config)
            if args.wechat_login:
                network_config = ConfigLoader.load_network(args.config)
                run_login(wechat_config, network=network_config)
            else:
                run_status(wechat_config)
            return 0
        except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
            print("微信操作已取消。")
            return 1
        except Exception:
            # Auth errors can contain QR tickets or verification URLs.
            logger.error("微信操作失败，请检查本地配置和账号状态；未输出认证详情。")
            return 1

    # 0. Management console mode or auto-prompt on first run without config
    if args.setup:
        import manage
        try:
            target = args.config or "config.json"
            return manage.main([target])
        except Exception as e:
            logger.error("Setup failed: %s", safe_error(e))
            return 1

    if not args.config and not args.login and not args.check:
        if not os.path.exists("config.json") and not os.path.exists("credentials.json"):
            print("💡 未检测到配置文件 (config.json)。")
            try:
                ans = input("是否立即启动首次引导配置？(Y/n): ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                ans = "n"
            if ans != "n":
                from manage import FirstRunWizard
                try:
                    wizard = FirstRunWizard(output_file="config.json")
                    if not wizard.run_interactive(offer_muse_login=True):
                        return 0
                except Exception as e:
                    logger.error("Setup failed: %s", safe_error(e))
                    return 1
                try:
                    start_now = input("配置已完成，是否立即启动网桥服务？(Y/n): ").strip().lower()
                except (KeyboardInterrupt, EOFError):
                    start_now = "n"
                if start_now == "n":
                    print("ℹ️  已退出；随时可运行 python manage.py 管理配置或 python main.py 启动服务。")
                    return 0

    # 1. Bootstrap safely without files; loading may already detect egress IP.
    configure_logging(LoggingConfig(file=""))
    try:
        config = ConfigLoader.load(args.config)
    except Exception as e:
        logger.error("Error loading configuration: %s", safe_error(e))
        return 1
    configure_logging(config.logging, legacy_debug=config.debug)

    # 2. Login mode
    if args.login:
        from muse_bridge.muse.login import run_protocol_login
        try:
            muse_route = resolve_route(config.muse.proxy, config.network, section="muse")
            run_protocol_login(
                output_path=config.muse.cookies_file,
                route=muse_route,
            )
            return 0
        except Exception as e:
            logger.error("[MuseLogin] 登录失败：%s", safe_error(e))
            return 1

    # 3. Check mode: print sanitized status
    if args.check:
        try:
            validate_app_network(config)
        except Exception as e:
            logger.error("Network configuration error: %s", safe_error(e))
            return 1
        print("=== Muse Bridge Configuration Check ===")
        print(f"Network Proxy:  {'configured' if config.network.proxy_url else '(not set)'}")
        print(f"Network Worker: {config.network.worker.base or '(not set)'} (ws={config.network.worker.ws}, http={config.network.worker.http})")
        print(f"Muse Host:      {config.muse.host} (proxy={config.muse.proxy})")
        print(f"Client IP:      {config.muse.client_ip or '(not set)'}")
        print(f"Cookies File:   {config.muse.cookies_file} ({'exists' if os.path.exists(config.muse.cookies_file) else 'missing'})")
        print(f"Mint File:      {config.muse.mint_file} ({'exists' if os.path.exists(config.muse.mint_file) else 'missing'})")
        print(f"VM ID:          {config.muse.vm_id or '(auto-derived)'}")
        print("--- Adapters ---")
        if config.qq.enabled:
            wl_priv = len(config.qq.whitelist.get("private") or []) if isinstance(config.qq.whitelist.get("private"), list) else 0
            wl_grp = len([k for k in config.qq.whitelist if k != "private"])
            priv_desc = "ALL" if config.qq.allow_all_private else f"{wl_priv} private user(s)"
            grp_desc = "ALL" if config.qq.allow_all_group else f"{wl_grp} group(s)"
            print(f"QQ Adapter:     ENABLED (AppID: {config.qq.app_id})")
            print(f"  Whitelist:    {priv_desc}, {grp_desc}")
            admin = config.qq.admin_target()
            fallback = "unbound -> admin" if config.qq.unbound_push_to_admin else "unbound dropped"
            print(f"  Admin:        {admin or '(none)'} ({fallback})")
            print(f"  Catch-up:     {'ENABLED' if config.qq.catch_up_enabled else 'DISABLED'}")
        else:
            print("QQ Adapter:     DISABLED")

        if config.onebot.enabled:
            ob = config.onebot
            wl_priv = len(ob.whitelist.get("private") or []) if isinstance(ob.whitelist.get("private"), list) else 0
            wl_grp = len([k for k in ob.whitelist if k != "private"])
            priv_desc = "ALL" if ob.allow_all_private else f"{wl_priv} private user(s)"
            grp_desc = "ALL" if ob.allow_all_group else f"{wl_grp} group(s)"
            print(f"OneBot Adapter: ENABLED ({ob.base_url})")
            print(f"  Whitelist:    {priv_desc}, {grp_desc}; group trigger: {ob.group_trigger}")
            admin = ob.admin_target()
            fallback = "unbound -> admin" if ob.unbound_push_to_admin else "unbound dropped"
            print(f"  Admin:        {admin or '(none)'} ({fallback})")
        else:
            print("OneBot Adapter: DISABLED")

        tg = config.telegram
        if tg.enabled:
            print("Telegram Adapter: ENABLED (Bot API long polling)")
            print(f"  Bot Token:    {'configured' if tg.bot_token else 'missing'}")
            print(f"  Group mode:   {tg.group_trigger}; automatic main session: {'on' if tg.seed_main_session else 'off'}")
        else:
            print("Telegram Adapter: DISABLED")

        print(f"WeChat Adapter: {'ENABLED' if config.wechat.enabled else 'DISABLED'}")
        from muse_bridge.adapters.wechat.cli import run_status
        try:
            run_status(config.wechat)
        except Exception:
            logger.error("微信本地状态不可读取；未进行联网验证。")
            return 1

        print("========================================")
        print("Config check passed (local checks only; WeChat was not contacted).")
        return 0

    # 3. Initialize and run BridgeEngine
    engine = BridgeEngine(config)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    main_task = loop.create_task(engine.start())

    shutdown_requested = False

    def _shutdown():
        nonlocal shutdown_requested
        if shutdown_requested:
            return
        shutdown_requested = True
        logger.info("Shutdown signal received. Stopping...")
        main_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _shutdown)
        except (NotImplementedError, RuntimeError):
            # Windows signal handler limitations
            pass

    try:
        loop.run_until_complete(main_task)
    except (KeyboardInterrupt, asyncio.CancelledError):
        if not main_task.done():
            main_task.cancel()
            loop.run_until_complete(asyncio.gather(main_task, return_exceptions=True))
    finally:
        loop.run_until_complete(engine.stop())
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
