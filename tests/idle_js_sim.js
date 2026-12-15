// tests/test_inactivity.py runs this with node (when installed): static/idle.js against a fake page,
// clock, timers and server, through CUCM's scenarios and Cisco UMB's fix (« Continue » extends).
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const SCRIPT = fs.readFileSync(process.argv[2], "utf8");

function page(opts) {
  let now = 0;
  let timers = [];
  let nextId = 1;
  const log = [];
  const listeners = {};
  const replies = [];  // queued server answers: {status, body}
  const classes = new Set();
  const box = {
    dataset: { idleLeft: String(opts.idle), maxLeft: String(opts.max), warning: "300",
      session: "https://h/ui/session", keepalive: "https://h/ui/session/keepalive",
      login: "https://h/ui/login", expired: "https://h/ui/login?expired=1" },
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) },
  };
  const doc = {
    visibilityState: "visible",
    activeElement: null,
    body: {},
    contains: () => true,
    addEventListener: (t, f) => { (listeners["doc:" + t] = listeners["doc:" + t] || []).push(f); },
    getElementById: (id) => ({ timeoutWarningDialog: box, timeoutContinue: cont, timeoutSignOut: out, logoutForm: form })[id] || null,
  };
  const cont = { addEventListener: (t, f) => { listeners["continue"] = f; }, focus: () => { doc.activeElement = cont; log.push("focus continue"); } };
  const out = { addEventListener: (t, f) => { listeners["signout"] = f; } };
  const form = { elements: { namedItem: (n) => (n === "csrf" ? { value: "tok" } : null) } };
  doc.body = {};
  doc.activeElement = doc.body;
  class HTMLFormElement {}
  HTMLFormElement.prototype.submit = function () { log.push("submit logout"); };
  const win = {
    fetch: (url, init) => {
      log.push(`${init.method} ${url}` + (init.headers["X-CSRF-Token"] ? ` csrf=${init.headers["X-CSRF-Token"]}` : "") + ` redirect=${init.redirect}`);
      const r = replies.shift();
      if (!r) return Promise.reject(new Error("network"));
      return Promise.resolve({ status: r.status, ok: r.status >= 200 && r.status < 300, json: () => Promise.resolve(r.body) });
    },
    location: { replace: (u) => log.push("go " + u) },
    addEventListener: (t, f) => { (listeners["win:" + t] = listeners["win:" + t] || []).push(f); },
  };
  const ctx = {
    window: win, document: doc, performance: { now: () => now }, HTMLFormElement,
    setTimeout: (f, ms) => { const id = nextId++; timers.push({ id, at: now + ms, f }); return id; },
    clearTimeout: (id) => { timers = timers.filter((t) => t.id !== id); },
    Number, Math, Error, Promise,
  };
  vm.createContext(ctx);
  vm.runInContext(SCRIPT, ctx);
  async function flush() { for (let i = 0; i < 20; i++) await Promise.resolve(); }
  return {
    log, replies, open: () => classes.has("active"),
    async advance(seconds) {
      const until = now + seconds * 1000;
      for (;;) {
        timers.sort((a, b) => a.at - b.at);
        const t = timers[0];
        if (!t || t.at > until) break;
        timers.shift();
        now = t.at;
        t.f();
        await flush();
      }
      now = until;
    },
    async click(which) { listeners[which](); await flush(); },
    async visible() { for (const f of listeners["doc:visibilitychange"]) f(); await flush(); },
    pending: () => timers.map((t) => (t.at - now) / 1000).sort((a, b) => a - b),
  };
}

