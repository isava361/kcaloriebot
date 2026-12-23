"use strict";
/* Shared state, formatting, storage, the API client and toasts. The scripts are
   classic and share one global scope; index.html loads them in this order:
   core, sheets, charts, diary, food, recipes, stats, weights, scan, photo,
   settings, app. */
const tg = window.Telegram?.WebApp;
const $ = (id) => document.getElementById(id);
const fmt = (value) => new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1}).format(value);
// Energy is shown in whole kilocalories everywhere: the data is not that exact.
const whole = (value) => new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 0}).format(value);
const MACROS = ["protein", "fat", "carbs"];
const NUTRIENTS = ["calories", ...MACROS];
const MACRO_NAMES = {protein: "Белки", fat: "Жиры", carbs: "Углеводы"};
let state, desiredDay = "", receivedAt = 0, storageUser = null;
let drafts = {}, pending = {};
function readStorage(key) { try { const value = JSON.parse(localStorage.getItem(key) || "{}"); return value && typeof value === "object" && !Array.isArray(value) ? value : {}; } catch { return {}; } }
function saveStorage(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ } }
function setStorageUser(id) {
  if (storageUser === id) return;
  storageUser = id;
  pending = readStorage(`kcalorie-pending-${id}`);
  drafts = readStorage(`kcalorie-drafts-${id}`);
  const stale = Object.keys(drafts).filter((form) => !draftNames[form]);
  if (stale.length) { stale.forEach((form) => delete drafts[form]); saveStorage(`kcalorie-drafts-${id}`, drafts); }
  renderDrafts();
  restoreAnalysis();
}
function persistPending() {
  if (storageUser) saveStorage(`kcalorie-pending-${storageUser}`, pending);
}

/* `key` replaces the stored idempotency key (photos are far too large to keep in
   localStorage); `attempts` is 1 where a silent second try would cost money. */
async function api(path, method = "GET", data, {key: fixedKey = null, timeout: limit = 15000, attempts = 3} = {}) {
  const body = data === undefined ? undefined : JSON.stringify(data);
  const stored = method !== "GET" && !fixedKey;
  const signature = stored ? JSON.stringify([path, method, body]) : "";
  const key = stored ? (pending[signature] ||= crypto.randomUUID()) : fixedKey;
  if (stored) persistPending();
  for (let attempt = 0; attempt < attempts; attempt++) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), limit);
    try {
      const response = await fetch(`/api/${path}`, {
        method, signal: controller.signal,
        headers: {Authorization: `tma ${tg?.initData || ""}`, "Content-Type": "application/json", ...(key ? {"Idempotency-Key": key} : {})},
        body,
      });
      // Our own 503 carries a JSON error and is final; a proxy's is retried.
      if (response.status >= 500 && response.status !== 503) throw new Error("Сервер временно недоступен.");
      const result = await response.json().catch((error) => { if (response.ok) throw error; return {}; });
      if (stored && response.status !== 401 && response.status !== 429) { delete pending[signature]; persistPending(); }
      if (response.status === 401) sessionExpired();
      if (!response.ok) {
        const error = new Error(response.status === 401 ? EXPIRED_MESSAGE : result.error || "Не удалось выполнить запрос.");
        error.status = response.status;
        throw error;
      }
      return result;
    } catch (error) {
      if (error.status || attempt === attempts - 1) throw error.status ? error : new Error("Связь прервалась. Повторите отправку: повтор того же запроса не создаст дубль.");
    } finally { clearTimeout(timeout); }
    await new Promise(resolve => setTimeout(resolve, 500 * (attempt + 1)));
  }
}
/* Telegram signs initData once per launch and the server accepts it for an hour
   (it is a bearer credential); the page cannot renew it. Say so, keep drafts. */
const EXPIRED_MESSAGE = "Сессия истекла. Закройте приложение и откройте его снова из бота — черновики форм сохранятся.";
let expired = false;
function sessionExpired() {
  if (expired) return;
  expired = true;
  const form = activeForm();
  if (form) saveDraft(form);
  $("notice").hidden = true;
  $("expired").hidden = false;
  $("expired-close").hidden = !tg?.close;
}
$("expired-close").addEventListener("click", () => {
  const form = activeForm();
  if (form) saveDraft(form);
  tg.close();
});
/* The first load has no diary to fall back on, so it offers its own retry. */
function loadFailed(error) {
  if (expired) return;
  if (state) { notice(error.message); return; }
  $("notice").replaceChildren(node("span", `${error.message} `), action("Повторить", () => {
    $("notice").textContent = "Загружаем ваш дневник…";
    return loadDiary().catch(loadFailed);
  }));
  $("notice").hidden = false;
}
/* A conflict means the diary on screen is out of date: redraw it, then report. */
async function refreshOnConflict(request) {
  try { return await request; }
  catch (error) {
    if (error.status === 409 || error.status === 404) await loadDiary(desiredDay || state.day).catch(() => {});
    throw error;
  }
}
/* An older server does not know the newer endpoints: name what is missing. */
function explain(error, feature) {
  return error.status === 404 || error.status === 405 ? `${feature}: сервер пока этого не умеет.` : error.message;
}
/* One toast at a time, so messages never pile up over the diary. It waits while
   it is touched, hovered or focused. */
