"use strict";
/* The day: totals, the week strip, meals and what can be done with a record. */
let diaryGeneration = 0, weekGeneration = 0;
/* Meals on screen; a night's snacks can make two groups, before 5 and after 23. */
let meals = [];
const MEALS = [
  {id: "breakfast", name: "Завтрак", from: 5, to: 11},
  {id: "lunch", name: "Обед", from: 11, to: 16},
  {id: "afternoon", name: "Полдник", from: 16, to: 18},
  {id: "dinner", name: "Ужин", from: 18, to: 23},
  {id: "night", name: "Ночной перекус", from: 23, to: 5},
];
function mealOf(epoch) {
  const hour = Number(new Intl.DateTimeFormat("ru-RU", {hour: "2-digit", hourCycle: "h23", timeZone: state.timezone}).format(new Date(epoch * 1000)));
  return MEALS.find(meal => meal.from < meal.to ? hour >= meal.from && hour < meal.to : hour >= meal.from || hour < meal.to);
}
function clock(epoch) { return new Intl.DateTimeFormat("ru-RU", {hour: "2-digit", minute: "2-digit", timeZone: state.timezone}).format(new Date(epoch * 1000)); }
function amountText(nutrition) { return nutrition.servings == null ? `${fmt(nutrition.grams)} г` : `${fmt(nutrition.servings)} порц.`; }
const kcalOf = (entries) => entries.reduce((sum, entry) => sum + entry.nutrition.calories, 0);
const recordsText = (count) => `${count} ${plural(count, "запись", "записи", "записей")}`;
function appendEntry(entry) {
  const meal = mealOf(entry.eaten_at_utc);
  let group = meals.at(-1);
  if (group?.meal !== meal) {
    group = {meal, entries: [], card: node("section", "", "meal"), total: node("span", "", "meal-total")};
    const head = node("div", "", "meal-head");
    const more = action("⋯", () => openMealMenu(group), "more-button");
    more.setAttribute("aria-label", `Действия: ${meal.name}`);
    head.append(node("h3", meal.name), group.total, more);
    group.card.append(head);
    meals.push(group);
    $("entries").append(group.card);
  }
  group.entries.push(entry);
  group.total.textContent = `${whole(kcalOf(group.entries))} ккал`;
  group.card.append(renderEntry(entry));
}
function renderEntry(entry) {
  const row = node("article", "", "entry");
  const name = entry.name || "Без названия";
  const main = action("", async () => openFood(await api(`entries/${entry.entry_id}`)), "entry-main");
  main.setAttribute("aria-label", `Редактировать: ${name}`);
  const text = node("span", "", "entry-text");
  text.append(node("span", name, "entry-name"), node("span", `${clock(entry.eaten_at_utc)} · ${amountText(entry.nutrition)}`, "entry-meta"));
  main.append(text, node("span", `${whole(entry.nutrition.calories)} ккал`, "entry-kcal"));
  const more = action("⋯", () => openEntryMenu(entry), "more-button");
  more.setAttribute("aria-label", `Действия: ${name}`);
  row.append(main, more);
  return row;
}
/* A short list of actions in a sheet. The sheet closes before the action runs. */
function openMenu(title, note, items) {
  $("menu-title").textContent = title;
  $("menu-note").textContent = note;
  $("menu-items").replaceChildren(...items.map(([label, handler, className = ""]) =>
    action(label, () => { $("menu-dialog").close(); return handler(); }, `item ${className}`)));
  openDialog("menu-dialog");
}
function copyItems(what, entries) {
  return [
    [state.day === state.today ? "Записать ещё раз сегодня" : "Повторить сегодня", async () => copyEntries(await entries(), state.today)],
    ["Повторить в другой день…", async () => openCopy(what, await entries())],
  ];
}
function openEntryMenu(entry) {
  const name = entry.name || "Без названия";
  const items = [["Изменить", async () => openFood(await api(`entries/${entry.entry_id}`))], ...copyItems(name, async () => [entry])];
  if (entry.name) items.push(["Сохранить в избранное", async () => { await api(`entries/${entry.entry_id}/favorite`, "POST", {}); notice(`«${entry.name}» в избранном.`); }]);
  items.push(["Удалить", () => deleteEntry(entry), "danger"]);
  openMenu(name, `${clock(entry.eaten_at_utc)} · ${amountText(entry.nutrition)} · ${whole(entry.nutrition.calories)} ккал`, items);
}
function openMealMenu(group) {
  openMenu(group.meal.name, `${recordsText(group.entries.length)} · ${whole(kcalOf(group.entries))} ккал`, copyItems(group.meal.name, async () => {
    // The last meal on screen may go on past the loaded page.
    while (state.entries.has_next && group === meals.at(-1)) await loadDiary(state.day, true);
    return group.entries;
  }));
}
async function deleteEntry(entry) {
  await refreshOnConflict(api(`entries/${entry.entry_id}`, "DELETE", {version: entry.version}));
  const day = state.day;
  undoToast(`Удалено: ${entry.name || "Без названия"}`, async () => {
    await api(`entries/${entry.entry_id}/restore`, "POST", {});
    await loadDiary(day);
  });
  await loadDiary(day);
}
/* Undo of anything that added records: each is deleted by its own version, so a
   record changed since then is left alone and reported. */
