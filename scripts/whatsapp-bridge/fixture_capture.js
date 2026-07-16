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
const MAX_AUTHORIZED_URL_CHARS = 2_048;
const SECRET_KEY = /(?:access.?token|api.?key|authorization|cookie|credential|media.?key|password|session|signature|token|secret)/i;
const DISPLAY_NAME_KEY = /^pushName$/i;
const IDENTITY_KEY = /^(?:id|messageId|messageIdentifier|stanzaId|remoteJid|participant|sender|senderId|chatId|userId|lid|jid)$/i;
const OPAQUE_MEDIA_LOCATOR_KEY = /^(?:(?:thumbnail|media)?DirectPath|(?:thumbnail|media)(?:Url|URL))$/i;
const EMAIL = /\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/gi;
const WHATSAPP_ID = /\b\d{5,}@(s\.whatsapp\.net|g\.us|lid)\b/gi;
const PHONE = /(?<![\w])\+?\d(?:[\s().-]*\d){6,14}(?!\d)/g;
const URL_TEXT = /https?:\/\/[^\s)\]>"']+/gi;
const SECRET_QUERY_KEY = /^(?:access_token|api_key|auth|authorization|code|cookie|credential|key|password|session|signature|sig|secret|token|x-amz-.+|x-goog-.+)$/i;
const TRACKING_QUERY_KEY = /^(?:utm_.+|fbclid|gclid|igsh|igshid|mc_[ce]id)$/i;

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

function privateHost(host) {
  return !host
    || host === 'localhost'
    || host.endsWith('.local')
    || host.endsWith('.internal')
    || host === '::1'
    || /^(?:f[cd][0-9a-f]{2}:|fe[89ab][0-9a-f]:)/i.test(host)
    || /^(?:127\.|10\.|169\.254\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)/.test(host);
}

function parsePublicUrl(raw) {
  const parsed = new URL(String(raw));
  const host = parsed.hostname.toLowerCase().replace(/\.$/, '');
  if (!['http:', 'https:'].includes(parsed.protocol)
      || parsed.username
      || parsed.password
      || privateHost(host)) {
    throw new Error('URL is not public');
  }
  return { parsed, host };
}

