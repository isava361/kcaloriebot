"use strict";
/* «Ещё»: goals and their calculator, time zone, reminders, export. */
let settings = null;
const GOAL_FIELDS = {goal: "calories", protein_goal: "protein", fat_goal: "fat", carbs_goal: "carbs"};
function renderGoals() {
  const goals = state.goals || {};
  $("goals-value").textContent = goals.calories != null ? `${whole(goals.calories)} ккал` : MACROS.some(key => goals[key] != null) ? "по БЖУ" : "не задана";
}
async function loadSettings() {
  renderGoals();
  try {
    settings = await api("settings");
    $("settings-status").textContent = "";
    $("settings-list").hidden = false;
    $("timezone-value").textContent = settings.timezone;
    $("reminder-value").textContent = settings.reminder ? `каждый день в ${settings.reminder}` : "выключено";
    $("weekly-summary").checked = settings.weekly_summary;
  } catch (error) {
    $("settings-list").hidden = !settings;
    $("settings-status").textContent = explain(error, "Настройки");
  }
}

/* --- Goals --- */
function openGoals() {
  for (const [field, key] of Object.entries(GOAL_FIELDS)) $("goal-form").elements[field].value = state.goals?.[key] ?? (key === "calories" ? state.goal ?? "" : "");
  openDialog("goal-dialog");
}
onClick("goal-button", openGoals);
onClick("goals-item", openGoals);
submit("goal-form", async (form) => {
  const goals = {};
  for (const [field, key] of Object.entries(GOAL_FIELDS)) goals[key] = toNumber(form.get(field));
  await api("profile", "PUT", {goals});
  $("goal-dialog").close();
  await loadDiary(state.day);
  renderGoals();
});

/* --- The goal calculator: a suggestion, applied only on request --- */
let plan = null, planFrom = "";
const planForm = $("plan-form");
const choice = (name) => planForm.elements[name].value;
function showPlan(result) {
  $("plan-form").hidden = result;
  $("plan-apply").hidden = !result;
  $("plan-dialog").scrollTop = 0;
  syncTelegram();
}
function syncRate() {
  const keep = choice("target") === "keep";
  $("plan-rate").hidden = keep || !choice("target");
}
planForm.addEventListener("change", syncRate);
async function openPlan(from = planFrom) {
  planFrom = from;
  $("plan-form").hidden = $("plan-apply").hidden = true;
  $("plan-status").textContent = "Загрузка…";
  switchDialog("plan-dialog", from);
  try {
    plan = await api("goal-plan");
    $("plan-status").textContent = "";
    fillPlanForm();
    renderPlan();
  } catch (error) { $("plan-status").textContent = explain(error, "Расчёт цели"); }
}
function fillPlanForm() {
  const {body, weight_kg: weight} = plan;
  planForm.reset();
  planForm.elements.birth_year.max = Number(state.today.slice(0, 4)) - 10;
  for (const [name, value] of Object.entries(body || {})) if (planForm.elements[name]) planForm.elements[name].value = value;
  if (body?.rate_kg_week && !planForm.elements.rate_kg_week.value) {
    // A pace set elsewhere that is not among the options must not be lost.
    planForm.elements.rate_kg_week.append(new Option(`${fmt(body.rate_kg_week)} кг в неделю`, body.rate_kg_week, true, true));
  } else if (!body?.rate_kg_week) planForm.elements.rate_kg_week.value = "0.5";
  syncRate();
  $("plan-weight").textContent = weight == null ? "Для расчёта нужен вес: запишите его хотя бы раз." : `Вес: ${kilos(weight)}, последнее измерение.`;
  $("plan-add-weight").hidden = weight != null;
  $("plan-forget").hidden = !body;
  baselines.set(planForm, formValues(planForm));
}
function planNumber(label, value) {
  const item = node("div", "");
  item.append(node("span", label), node("strong", value));
  return item;
}
function renderPlan() {
  const {plan: suggestion, reason, adaptive} = plan;
  if (!suggestion) {
    if (plan.body && reason) $("plan-status").textContent = reason;
    showPlan(false);
    return;
  }
  const box = $("plan-result");
  const energy = node("div", "", "energy dish-energy");
  energy.append(node("strong", whole(suggestion.calories)), node("span", "ккал в день"));
  const macros = node("div", "", "plan-macros");
  macros.append(...MACROS.map(key => planNumber(MACRO_NAMES[key], suggestion[key] == null ? "—" : `${whole(suggestion[key])} г`)));
  const card = node("section", "", "dish-card");
  card.append(energy, macros);
  const how = [suggestion.method === "adaptive"
    ? `Посчитали по вашему дневнику: сколько вы ели и как менялся вес. Выходит, вы тратите около ${whole(suggestion.tdee)} ккал в день.`
    : `Посчитали по росту, весу, возрасту и активности. В покое тело тратит около ${whole(suggestion.bmr)} ккал в день, с вашей активностью — около ${whole(suggestion.tdee)} ккал.`];
  if (adaptive?.available) {
    const change = adaptive.weight_change_kg;
    const facts = [`${adaptive.days_logged} ${plural(adaptive.days_logged, "день", "дня", "дней")} с записями`];
    if (change != null) facts.push(Math.abs(change) < 0.05 ? "вес не изменился" : `вес ${change > 0 ? "вырос" : "снизился"} на ${kilos(Math.abs(change))}`);
    if (suggestion.method !== "adaptive" && adaptive.tdee != null) facts.push(`по ним расход — ${whole(adaptive.tdee)} ккал`);
    how.push(`Основа: ${facts.join(", ")}.`);
  } else if (adaptive?.reason) how.push(adaptive.reason);
  box.replaceChildren(card, ...how.map(text => node("p", text)));
  if (suggestion.notes?.length) {
    const list = node("ul", "", "notes");
    list.append(...suggestion.notes.map(text => node("li", text)));
    box.append(list);
  }
  box.append(node("p", "Это ориентир, а не медицинская рекомендация.", "muted small"));
  showPlan(true);
}
submit("plan-form", async (form) => {
  const target = form.get("target");
  const body = {sex: form.get("sex"), birth_year: Number(form.get("birth_year")), height_cm: Number(form.get("height_cm")),
    activity: form.get("activity"), target, rate_kg_week: target === "keep" ? 0 : Number(form.get("rate_kg_week"))};
  await api("profile", "PUT", {body});
  plan = await api("goal-plan");
  $("plan-status").textContent = "";
  fillPlanForm();
  renderPlan();
});
submit("plan-apply", async () => {
  const {calories, protein, fat, carbs} = plan.plan;
  await api("profile", "PUT", {goals: {calories, protein, fat, carbs}});
  $("plan-dialog").close();
  tg?.HapticFeedback?.notificationOccurred("success");
  await loadDiary(state.day);
  renderGoals();
  notice(`Цель на день: ${whole(calories)} ккал.`);
});
onClick("plan-edit", () => showPlan(false));
onClick("plan-add-weight", () => openWeight(null, "plan-dialog"));
onClick("plan-forget", async () => {
  if (!await confirmAction("Удалить пол, возраст, рост и активность? Дневная цель останется.")) return;
  await api("profile", "PUT", {body: null});
  await openPlan();
});
onClick("plan-item", () => openPlan(""));
onClick("goal-plan", () => openPlan("goal-dialog"));

