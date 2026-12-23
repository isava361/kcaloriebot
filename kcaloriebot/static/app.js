"use strict";
/* Navigation between the sections and the start of the app. */
let currentView = "diary";
const VIEWS = {
  diary: () => {},
  stats: () => { statsDay = state.today; return loadStats(); },
  weights: () => loadWeights(),
  more: () => loadSettings(),
};
function showView(name) {
  const changed = currentView !== name;
  currentView = name;
  for (const view of Object.keys(VIEWS)) $(`${view}-view`).hidden = view !== name;
  document.querySelectorAll("[data-view]").forEach(button => {
    if (button.dataset.view === name) button.setAttribute("aria-current", "page"); else button.removeAttribute("aria-current");
  });
  if (changed) window.scrollTo({top: 0, behavior: "instant"});
  syncTelegram();
  return VIEWS[name]();
}
document.querySelectorAll("[data-view]").forEach(button => button.addEventListener("click", () => showView(button.dataset.view)));
submit("timezone-form", async (form) => { await api("profile", "PUT", {timezone: form.get("timezone")}); await loadDiary(); });
$("timezone-form").elements.timezone.value = Intl.DateTimeFormat().resolvedOptions().timeZone || "Europe/Moscow";
applyTheme();
resizeViewport();
tg?.ready();
tg?.expand();
/* Back from the background, the day may have changed and the bot may have
   edited the diary. A diary left on today follows the clock; a chosen past day
   stays. An expired session shows its notice here instead of on the next tap. */
// visibilitychange and "activated" can both report one return. Wall-clock time:
// a suspended WebView may not advance performance.now().
let resumedAt = -Infinity;
async function refreshAfterPause() {
  if (document.hidden || expired || !tg?.initData || Date.now() - resumedAt < 2000) return;
  resumedAt = Date.now();
  try {
    if (!state) { await loadDiary(); return; }
    const day = desiredDay || state.day;
    await loadDiary(state.needs_timezone || day === state.today ? "" : day);
    if (analysis?.status === "pending") pollSoon(0);
    if (currentView !== "diary" && !state.needs_timezone) (currentView === "stats" ? loadStats : VIEWS[currentView])();
    document.querySelectorAll("dialog[open] input[type=datetime-local]").forEach(input => { if (input.max) input.max = currentLocalTime(); });
  } catch (error) { loadFailed(error); }
}
document.addEventListener("visibilitychange", refreshAfterPause);
if (tg?.initData) tg.onEvent?.("activated", refreshAfterPause);
if (!tg?.initData) notice("Откройте дневник кнопкой в Telegram-боте: команда /app.");
else loadDiary().catch(loadFailed);
showView("diary");
