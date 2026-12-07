const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../browser-extension/foxford-cookies/background.js"), "utf8");
const event = () => ({listeners: [], addListener(fn) { this.listeners.push(fn); }});

async function main() {
  const requests = [];
  const alarms = [];
  let cookies = [
    {name: "_fox_session", value: "private-session", domain: ".foxford.ru", httpOnly: true},
    {name: "other", value: "do-not-export", domain: "other.test"},
    {name: "subdomain", value: "do-not-export", domain: "other.foxford.ru"}
  ];
  const chrome = {
    runtime: {id: "a".repeat(32), onInstalled: event(), onStartup: event(), onMessage: event()},
    cookies: {
      async getAll(filter) { assert.equal(filter.domain, "foxford.ru"); return cookies; },
      onChanged: event()
    },
    alarms: {async create(name, options) { alarms.push({name, options}); }, onAlarm: event()},
    storage: {local: {async set(value) { chrome.lastStatus = value.syncStatus; }}},
    action: {async setBadgeText() {}, async setBadgeBackgroundColor() {}}
  };
  const context = vm.createContext({
    chrome, navigator: {userAgent: "Yandex test agent"}, AbortSignal,
    BRIDGE_CONFIG: {url: "http://127.0.0.1:8767/v1/cookies", token: "local-test-token"},
    importScripts(name) { assert.equal(name, "config.js"); },
    async fetch(url, options) { requests.push({url, options}); return {ok: true}; }
  });
  vm.runInContext(source, context);
  const sync = () => new Promise(resolve => {
    const accepted = chrome.runtime.onMessage.listeners[0](
      {type: "sync"}, {id: chrome.runtime.id}, resolve
    );
    assert.equal(accepted, true);
  });

  await sync();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "http://127.0.0.1:8767/v1/cookies");
  assert.equal(requests[0].options.headers.Authorization, "Bearer local-test-token");
  assert.equal(requests[0].options.redirect, "error");
  assert.equal(requests[0].options.credentials, "omit");
  const payload = JSON.parse(requests[0].options.body);
  assert.equal(payload.cookies.length, 1);
  assert.equal(payload.cookies[0].httpOnly, true);
  assert.equal(payload.cookies[0].value, "private-session");
  assert.equal(payload.user_agent, "Yandex test agent");
  assert.equal(JSON.stringify(chrome.lastStatus).includes("private-session"), false);

  // Logging out must send an empty snapshot, clearing Python's old credentials.
  cookies = [];
  await sync();
  assert.equal(JSON.parse(requests.at(-1).options.body).cookies.length, 0);

  const handler = chrome.runtime.onMessage.listeners[0];
  assert.equal(handler({type: "sync"}, {id: "other"}, () => {}), false);
  assert.equal(handler({type: "arbitrary"}, {id: chrome.runtime.id}, () => {}), false);

  chrome.cookies.onChanged.listeners[0]({cookie: {name: "_fox_session", domain: "other.test"}});
  assert.equal(alarms.length, 0);
  chrome.cookies.onChanged.listeners[0]({cookie: {name: "_fox_session", domain: ".foxford.ru"}});
  assert.equal(alarms.at(-1).name, "foxford-cookie-change");
  chrome.runtime.onStartup.listeners[0]();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(alarms.at(-1).options.periodInMinutes, 1);

  // Network failures are visible without echoing cookies or credentials.
  context.fetch = async () => { throw new Error("private-session local-test-token"); };
  await sync();
  assert.equal(chrome.lastStatus.ok, false);
  assert.equal(JSON.stringify(chrome.lastStatus).includes("private-session"), false);
  assert.equal(JSON.stringify(chrome.lastStatus).includes("local-test-token"), false);
}

main().catch(error => { console.error(error); process.exitCode = 1; });
