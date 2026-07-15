from __future__ import annotations

import hashlib

import pytest

from gateway.config import PlatformConfig
from gateway.social_source import normalize_social_source
from plugins.platforms.whatsapp.adapter import WhatsAppAdapter


_PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000049454e44ae426082"
)


@pytest.mark.asyncio
async def test_adapter_preserves_only_bounded_provenanced_preview(
    tmp_path, monkeypatch
):
    adapter = WhatsAppAdapter(
        PlatformConfig(
            enabled=True, extra={"session_name": "test", "allow_from": ["*"]}
        )
    )
    monkeypatch.setattr(
        "plugins.platforms.whatsapp.adapter._is_allowed_bridge_path",
        lambda value: str(value).startswith(str(tmp_path)),
    )
    digest = hashlib.sha256(_PNG_1X1).hexdigest()
    thumbnail = tmp_path / f"preview_{digest}.png"
    thumbnail.write_bytes(_PNG_1X1)

    event = await adapter._build_message_event({
        "body": "https://instagram.com/p/fixture/ add this to my calendar",
        "messageId": "fixture-preview",
        "chatId": "fixture-chat",
        "senderId": "fixture-sender",
        "isGroup": False,
        "linkPreview": {
            "canonical_url": "https://instagram.com/p/fixture/",
            "matched_text": "https://instagram.com/p/fixture/",
            "title": "National Night Out",
            "description": "Tuesday, August 4, 2026, 5:00–7:00 PM",
            "external_ad_reply_title": "National Night Out",
            "external_ad_reply_body": "Tuesday, August 4, 2026, 5:00–7:00 PM",
            "external_ad_reply_source_url": "https://instagram.com/p/fixture/",
            "provenance": "whatsapp_baileys_external_ad_reply",
            "captured_at": "2026-07-15T00:00:00.000Z",
            "thumbnail_present": True,
            "thumbnail_path": str(thumbnail),
            "thumbnail_sha256": digest,
            "thumbnail": _PNG_1X1,
        },
    })

    preview = event.metadata["link_preview"]
    assert preview["matched_text"] == "https://instagram.com/p/fixture/"
    assert preview["external_ad_reply_title"] == "National Night Out"
    assert preview["description_is_preview_evidence"] is True
    assert preview["thumbnail_path"] == str(thumbnail)
    assert preview["thumbnail_sha256"] == digest
    assert "thumbnail" not in preview
    assert all(not isinstance(value, bytes) for value in preview.values())
    normalized = normalize_social_source(event)
    assert (
        normalized.native_preview["provenance"] == "whatsapp_baileys_external_ad_reply"
    )
    assert normalized.native_preview["captured_at"] == "2026-07-15T00:00:00+00:00"
    native_evidence = next(
        item for item in normalized.provenance if item["kind"] == "native_preview"
    )
    assert native_evidence["source"] == "whatsapp_baileys_external_ad_reply"
    assert native_evidence["captured_at"] == "2026-07-15T00:00:00+00:00"
    assert normalized.received_at == "2026-07-15T00:00:00+00:00"


@pytest.mark.asyncio
async def test_adapter_rejects_unverified_or_oversized_thumbnail(tmp_path, monkeypatch):
    adapter = WhatsAppAdapter(
        PlatformConfig(
            enabled=True, extra={"session_name": "test", "allow_from": ["*"]}
        )
    )
    monkeypatch.setattr(
        "plugins.platforms.whatsapp.adapter._is_allowed_bridge_path",
        lambda value: str(value).startswith(str(tmp_path)),
    )
    thumbnail = tmp_path / "preview_invalid.png"
    thumbnail.write_bytes(b"x" * (512 * 1024 + 1))
    event = await adapter._build_message_event({
        "body": "https://example.com/post",
        "messageId": "fixture-invalid-preview",
        "chatId": "fixture-chat",
        "senderId": "fixture-sender",
        "isGroup": False,
        "linkPreview": {
            "canonical_url": "https://example.com/post",
            "thumbnail_present": True,
            "thumbnail_path": str(thumbnail),
            "thumbnail_sha256": "a" * 64,
        },
    })

    preview = event.metadata["link_preview"]
    assert preview["thumbnail_present"] is False
    assert "thumbnail_path" not in preview
    assert "thumbnail_sha256" not in preview
