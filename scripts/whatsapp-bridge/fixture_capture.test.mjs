import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  captureAuthorizedBaileysFixture,
  claimCaptureAuthorizationForProcess,
  redactBaileysFixture,
} from './fixture_capture.js';

const AUTHORIZED_URL = 'https://www.instagram.com/p/disposable-public-post/?utm_source=ig_web_copy_link&igsh=MzRlODBiNWFlZA==';
const CANONICAL_URL = 'https://www.instagram.com/p/disposable-public-post/';

function authorization(root, overrides = {}) {
  const authPath = path.join(root, 'capture-authorization.json');
  const now = Date.parse('2026-07-15T22:00:00.000Z');
  writeFileSync(authPath, JSON.stringify({
    enabled: true,
    capture_count: 1,
    expires_at: new Date(now + 60_000).toISOString(),
    expected_public_url: AUTHORIZED_URL,
    output_dir: path.join(root, 'captures'),
    nonce: 'fixture-nonce-1234567890',
    max_capture_ms: 1_000,
    process_claimed: false,
    explicit_user_authorization: true,
    ...overrides,
  }), { mode: 0o600 });
  return { authPath, now };
}

function claim(authPath, now) {
  const result = claimCaptureAuthorizationForProcess({ authorizationPath: authPath, now });
  assert.equal(result.claimed, true);
  assert.match(result.processInstanceId, /^[a-f0-9]{64}$/);
  return result.processInstanceId;
}

test('one-shot capture preserves authorized URL and shape while removing private identity and media locators', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root);
  const processInstanceId = claim(authPath, now - 1);
  const payload = {
    type: 'notify',
    messages: [{
      key: {
        remoteJid: '15555550123@s.whatsapp.net',
        remoteJidAlt: '15555550123@lid',
        id: 'private-message-id',
        messageIdentifier: 'private-message-identifier',
      },
      messageTimestamp: { low: 1784160485, high: 0, unsigned: true },
      pushName: 'Private Display Name',
      message: { extendedTextMessage: {
        text: `${AUTHORIZED_URL} Extract the title and date. email person@example.com phone +1 555 555 0123`,
        thumbnailDirectPath: '/v/t62.7118/private.enc?ccb=11-4&oh=opaque-signature&oe=DEADBEEF&_nc_sid=private&arbitrary_token=secret',
        thumbnailHeight: 640,
        thumbnailWidth: 640,
        jpegThumbnail: Buffer.from('private-image-bytes'),
        contextInfo: {
          externalAdReply: {
            sourceUrl: `${AUTHORIZED_URL}&token=secret`,
            mediaUrl: 'https://cdn.example.org/private/file.jpg?sig=secret&token=secret',
            mediaKey: 'do-not-retain',
            cookie: 'private-cookie',
            credential: 'private-credential',
          },
          privateSource: 'http://127.0.0.1/private?token=secret',
        },
      } },
    }],
  };

  const result = captureAuthorizedBaileysFixture({
    payload,
    authorizationPath: authPath,
    now,
    libraryVersion: '7.0.0-rc13',
    processInstanceId,
  });

  assert.equal(result.captured, true);
  assert.equal(statSync(result.fixturePath).mode & 0o777, 0o600);
  assert.equal(statSync(result.auditPath).mode & 0o777, 0o600);
  const fixtureText = readFileSync(result.fixturePath, 'utf8');
  const fixture = JSON.parse(fixtureText);
  const audit = JSON.parse(readFileSync(result.auditPath, 'utf8'));
  const message = fixture.payload.messages[0];
  const extended = message.message.extendedTextMessage;

  assert.deepEqual(Object.keys(fixture.payload), ['type', 'messages']);
  assert.deepEqual(message.messageTimestamp, { low: 1784160485, high: 0, unsigned: true });
  assert.equal(extended.thumbnailHeight, 640);
  assert.equal(extended.thumbnailWidth, 640);
  assert.equal(fixture.fixture_metadata.authorized_input_url, AUTHORIZED_URL);
  assert.equal(fixture.fixture_metadata.canonical_url, CANONICAL_URL);
  assert.equal(
    fixture.fixture_metadata.authorized_url_relationship.canonical_derived_from_authorized_input,
    true,
  );
  assert.equal(fixture.fixture_metadata.authorized_url_relationship.query_parameters_removed, 2);
  assert.match(message.pushName, /^\[DISPLAY_NAME_SHA256:[a-f0-9]{20}\]$/);
  assert.equal(extended.thumbnailDirectPath.redacted_media_locator, true);
  assert.equal(extended.thumbnailDirectPath.scheme, 'relative');
  assert.equal(extended.thumbnailDirectPath.query_present, true);
  assert.equal(extended.thumbnailDirectPath.query_parameter_count_removed, 5);
  assert.match(extended.thumbnailDirectPath.safe_path_sha256, /^[a-f0-9]{64}$/);
  assert.equal(
    extended.contextInfo.externalAdReply.mediaUrl.redacted_media_locator,
    true,
  );
  assert.equal(extended.jpegThumbnail.redacted_binary, true);
  assert.equal(audit.authorized_input_url_preserved, true);
  assert.equal(audit.canonicalization_query_parameters_removed, 2);
  assert.equal(audit.binaries_replaced, 1);
  assert.equal(audit.opaque_media_locators_redacted, 2);
  assert.equal(audit.opaque_media_query_parameters_removed, 7);
  assert.ok(audit.hashed_identifiers >= 7);
  for (const forbidden of [
    'Private Display Name',
    '15555550123',
    'private-message-id',
    'private-message-identifier',
    'person@example.com',
    '+1 555 555 0123',
    'private-image-bytes',
    'do-not-retain',
    'private-cookie',
    'private-credential',
    'opaque-signature',
    'DEADBEEF',
    'arbitrary_token',
    '127.0.0.1',
  ]) {
    assert.ok(!fixtureText.includes(forbidden), `fixture retained forbidden value: ${forbidden}`);
  }
  assert.ok(!fixtureText.includes('"ccb"'));
  assert.ok(!fixtureText.includes('"oh"'));
  assert.ok(!fixtureText.includes('"oe"'));
  assert.ok(!fixtureText.includes('"_nc_sid"'));
  const disabled = JSON.parse(readFileSync(authPath, 'utf8'));
  assert.equal(disabled.enabled, false);
  assert.equal(disabled.captured_count, 1);

  const replay = captureAuthorizedBaileysFixture({
    payload,
    authorizationPath: authPath,
    now: now + 1,
    libraryVersion: '7.0.0-rc13',
    processInstanceId,
  });
  assert.deepEqual(replay, { captured: false, reason: 'disabled' });
});

