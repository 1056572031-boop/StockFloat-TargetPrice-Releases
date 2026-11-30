import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import worker, { ADMIN_AUTH_CLIENT_LIMIT, ADMIN_AUTH_GLOBAL_LIMIT, ADMIN_AUTH_TOKEN_MAX_LENGTH } from '../src/index.mjs';

const TOKEN = 'synthetic-admin-token-' + 'a'.repeat(48);
const WRONG = 'synthetic-wrong-token-' + 'b'.repeat(48);
const SCHEMA = readFileSync(new URL('../schema.sql', import.meta.url), 'utf8');

// Node's Web Crypto does not expose the Workers-only primitive; emulate the
// documented Cloudflare API locally so tests exercise the production branch.
if (typeof globalThis.crypto.subtle.timingSafeEqual !== 'function') {
  globalThis.crypto.subtle.timingSafeEqual = (left, right) => {
    if (left.byteLength !== right.byteLength) return false;
    const a = new Uint8Array(left);
    const b = new Uint8Array(right);
    let difference = 0;
    for (let index = 0; index < a.length; index++) difference |= a[index] ^ b[index];
    return difference === 0;
  };
}

function database() {
  const db = new DatabaseSync(':memory:');
  db.exec(SCHEMA);
  return {
    native: db,
    prepare(sql) {
      return { bind(...params) {
        return {
          async first() { return db.prepare(sql).get(...params) ?? null; },
          async run() {
            const result = db.prepare(sql).run(...params);
            return { success: true, meta: { changes: result.changes } };
          },
        };
      } };
    },
    async batch(statements) {
      db.exec('PRAGMA foreign_keys = ON');
      db.exec('BEGIN');
      try {
        const results = [];
        for (const statement of statements) results.push(await statement.run());
        db.exec('COMMIT');
        return results;
      } catch (error) {
        db.exec('ROLLBACK');
        throw error;
      }
    },
  };
}

function environment(overrides = {}) {
  return { FEEDBACK_ADMIN_DELETE_TOKEN: TOKEN, DB: database(), ...overrides };
}

function authRequest(token = TOKEN, ip = '203.0.113.10') {
  return new Request('https://receiver.example/v1/admin/auth', {
    method: 'GET',
    headers: {
      Authorization: `Bearer ${token}`,
      'CF-Connecting-IP': ip,
    },
  });
}

async function withTimingSpy(action) {
  const original = globalThis.crypto.subtle.timingSafeEqual;
  let calls = 0;
  globalThis.crypto.subtle.timingSafeEqual = (left, right) => {
    calls++;
    assert.equal(left.byteLength, right.byteLength);
    let difference = 0;
    const a = new Uint8Array(left);
    const b = new Uint8Array(right);
    for (let index = 0; index < a.length; index++) difference |= a[index] ^ b[index];
    return difference === 0;
  };
  try { return { result: await action(), calls }; }
  finally {
    if (original === undefined) delete globalThis.crypto.subtle.timingSafeEqual;
    else globalThis.crypto.subtle.timingSafeEqual = original;
  }
}

test('admin authentication uses constant-time comparison, not source IP trust, and never exposes either credential', async () => {
  const env = environment();
  try {
    const observed = await withTimingSpy(async () => {
      const accepted = await worker.fetch(authRequest(TOKEN), env);
      const denied = await worker.fetch(authRequest(WRONG), env);
      const ipOnly = await worker.fetch(new Request('https://receiver.example/v1/admin/auth', {
        headers: { 'CF-Connecting-IP': '127.0.0.1' },
      }), env);
      return { accepted, denied, ipOnly };
    });
    assert.equal(observed.result.accepted.status, 200);
    assert.equal(observed.result.denied.status, 401);
    assert.equal(observed.result.ipOnly.status, 401);
    assert.ok(observed.calls >= 3);
    for (const response of [observed.result.accepted, observed.result.denied, observed.result.ipOnly]) {
      const body = await response.text();
      assert.ok(!body.includes(TOKEN));
      assert.ok(!body.includes(WRONG));
    }
  } finally { env.DB.native.close(); }
});

