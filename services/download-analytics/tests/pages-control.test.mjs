import { test } from "node:test";
import assert from "node:assert/strict";
import { commandText, isRollbackTarget, previewBranchForCommit, previewWranglerConfig, reconcilePendingDeployment } from "../pages-control.mjs";

const ok = { name: "deploy", status: "success" };
const deployment = (extra = {}) => ({ id: "aaaaaaaa-0000-0000-0000-000000000001", environment: "production", latest_stage: ok, ...extra });
const CURRENT = "bbbbbbbb-0000-0000-0000-000000000002";

test("importing the control script has no side effects and needs no credentials", () => {
  // 能走到这里，说明 import 没有读钥匙串、没有调 Cloudflare、没有 process.exit。
  assert.equal(typeof isRollbackTarget, "function");
});

test("the deployment helper accepts silent successful commands", () => {
  // build-pages.mjs 把输出交给终端时 execFileSync 返回 null；这不是失败。
  assert.equal(commandText(null), "");
  assert.equal(commandText(" output\n"), "output");
});

test("only an earlier, successful production deployment is a valid rollback target", () => {
  assert.equal(isRollbackTarget(deployment(), CURRENT), true);
  assert.equal(isRollbackTarget(undefined, CURRENT), false, "列表里找不到的 ID 不能回滚");
  assert.equal(isRollbackTarget(deployment({ id: CURRENT }), CURRENT), false, "已经是线上版本，没有可回滚的");
  assert.equal(isRollbackTarget(deployment({ environment: "preview" }), CURRENT), false, "预览部署不是合法目标");
  assert.equal(isRollbackTarget(deployment({ latest_stage: { name: "deploy", status: "failure" } }), CURRENT), false, "失败的部署不能回滚");
  assert.equal(isRollbackTarget(deployment({ latest_stage: { name: "build", status: "success" } }), CURRENT), false, "只认部署阶段成功");
  assert.equal(isRollbackTarget(deployment({ latest_stage: { name: "deploy", status: "active" } }), CURRENT), false, "还在进行中的部署不能回滚");
});

test("the preview upload config always declares the isolated database and never the production one", () => {
  const previewDb = "51e53275-0272-44e6-b30d-87fd8aec1145";
  const config = previewWranglerConfig("/tmp/out", previewDb);
  assert.deepEqual(config.d1_databases, [{ binding: "DB", database_name: "skyrocket-downloads-preview", database_id: previewDb }],
    "漏写 D1 会让 Pages 清空预览环境的绑定，健康接口报 database=false");
  assert.equal(config.pages_build_output_dir, "/tmp/out");
  assert.throws(() => previewWranglerConfig("/tmp/out", "088fcda4-015d-4116-a7ba-bafe50d0346f"), /never bind the production database/);
  for (const bad of ["", undefined, null]) {
    assert.throws(() => previewWranglerConfig("/tmp/out", bad), /preview D1 id is required/);
  }
});

test("the preview branch name is derived from a full commit hash and nothing else", () => {
  assert.equal(previewBranchForCommit("0123456789abcdef0123456789abcdef01234567"), "review-0123456789ab");
  for (const bad of ["", "HEAD", "0123456789ab", "0123456789ABCDEF0123456789ABCDEF01234567", "../../main", "main; rm -rf /"]) {
    assert.throws(() => previewBranchForCommit(bad), /commit is unavailable/, `不合规的 commit 值 ${JSON.stringify(bad)} 必须被拒绝`);
  }
  assert.notEqual(previewBranchForCommit("0123456789abcdef0123456789abcdef01234567"), "main", "预览分支永远不能撞生产分支");
});

test("reconcile result keeps the CLI-readable result shape", async () => {
  const entries = [];
  const result = await reconcilePendingDeployment({
    events: [{ phase: "pending", commit: "c", previous_deployment_id: "previous", page_fingerprint: "0123456789abcdef" }],
    projectConfig: async () => ({ canonical_deployment: { id: "current" } }),
    cloudflare: async () => ({ deployment_trigger: { metadata: { commit_message: "page:0123456789abcdef" } } }),
    appendJournal: async entry => entries.push(entry),
  });
  assert.deepEqual(result, { reconciled: "switched", live_deployment_id: "current" });
});

test("reconcile abandon marks mismatched production as failed", async () => {
  const entries = [];
  const result = await reconcilePendingDeployment({
    events: [{ phase: "pending", commit: "c", previous_deployment_id: "previous", page_fingerprint: "0123456789abcdef" }],
    projectConfig: async () => ({ canonical_deployment: { id: "current" } }),
    cloudflare: async () => ({ deployment_trigger: { metadata: { commit_message: "page:other-fingerprint" } } }),
    appendJournal: async entry => entries.push(entry),
    abandon: true,
  });
  assert.deepEqual(result, { reconciled: "abandoned", live_deployment_id: "current" });
  assert.equal(entries[0].phase, "failed");
});

test("reconcile does not call cloud services for an already completed journal", async () => {
  let calls = 0;
  await assert.rejects(reconcilePendingDeployment({
    events: [{ phase: "pending" }, { phase: "complete" }],
    projectConfig: async () => { calls += 1; return {}; },
    cloudflare: async () => { calls += 1; return {}; },
    appendJournal: async () => { calls += 1; },
  }), /there is no unfinished deploy/);
  assert.equal(calls, 0);
});

test("reconcile writes complete for a switched canonical deployment", async () => {
  const entries = [];
  await reconcilePendingDeployment({
    events: [{ phase: "pending", commit: "c", previous_deployment_id: "previous", page_fingerprint: "0123456789abcdef" }],
    projectConfig: async () => ({ canonical_deployment: { id: "current" } }),
    cloudflare: async () => ({ deployment_trigger: { metadata: { commit_message: "page:0123456789abcdef" } } }),
    appendJournal: async entry => entries.push(entry),
  });
  assert.equal(entries[0].phase, "complete");
  assert.equal(entries[0].deployment_id, "current");
});

test("reconcile writes failed for a canonical deployment that never switched", async () => {
  const entries = [];
  await reconcilePendingDeployment({
    events: [{ phase: "pending", commit: "c", previous_deployment_id: "previous" }],
    projectConfig: async () => ({ canonical_deployment: { id: "previous" } }),
    cloudflare: async () => { throw new Error("must not read deployment record"); },
    appendJournal: async entry => entries.push(entry),
  });
  assert.equal(entries[0].phase, "failed");
});

test("reconcile does not write when the canonical deployment id is unavailable", async () => {
  let writes = 0;
  await assert.rejects(reconcilePendingDeployment({
    events: [{ phase: "pending", previous_deployment_id: "previous" }],
    projectConfig: async () => ({ canonical_deployment: {} }),
    cloudflare: async () => ({}),
    appendJournal: async () => { writes += 1; },
  }), /live deployment id is unavailable/);
  assert.equal(writes, 0);
});
