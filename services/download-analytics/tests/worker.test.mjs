import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import worker, {
  allowedAsset, cachedLatestVersion, compareVersions, dayKey, dmgBytesFor, downloadEventId, downloadPath, isAutomatedRequest,
  failureResponse, isInstallerAsset, isMacDesktopRequest, isMacDesktopUserAgent,
  landingCacheControl, latestVersion, page, parseRange, releaseUrl, resetVideoMemo, videoTypeFor,
} from "../src/index.mjs";

class FakeDB {
  constructor() { this.inserted = []; this.insertedIds = new Set(); this.deleted = 0; this.failInsert = false; this.expired = 1; }
  prepare(sql) {
    const statement = {
      params: [],
      bind: (...values) => { statement.params = values; return statement; },
      run: async () => {
        if (sql.startsWith("INSERT")) {
          if (this.failInsert) throw new Error("write_failed");
          const duplicate = this.insertedIds.has(statement.params[0]);
          if (!duplicate) {
            this.insertedIds.add(statement.params[0]);
            this.inserted.push(statement.params);
          }
          return { meta: { changes: duplicate ? 0 : 1 } };
        }
        if (sql.startsWith("DELETE FROM download_events")) {
          const changes = Math.min(this.expired, 500);
          this.expired -= changes;
          this.deleted += changes;
          return { meta: { changes } };
        }
        return { meta: { changes: 1 } };
      },
      first: async () => sql.includes("sqlite_master") ? { name: "download_events" }
        : sql.includes("SELECT 1") ? { ok: 1 } : { downloads: 3, visitors: 2 },
      all: async () => ({ results: [{ day: "2026-10-24", route: "public", version: "1.4.104",
        asset: "Skyrocket-V1.4.104.dmg", downloads: 3, visitors: 2 }] }),
    };
    return statement;
  }
}

const env = token => ({ DB: new FakeDB(), CHECK_TOKEN: token });
const MAC_DESKTOP_USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.6 Safari/605.1.15";

function request(path, options = {}) {
  const headers = new Headers(options.headers);
  // 既有 /download 测试大多表达的是“普通用户手点”的成功路径；门控上线后把它们明确为 Mac 桌面请求，
  // 其他路由仍保持原始 request 形状，非 Mac/未知客户端测试也必须自行给出明确 UA。
  if (path.startsWith("/download") && !headers.has("user-agent")) headers.set("user-agent", MAC_DESKTOP_USER_AGENT);
  return new Request("https://downloads.example" + path, { ...options, headers });
}

test("only the four shipped asset names for the stated version are allowed", () => {
  assert.equal(allowedAsset("1.4.104", "Skyrocket-1.4.104-macos.zip"), true);
  assert.equal(allowedAsset("1.4.104", "Skyrocket-1.4.104-source.zip"), true);
  assert.equal(allowedAsset("1.4.104", "Skyrocket-1.4.104-SHA256SUMS.txt"), true);
  assert.equal(allowedAsset("1.4.104", "Skyrocket-V1.4.104.dmg"), true);
  assert.equal(allowedAsset("1.4.104", "Skyrocket-1.4.103-macos.zip"), false);
  assert.equal(allowedAsset("1.4.104", "Settings.json"), false);
  assert.equal(allowedAsset("../1.4.104", "Skyrocket-1.4.104-macos.zip"), false);
});

test("only the two user-installable Mac assets are device-gated", () => {
  assert.equal(isInstallerAsset("1.4.104", "Skyrocket-V1.4.104.dmg"), true);
  assert.equal(isInstallerAsset("1.4.104", "Skyrocket-1.4.104-macos.zip"), true);
  assert.equal(isInstallerAsset("1.4.104", "Skyrocket-1.4.104-source.zip"), false);
  assert.equal(isInstallerAsset("1.4.104", "Skyrocket-1.4.104-SHA256SUMS.txt"), false);
  assert.equal(isInstallerAsset("1.4.104", "anything.zip"), false);
});

