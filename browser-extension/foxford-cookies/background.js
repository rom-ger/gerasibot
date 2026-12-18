/* Browser-only operations. The Python bot fetches and validates all report data. */
importScripts("config.js");

const PERIODIC_ALARM = "foxford-cookie-sync";
const CHANGE_ALARM = "foxford-cookie-change";
const CALENDAR = "https://foxford.ru/elementary/dashboard/calendar";
let activeSync = null;

function isFoxfordCookie(cookie) {
  return cookie.domain.replace(/^\./, "") === "foxford.ru";
}

async function setStatus(ok, message) {
  await chrome.storage.local.set({syncStatus: {ok, message, at: Date.now()}});
  await chrome.action.setBadgeText({text: ok ? "OK" : "!"});
  await chrome.action.setBadgeBackgroundColor({color: ok ? "#268347" : "#b36b00"});
}

function isCalendar(url) {
  return url === CALENDAR || url?.startsWith(CALENDAR + "?") || url?.startsWith(CALENDAR + "#");
}

async function refreshCalendar() {
  // Never reload an existing tab: it may contain an unfinished assignment.
  let id;
  try {
    ({id} = await chrome.tabs.create({url: CALENDAR, active: false}));
    if (!Number.isInteger(id)) return false;
    let complete = 0;
    for (let i = 0; i < 36; i++) {
      await new Promise(resolve => setTimeout(resolve, 500));
      const tab = await chrome.tabs.get(id);
      // Give redirects and cookies set by page scripts time to settle.
      complete = tab.status === "complete" && isCalendar(tab.url) ? complete + 1 : 0;
      if (complete >= 7) return true;
    }
    return false;
  } catch {
    return false;
  } finally {
    if (Number.isInteger(id)) {
      try {
        const tab = await chrome.tabs.get(id);
        if (!tab.active && isCalendar(tab.pendingUrl || tab.url)) await chrome.tabs.remove(id);
      } catch {
        // The user may already have closed the temporary tab.
      }
    }
  }
}

async function sendSnapshot() {
  let readingCookies = true;
  let result = {};
  try {
    // At most one command per sync. A completion POST never starts another refresh.
    for (let attempt = 0; attempt < 2; attempt++) {
      readingCookies = true;
      const cookies = (await chrome.cookies.getAll({domain: "foxford.ru"}))
        .filter(isFoxfordCookie);
      readingCookies = false;
      const response = await fetch(BRIDGE_CONFIG.url, {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${BRIDGE_CONFIG.token}`,
          "Content-Type": "application/json"
        },
        body: JSON.stringify({
          version: 1, user_agent: navigator.userAgent, cookies, can_refresh: true, ...result
        }),
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        signal: AbortSignal.timeout(5000)
      });
      if (!response.ok) {
        await setStatus(false, "Локальный мост отклонил запрос. Проверьте настройку расширения.");
        return;
      }
      if (attempt === 0 && response.status === 200) {
        const {refresh_id} = await response.json();
        if (typeof refresh_id !== "string" || !/^[a-f0-9]{32}$/.test(refresh_id)) {
          await setStatus(false, "Неизвестная команда локального моста.");
          return;
        }
        result = {refresh_id, refresh_ok: await refreshCalendar()};
        continue;
      }
      if (result.refresh_ok === false) {
        await setStatus(false, "Не удалось обновить календарь. Откройте Фоксфорд в браузере.");
        return;
      }
      await setStatus(true, cookies.length
        ? `Cookies переданы: ${cookies.length}. Вход в аккаунт проверяется запросом к API.`
        : "Cookies Фоксфорда отсутствуют. Откройте сайт и войдите в аккаунт.");
      return;
    }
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
  await chrome.alarms.create(PERIODIC_ALARM, {periodInMinutes: 0.5});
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
