import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'crypto';
import { mkdtempSync, readFileSync, statSync } from 'fs';
import { tmpdir } from 'os';
import path from 'path';

import { extractBridgeEvent, normalizeLinkPreview } from './bridge_helpers.js';

const png = Buffer.from(
  '89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de'
  + '0000000049454e44ae426082',
  'hex',
);

test('native WhatsApp preview is bounded, canonical and content-addressed', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'hermes-preview-'));
  const event = await extractBridgeEvent({
    msg: {
      key: { id: 'fixture-preview' },
      messageTimestamp: 1,
      message: {
        extendedTextMessage: {
          text: 'https://instagram.com/p/fixture/?utm_source=private',
          matchedText: 'https://instagram.com/p/fixture/?utm_source=private',
          contextInfo: {
            externalAdReply: {
              sourceUrl: 'https://instagram.com/p/fixture/?igshid=private',
              title: 'National Night Out',
              body: 'Tuesday, August 4, 2026, 5:00–7:00 PM',
              sourceApp: 'Instagram',
              thumbnail: png,
            },
          },
        },
      },
    },
    chatId: 'fixture-chat',
    senderId: 'fixture-sender',
    senderNumber: 'redacted',
    cacheDirs: { image: dir },
  });

  assert.equal(event.linkPreview.canonical_url, 'https://instagram.com/p/fixture/');
  assert.equal(event.linkPreview.external_ad_reply_title, 'National Night Out');
  assert.equal(event.linkPreview.description_is_preview_evidence, true);
  assert.equal(
    event.linkPreview.thumbnail_sha256,
    createHash('sha256').update(png).digest('hex'),
  );
  assert.deepEqual(readFileSync(event.linkPreview.thumbnail_path), png);
  assert.equal(statSync(event.linkPreview.thumbnail_path).mode & 0o077, 0);
  assert.equal('thumbnail' in event.linkPreview, false);
});

test('malformed and oversized thumbnails stay metadata-only', () => {
  for (const thumbnail of [Buffer.from('not an image'), Buffer.alloc(512 * 1024 + 1)]) {
    const preview = normalizeLinkPreview({
      matchedText: 'https://example.com/post',
      contextInfo: { externalAdReply: { thumbnail } },
    });
    assert.equal(preview.thumbnail_present, false);
    assert.equal(preview.thumbnail_path, '');
  }
});

test('URL-only matchedText has truthful provenance and no description evidence', () => {
  const preview = normalizeLinkPreview({
    text: 'https://instagram.com/p/sparse-fixture/',
    matchedText: 'https://instagram.com/p/sparse-fixture/',
    contextInfo: { externalAdReply: {} },
  });

  assert.equal(preview.canonical_url, 'https://instagram.com/p/sparse-fixture/');
  assert.equal(preview.provenance, 'whatsapp_baileys_matched_text');
  assert.equal(preview.description_is_preview_evidence, false);
  assert.equal(preview.external_ad_reply_title, '');
  assert.equal(preview.external_ad_reply_body, '');
});