test("the device policy accepts macOS desktops and rejects non-Mac or contradictory requests", () => {
  const mac = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.6 Safari/605.1.15";
  assert.equal(isMacDesktopUserAgent(mac), true, "Safari usually sends no Client Hints");
  assert.equal(isMacDesktopUserAgent(mac, '"macOS"', "?0"), true);
  assert.equal(isMacDesktopUserAgent(mac, '"macOS"', "?1"), false);
  assert.equal(isMacDesktopUserAgent(mac, '"Windows"', "?0"), false);
  for (const ua of [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (iPad; CPU OS 18_6 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36",
    "",
  ]) assert.equal(isMacDesktopUserAgent(ua), false, ua || "missing user agent");
  assert.equal(isMacDesktopRequest(request("/download", { headers: { "user-agent": mac } })), true);
  assert.equal(isMacDesktopRequest(request("/")), false);
});

test("the redirect target is always the official release host", () => {
  assert.equal(
    releaseUrl("1.4.104", "Skyrocket-1.4.104-macos.zip"),
    "https://github.com/1056572031-boop/StockFloat-TargetPrice-Releases/releases/download/%E7%89%88%E6%9C%AC%E6%9B%B4%E6%96%B0/Skyrocket-1.4.104-macos.zip",
  );
});

test("the landing page offers real download actions for the deployed version", () => {
  assert.equal(downloadPath("1.4.104", "Skyrocket-V1.4.104.dmg"),
    "/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg");
  const body = page("1.4.104", 27_472_418);
  assert.match(body, /<h1>把股价放在桌面一角<em>到价就提醒你<\/em><\/h1>/);
  assert.match(body, /下载 Mac 版/);
  // 主按钮是一条真链接：没有脚本时由 Worker 按设备策略决定是否下载；脚本只负责设备弹窗和“已开始下载”状态。
  assert.match(body, /<a class="cta" id="cta" data-dl data-download-gate href="\/download\?version=1\.4\.104&amp;asset=Skyrocket-V1\.4\.104\.dmg">/);
  assert.match(body, /href="\/download\?version=1\.4\.104&amp;asset=Skyrocket-1\.4\.104-macos\.zip"[^>]*data-download-gate|data-download-gate[^>]*href="\/download\?version=1\.4\.104&amp;asset=Skyrocket-1\.4\.104-macos\.zip"/);
  assert.doesNotMatch(body, /Skyrocket-1\.4\.104-SHA256SUMS\.txt[^>]*data-download-gate|data-download-gate[^>]*Skyrocket-1\.4\.104-SHA256SUMS\.txt/, "校验文件不是安装包");
  assert.match(body, /id="device-dialog"[^>]*role="dialog"[^>]*aria-modal="true"/);
  assert.match(body, /id="device-dialog-title">暂不支持此设备下载/);
  assert.match(body, /id="device-dialog-description">Skyrocket 目前仅支持 Mac 电脑使用，手机、平板以及 Windows、Linux 设备暂时无法安装。/);
  assert.equal((body.match(/id="device-dialog-close"/g) || []).length, 1, "页面只能有一个弹窗关闭按钮");
  assert.match(body, /<span class="i">1\.4\.104 约 27 MB<\/span>/);
  assert.match(body, /Skyrocket-V1\.4\.104\.dmg<\/span>/, "第 1 步示意图里的文件名要跟着版本走");
  assert.match(body, /releases\/tag\//, "备用下载页指向 GitHub 发布页");
  assert.doesNotMatch(body, /href="#"|#started|__[A-Z_]+__/, "不许留空链接、演示用锚点或未替换的占位符");
});

test("the landing page states its supported market coverage after the feature list", () => {
  const body = page("1.4.104", 27_472_418);
  const coverageStart = body.indexOf("</ul><section class=\"market-coverage\"");
  const showcaseStart = body.indexOf('<section class="sc-show" id="showcase">');

  assert.ok(coverageStart >= 0, "行情覆盖区必须紧接三项功能亮点");
  assert.ok(showcaseStart > coverageStart, "行情覆盖区必须位于产品演示之前");
  assert.match(body, /<section class="market-coverage" aria-label="支持的行情">/);
  assert.match(body, /<h2>从 A 股到美股，行情一眼全收<\/h2>/);
  assert.match(body, /<strong>股票、基金、ETF、可转债<\/strong>，都能放到桌面上看。/);
  assert.match(body, /<div class="market-tags" aria-label="支持的行情品种">/);
  for (const tag of ["A 股", "港股", "美股", "北交所", "B 股", "ETF", "LOF", "基金", "可转债"])
    assert.match(body, new RegExp(`<span>${tag}<\\/span>`));
  assert.doesNotMatch(body, /market-tags[^>]*\b(?:role|tabindex|href|onclick)=/, "行情标签是说明文字，不是可操作控件");
});

test("the displayed size is rounded from bytes and simply omitted when unknown", () => {
  assert.match(page("1.4.104", 27_472_418), /1\.4\.104 约 27 MB</);
  assert.match(page("1.4.104", 400_000), /1\.4\.104 约 1 MB</, "不足 1 MB 也不能显示成 0 MB");
  for (const unknown of [null, undefined, 0, -5, "__CURRENT_DMG_BYTES__"]) {
    const body = page("1.4.104", unknown);
    assert.match(body, /<span class="i">1\.4\.104<\/span>/, `大小=${String(unknown)} 时只显示版本号`);
    assert.doesNotMatch(body, /MB</);
  }
});

test("the landing page loads only same-origin scripts and every asset it names exists", async () => {
  const body = page("1.4.104", 27_472_418);
  assert.doesNotMatch(body, /<script(?![^>]*\ssrc=)[^>]*>/, "CSP 的 script-src 只放同源，页面里不能有内联脚本");
  assert.doesNotMatch(body, /\son[a-z]+=/i, "不能有内联事件处理属性");
  const { existsSync } = await import("node:fs");
  const generatedAtBuild = new Set(["/assets/app-icon.png"]);
  const referenced = [...new Set(body.match(/\/assets\/[A-Za-z0-9._-]+/g) || [])];
  assert.ok(referenced.length >= 5, "至少引用样式、脚本、图标、背景与安装图标");
  for (const path of referenced) {
    if (generatedAtBuild.has(path)) continue;
    assert.ok(existsSync(new URL(`../public${path}`, import.meta.url)), `${path} 不在 public/assets 里，上线会 404`);
  }
  for (const path of ["landing.css", "landing.js"]) {
    assert.ok(referenced.includes(`/assets/${path}`), `页面没有引用 ${path}`);
  }
});

test("the application icon is a same-origin file shared by favicon, header and install steps", () => {
  const body = page("1.4.104", 27_472_418);
  assert.match(body, /<link rel="icon" type="image\/png" href="\/assets\/app-icon\.png">/);
  assert.match(body, /<div class="logo" role="img" aria-label="Skyrocket 图标"><\/div>/);
  assert.match(body, /<span class="appic"><\/span>/, "第 2 步的程序图标与页头、标签页图标用同一份文件");
  // 唯一允许的内嵌图是懒加载用的 1x1 透明占位图（37 字节、整串精确匹配）；任何别的 data URI 仍然不许出现。
  const placeholder = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==";
  assert.doesNotMatch(body.replaceAll(placeholder, ""), /data:image\//i, "页面本身不再内嵌 data URI（1x1 占位图除外，大小写都不行）");
  // 占位图恰好四处（场景 1–3 与第 4 张的静止图），而且都在 <img src="…"> 里，不能出现在样式或别的属性里。
  assert.equal(body.split(placeholder).length - 1, 4);
  assert.equal((body.match(new RegExp(`<img class="lz"[^>]* src="${placeholder.replace(/[+/=]/g, "\\$&")}"`, "g")) || []).length, 4);
});

test("an uninjected version does not emit broken download links", () => {
  const body = page("__CURRENT_VERSION__", null);
  assert.doesNotMatch(body, /href="\/download/);
  assert.doesNotMatch(body, /data-dl/, "没有真实下载链接时，不能挂'已开始下载'的状态切换");
  assert.match(body, /前往发布页/);
  assert.match(body, /当前版本准备中/);
  assert.match(body, /releases\/tag\//);
  assert.match(body, /Skyrocket\.dmg<\/span>/, "没有版本号时示意图只写通用文件名");
  assert.doesNotMatch(body, /压缩包版本|校验文件/, "没有版本号就没有可核对的压缩包和校验文件，不能指向发布页冒充");
});

test("invalid download links explain the problem instead of dumping JSON", async () => {
  const context = env("secret");
  const response = await worker.fetch(request("/download?version=1.4.104&asset=other.zip"), context);
  assert.equal(response.status, 400);
  assert.match(response.headers.get("content-type"), /text\/html/);
  assert.match(await response.text(), /返回下载页/);
});

test("html and json responses carry browser security headers", async () => {
  const context = env("secret");
  for (const response of [await worker.fetch(request("/"), context),
                          await worker.fetch(request("/health"), context),
                          await worker.fetch(request("/stats"), context)]) {
    assert.equal(response.headers.get("x-content-type-options"), "nosniff");
    assert.equal(response.headers.get("referrer-policy"), "no-referrer");
    assert.equal(response.headers.get("x-frame-options"), "DENY");
  }
  // 样式表、脚本、图片都是同源静态文件：CSP 不放行 'self' 时浏览器会静默不加载（页面仍是 200，
  // 却没有样式和交互）。脚本只放同源，绝不放 'unsafe-inline'，这是这条策略真正收紧的地方。
  const policy = (await worker.fetch(request("/"), context)).headers.get("content-security-policy");
  assert.match(policy, /default-src 'none'/);
  assert.match(policy, /img-src 'self' data:/);
  assert.match(policy, /media-src 'self'(;|$)/, "首屏视频是同源文件：不放 media-src 时 default-src 'none' 会让它静默不加载");
  assert.doesNotMatch(policy.match(/media-src[^;]*/)[0], /\*|https?:|data:/, "视频只许同源");
  assert.match(policy, /style-src 'self'/);
  assert.match(policy, /script-src 'self'(;|$)/);
  assert.doesNotMatch(policy.match(/script-src[^;]*/)[0], /unsafe-inline|unsafe-eval|\*/);
});

test("static assets fall back to the ASSETS binding when the Pages route exclusion does not apply", async () => {
  const seen = [];
  const context = { ...env("secret"), ASSETS: { fetch: async req => { seen.push(new URL(req.url).pathname); return new Response("ok", { status: 200 }); } } };
  const hit = await worker.fetch(request("/assets/landing.css"), context);
  assert.equal(hit.status, 200);
  assert.deepEqual(seen, ["/assets/landing.css"]);
  const bare = await worker.fetch(request("/assets/landing.css"), env("secret"));
  assert.equal(bare.status, 404, "没有 ASSETS 绑定时仍是 404，而不是抛异常");
  const other = await worker.fetch(request("/not-assets/x"), context);
  assert.equal(other.status, 404);
  assert.equal(seen.length, 1, "只有 /assets/ 前缀才交给静态资产");
});

// ---- 视频分段请求：Pages 静态层不支持 Range，Safari 播 <video> 依赖 206，所以视频由 Worker 切片 ----
const CLIP = Uint8Array.from({ length: 100 }, (_, index) => index);

// headLength：静态层对 HEAD 给出 content-length（真实的 Pages 会给），且 HEAD 不带正文；
// bodies：按路径给不同大小的内容；failFirst：第一次 GET 返回 500，用来证明失败不会被缓存。
function videoContext({ etag = '"clip-v1"', missing = false, headLength = false, bodies = {}, failFirst = false, gate = null } = {}) {
  resetVideoMemo(); // 缓存活在模块里，每个用例从空开始，互不影响
  const seen = [];
  let failed = false;
  return { ...env("secret"), seen, ASSETS: { fetch: async req => {
    seen.push({ method: req.method, range: req.headers.get("range"), ifNoneMatch: req.headers.get("if-none-match"), path: new URL(req.url).pathname });
    if (missing) return new Response("nope", { status: 404 });
    if (failFirst && req.method === "GET" && !failed) { failed = true; return new Response("boom", { status: 500 }); }
    if (gate) await gate();
    const data = bodies[new URL(req.url).pathname] || CLIP;
    const headers = { "content-type": "application/octet-stream", ...(etag ? { etag } : {}) };
    if (req.method === "HEAD") return new Response(null, { status: 200, headers: headLength ? { ...headers, "content-length": String(data.byteLength) } : headers });
    return new Response(data, { status: 200, headers });
  } } };
}

const bytesOf = async response => [...new Uint8Array(await response.arrayBuffer())];

test("a Range header is parsed to a single inclusive byte span, and anything it cannot honour is ignored or rejected as the RFC says", () => {
  const span = (header, size = 100) => parseRange(header, size);
  assert.deepEqual({ ...span("bytes=0-9") }, { start: 0, end: 9 });
  assert.deepEqual({ ...span("bytes=20-29") }, { start: 20, end: 29 });
  assert.deepEqual({ ...span("bytes=90-") }, { start: 90, end: 99 }, "开区间读到末尾");
  assert.deepEqual({ ...span("bytes=-10") }, { start: 90, end: 99 }, "后缀区间是最后 10 个字节");
  assert.deepEqual({ ...span("bytes=-500") }, { start: 0, end: 99 }, "后缀比文件还长就整份");
  assert.deepEqual({ ...span("bytes=0-999") }, { start: 0, end: 99 }, "结尾超出就截到文件末尾");
  assert.deepEqual({ ...span("bytes=99-99") }, { start: 99, end: 99 }, "最后一个字节");
  assert.equal(span("bytes=100-"), "unsatisfiable", "起点已在文件之外");
  assert.equal(span("bytes=-0"), "unsatisfiable");
  for (const ignored of [undefined, null, "", "bytes=-", "bytes=5-2", "bytes=0-1,5-9", "items=0-1", "bytes=a-b", "0-9"]) {
    assert.equal(span(ignored), null, `${String(ignored)} 应当忽略 Range、整份回 200`);
  }
  assert.equal(parseRange("bytes=0-9", 0), null, "空文件没有可切的区间");
});

test("only video extensions are served through the range-aware path, with fixed content types", () => {
  assert.equal(videoTypeFor("/assets/clip.webm"), "video/webm");
  assert.equal(videoTypeFor("/assets/clip.MOV"), "video/quicktime");
  assert.equal(videoTypeFor("/assets/clip.mp4"), "video/mp4");
  for (const other of ["/assets/landing.css", "/assets/poster.webp", "/assets/webm", "/assets/clip.webm.png", "/"]) {
    assert.equal(videoTypeFor(other), "", `${other} 不是视频`);
  }
});

test("a byte-range request for a video gets 206 with the exact slice, and the headers Safari needs", async () => {
  const context = videoContext();
  const response = await worker.fetch(request("/assets/clip.webm?v=0123456789", { headers: { range: "bytes=20-29" } }), context);
  assert.equal(response.status, 206);
  assert.equal(response.headers.get("content-range"), "bytes 20-29/100");
  assert.equal(response.headers.get("content-length"), "10");
  assert.equal(response.headers.get("accept-ranges"), "bytes");
  assert.equal(response.headers.get("content-type"), "video/webm");
  assert.match(response.headers.get("cache-control"), /immutable/);
  assert.equal(response.headers.get("x-content-type-options"), "nosniff");
  assert.deepEqual(await bytesOf(response), [20, 21, 22, 23, 24, 25, 26, 27, 28, 29], "切片的首尾字节都不能偏一位");
  assert.deepEqual(context.seen, [{ method: "GET", range: null, ifNoneMatch: null, path: "/assets/clip.webm" }],
    "向静态层要的是不带 Range 的完整文件，否则它会回半截或 304，Worker 就没法切");
});

test("open-ended and suffix ranges, the way Safari probes a video, return the right tail", async () => {
  const tail = await worker.fetch(request("/assets/clip.mov", { headers: { range: "bytes=95-" } }), videoContext());
  assert.equal(tail.status, 206);
  assert.equal(tail.headers.get("content-range"), "bytes 95-99/100");
  assert.equal(tail.headers.get("content-type"), "video/quicktime");
  assert.deepEqual(await bytesOf(tail), [95, 96, 97, 98, 99]);
  const probe = await worker.fetch(request("/assets/clip.mov", { headers: { range: "bytes=0-1" } }), videoContext());
  assert.equal(probe.status, 206, "Safari 先用 bytes=0-1 探一下是否支持分段");
  assert.equal(probe.headers.get("content-range"), "bytes 0-1/100");
  const suffix = await worker.fetch(request("/assets/clip.mov", { headers: { range: "bytes=-3" } }), videoContext());
  assert.equal(suffix.headers.get("content-range"), "bytes 97-99/100");
  assert.deepEqual(await bytesOf(suffix), [97, 98, 99]);
});

test("without a Range header the whole video is returned with 200 and advertises range support", async () => {
  const response = await worker.fetch(request("/assets/clip.webm"), videoContext());
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("accept-ranges"), "bytes", "没带 Range 时也要声明支持，浏览器才会改用分段请求");
  assert.equal(response.headers.get("content-length"), "100");
  assert.equal(response.headers.get("content-range"), null);
  assert.equal((await bytesOf(response)).length, 100);
});

test("an unsatisfiable range is 416 with the size, and an unparseable one falls back to the whole file", async () => {
  const beyond = await worker.fetch(request("/assets/clip.webm", { headers: { range: "bytes=500-" } }), videoContext());
  assert.equal(beyond.status, 416);
  assert.equal(beyond.headers.get("content-range"), "bytes */100");
  assert.deepEqual(await bytesOf(beyond), []);
  for (const odd of ["bytes=0-1,5-9", "bytes=9-2", "garbage"]) {
    const response = await worker.fetch(request("/assets/clip.webm", { headers: { range: odd } }), videoContext());
    assert.equal(response.status, 200, `${odd} 不认识就整份回 200`);
    assert.equal((await bytesOf(response)).length, 100);
  }
});

test("HEAD on a video reports the size and range support without a body", async () => {
  const response = await worker.fetch(request("/assets/clip.webm", { method: "HEAD" }), videoContext());
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-length"), "100");
  assert.equal(response.headers.get("accept-ranges"), "bytes");
  assert.equal(response.body, null);
});

// ---- 读取放大：Safari 播放时会连发很多个小 Range 请求，每个都不能再把整份视频读一遍 ----
const gets = context => context.seen.filter(item => item.method === "GET").length;
const FP = "?v=0123456789"; // 构建器写入的内容指纹参数

test("many small range requests for one fingerprinted video read the static layer once", async () => {
  const context = videoContext();
  for (const range of ["bytes=0-1", "bytes=0-9", "bytes=50-59", "bytes=-3", "bytes=90-"]) {
    const response = await worker.fetch(request(`/assets/clip.webm${FP}`, { headers: { range } }), context);
    assert.equal(response.status, 206, range);
  }
  assert.equal(gets(context), 1, "五次分段请求只该读一次上游");
  const whole = await worker.fetch(request(`/assets/clip.webm${FP}`), context);
  assert.equal((await bytesOf(whole)).length, 100);
  assert.equal(gets(context), 1, "整份请求同样走缓存");
});

test("simultaneous first requests share one in-flight read instead of each reading the file", async () => {
  let release;
  let markStarted;
  const started = new Promise(resolve => { markStarted = resolve; });
  const hold = new Promise(resolve => { release = resolve; });
  const context = videoContext({ gate: async () => { markStarted(); await hold; } });
  const pending = ["bytes=0-1", "bytes=10-19", "bytes=-5"].map(range =>
    worker.fetch(request(`/assets/clip.webm${FP}`, { headers: { range } }), context));
  await started; // 不靠固定等待：第一条读取真正抵达上游后才断言其余请求已经合并
  assert.equal(gets(context), 1, "放行之前就只该有一次上游读取，其余请求等它");
  release();
  const responses = await Promise.all(pending);
  assert.deepEqual(responses.map(response => response.status), [206, 206, 206]);
  assert.deepEqual(await bytesOf(responses[1]), [10, 11, 12, 13, 14, 15, 16, 17, 18, 19]);
  assert.equal(gets(context), 1);
});

test("a video address without the content fingerprint is never cached", async () => {
  const context = videoContext();
  for (const path of ["/assets/clip.webm", "/assets/clip.webm?v=short", "/assets/clip.webm?v=zzzzzzzzzz", "/assets/clip.webm?x=0123456789"]) {
    context.seen.length = 0;
    for (let i = 0; i < 2; i += 1) await worker.fetch(request(path, { headers: { range: "bytes=0-1" } }), context);
    assert.equal(gets(context), 2, `${path} 没有合格的指纹，不能借缓存看见旧内容`);
  }
});

test("different fingerprints are cached separately, so a new build never serves the old video", async () => {
  const context = videoContext();
  await worker.fetch(request("/assets/clip.webm?v=aaaaaaaaaa", { headers: { range: "bytes=0-1" } }), context);
  await worker.fetch(request("/assets/clip.webm?v=bbbbbbbbbb", { headers: { range: "bytes=0-1" } }), context);
  await worker.fetch(request("/assets/clip.webm?v=aaaaaaaaaa", { headers: { range: "bytes=0-1" } }), context);
  assert.equal(gets(context), 2);
});

test("a failed read is not cached, so the next request tries again", async () => {
  const context = videoContext({ failFirst: true });
  const first = await worker.fetch(request(`/assets/clip.webm${FP}`, { headers: { range: "bytes=0-1" } }), context);
  assert.equal(first.status, 502);
  const second = await worker.fetch(request(`/assets/clip.webm${FP}`, { headers: { range: "bytes=0-1" } }), context);
  assert.equal(second.status, 206, "上一次失败不能把这个地址永久判成坏的");
  assert.equal(gets(context), 2);
});

test("HEAD asks only for metadata when the static layer reports a length, and falls back to a full read when it does not", async () => {
  const withLength = videoContext({ headLength: true });
  const head = await worker.fetch(request(`/assets/clip.webm${FP}`, { method: "HEAD" }), withLength);
  assert.equal(head.status, 200);
  assert.equal(head.headers.get("content-length"), "100");
  assert.equal(head.headers.get("accept-ranges"), "bytes");
  assert.equal(head.headers.get("etag"), '"clip-v1"');
  assert.equal(head.body, null);
  assert.equal(gets(withLength), 0, "有可信长度时 HEAD 不该读视频正文");
  const without = videoContext({ headLength: false });
  const fallback = await worker.fetch(request(`/assets/clip.webm${FP}`, { method: "HEAD" }), without);
  assert.equal(fallback.headers.get("content-length"), "100", "拿不到长度才退回读完整文件，长度仍然正确");
  assert.equal(gets(without), 1);
  const missing = await worker.fetch(request("/assets/missing.webm", { method: "HEAD" }), videoContext({ missing: true }));
  assert.equal(missing.status, 404);
  const headUnsupported = videoContext();
  const originalFetch = headUnsupported.ASSETS.fetch;
  headUnsupported.ASSETS.fetch = async req => req.method === "HEAD"
    ? new Response(null, { status: 405 }) : originalFetch(req);
  const fallbackAfter405 = await worker.fetch(request(`/assets/clip.webm${FP}`, { method: "HEAD" }), headUnsupported);
  assert.equal(fallbackAfter405.status, 200);
  assert.equal(gets(headUnsupported), 1, "静态层不支持 HEAD 时退回完整读取，而不是把正常视频报成 502");
});

test("the in-memory copy is bounded: an oversized file is not kept, and old entries are dropped when the total is exceeded", async () => {
  const MB = 1024 * 1024;
  const context = videoContext({ bodies: {
    "/assets/huge.webm": new Uint8Array(8 * MB + 1),
    "/assets/a.webm": new Uint8Array(8 * MB), "/assets/b.webm": new Uint8Array(8 * MB),
    "/assets/c.webm": new Uint8Array(8 * MB), "/assets/d.webm": new Uint8Array(8 * MB),
  } });
  const hit = path => worker.fetch(request(`${path}${FP}`, { headers: { range: "bytes=0-1" } }), context);
  await hit("/assets/huge.webm"); await hit("/assets/huge.webm");
  assert.equal(gets(context), 2, "超过单个文件上限的视频不进缓存");
  context.seen.length = 0;
  for (const name of ["a", "b", "c"]) await hit(`/assets/${name}.webm`);
  for (const name of ["a", "b", "c"]) await hit(`/assets/${name}.webm`);
  assert.equal(gets(context), 3, "总量刚好在上限内：三份都留在缓存里");
  await hit("/assets/d.webm"); // 第四份让总量超限，最早的 a 被淘汰
  context.seen.length = 0;
  await hit("/assets/d.webm"); await hit("/assets/c.webm");
  assert.equal(gets(context), 0, "较新的仍在缓存里");
  await hit("/assets/a.webm");
  assert.equal(gets(context), 1, "最早的被淘汰后要重新读取");
});

test("a response body is a private copy, so changing it cannot corrupt the cached video", async () => {
  const context = videoContext();
  const first = new Uint8Array(await (await worker.fetch(request(`/assets/clip.webm${FP}`), context)).arrayBuffer());
  first.fill(255);
  const slice = new Uint8Array(await (await worker.fetch(request(`/assets/clip.webm${FP}`, { headers: { range: "bytes=0-3" } }), context)).arrayBuffer());
  slice.fill(255);
  const again = await bytesOf(await worker.fetch(request(`/assets/clip.webm${FP}`), context));
  assert.deepEqual(again.slice(0, 4), [0, 1, 2, 3]);
  assert.equal(gets(context), 1);
});

test("If-Range only keeps the partial answer when it equals the strong ETag, otherwise the whole file is sent", async () => {
  const same = await worker.fetch(request("/assets/clip.webm", { headers: { range: "bytes=0-9", "if-range": '"clip-v1"' } }), videoContext());
  assert.equal(same.status, 206);
  assert.equal(same.headers.get("etag"), '"clip-v1"');
  const stale = await worker.fetch(request("/assets/clip.webm", { headers: { range: "bytes=0-9", "if-range": '"clip-v0"' } }), videoContext());
  assert.equal(stale.status, 200, "文件已经换了就不能拼半截旧的");
  assert.equal((await bytesOf(stale)).length, 100);
  const noEtag = await worker.fetch(request("/assets/clip.webm", { headers: { range: "bytes=0-9", "if-range": '"clip-v1"' } }), videoContext({ etag: "" }));
  assert.equal(noEtag.status, 200, "静态层没给 ETag 就没法比对，安全的一侧是整份");
  const weak = await worker.fetch(request("/assets/clip.webm", { headers: { range: "bytes=0-9", "if-range": 'W/"x"' } }), videoContext({ etag: 'W/"x"' }));
  assert.equal(weak.status, 200, "If-Range 不接受弱校验");
});

test("a missing video is 404 and writes are still refused", async () => {
  const gone = await worker.fetch(request("/assets/missing.webm", { headers: { range: "bytes=0-9" } }), videoContext({ missing: true }));
  assert.equal(gone.status, 404);
  const post = await worker.fetch(request("/assets/clip.webm", { method: "POST" }), videoContext());
  assert.equal(post.status, 405);
});

test("the page keeps working when no static binding exists, and non-video assets still go straight to the binding untouched", async () => {
  assert.equal((await worker.fetch(request("/assets/clip.webm"), env("secret"))).status, 404, "没有 ASSETS 绑定时不抛异常");
  const seen = [];
  const context = { ...env("secret"), ASSETS: { fetch: async req => { seen.push(req.headers.get("range")); return new Response("css", { status: 200 }); } } };
  const css = await worker.fetch(request("/assets/landing.css", { headers: { range: "bytes=0-1" } }), context);
  assert.equal(css.status, 200);
  assert.deepEqual(seen, ["bytes=0-1"], "非视频原样转交，不替它改请求");
});

// 页面上不出现真实股票名称和代码：显示的是占位名称 股票名称 和代码 038492。
// 文字层这里守；烧进视频、封面图和四张场景图里的像素没法在 node 里读，由发布前用系统文字识别逐张核对（见 ASSETS.md）。
test("the page text and every asset file name carry the placeholder name and code, never the real stock", async () => {
  const body = page("1.4.104", 27_472_418);
  assert.doesNotMatch(body, /茅台|贵州|600519|moutai/i, "页面文字、alt、aria-label 里不能出现真实名称和代码");
  assert.match(body, /aria-label="[^"]*股票名称 038492[^"]*"/, "视频说明里写占位名称和代码");
  assert.match(body, /alt="[^"]*股票名称 038492[^"]*"/, "静止图说明里写占位名称和代码");
  assert.match(body, /alt="股票名称到价/, "第二张场景图说明用占位名称");
  const { readdirSync } = await import("node:fs");
  const names = readdirSync(fileURLToPath(new URL("../public/assets/", import.meta.url)));
  assert.ok(names.length >= 10, "素材目录不应是空的，否则下面的检查是空转");
  for (const name of names) assert.doesNotMatch(name, /moutai|maotai|600519/i, `${name} 的文件名里不能带真实股票`);
  const { videoTypeFor: kind } = await import("../src/index.mjs");
  assert.ok(names.some(name => kind(`/assets/${name}`)), "视频文件在目录里，名称检查才有对象");
});

// 程序坞里不再有苹果应用图标：三张带程序坞的场景图（1、2、4）里是自绘淡色纯色块加 Skyrocket 自己的图标。
// 像素没法在 node 里读，这里守登记的说法；像素本身在替换前后用系统文字识别和轮廓对拍核对过。
test("the register says the dock icons are pale flat blocks plus the product's own icon, for every scene that has a dock", async () => {
  const { readFileSync } = await import("node:fs");
  const register = readFileSync(fileURLToPath(new URL("../ASSETS.md", import.meta.url)), "utf8");
  const row = name => register.split("\n").find(line => line.startsWith(`| \`${name}\` |`)) || "";
  for (const name of ["scene-1-switch.webp", "scene-2-alert.webp", "scene-4-hide.webp"]) {
    assert.match(row(name), /淡色纯色块[\s\S]*icon\.png/, `${name} 的登记行必须写明程序坞图标是自绘色块加 Skyrocket 自己的图标`);
  }
  assert.doesNotMatch(row("scene-3-fullscreen.webp"), /程序坞/, "全屏那张本来就没有程序坞");
  assert.match(register, /程序坞里的系统应用图标已在 2026-10-28 换成淡色纯色块和 Skyrocket 自己的图标，不再含苹果图标/, "未授权清单里要写明程序坞图标已换掉，只剩玻璃底座");
  const readme = readFileSync(fileURLToPath(new URL("../README.md", import.meta.url)), "utf8");
  assert.match(readme, /pale flat blocks[\s\S]*no Apple app icons/, "README 要同步");
});

// 四张场景图的桌面背景是 2026-10-28 用户选定的 CC0 照片：每张都要登记标题、作者、许可和文件页，
// 并且不能再把壁纸算成苹果素材。像素没法在 node 里读，这里守登记；壁纸与成品的对应关系在换图时按文件哈希核对过。
test("the register names the four CC0 wallpapers with title, author, licence and page, and no longer calls the wallpapers Apple's", async () => {
  const { readFileSync } = await import("node:fs");
  const register = readFileSync(fileURLToPath(new URL("../ASSETS.md", import.meta.url)), "utf8");
  const section = register.split("## 壁纸来源")[1] || "";
  assert.ok(section.length > 0, "必须有“壁纸来源”一节");
  const rows = section.split("\n").filter(line => line.startsWith("| `scene-"));
  assert.equal(rows.length, 4, "四张场景图各有一行壁纸来源");
  for (const line of rows) {
    assert.match(line, /CC0/, `壁纸来源行必须写明许可：${line.slice(0, 30)}`);
    assert.match(line, /https:\/\/commons\.wikimedia\.org\/wiki\/File:/, "必须给出 Commons 文件页");
    assert.match(line, /\.jpg/, "必须写明原文件名");
  }
  assert.equal(new Set(rows.map(line => line.split("|")[3].trim())).size, 4, "四张用的壁纸互不相同");
  assert.match(section, /没有回到原站[\s\S]*再核对/, "必须如实写明许可没有回到原站核对");
  const unlicensed = register.split("## 未取得授权的素材")[1].split("## 壁纸来源")[0];
  assert.doesNotMatch(unlicensed, /桌面壁纸、菜单栏/, "壁纸已不是苹果的，不该再和菜单栏并列算苹果素材");
  assert.doesNotMatch(register, /Mac Blue/, "第四张已不用苹果 Mac Blue 壁纸");
  const readme = readFileSync(fileURLToPath(new URL("../README.md", import.meta.url)), "utf8");
  assert.match(readme, /four CC0 wallpaper photos[\s\S]*Sintel[\s\S]*is gone/, "README 要同步");
});

// 第二张的通知横幅是白字压在系统玻璃上，亮色壁纸下玻璃偏亮，文字对比度只有 4.4:1。
// 现在垫了一层黑色衬底。像素没法在 node 里读，这里守登记；7.6:1 是对着无文字的同一张衬底图量出来的。
test("the register says the alert banner has a dark backing layer and states the measured contrast", async () => {
  const { readFileSync } = await import("node:fs");
  const register = readFileSync(fileURLToPath(new URL("../ASSETS.md", import.meta.url)), "utf8");
  const row = register.split("\n").find(line => line.startsWith("| `scene-2-alert.webp` |")) || "";
  assert.match(row, /黑色衬底/, "第二张必须写明横幅垫了衬底");
  assert.match(row, /7\.9:1/, "必须写明量出来的标题行对比度");
  assert.match(row, /7\.5:1/, "必须写明量出来的正文行对比度");
  assert.match(row, /4\.4:1/, "必须写明垫衬底前的对比度，数字才有参照");
  assert.match(row, /抹掉了烧在里面的通知、窗口价格行、分时图和底部统计行/, "2026-10-30 重做后必须如实写明动过哪些地方，不能再说“横幅以外没有改动”");
  assert.doesNotMatch(row, /横幅以外的像素没有改动/, "那句话在重做之后不再成立");
  assert.match(row, /菜单栏里的日期时间仍是旧图的“10月27日”/, "必须写明菜单栏日期没改");
});

test("the page has a skip link, one main landmark and a footer landmark, in that order", () => {
  const body = page("1.4.104", 27_472_418);
  assert.match(body, /<body><a class="skip" href="#main">跳到主要内容<\/a>/, "跳转链接必须是 body 里的第一个可聚焦元素");
  assert.equal((body.match(/<main[\s>]/g) || []).length, 1, "只能有一个 main");
  assert.match(body, /<main id="main" tabindex="-1"><section class="hero">/, "main 要能接收焦点，跳转后键盘从这里继续");
  assert.ok(body.indexOf("</header>") < body.indexOf("<main"), "页头在 main 之外");
  assert.ok(body.indexOf("</main>") < body.indexOf('<footer class="end">'), "页脚在 main 之外");
  assert.match(body, /<footer class="end"><a href="\/privacy">统计说明<\/a>/);
  assert.equal((body.match(/id="main"/g) || []).length, 1);
});

test("the hero plays the recorded replay, falls back to a still frame, and the lazy scene images load lazily with their size written down", () => {
  const body = page("1.4.104", 27_472_418);
  const video = body.match(/<video id="mv"[^>]*>[\s\S]*?<\/video>/)?.[0] || "";
  assert.match(video, /muted loop playsinline preload="none"/, "无声循环内联；preload=none：脚本不叫它之前一个字节都不下");
  assert.doesNotMatch(video, /autoplay/, "不写 autoplay：开始时机由脚本定（首屏图片到位之后，省流量与弱动效时不播）");
  assert.match(video, /poster="\/assets\/hero-replay-poster\.webp"/, "视频没加载出来时先显示封面");
  assert.ok(video.indexOf("video/quicktime") < video.indexOf("video/webm"), "Safari 的 HEVC 源要排在 WebM 前面，Chrome 会跳过它");
  assert.match(body, /<img class="still" src="\/assets\/hero-replay-poster\.webp"[^>]*alt="[^"]*非实时[^"]*"/, "减少动态效果时显示的静止图");
  assert.match(video, /aria-label="[^"]*真实分钟线回放 非实时[^"]*"/, "读屏用户能听到这是回放、非实时");
  // 第 3 张保留图片，其余场景使用各自的视频和静态回退。
  const shots = body.match(/<img class="lz" src="data:[^"]*" data-src="\/assets\/scene-3-[a-z]+\.webp"[^>]*>/g) || [];
  assert.equal(shots.length, 1);
  for (const tag of shots) {
    assert.match(tag, /width="2940" height="1912"/, "屏下场景图写明宽高，避免版面跳动");
    assert.match(tag, /decoding="async"/);
    assert.doesNotMatch(tag, /loading="lazy"/, "不用浏览器自带懒加载：它的提前量常把首屏下面的图在首屏加载时就一起拉了");
    assert.doesNotMatch(tag, /\ssrcset=/, "真的 srcset 只能放在 data-srcset 里，写成 srcset 浏览器会立刻去选一档下载");
    const set = tag.match(/data-srcset="([^"]+)"/)?.[1] || "";
    assert.deepEqual(set.split(", ").map(item => item.split(" ")[1]), ["720w", "1280w", "2100w", "2940w"], "四档宽度，最大一档是原图");
    assert.match(tag, /sizes="\(min-width:1120px\) 1040px, \(min-width:981px\) calc\(100vw - 80px\), calc\(100vw - 48px\)"/, "sizes 要与版面一致：容器最宽 1040，窄屏两侧留白 40 和 24");
  }
  assert.match(body, /<noscript><img src="\/assets\/scene-3-fullscreen\.webp" srcset="[^"]+" sizes="[^"]+" width="2940" height="1912"[^>]*><\/noscript>/);
  const firstVideo = body.match(/<video id="sv1"[^>]*>[\s\S]*?<\/video>/)?.[0] || "";
  assert.match(firstVideo, /muted loop playsinline preload="none"/);
  assert.match(firstVideo, /scene-1-motion-1470\.mp4/);
  assert.match(firstVideo, /scene-1-motion-1470\.webm/);
  assert.match(body, /<noscript><img src="\/assets\/scene-1-motion-poster\.webp"/);
  assert.doesNotMatch(body, /<img src="\/assets\/scene-[1-3]-[a-z]+\.webp"[^>]*>(?!<\/noscript>)/, "场景图不能再以真地址直接出现在 HTML 里，否则会随首屏一起下载");
  assert.doesNotMatch(body, /class="scene |class="dock"|hero-window|wall-\d/, "自绘场景和上一版素材不再出现");
});

test("the first screen preloads its cover image at high priority and keeps the decorative background out of the way", () => {
  const body = page("1.4.104", 27_472_418);
  const head = body.slice(0, body.indexOf("</head>"));
  assert.match(head, /<link rel="preload" as="image" href="\/assets\/hero-replay-poster\.webp" fetchpriority="high">/, "首屏封面要在解析 HTML 时就开始拉，不等样式表和脚本");
  assert.ok(head.indexOf('rel="preload"') < head.indexOf('rel="stylesheet"'), "预加载排在样式表之前才有意义");
  assert.equal((head.match(/rel="preload"/g) || []).length, 1, "只预加载首屏封面一个：多预加载只会互相抢带宽");
  assert.doesNotMatch(head, /rel="preload"[^>]*(scene-|\.mp4|\.webm)/, "屏下的图和视频绝不预加载");
  assert.match(body, /<img src="\/assets\/atmo\.svg" alt="" fetchpriority="low" decoding="async">/, "纯装饰的背景图降低优先级，不和首屏封面抢");
  // 小图标在屏下，不随首屏一起拉。
  for (const name of ["file-pdf", "file-dmg", "file-zip", "installer-icon"]) {
    assert.match(body, new RegExp(`<img src="/assets/${name}\\.png"[^>]*loading="lazy"`), `${name} 在屏下，应延后加载`);
    assert.match(body, new RegExp(`<img src="/assets/${name}\\.png"[^>]*width="192" height="192"`), `${name} 必须声明尺寸，避免懒加载时版面跳动`);
  }
});

test("the second scene is a looping video that waits for the viewer, keeps a poster, and has a still frame for reduced motion", () => {
  const body = page("1.4.104", 27_472_418);
  const video = body.match(/<video id="sv2"[^>]*>[\s\S]*?<\/video>/)?.[0] || "";
  assert.ok(video, "第 2 张卖点图应是 id=sv2 的视频");
  assert.match(video, /muted loop playsinline/, "无声循环内联播放");
  assert.match(video, /preload="none"/, "没滚到就不下载");
  assert.doesNotMatch(video, /autoplay/, "播放时机交给脚本");
  assert.match(video, /width="2940" height="1912"/, "写明宽高，加载前后版面不跳动，也与前后两张等宽");
  assert.doesNotMatch(video, /\sposter=/, "不能直接写 poster 属性，否则封面随首屏一起下载");
  assert.match(video, /data-poster="\/assets\/scene-2-alert-poster\.webp(?:\?v=[0-9a-f]{10})?"/, "封面地址（构建后带指纹，模板里不带）");
  const posterSet = video.match(/data-posterset="([^"]+)"/)?.[1] || "";
  assert.deepEqual(posterSet.split(", ").map(item => item.split(" ")[1]), ["720w", "1280w", "2100w", "2940w"], "封面也分档");
  assert.ok(posterSet.split(", ").every(item => /^\/assets\/scene-2-alert-poster(?:-\d+)?\.webp(?:\?v=[0-9a-f]{10})? \d+w$/.test(item)), "每一档封面的地址形状");
  const sources = [...video.matchAll(/<source ([^>]*)>/g)].map(match => match[1]);
  assert.equal(sources.length, 4);
  assert.ok(sources.every(attrs => !/\ssrc=|^src=/.test(attrs) && /data-src="\/assets\/scene-2-alert[^"]*\.(?:mp4|webm)(?:\?v=[0-9a-f]{10})?"/.test(attrs)), "四个源都只有 data-src");
  assert.deepEqual(sources.map(attrs => attrs.match(/data-tier="(\w)"/)[1]), ["s", "s", "l", "l"], "每档里 mp4 在前 webm 在后");
  assert.match(sources[0], /scene-2-alert-1470\.mp4/);
  assert.match(sources[1], /scene-2-alert-1470\.webm/);
  assert.match(sources[2], /scene-2-alert\.mp4/);
  assert.match(sources[3], /scene-2-alert\.webm/);
  assert.match(video, /<video id="sv2" hidden /, "脚本接管前视频是隐藏的");
  assert.ok(video.indexOf("video/mp4") < video.indexOf("video/webm"), "Safari 的 HEVC 源要排在 WebM 前面");
  assert.match(video, /codecs="hvc1"/);
  assert.match(video, /aria-label="[^"]*到价[^"]*真实分钟线[^"]*示意数据[^"]*"/, "读屏用户能听到画面讲了什么、数据是真实分钟线回放、整体是示意");
  assert.match(body, /<figure class="sc-shot" id="s2"><video id="sv2"/, "容器 id=s2 是脚本观察的对象");
  const still = body.match(/<img class="lz" id="ss2"[^>]*>/)?.[0] || "";
  assert.match(still, /data-still="\/assets\/scene-2-alert\.webp(?:\?v=[0-9a-f]{10})?"/, "静止图的真地址只存在 data-still 里");
  assert.match(still, /data-stillset="[^"]*720w[^"]*1280w[^"]*2100w[^"]*2940w"/, "静止图也分档");
  assert.match(still, /alt="[^"]*到价[^"]*"/, "静止图有替代文字");
  assert.match(still, /width="2940" height="1912"/);
  assert.doesNotMatch(still, /\ssrc="\/assets\/|\ssrcset=/, "静止图加载时只是占位");
  assert.match(body, /<noscript><img src="\/assets\/scene-2-alert\.webp(?:\?v=[0-9a-f]{10})?"[^>]*width="2940" height="1912"[^>]*alt="[^"]*到价[^"]*"><\/noscript>/, "没有脚本时：视频是隐藏的，改显静止图");
  assert.equal((body.match(/id="sv2"/g) || []).length, 1);
  assert.equal((body.match(/id="s2"/g) || []).length, 1);
  assert.ok(body.indexOf('id="s2"') < body.indexOf('id="s4"'), "第 2 张在第 4 张前面，版面顺序不变");
  assert.doesNotMatch(body, /<img src="\/assets\/scene-2-alert\.webp[^>]*>(?!<\/noscript>)/, "第 2 张不能再是不会动的普通图片");
});

test("the fourth scene is a looping video that waits for the viewer, keeps a poster, and has a still frame for reduced motion", () => {
  const body = page("1.4.104", 27_472_418);
  const video = body.match(/<video id="sv"[^>]*>[\s\S]*?<\/video>/)?.[0] || "";
  assert.ok(video, "第 4 张卖点图应是 id=sv 的视频");
  assert.match(video, /muted loop playsinline/, "无声循环内联播放，手机和 Safari 才不会弹全屏");
  assert.match(video, /preload="none"/, "没滚到就不下载：四千像素的视频合计约 10MB，不能随首屏一起拉");
  assert.doesNotMatch(video, /autoplay/, "播放时机交给脚本（滚进屏幕才播），不能写 autoplay");
  assert.match(video, /width="2940" height="1912"/, "写明宽高，加载前后版面不跳动");
  // 封面约 300KB：写成 poster 属性浏览器会随首屏就拉，所以先放 data-poster，接近视野时由脚本换成 poster。
  assert.doesNotMatch(video, /\sposter=/, "不能直接写 poster 属性，否则封面随首屏一起下载");
  assert.match(video, /data-poster="\/assets\/scene-4-hide-poster\.webp"/, "接近视野时脚本把它换成 poster，与视频第一帧一致");
  const posterSet = video.match(/data-posterset="([^"]+)"/)?.[1] || "";
  assert.deepEqual(posterSet.split(", ").map(item => item.split(" ")[1]), ["720w", "1280w", "2100w", "2940w"], "封面也分档，按屏幕挑");
  // 视频分小档（1470 宽，手机和普通屏）与大档（2940 宽，高清屏）。源不写 src：写了浏览器在解析时就会挑一个，preload=none 也拦不住它去读元数据之外的东西。
  const sources = [...video.matchAll(/<source ([^>]*)>/g)].map(match => match[1]);
  assert.equal(sources.length, 4);
  assert.ok(sources.every(attrs => !/\ssrc=|^src=/.test(attrs) && /data-src="\/assets\/scene-4-hide[^"]*\.(?:mp4|webm)\?v=[0-9a-f]{10}"|data-src="\/assets\/scene-4-hide[^"]*\.(?:mp4|webm)"/.test(attrs)), "四个源都只有 data-src");
  assert.deepEqual(sources.map(attrs => attrs.match(/data-tier="(\w)"/)[1]), ["s", "s", "l", "l"], "每档里 mp4 在前 webm 在后");
  assert.match(sources[0], /scene-4-hide-1470\.mp4/);
  assert.match(sources[1], /scene-4-hide-1470\.webm/);
  assert.match(sources[2], /scene-4-hide\.mp4/);
  assert.match(sources[3], /scene-4-hide\.webm/);
  assert.match(video, /<video id="sv" hidden /, "脚本接管前视频是隐藏的，占位由静止图的占位图撑着");
  assert.ok(video.indexOf("video/mp4") < video.indexOf("video/webm"), "Safari 的 HEVC 源要排在 WebM 前面，Chrome 会跳过它");
  assert.match(video, /codecs="hvc1"/, "HEVC 要标 hvc1，Safari 才认");
  assert.match(video, /aria-label="[^"]*自动收进程序坞[^"]*示意数据[^"]*"/, "读屏用户能听到画面讲了什么、是示意数据");
  assert.match(body, /<figure class="sc-shot" id="s4"><video id="sv"/, "容器 id=s4 是脚本观察的对象");
  const still = body.match(/<img class="lz" id="ss"[^>]*>/)?.[0] || "";
  assert.match(still, /data-still="\/assets\/scene-4-hide\.webp"/, "静止图的真地址只存在 data-still 里，静态模式才由脚本换上");
  assert.match(still, /data-stillset="[^"]*720w[^"]*1280w[^"]*2100w[^"]*2940w"/, "静止图也分档");
  assert.match(still, /alt="[^"]*收进程序坞[^"]*"/, "静止图有替代文字");
  assert.match(still, /width="2940" height="1912"/);
  assert.doesNotMatch(still, /\ssrc="\/assets\/|\ssrcset=/, "静止图加载时只是占位，不然视频用户也会白下 350KB");
  assert.match(body, /<noscript><img src="\/assets\/scene-4-hide\.webp"[^>]*width="2940" height="1912"[^>]*alt="[^"]*收进程序坞[^"]*"><\/noscript>/, "没有脚本时：视频是隐藏的，改显静止图");
  assert.equal((body.match(/id="sv"/g) || []).length, 1);
  assert.doesNotMatch(body, /<img src="\/assets\/scene-4-hide\.webp"[^>]*>(?!<\/noscript>)/, "第四张不能再是不会动的普通图片");
});

test("the footer links to a statistics note that states what is stored and for how long", async () => {
  const body = page("1.4.104", 27_472_418);
  assert.match(body, /<a href="\/privacy">统计说明<\/a>/);
  const context = env("secret");
  const response = await worker.fetch(request("/privacy"), context);
  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type"), /text\/html/);
  assert.equal(response.headers.get("x-frame-options"), "DENY");
  const note = await response.text();
  // 个人信息保护法第 17 条要求事前告知的要素：处理者、目的、方式与内容、保存期限、行使权利的渠道。
  assert.match(note, /处理者：[^。]*。目的：统计网页下载次数/);
  // 公开源码导出会拒绝正文里出现账号里的数字（它与旧的个人号码同形）；账号只能出现在 GitHub 地址里。
  const owner = (note.match(/github\.com\/(\d+)-/) || [])[1];
  assert.ok(owner, "说明页里应有指向发行页的链接，账号数字只在链接里");
  assert.doesNotMatch(note.replaceAll(/https:\/\/github\.com\/\d+-[A-Za-z0-9-]+/g, "https://github.com/owner"), new RegExp(owner), "账号数字不能出现在链接以外的正文里");
  assert.match(note, /只打开本页不会保存任何标识/, "说明页必须讲清打开页面不存标识");
  assert.match(note, /点击下载时，浏览器才会保存一个随机生成的标识/);
  assert.match(note, /记录版本、文件、时间，以及该标识的哈希值/);
  assert.match(note, /保存 30 天/);
  assert.match(note, /同一浏览器在 60 秒内重复下载同一文件只记录一次/);
  assert.match(note, /自动访问不写入统计，也不会创建 cookie/);
  assert.match(note, /不保存 IP、账号、设备信息或浏览器类型/);
  assert.match(note, /href="https:\/\/github\.com\/[^"]+\/issues"/, "必须给出行使权利的联系渠道");
  assert.doesNotMatch(note, /匿名/, "哈希后的标识仍能对应到同一个浏览器，不能叫匿名");
  assert.equal((await worker.fetch(request("/privacy", { method: "HEAD" }), context)).body, null);
  assert.equal(context.DB.inserted.length, 0, "看说明页不产生下载记录");
});

test("each public asset is registered with an origin and licence status", async () => {
  const { readdirSync, readFileSync, statSync } = await import("node:fs");
  const { join } = await import("node:path");
  const assetsDir = fileURLToPath(new URL("../public/assets/", import.meta.url));
  const assets = readdirSync(assetsDir).filter(name => statSync(join(assetsDir, name)).isFile());
  const register = readFileSync(fileURLToPath(new URL("../ASSETS.md", import.meta.url)), "utf8");
  for (const asset of assets) {
    // 必须是登记表里的一行（行首 | `文件名` |）；文档别处顺口提到文件名不算登记。
    assert.ok(register.split("\n").some(line => line.startsWith(`| \`${asset}\` |`)), `${asset} 没有来源登记`);
  }
  // 这三类素材现在就在 public/ 里：登记表必须如实写“没有取得授权”，不能写成已经没事。
  assert.match(register, /未取得授权的素材[\s\S]*真实股票行情/, "必须点名真实行情没有授权");
  assert.match(register, /未取得授权的素材[\s\S]*苹果素材/, "必须点名苹果素材没有授权");
  // 第三方影视画面已在 2026-10-28 换成 CC0 壁纸：登记里不应再残留需要署名的说法，否则登记与图片对不上。
  assert.doesNotMatch(register, /Sintel|CC BY 3\.0|Blender Foundation/, "第三张图已不含影视画面，登记里不该再写需要署名的第三方画面");
  assert.match(register, /公开的 GPL 源码快照/, "必须写明这些文件会随公开快照分发");
});

test("every restored file without clearance is marked as such in its own row, and the original sources are named", async () => {
  const { readFileSync } = await import("node:fs");
  const register = readFileSync(fileURLToPath(new URL("../ASSETS.md", import.meta.url)), "utf8");
  const rows = name => register.split("\n").find(line => line.startsWith(`| \`${name}\` |`)) || "";
  for (const name of ["hero-replay-60fps.webm", "hero-replay-60fps-hevc.mov", "hero-replay-poster.webp",
    "scene-1-switch.webp", "scene-2-alert.webp", "scene-3-fullscreen.webp", "scene-4-hide.webp", "scene-4-hide-poster.webp",
    "scene-4-hide.mp4", "scene-4-hide.webm", "scene-2-alert-poster.webp", "scene-2-alert.mp4", "scene-2-alert.webm",
    "scene-2-alert-1470.mp4", "scene-2-alert-1470.webm", "file-pdf.png", "file-dmg.png", "file-zip.png"]) {
    assert.match(rows(name), /未取得授权/, `${name} 的登记行必须写明没有授权`);
  }
  assert.match(rows("scene-3-fullscreen.webp"), /壁纸 13/, "第三张必须写明用的是哪张壁纸");
  assert.doesNotMatch(rows("scene-3-fullscreen.webp"), /Sintel/, "第三张已不含影视画面");
  assert.match(rows("hero-replay-60fps.webm"), /真实分钟线/, "视频必须写明是真实行情");
  for (const name of ["landing.css", "landing.js", "atmo.svg", "installer-icon.png"]) {
    assert.doesNotMatch(rows(name), /未取得授权/, `${name} 是本项目自己的东西`);
  }
});

test("the restored hero video's PingFang SC rendering is disclosed in the register", async () => {
  const { readFileSync } = await import("node:fs");
  const register = readFileSync(fileURLToPath(new URL("../ASSETS.md", import.meta.url)), "utf8");
  assert.match(register, /苹方（PingFang SC）渲染，网站图片是否允许使用该字体未核实/, "字体风险必须如实写明，不能悄悄回到系统字体");
  assert.doesNotMatch(register, /Noto Sans CJK SC.*已重渲|中文用 Noto/, "视频不是用开源字体重渲的，不能沿用上一版的说法");
});

test("versions compare numerically and a stale cache never beats the build's own version", async () => {
  assert.equal(compareVersions("1.4.10", "1.4.9"), 1, "按数字比，不按字符串");
  assert.equal(compareVersions("1.4.9", "1.4.10"), -1);
  assert.equal(compareVersions("1.4.106", "1.4.106"), 0);
  assert.equal(compareVersions("2.0.0", "1.99.99"), 1);
  const original = globalThis.caches;
  try {
    const cacheWith = version => ({ default: { match: async () => ({ json: async () => ({ version }) }), put: async () => {} } });
    globalThis.caches = cacheWith("1.4.103");
    assert.equal(await cachedLatestVersion("1.4.106"), "1.4.106", "缓存里是上一版清单时，仍显示刚部署的这一版");
    globalThis.caches = cacheWith("1.4.107");
    assert.equal(await cachedLatestVersion("1.4.106"), "1.4.107", "清单已前进时跟着前进");
    globalThis.caches = cacheWith("1.4.106");
    assert.equal(await cachedLatestVersion("1.4.106"), "1.4.106");
  } finally {
    if (original === undefined) delete globalThis.caches;
    else globalThis.caches = original;
  }
});

test("the size belongs to the built version only", () => {
  assert.equal(dmgBytesFor("1.4.106", "1.4.106", 27_472_418), 27_472_418);
  assert.equal(dmgBytesFor("1.4.107", "1.4.106", 27_472_418), null, "清单前进后不能拿旧版的大小");
  assert.equal(dmgBytesFor("1.4.106", "1.4.106", "__CURRENT_DMG_BYTES__"), null, "没注入大小就不显示");
  assert.equal(dmgBytesFor("1.4.106", "1.4.106", 0), null);
});

test("the landing page alone drops inline styles from its policy and carries the trademark note", async () => {
  const context = env("secret");
  const landing = (await worker.fetch(request("/"), context)).headers.get("content-security-policy");
  assert.match(landing, /style-src 'self';/);
  assert.doesNotMatch(landing, /unsafe-inline/, "首页没有内联样式，策略里不留 unsafe-inline");
  const privacy = (await worker.fetch(request("/privacy"), context)).headers.get("content-security-policy");
  assert.match(privacy, /style-src 'self' 'unsafe-inline'/, "说明页仍用内联 <style>");
  const body = page("1.4.104", 27_472_418);
  assert.doesNotMatch(body, /\sstyle=/, "首页不能有内联 style 属性，否则收紧后会丢样式");
  assert.match(body, /Mac 和 macOS 是 Apple Inc\. 在美国及其他国家和地区的商标/);
  assert.match(body, /与 Apple 无关联/);
});

test("only the build's own version may show the build's DMG size", async () => {
  const context = env("secret");
  const response = await worker.fetch(request("/"), context, { waitUntil: () => {} });
  const body = await response.text();
  assert.equal(response.status, 200);
  assert.match(body, /<span class="i">__CURRENT_VERSION__[^<]*<\/span>|前往发布页/);
  assert.doesNotMatch(body, /MB</, "未注入大小的源码态不能显示大小");
});

test("the landing page follows the published manifest and falls back safely", async () => {
  const original = globalThis.fetch;
  try {
    globalThis.fetch = async () => ({ ok: true, json: async () => ({ version: "1.4.105" }) });
    assert.equal(await latestVersion("1.4.104"), "1.4.105");
    globalThis.fetch = async () => ({ ok: false });
    assert.equal(await latestVersion("1.4.104"), "1.4.104");
    globalThis.fetch = async () => { throw new Error("offline"); };
    assert.equal(await latestVersion("1.4.104"), "1.4.104");
    assert.equal(await latestVersion("__CURRENT_VERSION__"), "__CURRENT_VERSION__");
  } finally {
    globalThis.fetch = original;
  }
});

test("a cold or warm version cache never blocks the landing page", async () => {
  const originalCaches = globalThis.caches;
  try {
    delete globalThis.caches;
    assert.equal(await cachedLatestVersion("1.4.104", { waitUntil: () => {} }), "1.4.104");
    globalThis.caches = {
      default: {
        match: async () => ({ json: async () => ({ version: "1.4.105" }) }),
        put: async () => {},
      },
    };
    assert.equal(await cachedLatestVersion("1.4.104"), "1.4.105");
  } finally {
    if (originalCaches === undefined) delete globalThis.caches;
    else globalThis.caches = originalCaches;
  }
});

test("health distinguishes a reachable worker from a provisioned download database", async () => {
  const context = env("secret");
  const healthy = await worker.fetch(request("/health"), context);
  assert.equal(healthy.status, 200);
  const healthyBody = await healthy.json();
  assert.equal(healthyBody.database, true);
  assert.equal(healthyBody.build_version, "__CURRENT_VERSION__");

  context.DB.prepare = () => ({ first: async () => ({ name: "other_table" }) });
  const missingTable = await worker.fetch(request("/health"), context);
  assert.equal((await missingTable.json()).database, false);

  context.DB.prepare = () => ({ bind: () => ({ first: async () => { throw new Error("no_db"); } }) });
  const unavailable = await worker.fetch(request("/health"), context);
  assert.equal((await unavailable.json()).database, false);
});

test("HEAD requests to the landing page and health do not look like 404s", async () => {
  const context = env("secret");
  assert.equal((await worker.fetch(request("/", { method: "HEAD" }), context)).status, 200);
  assert.equal((await worker.fetch(request("/health", { method: "HEAD" }), context)).status, 200);
});

test("robots and favicon requests do not become visible 404 noise", async () => {
  const context = env("secret");
  const robots = await worker.fetch(request("/robots.txt"), context);
  assert.equal(robots.status, 200);
  assert.match(await robots.text(), /Disallow: \//);
  assert.equal((await worker.fetch(request("/favicon.ico"), context)).status, 204);
});

test("a public download is recorded once and receives a 30-day cookie", async () => {
  const context = env("secret");
  const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip"), context);
  assert.equal(response.status, 302);
  assert.match(response.headers.get("location"),
    /^https:\/\/github\.com\/[^/]+\/StockFloat-TargetPrice-Releases\/releases\/download\//);
  assert.match(response.headers.get("set-cookie"), /Max-Age=2592000/);
  assert.equal(context.DB.inserted.length, 1);
  assert.equal(context.DB.inserted[0][4], "public");
});

test("a non-Mac public installer request is refused without redirecting or recording a download", async () => {
  const context = env("secret");
  const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", {
    headers: { "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36" },
  }), context);
  assert.equal(response.status, 403);
  assert.equal(response.headers.get("location"), null);
  assert.equal(response.headers.get("set-cookie"), null);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const body = await response.text();
  assert.match(body, /暂不支持此设备下载/);
  assert.match(body, /手机、平板以及 Windows、Linux 设备暂时无法安装/);
  assert.equal(context.DB.inserted.length, 0);
});

test("installer device policy preserves non-Mac HEAD, automated, and authorized redirects without side effects", async () => {
  const nonMac = { "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36" };
  const context = env("secret");
  const head = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { method: "HEAD", headers: nonMac }), context);
  assert.equal(head.status, 302);
  assert.equal(head.headers.get("location"), releaseUrl("1.4.104", "Skyrocket-V1.4.104.dmg"));
  assert.equal(context.DB.inserted.length, 0);
  for (const headers of [{ ...nonMac, "user-agent": "Googlebot/2.1" }, { ...nonMac, "user-agent": "curl/8.7.1" }, { ...nonMac, purpose: "prefetch" }]) {
    const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { headers }), context);
    assert.equal(response.status, 302);
    assert.equal(response.headers.get("set-cookie"), null);
    assert.equal(response.headers.get("location"), releaseUrl("1.4.104", "Skyrocket-V1.4.104.dmg"));
  }
  const owner = await ownerCookie("secret");
  for (const headers of [{ ...nonMac, "x-skyrocket-check": "secret" }, { ...nonMac, cookie: `skyrocket_check=${owner}` }]) {
    const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { headers }), context);
    assert.equal(response.status, 302);
    assert.equal(response.headers.get("location"), releaseUrl("1.4.104", "Skyrocket-V1.4.104.dmg"));
  }
  assert.equal(context.DB.inserted.length, 2, "授权旁路仍走 release-check 统计通路");
  assert.equal(context.DB.inserted[0][4], "release-check");
  assert.equal(context.DB.inserted[1][4], "release-check");
});

test("non-Mac requests keep auxiliary source and checksum downloads available", async () => {
  const context = env("secret");
  const headers = { "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36" };
  for (const asset of ["Skyrocket-1.4.104-source.zip", "Skyrocket-1.4.104-SHA256SUMS.txt"]) {
    const response = await worker.fetch(request(`/download?version=1.4.104&asset=${asset}`, { headers }), context);
    assert.equal(response.status, 302, asset);
  }
  assert.equal(context.DB.inserted.length, 2);
});

test("a returning anonymous visitor keeps the same identifier and gets no new cookie", async () => {
  const context = env("secret");
  const first = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip"), context);
  const cookie = first.headers.get("set-cookie").split(";")[0];
  const second = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", {
    headers: { cookie },
  }), context);
  assert.equal(second.status, 302);
  assert.equal(second.headers.get("set-cookie"), null);
  assert.equal(context.DB.inserted[0][7], context.DB.inserted[1][7]);
});


