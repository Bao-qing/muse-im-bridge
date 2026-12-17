"""Telegram delivery. Native references are scoped to the chat, not global IDs."""
from __future__ import annotations

import asyncio
import re

from ...core.delivery import (
    DeliveryEnvelope,
    DeliveryReceipt,
    DeliveryResult,
    DeliveryStatus,
    ReactionEnvelope,
    reaction_as_delivery,
)
from .client import PHOTO_CAP, UPLOAD_CAP, TelegramAPIError
from .markdown import chunk_formatted, parse_markdown, utf16_len


_ID = re.compile(r"-?[1-9][0-9]{0,15}")
_MESSAGE_ID = re.compile(r"[1-9][0-9]{0,15}")

# Bot API only accepts this fixed set of native reactions. Both the bare and
# emoji-presentation forms (U+2764 / U+2764 U+FE0F) are accepted by Telegram,
# so variation selectors are ignored when comparing.
SUPPORTED_REACTIONS = frozenset(
    "❤ 👍 👎 🔥 🥰 👏 😁 🤔 🤯 😱 🤬 😢 🎉 🤩 🤮 💩 🙏 👌 🕊 🤡 🥱 🥴 😍 🐳 ❤️‍🔥 "
    "🌚 🌭 💯 🤣 ⚡ 🍌 🏆 💔 🤨 😐 🍓 🍾 💋 🖕 😈 😴 😭 🤓 👻 👨‍💻 👀 🎃 🙈 😇 😨 "
    "🤝 ✍ 🤗 🫡 🎅 🎄 ☃ 💅 🤪 🗿 🆒 💘 🙉 🦄 😘 💊 🙊 😎 👾 🤷‍♂ 🤷 🤷‍♀ 😡".split()
)


def _reaction_key(emoji: str) -> str:
    return emoji.replace("\ufe0f", "")


_SUPPORTED_KEYS = frozenset(_reaction_key(emoji) for emoji in SUPPORTED_REACTIONS)


def supports_native_reaction(reactions) -> bool:
    """True when every emoji can be applied through setMessageReaction."""
    return all(isinstance(emoji, str) and _reaction_key(emoji) in _SUPPORTED_KEYS
               for emoji in reactions)


def message_key(chat_id: int | str, message_id: int) -> str:
    return f"{chat_id}:{message_id}"


def _reply_id(candidate: str | None, chat_id: str) -> int | None:
    if isinstance(candidate, str):
        chat, _, number = candidate.partition(":")
        if chat == chat_id and _MESSAGE_ID.fullmatch(number):
            return int(number)
    return None