/* --- Time zone --- */
function zoneOffset(zone) {
  try {
    return new Intl.DateTimeFormat("en-US", {timeZone: zone, timeZoneName: "shortOffset"}).formatToParts(new Date()).find(part => part.type === "timeZoneName").value.replace("GMT", "UTC");
  } catch { return ""; }
}
function renderZones() {
  const query = $("timezone-search").value.trim().toLowerCase().replaceAll(" ", "_");
  const all = [...new Set([...settings.timezones, ...(Intl.supportedValuesOf?.("timeZone") || [])])];
  const found = query ? all.filter(zone => zone.toLowerCase().includes(query)) : settings.timezones;
  const shown = found.slice(0, 40);
  $("timezone-status").textContent = !found.length ? "Такого пояса нет. Названия пишутся латиницей: Moscow, Yekaterinburg, Berlin." : found.length > shown.length ? "Показаны первые 40 — уточните поиск." : "";
  $("timezone-list").replaceChildren(...shown.map(zone => {
    const button = action("", () => chooseZone(zone), "item");
    button.append(node("span", zone.replaceAll("_", " ")), node("small", zoneOffset(zone)));
    if (zone === settings.timezone) button.setAttribute("aria-current", "true");
    return button;
  }));
}
async function chooseZone(zone) {
  if (zone === settings.timezone) { $("timezone-dialog").close(); return; }
  if (!await confirmAction(`Перейти на пояс ${zone}? Дни дневника пересчитаются: записи около полуночи могут перейти в соседний день.`)) return;
  await api("profile", "PUT", {timezone: zone});
  $("timezone-dialog").close();
  await Promise.all([loadDiary(), loadSettings()]);
  notice(`Часовой пояс: ${zone}.`);
}
onClick("timezone-item", () => { $("timezone-search").value = ""; renderZones(); openDialog("timezone-dialog"); });
$("timezone-search").addEventListener("input", renderZones);

/* --- Reminder, weekly summary, export --- */
onClick("reminder-item", () => {
  $("reminder-form").elements.time.value = settings.reminder || "20:00";
  $("reminder-off").hidden = !settings.reminder;
  $("reminder-form").querySelector("button:not([type=button])").textContent = settings.reminder ? "Сохранить время" : "Включить напоминание";
  openDialog("reminder-dialog");
});
async function saveReminder(reminder) {
  await api("profile", "PUT", {reminder});
  $("reminder-dialog").close();
  await loadSettings();
  notice(reminder ? `Напомним каждый день в ${reminder}.` : "Напоминание выключено.");
}
submit("reminder-form", (form) => saveReminder(form.get("time").slice(0, 5)));
onClick("reminder-off", () => saveReminder(null));
$("weekly-summary").addEventListener("change", async event => {
  const box = event.target, wanted = box.checked;
  box.disabled = true;
  try { await api("profile", "PUT", {weekly_summary: wanted}); }
  catch (error) { box.checked = !wanted; notice(error.message); }
  finally { box.disabled = false; }
});
onClick("export-item", async () => {
  try {
    const {sent} = await api("export", "POST", {}, {timeout: 60000});
    notice(sent.length ? `Отправили в чат с ботом: ${sent.map(name => ({food: "дневник питания", weight: "журнал веса"})[name] || name).join(" и ")}.` : "Выгружать пока нечего: записей нет.");
  } catch (error) { throw new Error(explain(error, "Выгрузка")); }
});
