import {
  chmodSync,
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import path from 'node:path';
import { createHash, randomBytes } from 'node:crypto';

const MAX_CAPTURE_MS = 5_000;
const MAX_NODES = 20_000;
const MAX_STRING_CHARS = 8_192;
const SECRET_KEY = /(?:access.?token|api.?key|authorization|cookie|credential|media.?key|password|session|signature|token|secret)/i;
const IDENTITY_KEY = /^(?:id|messageId|remoteJid|participant|sender|senderId|chatId|userId|lid|jid)$/i;
const EMAIL = /\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/gi;
const WHATSAPP_ID = /\b\d{5,}@(s\.whatsapp\.net|g\.us|lid)\b/gi;
const PHONE = /(?<![\w])\+?\d(?:[\s().-]*\d){6,14}(?!\d)/g;
const URL_TEXT = /https?:\/\/[^\s)\]>"']+/gi;
const SECRET_QUERY_KEY = /^(?:access_token|api_key|auth|authorization|code|cookie|credential|key|password|session|signature|sig|secret|token|x-amz-.+|x-goog-.+)$/i;
const TRACKING_QUERY_KEY = /^(?:utm_.+|fbclid|gclid|igshid|mc_[ce]id)$/i;

function sha256(value) {
  return createHash('sha256').update(value).digest('hex');
}

function atomicPrivateJson(filePath, value) {
  mkdirSync(path.dirname(filePath), { recursive: true, mode: 0o700 });
  chmodSync(path.dirname(filePath), 0o700);
  const temporary = `${filePath}.tmp-${process.pid}-${randomBytes(4).toString('hex')}`;
  const fd = openSync(temporary, 'wx', 0o600);
  try {
    writeFileSync(fd, `${JSON.stringify(value, null, 2)}\n`, { encoding: 'utf8' });
  } finally {
    try { closeSync(fd); } catch {}
    try { chmodSync(temporary, 0o600); } catch {}
  }
  renameSync(temporary, filePath);
  chmodSync(filePath, 0o600);
}

function hashLabel(kind, value, salt, audit) {
  audit.hashed_identifiers += 1;
  return `[${kind}_SHA256:${sha256(`${salt}\0${String(value)}`).slice(0, 20)}]`;
}

function safeUrl(raw, audit) {
  try {
    const parsed = new URL(String(raw));
    const host = parsed.hostname.toLowerCase().replace(/\.$/, '');
    if (!['http:', 'https:'].includes(parsed.protocol)
        || !host
        || parsed.username
        || parsed.password
        || host === 'localhost'
        || host.endsWith('.local')
        || host.endsWith('.internal')
        || host === '::1'
        || /^(?:f[cd][0-9a-f]{2}:|fe[89ab][0-9a-f]:)/i.test(host)
        || /^(?:127\.|10\.|169\.254\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)/.test(host)) {
      audit.private_urls_removed += 1;
      return '[REDACTED_PRIVATE_URL]';
    }
    for (const key of Array.from(parsed.searchParams.keys())) {
      if (SECRET_QUERY_KEY.test(key) || TRACKING_QUERY_KEY.test(key)) {
        parsed.searchParams.delete(key);
        audit.query_parameters_removed += 1;
      }
    }
    parsed.hash = '';
    return parsed.toString();
  } catch {
    audit.private_urls_removed += 1;
    return '[REDACTED_PRIVATE_URL]';
  }
}

function redactString(value, key, salt, audit) {
  let text = String(value)
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ')
    .slice(0, MAX_STRING_CHARS);
  if (IDENTITY_KEY.test(key)) return hashLabel('IDENTIFIER', text, salt, audit);
  text = text.replace(WHATSAPP_ID, match => hashLabel('JID', match, salt, audit));
  text = text.replace(EMAIL, match => hashLabel('EMAIL', match.toLowerCase(), salt, audit));
  text = text.replace(PHONE, match => hashLabel('PHONE', match, salt, audit));
  text = text.replace(URL_TEXT, match => safeUrl(match, audit));
  return text;
}