test('pushName hashes are stable within a fixture and fixture-scoped across salts', () => {
  const payload = {
    messages: [
      { pushName: 'Private Display Name' },
      { nested: { pushName: 'Private Display Name' } },
    ],
  };
  const first = redactBaileysFixture(payload, { salt: 'fixture-salt-one' }).payload;
  const repeated = redactBaileysFixture(payload, { salt: 'fixture-salt-one' }).payload;
  const second = redactBaileysFixture(payload, { salt: 'fixture-salt-two' }).payload;

  assert.equal(first.messages[0].pushName, first.messages[1].nested.pushName);
  assert.equal(first.messages[0].pushName, repeated.messages[0].pushName);
  assert.notEqual(first.messages[0].pushName, second.messages[0].pushName);
  assert.ok(!JSON.stringify(first).includes('Private Display Name'));
  assert.match(first.messages[0].pushName, /^\[DISPLAY_NAME_SHA256:[a-f0-9]{20}\]$/);
});

test('nonmatching public URL does not consume claimed authorization', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root);
  const processInstanceId = claim(authPath, now - 1);
  const result = captureAuthorizedBaileysFixture({
    payload: { type: 'notify', messages: [{ text: 'https://example.org/other' }] },
    authorizationPath: authPath,
    now,
    processInstanceId,
  });

  assert.deepEqual(result, { captured: false, reason: 'expected_public_url_not_present' });
  const state = JSON.parse(readFileSync(authPath, 'utf8'));
  assert.equal(state.enabled, true);
  assert.equal(state.captured_count, undefined);
});

test('expired authorization captures nothing and auto-disables', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const expectedNow = Date.parse('2026-07-15T22:00:00.000Z');
  const { authPath, now } = authorization(root, {
    expires_at: new Date(expectedNow - 1).toISOString(),
  });
  const result = claimCaptureAuthorizationForProcess({ authorizationPath: authPath, now });

  assert.deepEqual(result, { claimed: false, reason: 'authorization_expired_or_unbounded' });
  const state = JSON.parse(readFileSync(authPath, 'utf8'));
  assert.equal(state.enabled, false);
  assert.equal(state.disable_reason, 'authorization_expired_or_unbounded');
});

test('overly permissive authorization auto-disables', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const expectedNow = Date.parse('2026-07-15T22:00:00.000Z');
  const { authPath, now } = authorization(root, {
    expires_at: new Date(expectedNow + 16 * 60_000).toISOString(),
  });
  const result = claimCaptureAuthorizationForProcess({ authorizationPath: authPath, now });

  assert.deepEqual(result, { claimed: false, reason: 'authorization_expired_or_unbounded' });
  assert.equal(JSON.parse(readFileSync(authPath, 'utf8')).enabled, false);
});

test('unsafe authorized URL auto-disables before capture', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root, {
    expected_public_url: 'https://www.instagram.com/p/post/?token=secret',
  });
  const result = claimCaptureAuthorizationForProcess({ authorizationPath: authPath, now });

  assert.deepEqual(result, { claimed: false, reason: 'authorized_url_not_safe' });
  assert.equal(JSON.parse(readFileSync(authPath, 'utf8')).enabled, false);
});

test('missing explicit user authorization auto-disables before capture', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root, {
    explicit_user_authorization: false,
  });
  const result = claimCaptureAuthorizationForProcess({ authorizationPath: authPath, now });

  assert.deepEqual(result, { claimed: false, reason: 'explicit_user_authorization_missing' });
  assert.equal(JSON.parse(readFileSync(authPath, 'utf8')).enabled, false);
});

test('second process claim disables authorization before bridge import', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root);
  claim(authPath, now - 1);
  const restarted = claimCaptureAuthorizationForProcess({ authorizationPath: authPath, now });

  assert.deepEqual(restarted, {
    claimed: false,
    reason: 'capture_process_restarted_disabled',
  });
  const state = JSON.parse(readFileSync(authPath, 'utf8'));
  assert.equal(state.enabled, false);
  assert.equal(state.disable_reason, 'capture_process_restarted');
  assert.equal(statSync(authPath).mode & 0o777, 0o600);
});

test('process instance mismatch disables authorization and captures nothing', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'hermes-fixture-'));
  const { authPath, now } = authorization(root);
  claim(authPath, now - 1);
  const result = captureAuthorizedBaileysFixture({
    payload: { text: AUTHORIZED_URL },
    authorizationPath: authPath,
    now,
    processInstanceId: 'different-process-instance',
  });

  assert.deepEqual(result, {
    captured: false,
    reason: 'capture_process_instance_mismatch_disabled',
  });
  const state = JSON.parse(readFileSync(authPath, 'utf8'));
  assert.equal(state.enabled, false);
  assert.equal(state.disable_reason, 'capture_process_instance_mismatch');
});