test("repeat clicks still redirect but record once per browser, file and minute", async () => {
  const context = env("secret");
  const first = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"), context);
  const cookie = first.headers.get("set-cookie").split(";")[0];
  const second = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { headers: { cookie } }), context);
  assert.equal(first.status, 302);
  assert.equal(second.status, 302, "去重只影响统计，不能拦下载");
  assert.equal(context.DB.inserted.length, 1, "同一浏览器一分钟内同一文件只记一次");
  const now = new Date("2026-10-27T14:00:15Z");
  const sameMinute = await downloadEventId("visitor", "public", "1.4.104", "Skyrocket-V1.4.104.dmg", now);
  const nextMinute = await downloadEventId("visitor", "public", "1.4.104", "Skyrocket-V1.4.104.dmg", new Date("2026-10-27T14:01:00Z"));
  const otherAsset = await downloadEventId("visitor", "public", "1.4.104", "Skyrocket-1.4.104-macos.zip", now);
  assert.notEqual(sameMinute, nextMinute, "下一分钟重新下载可计数");
  assert.notEqual(sameMinute, otherAsset, "不同文件独立计数");
});

test("explicit automated requests redirect without storing cookies or statistics", async () => {
  const context = env("secret");
  for (const headers of [
    { "user-agent": "Googlebot/2.1" },
    { "user-agent": "curl/8.7.1" },
    { purpose: "prefetch" },
  ]) {
    const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { headers }), context);
    assert.equal(response.status, 302, "自动访问也必须能拿到官方地址");
    assert.equal(response.headers.get("set-cookie"), null, "自动访问不创建访客 cookie");
  }
  assert.equal(context.DB.inserted.length, 0, "自动访问不污染下载统计");
  assert.equal(isAutomatedRequest(request("/download", { headers: { "user-agent": "Mozilla/5.0" } })), false, "普通浏览器不误判");
  assert.equal(isAutomatedRequest(request("/download", { headers: { "user-agent": "CUBOT/1.0" } })), false, "不能按裸 bot 子串误伤手机型号");
});

