"use strict";
/* Bottom sheets, forms, drafts and Telegram's own controls. */
let baselines = new WeakMap(), confirmingClose = false, draftTimer;
let lockedPage = null;
// iOS can pan its visual viewport despite overflow:hidden when the keyboard is
// open. Only let a touch scroll content inside the sheet, within its bounds.
let sheetTouch = null;
document.addEventListener("touchstart", event => {
  sheetTouch = null;
  if (!lockedPage || event.touches.length !== 1) return;
  const touch = event.touches[0];
  const sheet = document.querySelector("dialog[open]");
  const box = sheet?.getBoundingClientRect();
  sheetTouch = {
    x: touch.clientX, y: touch.clientY, target: event.target,
    sheet: box && touch.clientX >= box.left && touch.clientX <= box.right
      && touch.clientY >= box.top && touch.clientY <= box.bottom ? sheet : null,
  };
}, {passive: true});
document.addEventListener("touchmove", event => {
  if (!lockedPage || !sheetTouch || event.touches.length !== 1) return;
  const touch = event.touches[0];
  const dx = touch.clientX - sheetTouch.x;
  const dy = touch.clientY - sheetTouch.y;
  sheetTouch.x = touch.clientX;
  sheetTouch.y = touch.clientY;
  if (!dx && !dy) return;
  const sheet = sheetTouch.sheet;
  if (sheet?.open && Math.abs(dy) > Math.abs(dx)) {
    for (let el = sheetTouch.target; el instanceof Element && sheet.contains(el); el = el.parentElement) {
      if (!/^(auto|scroll)$/.test(getComputedStyle(el).overflowY)) continue;
      const remaining = el.scrollHeight - el.clientHeight;
      if (remaining > 1 && (dy < 0 ? el.scrollTop < remaining - 1 : el.scrollTop > 0)) return;
    }
  }
  if (event.cancelable) event.preventDefault();
}, {passive: false});
for (const type of ["touchend", "touchcancel"]) {
  document.addEventListener(type, () => { sheetTouch = null; }, {passive: true});
}
function setPageLocked(locked) {
  const root = document.documentElement;
  if (locked && !lockedPage) {
    lockedPage = {x: window.scrollX, y: window.scrollY};
    // overflow:hidden alone does not stop iOS from panning the background to
    // reveal a focused field. Preserve its width too (including scrollbar gap).
    root.style.setProperty("--locked-width", `${document.body.getBoundingClientRect().width}px`);
    root.style.setProperty("--locked-top", `${-lockedPage.y}px`);
    root.style.setProperty("--locked-left", `${-lockedPage.x}px`);
    root.classList.add("locked");
  } else if (!locked && lockedPage) {
    const position = lockedPage;
    lockedPage = null;
    root.classList.remove("locked");
    for (const name of ["--locked-width", "--locked-top", "--locked-left"]) root.style.removeProperty(name);
    window.scrollTo({left: position.x, top: position.y, behavior: "instant"});
  }
}
/* A modal sheet makes everything outside it inert and paints above it, so the
   toasts move into the open sheet and back. */
function placeToasts() {
  const host = document.querySelector("dialog[open]") || document.body;
  if ($("toasts").parentElement !== host) host.append($("toasts"));
}
/* `from` is the sheet this one was opened from: «‹» and Telegram's back button
   return to it, × closes both. */
