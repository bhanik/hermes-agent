import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { captureAuthorizedBaileysFixture } from './fixture_capture.js';

function authorization(root, overrides = {}) {
  const authPath = path.join(root, 'capture-authorization.json');
  const now = Date.parse('2026-07-15T22:00:00.000Z');
  writeFileSync(authPath, JSON.stringify({
    enabled: true,
    capture_count: 1,
    expires_at: new Date(now + 60_000).toISOString(),
    expected_public_url: 'https://www.instagram.com/p/disposable-public-post/',
    output_dir: path.join(root, 'captures'),
    nonce: 'fixture-nonce-1234567890',
    max_capture_ms: 1_000,
    ...overrides,
  }), { mode: 0o600 });
  return { authPath, now };
}

test('one-shot capture preserves wrapper shape and emits private redaction audit', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root);
  const payload = {
    type: 'notify',
    messages: [{
      key: { remoteJid: '15555550123@s.whatsapp.net', id: 'private-message-id' },
      message: { extendedTextMessage: {
        text: 'https://www.instagram.com/p/disposable-public-post/ email person@example.com',
        contextInfo: { externalAdReply: {
          sourceUrl: 'https://www.instagram.com/p/disposable-public-post/?utm_source=private&token=secret',
          jpegThumbnail: Buffer.from('private-image-bytes'),
          mediaKey: 'do-not-retain',
        } },
      } },
    }],
  };

  const result = captureAuthorizedBaileysFixture({
    payload, authorizationPath: authPath, now, libraryVersion: '7.0.0-rc13',
  });

  assert.equal(result.captured, true);
  assert.equal(statSync(result.fixturePath).mode & 0o777, 0o600);
  assert.equal(statSync(result.auditPath).mode & 0o777, 0o600);
  const fixtureText = readFileSync(result.fixturePath, 'utf8');
  const fixture = JSON.parse(fixtureText);
  const audit = JSON.parse(readFileSync(result.auditPath, 'utf8'));
  assert.deepEqual(Object.keys(fixture.payload), ['type', 'messages']);
  assert.ok(fixture.payload.messages[0].message.extendedTextMessage.contextInfo.externalAdReply.jpegThumbnail.redacted_binary);
  assert.ok(!fixtureText.includes('15555550123'));
  assert.ok(!fixtureText.includes('person@example.com'));
  assert.ok(!fixtureText.includes('do-not-retain'));
  assert.ok(audit.hashed_identifiers >= 3);
  assert.equal(audit.binaries_replaced, 1);
  assert.equal(JSON.parse(readFileSync(authPath, 'utf8')).enabled, false);

  const replay = captureAuthorizedBaileysFixture({
    payload, authorizationPath: authPath, now: now + 1, libraryVersion: '7.0.0-rc13',
  });
  assert.deepEqual(replay, { captured: false, reason: 'disabled' });
});

test('nonmatching public URL does not consume authorization', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root);
  const result = captureAuthorizedBaileysFixture({
    payload: { type: 'notify', messages: [{ text: 'https://example.org/other' }] },
    authorizationPath: authPath,
    now,
  });

  assert.deepEqual(result, { captured: false, reason: 'expected_public_url_not_present' });
  assert.equal(JSON.parse(readFileSync(authPath, 'utf8')).enabled, true);
});

test('expired or overly permissive authorization is rejected', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root, {
    expires_at: '2026-07-15T23:00:00.000Z',
  });
  const result = captureAuthorizedBaileysFixture({
    payload: { url: 'https://www.instagram.com/p/disposable-public-post/' },
    authorizationPath: authPath,
    now,
  });

  assert.equal(result.reason, 'authorization_expired_or_unbounded');
});
