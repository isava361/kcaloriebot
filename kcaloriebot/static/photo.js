"use strict";
/* Food recognized from photos or a description by Claude. The server works on it
   in the background; only the job id is remembered here, so the result can be
   picked up after the sheet, or the whole app, has been closed. */
const MAX_PHOTOS = 10, PHOTO_SIDE = 1600, ANALYSIS_TTL = 60 * 60 * 1000;
let photos = [], analysis = null, pollTimer, pollDelay = 0, sendToken = 0;

/* --- Photos --- */
function readImage(source) {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error("Не удалось прочитать фото. Выберите снимок в JPEG или PNG."));
    image.src = source;
  });
}
/* Drawing an <img> applies the camera's EXIF orientation, and the re-encoded
   copy carries neither it nor the place where the photo was taken. */
async function drawPhoto(file, side = PHOTO_SIDE) {
  const url = URL.createObjectURL(file);
  try {
    const image = await readImage(url);
    const scale = Math.min(1, side / Math.max(image.naturalWidth, image.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
    const context = canvas.getContext("2d", {willReadFrequently: true});
    context.fillStyle = "#fff"; // JPEG has no transparency
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    return canvas;
  } finally { URL.revokeObjectURL(url); }
}
const photoError = (text) => { $("photo-form").querySelector(".form-error").textContent = text; };
async function addPhotos(input) {
  const files = [...input.files];
  input.value = "";
  photoError("");
  for (const file of files) {
    if (photos.length >= MAX_PHOTOS) { photoError(`За один раз можно отправить не больше ${MAX_PHOTOS} фото.`); break; }
    try { photos.push((await drawPhoto(file)).toDataURL("image/jpeg", 0.82)); }
    catch (error) { photoError(error.message); }
    renderPhotos();
  }
}
function renderPhotos() {
  $("photo-list").replaceChildren(...photos.map((source, index) => {
    const item = node("div", "", "thumb"), image = document.createElement("img");
    image.src = source;
    image.alt = `Фото ${index + 1}`;
    const remove = action("×", () => { photos.splice(index, 1); renderPhotos(); }, "");
    remove.setAttribute("aria-label", `Убрать фото ${index + 1}`);
    item.append(image, remove);
    return item;
  }));
}
for (const id of ["photo-camera", "photo-gallery"]) $(id).addEventListener("change", event => addPhotos(event.target));

/* --- The job --- */
const analysisKey = () => `kcalorie-analysis-${storageUser}`;
function saveAnalysis() {
  if (!storageUser) return;
  saveStorage(analysisKey(), analysis || {});
}
function restoreAnalysis() {
  const saved = readStorage(analysisKey());
  analysis = saved.id && Date.now() - saved.started < ANALYSIS_TTL ? saved : null;
  if (!analysis && saved.id) saveAnalysis();
  renderAnalysisCard();
  if (analysis?.status === "pending") pollSoon(0);
}
function setAnalysis(value) {
  clearTimeout(pollTimer);
  analysis = value;
  saveAnalysis();
  renderAnalysisCard();
}
function pollSoon(delay) {
  clearTimeout(pollTimer);
  pollDelay = delay;
  pollTimer = setTimeout(pollAnalysis, delay);
}
async function pollAnalysis() {
  const job = analysis;
  if (job?.status !== "pending" || expired) return;
  let update = null;
  try {
    const answer = await api(`analysis/${job.id}`);
    if (answer.status === "ready") update = {status: "ready", result: answer.result, error: answer.error || null}; // an error here: a correction failed, the earlier list stands
    else if (answer.status === "failed") update = {status: "failed", error: answer.error || "Распознать не получилось."};
  } catch (error) {
    if (error.status === 404) update = {status: "failed", error: "Результат уже не хранится. Отправьте фото ещё раз."};
    // Anything else is a hiccup of the connection: the job itself goes on.
  }
  if (analysis !== job) return;
  if (!update) { pollSoon(Math.min(6000, Math.max(1000, pollDelay * 1.4))); return; }
  setAnalysis({...job, ...update, edits: null});
  if ($("photo-dialog").open) showPhotoStage();
  else showToast(update.error || "Еда распознана — проверьте результат.", {label: "Открыть", run: async () => openPhoto(), kind: "result"});
}
function renderAnalysisCard() {
  const card = $("analysis-card");
  card.hidden = !analysis;
  if (!analysis) return;
  const text = {pending: "Распознаём еду…", ready: "Еда распознана. Проверьте и запишите.", failed: "Распознать еду не получилось."}[analysis.status];
  card.replaceChildren(node("p", text), action(analysis.status === "ready" ? "Проверить" : "Открыть", () => openPhoto()),
    action(analysis.status === "pending" ? "Отменить" : "Убрать", async () => { await forgetAnalysis(); resetPhotos(); }));
}
async function forgetAnalysis() {
  const job = analysis;
  setAnalysis(null);
  // Nobody waits for the answer: an unreachable job expires on the server by itself.
  if (job) api(`analysis/${job.id}`, "DELETE", undefined, {key: crypto.randomUUID(), attempts: 1}).catch(() => {});
}
function showPhotoStage() {
  const stage = sending ? "pending" : analysis?.status || "compose";
  $("photo-form").hidden = stage !== "compose";
  $("photo-wait").hidden = stage !== "pending";
  $("photo-failed").hidden = stage !== "failed";
  $("photo-review").hidden = stage !== "ready";
  $("photo-title").textContent = {compose: "Фото или описание", pending: "Распознаём", failed: "Не получилось", ready: "Проверьте еду"}[stage];
  if (stage === "pending") $("photo-wait-text").textContent = sending ? "Отправляем…" : "Claude рассматривает еду. Это может занять минуту-другую.";
  if (stage === "failed") $("photo-error").textContent = analysis.error;
  if (stage === "ready") renderReview();
  syncTelegram();
}
function openPhoto(from = "") {
  showPhotoStage();
  switchDialog("photo-dialog", from);
  if (analysis?.status === "ready") baselines.set($("photo-review"), formValues($("photo-review")));
}
/* A repeated tap after a lost answer reuses the key of the same photos and text. */
let sending = false, sentKey = null;
submit("photo-form", async (form) => {
  const text = form.get("text").trim();
  if (!photos.length && !text) throw new Error("Добавьте фото или опишите еду словами.");
  const now = currentLocalTime(), time = defaultTime();
  const data = {text: text || null, images: photos.map(source => ({media_type: "image/jpeg", data: source.slice(source.indexOf(",") + 1)})),
    // On a past day the record belongs there; otherwise the text may name the time.
    eaten_at: time === now ? null : time};
  const content = `${photos.length}|${photos.map(source => source.length).join()}|${text}`;
  if (sentKey?.content !== content) sentKey = {content, key: crypto.randomUUID()};
  const token = ++sendToken;
  sending = true;
  showPhotoStage();
  try {
    const {id} = await api("analysis", "POST", data, {key: sentKey.key, timeout: 90000, attempts: 1});
    if (token !== sendToken) { api(`analysis/${id}`, "DELETE", undefined, {key: crypto.randomUUID(), attempts: 1}).catch(() => {}); return; }
    sentKey = null;
    setAnalysis({id, status: "pending", started: Date.now(), eaten_at: data.eaten_at});
    pollSoon(1000);
  } catch (error) {
    if (token !== sendToken) return;
    if (error.status) sentKey = null;
    throw error.status === 404 || error.status === 405 ? new Error(explain(error, "Распознавание еды")) : error.status ? error : new Error("Отправить не удалось: связь прервалась. Попробуйте ещё раз.");
  } finally {
    if (token === sendToken) { sending = false; showPhotoStage(); }
  }
});
onClick("photo-cancel", async () => {
  sendToken++;
  sending = false;
  await forgetAnalysis();
  showPhotoStage();
});
onClick("photo-again", async () => { await forgetAnalysis(); showPhotoStage(); });

/* --- Checking the result --- */
const NUTRITION_SOURCES = {label: "КБЖУ с этикетки", manufacturer: "КБЖУ от производителя", owner: "КБЖУ с ваших слов", saved: "КБЖУ из избранного"};
const guessField = (row, name) => row.querySelector(`[data-field=${name}]`);
/* What the user has corrected so far, or the recognized food as it came. */
function reviewValues() {
  const form = $("photo-review");
  return {
    foods: [...$("guesses").children].map(row => ({...row.food, ...Object.fromEntries(["name", "amount", ...NUTRIENTS].map(field => [field, guessField(row, field).value]))})),
    eaten_at: form.dataset.now ? "" : form.elements.eaten_at.value,
    weight_kg: form.elements.weight_kg.value, save_weight: form.elements.save_weight.checked,
    correction: $("photo-correction").value,
  };
}
/* The recognized food with its values flattened and rounded to what the form shows. */
function recognizedFoods(result) {
  return result.foods.map(({values, amount, ...food}) => {
    const shown = amount == null ? null : tidy(amount, 1);
    return {...food, amount: shown, recognized: shown, ...Object.fromEntries(NUTRIENTS.map(key => [key, values[key] == null ? null : tidy(values[key])]))};
  });
}
function renderGuess(food) {
  const row = $("guess-template").content.firstElementChild.cloneNode(true);
  row.food = food;
  const serving = food.unit === "serving";
  for (const field of ["name", "amount", ...NUTRIENTS]) guessField(row, field).value = food[field] ?? "";
  row.querySelector(".unit").textContent = serving ? "порц." : "г";
  guessField(row, "amount").setAttribute("aria-label", serving ? "Количество порций" : "Вес, г");
  guessField(row, "calories").max = serving ? "50000" : "10000";
  for (const key of MACROS) guessField(row, key).max = serving ? "10000" : "100";
  row.querySelector("summary").textContent = `КБЖУ на ${serving ? "порцию" : "100 г"}`;
  row.querySelector(".ing-remove").addEventListener("click", () => { row.remove(); reviewChanged(); });
  $("guesses").append(row);
}
function renderReview() {
  const form = $("photo-review"), {result, edits} = analysis;
  form.reset();
  $("guesses").replaceChildren();
  (edits?.foods || recognizedFoods(result)).forEach(renderGuess);
  setWhen(form, edits?.eaten_at || result.eaten_at || analysis.eaten_at || "", currentLocalTime());
  $("photo-comment").textContent = result.comment || (result.foods.length ? "" : "Еды здесь не нашлось. Уточните, что на фото, или запишите её вручную.");
  $("photo-question").textContent = result.question || "";
  $("photo-question").hidden = !result.question;
  $("photo-correct-label").textContent = result.question ? "Ответ или поправка" : "Что поправить";
  $("photo-correction").value = edits?.correction || (analysis.error && analysis.correction) || "";
  form.querySelector(".form-error").textContent = edits ? "" : analysis.error || "";
  $("photo-weight").hidden = result.weight_kg == null;
  form.elements.save_weight.checked = edits ? edits.save_weight : result.weight_kg != null;
  setValue(form.elements.weight_kg, edits ? edits.weight_kg : result.weight_kg);
  updateReview();
}
function updateReview() {
  const totals = {calories: 0, protein: null, fat: null, carbs: null};
  for (const row of $("guesses").children) {
    const food = row.food, amount = toNumber(guessField(row, "amount").value);
    const factor = (amount || 0) / (food.unit === "serving" ? 1 : 100);
    for (const key of NUTRIENTS) {
      const value = toNumber(guessField(row, key).value);
      if (value != null) totals[key] = (totals[key] || 0) + value * factor;
    }
    const name = guessField(row, "name").value;
    row.querySelector(".guess-kcal").textContent = amount ? `${whole((toNumber(guessField(row, "calories").value) || 0) * factor)} ккал` : "";
    row.querySelector(".ing-remove").setAttribute("aria-label", `Убрать: ${name}`);
    const need = row.querySelector(".guess-need");
    need.hidden = Boolean(amount);
    need.textContent = food.unit === "serving" ? "Сколько порций, понять не удалось — укажите сами." : "Вес понять не удалось — укажите его сами.";
    // «На глаз» describes Claude's number, so it goes once the user puts their own.
    const untouched = amount === food.recognized && amount != null;
    const range = food.grams_range;
    const chips = [];
    if (food.weight_estimated && untouched) chips.push([range ? `вес на глаз: ${whole(range[0])}–${whole(range[2])} г` : "вес на глаз", "guessed"]);
    chips.push(NUTRITION_SOURCES[food.nutrition_source] ? [NUTRITION_SOURCES[food.nutrition_source], ""] : ["КБЖУ на глаз", "guessed"]);
    row.querySelector(".chips").replaceChildren(...chips.map(([text, className]) => node("span", text, className)));
  }
  const form = $("photo-review"), count = $("guesses").childElementCount;
  $("guess-total").hidden = !count;
  $("guess-total").replaceChildren(node("strong", `${whole(totals.calories)} ккал`), node("span", macroLine(totals)));
  form.elements.weight_kg.required = form.elements.save_weight.checked;
  form.querySelector("button:not([type=button])").textContent = count || $("photo-weight").hidden ? "Записать в дневник" : "Записать вес";
}
function reviewChanged() {
  updateReview();
  if (analysis?.status !== "ready") return;
  analysis.edits = reviewValues();
  saveAnalysis();
  syncTelegram();
}
$("photo-review").addEventListener("input", reviewChanged);
$("photo-correction").addEventListener("input", reviewChanged);
onClick("photo-correct", async () => {
  const text = $("photo-correction").value.trim();
  if (!text) { $("photo-correction").focus(); throw new Error("Напишите, что поправить."); }
  const shown = (foods) => JSON.stringify(foods.map(food => ["name", "amount", ...NUTRIENTS].map(key => String(food[key] ?? ""))));
  if (shown(reviewValues().foods) !== shown(recognizedFoods(analysis.result)) && !await confirmAction("Claude составит список заново, и ваши правки в нём пропадут. Продолжить?")) return;
  const job = analysis;
  const {id} = await api(`analysis/${job.id}/correct`, "POST", {text});
  setAnalysis({id, status: "pending", started: Date.now(), eaten_at: job.eaten_at, correction: text});
  showPhotoStage();
  pollSoon(1000);
});
onClick("photo-discard", async () => {
  if (!await confirmAction("Не записывать эту еду? Результат будет удалён.")) return;
  await forgetAnalysis();
  resetPhotos();
  $("photo-dialog").close();
});
function resetPhotos() {
  photos = [];
  renderPhotos();
  $("photo-form").reset();
}
submit("photo-review", async (form) => {
  // Read from the page: the submitted fields are disabled, their values are not.
  const review = reviewValues(), eatenAt = form.get("eaten_at");
  const weight = !$("photo-weight").hidden && review.save_weight ? toNumber(review.weight_kg) : null;
  const items = review.foods.map(food => {
    const item = {name: food.name, unit: food.unit, [food.unit === "serving" ? "amount" : "grams"]: toNumber(food.amount)};
    for (const key of NUTRIENTS) item[key] = toNumber(food[key]);
    if (food.unit === "serving" && food.serving_grams != null) item.serving_grams = food.serving_grams;
    return item;
  });
  if (!items.length && weight == null) throw new Error("Записывать нечего: в списке не осталось еды.");
  const saved = items.length ? await api("entries/batch", "POST", {eaten_at: eatenAt, items, weight_kg: weight})
    : {entries: [], weight: await api("weights", "POST", {measured_at: eatenAt, weight_kg: weight})};
  await forgetAnalysis();
  resetPhotos();
  $("photo-dialog").close();
  tg?.HapticFeedback?.notificationOccurred("success");
  const day = eatenAt.slice(0, 10);
  const parts = [];
  if (saved.entries.length) parts.push(`${recordsText(saved.entries.length)}, ${whole(kcalOf(saved.entries))} ккал`);
  if (saved.weight) parts.push(`вес ${kilos(saved.weight.weight_kg)}`);
  undoToast(`Записано: ${parts.join(" и ")}`, async () => {
    if (saved.weight) await api(`weights/${saved.weight.weight_id}`, "DELETE", {version: saved.weight.version});
    await removeEntries(saved.entries, day);
  });
  await loadDiary(day);
});