function openDialog(id, from = "") {
  const dialog = $(id);
  // A mere confirmation has been read by now; an offer to undo moves into the sheet.
  if (toast?.kind === "message") dismissToast();
  dialog.querySelectorAll(".form-error").forEach((el) => { el.textContent = ""; });
  dialog.dataset.from = from;
  dialog.querySelector(".back").hidden = !from;
  // Pick a non-editable initial focus before showModal's native focusing steps.
  // Blurring an input afterwards is too late to cancel an iOS keyboard/zoom.
  const close = dialog.querySelector(".close");
  if (close) close.autofocus = true;
  setPageLocked(true);
  try { dialog.showModal(); }
  catch (error) { setPageLocked(Boolean(document.querySelector("dialog[open]"))); throw error; }
  resizeViewport();
  placeToasts();
  dialog.querySelectorAll("form").forEach(form => baselines.set(form, formValues(form)));
  syncTelegram();
}
document.querySelectorAll("dialog").forEach(dialog => {
  const back = node("button", "‹", "back");
  back.type = "button";
  back.hidden = true;
  back.setAttribute("aria-label", "Назад");
  back.addEventListener("click", () => closeDialog(dialog, true));
  dialog.querySelector(".row").prepend(back);
  dialog.querySelector(".close").addEventListener("click", () => closeDialog(dialog));
  dialog.addEventListener("cancel", event => { if (event.target !== dialog) return; event.preventDefault(); closeDialog(dialog, true); });
  dialog.addEventListener("close", () => { placeToasts(); syncTelegram(); renderDrafts(); });
});
/* Close a sheet and open the next one without the page unlocking in between. */
function switchDialog(id, from = "") {
  document.querySelector("dialog[open]")?.close();
  openDialog(id, from);
}
/* The time of a record is folded into one line, since it is nearly always now.
   While the line says «Сейчас» the record gets the moment of saving; from the
   first attempt on the time is fixed, so that a retry repeats the same request. */
