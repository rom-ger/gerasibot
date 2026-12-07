/* Browser APIs require JavaScript; all server and request logic stays in Python. */
importScripts("config.js");

const PERIODIC_ALARM = "foxford-cookie-sync";
const CHANGE_ALARM = "foxford-cookie-change";
let activeSync = null;

function isFoxfordCookie(cookie) {
  return cookie.domain.replace(/^\./, "") === "foxford.ru";
}

async function setStatus(ok, message) {
  await chrome.storage.local.set({syncStatus: {ok, message, at: Date.now()}});
  await chrome.action.setBadgeText({text: ok ? "OK" : "!"});
  await chrome.action.setBadgeBackgroundColor({color: ok ? "#268347" : "#b36b00"});
}

async function sendSnapshot() {
  let readingCookies = true;
  try {
    // getAll includes HttpOnly cookies and uses this profile's regular cookie store.
    const cookies = (await chrome.cookies.getAll({domain: "foxford.ru"}))
      .filter(isFoxfordCookie);
    readingCookies = false;
    const response = await fetch(BRIDGE_CONFIG.url, {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${BRIDGE_CONFIG.token}`,
        "Content-Type": "application/json"
      },
      body: JSON.stringify({version: 1, user_agent: navigator.userAgent, cookies}),
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(5000)
    });
    if (!response.ok) {
      await setStatus(false, "Локальный мост отклонил запрос. Проверьте настройку расширения.");
      return;
    }
    await setStatus(true, cookies.length
      ? `Cookies переданы: ${cookies.length}. Вход в аккаунт проверяется запросом к API.`
      : "Cookies Фоксфорда отсутствуют. Откройте сайт и войдите в аккаунт.");
  } catch {
    // Never log a request, cookie, credential, or exception with request details.
    await setStatus(false, readingCookies
      ? "Не удалось прочитать cookies. Проверьте доступ расширения к foxford.ru."
      : "Локальный мост недоступен. Запустите make или make cookies-serve.");
  }
}

function synchronize() {
  if (!activeSync) {
    activeSync = sendSnapshot().finally(() => { activeSync = null; });
  }
  return activeSync;
}

async function initialize() {
  await chrome.alarms.create(PERIODIC_ALARM, {periodInMinutes: 1});
  await synchronize();
}

chrome.runtime.onInstalled.addListener(() => { void initialize(); });
chrome.runtime.onStartup.addListener(() => { void initialize(); });
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === PERIODIC_ALARM || alarm.name === CHANGE_ALARM) void synchronize();
});
chrome.cookies.onChanged.addListener(({cookie}) => {
  // Coalesce auth cookie rotations; alarms survive service worker shutdown.
  if (isFoxfordCookie(cookie) && /^(?:_fox_session|remember_user_token|_csrf_token|qrator_.*)$/.test(cookie.name)) {
    void chrome.alarms.create(CHANGE_ALARM, {delayInMinutes: 0.5});
  }
});
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (sender.id !== chrome.runtime.id || message?.type !== "sync") return false;
  synchronize().then(() => respond({ok: true}), () => respond({ok: false}));
  return true;
});
