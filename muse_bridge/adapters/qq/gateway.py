"""QQ Gateway WebSocket event listener.

Handles WebSocket connection, heartbeat maintenance, identify/resume,
and dispatches inbound message events to the adapter.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Coroutine, Optional

from ...config import constants
from ...network import DIRECT_ROUTE, NetworkRoute
from ...observability import get_logger, new_id, safe_error, safe_url, trace_event
from .client import QQClient
from .ws_transport import QQWebSocket, QQWSClosed

logger = get_logger(__name__)

# Intents for QQ Group and C2C private messages + Interaction:
INTENTS = (1 << 25) | (1 << 30) | (1 << 12)
_EVENT_TYPES = {"READY", "RESUMED", "C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE",
                "GROUP_MESSAGE_CREATE", "AT_MESSAGE_CREATE"}


def _trace_gateway(event, connection_id, *, direction=None, op=None, t=None, s=None, **fields):
    # Unknown events, attachments, references and OTP fragments never reach logs.
    try:
        trace_event("qq.gateway", event, connection_id=connection_id, direction=direction,
                    op=op if type(op) is int else None,
                    t=t if isinstance(t, str) and t in _EVENT_TYPES else None,
                    s=s if type(s) is int else None, **fields)
    except Exception:
        pass


class QQGateway:
    def __init__(
        self,
        client: QQClient,
        on_event: Callable[[str, dict], Coroutine[Any, Any, None]],
        debug: bool = False,
        ws_guid: str = constants.DEFAULT_WS_GUID,
        user_agent: str = constants.DEFAULT_USER_AGENT,
        *,
        route: NetworkRoute | None = None,
    ):
        self.client = client
        self.on_event = on_event
        client_route = getattr(client, "route", None)
        self.route = route if isinstance(route, NetworkRoute) else (
            client_route if isinstance(client_route, NetworkRoute) else DIRECT_ROUTE
        )
        self.debug = debug
        self.ws_guid = ws_guid
        self.user_agent = user_agent

        self._running = False
        self._ws: Optional[QQWebSocket] = None
        self._session_id: Optional[str] = None
        self._last_seq: Optional[int] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._dispatch_tasks: set[asyncio.Task] = set()
        self._heartbeat_acked: bool = True
        self._connection_id: Optional[str] = None
        self._session_ready: bool = False

    async def _cleanup_connection(self) -> None:
        hb = self._heartbeat_task
        self._heartbeat_task = None
        if hb is not None:
            hb.cancel()
            try:
                await hb
            except (asyncio.CancelledError, Exception):
                pass
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def start(self) -> None:
        self._running = True
        backoff = 1.0

        while self._running:
            connection_id = new_id()
            started = time.perf_counter()
            self._session_ready = False
            need_backoff = False
            try:
                gateway_url = self.route.ws_url(await asyncio.to_thread(self.client.get_gateway_url))
                if self.debug:
                    logger.debug("Connecting to QQ gateway %s", safe_url(gateway_url))
                _trace_gateway("connect.start", connection_id, url=safe_url(gateway_url))
                self._ws = await QQWebSocket.connect(
                    gateway_url,
                    proxy_url=self.route.ws_proxy,
                    ws_guid=self.ws_guid,
                    user_agent=self.user_agent,
                )
                self._connection_id = connection_id
                _trace_gateway("connect.end", connection_id,
                               transport_connection_id=getattr(self._ws, "_connection_id", None),
                               duration_ms=(time.perf_counter() - started) * 1000)
                await self._session_loop()
                if self._session_ready:
                    backoff = 1.0
                if self._running:
                    need_backoff = True
            except asyncio.CancelledError:
                # Cancellation is shutdown, not a reconnectable socket failure.
                # Swallowing it prevents the parent gateway from ever stopping.
                await self.stop()
                raise
            except QQWSClosed as e:
                _trace_gateway("disconnect", connection_id, error=safe_error(e))
                if self._session_ready:
                    backoff = 1.0
                if not self._running:
                    break
                if self.debug:
                    logger.debug("QQ gateway disconnected; reconnecting in %ss: %s", backoff, safe_error(e))
                need_backoff = True
            except Exception as e:
                _trace_gateway("connect.error", connection_id, error=safe_error(e),
                               duration_ms=(time.perf_counter() - started) * 1000)
                if not self._running:
                    break
                logger.error("QQ gateway connection failed: %s", safe_error(e))
                need_backoff = True
            finally:
                await self._cleanup_connection()

            if need_backoff and self._running:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def stop(self) -> None:
        self._running = False
        await self._cleanup_connection()
        if self._dispatch_tasks:
            tasks = list(self._dispatch_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._dispatch_tasks.clear()

    async def _session_loop(self) -> None:
        ws = self._ws
        if not ws:
            return
        connection_id = self._connection_id or new_id()

        while self._running:
            raw = await ws.recv()
            _trace_gateway("receive", connection_id, direction="in", length=len(raw))
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue

            op = msg.get("op")
            t = msg.get("t")
            d = msg.get("d")
            s = msg.get("s")
            _trace_gateway("envelope", connection_id, direction="in", op=op, t=t, s=s)

            if s is not None:
                self._last_seq = s

            # Op 10: Hello -> Identify/Resume then start heartbeat
            if op == 10:
                payload = d if isinstance(d, dict) else {}
                interval_ms = payload.get("heartbeat_interval", 45000)
                if not isinstance(interval_ms, (int, float)) or interval_ms <= 0:
                    interval_ms = 45000

                access_token = await asyncio.to_thread(self.client.get_access_token)
                if self._session_id and self._last_seq is not None:
                    # Try Resume
                    resume_payload = {
                        "op": 6,
                        "d": {
                            "token": f"QQBot {access_token}",
                            "session_id": self._session_id,
                            "seq": self._last_seq,
                        },
                    }
                    _trace_gateway("send", connection_id, direction="out", op=6, s=self._last_seq, session_present=True)
                    await ws.send_text(json.dumps(resume_payload))
                else:
                    # Identify
                    identify_payload = {
                        "op": 2,
                        "d": {
                            "token": f"QQBot {access_token}",
                            "intents": INTENTS,
                            "shard": [0, 1],
                            "properties": {
                                "$os": "windows",
                                "$browser": "muse",
                                "$device": "muse",
                            },
                        },
                    }
                    _trace_gateway("send", connection_id, direction="out", op=2, intents=INTENTS, shard=[0, 1])
                    await ws.send_text(json.dumps(identify_payload))

                if self._heartbeat_task:
                    self._heartbeat_task.cancel()
                self._heartbeat_acked = True
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(interval_ms / 1000.0, ws))

            # Op 11: Heartbeat ACK
            elif op == 11:
                self._heartbeat_acked = True

            # Op 0: Dispatch
            elif op == 0:
                payload = d if isinstance(d, dict) else {}
                if t == "READY":
                    self._session_ready = True
                    self._session_id = payload.get("session_id")
                    user_info = payload.get("user") if isinstance(payload.get("user"), dict) else {}
                    logger.info("QQ gateway logged in (username_present=%s id_present=%s)",
                                user_info.get("username") is not None,
                                user_info.get("id") is not None)
                    _trace_gateway("ready", connection_id, session_present=bool(self._session_id))
                elif t == "RESUMED":
                    self._session_ready = True
                    if self.debug:
                        logger.debug("QQ gateway session resumed successfully")
                elif t in ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE", "AT_MESSAGE_CREATE"):
                    task = asyncio.create_task(self._safe_dispatch(t, payload))
                    self._dispatch_tasks.add(task)
                    task.add_done_callback(self._dispatch_tasks.discard)

            # Op 1: Heartbeat requested
            elif op == 1:
                _trace_gateway("send", connection_id, direction="out", op=1, s=self._last_seq)
                await ws.send_text(json.dumps({"op": 1, "d": self._last_seq}))

            # Op 7: Reconnect requested by server
            elif op == 7:
                if self.debug:
                    logger.debug("QQ gateway server requested reconnect")
                break

            # Op 9: Invalid Session
            elif op == 9:
                self._session_id = None
                self._last_seq = None
                if self.debug:
                    logger.debug("QQ gateway invalid session; clearing state and reconnecting")
                break

    async def _safe_dispatch(self, t: str, d: dict) -> None:
        try:
            await self.on_event(t, d)
        except Exception as e:
            logger.error("QQ gateway event dispatch failed: %s", safe_error(e))

    async def _heartbeat_loop(self, interval_s: float, ws: Optional[QQWebSocket] = None) -> None:
        connection_id = self._connection_id
        target_ws = ws or self._ws
        while self._running and target_ws is not None and self._ws is target_ws:
            try:
                await asyncio.sleep(interval_s)
                if self._ws is not target_ws:
                    break
                if not self._heartbeat_acked:
                    logger.warning("QQ gateway heartbeat ACK missed; closing connection to reconnect")
                    await target_ws.close()
                    break
                self._heartbeat_acked = False
                _trace_gateway("send", connection_id, direction="out", op=1, s=self._last_seq)
                await target_ws.send_text(json.dumps({"op": 1, "d": self._last_seq}))
            except asyncio.CancelledError:
                break
            except Exception:
                break