function authorizedInstagramUrl(raw) {
  const exact = String(raw);
  if (!exact
      || exact.length > MAX_AUTHORIZED_URL_CHARS
      || /[\u0000-\u001f\u007f]/.test(exact)) {
    return null;
  }
  try {
    const { parsed, host } = parsePublicUrl(exact);
    if (parsed.protocol !== 'https:'
        || (host !== 'instagram.com' && !host.endsWith('.instagram.com'))) {
      return null;
    }
    for (const key of parsed.searchParams.keys()) {
      if (SECRET_QUERY_KEY.test(key)) return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

function canonicalizeAuthorizedUrl(exact) {
  const parsed = new URL(exact);
  let removedQueryParameters = 0;
  for (const key of Array.from(parsed.searchParams.keys())) {
    if (SECRET_QUERY_KEY.test(key) || TRACKING_QUERY_KEY.test(key)) {
      parsed.searchParams.delete(key);
      removedQueryParameters += 1;
    }
  }
  parsed.hash = '';
  return {
    canonicalUrl: parsed.toString(),
    removedQueryParameters,
  };
}

function redactOpaqueMediaLocator(raw, salt, audit) {
  const value = String(raw);
  let scheme = 'relative';
  let hostClassification = 'none';
  let safePath = value.split(/[?#]/, 1)[0];
  let queryParameterCountRemoved = 0;
  let queryPresent = value.includes('?');
  let fragmentRemoved = value.includes('#');
  try {
    const parsed = new URL(value);
    const host = parsed.hostname.toLowerCase().replace(/\.$/, '');
    scheme = parsed.protocol.replace(/:$/, '') || 'unknown';
    hostClassification = privateHost(host) ? 'private' : 'public';
    safePath = parsed.pathname;
    queryParameterCountRemoved = Array.from(parsed.searchParams.keys()).length;
    queryPresent = parsed.search.length > 0;
    fragmentRemoved = parsed.hash.length > 0;
  } catch {
    const query = value.split('?', 2)[1]?.split('#', 1)[0] || '';
    queryParameterCountRemoved = query ? Array.from(new URLSearchParams(query).keys()).length : 0;
  }
  audit.opaque_media_locators_redacted += 1;
  audit.opaque_media_query_parameters_removed += queryParameterCountRemoved;
  return {
    redacted_media_locator: true,
    present: value.length > 0,
    scheme,
    host_classification: hostClassification,
    safe_path_sha256: sha256(`${salt}\0${safePath}`),
    query_present: queryPresent,
    query_parameter_count_removed: queryParameterCountRemoved,
    fragment_removed: fragmentRemoved,
  };
}

function safeUrl(raw, audit) {
  try {
    const { parsed } = parsePublicUrl(raw);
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
  if (DISPLAY_NAME_KEY.test(key)) return hashLabel('DISPLAY_NAME', text, salt, audit);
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
    opaque_media_locators_redacted: 0,
    opaque_media_query_parameters_removed: 0,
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
        } else if (OPAQUE_MEDIA_LOCATOR_KEY.test(childKey) && typeof child === 'string') {
          result[childKey] = redactOpaqueMediaLocator(child, salt, audit);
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

function disableAuthorization(authorizationPath, authorization, now, reason) {
  atomicPrivateJson(authorizationPath, {
    ...authorization,
    enabled: false,
    disabled_at: new Date(now).toISOString(),
    disable_reason: reason,
  });
}

export function claimCaptureAuthorizationForProcess({ authorizationPath, now = Date.now() }) {
  if (!authorizationPath || !existsSync(authorizationPath)) {
    return { claimed: false, reason: 'authorization_missing' };
  }
  if ((statSync(authorizationPath).mode & 0o077) !== 0) {
    return { claimed: false, reason: 'authorization_permissions' };
  }
  let authorization;
  try {
    authorization = JSON.parse(readFileSync(authorizationPath, 'utf8'));
  } catch {
    return { claimed: false, reason: 'authorization_invalid' };
  }
  if (authorization.enabled !== true || Number(authorization.capture_count) !== 1) {
    return { claimed: false, reason: 'disabled' };
  }
  if (authorization.process_claimed === true) {
    disableAuthorization(authorizationPath, authorization, now, 'capture_process_restarted');
    return { claimed: false, reason: 'capture_process_restarted_disabled' };
  }
  const expiresAt = Date.parse(String(authorization.expires_at || ''));
  const expectedUrl = String(authorization.expected_public_url || '');
  if (!Number.isFinite(expiresAt) || now > expiresAt || expiresAt - now > 15 * 60 * 1_000) {
    disableAuthorization(authorizationPath, authorization, now, 'authorization_expired_or_unbounded');
    return { claimed: false, reason: 'authorization_expired_or_unbounded' };
  }
  if (!authorizedInstagramUrl(expectedUrl)) {
    disableAuthorization(authorizationPath, authorization, now, 'authorized_url_not_safe');
    return { claimed: false, reason: 'authorized_url_not_safe' };
  }
  if (authorization.explicit_user_authorization !== true) {
    disableAuthorization(authorizationPath, authorization, now, 'explicit_user_authorization_missing');
    return { claimed: false, reason: 'explicit_user_authorization_missing' };
  }
  const processInstanceId = randomBytes(32).toString('hex');
  atomicPrivateJson(authorizationPath, {
    ...authorization,
    process_claimed: true,
    process_claimed_at: new Date(now).toISOString(),
    process_instance_sha256: sha256(processInstanceId),
  });
  return { claimed: true, processInstanceId };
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
  processInstanceId = process.env.HERMES_BAILEYS_CAPTURE_INSTANCE || '',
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
    disableAuthorization(authorizationPath, authorization, now, 'authorization_expired_or_unbounded');
    return { captured: false, reason: 'authorization_expired_or_unbounded' };
  }
  if (!authorizedInstagramUrl(expectedUrl)) {
    disableAuthorization(authorizationPath, authorization, now, 'authorized_url_not_safe');
    return { captured: false, reason: 'authorized_url_not_safe' };
  }
  if (authorization.explicit_user_authorization !== true) {
    disableAuthorization(authorizationPath, authorization, now, 'explicit_user_authorization_missing');
    return { captured: false, reason: 'explicit_user_authorization_missing' };
  }
  if (authorization.process_claimed !== true
      || !processInstanceId
      || authorization.process_instance_sha256 !== sha256(processInstanceId)) {
    disableAuthorization(authorizationPath, authorization, now, 'capture_process_instance_mismatch');
    return { captured: false, reason: 'capture_process_instance_mismatch_disabled' };
  }
  if (!payloadContainsExpectedUrl(payload, expectedUrl)) {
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
  const { canonicalUrl, removedQueryParameters } = canonicalizeAuthorizedUrl(expectedUrl);
  audit.authorized_input_url_preserved = true;
  audit.authorized_input_url_sha256 = sha256(expectedUrl);
  audit.canonical_url_sha256 = sha256(canonicalUrl);
  audit.canonicalization_query_parameters_removed = removedQueryParameters;
  const stamp = new Date(now).toISOString().replace(/[-:.]/g, '').replace('Z', 'Z');
  const fixture = {
    fixture_metadata: {
      classification: 'captured_unapproved_production_shape',
      integration: 'whatsapp_baileys',
      library_version: String(libraryVersion).slice(0, 120),
      captured_at: new Date(now).toISOString(),
      authorized_input_url: expectedUrl,
      canonical_url: canonicalUrl,
      authorization_scope: 'explicit_user_exact_public_url',
      authorized_url_relationship: {
        canonical_derived_from_authorized_input: true,
        canonicalization: 'remove_tracking_and_secret_query_parameters_and_fragment',
        query_parameters_removed: removedQueryParameters,
      },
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
