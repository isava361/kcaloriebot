"use strict";
/* Adding food: one search over everything the user already ate, the record form,
   Open Food Facts on request, and the list of favorites. */
let editingEntry = null, foodTemplate = null;

/* --- What a form's numbers mean: per 100 g or per serving --- */
const unitStash = new WeakMap();
const setValue = (field, value) => { field.value = value == null ? "" : value; };
const tidy = (value, digits = 2) => Math.round(value * 10 ** digits) / 10 ** digits;
const nutrientFields = (form) => NUTRIENTS.map(key => form.elements[key]);
function unitLimits(form) {
  const serving = form.elements.unit.value === "serving";
  form.elements.calories.max = serving ? "50000" : "10000";
  for (const key of MACROS) form.elements[key].max = serving ? "10000" : "100";
  form.elements.serving_grams.closest("label").hidden = !serving || form.elements.unit.disabled;
}
/* The numbers belong to the old unit. With a known serving weight they are
   converted; without one they are cleared, never silently reinterpreted. What
   was there is kept, so that switching back restores it exactly. */
function convertUnit(form) {
  const serving = form.elements.unit.value === "serving";
  const fields = nutrientFields(form), amount = form.elements.grams;
  const values = fields.map(field => field.value), oldAmount = amount?.value;
  const weight = toNumber(form.elements.serving_grams.value);
  const stash = unitStash.get(form);
  let note = "";
  if (stash && stash.unit === form.elements.unit.value && String(stash.shown) === String(values)) {
    fields.forEach((field, index) => { field.value = stash.values[index]; });
    if (amount) amount.value = stash.shownAmount === oldAmount ? stash.amount : weight ? tidy(serving ? oldAmount / weight : oldAmount * weight) : serving ? 1 : 100;
  } else if (weight > 0) {
    const factor = serving ? weight / 100 : 100 / weight;
    fields.forEach(field => { if (field.value !== "") field.value = tidy(field.value * factor); });
    if (amount?.value) amount.value = tidy(serving ? amount.value / weight : amount.value * weight);
    note = `Пересчитали: порция весит ${fmt(weight)} г.`;
  } else {
    fields.forEach(field => { field.value = ""; });
    if (amount) amount.value = serving ? 1 : 100;
    if (values.some(value => value !== "")) note = serving
      ? "Прежние числа были на 100 г. Укажите вес порции — пересчитаем, или введите значения порции заново."
      : "Прежние числа были на порцию неизвестного веса. Введите значения на 100 г заново.";
  }
  unitStash.set(form, {unit: serving ? "100g" : "serving", values, amount: oldAmount,
    shown: fields.map(field => field.value), shownAmount: amount?.value});
  return note;
}
/* The weight arrived after the numbers were cleared: now they can be converted. */
function convertCleared(form) {
  const stash = unitStash.get(form), weight = toNumber(form.elements.serving_grams.value);
  const fields = nutrientFields(form);
  if (!(weight > 0) || form.elements.unit.value !== "serving" || stash?.unit !== "100g" || fields.some(field => field.value !== "")) return "";
  fields.forEach((field, index) => { if (stash.values[index] !== "") field.value = tidy(stash.values[index] * weight / 100); });
  if (fields.every(field => field.value === "")) return "";
  stash.shown = fields.map(field => field.value);
  return `Пересчитали: порция весит ${fmt(weight)} г.`;
}

