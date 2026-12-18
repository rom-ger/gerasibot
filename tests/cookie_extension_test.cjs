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
    setTimeout: fn => setImmediate(fn),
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
  assert.equal(alarms.at(-1).options.periodInMinutes, 0.5);

  const calendar = "https://foxford.ru/elementary/dashboard/calendar";
  const created = [];
  const removed = [];
  const refresh_id = "b".repeat(32);
  let tab = {active: false, url: calendar + "?dateFrom=2026-12-14", status: "complete"};
  chrome.tabs = {
    async create(options) {
      created.push({...options});
      return {id: 42};
    },
    async get(id) {
      assert.equal(id, 42);
      if (!tab) throw new Error("tab closed");
      cookies = [{name: "_fox_session", value: "after-refresh", domain: "foxford.ru"}];
      return tab;
    },
    async remove(id) { removed.push(id); }
  };
  const posts = [];
  context.fetch = async (url, options) => {
    assert.equal(url, requests[0].url);
    posts.push(JSON.parse(options.body));
    // Even a second command in the completion response must not start a loop.
    return {ok: true, status: 200, json: async () => ({refresh_id, url: "https://evil.test/"})};
  };
  await Promise.all([sync(), sync()]);
  assert.deepEqual(created, [{url: calendar, active: false}]);
  assert.deepEqual(removed, [42]);
  assert.equal(posts.length, 2);
  assert.equal(posts[0].can_refresh, true);
  assert.equal(posts[0].cookies.length, 0);
  assert.equal(posts[1].refresh_id, refresh_id);
  assert.equal(posts[1].refresh_ok, true);
  assert.equal(posts[1].cookies[0].value, "after-refresh");

  tab = {active: true, url: calendar, status: "complete"};
  await sync();
  assert.equal(posts.at(-1).refresh_ok, true);
  assert.deepEqual(removed, [42]);
  tab = {active: false, url: "https://foxford.ru/courses/1", status: "complete"};
  await sync();
  assert.equal(posts.at(-1).refresh_ok, false);
  assert.deepEqual(removed, [42]);
  tab = null;
  await sync();
  assert.equal(posts.at(-1).refresh_ok, false);
  assert.equal(chrome.lastStatus.ok, false);
  tab = {active: false, url: calendar, status: "loading"};
  await sync();
  assert.equal(posts.at(-1).refresh_ok, false);
  assert.deepEqual(removed, [42, 42]);
  context.fetch = async () => ({ok: true, status: 200, json: async () => ({refresh_id: "bad"})});
  await sync();
  assert.equal(created.length, 5);

  // Network failures are visible without echoing cookies or credentials.
  context.fetch = async () => { throw new Error("private-session local-test-token"); };
  await sync();
  assert.equal(chrome.lastStatus.ok, false);
  assert.equal(JSON.stringify(chrome.lastStatus).includes("private-session"), false);
  assert.equal(JSON.stringify(chrome.lastStatus).includes("local-test-token"), false);
}

main().catch(error => { console.error(error); process.exitCode = 1; });