test("release checks require the configured token and cannot be forged by a query parameter", async () => {
  const context = env("secret");
  const denied = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip&route=release-check"), context);
  assert.equal(denied.status, 403);
  assert.equal(context.DB.inserted.length, 0);

  const accepted = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip&route=release-check", {
    headers: { "x-skyrocket-check": "secret" },
  }), context);
  assert.equal(accepted.status, 302);
  assert.equal(context.DB.inserted[0][4], "release-check");
});

test("a missing server-side token fails loudly for release checks but not for public downloads", async () => {
  const context = env("");
  const check = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip&route=release-check"), context);
  assert.equal(check.status, 503);
  const publicResponse = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip"), context);
  assert.equal(publicResponse.status, 302);
});

// 机主 Cookie 里放的是由令牌派生的值，不是令牌本身；测试里按同一规则自己算一遍，不去读产品内部函数。
async function ownerCookie(token) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`skyrocket-owner-cookie:${token}`));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
}

test("the owner cookie keeps manual clicks out of the public count", async () => {
  const hex = "a".repeat(64);
  const context = env(hex);
  // 首页链接不带 route，机主点下去也必须算内部通路（上一轮就是漏在这里）。
  const mine = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", {
    headers: { cookie: `skyrocket_check=${await ownerCookie(hex)}` },
  }), context);
  assert.equal(mine.status, 302);
  assert.equal(context.DB.inserted[0][4], "release-check");
  const headerOnly = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip", {
    headers: { "x-skyrocket-check": hex },
  }), context);
  assert.equal(headerOnly.status, 302);
  assert.equal(context.DB.inserted[1][4], "release-check");
  const visitor = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-SHA256SUMS.txt"), context);
  assert.equal(visitor.status, 302);
  assert.equal(context.DB.inserted[2][4], "public");
  const forged = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", {
    headers: { cookie: "skyrocket_check=" + "b".repeat(64) },
  }), context);
  assert.equal(forged.status, 302);
  assert.equal(context.DB.inserted[3][4], "public");
});