/* --- The record form --- */
const foodForm = $("food-form");
function foodNote(text) { $("food-unit-note").textContent = text; $("food-unit-note").hidden = !text; }
function foodUnit() {
  const serving = foodForm.elements.unit.value === "serving";
  $("amount-label").textContent = serving ? "Съедено порций" : "Съедено, г";
  $("values-legend").textContent = serving ? "На одну порцию" : "На 100 г";
  foodForm.elements.grams.max = serving ? "1000" : "100000";
  unitLimits(foodForm);
  renderFoodTotal();
}
function renderFoodTotal() {
  const serving = foodForm.elements.unit.value === "serving";
  const factor = toNumber(foodForm.elements.grams.value) / (serving ? 1 : 100);
  const totals = Object.fromEntries(NUTRIENTS.map(key => {
    const value = toNumber(foodForm.elements[key].value);
    return [key, value == null ? null : value * factor];
  }));
  const known = totals.calories != null && factor > 0;
  $("food-total").replaceChildren(...(known
    ? [node("strong", `${whole(totals.calories)} ккал`), node("span", MACROS.some(key => totals[key] != null) ? macroLine(totals) : "")]
    : [node("span", "Введите калории — посчитаем, сколько вышло.")]));
}
/* A serving weight taken from a favorite or an earlier record describes that very
   food. Once the name or the values change it is another food, and the weight goes;
   put them back and it returns. A weight the user typed is theirs. */
