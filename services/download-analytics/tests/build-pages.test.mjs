import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, cpSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, existsSync, truncateSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

// 构建脚本以前没有任何测试。这里用一个假的"导出图标"程序顶掉 Python（CI 上没有 PyQt），
// 其余——版本读取、DMG 字节数、模板内联、占位符替换、静态素材复制、路由排除——都是真跑。
const serviceDir = fileURLToPath(new URL("..", import.meta.url));

function build(extraEnv = {}) {
  const work = mkdtempSync(join(tmpdir(), "dl-build-test-"));
  const python = join(work, "fake-python.sh");
  const icon = Buffer.alloc(900, 7).toString("base64");
  writeFileSync(python, `#!/bin/sh\necho '{"light":"${icon}","size":128}'\n`);
  chmodSync(python, 0o755);
  const out = join(work, "pages");
  const env = { ...process.env, SF_PYTHON: python, SF_PAGES_OUT: out, SF_APP_VERSION: "9.8.7", ...extraEnv };
  const stdout = execFileSync(process.execPath, ["build-pages.mjs"], { cwd: serviceDir, env, encoding: "utf8" });
  return { work, out, info: JSON.parse(stdout.trim().split("\n").at(-1)) };
}

test("the build injects the version and the real DMG size, inlines the template and copies assets", async () => {
  const dmgDir = mkdtempSync(join(tmpdir(), "dl-dmg-"));
  const dmg = join(dmgDir, "Skyrocket-V9.8.7.dmg");
  writeFileSync(dmg, "");
  truncateSync(dmg, 28_400_000);
  const { work, out, info } = build({ SF_DMG_PATH: dmg });
  try {
    assert.equal(info.version, "9.8.7");
    assert.equal(info.dmgBytes, 28_400_000);
    const worker = readFileSync(join(out, "_worker.js"), "utf8");
    assert.doesNotMatch(worker, /__CURRENT_VERSION__|__CURRENT_DMG_BYTES__/, "占位符必须全部替换掉");
    assert.doesNotMatch(worker, /from ["']\.\//, "最终 Worker 不得保留相对 import");
    const built = await import(pathToFileURL(join(out, "_worker.js")).href);
    for (const [name, value] of Object.entries(built)) {
      if (name !== "default") assert.equal(typeof value, "function", `${name} 必须是函数导出`);
    }

    const page = built.page("9.8.7", 28_400_000);
    assert.match(page, /<span class="i">9\.8\.7 约 28 MB<\/span>/);
    assert.equal(built.dmgBytesFor("9.8.7"), 28_400_000, "构建出来的默认字节数就是 DMG 的真实大小");
    assert.equal(built.dmgBytesFor("9.9.0"), null, "页面显示的不是构建那一版时不显示大小");
    const routes = JSON.parse(readFileSync(join(out, "_routes.json"), "utf8"));
    // 视频必须落到 Worker（Pages 静态层不支持 Range），其余素材逐个排除；名单按产物目录里的实际文件生成。
    assert.deepEqual(routes.include, ["/*"]);
    const shipped = readdirSync(join(out, "assets"));
    const videos = shipped.filter(name => /\.(?:webm|mov|mp4)$/i.test(name));
    assert.ok(videos.length >= 2, "产物里应有两份视频，否则下面的对拍是空转");
    assert.deepEqual([...routes.exclude].sort(), shipped.filter(name => !videos.includes(name)).map(name => `/assets/${name}`).sort(),
      "排除名单 = 产物里所有非视频素材，一个不多一个不少");
    for (const video of videos) assert.ok(!routes.exclude.includes(`/assets/${video}`), `${video} 不能被排除，否则 Safari 拿到的是不支持分段的静态响应`);
    assert.ok(routes.exclude.length <= 80, "离平台 100 条上限要留余量");
    const { videoTypeFor } = await import(pathToFileURL(join(out, "_worker.js")).href);
    for (const video of videos) assert.ok(videoTypeFor(`/assets/${video}`), `${video} 的扩展名 Worker 不认识，会被当成普通素材放过去`);
    for (const name of ["landing.css", "landing.js", "atmo.svg", "installer-icon.png", "hero-replay-60fps.webm", "hero-replay-60fps-hevc.mov", "scene-1-switch.webp",
      "scene-4-hide.webp", "scene-4-hide-poster.webp", "scene-4-hide.mp4", "scene-4-hide.webm", "scene-2-alert-poster.webp", "scene-2-alert.mp4", "scene-2-alert.webm",
      "scene-2-alert-1470.mp4", "scene-2-alert-1470.webm", "app-icon.png"]) {
      assert.ok(existsSync(join(out, "assets", name)), `${name} 没有进产物`);
    }
    assert.ok(videos.includes("scene-4-hide.mp4") && videos.includes("scene-4-hide.webm"), "第四张卖点图的两份视频要被当成视频（走 Worker 分段），不能被当成普通素材排除");
    for (const name of ["scene-2-alert.mp4", "scene-2-alert.webm", "scene-2-alert-1470.mp4", "scene-2-alert-1470.webm"])
      assert.ok(videos.includes(name), `${name} 要被当成视频（走 Worker 分段），第二张卖点图也是视频`);
    assert.equal(readFileSync(join(out, "assets", "app-icon.png")).length, 900, "app-icon.png 来自导出程序的输出");
    assert.ok(existsSync(join(out, "_headers")));
  } finally {
    rmSync(work, { recursive: true, force: true });
    rmSync(dmgDir, { recursive: true, force: true });
  }
});

// 部署后的读回清单（deploy-pages.mjs 的 assetNames）必须与构建出的页面实际引用的素材完全一致：
// 漏一项，那份素材上线后坏了也没人发现（第 2 张视频接入时就漏过一次，改完测试仍全绿）；多一项，读回会白白 404。
// 为什么读源码字符串：deploy-pages.mjs 一导入就会开始真实部署，没有可以直接调用的函数，只能把数组字面量取出来求值。
test("the deploy readback list names exactly the assets the built page references", async () => {
  const src = readFileSync(join(serviceDir, "deploy-pages.mjs"), "utf8");
  const start = src.indexOf("const assetNames = [");
  assert.ok(start >= 0, "找不到 assetNames，读回清单被改名或删了");
  const end = src.indexOf("];", start) + 1;
  const names = new Function(src.slice(start, end).replace("const assetNames =", "return"))();
  assert.ok(names.length >= 30, "读回清单不该这么短，否则下面的对拍是空转");
  assert.equal(new Set(names).size, names.length, "读回清单里不能有重复项");
  const { work, out } = build({ SF_DMG_PATH: "/nonexistent/Skyrocket-V9.8.7.dmg", HOME: mkdtempSync(join(tmpdir(), "dl-home-")) });
  try {
    const worker = readFileSync(join(out, "_worker.js"), "utf8");
    const built = await import(pathToFileURL(join(out, "_worker.js")).href);
    const pageHtml = built.page("9.8.7", 0);
    const primaryDownloadTag = pageHtml.match(/<a\b(?=[^>]*\bdata-dl\b)(?=[^>]*\bhref="\/download\?)[^>]*>/)?.[0] || "";
    assert.ok(primaryDownloadTag, "主下载链接必须同时登记 data-dl 与下载入口，不依赖属性顺序");
    assert.ok(/\bdata-dl\b/.test(primaryDownloadTag) && /\bhref="\/download\?/.test(primaryDownloadTag));
    const referenced = new Set([...worker.matchAll(/\/assets\/([A-Za-z0-9._-]+)\?v=[0-9a-f]{10}/g)].map(match => match[1]));
    assert.ok(referenced.size >= 30, "页面引用的素材数不对，正则可能失效");
    assert.deepEqual(names.filter(name => !referenced.has(name)).sort(), [], "读回了页面并不引用的素材");
    assert.deepEqual([...referenced].filter(name => !names.includes(name)).sort(), [], "页面引用了、但部署后没有读回的素材");
    const shipped = new Set(readdirSync(join(out, "assets")));
    assert.deepEqual(names.filter(name => !shipped.has(name)), [], "读回清单里有产物里不存在的文件");
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});

test("every asset reference carries the content hash of the file it points to, and the long cache header is only safe because of that", async () => {
  const sha = file => createHash("sha256").update(readFileSync(file)).digest("hex").slice(0, 10);
  const first = build({ SF_DMG_PATH: "/nonexistent/Skyrocket-V9.8.7.dmg", HOME: mkdtempSync(join(tmpdir(), "dl-home-")) });
  const second = build({ SF_DMG_PATH: "/nonexistent/Skyrocket-V9.8.7.dmg", HOME: mkdtempSync(join(tmpdir(), "dl-home-")) });
  try {
    const worker = readFileSync(join(first.out, "_worker.js"), "utf8");
    const refs = [...worker.matchAll(/\/assets\/([A-Za-z0-9._-]+)\?v=([0-9a-f]{10})/g)];
    const names = new Set(refs.map(match => match[1]));
    // landing.css 已内联进页面，页面不再引用它的地址（文件仍随产物发布，旧页面缓存里的引用不会 404）。
    for (const name of ["landing.js", "atmo.svg", "app-icon.png", "installer-icon.png", "hero-replay-poster.webp", "hero-replay-60fps.webm", "hero-replay-60fps-hevc.mov", "scene-1-motion-poster.webp", "scene-1-motion-1470.mp4", "scene-1-motion-1470.webm", "scene-4-hide.webp", "scene-4-hide-poster.webp", "scene-4-hide.mp4", "scene-4-hide.webm",
      "scene-2-alert.webp", "scene-2-alert-poster.webp", "scene-2-alert.mp4", "scene-2-alert.webm", "scene-2-alert-1470.mp4", "scene-2-alert-1470.webm", "file-dmg.png"]) {
      assert.ok(names.has(name), `页面里对 ${name} 的引用必须带指纹`);
    }
    for (const [, name, hash] of refs) assert.equal(hash, sha(join(first.out, "assets", name)), `${name} 的指纹必须等于文件内容的哈希`);
    assert.doesNotMatch(worker, /\/assets\/[A-Za-z0-9._-]+\.(?:css|js|svg|png|webp|webm|mov|mp4)(?!\?v=)/, "不能留下不带指纹的引用（含视频）");
    // 样式表自己引用的应用图标也要带指纹，并且样式表的指纹是改写之后的内容算出来的。
    const css = readFileSync(join(first.out, "assets", "landing.css"), "utf8");
    assert.match(css, new RegExp(`url\\(/assets/app-icon\\.png\\?v=${sha(join(first.out, "assets", "app-icon.png"))}\\)`));
    assert.doesNotMatch(css, /url\(\/assets\/[A-Za-z0-9._-]+\)/, "样式表里不能有不带指纹的素材引用");
    // 同样的输入得到同样的指纹：否则每次部署都会让所有用户的缓存全部失效。
    assert.deepEqual(first.info.assetHashes, second.info.assetHashes);
    const headers = readFileSync(join(first.out, "_headers"), "utf8");
    assert.match(headers, /\/assets\/\*[\s\S]*?Cache-Control: public, max-age=31536000, immutable/);
    assert.doesNotMatch(headers.split("/assets/atmo.svg")[1] ?? "", /Cache-Control/, "沙箱策略那一段不重复声明缓存");
  } finally {
    rmSync(first.work, { recursive: true, force: true });
    rmSync(second.work, { recursive: true, force: true });
  }
});

test("the stylesheet is inlined into the built page and the landing policy allows exactly that one style by hash", async () => {
  const built = build({ SF_DMG_PATH: "/nonexistent/Skyrocket-V9.8.7.dmg", HOME: mkdtempSync(join(tmpdir(), "dl-home-")) });
  try {
    const mod = await import(pathToFileURL(join(built.out, "_worker.js")).href);
    const page = mod.page("9.8.7", null);
    assert.doesNotMatch(page, /rel="stylesheet"/, "首次绘制不用再等一次样式表往返");
    const styles = [...page.matchAll(/<style>([\s\S]*?)<\/style>/g)].map(match => match[1]);
    assert.equal(styles.length, 1, "页面上恰好一段内联样式");
    const shipped = readFileSync(join(built.out, "assets", "landing.css"), "utf8");
    assert.equal(styles[0], shipped, "内联的就是发布的那份（带指纹引用的）样式表，逐字相同");
    assert.doesNotMatch(styles[0], /url\(\/assets\/[A-Za-z0-9._-]+\)/, "内联样式里的素材引用同样带指纹");
    const hash = "sha256-" + createHash("sha256").update(styles[0], "utf8").digest("base64");
    const csp = mod.landingCsp();
    const styleSrc = csp.match(/style-src([^;]*)/)[1].trim();
    assert.equal(styleSrc, `'self' '${hash}'`, "策略只认同源和这一段内联样式的哈希");
    assert.doesNotMatch(csp, /unsafe-inline/, "没有 'unsafe-inline'：别的内联样式一律被浏览器拒绝");
    assert.match(csp, /script-src 'self';/, "脚本仍然只许同源");
    // Cloudflare 的 Worker 模块只接受函数（和默认处理器）作为导出：导出字符串常量，运行时会拒绝启动，整站不可用，
    // 而 node 里直接 import 看不出来。2026-10-28 本地用 wrangler 实跑时撞上过一次。
    for (const [name, value] of Object.entries(mod)) {
      if (name === "default") continue;
      assert.equal(typeof value, "function", `具名导出 ${name} 必须是函数，否则 Cloudflare 运行时无法启动 Worker`);
    }
    // 预加载仍排在样式之前，封面图在解析 HTML 时就开始拉。
    const head = page.slice(0, page.indexOf("</head>"));
    assert.ok(head.indexOf('rel="preload"') < head.indexOf("<style>"));
    // 发布的 landing.css 也在路由排除名单里（静态文件，不走 Worker）。
    const routes = JSON.parse(readFileSync(join(built.out, "_routes.json"), "utf8"));
    assert.ok(routes.exclude.includes("/assets/landing.css"));
    // 占位符必须被替换：留着就会让首页策略退回只许同源，内联样式整段被拒。
    assert.doesNotMatch(readFileSync(join(built.out, "_worker.js"), "utf8"), /"__LANDING_STYLE_HASH__"/);
  } finally {
    rmSync(built.work, { recursive: true, force: true });
  }
});

test("the built landing stylesheet centers market coverage and preserves accessible hover motion", async () => {
  const built = build({ SF_DMG_PATH: "/nonexistent/Skyrocket-V9.8.7.dmg", HOME: mkdtempSync(join(tmpdir(), "dl-home-")) });
  try {
    const mod = await import(pathToFileURL(join(built.out, "_worker.js")).href);
    const page = mod.page("9.8.7", null);
    const css = page.match(/<style>([\s\S]*?)<\/style>/)?.[1] || "";

    assert.match(css, /\.market-coverage\{[^}]*text-align:center/);
    assert.match(css, /\.market-tags\{[^}]*justify-content:center/);
    assert.match(css, /\.market-tags span:hover\{[^}]*transform:translateY\(-1px\)/);
    assert.match(css, /\.market-tags span:hover\{[^}]*border-color:rgba\(255,101,117,\.72\)/);
    assert.match(css, /@media\(prefers-reduced-motion:reduce\)\{[^}]*\.market-tags span\{transition:none[^}]*\}[^}]*\.market-tags span:hover\{transform:none/);
  } finally {
    rmSync(built.work, { recursive: true, force: true });
  }
});

test("a stylesheet that could break out of the inline tag fails the build", () => {
  const work = mkdtempSync(join(tmpdir(), "dl-style-test-"));
  try {
    const copy = join(work, "services", "download-analytics");
    mkdirSync(copy, { recursive: true });
    cpSync(serviceDir, copy, { recursive: true, filter: source => !/node_modules|dist|__pycache__/.test(source) });
    writeFileSync(join(work, "sf_constants.py"), "APP_VERSION = '9.8.7'\n");
    const cssPath = join(copy, "public/assets/landing.css");
    writeFileSync(cssPath, readFileSync(cssPath, "utf8") + "\n</style><script>x</script>");
    const python = join(work, "fake-python.sh");
    writeFileSync(python, `#!/bin/sh\necho '{"light":"${Buffer.alloc(900, 7).toString("base64")}","size":128}'\n`);
    chmodSync(python, 0o755);
    assert.throws(() => execFileSync(process.execPath, ["build-pages.mjs"], {
      cwd: copy, encoding: "utf8", stdio: "pipe",
      env: { ...process.env, SF_PYTHON: python, SF_PAGES_OUT: join(work, "out"), SF_APP_VERSION: "9.8.7" },
    }), /样式表里不能出现 <\/style/);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});

test("a reference to a file that is not in public/ fails the build instead of shipping a 404", () => {
  const work = mkdtempSync(join(tmpdir(), "dl-missing-"));
  try {
    const copy = join(work, "services", "download-analytics");
    mkdirSync(copy, { recursive: true });
    cpSync(serviceDir, copy, { recursive: true, filter: source => !/node_modules|dist|__pycache__/.test(source) });
    const landing = join(copy, "src", "landing.mjs");
    writeFileSync(landing, readFileSync(landing, "utf8").replace("/assets/scene-1-motion-poster.webp", "/assets/scene-missing.webp"));
    writeFileSync(join(work, "sf_constants.py"), "APP_VERSION = '9.8.7'\n");
    const python = join(work, "fake-python.sh");
    writeFileSync(python, `#!/bin/sh\necho '{"light":"${Buffer.alloc(900, 7).toString("base64")}","size":128}'\n`);
    chmodSync(python, 0o755);
    assert.throws(() => execFileSync(process.execPath, ["build-pages.mjs"], {
      cwd: copy, stdio: "pipe", encoding: "utf8",
      env: { ...process.env, SF_PYTHON: python, SF_PAGES_OUT: join(work, "pages"), SF_APP_VERSION: "9.8.7", SF_DMG_PATH: "/nonexistent/x.dmg" },
    }), /不存在的素材：scene-missing\.webp/);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});

test("a missing DMG leaves the size out instead of inventing one", async () => {
  const { work, out, info } = build({ SF_DMG_PATH: "/nonexistent/Skyrocket-V9.8.7.dmg", HOME: mkdtempSync(join(tmpdir(), "dl-home-")) });
  try {
    assert.equal(info.dmgBytes, null);
    const built = await import(pathToFileURL(join(out, "_worker.js")).href);
    assert.equal(built.dmgBytesFor("9.8.7"), null);
    assert.doesNotMatch(built.page("9.8.7"), /MB</);
  } finally {
    rmSync(work, { recursive: true, force: true });
  }
});