test("HEAD responses never carry a body, including the error pages", async () => {
  const context = env("secret");
  for (const path of ["/", "/health", "/download?version=1.4.104&asset=other.zip",
                      "/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg&route=release-check"]) {
    const response = await worker.fetch(request(path, { method: "HEAD" }), context);
    assert.equal(response.body, null, `${path} 的 HEAD 带了正文`);
  }
  assert.equal(context.DB.inserted.length, 0);
});

test("the stats window cannot exceed the retention period", async () => {
  const context = env("secret");
  const response = await worker.fetch(request("/stats?days=90", {
    headers: { authorization: "Basic " + btoa("owner:secret") },
  }), context);
  const body = await response.text();
  assert.match(body, /近 30 天/);
  assert.doesNotMatch(body, /近 90 天/);
});

test("the owner route needs the same credential and hands back the cookie", async () => {
  const context = env("secret");
  assert.equal((await worker.fetch(request("/owner"), context)).status, 401);
  const granted = await worker.fetch(request("/owner", {
    headers: { authorization: "Basic " + btoa("owner:secret") },
  }), context);
  assert.equal(granted.status, 302);
  assert.equal(granted.headers.get("location"), "/");
  const cookie = granted.headers.get("set-cookie");
  assert.match(cookie, /^skyrocket_check=[a-f0-9]{64}; .*HttpOnly/);
  assert.equal(cookie.split(";")[0], `skyrocket_check=${await ownerCookie("secret")}`, "Cookie 是派生值");
  assert.doesNotMatch(cookie, /=secret(;|$)/, "令牌原文不能出现在 Cookie 里");
});

