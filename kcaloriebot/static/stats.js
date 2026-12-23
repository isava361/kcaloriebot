"use strict";
/* Nutrition over a week or a month. */
let statsGeneration = 0, statsPeriod = "week", statsDay = "", statsRange = null;
const kcalText = (day) => day.calories == null ? "нет записей" : `${whole(day.calories)} ккал`;
const readout = () => node("p", "", "readout");
function periodTitle(result) {
  return result.period === "month" ? capitalize(inUtc(result.start, {month: "long", year: "numeric"})) : `${prettyDay(result.start)} — ${prettyDay(result.end)}`;
}
/* An average with its goal beside it, as a number and as a bar. */
function averageRow(name, className, value, goal, unit) {
  const row = node("div", "", "average");
  const known = value != null;
  const title = node("span", "", "macro-name");
  if (className) title.append(node("span", "", `dot ${className}`));
  title.append(name);
  row.append(title, node("strong", known ? `${unit === "ккал" ? whole(value) : fmt(value)} ${unit}` : "нет данных"),
    node("small", goal == null ? "" : `цель ${whole(goal)}${known ? ` · ${Math.round(value / goal * 100)}%` : ""}`));
  if (goal != null) {
    const bar = node("i", "", "macro-bar"), fill = node("b", "", className || "energy-fill");
    fill.style.width = `${Math.min(100, (value || 0) / goal * 100)}%`;
    bar.append(fill);
    row.append(bar);
  }
  return row;
}
async function openDay(day) {
  showView("diary");
  await loadDiary(day);
}
function renderStats(result) {
  const content = $("stats-content");
  const goals = result.goals || state.goals || {};
  const goal = goals.calories ?? null;
  $("stats-range").textContent = periodTitle(result);
  content.replaceChildren();
  if (!result.logged_days) {
    content.append(node("p", "За этот период нет записей. День без записей — это отсутствие данных, а не ноль калорий.", "empty"));
    return;
  }
  const card = node("section", "", "card");
  const line = readout(), text = node("span", ""), figure = node("div", "");
  const open = action("Открыть день", () => openDay(result.days[picked].day), "");
  let picked = result.days.findLastIndex(day => day.calories != null);
  line.append(text, open);
  const describe = (index) => `${fullDay(result.days[index].day)}: ${kcalText(result.days[index])}`;
  const legend = node("p", "", "legend small muted");
  if (goal) legend.append(node("span", `цель ${whole(goal)} ккал`, "key goal-key"));
  if (goal && result.days.some(day => day.calories > goal)) legend.append(node("span", "выше цели", "key over-key"));
  if (result.days.some(day => day.calories == null)) legend.append(node("span", "нет записей", "key none-key"));
  card.append(node("h2", "Калории по дням"), figure, legend, line);
  content.append(card);
  // The chart measures its box, so it is drawn once the card is on the page.
  columnChart(figure, {days: result.days, goal, selected: picked, label: "Калории по дням. Стрелки выбирают день, Enter открывает его.", describe,
    onOpen: (index) => openDay(result.days[index].day).catch(error => notice(error.message)),
    onSelect(index) {
      picked = index;
      const day = result.days[index];
      text.replaceChildren(node("strong", kcalText(day)), node("small", capitalize(inUtc(day.day, {weekday: "short", day: "numeric", month: "short"}))));
      if (MACROS.some(key => day[key] != null)) text.append(node("small", macroLine(day)));
    }});
  const averages = result.averages || {calories: result.average_logged_day, protein: null, fat: null, carbs: null};
  const box = node("section", "", "card averages");
  box.append(node("h2", "В среднем за день"),
    node("p", `По ${result.logged_days} ${plural(result.logged_days, "дню", "дням", "дням")} с записями из ${result.days.length}`, "muted small"),
    averageRow("Калории", "", averages.calories, goal, "ккал"),
    ...MACROS.map(key => averageRow(MACRO_NAMES[key], key, averages[key], goals[key] ?? null, "г")));
  if (MACROS.some(key => result.totals[key] != null && result.totals[`${key}_coverage`] < result.totals.entry_count)) box.append(node("p", "БЖУ указаны не для всех записей, поэтому на деле их больше.", "muted small"));
  content.append(box);
  const table = document.createElement("details");
  table.className = "card list";
  table.append(node("summary", "Все дни списком"), ...result.days.map(day => {
    const row = action("", () => openDay(day.day), "item");
    row.append(node("span", capitalize(inUtc(day.day, {weekday: "short", day: "numeric", month: "short"}))), node("small", kcalText(day)));
    return row;
  }));
  content.append(table);
}
async function loadStats() {
  const generation = ++statsGeneration;
  const content = $("stats-content");
  document.querySelectorAll("[data-stats-period]").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.statsPeriod === statsPeriod)));
  content.setAttribute("aria-busy", "true");
  if (!content.childElementCount) $("stats-status").textContent = "Загрузка…";
  try {
    const result = await api(`statistics?${new URLSearchParams({day: statsDay, period: statsPeriod})}`);
    if (generation !== statsGeneration) return;
    $("stats-status").textContent = "";
    renderStats(result);
    statsRange = result;
    syncStatsButtons();
  } catch (error) {
    if (generation !== statsGeneration) return;
    content.replaceChildren();
    $("stats-status").replaceChildren(node("span", `${error.message} `), action("Повторить", loadStats));
  } finally {
    if (generation === statsGeneration) content.removeAttribute("aria-busy");
  }
}
function shiftStats(step) {
  const last = new Date(`${statsDay}T12:00:00Z`);
  if (statsPeriod === "month") last.setUTCMonth(last.getUTCMonth() + (step > 0 ? 2 : 0), 0);
  else last.setUTCDate(last.getUTCDate() + 7 * step);
  const day = last.toISOString().slice(0, 10);
  statsDay = day > state.today ? state.today : day < state.earliest_day ? state.earliest_day : day;
  return loadStats();
}
function syncStatsButtons() {
  $("stats-next").disabled = statsRange?.end >= state.today;
  $("stats-previous").disabled = statsRange?.start <= state.earliest_day;
}
onClick("stats-previous", () => shiftStats(-1), syncStatsButtons);
onClick("stats-next", () => shiftStats(1), syncStatsButtons);
document.querySelectorAll("[data-stats-period]").forEach(button => button.addEventListener("click", () => { statsPeriod = button.dataset.statsPeriod; loadStats(); }));