let servingOrigin = null;
function foodSignature() {
  return JSON.stringify([foodForm.elements.name.value.trim().replace(/\s+/g, " ").toLocaleLowerCase("ru"),
    ...nutrientFields(foodForm).map(field => toNumber(field.value))]);
}
function checkServingWeight() {
  const field = foodForm.elements.serving_grams;
  if (!servingOrigin) return;
  const same = foodSignature() === servingOrigin.signature;
  if (same && servingOrigin.dropped) {
    field.value = servingOrigin.weight;
    servingOrigin.dropped = false;
    foodNote("");
  } else if (!same && !servingOrigin.dropped) {
    field.value = "";
    servingOrigin.dropped = true;
    if (foodForm.elements.unit.value === "serving") foodNote(`Вес порции относился к «${servingOrigin.name}» — для другой еды укажите свой.`);
  }
}
function setTemplate(template) {
  foodTemplate = template;
  const {servings, grams: total} = template?.nutrition || {};
  const weight = servings && total != null ? tidy(total / servings, 3) : null;
  setValue(foodForm.elements.serving_grams, weight);
  servingOrigin = weight == null ? null : {name: template.name, weight, signature: foodSignature(), dropped: false};
  unitStash.delete(foodForm);
  foodNote("");
}
/* `entry` is a record to edit or, with `template`, food to prefill a new one. */
function openFood(entry = null, {template = false, name = "", hint = "", from = ""} = {}) {
  clearFoodSuggestions();
  editingEntry = template ? null : entry;
  const form = foodForm;
  form.reset();
  form.elements.name.required = entry?.name !== null;
  form.elements.unit.disabled = Boolean(editingEntry);
  form.elements.unit.value = entry?.unit || "100g";
  form.elements.name.value = name;
  $("food-title").textContent = editingEntry ? "Изменить запись" : "Новая запись";
  $("food-save").textContent = editingEntry ? "Сохранить изменения" : "Добавить в дневник";
  $("food-hint").textContent = hint;
  $("food-hint").hidden = !hint;
  if (entry) {
    form.elements.name.value = entry.name || "";
    form.elements.grams.value = tidy(entry.nutrition.servings ?? entry.nutrition.grams, template && entry.unit !== "serving" ? 1 : 3);
    for (const key of NUTRIENTS) setValue(form.elements[key], entry.values[key] == null ? null : tidy(entry.values[key], 3));
  }
  setTemplate(template ? entry : null);
  setWhen(form, editingEntry ? localInput(entry.eaten_at_utc) : "");
  if (editingEntry) whenInput(form).min = "";
  foodUnit();
  switchDialog("food-dialog", from);
}
let foodSearchTimer, foodSearchGeneration = 0;
function clearFoodSuggestions() {
  clearTimeout(foodSearchTimer);
  foodSearchGeneration++;
  $("food-suggestions").hidden = true;
  $("food-suggestions-list").replaceChildren();
  $("food-suggestions-status").textContent = "";
}
function useFoodFavorite(favorite) {
  const form = foodForm;
  if (editingEntry || form.dataset.submitting) return;
  const unitChanged = form.elements.unit.value !== favorite.unit;
  form.elements.name.value = favorite.name;
  form.elements.unit.value = favorite.unit;
  if (unitChanged || !form.elements.grams.value) form.elements.grams.value = favorite.unit === "serving" ? "1" : "100";
  const values = Object.fromEntries(NUTRIENTS.map(key => [key, favorite[`${key}_per_100g`]]));
  for (const key of NUTRIENTS) setValue(form.elements[key], values[key]);
  setTemplate({name: favorite.name, unit: favorite.unit, values,
    nutrition: {grams: favorite.unit === "serving" ? favorite.serving_grams : 100,
      servings: favorite.unit === "serving" ? 1 : null}});
  foodUnit();
  clearFoodSuggestions();
  saveDraft(form);
  syncTelegram();
  form.elements.grams.focus({preventScroll:true});
}
foodForm.elements.name.addEventListener("input", event => {
  clearFoodSuggestions();
  const query = event.target.value.trim();
  if (!query || editingEntry || event.isComposing) return;
  const generation = foodSearchGeneration;
  foodSearchTimer = setTimeout(async () => {
    const current = () => generation === foodSearchGeneration && $("food-dialog").open && !foodForm.dataset.submitting;
    if (!current()) return;
    $("food-suggestions").hidden = false;
    $("food-suggestions-status").textContent = "Ищем в избранном…";
    try {
      const page = await api(`favorites?${new URLSearchParams({q: query})}`);
      if (!current()) return;
      $("food-suggestions-status").textContent = page.items.length
        ? "Из избранного · нажмите, чтобы заполнить форму"
        : "В избранном не найдено — можно заполнить вручную.";
      for (const favorite of page.items.slice(0, 5)) {
        const unit = favorite.unit === "serving" ? "порцию" : "100 г";
        $("food-suggestions-list").append(action(`${favorite.name} · ${whole(favorite.calories_per_100g)} ккал на ${unit}`, () => useFoodFavorite(favorite), ""));
      }
    } catch {
      if (current()) $("food-suggestions-status").textContent = "Не удалось загрузить избранное. Можно продолжить вручную.";
    }
  }, 250);
});
$("food-dialog").addEventListener("close", clearFoodSuggestions);
foodForm.addEventListener("input", event => {
  if (event.target.name === "serving_grams") servingOrigin = null; else checkServingWeight();
  renderFoodTotal();
});
foodForm.elements.serving_grams.addEventListener("change", () => {
  const note = convertCleared(foodForm);
  if (!note) return;
  foodNote(note);
  renderFoodTotal();
});
foodForm.elements.unit.addEventListener("change", () => {
  const inherited = servingOrigin && !servingOrigin.dropped;
  foodNote(convertUnit(foodForm));
  // The same food in other units is still the food its weight came from.
  if (inherited) servingOrigin.signature = foodSignature();
  foodUnit();
});
submit("food-form", async (form) => {
  const data = {name: form.get("name"), eaten_at: form.get("eaten_at"), unit: foodForm.elements.unit.value};
  for (const key of [...NUTRIENTS, "grams"]) data[key] = toNumber(form.get(key));
  if (data.unit === "serving") {
    data.amount = data.grams;
    delete data.grams;
    if (!editingEntry && toNumber(form.get("serving_grams")) != null) data.serving_grams = toNumber(form.get("serving_grams"));
  }
  if (editingEntry) data.version = editingEntry.version;
  const request = api(editingEntry ? `entries/${editingEntry.entry_id}` : "entries", editingEntry ? "PATCH" : "POST", data);
  await (editingEntry ? refreshOnConflict(request) : request);
  foodForm.reset();
  await added("food-dialog", data.eaten_at.slice(0, 10));
});