test("the owner cookie round-trips, and the raw token is no longer accepted as a cookie", async () => {
  const token = "c".repeat(64);
  const context = env(token);
  const granted = await worker.fetch(request("/owner", { headers: { authorization: "Basic " + btoa(`owner:${token}`) } }), context);
  const cookie = granted.headers.get("set-cookie").split(";")[0];
  assert.doesNotMatch(cookie, new RegExp(token), "Cookie 里不含令牌");
  const viaCookie = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { headers: { cookie } }), context);
  assert.equal(viaCookie.status, 302);
  assert.equal(context.DB.inserted.at(-1)[4], "release-check", "/owner 发的 Cookie 能把手点算进内部通路");
  const rawAsCookie = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg", { headers: { cookie: `skyrocket_check=${token}` } }), context);
  assert.equal(rawAsCookie.status, 302);
  assert.equal(context.DB.inserted.at(-1)[4], "public", "令牌原文放进 Cookie 不再通过");
  const header = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip", { headers: { "x-skyrocket-check": token } }), context);
  assert.equal(header.status, 302);
  assert.equal(context.DB.inserted.at(-1)[4], "release-check", "发布验收脚本走请求头，仍用真实令牌");
});

test("invalid input and unsupported methods are rejected without redirecting", async () => {
  const context = env("secret");
  assert.equal((await worker.fetch(request("/download?version=1.4.104&asset=anything.zip"), context)).status, 400);
  assert.equal((await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip&route=other"), context)).status, 400);
  assert.equal((await worker.fetch(request("/download", { method: "POST" }), context)).status, 405);
});

test("a HEAD probe gets the redirect without creating a download event", async () => {
  const context = env("secret");
  const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip", { method: "HEAD" }), context);
  assert.equal(response.status, 302);
  assert.match(response.headers.get("location"), /^https:\/\/github\.com\//);
  assert.equal(context.DB.inserted.length, 0);
});

test("failureResponse preserves HEAD, automated, release-check, device, and invalid-download contracts", async () => {
  const asset = "Skyrocket-V1.4.104.dmg";
  const nonMacHeaders = { "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)" };
  const failing = (request, context = {}) => failureResponse(request, new Error("unexpected"), context);

  const head = failing(request(`/download?version=1.4.104&asset=${asset}`, { method: "HEAD", headers: nonMacHeaders }));
  assert.equal(head.status, 302, "部署探测的 HEAD 不能被设备门控误伤");
  assert.equal(head.headers.get("location"), releaseUrl("1.4.104", asset));

  const automated = failing(request(`/download?version=1.4.104&asset=${asset}`, {
    headers: { ...nonMacHeaders, "user-agent": "curl/8.7.1" },
  }));
  assert.equal(automated.status, 302, "明确自动访问在异常时仍要拿到官方地址");
  assert.equal(automated.headers.get("location"), releaseUrl("1.4.104", asset));

  const releaseCheck = failing(request(`/download?version=1.4.104&asset=${asset}`, {
    headers: { ...nonMacHeaders, "x-skyrocket-check": "secret" },
  }), { downloadRoute: "release-check" });
  assert.equal(releaseCheck.status, 500, "有效发布验收不能因异常被伪装成成功");
  assert.equal(releaseCheck.headers.get("location"), null);

  const nonMac = failing(request(`/download?version=1.4.104&asset=${asset}`, { headers: nonMacHeaders }));
  assert.equal(nonMac.status, 403, "普通非 Mac 安装下载应显示设备拒绝页");
  assert.equal(nonMac.headers.get("location"), null);

  const mac = failing(request(`/download?version=1.4.104&asset=${asset}`, { headers: { "user-agent": MAC_DESKTOP_USER_AGENT } }));
  assert.equal(mac.status, 302, "普通 Mac 下载的异常兜底仍应跳转官方下载");
  assert.equal(mac.headers.get("location"), releaseUrl("1.4.104", asset));

  const invalid = failing(request("/download?version=9.9.9&asset=evil.dmg", { headers: nonMacHeaders }));
  assert.equal(invalid.status, 500, "非法 asset 不能借异常兜底拿到跳转");
  assert.equal(invalid.headers.get("location"), null);
});


test("a database failure never blocks the official download", async () => {
  const context = env("secret");
  context.DB.failInsert = true;
  const response = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip"), context);
  assert.equal(response.status, 302);
  assert.match(response.headers.get("location"), /^https:\/\/github\.com\//);
});

test("merely opening the landing page sets no cookie and records nothing", async () => {
  const context = env("secret");
  for (const path of ["/", "/index.html", "/privacy"]) {
    const response = await worker.fetch(request(path), context);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("set-cookie"), null, `${path} 不能在打开时设置 cookie`);
  }
  assert.equal(context.DB.inserted.length, 0);
});

test("the identifier is first written by the download click, then reused", async () => {
  const context = env("secret");
  await worker.fetch(request("/"), context);
  const first = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"), context);
  assert.equal(first.status, 302);
  assert.match(first.headers.get("set-cookie"), /skyrocket_download_id=[A-Za-z0-9-]{36}/);
  assert.equal(context.DB.inserted.length, 1);
  const cookie = first.headers.get("set-cookie").split(";")[0];
  // 换一个文件再点：同一文件一分钟内的重复点击会被去重，这里要观察的是"同一个浏览器标识被沿用"。
  const again = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-1.4.104-macos.zip", { headers: { cookie } }), context);
  assert.equal(again.headers.get("set-cookie"), null, "已有标识就沿用，不重复下发");
  const hashes = context.DB.inserted.map(row => row[row.length - 1]);
  assert.equal(hashes[0], hashes[1], "同一浏览器两次点击对应同一个哈希");
});

test("every HTML and JSON response carries the isolation headers", async () => {
  const context = env("secret");
  for (const path of ["/", "/privacy", "/health", "/stats", "/nope", "/download?version=bad&asset=x"]) {
    const response = await worker.fetch(request(path), context);
    assert.match(response.headers.get("permissions-policy"), /camera=\(\)/, `${path} 缺 permissions-policy`);
    assert.match(response.headers.get("permissions-policy"), /geolocation=\(\)/);
    assert.equal(response.headers.get("cross-origin-opener-policy"), "same-origin", `${path} 缺 COOP`);
    assert.equal(response.headers.get("cross-origin-resource-policy"), "same-origin", `${path} 缺 CORP`);
    assert.match(response.headers.get("strict-transport-security"), /^max-age=\d{7,}$/, `${path} 缺 HSTS`);
    assert.doesNotMatch(response.headers.get("strict-transport-security"), /includeSubDomains|preload/, "不替整个域名做主");
  }
});

test("landing uses a short browser and edge cache while privacy stays fresh and stateful routes stay no-store", async () => {
  const context = env("secret");
  const landing = await worker.fetch(request("/"), context);
  assert.equal(landing.headers.get("cache-control"), landingCacheControl());
  assert.match(landing.headers.get("cache-control"), /^public, max-age=60, s-maxage=300, stale-while-revalidate=60$/,
    "首页浏览器缓存 60 秒，边缘缓存 5 分钟");
  assert.equal(landing.headers.get("set-cookie"), null);
  const privacy = await worker.fetch(request("/privacy"), context);
  assert.equal(privacy.headers.get("cache-control"), "no-cache", "说明页不进共享边缘缓存");
  assert.equal(privacy.headers.get("set-cookie"), null);
  for (const path of ["/health", "/stats", "/nope", "/download?version=bad&asset=x", "/robots.txt"]) {
    assert.equal((await worker.fetch(request(path), context)).headers.get("cache-control"), "no-store", path);
  }
  const redirect = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"), context);
  assert.equal(redirect.headers.get("cache-control"), "no-store");
});

test("unsupported methods on known paths get 405 with Allow, unknown paths stay 404", async () => {
  const context = env("secret");
  for (const path of ["/", "/privacy", "/health", "/robots.txt", "/stats", "/owner", "/assets/landing.css", "/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"]) {
    for (const method of ["POST", "PUT", "DELETE", "OPTIONS"]) {
      const response = await worker.fetch(request(path, { method }), context);
      assert.equal(response.status, 405, `${method} ${path}`);
      assert.equal(response.headers.get("allow"), "GET, HEAD", `${method} ${path} 要带 Allow`);
    }
  }
  assert.equal(context.DB.inserted.length, 0, "被拒绝的方法不产生下载记录");
  assert.equal((await worker.fetch(request("/nope", { method: "POST" }), context)).status, 404);
});

test("an unexpected exception never shows the platform error page, and never blocks a public download", async () => {
  const exploding = { get CHECK_TOKEN() { throw new TypeError("boom"); }, DB: new FakeDB() };
  const quiet = console.error; console.error = () => {};
  try {
    const stats = await worker.fetch(request("/stats", { headers: { authorization: "Basic eA==" } }), exploding);
    assert.equal(stats.status, 500);
    assert.deepEqual(await stats.json(), { error: "internal_error" });
    assert.equal(stats.headers.get("cache-control"), "no-store");
    assert.equal(stats.headers.get("x-content-type-options"), "nosniff");
    const download = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"), exploding);
    assert.equal(download.status, 302, "统计或鉴权出问题时，官方下载照样转跳");
    assert.match(download.headers.get("location"), /^https:\/\/github\.com\/.*Skyrocket-V1\.4\.104\.dmg$/);
    const check = await worker.fetch(request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg&route=release-check"), exploding);
    assert.equal(check.status, 500, "发布验收通路不装作成功");
    const bad = await worker.fetch(request("/download?version=9.9.9&asset=evil.dmg"), exploding);
    assert.notEqual(bad.status, 302, "不合法的地址不能借兜底转跳");
  } finally { console.error = quiet; }
  const home = (await import("../src/index.mjs")).failureResponse(request("/"), new Error("x"));
  assert.equal(home.status, 503);
  assert.equal(home.headers.get("retry-after"), "60");
  assert.match(await home.text(), /github\.com\/[^"]+\/releases\/tag/, "兜底页给出官方发布页");
  const weird = (await import("../src/index.mjs")).failureResponse({ get url() { throw new Error("no url"); } }, null);
  assert.equal(weird.status, 503, "连兜底自己也出错时，仍然只回一个最小响应而不抛出");
});

// 写库被故意拦住时，如果转跳还在等它，这条会一直等下去；给它一个明确的超时，让"又等写库了"表现为红而不是挂起。
test("the redirect does not wait for the statistics write, and the cookie is still issued", { timeout: 5000 }, async () => {
  const context = env("secret");
  let release; const gate = new Promise(resolve => { release = resolve; });
  const realPrepare = context.DB.prepare.bind(context.DB);
  context.DB.prepare = sql => {
    const statement = realPrepare(sql);
    const run = statement.run;
    statement.run = async () => { if (sql.startsWith("INSERT")) await gate; return run(); };
    return statement;
  };
  const waiting = [];
  const response = await worker.fetch(
    request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"), context, { waitUntil: promise => waiting.push(promise) });
  assert.equal(response.status, 302);
  assert.match(response.headers.get("set-cookie"), /skyrocket_download_id=[A-Za-z0-9-]{36}/);
  assert.equal(context.DB.inserted.length, 0, "写库还没放行，转跳已经回来了");
  assert.equal(waiting.length, 1, "写库交给后台执行");
  release();
  await Promise.all(waiting);
  assert.equal(context.DB.inserted.length, 1, "放行后照常写入");
});

test("a failing background write is swallowed and never surfaces", async () => {
  const context = env("secret");
  context.DB.failInsert = true;
  const waiting = [];
  const quiet = console.error; console.error = () => {};
  try {
    const response = await worker.fetch(
      request("/download?version=1.4.104&asset=Skyrocket-V1.4.104.dmg"), context, { waitUntil: promise => waiting.push(promise) });
    assert.equal(response.status, 302);
    await Promise.all(waiting);
  } finally { console.error = quiet; }
  assert.equal(context.DB.inserted.length, 0);
});

test("a version newer than the latest known one is not counted, but unknown or older ones are", async () => {
  const { versionIsPlausible } = await import("../src/index.mjs");
  const never = async () => { throw new Error("不该联网"); };
  assert.equal(await versionIsPlausible("1.4.106", "1.4.106", never), true, "等于最新版");
  assert.equal(await versionIsPlausible("1.4.9", "1.4.106", never), true, "旧版本照常记，按数字比较");
  assert.equal(await versionIsPlausible("9.9.9", "1.4.106", async () => "1.4.106"), false, "刷新后仍比最新版新：灌水");
  assert.equal(await versionIsPlausible("1.4.107", "1.4.106", async () => "1.4.107"), true, "刚发新版、本地缓存还旧：刷新后确认存在");
  assert.equal(await versionIsPlausible("9.9.9", "1.4.106", async () => ""), true, "刷新也取不到时放行，宁可多记一条");
  assert.equal(await versionIsPlausible("9.9.9", "__CURRENT_VERSION__", never), true, "已知最新版本身不可信时放行");
});

// 下面这条读样式表文本：窄屏溢出、旧浏览器降级、强制配色这几类规则只有真浏览器才能量出效果，
// node 里没法渲染，所以只守"规则还在、顺序对"。效果本身用 Chrome 实测过（320 宽 scrollWidth 等于 clientWidth）。
test("the stylesheet keeps the narrow-screen fix and the fallbacks, and the fallbacks come after the rules they override", async () => {
  const { readFileSync } = await import("node:fs");
  const css = readFileSync(fileURLToPath(new URL("../public/assets/landing.css", import.meta.url)), "utf8");
  assert.match(css, /\.atmo\{[^}]*position:absolute[^}]*inset:0[^}]*overflow:hidden[^}]*pointer-events:none/, "背景装饰必须绝对定位且不接收交互，不能进入正常流推动首屏");
  assert.match(css, /\.atmo img\{[^}]*position:absolute/, "背景装饰图必须脱离正常流定位");
  assert.match(css, /@media\(forced-colors:active\)/);
  assert.match(css, /@media\(prefers-contrast:more\)/);
  assert.match(css, /@media\(prefers-reduced-motion:reduce\)\{\.win video\{display:none\}\.win \.still\{display:block\}\}/,
    "减少动态效果时必须藏视频、显示静止图");
  assert.match(css, /\.win \.still\{display:none\}/, "平时静止图是藏着的，否则会盖在视频上");
  // 第四张卖点图：视频与静止图谁显示由脚本切 hidden 属性（含减少动态效果、省流量），样式只负责三件事：
  // 隐藏态真的不占位、图和视频都按比例占住位置（占位图是 1 像素，不写比例会塌成一条线）、无脚本时藏起占位图。
  // 这条规则必须存在：视频自带的 display:block 会盖过浏览器默认的 [hidden]；它靠选择器优先级（类+属性）取胜，与书写顺序无关。
  assert.match(css, /\.sc-shot \[hidden\]\{display:none\}/, "hidden 属性要真的藏起来");
  assert.match(css, /\.sc-shot img,\.sc-shot video\{[^}]*aspect-ratio:2940\/1912/, "视频和占位图在加载前后都要占住同样的位置");
  // 无脚本时占位图留在原处撑住比例，noscript 里的真图绝对定位盖在它上面：不依赖较新的 scripting 媒体查询（旧浏览器不认它会叠成两倍高）。
  assert.match(css, /\.sc-shot\{[^}]*position:relative/, "真图要相对这个容器定位");
  assert.match(css, /\.sc-shot noscript img\{position:absolute;top:0;left:0;width:100%;height:100%;aspect-ratio:auto\}/, "无脚本时真图盖住占位框");
  assert.doesNotMatch(css, /scripting:none/, "不用 scripting 媒体查询：旧浏览器不认它");
  assert.doesNotMatch(css, /\.sc-shot \.still|\.sc-shot video\{display:none\}/, "旧的靠样式切换静止图的写法不能残留，否则会和脚本的切换打架");
  assert.doesNotMatch(css, /\.scene|\.dock|cqw/, "自绘场景已经换成整图，样式不应残留");
  // 被覆盖的基础规则以最后一条为界：降级和强制配色块必须排在它之后，否则同优先级下基础规则会赢。
  const lastBase = css.indexOf(".nojs-note{");
  assert.ok(lastBase > 0, "找不到基础规则的界标，下面的顺序判断会变成恒真");
  for (const marker of ["@media(forced-colors:active)", "@media(prefers-contrast:more)"]) {
    assert.ok(css.indexOf(marker) > lastBase, `${marker} 必须排在被它覆盖的基础规则之后，否则同优先级下基础规则会赢`);
  }
  assert.match(page("1.4.104", 27_472_418), /<noscript><p class="nojs-note">无法开始下载？<a href="https:\/\/github\.com\/[^"]+\/releases\/tag\//, "没有脚本时也要有备用下载入口");
});

test("the device dialog CSS defines panel tokens, narrow layout, focus, touch targets, motion and forced color fallbacks", async () => {
  const { readFileSync } = await import("node:fs");
  const css = readFileSync(fileURLToPath(new URL("../public/assets/landing.css", import.meta.url)), "utf8");
  assert.match(css, /--panel:/, "设备弹窗需要独立 panel token");
  assert.match(css, /\.device-dialog__panel\{[^}]*max-width/);
  assert.match(css, /\.device-dialog__panel button\{[^}]*min-width:44px[^}]*min-height:44px/);
  assert.match(css, /body\.device-dialog-open\{[^}]*overflow:hidden/);
  assert.match(css, /@media\(prefers-reduced-motion:reduce\)/);
  assert.match(css, /@media\(forced-colors:active\)/);
});


// 4 个卖点的标题与副标题上下排列、水平居中。删掉「装好后的桌面」那个 h2 之后，卖点标题要升成 h2，
// 否则页面标题层级会从 h1 直接跳到 h3，用读屏软件按标题跳转的人会少掉一级。
test("the landing page no longer shows the three removed lines, and its heading outline never skips a level", () => {
  const body = page("1.4.104", 27_472_418);
  for (const gone of ["不用输入命令", "两点都满足才能装", "装好后的桌面"]) {
    assert.ok(!body.includes(gone), `${gone} 已按要求删除，不能再出现在页面里`);
  }
  assert.doesNotMatch(body, /class="sub"/, "那两句的承载标签也不能留着空壳");
  const levels = [...body.matchAll(/<h([1-6])[\s>]/g)].map(hit => Number(hit[1]));
  assert.ok(levels.length >= 9, "标题数量不对，下面的层级检查会变成空转");
  for (let i = 1; i < levels.length; i++) {
    assert.ok(levels[i] - levels[i - 1] <= 1, `第 ${i + 1} 个标题 h${levels[i]} 紧跟在 h${levels[i - 1]} 后面，跳级了`);
  }
  const blocks = body.match(/<div class="sc-txt">[\s\S]*?<\/div>/g) || [];
  assert.equal(blocks.length, 4, "4 个卖点各有一组标题加副标题");
  for (const block of blocks) {
    assert.match(block, /^<div class="sc-txt"><h2>[^<]+<\/h2><p>[^<]+<\/p><\/div>$/, "每组都是 h2 在上、副标题 p 在下");
  }
});

// node 里没有排版引擎，量不出居中，这里只守样式表里承载「上下、居中」和「间距只作用于两个标题」的那几条写法；
// 实际排版另在无头 Chrome 里量过（卖点文字中心 = 页面中心，常见问题标题下方仍是 20px）。
test("the selling-point text stacks title over subtitle in the centre, and the 28px heading gap only reaches the two install headings", async () => {
  const { readFileSync } = await import("node:fs");
  const css = readFileSync(fileURLToPath(new URL("../public/assets/landing.css", import.meta.url)), "utf8");
  assert.match(css, /\.sc-txt\{[^}]*flex-direction:column[^}]*align-items:center[^}]*text-align:center/, "标题副标题上下排列且水平居中");
  assert.doesNotMatch(css, /\.sc-txt\{[^}]*flex-wrap/, "不能退回同一行并排");
  assert.match(css, /\.sc-txt h2\{/, "卖点标题是 h2");
  assert.doesNotMatch(css, /\.sc-txt h3/, "旧的 h3 写法不能残留");
  assert.match(css, /#install>h2,#check>h2\{margin-bottom:28px\}/, "两个安装类标题下方保持 28px");
  assert.doesNotMatch(css, /\.band>h2\{/, "不能写成对所有 band 生效：常见问题的 20px 会被盖掉");
  assert.match(css, /\.mb20\{margin-bottom:20px\}/, "常见问题标题下方的 20px 要留着");
  assert.doesNotMatch(css, /\.sub[ ,{]/, "已删除的小字行样式不能残留");
});

test("statistics days follow the Beijing calendar", () => {
  assert.equal(dayKey(new Date("2026-10-24T15:59:59Z")), "2026-10-24");
  assert.equal(dayKey(new Date("2026-10-24T16:00:00Z")), "2026-10-25");
});

test("statistics require owner authentication", async () => {
  const context = env("secret");
  assert.equal((await worker.fetch(request("/stats"), context)).status, 401);
  assert.equal((await worker.fetch(request("/stats", { headers: { authorization: "Basic " + btoa("owner:wrong") } }), context)).status, 401);
  const response = await worker.fetch(request("/stats", { headers: { authorization: "Basic " + btoa("owner:secret") } }), context);
  assert.equal(response.status, 200);
  const body = await response.text();
  assert.match(body, /近 30 天/);
  assert.match(body, /Skyrocket-V1\.4\.104\.dmg/);
  assert.match(body, /日期按北京时间/);
});

test("the scheduled cleanup deletes expired rows", async () => {
  const context = env("secret");
  let waited = null;
  await worker.scheduled({}, context, { waitUntil: promise => { waited = promise; } });
  await waited;
  assert.equal(context.DB.deleted, 1);
});
