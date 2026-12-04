import test from 'node:test';
import assert from 'node:assert/strict';
import { promises as fs } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const secret = 'SYNTHETIC-SECRET-DO-NOT-LOG';

test('reused receipt directory is rejected before deployment and old evidence remains intact', async () => {
  const { reserveReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-receipt-test-'));
  try {
    const path = join(directory, 'deployment-receipt.json');
    await fs.writeFile(path, 'old success');
    await assert.rejects(() => reserveReceipt(directory));
    assert.equal(await fs.readFile(path, 'utf8'), 'old success');
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('authentication proof requires a fresh deployment identity and a successful authenticated probe', async () => {
  const { verifyLiveDeployment } = await import('../deploy-pages.mjs');
  const token = secret.repeat(2);
  const good = { id: 'new', environment: 'production', url: 'https://new.feedback.pages.dev' };
  const fetcher = async (url, options) => {
    assert.equal(url, 'https://new.feedback.pages.dev/v1/admin/auth');
    assert.equal(options.method, 'GET');
    assert.equal(options.redirect, 'error');
    assert.equal(options.headers.Authorization, `Bearer ${token}`);
    return new Response(JSON.stringify({ authenticated: true, probe: 'admin-delete-v1' }), { status: 200 });
  };
  assert.deepEqual(await verifyLiveDeployment(good, 'old', token, fetcher), {
    deployment_id: 'new', deployment_domain: 'new.feedback.pages.dev', authentication: 'verified',
  });
  for (const [deployment, key, fetch] of [[good, '', fetcher], [{ ...good, id: 'old' }, token, fetcher],
    [good, token, async () => new Response('', { status: 401 })],
    [good, token, async () => { throw new Error(token); }]]) {
    await assert.rejects(() => verifyLiveDeployment(deployment, 'old', key, fetch), error => !String(error).includes(token));
  }
});
const project = (branch = 'main', type = 'secret_text') => ({ name: 'feedback', subdomain: 'feedback.pages.dev',
  production_branch: branch, canonical_deployment: { id: 'old-deployment', environment: 'production' },
  deployment_configs: { production: { env_vars: { FEEDBACK_ADMIN_DELETE_TOKEN: { type, value: secret } } } } });

const newProject = () => ({ ...project(), canonical_deployment: { id: 'new-deployment', environment: 'production', url: 'https://new.feedback.pages.dev' } });

function harness(responses) {
  const calls = [];
  const receipts = [];
  let receipt;
  const dependencies = {
    cloudflare: async (path, method = 'GET', data) => {
      calls.push(method);
      if (method === 'GET') {
        const value = responses.shift();
        if (value instanceof Error) throw value;
        return value;
      }
      assert.equal(data.deployment_configs.production.env_vars.GITHUB_PRIVATE_KEY_PKCS8.value, secret);
    },
    deploy: async () => { calls.push('deploy'); return 'Success! https://new.feedback.pages.dev'; },
    writeReceipt: async value => { receipts.push(value); receipt = value; },
    fetcher: async () => new Response(JSON.stringify({ authenticated: true, probe: 'admin-delete-v1' })),
  };
  const options = { config: { name: 'feedback', compatibility_date: '2026-01-01',
    d1_databases: [{ database_id: 'db' }] }, pages: { vars: {}, pages_build_output_dir: '/synthetic' },
    key: secret, adminToken: secret.repeat(2), enabled: false, buildManifest: {} };
  return { calls, receipts, dependencies, options, getReceipt: () => receipt };
}

test('failure leaves reserved receipt explicitly non-successful', async () => {
  const { reserveReceipt, runDeployment } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-receipt-test-'));
  try {
    const path = await reserveReceipt(directory);
    const h = harness([project()]);
    h.dependencies.deploy = async () => { throw new Error(secret); };
    await assert.rejects(() => runDeployment(h.options, h.dependencies));
    assert.equal(JSON.parse(await fs.readFile(path, 'utf8')).status, 'in_progress');
    await assert.rejects(() => reserveReceipt(directory));
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('deployment fails closed on absent key, stale version and probe failure', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  for (const scenario of ['missing', 'old', 'wrong', 'network', 'different-command']) {
    const h = harness([project(), scenario === 'old' ? project() : newProject()]);
    if (scenario === 'missing') h.options.adminToken = '';
    if (scenario === 'different-command') h.dependencies.deploy = async () => 'Success! https://other.feedback.pages.dev';
    if (scenario === 'wrong') h.dependencies.fetcher = async () => new Response('', { status: 401 });
    if (scenario === 'network') h.dependencies.fetcher = async () => { throw new Error(secret); };
    await assert.rejects(() => runDeployment(h.options, h.dependencies), error => !String(error).includes(secret));
    if (scenario === 'missing') assert.equal(h.getReceipt(), undefined);
    else assert.ok(['deployment_command_completed', 'deployment_confirmed'].includes(h.getReceipt().stage));
  }
});

test('deployment preflight rejects unavailable secret metadata or wrong production branch before writes', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  for (const initial of [project('main', 'plain_text'), project('other'), {}, new Error(secret)]) {
    const h = harness([initial]);
    await assert.rejects(() => runDeployment(h.options, h.dependencies), error => {
      assert.ok(!String(error).includes(secret));
      return true;
    });
    assert.deepEqual(h.calls, ['GET']);
  }
});

test('deployment verifies the new canonical deployment without claiming exact command binding', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  const h = harness([project(), newProject()]);
  await runDeployment(h.options, h.dependencies);
  assert.deepEqual(h.calls, ['GET', 'PATCH', 'deploy', 'GET']);
  const receipt = h.getReceipt();
  assert.equal(receipt.admin_delete_token.project_metadata, 'present');
  assert.equal(receipt.admin_delete_token.authentication, 'verified');
  assert.equal(receipt.admin_delete_token.deployment_binding, 'canonical_deployment_readback');
  assert.equal(receipt.deployment_id_binding, 'command_url_and_canonical_readback');
  assert.equal(receipt.deployment_id, 'new-deployment');
  assert.equal(receipt.enabled, undefined);
  assert.equal(receipt.requested_enabled, false);
  assert.ok(!JSON.stringify(receipt).includes(secret));
});

test('deployment readback failure reports deployment already occurred without leaking errors or emitting receipt', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  for (const after of [project('main', 'plain_text'), project('other'), new Error(secret)]) {
    const h = harness([project(), after]);
    await assert.rejects(() => runDeployment(h.options, h.dependencies), error => {
      assert.match(error.message, /already deployed/i);
      assert.ok(!String(error).includes(secret));
      return true;
    });
    assert.deepEqual(h.calls, ['GET', 'PATCH', 'deploy', 'GET']);
    assert.equal(h.getReceipt().stage, 'deployment_command_completed');
  }
});

test('write and deploy failures are sanitized and distinguish uncertain outcomes', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  for (const phase of ['PATCH', 'deploy', 'receipt']) {
    const h = harness([project(), newProject()]);
    if (phase === 'PATCH') {
      const cloudflare = h.dependencies.cloudflare;
      h.dependencies.cloudflare = async (...args) => {
        if (args[1] === 'PATCH') { h.calls.push('PATCH'); throw new Error(secret); }
        return cloudflare(...args);
      };
    } else {
      h.dependencies[phase === 'deploy' ? 'deploy' : 'writeReceipt'] = async () => {
        h.calls.push(phase); throw new Error(secret);
      };
    }
    await assert.rejects(() => runDeployment(h.options, h.dependencies), error => {
      assert.ok(!String(error).includes(secret));
      assert.match(error.message, phase === 'receipt' ? /preflight|receipt/i : /outcome is unknown/i);
      return true;
    });
    assert.deepEqual(h.calls, phase === 'PATCH' ? ['GET', 'PATCH']
      : phase === 'deploy' ? ['GET', 'PATCH', 'deploy'] : ['GET', 'receipt']);
  }
});

test('deployment records each durable stage and the confirmed deployment domain', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  const h = harness([project(), newProject()]);
  await runDeployment(h.options, h.dependencies);
  assert.deepEqual(h.receipts.map(value => value.stage), [
    'preflight_verified', 'project_updated', 'deployment_command_completed',
    'deployment_confirmed', 'authentication_verified', 'completed',
  ]);
  assert.equal(h.getReceipt().deployment_id, 'new-deployment');
  assert.equal(h.getReceipt().deployment_domain, 'new.feedback.pages.dev');
  assert.equal(h.getReceipt().status, 'completed');
});

test('forged canonical deployment domains are rejected before sending the admin token', async () => {
  const { runDeployment } = await import('../deploy-pages.mjs');
  const h = harness([project(), { ...newProject(), canonical_deployment: {
    id: 'new-deployment', environment: 'production', url: 'https://new.attacker.pages.dev',
  } }]);
  let tokenSent = false;
  h.dependencies.fetcher = async () => { tokenSent = true; return new Response('{}', { status: 200 }); };
  await assert.rejects(() => runDeployment(h.options, h.dependencies), error => !String(error).includes(secret));
  assert.equal(tokenSent, false);
});

test('read-only resume completes a deployment after post-deploy readback loses the network', async () => {
  const { reserveReceipt, resumeDeployment, runDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-resume-test-'));
  try {
    const receiptPath = await reserveReceipt(directory);
    const h = harness([project(), newProject()]);
    h.dependencies.fetcher = async () => { throw new Error(secret); };
    await assert.rejects(() => runDeployment(h.options, {
      ...h.dependencies, writeReceipt: value => writeReceipt(receiptPath, value),
    }), error => !String(error).includes(secret));
    const interrupted = JSON.parse(await fs.readFile(receiptPath, 'utf8'));
    assert.equal(interrupted.stage, 'deployment_confirmed');
    assert.equal(interrupted.deployment_id, 'new-deployment');
    const resumed = await resumeDeployment(receiptPath, {
      cloudflare: async () => newProject(),
      fetcher: async (url, options) => {
        assert.equal(url, 'https://new.feedback.pages.dev/v1/admin/auth');
        assert.equal(options.headers.Authorization, `Bearer ${h.options.adminToken}`);
        return new Response(JSON.stringify({ authenticated: true, probe: 'admin-delete-v1' }));
      },
      adminToken: h.options.adminToken,
    });
    assert.equal(resumed.status, 'completed');
    assert.equal(resumed.deployment_id, 'new-deployment');
    assert.equal(resumed.deployment_domain, 'new.feedback.pages.dev');
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('resume fails closed without a confirmed deployment id and never redeploys', async () => {
  const { reserveReceipt, resumeDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-resume-test-'));
  try {
    const receiptPath = await reserveReceipt(directory);
    await writeReceipt(receiptPath, { schema_version: 2, status: 'in_progress', stage: 'deployment_command_completed',
      project: 'feedback', expected_project_subdomain: 'feedback.pages.dev', previous_deployment_id: 'old-deployment', deployment_command_output: 'https://new.feedback.pages.dev' });
    let adminProbeCalled = false;
    await assert.rejects(() => resumeDeployment(receiptPath, {
      cloudflare: async () => ({ ...project(), canonical_deployment: { id: 'old-deployment', environment: 'production', url: 'https://old.feedback.pages.dev' } }),
      fetcher: async () => { adminProbeCalled = true; return new Response('{}'); },
      adminToken: secret.repeat(2),
    }), error => /deployment id|readback/i.test(error.message) && !error.message.includes(secret));
    assert.equal(adminProbeCalled, false);
    const state = JSON.parse(await fs.readFile(receiptPath, 'utf8'));
    assert.equal(state.stage, 'deployment_command_completed');
    assert.equal(state.status, 'in_progress');
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('resume refuses to rewrite completed historical evidence', async () => {
  const { resumeDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-resume-test-'));
  try {
    const receiptPath = join(directory, 'deployment-receipt.json');
    const historical = { schema_version: 2, status: 'completed', stage: 'completed', deployment_id: 'old', deployment_domain: 'old.feedback.pages.dev' };
    await writeReceipt(receiptPath, historical);
    await assert.rejects(() => resumeDeployment(receiptPath, { cloudflare: async () => { throw new Error('must not read'); } }), /completed|historical/i);
    assert.deepEqual(JSON.parse(await fs.readFile(receiptPath, 'utf8')), historical);
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('resume rejects project-updated evidence until this deployment has a confirmed id and command URL', async () => {
  const { reserveReceipt, resumeDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-resume-test-'));
  try {
    const receiptPath = await reserveReceipt(directory);
    for (const stage of ['project_updated', 'preflight_verified']) {
      await writeReceipt(receiptPath, { schema_version: 2, status: 'in_progress', stage,
        project: 'feedback', expected_project_subdomain: 'feedback.pages.dev', previous_deployment_id: 'old-deployment' });
      let adminProbeCalled = false;
      await assert.rejects(() => resumeDeployment(receiptPath, {
        cloudflare: async () => newProject(),
        fetcher: async () => { adminProbeCalled = true; return new Response(JSON.stringify({ authenticated: true, probe: 'admin-delete-v1' })); },
        adminToken: secret.repeat(2),
      }), error => /deployment id|readback|resume refused/i.test(error.message));
      assert.equal(adminProbeCalled, false);
    }
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('resume requires the confirmed command URL to match the canonical deployment', async () => {
  const { reserveReceipt, resumeDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-resume-test-'));
  try {
    const receiptPath = await reserveReceipt(directory);
    await writeReceipt(receiptPath, { schema_version: 2, status: 'in_progress', stage: 'deployment_confirmed',
      project: 'feedback', expected_project_subdomain: 'feedback.pages.dev', previous_deployment_id: 'old-deployment',
      deployment_id: 'new-deployment', deployment_domain: 'new.feedback.pages.dev', deployment_command_output: '' });
    let adminProbeCalled = false;
    await assert.rejects(() => resumeDeployment(receiptPath, {
      cloudflare: async () => newProject(),
      fetcher: async () => { adminProbeCalled = true; return new Response('{}'); },
      adminToken: secret.repeat(2),
    }), error => /command|readback|identity/i.test(error.message));
    assert.equal(adminProbeCalled, false);
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('resume rejects a different new canonical deployment even when the domain is unchanged', async () => {
  const { reserveReceipt, resumeDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-resume-test-'));
  try {
    const receiptPath = await reserveReceipt(directory);
    await writeReceipt(receiptPath, { schema_version: 2, status: 'in_progress', stage: 'deployment_confirmed',
      project: 'feedback', expected_project_subdomain: 'feedback.pages.dev', previous_deployment_id: 'old-deployment',
      deployment_id: 'new-deployment', deployment_domain: 'new.feedback.pages.dev',
      deployment_command_output: 'https://new.feedback.pages.dev' });
    let adminProbeCalled = false;
    await assert.rejects(() => resumeDeployment(receiptPath, {
      cloudflare: async () => ({ ...newProject(), canonical_deployment: {
        id: 'other-new-deployment', environment: 'production', url: 'https://new.feedback.pages.dev',
      } }),
      fetcher: async () => { adminProbeCalled = true; return new Response('{}'); },
      adminToken: secret.repeat(2),
    }), error => /identity|readback/i.test(error.message));
    assert.equal(adminProbeCalled, false);
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

// Exercise the deployment script itself without running deployment or contacting Cloudflare.
test('deployment verification only reports production secret metadata, never functional success', async () => {
  const { verifyProductionDeleteToken } = await import('../deploy-pages.mjs');
  const secret = 'SYNTHETIC-SECRET-DO-NOT-LOG';
  const project = { deployment_configs: { production: { env_vars: {
    FEEDBACK_ADMIN_DELETE_TOKEN: { type: 'secret_text', value: secret },
  } } } };
  const result = verifyProductionDeleteToken(project);
  assert.equal(result.metadata, 'present');
  assert.equal(result.authentication, 'unverified');
  assert.ok(!JSON.stringify(result).includes(secret));
  assert.equal(verifyProductionDeleteToken({}).metadata, 'missing_or_unavailable');
  assert.equal(verifyProductionDeleteToken({ deployment_configs: { production: { env_vars: {
    FEEDBACK_ADMIN_DELETE_TOKEN: { type: 'plain_text' },
  } } } }).metadata, 'missing_or_unavailable');
});
test('post-deployment readback fails closed and identifies already deployed state', async () => {
  const { verifyAfterDeployment } = await import('../deploy-pages.mjs');
  const secret = 'SYNTHETIC-SECRET-DO-NOT-LOG';
  const project = { deployment_configs: { production: { env_vars: {
    FEEDBACK_ADMIN_DELETE_TOKEN: { type: 'secret_text', value: secret },
  } } } };
  const good = await verifyAfterDeployment(async () => project);
  assert.equal(good.verification.authentication, 'unverified');
  for (const get of [async () => ({}), async () => { throw new Error(secret); }]) {
    await assert.rejects(verifyAfterDeployment(get), error => {
      assert.match(error.message, /already deployed/i);
      assert.ok(!error.message.includes(secret));
      return true;
    });
  }
});

test('receipt writes stay private and duplicate reservation never replaces existing evidence', async () => {
  const { reserveReceipt, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-private-receipt-test-'));
  try {
    const path = await reserveReceipt(directory);
    const mode = (await fs.stat(path)).mode & 0o777;
    assert.equal(mode, 0o600);
    await writeReceipt(path, { status: 'in_progress', stage: 'reserved' });
    assert.equal((await fs.stat(path)).mode & 0o777, 0o600);
    const link = join(directory, 'receipt-link.json');
    const target = join(directory, 'outside.json');
    await fs.writeFile(target, 'outside');
    await fs.symlink(target, link);
    await assert.rejects(() => writeReceipt(link, { status: 'completed' }));
    assert.equal(await fs.readFile(target, 'utf8'), 'outside');
    await assert.rejects(() => reserveReceipt(directory), /Receipt already exists/);
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});

test('receipt write ignores a planted predictable temporary symlink', async () => {
  const { writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-receipt-temp-link-'));
  const path = join(directory, 'receipt.json');
  const target = join(directory, 'outside.json');
  const temporary = `${path}.tmp-${process.pid}-123`;
  const originalNow = Date.now;
  try {
    await fs.writeFile(target, 'outside');
    await fs.symlink(target, temporary);
    Date.now = () => 123;
    await writeReceipt(path, { status: 'completed' });
    assert.equal(await fs.readFile(target, 'utf8'), 'outside');
    assert.deepEqual(JSON.parse(await fs.readFile(path, 'utf8')), { status: 'completed' });
  } finally {
    Date.now = originalNow;
    await fs.rm(directory, { recursive: true, force: true });
  }
});

test('receipt operations reject a symbolic-link parent directory', async () => {
  const { reserveReceipt, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-receipt-parent-link-'));
  const realDirectory = join(directory, 'real');
  const linkedDirectory = join(directory, 'linked');
  const receipt = join(linkedDirectory, 'deployment-receipt.json');
  try {
    await fs.mkdir(realDirectory);
    await fs.symlink(realDirectory, linkedDirectory, 'dir');
    await assert.rejects(() => writeReceipt(receipt, { status: 'completed' }), /symbolic link/);
    await assert.rejects(() => reserveReceipt(linkedDirectory), /symbolic link/);
    await assert.rejects(fs.lstat(join(realDirectory, 'deployment-receipt.json')));
  } finally {
    await fs.rm(directory, { recursive: true, force: true });
  }
});

test('receipt operations reject a symbolic-link ancestor below the requested directory', async () => {
  const { reserveReceipt, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-receipt-ancestor-link-'));
  const realDirectory = join(directory, 'real');
  const linkedAncestor = join(directory, 'linked');
  const nestedDirectory = join(linkedAncestor, 'nested');
  const receipt = join(nestedDirectory, 'deployment-receipt.json');
  try {
    await fs.mkdir(join(realDirectory, 'nested'), { recursive: true });
    await fs.symlink(realDirectory, linkedAncestor, 'dir');
    await assert.rejects(() => writeReceipt(receipt, { status: 'completed' }), /symbolic link/);
    await assert.rejects(() => reserveReceipt(nestedDirectory), /symbolic link/);
    await assert.rejects(fs.lstat(join(realDirectory, 'nested', 'deployment-receipt.json')));
  } finally {
    await fs.rm(directory, { recursive: true, force: true });
  }
});

test('resume refuses a forged deployment id before authenticating or writing', async () => {
  const { reserveReceipt, resumeDeployment, writeReceipt } = await import('../deploy-pages.mjs');
  const directory = await fs.mkdtemp(join(tmpdir(), 'feedback-forged-id-test-'));
  try {
    const path = await reserveReceipt(directory);
    await writeReceipt(path, { schema_version: 2, status: 'in_progress', stage: 'deployment_confirmed',
      project: 'feedback', expected_project_subdomain: 'feedback.pages.dev', previous_deployment_id: 'old',
      deployment_id: 'new', deployment_domain: 'new.feedback.pages.dev',
      deployment_command_output: 'https://new.feedback.pages.dev' });
    let probe = 0;
    await assert.rejects(() => resumeDeployment(path, {
      cloudflare: async () => ({ ...newProject(), canonical_deployment: {
        id: 'forged', environment: 'production', url: 'https://new.feedback.pages.dev',
      } }),
      fetcher: async () => { probe += 1; return new Response('{}'); },
      adminToken: secret.repeat(2),
    }), /identity|readback/);
    assert.equal(probe, 0);
    assert.equal(JSON.parse(await fs.readFile(path, 'utf8')).stage, 'deployment_confirmed');
  } finally { await fs.rm(directory, { recursive: true, force: true }); }
});
