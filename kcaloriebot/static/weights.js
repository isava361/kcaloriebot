"use strict";
/* The weight journal: a chart with the smoothed trend and every measurement. */
let weightOffset = 0, weightPeriod = "30", weightGeneration = 0, editingWeight = null;
/* The scales show hundredths at most; the bot stores what was typed. */
const kilos = (value) => `${fmt(value)} кг`;
function openWeight(record = null, from = "") {
  editingWeight = record;
  const form = $("weight-form");
  form.reset();
  // The journal is not tied to the day open in the diary: a new weight is of now.
  setWhen(form, record ? localInput(record.measured_at_utc) : "", currentLocalTime());
  form.elements.measured_at.disabled = Boolean(record);
  // Only the number of an existing measurement can be corrected.
  form.querySelector(".when-toggle").disabled = Boolean(record);
  if (record) {
    form.elements.weight_kg.value = record.weight_kg;
    form.querySelector(".when-toggle").textContent = whenText(whenInput(form).value);
  }
  $("weight-title").textContent = record ? "Исправить вес" : "Записать вес";
  $("weight-save").textContent = record ? "Сохранить вес" : "Записать вес";
  switchDialog("weight-dialog", from);
}
function renderWeightSummary(result) {
  const box = $("weights-summary");
  if (!result.latest) { box.replaceChildren(node("p", "Измерений пока нет. Запишите первое — появится график.", "muted")); return; }
  const value = node("div", "", "energy");
  value.append(node("strong", fmt(result.latest.weight_kg)), node("span", "кг"));
  const notes = [capitalize(relativeDay(localInput(result.latest.measured_at_utc).slice(0, 10)))];
  if (result.average != null) notes.push(`среднее за 7 дней ${kilos(result.average)}`);
  box.replaceChildren(value, node("p", notes.join(" · "), "muted small"));
  if (result.average != null && result.previous_average != null) {
    const change = Math.round((result.average - result.previous_average) * 10) / 10;
    box.append(node("p", change ? `За неделю ${change > 0 ? "+" : "−"}${kilos(Math.abs(change))}` : "За неделю без изменений", "weight-change"));
  }
}
function renderWeightChart(days) {
  const host = $("weight-chart");
  host.replaceChildren();
  if (!days.length) { host.append(node("p", "За этот период нет измерений.", "empty")); return; }
  const card = node("section", "", "card"), figure = node("div", ""), line = readout(), text = node("span", "");
  const trend = days.some(day => day.trend != null);
  const words = (day) => `${kilos(day.weight_kg)}${day.trend == null ? "" : `, тренд ${kilos(day.trend)}`}`;
  const legend = node("p", "", "legend small muted");
  legend.append(node("span", "измерения за день", "key dot-key"));
  if (trend) legend.append(node("span", "тренд", "key line-key"));
  line.append(text);
  card.append(figure, legend, line);
  host.append(card);
  weightChart(figure, {days, selected: days.length - 1, label: "График веса. Стрелки выбирают день.",
    describe: (index) => `${fullDay(days[index].day)}: ${words(days[index])}`,
    onSelect(index) {
      const day = days[index];
      text.replaceChildren(node("strong", kilos(day.weight_kg)), node("small", `${fullDay(day.day)}${day.trend == null ? "" : ` · тренд ${kilos(day.trend)}`}`));
    }});
  const table = document.createElement("details");
  table.className = "plain";
  table.append(node("summary", "Средний вес по дням списком"), ...[...days].reverse().map(day => {
    const row = node("p", "", "item");
    row.append(node("span", prettyDay(day.day)), node("small", words(day)));
    return row;
  }));
  card.append(table);
}
function renderMeasurement(record) {
  const row = node("article", "", "entry");
  const when = whenText(localInput(record.measured_at_utc));
  const main = action("", () => openWeight(record), "entry-main");
  main.setAttribute("aria-label", `Изменить: ${kilos(record.weight_kg)}, ${when}`);
  main.append(node("span", when), node("span", kilos(record.weight_kg), "entry-kcal"));
  const remove = action("×", async () => {
    if (!await confirmAction(`Удалить измерение ${kilos(record.weight_kg)}?`)) return;
    await api(`weights/${record.weight_id}`, "DELETE", {version: record.version}).finally(() => loadWeights());
  }, "more-button");
  remove.setAttribute("aria-label", `Удалить: ${kilos(record.weight_kg)}, ${when}`);
  row.append(main, remove);
  return row;
}
async function loadWeights(append = false) {
  const generation = ++weightGeneration;
  document.querySelectorAll("[data-weight-period]").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.weightPeriod === weightPeriod)));
  $("weight-chart").setAttribute("aria-busy", "true");
  if (!$("weight-chart").childElementCount) $("weight-status").textContent = "Загрузка…";
  try {
    const result = await api(`weights?${new URLSearchParams({day: state.today, offset: String(append ? weightOffset : 0), period: weightPeriod})}`);
    if (generation !== weightGeneration) return;
    $("weight-status").textContent = "";
    const rows = result.items.map(renderMeasurement);
    if (append) $("weight-list").append(...rows);
    else {
      renderWeightSummary(result);
      renderWeightChart(result.days);
      $("weight-list").replaceChildren(...rows);
    }
    $("weight-list").hidden = !$("weight-list").childElementCount;
    weightOffset = result.offset + result.items.length;
    $("weights-more").hidden = !result.has_next;
  } catch (error) {
    if (generation === weightGeneration) $("weight-status").replaceChildren(node("span", `${error.message} `), action("Повторить", () => loadWeights(append)));
  } finally {
    if (generation === weightGeneration) $("weight-chart").removeAttribute("aria-busy");
  }
}
submit("weight-form", async form => {
  const data = {weight_kg: Number(form.get("weight_kg"))};
  if (editingWeight) data.version = editingWeight.version; else data.measured_at = form.get("measured_at");
  await api(editingWeight ? `weights/${editingWeight.weight_id}` : "weights", editingWeight ? "PATCH" : "POST", data);
  clearDraft("weight-form");
  const from = $("weight-dialog").dataset.from;
  $("weight-dialog").close();
  tg?.HapticFeedback?.notificationOccurred("success");
  // Reached from the goal calculator, which was waiting for a weight.
  if (from === "plan-dialog") { await openPlan(); return; }
  await loadWeights();
});
onClick("weight-add", () => openWeight());
onClick("weights-more", () => loadWeights(true));
document.querySelectorAll("[data-weight-period]").forEach(button => button.addEventListener("click", () => { weightPeriod = button.dataset.weightPeriod; loadWeights(); }));