(async () => {
  // 1. Opens 5 min before the end, focus on Continue; Continue extends and reopens 5 min before the new end.
  let p = page({ idle: 1800, max: 28800 });
  await p.advance(1499);
  assert(!p.open());
  await p.advance(1);
  assert(p.open() && p.log.includes("focus continue"));
  p.replies.push({ status: 200, body: { idle_left: 1800, max_left: 27300 } });
  await p.click("continue");
  assert(!p.open(), "closed after Continue");
  assert(p.log.includes("POST https://h/ui/session/keepalive csrf=tok redirect=manual"));
  await p.advance(1499);
  assert(!p.open());
  await p.advance(1);
  assert(p.open(), "reopens 5 min before the new end");
  // 2. Nobody answers: at the end, the server is asked; not used -> logout form submitted.
  p.replies.push({ status: 200, body: { idle_left: 0, max_left: 25000 } });
  await p.advance(300);
  assert(p.log.includes("GET https://h/ui/session csrf=tok redirect=manual"), p.log.join("\n"));
  assert(p.log[p.log.length - 1] === "submit logout", p.log.join("\n"));

  // 3. Used in another tab meanwhile: the box closes and waits for the new end.
  p = page({ idle: 1800, max: 28800 });
  await p.advance(1500);
  assert(p.open());
  p.replies.push({ status: 200, body: { idle_left: 900, max_left: 27000 } });
  await p.advance(300);
  assert(!p.open() && !p.log.includes("submit logout"), p.log.join("\n"));
  assert.deepStrictEqual(p.pending(), [600, 900]);

  // 4. Already gone at the end: to the login page the server names.
  p = page({ idle: 1800, max: 28800 });
  p.replies.push({ status: 401, body: { login: "https://h/ui/login?expired=1" } });
  await p.advance(1800);
  assert(p.log[p.log.length - 1] === "go https://h/ui/login?expired=1", p.log.join("\n"));
  p = page({ idle: 1800, max: 28800 });
  p.replies.push({ status: 401, body: { login: "https://evil/x" } });
  await p.advance(1800);
  assert(p.log[p.log.length - 1] === "go https://h/ui/login?expired=1", "never another address");

  // 5. The server cannot be asked at the end: asked again every minute, the box stays open.
  p = page({ idle: 1800, max: 28800 });
  await p.advance(1800);
  assert(p.open() && !p.log.includes("submit logout"));
  p.replies.push({ status: 401, body: { login: "https://h/ui/login?ended=1" } });
  await p.advance(60);
  assert(p.log[p.log.length - 1] === "go https://h/ui/login?ended=1", p.log.join("\n"));

  // 6. Near the session's age limit: Continue cannot extend it: no box again, the end still comes.
  p = page({ idle: 1800, max: 400 });
  await p.advance(100);
  assert(p.open(), "opens 5 min before the age limit");
  p.replies.push({ status: 200, body: { idle_left: 1800, max_left: 299 } });
  await p.click("continue");
  assert(!p.open());
  assert.deepStrictEqual(p.pending(), [299]);
  p.replies.push({ status: 401, body: { login: "https://h/ui/login?expired=1" } });
  await p.advance(299);
  assert(p.log[p.log.length - 1] === "go https://h/ui/login?expired=1");

  // 7. Continue refused (e.g. 503): the server says how long is left, the box stays open when it is short.
  p = page({ idle: 1800, max: 28800 });
  await p.advance(1500);
  p.replies.push({ status: 503, body: null }, { status: 200, body: { idle_left: 290, max_left: 27000 } });
  await p.click("continue");
  assert(p.open(), p.log.join("\n"));
  // 8. Sign Out submits the header's logout form.
  await p.click("signout");
  assert(p.log[p.log.length - 1] === "submit logout");

  // 9. Back into view: asked again (GET only), the box follows the server.
  p = page({ idle: 1800, max: 28800 });
  p.replies.push({ status: 200, body: { idle_left: 200, max_left: 27000 } });
  await p.visible();
  assert(p.open() && p.log[0] === "GET https://h/ui/session csrf=tok redirect=manual");
  // 10. A page of an earlier session (logged in again in another tab): the server answers 409 to its
  // token; the box closes, no timer is left, nothing is submitted or extended.
  p = page({ idle: 1800, max: 28800 });
  await p.advance(1500);
  assert(p.open());
  p.replies.push({ status: 409, body: { stale: true } });
  await p.advance(300);
  assert(!p.open() && !p.log.includes("submit logout") && p.pending().length === 0, p.log.join("\n"));
  const sent = p.log.length;
  await p.visible();
  assert(p.log.length === sent, "a stale page asks nothing any more");
  console.log("all scenarios ok");
})().catch((e) => { console.error(e); process.exit(1); });