test('missing authentication prerequisites fail closed with 503 and do not touch feedback cases', async () => {
  const env = environment({ DB: undefined });
  const response = await worker.fetch(authRequest(), env);
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { error: 'admin_auth_unavailable' });

  const noToken = environment({ FEEDBACK_ADMIN_DELETE_TOKEN: '' });
  const shortToken = environment({ FEEDBACK_ADMIN_DELETE_TOKEN: 'a'.repeat(31) });
  try {
    for (const candidate of [noToken, shortToken]) {
      const missingToken = await worker.fetch(authRequest(), candidate);
      assert.equal(missingToken.status, 503);
      assert.deepEqual(await missingToken.json(), { error: 'admin_auth_unavailable' });
      assert.equal(candidate.DB.native.prepare('SELECT COUNT(*) AS n FROM cases').get().n, 0);
    }
  } finally {
    noToken.DB.native.close();
    shortToken.DB.native.close();
    env.DB?.native.close();
  }
});

test('wrong credentials are limited at the client boundary, and a correct retry stays blocked after exhaustion', async () => {
  const env = environment();
  try {
    for (let attempt = 0; attempt < ADMIN_AUTH_CLIENT_LIMIT; attempt++) {
      const response = await worker.fetch(authRequest(WRONG), env);
      assert.equal(response.status, 401, `failed attempt ${attempt + 1}`);
    }
    const limited = await worker.fetch(authRequest(WRONG), env);
    assert.equal(limited.status, 429);
    assert.equal((await limited.json()).error, 'admin_auth_rate_limited');
    assert.ok(Number(limited.headers.get('Retry-After')) > 0);

    const observed = await withTimingSpy(() => worker.fetch(authRequest(TOKEN), env));
    assert.equal(observed.result.status, 429);
    assert.equal((await observed.result.json()).error, 'admin_auth_rate_limited');
    assert.equal(observed.calls, 0, 'rate limiting must precede credential comparison');
    assert.equal(env.DB.native.prepare('SELECT COUNT(*) AS n FROM cases').get().n, 0);
    assert.equal(env.DB.native.prepare("SELECT requests AS n FROM budget WHERE day LIKE '%:admin-auth:%'").get().n, ADMIN_AUTH_CLIENT_LIMIT);
  } finally { env.DB.native.close(); }
});

test('admin authentication rejects a multibyte token that differs only after the old comparison prefix', async () => {
  const expected = 'é'.repeat(2100) + 'a';
  const differentTail = 'é'.repeat(2100) + 'b';
  const env = environment({ FEEDBACK_ADMIN_DELETE_TOKEN: expected });
  try {
    const response = await worker.fetch(authRequest(differentTail), env);
    assert.notEqual(response.status, 200);
  } finally { env.DB.native.close(); }
});

test('UTF-8 byte limit accepts its boundary and rejects over-limit credentials', async () => {
  const boundary = 'é'.repeat(ADMIN_AUTH_TOKEN_MAX_LENGTH / 2);
  const env = environment({ FEEDBACK_ADMIN_DELETE_TOKEN: boundary });
  const oversized = environment({ FEEDBACK_ADMIN_DELETE_TOKEN: boundary + 'é' });
  try {
    assert.equal((await worker.fetch(authRequest(boundary), env)).status, 200);
    assert.equal((await worker.fetch(authRequest(boundary.slice(0, -1) + 'à'), env)).status, 401);
    assert.equal((await worker.fetch(authRequest(boundary + 'é'), env)).status, 401);
    assert.equal((await worker.fetch(authRequest(boundary + 'é'), oversized)).status, 503);
  } finally { env.DB.native.close(); oversized.DB.native.close(); }
});

test('global exhaustion blocks correct credentials before comparing and preserves feedback records', async () => {
  const env = environment();
  try {
    const day = new Date().toISOString().slice(0, 10);
    env.DB.native.prepare('INSERT INTO budget VALUES (?, ?)').run(day + ':admin-auth-global', ADMIN_AUTH_GLOBAL_LIMIT);
    env.DB.native.prepare('INSERT INTO cases VALUES (?, ?, ?, ?, ?, ?)')
      .run('a'.repeat(32), 'b'.repeat(64), 'received', 0, '', 'receipt');
    const before = env.DB.native.prepare('SELECT * FROM cases').all();
    const observed = await withTimingSpy(() => worker.fetch(authRequest(TOKEN), env));
    assert.equal(observed.result.status, 429);
    assert.equal(observed.calls, 0);
    assert.deepEqual(env.DB.native.prepare('SELECT * FROM cases').all(), before);
  } finally { env.DB.native.close(); }
});

test('rate-limit storage failures fail closed without reading or writing feedback cases', async () => {
  const env = environment({
    DB: {
      prepare() { throw new Error('synthetic D1 failure'); },
      async batch() { throw new Error('synthetic D1 failure'); },
    },
  });
  const response = await worker.fetch(authRequest(WRONG), env);
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { error: 'admin_auth_unavailable' });
});