class TelegramSender:
    def __init__(self, config, client):
        self.config, self.client = config, client
        self._locks = {}
        self._uncertain = {}

    @staticmethod
    def _valid_target(kind, target):
        return (kind in ("private", "group") and isinstance(target, str) and _ID.fullmatch(target)
                and (kind == "group") == target.startswith("-"))

    async def _guarded(self, operation, envelope, send):
        target = (envelope.target_type, envelope.target_id)
        key = (operation, *target, envelope.delivery_id)
        async with self._locks.setdefault(target, asyncio.Lock()):
            if key in self._uncertain:
                return self._uncertain[key]
            self._uncertain[key] = DeliveryResult(DeliveryStatus.UNKNOWN, reason="Telegram delivery interrupted")
            result = await send()
            if result.status == DeliveryStatus.UNKNOWN:
                self._uncertain[key] = result
            else:
                self._uncertain.pop(key, None)
            return result

    async def deliver(self, envelope: DeliveryEnvelope) -> DeliveryResult:
        if not envelope.delivery_id or not self._valid_target(envelope.target_type, envelope.target_id):
            return DeliveryResult(DeliveryStatus.REJECTED, reason="Invalid Telegram delivery target or ID")
        return await self._guarded("message", envelope, lambda: self._deliver_locked(envelope))

    async def _set_native_reaction(
        self,
        envelope: ReactionEnvelope,
        message_id: int,
        reactions: tuple[str, ...],
        *,
        operation: str = "reaction",
    ) -> DeliveryResult:
        async def send():
            try:
                result = await self.client.call("setMessageReaction", {
                    "chat_id": int(envelope.target_id), "message_id": message_id,
                    "reaction": [{"type": "emoji", "emoji": emoji} for emoji in reactions],
                })
            except TelegramAPIError as exc:
                status = DeliveryStatus.REJECTED if exc.rejected else DeliveryStatus.UNKNOWN
                return DeliveryResult(status, reason=str(exc))
            if result is True:
                return DeliveryResult(DeliveryStatus.CONFIRMED)
            return DeliveryResult(DeliveryStatus.UNKNOWN, reason="Telegram reaction not confirmed")

        return await self._guarded(operation, envelope, send)

    async def deliver_reaction(self, envelope: ReactionEnvelope) -> DeliveryResult:
        ref = envelope.message_ref
        message_id = (_reply_id(ref[1], envelope.target_id)
                      if isinstance(ref, tuple) and len(ref) == 2 and ref[0] == "id" else None)
        reactions = envelope.reactions
        has_delta = bool(envelope.added or envelope.removed)
        if (not envelope.delivery_id or not self._valid_target(envelope.target_type, envelope.target_id)
                or not message_id or not isinstance(reactions, tuple)
                or (len(reactions) > 1 and not has_delta)
                or any(not isinstance(emoji, str) or not emoji.strip() for emoji in reactions)):
            return DeliveryResult(DeliveryStatus.REJECTED, reason="Invalid Telegram reaction target or state")
        if envelope.is_removal:
            # Only clear/update natively if a natively-supported reaction was removed
            # (or no removed list was specified). Unsupported removals are ignored.
            if envelope.removed and not any(supports_native_reaction((e,)) for e in envelope.removed):
                return DeliveryResult(DeliveryStatus.CONFIRMED)
            supported_remaining = [e for e in reactions if supports_native_reaction((e,))]
            native_target = (supported_remaining[-1],) if supported_remaining else ()
            return await self._set_native_reaction(envelope, message_id, native_target)
        if len(reactions) > 1:
            added_native = [e for e in envelope.added if supports_native_reaction((e,))]
            if added_native:
                return await self._set_native_reaction(envelope, message_id, (added_native[-1],))
            delivery = reaction_as_delivery(envelope, quote=self.config.reaction_quote)
            if delivery is None:
                return DeliveryResult(DeliveryStatus.CONFIRMED)
            return await self.deliver(delivery)
        if not supports_native_reaction(reactions):
            # Replacing a native reaction with an unsupported emoji clears the
            # old native reaction first so both don't remain visible.
            if any(supports_native_reaction((e,)) for e in envelope.removed):
                clear_result = await self._set_native_reaction(envelope, message_id, (), operation="reaction-clear")
                if clear_result.status == DeliveryStatus.UNKNOWN:
                    return clear_result
            delivery = reaction_as_delivery(envelope, quote=self.config.reaction_quote)
            if delivery is None:
                return DeliveryResult(DeliveryStatus.CONFIRMED)
            return await self.deliver(delivery)
        return await self._set_native_reaction(envelope, message_id, reactions)

    async def _deliver_locked(self, envelope):
        target = envelope.target_id
        ref = dict(envelope.quote.references).get("id") if envelope.quote else None
        # Routing IDs are not instructions to render a native quote.
        reply = _reply_id(ref, target)
        prefix = "" if reply else envelope.quote_fallback
        receipts = []

        def failure(reason, *, uncertain=False):
            status = (DeliveryStatus.UNKNOWN if uncertain else
                      DeliveryStatus.PARTIAL if receipts else DeliveryStatus.REJECTED)
            return DeliveryResult(status, receipts, reason)

        async def send(method, extra=None, files=None):
            params = {"chat_id": int(target), **(extra or {})}
            if reply and not receipts:
                params["reply_parameters"] = {"message_id": reply, "allow_sending_without_reply": True}
            try:
                try:
                    body = await self.client.call(method, params, files=files)
                except TelegramAPIError as exc:
                    if (("parse_mode" not in params and "entities" not in params)
                            or not exc.rejected or not exc.invalid_markdown):
                        raise
                    # Telegram explicitly refused this segment's formatting before sending it.
                    # Retry the same text without formatting; never replay other segments.
                    params.pop("parse_mode", None)
                    params.pop("entities", None)
                    body = await self.client.call(method, params, files=files)
            except TelegramAPIError as exc:
                return failure(str(exc), uncertain=not exc.rejected)
            mid = body.get("message_id") if isinstance(body, dict) else None
            chat = body.get("chat") if isinstance(body, dict) else None
            if type(mid) is not int or mid <= 0 or not isinstance(chat, dict) or chat.get("id") != int(target):
                return failure("Telegram delivery receipt not confirmed", uncertain=True)
            receipts.append(DeliveryReceipt(envelope.target_type, target, (("id", message_key(target, mid)),)))
            return None

        limit = max(1, min(4096, self.config.chunk_chars))
        count = max(1, self.config.max_chunks)
        if envelope.plain_text:
            chunks = chunk_formatted(prefix + envelope.text, [], limit, count)
        else:
            body_text, body_entities = parse_markdown(envelope.text)
            if prefix:
                shift = utf16_len(prefix)
                body_entities = [{**entity, "offset": entity["offset"] + shift} for entity in body_entities]
            chunks = chunk_formatted(prefix + body_text, body_entities, limit, count)
        for chunk_text, chunk_entities in chunks:
            extra = {"text": chunk_text}
            if chunk_entities:
                extra["entities"] = chunk_entities
            error = await send("sendMessage", extra)
            if error is not None:
                return error

        failures = []
        for label, field, method, media, cap in (
            ("image", "photo", "sendPhoto", envelope.images, min(PHOTO_CAP, self.config.max_image_bytes)),
            ("file", "document", "sendDocument", envelope.files, min(UPLOAD_CAP, self.config.max_file_bytes)),
            ("video", "video", "sendVideo", envelope.videos, min(UPLOAD_CAP, self.config.max_video_upload_bytes)),
        ):
            for descriptor in media:
                known_size = descriptor.get("oversize_bytes")
                if descriptor.get("oversize_exceeded") or (type(known_size) is int and known_size > cap):
                    if type(known_size) is int and known_size > cap:
                        failures.append(f"Telegram {label} exceeds upload limit ({known_size} > {cap} bytes)")
                    else:
                        failures.append(f"Telegram {label} exceeds upload limit (>{cap} bytes)")
                    continue
                data = descriptor.get("data")
                if (not isinstance(data, (bytes, bytearray)) or not data) and isinstance(descriptor.get("url"), str):
                    try:
                        data = await self.client.download_url(descriptor["url"], cap, label=label)
                    except (ValueError, TelegramAPIError) as exc:
                        failures.append(str(exc))
                        continue
                if isinstance(data, (bytes, bytearray)) and len(data) > cap:
                    failures.append(f"Telegram {label} exceeds upload limit ({len(data)} > {cap} bytes)")
                    continue
                if not isinstance(data, (bytes, bytearray)) or not data:
                    failures.append(f"Telegram {label} preparation failed (file bytes required)")
                    continue
                name = descriptor.get("filename")
                if not isinstance(name, str) or not name.strip():
                    name = {"image": "image.jpg", "file": "file.bin", "video": "video.mp4"}[label]
                error = await send(method, files={field: (name, bytes(data))})
                if error is not None:
                    if error.status == DeliveryStatus.UNKNOWN:
                        return error
                    failures.append(error.reason or f"Telegram {label} rejected")
        if failures:
            return failure("; ".join(failures))
        if not receipts:
            return failure("Empty Telegram delivery")
        return DeliveryResult(DeliveryStatus.CONFIRMED, receipts)