const TOAST_MS = 9000;
let toast = null;
function dismissToast() {
  if (!toast) return;
  clearTimeout(toast.timer);
  toast.element.remove();
  toast = null;
}
function showToast(text, {label = "", run = null, kind = "message"} = {}) {
  dismissToast();
  const element = node("div", "", `toast ${kind}-toast`);
  const message = node("span", text);
  element.append(message);
  const current = toast = {element, kind, timer: 0};
  const hold = () => clearTimeout(current.timer);
  const release = () => {
    hold();
    if (toast === current && !element.contains(document.activeElement)) current.timer = setTimeout(dismissToast, TOAST_MS);
  };
  if (run) element.append(action(label, async () => {
    hold();
    try { await run(); if (toast === current) dismissToast(); }
    catch (error) { if (toast === current) message.textContent = error.message; else notice(error.message); }
  }));
  const close = action("×", dismissToast, "toast-close");
  close.setAttribute("aria-label", "Закрыть");
  element.append(close);
  element.addEventListener("pointerenter", hold);
  element.addEventListener("pointerleave", release);
  element.addEventListener("pointercancel", release);
  element.addEventListener("focusin", hold);
  element.addEventListener("focusout", () => setTimeout(release));
  $("toasts").append(element);
  release();
}
/* The server keeps a deletion for 15 minutes; the offer to undo is shorter. */
function undoToast(text, undo) { showToast(text, {label: "Отменить", run: undo, kind: "undo"}); }
/* A redraw clears an old message with notice(), but never an offer to undo. */
function notice(text = "") {
  if (!state || state.needs_timezone) { $("notice").textContent = text; $("notice").hidden = !text; return; }
  $("notice").hidden = true;
  if (text) showToast(text);
  else if (toast?.kind === "message") dismissToast();
}
function node(tag, text, className) {
  const item = document.createElement(tag);
  item.textContent = text;
  if (className) item.className = className;
  return item;
}
function action(text, handler, className = "text-button") {
  const button = node("button", text, className);
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try { await handler(); } catch (error) { notice(error.message); }
    finally { button.disabled = false; }
  });
  return button;
}
function onClick(id, handler, after = null) {
  $(id).addEventListener("click", async () => {
    $(id).disabled = true;
    try { await handler(); } catch (error) { notice(error.message); }
    finally { $(id).disabled = false; after?.(); }
  });
}
function capitalize(text) { return text.charAt(0).toUpperCase() + text.slice(1); }
const toNumber = (value) => value === "" || value == null ? null : Number(value);
function plural(count, one, few, many) {
  const tens = count % 100, units = count % 10;
  return tens > 10 && tens < 20 ? many : units === 1 ? one : units > 1 && units < 5 ? few : many;
}
function grams(value) { return value >= 1000 ? `${fmt(value / 1000)} кг` : `${whole(value)} г`; }
function macroLine(values, suffix = "") {
  return MACROS.map((key, index) => `${"БЖУ"[index]}\u00a0${values[key] == null ? "—" : fmt(values[key])}`).join(" · ") + suffix;
}
function shiftDay(day, days) {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}
const inUtc = (day, options) => new Intl.DateTimeFormat("ru-RU", {...options, timeZone: "UTC"}).format(new Date(`${day}T12:00:00Z`));
function prettyDay(day) { return inUtc(day, {day: "numeric", month: "short"}); }
function fullDay(day) { return inUtc(day, {weekday: "long", day: "numeric", month: "long"}); }
/* «Сегодня», «Вчера» or the date, for a day in the diary's time zone. */
function relativeDay(day) {
  return day === state.today ? "Сегодня" : day === shiftDay(state.today, -1) ? "Вчера"
    : day.slice(0, 4) === state.today.slice(0, 4) ? prettyDay(day) : inUtc(day, {day: "numeric", month: "short", year: "numeric"});
}
function localInput(epoch) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {timeZone: state.timezone,year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}).formatToParts(new Date(epoch * 1000)).map(part => [part.type, part.value]));
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
}
function currentLocalTime() { return localInput(state.server_now + (performance.now() - receivedAt) / 1000); }
/* A diary showing today means "now", even past midnight before it refreshes. */
function defaultTime() {
  const now = currentLocalTime();
  return state.day === now.slice(0, 10) || state.day === state.today ? now : `${state.day}T12:00`;
}