/* --- The add sheet --- */
let foodsTimer, foodsGeneration = 0;
/* Food as the search returns it, turned into the shape the record form takes. */
function foodTemplateOf(item) {
  const serving = item.unit === "serving";
  return {name: item.name, unit: item.unit, values: item.values, nutrition: {
    grams: !serving ? item.amount : item.serving_grams == null ? null : item.serving_grams * item.amount,
    servings: serving ? item.amount : null}};
}
function openAdd() {
  $("add-title").textContent = state.day === state.today ? "Добавить еду" : `Добавить: ${prettyDay(state.day)}`;
  $("add-photo").hidden = !state.ai;
  $("add-barcode").hidden = !state.food_search;
  $("add-search").value = "";
  $("foods").replaceChildren();
  resetProducts();
  openDialog("add-dialog");
  return loadFoods();
}
async function loadFoods() {
  const query = $("add-search").value.trim();
  const generation = ++foodsGeneration;
  $("foods-title").textContent = query ? "Ваша еда" : "Недавнее";
  $("foods").setAttribute("aria-busy", "true");
  if (!$("foods").childElementCount) $("foods-status").textContent = "Загрузка…";
  try {
    const {items} = await api(`foods?${new URLSearchParams({q: query})}`);
    if (generation !== foodsGeneration) return;
    $("foods").replaceChildren(...items.map(renderFood));
    $("foods-status").textContent = items.length ? ""
      : query ? "У вас такой еды ещё нет. Запишите её вручную" + (state.food_search ? " или поищите в базе продуктов." : ".")
      : "Здесь появится еда, которую вы записывали. Для начала введите её вручную.";
  } catch (error) {
    if (generation !== foodsGeneration) return;
    $("foods").replaceChildren();
    $("foods-status").textContent = explain(error, "Поиск по вашей еде");
  } finally {
    if (generation === foodsGeneration) $("foods").removeAttribute("aria-busy");
  }
}
const SOURCES = {favorite: "избранное", recipe: "блюдо"};
function renderFood(item) {
  const row = node("article", "", "food");
  const amount = item.unit === "serving"
    ? `${fmt(item.amount)} порц.${item.serving_grams ? ` (${fmt(item.serving_grams * item.amount)} г)` : ""}` : `${fmt(item.amount)} г`;
  const main = action("", () => openFood(foodTemplateOf(item), {template: true, from: "add-dialog"}), "food-main");
  const text = node("span", "", "entry-text");
  text.append(node("span", item.name, "entry-name"), node("span", [amount, SOURCES[item.source]].filter(Boolean).join(" · "), "entry-meta"));
  main.append(text, node("span", `${whole(item.calories)} ккал`, "entry-kcal"));
  main.setAttribute("aria-label", `Указать количество: ${item.name}`);
  const plus = action("+", () => quickAdd(item, plus), "food-plus");
  plus.setAttribute("aria-label", `Записать сразу: ${item.name}, ${amount}`);
  row.append(main, plus);
  return row;
}
/* After a lost response the same tap must repeat the same request, time included. */
const unsent = new WeakMap();
async function quickAdd(item, button) {
  const data = unsent.get(item) || {name: item.name, eaten_at: defaultTime(), unit: item.unit, ...item.values,
    [item.unit === "serving" ? "amount" : "grams"]: item.amount,
    ...(item.unit === "serving" && item.serving_grams ? {serving_grams: item.serving_grams} : {})};
  unsent.set(item, data);
  const entry = await api("entries", "POST", data).catch(error => { if (error.status) unsent.delete(item); throw error; });
  unsent.delete(item);
  tg?.HapticFeedback?.notificationOccurred("success");
  button.textContent = "✓";
  setTimeout(() => { button.textContent = "+"; }, 1500);
  const day = data.eaten_at.slice(0, 10);
  undoToast(`Записано: ${entry.name}, ${whole(entry.nutrition.calories)} ккал`, () => removeEntries([entry], day));
  await loadDiary(day);
}
$("add-search").addEventListener("input", event => {
  clearTimeout(foodsTimer);
  foodsGeneration++;
  resetProducts();
  if (event.isComposing) return;
  foodsTimer = setTimeout(loadFoods, 250);
});
// Enter only puts the keyboard away: the list is already filtered.
$("add-search").addEventListener("keydown", event => { if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); event.target.blur(); } });
onClick("add-button", openAdd);
onClick("add-manual", () => openFood(null, {name: $("add-search").value.trim(), from: "add-dialog"}));
onClick("add-recipe", () => openRecipes("add-dialog"));
onClick("add-barcode", () => openScan("add-dialog"));
onClick("add-photo", () => openPhoto("add-dialog"));