const whenInput = (form) => form.querySelector(".when input");
function whenText(value) { return `${relativeDay(value.slice(0, 10))}, ${value.slice(11, 16)}`; }
function syncWhen(form) {
  const value = whenInput(form).value;
  form.querySelector(".when-toggle").textContent = form.dataset.now ? "Сейчас · изменить" : value ? `${whenText(value)} · изменить` : "Указать дату и время";
}
function setWhen(form, value = "", initial = defaultTime()) {
  const input = whenInput(form);
  const now = currentLocalTime();
  input.value = value || initial;
  input.min = state.earliest_entry_time;
  input.max = now;
  if (!value && input.value === now) form.dataset.now = "true"; else delete form.dataset.now;
  form.querySelector(".when-field").hidden = form.querySelector(".when-zone").hidden = true;
  form.querySelector(".when-toggle").hidden = false;
  form.querySelector(".when-zone").textContent = `Часовой пояс: ${state.timezone}`;
  syncWhen(form);
}
function revealWhen(form) {
  form.querySelector(".when-field").hidden = form.querySelector(".when-zone").hidden = false;
  form.querySelector(".when-toggle").hidden = true;
}
function fixWhen(form) {
  if (!form.dataset.now) return;
  delete form.dataset.now;
  const input = whenInput(form);
  input.max = input.value = currentLocalTime();
  syncWhen(form);
}
document.querySelectorAll(".when").forEach(when => {
  const form = when.closest("form");
  when.querySelector(".when-toggle").addEventListener("click", () => { revealWhen(form); whenInput(form).focus({preventScroll: true}); });
  whenInput(form).addEventListener("input", () => { delete form.dataset.now; syncWhen(form); });
  // A browser cannot point at a field it cannot show.
  whenInput(form).addEventListener("invalid", () => {
    revealWhen(form);
    form.querySelector(".form-error").textContent = "Проверьте дату и время записи.";
  });
});
function submit(id, handler) {
  $(id).addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    if (form.dataset.submitting) return;
    form.dataset.submitting = "true";
    syncTelegram();
    const buttons = [...form.querySelectorAll("button")];
    buttons.forEach((button) => { button.disabled = true; });
    const errorBox = form.querySelector(".form-error");
    if (errorBox) errorBox.textContent = "";
    if (form.querySelector(".when")) fixWhen(form);
    saveDraft(form, true);
    const values = new FormData(form);
    const fields = [...form.querySelectorAll("input,select,textarea")].map(field => [field, field.disabled]);
    fields.forEach(([field]) => { field.disabled = true; });
    try { await handler(values); }
    catch (error) { if (errorBox && form.closest("dialog")?.open) errorBox.textContent = error.message; else notice(error.message); }
    finally {
      delete form.dataset.submitting;
      fields.forEach(([field, disabled]) => { field.disabled = disabled; });
      if (id === "weight-form") form.elements.measured_at.disabled = Boolean(editingWeight);
      buttons.forEach((button) => { button.disabled = false; }); syncTelegram();
    }
  });
}
async function added(dialogId, day = state.day) {
  const form = $(dialogId).querySelector("form");
  if (form) clearDraft(form.id);
  $(dialogId).close();
  tg?.HapticFeedback?.notificationOccurred("success");
  try { await loadDiary(day); } catch { notice("Запись сохранена. Не удалось обновить дневник — откройте приложение заново."); }
}
function supports(version) { return Boolean(tg?.initData && tg.isVersionAtLeast?.(version)); }
function formValues(form) {
  if (form.id === "recipe-form") return JSON.stringify(recipeValues());
  if (form.id === "photo-review") return JSON.stringify(reviewValues());
  return JSON.stringify(Object.fromEntries([...form.elements]
    .filter(el => el.name && (el.type !== "radio" || el.checked))
    .map(el => [el.name, el.type === "checkbox" ? el.checked : el.value])));
}
function activeForm() { return [...document.querySelectorAll("dialog[open] form")].find(form => !form.hidden); }
function dirty(form) { return Boolean(form && baselines.has(form) && baselines.get(form) !== formValues(form)); }
function clearDraft(id) {
  clearTimeout(draftTimer);
  delete drafts[id];
  saveStorage(`kcalorie-drafts-${storageUser}`, drafts);
  renderDrafts();
}
const draftNames = {"food-form": "Еда", "weight-form": "Вес", "recipe-form": "Блюдо"};
function saveDraft(form, force = false) {
  if (!storageUser || !draftNames[form.id] || (!force && !dirty(form))) return;
  drafts[form.id] = {values: JSON.parse(formValues(form)), editingEntry, foodTemplate, editingWeight, editingRecipe, timezone: state.timezone};
  saveStorage(`kcalorie-drafts-${storageUser}`, drafts);
  renderDrafts();
}
function renderDrafts() {
  $("drafts").replaceChildren();
  for (const [id, draft] of Object.entries(drafts)) {
    if (!draftNames[id] || !draft?.values) continue;
    if ($(id).closest("dialog")?.open) continue;
    const row = node("div", "", "draft-row");
    const time = id === "recipe-form" ? "" : draft.values.eaten_at || draft.values.measured_at;
    const label = [draft.values.name?.trim(), time && whenText(time)].filter(Boolean).join(" · ");
    row.append(node("p", `${draftNames[id]} · ${label || "черновик"}`));
    row.append(action("Продолжить", () => {
      if (draft.timezone !== state.timezone) { notice("У черновика другой часовой пояс. Верните прежний пояс в настройках или удалите черновик."); return; }
      if (id === "recipe-form") {
        // The draft keeps the version it started from: a recipe changed since then conflicts, not overwritten.
        openRecipe(draft.editingRecipe, draft.values);
        baselines.set($(id), "");
        syncTelegram();
        return;
      }
      if (id === "food-form") openFood(draft.editingEntry || draft.foodTemplate, {template: !draft.editingEntry && Boolean(draft.foodTemplate)});
      else openWeight(draft.editingWeight);
      const form = $(id);
      for (const [key, value] of Object.entries(draft.values)) if (form.elements.namedItem(key)) form.elements.namedItem(key).value = value;
      // The draft's own time is kept, whatever the clock says now.
      delete form.dataset.now;
      syncWhen(form);
      if (id === "food-form") { foodUnit(); checkServingWeight(); }
      baselines.set(form, "");
      syncTelegram();
    }), action("Убрать", () => clearDraft(id)));
    $("drafts").append(row);
  }
  $("drafts").hidden = !$("drafts").childElementCount;
}
function confirmAction(message) {
  if (supports("6.2") && tg.showConfirm) return new Promise(resolve => tg.showConfirm(message, resolve));
  return Promise.resolve(window.confirm(message));
}
/* These sheets keep what was typed when they are closed, so they never ask. */
const KEPT_FORMS = ["photo-form", "photo-review", "scan-form"];
async function closeDialog(dialog, back = false) {
  if (!dialog || dialog.dataset.closing) return;
  const form = dialog.querySelector("form:not([hidden])");
  if (form?.dataset.submitting) return;
  dialog.dataset.closing = "true";
  try {
    if (dirty(form) && !KEPT_FORMS.includes(form.id)) {
      saveDraft(form);
      if (!await confirmAction(draftNames[form.id] ? "Закрыть форму? Черновик останется на этом устройстве." : "Закрыть без сохранения изменений?")) return;
    }
    dialog.close();
    if (back && dialog.dataset.from) openDialog(dialog.dataset.from);
  } finally { delete dialog.dataset.closing; }
}
function syncTelegram() {
  const dialog = document.querySelector("dialog[open]");
  const form = activeForm();
  setPageLocked(Boolean(dialog));
  const canGoBack = Boolean(dialog) || currentView !== "diary";
  if (supports("6.1") && tg.BackButton?.isVisible !== canGoBack) {
    if (canGoBack) tg.BackButton?.show(); else tg.BackButton?.hide();
  }
  if (supports("6.2")) {
    const wanted = Boolean(dirty(form) || form?.dataset.submitting);
    if (wanted !== confirmingClose) {
      confirmingClose = wanted;
      if (wanted) tg.enableClosingConfirmation?.(); else tg.disableClosingConfirmation?.();
    }
  }
  if (tg?.initData && tg.MainButton) {
    const main = tg.MainButton;
    const button = form?.querySelector("button:not([type=button])");
    if (button) {
      // MainButton submits this form, so the form's own button would duplicate it.
      button.hidden = true;
      if (main.text !== button.textContent) main.setText(button.textContent);
      if (main.isVisible !== true) main.show();
      const busy = Boolean(form.dataset.submitting);
      if (main.isProgressVisible !== busy) { if (busy) main.showProgress(); else main.hideProgress(); }
      if (main.isActive === busy) { if (busy) main.disable(); else main.enable(); }
    } else if (main.isVisible !== false) {
      main.hideProgress();
      main.hide();
    }
  }
}
document.querySelectorAll("form").forEach(form => form.addEventListener("input", () => {
  clearTimeout(draftTimer);
  draftTimer = setTimeout(() => saveDraft(form), 400);
  syncTelegram();
}));
window.addEventListener("beforeunload", event => {
  const form = activeForm();
  if (dirty(form) || form?.dataset.submitting) { saveDraft(form); event.preventDefault(); event.returnValue = ""; }
});
function applyTheme() {
  if (tg?.initData) {
    document.documentElement.dataset.theme = tg.colorScheme === "dark" ? "dark" : "light";
    for (const name of [...document.documentElement.style]) if (name.startsWith("--tg-theme-")) document.documentElement.style.removeProperty(name);
    for (const [key, value] of Object.entries(tg.themeParams || {})) {
      if (/^#[0-9a-f]{6}$/i.test(value)) document.documentElement.style.setProperty(`--tg-theme-${key.replaceAll("_", "-")}`, value);
    }
    if (supports("6.1")) { tg.setHeaderColor?.("secondary_bg_color"); tg.setBackgroundColor?.("secondary_bg_color"); }
  }
}
function resizeViewport() {
  const view = window.visualViewport;
  // A stable Telegram height lags behind keyboard/MainButton transitions.
  // Use one coordinate system when VisualViewport is available.
  const height = view?.height || tg?.viewportStableHeight || innerHeight;
  const top = view?.offsetTop || 0;
  const bottom = Math.max(0, document.documentElement.clientHeight - top - height);
  document.documentElement.style.setProperty("--visible-height", `${height}px`);
  document.documentElement.style.setProperty("--visible-top", `${top}px`);
  document.documentElement.style.setProperty("--keyboard-bottom", `${bottom}px`);
}
if (tg?.initData) {
  tg.onEvent?.("themeChanged", applyTheme);
  tg.onEvent?.("viewportChanged", resizeViewport);
  if (supports("6.1")) tg.BackButton?.onClick(() => {
    const dialog = document.querySelector("dialog[open]");
    if (dialog) closeDialog(dialog, true); else showView("diary");
  });
  tg.MainButton?.onClick(() => { const form = activeForm(); if (!form?.dataset.submitting) form?.requestSubmit(); });
  if (supports("7.7")) tg.disableVerticalSwipes?.();
}
window.visualViewport?.addEventListener("resize", resizeViewport);
window.visualViewport?.addEventListener("scroll", resizeViewport);
window.addEventListener("resize", resizeViewport);
