import { readFileSync } from 'fs';
import { fileURLToPath } from 'url';
import path from 'path';

import { extractBridgeEvent } from '../../scripts/whatsapp-bridge/bridge_helpers.js';

const fixturePath = process.argv[2];
if (!fixturePath) throw new Error('fixture path required');

const fixture = JSON.parse(readFileSync(fixturePath, 'utf8'));
const msg = fixture?.payload?.messages?.[0];
if (!msg) throw new Error('Baileys messages.upsert fixture is empty');

const here = path.dirname(fileURLToPath(import.meta.url));
const bridgeSource = readFileSync(path.join(here, '../../scripts/whatsapp-bridge/bridge.js'), 'utf8');
const dispatchPattern = /await\s+extractBridgeEvent\s*\(\s*\{[\s\S]*?msg,[\s\S]*?chatId,[\s\S]*?senderId,[\s\S]*?senderNumber,/m;
if (!dispatchPattern.test(bridgeSource)) {
  throw new Error('bridge.js no longer dispatches inbound Baileys messages through extractBridgeEvent');
}

const bridgeEvent = await extractBridgeEvent({
  msg,
  chatId: msg.key.remoteJid,
  senderId: msg.key.participant,
  senderNumber: '[SENDER_SHA256:fixture-redacted]',
  botIds: [],
  isGroup: false,
  downloadMedia: async () => { throw new Error('UC-209 forbids media download'); },
  cacheDirs: {},
});

process.stdout.write(JSON.stringify({
  fixture_metadata: fixture.fixture_metadata,
  bridge_js_dispatch_verified: true,
  bridge_event: bridgeEvent,
}));