/* --- Open Food Facts: rate limited, so it is asked only on request --- */
let productQuery = "", productPage = 1, productGeneration = 0;
function resetProducts() {
  const query = $("add-search").value.trim();
  productGeneration++;
  $("products").replaceChildren();
  $("products-more").hidden = $("off-note").hidden = true;
  $("off-status").textContent = "";
  $("off").hidden = !state.food_search || query.length < 2;
  $("off-search").hidden = false;
  $("off-search").textContent = `Искать «${query}» в Open Food Facts`;
}
function productTemplate(item) {
  return foodTemplateOf({name: item.name, unit: "100g", amount: 100, values: Object.fromEntries(NUTRIENTS.map(key => [key, item[key]]))});
}
function renderProduct(item) {
  const card = node("article", "", "product");
  const main = action("", () => openFood(productTemplate(item), {template: true, from: "add-dialog"}), "product-main");
  main.setAttribute("aria-label", `Указать количество: ${item.name}`);
  main.append(node("span", item.title, "product-name"));
  if (item.brand) main.append(node("span", item.brand, "product-brand"));
  main.append(node("span", `${whole(item.calories)} ккал · ${macroLine(item)} на 100 г`, "product-values"));
  const save = action("☆", async () => {
    const favorite = await api("favorites", "POST", {name: item.name, unit: "100g", calories: item.calories, protein: item.protein, fat: item.fat, carbs: item.carbs});
    const saved = node("span", "★", "product-saved");
    saved.setAttribute("role", "img");
    saved.setAttribute("aria-label", "В избранном");
    save.replaceWith(saved);
    notice(`«${favorite.name}» в избранном.`);
  }, "food-plus star");
  save.setAttribute("aria-label", `В избранное: ${item.name}`);
  card.append(main, save);
  return card;
}
async function searchProducts(append = false) {
  const query = append ? productQuery : $("add-search").value.trim();
  const generation = ++productGeneration;
  const page = append ? productPage + 1 : 1;
  if (!append) {
    productQuery = query;
    $("products").replaceChildren();
    $("products-more").hidden = true;
    $("add-search").blur();
  }
  $("off-status").textContent = "Ищем в Open Food Facts…";
  let result;
  try { result = await api(`food-search?${new URLSearchParams({q: query, page: String(page)})}`); }
  catch (error) { if (generation === productGeneration) $("off-status").textContent = error.message; return; }
  if (generation !== productGeneration) return;
  productPage = result.page;
  $("products").append(...result.items.map(renderProduct));
  const found = $("products").childElementCount;
  $("off-search").hidden = Boolean(found);
  $("off-note").hidden = !found;
  $("off-status").textContent = found ? "Open Food Facts: нажмите на продукт, чтобы указать количество." :
    result.has_next ? "Здесь нет продуктов с указанной калорийностью — покажите ещё." : "В базе ничего не нашлось. Попробуйте другое название или бренд.";
  $("products-more").hidden = !result.has_next;
}
onClick("off-search", () => searchProducts());
onClick("products-more", () => searchProducts(true));