export function redactBaileysFixture(payload, { salt = 'fixture', deadlineMs = Date.now() + MAX_CAPTURE_MS } = {}) {
  const audit = {
    schema: 'hermes.fixture_redaction_audit.v1',
    hashed_identifiers: 0,
    secrets_removed: 0,
    binaries_replaced: 0,
    binary_bytes_removed: 0,
    private_urls_removed: 0,
    query_parameters_removed: 0,
    strings_truncated: 0,
    nodes_visited: 0,
  };
  const seen = new WeakSet();

  function visit(value, key = '') {
    audit.nodes_visited += 1;
    if (audit.nodes_visited > MAX_NODES || Date.now() > deadlineMs) {
      throw new Error('fixture redaction exceeded its bounded deadline');
    }
    if (value === null || typeof value === 'boolean' || typeof value === 'number') return value;
    if (typeof value === 'bigint') return String(value);
    if (typeof value === 'string') {
      if (value.length > MAX_STRING_CHARS) audit.strings_truncated += 1;
      return redactString(value, key, salt, audit);
    }
    if (Buffer.isBuffer(value) || value instanceof Uint8Array) {
      const bytes = Buffer.from(value);
      audit.binaries_replaced += 1;
      audit.binary_bytes_removed += bytes.length;
      return { redacted_binary: true, byte_length: bytes.length, sha256: sha256(bytes) };
    }
    if (Array.isArray(value)) return value.slice(0, 2_000).map(item => visit(item, key));
    if (typeof value === 'object') {
      if (seen.has(value)) return '[REDACTED_CYCLE]';
      seen.add(value);
      const result = {};
      for (const [childKey, child] of Object.entries(value).slice(0, 2_000)) {
        if (SECRET_KEY.test(childKey)) {
          result[childKey] = '[REDACTED_SECRET]';
          audit.secrets_removed += 1;
        } else {
          result[childKey] = visit(child, childKey);
        }
      }
      return result;
    }
    return `[REDACTED_${String(typeof value).toUpperCase()}]`;
  }

  return { payload: visit(payload), audit };
}

function payloadContainsExpectedUrl(value, expected, state = { nodes: 0 }) {
  state.nodes += 1;
  if (state.nodes > MAX_NODES) return false;
  if (typeof value === 'string') return value.includes(expected);
  if (Buffer.isBuffer(value) || value instanceof Uint8Array || value === null) return false;
  if (Array.isArray(value)) return value.some(item => payloadContainsExpectedUrl(item, expected, state));
  if (typeof value === 'object') {
    return Object.values(value).some(item => payloadContainsExpectedUrl(item, expected, state));
  }
  return false;
}

export function captureAuthorizedBaileysFixture({
  payload,
  authorizationPath,
  now = Date.now(),
  libraryVersion = 'unknown',
}) {
  if (!authorizationPath) return { captured: false, reason: 'disabled' };
  if (!existsSync(authorizationPath)) return { captured: false, reason: 'authorization_missing' };
  if ((statSync(authorizationPath).mode & 0o077) !== 0) {
    return { captured: false, reason: 'authorization_permissions' };
  }
  let authorization;
  try {
    authorization = JSON.parse(readFileSync(authorizationPath, 'utf8'));
  } catch {
    return { captured: false, reason: 'authorization_invalid' };
  }
  const expiresAt = Date.parse(String(authorization.expires_at || ''));
  const expectedUrl = String(authorization.expected_public_url || '');
  if (authorization.enabled !== true || Number(authorization.capture_count) !== 1) {
    return { captured: false, reason: 'disabled' };
  }
  if (!Number.isFinite(expiresAt) || now > expiresAt || expiresAt - now > 15 * 60 * 1_000) {
    return { captured: false, reason: 'authorization_expired_or_unbounded' };
  }
  if (!/^https:\/\//i.test(expectedUrl) || !payloadContainsExpectedUrl(payload, expectedUrl)) {
    return { captured: false, reason: 'expected_public_url_not_present' };
  }
  const rawOutputDir = String(authorization.output_dir || '').trim();
  if (!rawOutputDir) return { captured: false, reason: 'output_missing' };
  const outputDir = path.resolve(rawOutputDir);
  const nonce = String(authorization.nonce || '');
  if (!/^[a-zA-Z0-9_-]{16,128}$/.test(nonce)) {
    return { captured: false, reason: 'nonce_invalid' };
  }
  const deadlineMs = Date.now()
    + Math.min(MAX_CAPTURE_MS, Number(authorization.max_capture_ms) || MAX_CAPTURE_MS);
  const { payload: redacted, audit } = redactBaileysFixture(payload, {
    salt: nonce,
    deadlineMs,
  });
  const stamp = new Date(now).toISOString().replace(/[-:.]/g, '').replace('Z', 'Z');
  const fixture = {
    fixture_metadata: {
      classification: 'captured_unapproved_production_shape',
      integration: 'whatsapp_baileys',
      library_version: String(libraryVersion).slice(0, 120),
      captured_at: new Date(now).toISOString(),
      wrapper_shape_preserved: true,
      raw_media_persisted: false,
      authorization_nonce_sha256: sha256(nonce),
    },
    payload: redacted,
  };
  const base = `whatsapp-baileys-${stamp}-${sha256(JSON.stringify(redacted)).slice(0, 12)}`;
  const fixturePath = path.join(outputDir, `${base}.capture.json`);
  const auditPath = path.join(outputDir, `${base}.redaction-audit.json`);
  atomicPrivateJson(fixturePath, fixture);
  atomicPrivateJson(auditPath, { ...audit, fixture_sha256: sha256(readFileSync(fixturePath)) });
  atomicPrivateJson(authorizationPath, {
    ...authorization,
    enabled: false,
    captured_count: 1,
    captured_at: new Date(now).toISOString(),
    fixture_sha256: sha256(readFileSync(fixturePath)),
  });
  return { captured: true, fixturePath, auditPath };
}
