"""QQ socket failures may reconnect; cancellation must stop the gateway."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from muse_bridge.adapters.qq.gateway import QQGateway


class QQGatewayLifecycleCase(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_session_closes_socket_without_reconnecting(self):
        client = MagicMock()
        client.get_gateway_url.return_value = "wss://example.invalid/qq"
        gateway = QQGateway(client=client, on_event=AsyncMock())
        socket = MagicMock()
        socket.close = AsyncMock()
        entered = asyncio.Event()

        async def session():
            entered.set()
            await asyncio.Event().wait()

        gateway._session_loop = session
        with patch("muse_bridge.adapters.qq.gateway.QQWebSocket.connect", new=AsyncMock(return_value=socket)):
            task = asyncio.create_task(gateway.start())
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        self.assertFalse(gateway._running)
        socket.close.assert_awaited_once()
        client.get_gateway_url.assert_called_once()

    async def test_qq_websocket_parses_initial_leftover_handles_ssl_want_write_and_unblocks_recv_on_close(self):
        import ssl
        from muse_bridge.adapters.qq.ws_transport import QQWSClosed, QQWebSocket

        def server_text_frame(text: str) -> bytes:
            data = text.encode("utf-8")
            return bytes([0x81, len(data)]) + data

        class FakeNonBlockingSSLSock:
            def __init__(self):
                self.sent = bytearray()
                self.send_attempts = 0
                self.closed = False
                self._pending_chunks = [server_text_frame('{"op":11}')]

            def setblocking(self, flag):
                pass

            def pending(self):
                return len(self._pending_chunks[0]) if self._pending_chunks else 0

            def recv(self, n):
                if self._pending_chunks:
                    return self._pending_chunks.pop(0)
                raise ssl.SSLWantReadError()

            def send(self, data):
                self.send_attempts += 1
                if self.send_attempts == 1:
                    raise ssl.SSLWantWriteError()
                part = bytes(data[:3])
                self.sent.extend(part)
                return len(part)

            def close(self):
                self.closed = True

        sock = FakeNonBlockingSSLSock()
        loop = asyncio.get_running_loop()

        def fake_select(rlist, wlist, xlist, timeout):
            # Never report readable from OS select; initial_buf & ssl.pending() must still be parsed!
            import time
            time.sleep(0.002)
            return ([], list(wlist), [])

        with patch("muse_bridge.adapters.qq.ws_transport.select.select", side_effect=fake_select):
            ws = QQWebSocket(sock, server_text_frame('{"op":10}'), loop)
            try:
                first = await asyncio.wait_for(ws.recv(), 2.0)
                second = await asyncio.wait_for(ws.recv(), 2.0)
                self.assertEqual(first, '{"op":10}')
                self.assertEqual(second, '{"op":11}')

                await ws.send_text('{"op":1}')
                deadline = loop.time() + 2.0
                while len(sock.sent) < 10 and loop.time() < deadline:
                    await asyncio.sleep(0.01)
                self.assertGreaterEqual(len(sock.sent), 10)
                self.assertGreaterEqual(sock.send_attempts, 2)

                recv_task = asyncio.create_task(ws.recv())
                await asyncio.sleep(0.01)
                await ws.close()
                with self.assertRaises(QQWSClosed):
                    await asyncio.wait_for(recv_task, 2.0)
            finally:
                await ws.close()
                ws._thread.join(timeout=2.0)
        self.assertTrue(sock.closed)

    async def test_op9_closes_old_socket_cancels_heartbeat_and_applies_backoff(self):
        client = MagicMock()
        client.get_gateway_url.return_value = "wss://example.invalid/qq"
        client.get_access_token.return_value = "tok"
        gateway = QQGateway(client=client, on_event=AsyncMock())

        sockets = []
        sleeps = []

        def make_ws():
            ws = MagicMock()
            ws.send_text = AsyncMock()
            ws.close = AsyncMock()
            ws.recv = AsyncMock(side_effect=[
                '{"op": 10, "d": {"heartbeat_interval": 60000}}',
                '{"op": 9, "d": false}',
            ])
            sockets.append(ws)
            return ws

        async def fake_sleep(delay):
            if delay > 30.0:
                await asyncio.Event().wait()
            sleeps.append(delay)
            if len(sleeps) >= 2:
                gateway._running = False

        with patch("muse_bridge.adapters.qq.gateway.QQWebSocket.connect", new=AsyncMock(side_effect=lambda *a, **kw: make_ws())), \
             patch("muse_bridge.adapters.qq.gateway.asyncio.sleep", side_effect=fake_sleep):
            await asyncio.wait_for(gateway.start(), 3.0)

        self.assertEqual(len(sockets), 2)
        for ws in sockets:
            ws.close.assert_awaited_once()
        self.assertIsNone(gateway._heartbeat_task)
        self.assertEqual(sleeps, [1.0, 2.0])