/* --- Favorites: rename, correct, delete --- */
let favoriteOffset = 0, favoriteGeneration = 0, searchTimer, editingFavorite = null;
const favoriteForm = $("favorite-edit-form");
async function loadFavorites(append = false) {
  const generation = ++favoriteGeneration;
  const query = $("favorite-search").value.trim();
  $("favorite-status").textContent = "Загрузка…";
  let page;
  try { page = await api(`favorites?${new URLSearchParams({offset: String(append ? favoriteOffset : 0), q: query})}`); }
  catch (error) { if (generation === favoriteGeneration) $("favorite-status").textContent = error.message; return; }
  if (generation !== favoriteGeneration) return;
  $("favorite-status").textContent = "";
  if (!append) $("favorites").replaceChildren();
  if (!page.items.length && !append) $("favorites").append(node("p", query ? "Ничего не найдено." : "Здесь пока пусто. Сохраните еду из дневника: меню ⋯ у записи.", "empty"));
  for (const favorite of page.items) {
    const values = {calories: favorite.calories_per_100g, protein: favorite.protein_per_100g, fat: favorite.fat_per_100g, carbs: favorite.carbs_per_100g};
    const button = action("", () => favorite.recipe_id ? openRecipeById(favorite.recipe_id, "favorites-dialog") : openFavorite(favorite), "item stacked");
    button.append(node("span", favorite.name), node("small", `${favorite.recipe_id ? "Блюдо · " : ""}${whole(values.calories)} ккал · ${macroLine(values)} на ${favorite.unit === "serving" ? "порцию" : "100 г"}`));
    $("favorites").append(button);
  }
  favoriteOffset = page.offset + page.items.length;
  $("favorites-more").hidden = !page.has_next;
}
$("favorite-search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  favoriteGeneration++;
  $("favorites").replaceChildren();
  $("favorites-more").hidden = true;
  searchTimer = setTimeout(() => loadFavorites(), 250);
});
function favoriteNote(text) {
  const note = favoriteForm.querySelector(".unit-note");
  note.textContent = text;
  note.hidden = !text;
}
function openFavorite(favorite) {
  editingFavorite = favorite;
  favoriteForm.reset();
  favoriteForm.elements.name.value = favorite.name;
  favoriteForm.elements.unit.value = favorite.unit;
  setValue(favoriteForm.elements.serving_grams, favorite.serving_grams);
  for (const key of NUTRIENTS) setValue(favoriteForm.elements[key], favorite[`${key}_per_100g`]);
  unitStash.delete(favoriteForm);
  favoriteNote("");
  unitLimits(favoriteForm);
  switchDialog("favorite-dialog", "favorites-dialog");
}
favoriteForm.elements.unit.addEventListener("change", () => { favoriteNote(convertUnit(favoriteForm)); unitLimits(favoriteForm); });
favoriteForm.elements.serving_grams.addEventListener("change", () => { const note = convertCleared(favoriteForm); if (note) favoriteNote(note); });
async function favoriteChanged(message) {
  $("favorite-dialog").close();
  openDialog("favorites-dialog");
  notice(message);
  await loadFavorites();
}
/* The list shows what is stored now, whether or not the change went through. */
async function changeFavorite(method, data) {
  try { return await api(`favorites/${editingFavorite.favorite_id}`, method, {version: editingFavorite.version, ...data}); }
  catch (error) {
    if (error.status === 409 || error.status === 404) loadFavorites();
    throw error.status === 405 ? new Error(explain(error, "Изменение избранного")) : error;
  }
}
submit("favorite-edit-form", async (form) => {
  const unit = form.get("unit");
  const data = {name: form.get("name"), unit, serving_grams: unit === "serving" ? toNumber(form.get("serving_grams")) : null};
  for (const key of NUTRIENTS) data[key] = toNumber(form.get(key));
  const favorite = await changeFavorite("PATCH", data);
  await favoriteChanged(`Сохранено: «${favorite.name}».`);
});
onClick("favorite-delete", async () => {
  const {name} = editingFavorite;
  if (!await confirmAction(`Удалить «${name}» из избранного? Записи в дневнике останутся.`)) return;
  await changeFavorite("DELETE", {});
  await favoriteChanged(`«${name}» удалено из избранного.`);
});
onClick("favorites-button", async () => { $("favorite-search").value = ""; openDialog("favorites-dialog"); await loadFavorites(); });
onClick("favorites-more", () => loadFavorites(true));
