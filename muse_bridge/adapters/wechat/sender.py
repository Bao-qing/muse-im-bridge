"""The single iLink send path, including local commands and notifications."""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time

from ...core.message import chunk_text
from ...observability import get_logger, safe_error
from .client import WeChatAPIError, SessionCoolingError

logger = get_logger(__name__)


class WeChatSender:
    def __init__(self, client, state, config, media, context_lookup=None):
        self.client, self.state, self.config, self.media = client, state, config, media
        self.context_lookup = context_lookup or state.context
        self._locks = {}
        self._last_failure_reasons = {}

    def pop_failure_reason(self, logical_id: str) -> str:
        return self._last_failure_reasons.pop(logical_id, "")

    def chunks(self, text):
        if not text:
            return []
        limit = min(self.config.chunk_chars, 4000)
        # Closing/reopening a fenced block can enlarge a split_markdown result.
        result = []
        for chunk in chunk_text(text, limit, self.config.max_chunks):
            result.extend(chunk[i:i + limit] for i in range(0, len(chunk), limit))
        return result

    async def _bytes(self, descriptor, cap, kind="file"):
        known_size = descriptor.get("oversize_bytes")
        if descriptor.get("oversize_exceeded") or (type(known_size) is int and known_size > cap):
            if type(known_size) is int and known_size > cap:
                raise _MediaOversizeError(f"WeChat {kind} exceeds upload limit ({known_size} > {cap} bytes)")
            raise _MediaOversizeError(f"WeChat {kind} exceeds upload limit (>{cap} bytes)")
        data = descriptor.get("data")
        if data is None and descriptor.get("url"):
            try:
                data = await self.client.download_public(descriptor["url"], cap)
            except Exception as exc:
                if "exceeds byte limit" in str(exc).lower():
                    raise _MediaOversizeError(f"WeChat {kind} exceeds upload limit (>{cap} bytes)") from None
                raise
        if isinstance(data, bytes) and len(data) > cap:
            raise _MediaOversizeError(f"WeChat {kind} exceeds upload limit ({len(data)} > {cap} bytes)")
        if not isinstance(data, bytes):
            raise ValueError("WeChat outgoing media is missing or invalid")
        return data

    async def send(self, user_id, text="", *, images=(), files=(), videos=(), purpose="proactive",
                   msg_id=None, logical_id=None):
        ok, _ = await self.send_messages(user_id, text, images=images, files=files, videos=videos,
                                         purpose=purpose, msg_id=msg_id, logical_id=logical_id)
        return ok

    async def send_messages(self, user_id, text="", *, images=(), files=(), videos=(), purpose="proactive",
                            msg_id=None, logical_id=None):
        if purpose not in {"reply", "proactive", "notification"}:
            raise ValueError("Invalid WeChat delivery purpose")
        if purpose == "reply" and not msg_id:
            raise ValueError("An immediate WeChat reply needs its input message ID")
        if self.state.cooldown_until > time.time():
            return False, []
        logical_id = logical_id or secrets.token_hex(16)
        parts = []
        for kind, descriptors, cap in (("video", videos, self.config.max_video_upload_bytes),
                                       ("image", images, self.config.max_image_bytes),
                                       ("file", files, self.config.max_file_bytes)):
            parts.extend((kind, (descriptor, cap), descriptor.get("filename") or f"media.{kind}")
                         for descriptor in descriptors)
        parts.extend(("text", chunk, "") for chunk in self.chunks(text))
        if not parts:
            return False, []
        sent_ids = []
        oversize_failures = []
        self._last_failure_reasons.pop(logical_id, None)
        async with self._locks.setdefault(user_id, asyncio.Lock()):
            context = self.context_lookup(user_id, msg_id if purpose == "reply" else None)
            if not context:
                logger.warning("WeChat delivery has no context for its recipient; not sent")
                return False, sent_ids
            for index, (kind, content, filename) in enumerate(parts):
                key = hashlib.sha256(json.dumps([logical_id, user_id, purpose, index, kind]).encode()).hexdigest()
                status = self.state.part_status(key)
                if status == "confirmed":
                    continue
                if status in {"sending", "unknown"}:
                    logger.warning("WeChat delivery outcome is uncertain; automatic resend suppressed")
                    return False, sent_ids
                try:
                    if kind == "text":
                        item = {"type": 1, "text_item": {"text": content}}
                    else:
                        descriptor, cap = content
                        data = await self._bytes(descriptor, cap, kind=kind)
                        item = await self.media.upload(data, user_id, kind, filename)
                except _MediaOversizeError as exc:
                    logger.warning("WeChat media skipped (oversize): %s", exc)
                    oversize_failures.append(str(exc))
                    continue
                except Exception as exc:
                    logger.warning("WeChat media preparation failed: %s", safe_error(exc))
                    return False, sent_ids
                message = {"from_user_id": "", "to_user_id": user_id,
                           "client_id": f"muse-wechat:{int(time.time() * 1000)}-{secrets.token_hex(4)}",
                           "message_type": 2, "message_state": 2,
                           "context_token": context, "item_list": [item]}
                # Reserve before the non-idempotent request. A crash leaves 'sending'.
                self.state.reserve_part(key)
                try:
                    response = await self.client.send_message(message)
                except (WeChatAPIError, SessionCoolingError) as exc:
                    self.state.finish_part(key, "retryable")
                    logger.warning("WeChat send refused/deferred: %s", safe_error(exc))
                    return False, sent_ids
                except Exception as exc:
                    self.state.finish_part(key, "unknown")
                    logger.warning("WeChat send outcome uncertain: %s", safe_error(exc))
                    return False, sent_ids
                self.state.finish_part(key, "confirmed")
                if isinstance(response, dict):
                    sent_mid = response.get("message_id")
                    if type(sent_mid) is int:
                        sent_mid = str(sent_mid)
                    if isinstance(sent_mid, str) and sent_mid:
                        sent_ids.append(sent_mid)
        if oversize_failures:
            self._last_failure_reasons[logical_id] = "; ".join(oversize_failures)
            return False, sent_ids
        return True, sent_ids


class _MediaOversizeError(ValueError):
    """Deterministic media limit violation; skip this item and deliver remaining parts."""
