import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync } from 'fs';
import { tmpdir } from 'os';
import path from 'path';
import { extractBridgeEvent } from './bridge_helpers.js';

function png1x1() {
  return Buffer.from('89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000049454e44ae426082', 'hex');
}

function baileysMessage(id, message) {
  return {
    key: { id, remoteJid: 'fixture@s.whatsapp.net', fromMe: false },
    message,
    pushName: 'Fixture',
    messageTimestamp: 1,
  };
}

test('forwarded Baileys externalAdReply retains visible text and rich preview separately', async () => {
  const cache = mkdtempSync(path.join(tmpdir(), 'ownership-preview-'));
  const visible = 'https://instagram.com/p/fixture/';
  const event = await extractBridgeEvent({
    msg: baileysMessage('forwarded-fixture', {
      extendedTextMessage: {
        text: visible,
        matchedText: visible,
        contextInfo: {
          isForwarded: true,
          forwardingScore: 2,
          externalAdReply: {
            sourceUrl: visible,
            title: 'Bay Area Indo-Chinese and Nepali cuisine',
            body: 'A local food recommendation roundup',
            sourceType: 'social',
            sourceApp: 'Instagram',
            mediaType: 1,
            thumbnail: png1x1(),
          },
        },
      },
    }),
    chatId: 'fixture-chat', senderId: 'fixture-sender', senderNumber: 'redacted',
    cacheDirs: { image: cache },
  });
  assert.equal(event.body, visible);
  assert.equal(event.linkPreview.title, 'Bay Area Indo-Chinese and Nepali cuisine');
  assert.equal(event.linkPreview.description, 'A local food recommendation roundup');
  assert.equal(event.linkPreview.thumbnail_present, true);
});

test('non-forwarded Baileys instruction remains distinct from preview evidence', async () => {
  const visible = 'https://instagram.com/p/fixture/ Check every restaurant and save the vegetarian ones.';
  const event = await extractBridgeEvent({
    msg: baileysMessage('instruction-fixture', {
      extendedTextMessage: {
        text: visible,
        matchedText: 'https://instagram.com/p/fixture/',
        contextInfo: {
          externalAdReply: {
            sourceUrl: 'https://instagram.com/p/fixture/',
            title: 'Restaurant carousel',
            body: 'Preview evidence only',
            sourceApp: 'Instagram',
          },
        },
      },
    }),
    chatId: 'fixture-chat', senderId: 'fixture-sender', senderNumber: 'redacted',
  });
  assert.equal(event.body, visible);
  assert.equal(event.linkPreview.title, 'Restaurant carousel');
  assert.equal(event.linkPreview.description, 'Preview evidence only');
});