async function removeEntries(entries, day = state.day) {
  try { for (const entry of entries) await api(`entries/${entry.entry_id}`, "DELETE", {version: entry.version}); }
  finally { await loadDiary(day); }
}
async function copyEntries(entries, day) {
  if (entries.length > 100) throw new Error("За один раз можно повторить не больше 100 записей.");
  const from = state.day;
  const result = await refreshOnConflict(api("entries/copy", "POST", {entry_ids: entries.map(entry => entry.entry_id), day}));
  tg?.HapticFeedback?.notificationOccurred("success");
  undoToast(`${relativeDay(day)}: ${recordsText(result.entries.length)}, ${whole(kcalOf(result.entries))} ккал`, () => removeEntries(result.entries, from));
  await loadDiary(day);
}
let copying = [];
function openCopy(what, entries) {
  copying = entries;
  const day = $("copy-form").elements.day;
  $("copy-note").textContent = `${what}: ${recordsText(entries.length)}, ${whole(kcalOf(entries))} ккал`;
  day.max = state.today;
  day.min = state.earliest_entry_time.slice(0, 10);
  day.value = state.day === state.today ? shiftDay(state.today, -1) : state.today;
  openDialog("copy-dialog");
}
submit("copy-form", async (form) => {
  const day = form.get("day");
  await copyEntries(copying, day);
  $("copy-dialog").close();
});
/* An empty today can start from yesterday, if there is anything to repeat. */
function offerYesterday(days) {
  if (state.day !== state.today || state.stats.entry_count) return;
  const yesterday = shiftDay(state.today, -1);
  const calories = days.find(item => item.day === yesterday)?.calories;
  if (calories == null) return;
  $("entries").append(action(`Повторить вчерашний день · ${whole(calories)} ккал`, async () => {
    const entries = [];
    for (let more = true; more;) {
      const page = (await api(`diary?${new URLSearchParams({day: yesterday, offset: String(entries.length)})}`)).entries;
      entries.push(...page.items);
      more = page.has_next;
    }
    await copyEntries(entries, state.today);
  }, "wide repeat"));
}
function renderDayLabel() {
  const relative = state.day >= shiftDay(state.today, -1) ? relativeDay(state.day) : inUtc(state.day, {weekday: "long"});
  $("day-label").textContent = `${capitalize(relative)}, ${inUtc(state.day, {day: "numeric", month: "long"})}`;
  $("today-button").hidden = state.day === state.today;
}
/* Meal segments need every entry of the day, so they are drawn on a single complete page only. */
function mealTotals() {
  if (state.entries.has_next || state.entries.offset) return null;
  const sums = MEALS.map(() => 0);
  for (const entry of state.entries.items) sums[MEALS.indexOf(mealOf(entry.eaten_at_utc))] += entry.nutrition.calories;
  return sums.map((value, index) => [index, value]).filter(([, value]) => value > 0);
}
function renderTrack(consumed, over) {
  const scale = state.goal ? Math.max(state.goal, consumed) : consumed;
  $("track").classList.toggle("no-goal", !state.goal);
  $("track").setAttribute("aria-valuenow", String(state.goal ? Math.round(Math.min(100, consumed / state.goal * 100)) : 0));
  $("fill").style.width = scale > 0 ? `${Math.min(100, consumed / scale * 100)}%` : "0";
  $("over-mark").hidden = !over;
  if (over) $("over-mark").style.left = `${state.goal / scale * 100}%`;
  const parts = consumed > 0 ? mealTotals() : [];
  $("fill").replaceChildren(...(parts || [[0, consumed]]).map(([index, value]) => {
    const segment = node("i", "", index ? `s${index}` : "");
    segment.style.width = `${parts ? value / consumed * 100 : 100}%`;
    return segment;
  }));
}
/* Shares of the energy the macros account for; hidden unless all three are known. */
function renderMacroSplit(partial) {
  const energy = {protein: 4, fat: 9, carbs: 4};
  const values = Object.entries(energy).map(([key, factor]) => state.stats[key] * factor);
  const total = values.reduce((sum, value) => sum + value, 0);
  $("macro-split").hidden = partial || MACROS.some(key => state.goals?.[key] != null) || Object.keys(energy).some(key => state.stats[key] == null) || values.some(value => !Number.isFinite(value)) || !(total > 0);
  if ($("macro-split").hidden) return;
  [...$("macro-split").children].forEach((bar, index) => { bar.style.width = `${values[index] / total * 100}%`; });
}
/* Drawn synchronously so the card never grows under the user once totals arrive. */
function renderWeek() {
  const days = [];
  for (let offset = 6; offset >= 0; offset--) {
    const date = new Date(`${state.day}T12:00:00Z`);
    date.setUTCDate(date.getUTCDate() - offset);
    days.push(date.toISOString().slice(0, 10));
  }
  $("week").replaceChildren(...days.map((day) => {
    const date = new Date(`${day}T12:00:00Z`);
    const button = action("", () => loadDiary(day), "week-day");
    button.dataset.day = day;
    button.disabled = day < state.earliest_day || day > state.today;
    button.setAttribute("aria-label", prettyDay(day));
    if (day === state.day) button.setAttribute("aria-current", "date");
    const bar = node("span", "", "week-bar");
    bar.append(node("i", ""));
    button.append(node("span", new Intl.DateTimeFormat("ru-RU", {weekday: "short", timeZone: "UTC"}).format(date)), bar, node("span", String(date.getUTCDate())));
    return button;
  }));
  $("week").hidden = false;
}
async function loadWeek() {
  const generation = ++weekGeneration;
  try {
    const result = await api(`statistics?${new URLSearchParams({day: state.day, period: "week"})}`);
    if (generation !== weekGeneration) return;
    const base = state.goal || Math.max(1, ...result.days.map(item => item.calories || 0));
    for (const item of result.days) {
      const button = $("week").querySelector(`[data-day="${item.day}"]`);
      if (!button) continue;
      button.setAttribute("aria-label", `${prettyDay(item.day)}: ${item.calories == null ? "нет записей" : `${whole(item.calories)} ккал`}`);
      const value = button.querySelector("i");
      value.style.height = item.calories ? `${Math.max(8, Math.min(100, item.calories / base * 100))}%` : "0";
      value.classList.toggle("over", Boolean(state.goal && item.calories > state.goal));
    }
    offerYesterday(result.days);
  } catch { /* the strip is an aid, not a requirement */ }
}
async function loadDiary(day = "", append = false) {
  const generation = ++diaryGeneration;
  desiredDay = day;
  $("entries").setAttribute("aria-busy", "true");
  $("more").disabled = true;
  try {
    const offset = append ? state.entries.offset + state.entries.items.length : 0;
    const query = new URLSearchParams({offset: String(offset)});
    if (day) query.set("day", day);
    const result = await api(`diary?${query}`);
    if (generation !== diaryGeneration) return;
    state = result;
    receivedAt = performance.now();
    desiredDay = state.day;
    setStorageUser(state.user_id);
    $("onboarding").hidden = !state.needs_timezone;
    $("app").hidden = $("tabs").hidden = state.needs_timezone;
    notice();
    if (state.needs_timezone) return;
    $("day").value = state.day;
    $("day").max = state.today;
    $("day").min = state.earliest_day;
    renderDayLabel();
    const consumed = state.stats.calories;
    const over = Boolean(state.goal && consumed > state.goal);
    $("summary").classList.toggle("over", over);
    $("energy-label").textContent = state.goal ? (over ? "Превышение цели" : "Осталось") : "Энергия за день";
    $("calories").textContent = whole(state.goal ? Math.abs(state.goal - consumed) : consumed);
    $("budget").textContent = state.goal ? `Съедено ${whole(consumed)} из ${whole(state.goal)} ккал` : "Задайте дневную цель, чтобы видеть остаток";
    renderTrack(consumed, over);
    let partial = false;
    for (const key of ["protein", "fat", "carbs"]) {
      const value = state.stats[key];
      const incomplete = value !== null && state.stats[`${key}_coverage`] < state.stats.entry_count;
      partial ||= incomplete;
      const target = state.goals?.[key];
      const known = value === null ? "—" : `${incomplete ? "≈ " : ""}${fmt(value)}`;
      // The goal goes on its own line: «≈ 95,4 / 150 г» does not fit three columns at 320px.
      $(key).textContent = value === null ? "—" : `${known} г`;
      const goal = $(`${key}-goal`), bar = goal.nextElementSibling;
      goal.hidden = bar.hidden = target == null;
      goal.textContent = target == null ? "" : `из ${fmt(target)} г`;
      bar.firstElementChild.style.width = target ? `${Math.min(100, (value || 0) / target * 100)}%` : "0";
      $(key).classList.toggle("unknown", value === null);
      // The known part is a lower bound, so exceeding the goal is certain even when partial.
      $(key).classList.toggle("over", target != null && value !== null && value > target);
    }
    $("partial").hidden = !partial;
    renderMacroSplit(partial);
    $("count").textContent = state.stats.entry_count ? recordsText(state.stats.entry_count) : "";
    if (!append) { $("entries").replaceChildren(); meals = []; }
    if (!state.stats.entry_count) $("entries").append(node("p", "Здесь пока пусто. Нажмите «Добавить», чтобы записать еду.", "empty"));
    state.entries.items.forEach(appendEntry);
    $("more").hidden = !state.entries.has_next;
    if (!append) { renderWeek(); loadWeek(); }
  } catch (error) {
    if (generation !== diaryGeneration) return;
    desiredDay = state?.day || "";
    if (state?.day) $("day").value = state.day;
    throw error;
  } finally {
    if (generation === diaryGeneration) {
      $("entries").setAttribute("aria-busy", "false");
      $("more").disabled = false;
      syncDayButtons();
    }
  }
}
onClick("more", () => loadDiary(state.day, true));
onClick("today-button", () => loadDiary());
function syncDayButtons() {
  $("next").disabled = state?.day === state?.today;
  $("previous").disabled = state?.day === state?.earliest_day;
}
for (const [id, step] of [["previous", -1], ["next", 1]]) {
  onClick(id, () => loadDiary(shiftDay(desiredDay || state.day, step)), syncDayButtons);
}
$("day").addEventListener("change", () => loadDiary($("day").value).catch((error) => notice(error.message)));
