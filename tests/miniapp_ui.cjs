'use strict';
/* node tests/miniapp_ui.cjs <url> <JSON list of signed initData, users 123, 124, …>

   Independent scenarios, each with its own user and browser context, a few at a
   time. MINIAPP_UI_MOCKS=contract also stands in for endpoints the server lacks
   (see miniapp_mocks.cjs); MINIAPP_ONLY=name,name runs a selection. */
const assert = require('node:assert/strict');
const path = require('node:path');
const mocks = require('./miniapp_mocks.cjs');

function loadPlaywright() {
  const places = [process.env.PLAYWRIGHT_MODULE_PATH, 'playwright', path.resolve('data/ui-check/node_modules/playwright')].filter(Boolean);
  for (const place of places) {
    try { return require(place); } catch (error) { if (error.code !== 'MODULE_NOT_FOUND') throw error; }
  }
  throw new Error('Playwright not found: run npm ci, or set PLAYWRIGHT_MODULE_PATH.');
}
const {chromium, webkit} = loadPlaywright();
const [url, tokens] = [process.argv[2], JSON.parse(process.argv[3])];
const safari = process.env.MINIAPP_BROWSER === 'webkit';
const shots = process.env.MINIAPP_SCREENSHOTS;
const telegram = (initData, theme) => `
  const events = {};
  const main = {isVisible:false,isActive:true,isProgressVisible:false,showCount:0,
    setText(text){this.text=text;return this},show(){this.isVisible=true;this.showCount++;return this},hide(){this.isVisible=false},
    disable(){this.isActive=false},enable(){this.isActive=true},showProgress(){this.isProgressVisible=true},hideProgress(){this.isProgressVisible=false},onClick(fn){this.click=fn}};
  window.Telegram = {WebApp: {initData: ${JSON.stringify(initData)}, colorScheme:'${theme}', themeParams:{},
    isVersionAtLeast:()=>true, ready(){},expand(){},disableVerticalSwipes(){},setHeaderColor(){},setBackgroundColor(){},
    onEvent(name,fn){events[name]=fn}, emit(name){events[name]?.()},
    BackButton:{isVisible:false,show(){this.isVisible=true},hide(){this.isVisible=false},onClick(fn){this.click=fn}},MainButton:main,
    enableClosingConfirmation(){this.dirty=true},disableClosingConfirmation(){this.dirty=false},showConfirm(text,fn){this.asked=text;fn(true)},
    close(){this.closed=true}
  }};`;

const dayBefore = (date, days = 1) => { const value = new Date(`${date}T12:00:00Z`); value.setUTCDate(value.getUTCDate() - days); return value.toISOString().slice(0, 10); };
const auth = 'Authorization:`tma ${Telegram.WebApp.initData}`';
/* A request made with the page's own credentials, past the interface. */
const call = (page, target, method = 'GET', data) => page.evaluate(`(async ({target, method, data}) => {
  const response = await fetch('/api/' + target, {method, headers:{${auth}, 'Content-Type':'application/json', 'Idempotency-Key':crypto.randomUUID()}, body:data === undefined ? undefined : JSON.stringify(data)});
  const body = await response.json();
  if (!response.ok) throw new Error(target + ': ' + response.status + ' ' + JSON.stringify(body));
  return body;
})(${JSON.stringify({target, method, data})})`);
const text = (page, selector) => page.locator(selector).textContent();
const mainButton = page => page.evaluate(() => Telegram.WebApp.MainButton.click());
const backButton = page => page.evaluate(() => Telegram.WebApp.BackButton.click());
const hidden = (page, id) => page.locator(`#${id}`).waitFor({state:'hidden'});
// A sheet that is still fading out is visible, but no longer open.
const shown = (page, id) => page.locator(`#${id}:is([open], :not(dialog))`).waitFor({state:'visible'});
const idle = page => page.waitForFunction(() => document.getElementById('entries').getAttribute('aria-busy') === 'false');
const count = (page, selector, number) => page.waitForFunction(([selector, number]) => document.querySelectorAll(selector).length === number, [selector, number]);
const field = (page, name) => page.locator(`#food-form [name=${name}]`);
async function menu(page, name, item) {
  await page.getByRole('button', {name:`Действия: ${name}`, exact:true}).first().click();
  await page.locator('#menu-items').getByRole('button', {name:item}).click();
}
async function manual(page) {
  await page.locator('#add-button').click();
  await page.locator('#add-manual').click();
  await shown(page, 'food-dialog');
}
const eatenAt = async page => page.locator('#food-form [name=eaten_at]').inputValue();
const waitPost = (page, target) => page.waitForResponse(response => response.url().endsWith(`/api/${target}`) && response.request().method() === 'POST');
const food = (name, calories, grams, day, time = '08:00', more = {}) => ({name, unit:'100g', calories, protein:10, fat:5, carbs:20, grams, eaten_at:`${day}T${time}`, ...more});

const scenarios = {
  /* The original end-to-end walk: start, resume, drafts, retries, sheets, recipes, expiry. */
  async core({page, log}) {
    // Anything under 16px makes mobile WebViews zoom into the field on focus.
    assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('input,select,textarea')]
      .filter(el => parseFloat(getComputedStyle(el).fontSize) < 16).map(el => el.name || el.id)), []);
    // Back from the background after midnight, a diary left on «today» follows
    // the clock, and what the bot changed meanwhile shows up.
    const today = await page.locator('#day').inputValue();
    await page.evaluate(day => { state.day = state.today = day; document.getElementById('day').value = day; renderDayLabel(); }, dayBefore(today));
    assert.match(await text(page, '#day-label'), /^Сегодня/);
    // Even before the refresh lands, a new entry defaults to now, not to that day's noon.
    assert.equal(await page.evaluate(() => defaultTime().slice(0, 10)), today);
    await call(page, 'profile', 'PUT', {goal:2000});
    await page.evaluate(() => Telegram.WebApp.emit('activated'));
    await page.waitForFunction(day => document.getElementById('day').value === day, today);
    await page.waitForFunction(() => document.getElementById('energy-label').textContent === 'Осталось');
    await call(page, 'profile', 'PUT', {goal:null});
    assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
    assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), 'dark');
    await page.locator('#previous').click();
    await page.waitForFunction(() => !document.getElementById('next').disabled);
    const day = await page.locator('#day').inputValue();
    await manual(page);
    assert.equal(await eatenAt(page), day + 'T12:00');
    assert.match(await text(page, '#food-form .when-toggle'), /^Вчера, 12:00 · изменить$/);
    // Telegram's MainButton is the only submit control while the sheet is open.
    assert.ok(await page.locator('#food-save').isHidden());
    // Opening a sheet must not focus a field: iOS zooms to the focused control.
    assert.ok(await page.evaluate(() => !['INPUT','SELECT','TEXTAREA'].includes(document.activeElement.tagName)));
    assert.ok(await page.locator('#food-dialog .close').evaluate(el => el === document.activeElement));
    const mainShows = await page.evaluate(() => Telegram.WebApp.MainButton.showCount);
    const inputScale = await page.evaluate(() => visualViewport.scale);
    await field(page, 'name').fill('овсянка');
    await field(page, 'calories').fill('370');
    await field(page, 'protein').fill('12');
    await field(page, 'grams').fill('60');
    assert.match(await text(page, '#food-total'), /^222 ккалБ\s7,2 · Ж\s— · У\s—$/);
    assert.equal(await page.evaluate(() => Telegram.WebApp.MainButton.showCount), mainShows);
    assert.equal(await page.evaluate(() => visualViewport.scale), inputScale);
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    await page.reload();
    await shown(page, 'drafts');
    assert.match(await text(page, '#drafts'), /Еда · овсянка · Вчера, 12:00/);
    await page.locator('#drafts').getByRole('button', {name:'Продолжить'}).click();
    assert.equal(await eatenAt(page), day + 'T12:00');
    // Commit the first request, then lose its response. Retrying must replay it.
    let lost = false;
    await page.route('**/api/entries', async route => {
      if (route.request().method() === 'POST' && !lost) { lost = true; await route.fetch(); await route.abort(); }
      else await route.continue();
    });
    await mainButton(page);
    await hidden(page, 'food-dialog');
    await page.waitForFunction(() => document.getElementById('calories').textContent === '222');
    assert.equal(await page.locator('#entries .entry').count(), 1);
    // Known protein with unknown fat/carbs must not look like 100% protein.
    assert.ok(await page.locator('#macro-split').isHidden());
    assert.equal(await page.locator('#entries .meal-head').count(), 1);
    assert.equal(await page.locator('#week .week-day').count(), 7);
    assert.equal(await page.locator('#day').inputValue(), day);
    await page.getByRole('button', {name:'Редактировать: овсянка', exact:true}).click();
    await field(page, 'grams').fill('100');
    await field(page, 'fat').fill('0');
    await field(page, 'carbs').fill('0');
    await mainButton(page);
    await page.waitForFunction(() => document.getElementById('calories').textContent === '370');
    assert.ok(await page.locator('#macro-split').isVisible());
    await menu(page, 'овсянка', 'Удалить');
    await page.waitForFunction(() => document.getElementById('calories').textContent === '0');
    await page.getByRole('button', {name:'Отменить', exact:true}).click();
    await page.waitForFunction(() => document.getElementById('calories').textContent === '370');
    // Changed in the bot meanwhile: deleting the stale record conflicts and redraws the diary.
    const entry = (await call(page, `diary?day=${day}`)).entries.items[0];
    await call(page, `entries/${entry.entry_id}`, 'PATCH', {name:entry.name, eaten_at:`${day}T12:01`, calories:entry.values.calories, grams:entry.nutrition.grams,
      protein:entry.values.protein, fat:entry.values.fat, carbs:entry.values.carbs, version:entry.version});
    await menu(page, 'овсянка', 'Удалить');
    await page.locator('.message-toast').filter({hasText:'Запись изменилась'}).waitFor();
    await page.waitForFunction(() => document.querySelector('#entries .entry-meta').textContent.startsWith('12:01'));
    assert.equal(await page.locator('#entries .entry').count(), 1);
    // Recent food opens the form with the last amount, for the day on screen.
    await page.locator('#add-button').click();
    await page.locator('#foods .food-main').filter({hasText:'овсянка'}).click();
    assert.equal(await field(page, 'grams').inputValue(), '100');
    assert.equal(await eatenAt(page), day + 'T12:00');
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    await menu(page, 'овсянка', 'Сохранить в избранное');
    await page.locator('.message-toast').filter({hasText:'«овсянка» в избранном'}).waitFor();

    // Product search: the external database is asked only when told to.
    await page.locator('#add-button').click();
    await page.locator('#add-search').fill('гречка');
    await page.locator('#add-search').press('Enter');
    await page.waitForFunction(() => document.getElementById('foods-status').textContent.includes('ещё нет'));
    assert.deepEqual(log.searches, []);
    assert.ok(await page.evaluate(() => !Telegram.WebApp.MainButton.isVisible));
    await page.getByRole('button', {name:'Искать «гречка» в Open Food Facts'}).click();
    await page.locator('#products .product').waitFor();
    assert.deepEqual(log.searches, ['гречка']);
    assert.match(await text(page, '#products .product-values'), /351 ккал · Б\s12 · Ж\s3,4 · У\s— на 100 г/);
    await page.getByRole('button', {name:'В избранное: Гречка (Мистраль)', exact:true}).click();
    await page.locator('#products .product-saved').waitFor();
    await page.locator('#products .product-main').click();
    await shown(page, 'food-dialog');
    assert.equal(await field(page, 'name').inputValue(), 'Гречка (Мистраль)');
    assert.equal(await field(page, 'calories').inputValue(), '351');
    assert.equal(await field(page, 'carbs').inputValue(), '');
    assert.equal(await field(page, 'grams').inputValue(), '100');
    assert.equal(await eatenAt(page), day + 'T12:00');
    // Back leads to the search as it was left; × leaves both sheets.
    await backButton(page);
    await shown(page, 'add-dialog');
    assert.equal(await page.locator('#add-search').inputValue(), 'гречка');
    assert.equal(await page.locator('#products .product').count(), 1);
    await page.locator('#add-dialog .close').click();
    await hidden(page, 'add-dialog');
    assert.equal((await call(page, `favorites?q=${encodeURIComponent('мистраль')}`)).items[0].calories_per_100g, 351);

    // Open from a scrolled diary. The fixed background must retain its geometry.
    await page.evaluate(() => scrollTo(0, 120));
    const background = await page.locator('#summary').boundingBox();
    const scrollBefore = await page.evaluate(() => scrollY);
    assert.ok(scrollBefore > 0);
    await manual(page);
    const backgroundLocked = await page.locator('#summary').boundingBox();
    assert.ok(Math.abs(background.width - backgroundLocked.width) < 1);
    assert.ok(Math.abs(background.y - backgroundLocked.y) < 1);
    assert.equal(await page.evaluate(() => getComputedStyle(document.body).position), 'fixed');
    // Telegram's previous stable height must not override the current viewport.
    await page.evaluate(() => {Telegram.WebApp.viewportStableHeight=200;Telegram.WebApp.emit('viewportChanged')});
    assert.equal(await page.evaluate(() => parseFloat(document.documentElement.style.getPropertyValue('--visible-height'))), await page.evaluate(() => visualViewport.height));
    await page.evaluate(() => {delete Telegram.WebApp.viewportStableHeight;Telegram.WebApp.emit('viewportChanged')});
    await page.setViewportSize({width:320,height:360});
    await page.waitForFunction(() => getComputedStyle(document.documentElement).getPropertyValue('--visible-height').trim() === '360px');
    await page.locator('#food-dialog').evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished)));
    const box = await page.locator('#food-dialog').boundingBox();
    assert.ok(box.y >= 0 && box.y + box.height <= 361, JSON.stringify(box));
    assert.ok(await page.locator('#food-dialog').evaluate(el => el.scrollWidth <= el.clientWidth));
    // With a short keyboard-sized viewport, gestures may scroll the form but
    // must not pan the page sideways, on the backdrop, or past either edge.
    const gestures = await page.locator('#food-dialog').evaluate(sheet => {
      const field = sheet.querySelector('[name=name]');
      field.focus({preventScroll:true});
      function drag(target, x, y, dx, dy) {
        function send(type, point) {
          const event = new Event(type, {bubbles:true, cancelable:true});
          Object.defineProperty(event, 'touches', {value:point ? [point] : []});
          target.dispatchEvent(event);
          return event.defaultPrevented;
        }
        send('touchstart', {clientX:x, clientY:y});
        const blocked = send('touchmove', {clientX:x+dx, clientY:y+dy});
        send('touchend');
        return blocked;
      }
      const box = sheet.getBoundingClientRect();
      const x = box.left+box.width/2, y = box.top+box.height/2;
      sheet.scrollTop = 0;
      const top = drag(field,x,y,0,30);
      const down = drag(field,x,y,0,-30);
      sheet.scrollTop = (sheet.scrollHeight-sheet.clientHeight)/2;
      const middleUp = drag(field,x,y,0,30);
      const middleDown = drag(field,x,y,0,-30);
      const right = drag(field,x,y,30,0);
      const left = drag(field,x,y,-30,0);
      sheet.scrollTop = sheet.scrollHeight;
      const bottom = drag(field,x,y,0,-30);
      const backdrop = drag(sheet,box.left+2,box.top-5,0,-30);
      sheet.scrollTop = 0;
      field.blur();
      return {top,down,middleUp,middleDown,right,left,bottom,backdrop};
    });
    assert.deepEqual(gestures, {top:true,down:false,middleUp:false,middleDown:false,right:true,left:true,bottom:true,backdrop:true});
    // The page behind an open sheet is frozen, so the keyboard cannot scroll it.
    assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).overflow), 'hidden');
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).overflow), 'visible');
    assert.equal(await page.evaluate(() => getComputedStyle(document.body).position), 'static');
    await page.setViewportSize({width:320,height:740});
    // The shorter viewport may clamp scroll, but opening/closing again must not drift.
    await page.evaluate(y => scrollTo(0, y), scrollBefore);
    const restoredScroll = await page.evaluate(() => scrollY);
    await page.locator('#add-button').click();
    await page.locator('#add-dialog .close').click();
    await hidden(page, 'add-dialog');
    assert.equal(await page.evaluate(() => scrollY), restoredScroll);
    await page.evaluate(() => {Telegram.WebApp.colorScheme='light';Telegram.WebApp.emit('themeChanged')});
    assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme), 'light');

    // Inline favorites: reversed fragments, explicit selection, preserved date
    // and quantity, then a serving-based favorite restored from a draft.
    await manual(page);
    const foodName = field(page, 'name');
    const mealTime = await eatenAt(page);
    await field(page, 'grams').fill('55');
    await foodName.fill('КУР БЕД');
    const chicken = page.locator('#food-suggestions-list button').filter({hasText:'Бедро куриное'});
    await chicken.waitFor();
    assert.equal(await field(page, 'calories').inputValue(), '');
    await chicken.click();
    assert.equal(await foodName.inputValue(), 'Бедро куриное');
    assert.equal(await field(page, 'calories').inputValue(), '170');
    assert.equal(await field(page, 'carbs').inputValue(), '');
    assert.equal(await field(page, 'grams').inputValue(), '55');
    assert.equal(await eatenAt(page), mealTime);
    assert.ok(await page.locator('#food-suggestions').isHidden());
    // A stale response must not resurrect suggestions after the text is cleared.
    let releaseSearch, searchStarted, searchFinished;
    const started = new Promise(resolve => {searchStarted=resolve});
    const release = new Promise(resolve => {releaseSearch=resolve});
    const finished = new Promise(resolve => {searchFinished=resolve});
    const slow = async route => {
      const response = await route.fetch();
      searchStarted();
      await release;
      await route.fulfill({response});
      searchFinished();
    };
    await page.route('**/api/favorites?*', slow);
    await foodName.fill('кур');
    await started;
    await foodName.fill('');
    releaseSearch();
    await finished;
    await page.unroute('**/api/favorites?*', slow);
    assert.ok(await page.locator('#food-suggestions').isHidden());
    await foodName.fill('неизвестная еда');
    await page.waitForFunction(() => document.getElementById('food-suggestions-status').textContent.includes('не найдено'));
    assert.equal(await field(page, 'calories').inputValue(), '170');
    await foodName.fill('орех бат');
    await page.locator('#food-suggestions-list button').filter({hasText:'Батончик ореховый'}).click();
    assert.equal(await field(page, 'unit').inputValue(), 'serving');
    assert.equal(await field(page, 'grams').inputValue(), '1');
    assert.equal(await field(page, 'calories').inputValue(), '200');
    assert.equal(await field(page, 'grams').getAttribute('max'), '1000');
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    // A form opened meanwhile for other units must not leak its limits into the draft.
    await manual(page);
    assert.equal(await field(page, 'grams').getAttribute('max'), '100000');
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    await page.reload();
    await page.locator('#drafts').getByRole('button', {name:'Продолжить'}).click();
    assert.equal(await foodName.inputValue(), 'Батончик ореховый');
    assert.equal(await field(page, 'grams').getAttribute('max'), '1000');
    assert.equal(await field(page, 'serving_grams').inputValue(), '50');
    assert.equal(await eatenAt(page), mealTime);
    const saved = waitPost(page, 'entries');
    await mainButton(page);
    const savedEntry = await (await saved).json();
    assert.equal(savedEntry.nutrition.calories, 200);
    assert.equal(savedEntry.nutrition.grams, 50);
    assert.equal(savedEntry.nutrition.servings, 1);
    await hidden(page, 'food-dialog');

    // A submission of prefilled values needs a draft even though the form is clean,
    // and «now» is fixed by the first attempt: the retry repeats the same request.
    await idle(page);
    await page.locator('#today-button').click();
    await page.waitForFunction(day => document.getElementById('day').value === day, today);
    await page.locator('#add-button').click();
    await page.locator('#foods .food-main').filter({hasText:'Батончик ореховый'}).click();
    assert.match(await text(page, '#food-form .when-toggle'), /^Сейчас/);
    let committed, originalKey;
    const losing = async route => {
      if (!committed) {
        originalKey = route.request().headers()['idempotency-key'];
        committed = await (await route.fetch()).json();
      }
      await route.abort();
    };
    await page.unroute('**/api/entries');
    await page.route('**/api/entries', losing);
    await mainButton(page);
    await page.waitForFunction(() => document.querySelector('#food-form .form-error').textContent.includes('Связь прервалась'));
    assert.ok(committed.entry_id);
    const originalTime = await eatenAt(page);
    await page.unroute('**/api/entries', losing);
    await page.reload();
    await page.locator('#drafts').getByRole('button', {name:'Продолжить'}).click();
    assert.equal(await field(page, 'grams').inputValue(), '1');
    assert.equal(await eatenAt(page), originalTime);
    const before = (await call(page, 'diary')).stats.entry_count;
    const replayed = waitPost(page, 'entries');
    await mainButton(page);
    const replay = await replayed;
    assert.equal(replay.request().headers()['idempotency-key'], originalKey);
    assert.equal((await replay.json()).entry_id, committed.entry_id);
    await hidden(page, 'food-dialog');
    await idle(page);
    assert.equal(await page.locator('#entries .entry').count(), before);
    assert.ok(await page.locator('#drafts').isHidden());

    // Recipes: ingredients from favorites and, on request, the product database;
    // the cooked weight sets the energy per 100 g and a portion is logged by weight.
    await page.locator('#add-button').click();
    await page.locator('#add-recipe').click();
    await page.locator('#recipes .empty').waitFor();
    assert.ok(await page.evaluate(() => !Telegram.WebApp.MainButton.isVisible));
    await page.locator('#recipe-new').click();
    await shown(page, 'recipe-dialog');
    assert.ok(await page.evaluate(() => !['INPUT','SELECT','TEXTAREA'].includes(document.activeElement.tagName)));
    assert.equal(await page.evaluate(() => Telegram.WebApp.MainButton.text), 'Сохранить блюдо');
    const ingredients = page.locator('#ingredients .ingredient');
    assert.equal(await ingredients.count(), 3);
    await page.locator('#recipe-form [name=name]').fill('Плов');
    const ingredient = (index, field) => ingredients.nth(index).locator(`[data-field=${field}]`);
    await ingredient(0, 'name').fill('бедро');
    await ingredients.nth(0).locator('.suggestion').filter({hasText:'Бедро куриное'}).click();
    assert.equal(await ingredient(0, 'calories').inputValue(), '170');
    assert.equal(await ingredient(0, 'carbs').inputValue(), '');
    await ingredient(0, 'grams').fill('500');
    // A serving favorite of a known weight is offered per 100 g.
    await ingredient(1, 'name').fill('батончик');
    await ingredients.nth(1).locator('.suggestion').filter({hasText:'Батончик ореховый'}).click();
    assert.equal(await ingredient(1, 'calories').inputValue(), '400');
    await ingredient(1, 'grams').fill('50');
    const searchesBefore = log.searches.length;
    await ingredient(2, 'name').fill('гречка');
    await ingredients.nth(2).getByRole('button', {name:'Найти «гречка» в Open Food Facts'}).click();
    await ingredients.nth(2).locator('.suggestion').click();
    assert.equal(log.searches.length, searchesBefore + 1);
    assert.equal(await ingredient(2, 'name').inputValue(), 'Гречка (Мистраль)');
    await ingredient(2, 'grams').fill('300');
    await page.locator('#ingredient-add').click();
    assert.equal(await ingredients.count(), 4);
    assert.match(await text(page, '#recipe-raw'), /3 продукта · 850 г · 2\s103 ккал/);
    assert.equal(await text(page, '#dish-kcal'), '247');
    await page.locator('#recipe-form [name=cooked_grams]').fill('1500');
    await page.locator('#recipe-form [name=portion]').fill('300');
    assert.equal(await text(page, '#dish-kcal'), '140');
    assert.equal(await text(page, '#portion-kcal'), '421 ккал');
    assert.ok(await page.locator('#dish-note').isVisible());
    assert.equal(await page.evaluate(() => Telegram.WebApp.MainButton.text), 'Сохранить и записать 300 г');
    // The spare fourth row is blank and must not block saving.
    const logged = waitPost(page, 'recipes');
    await mainButton(page);
    const recipeResult = await (await logged).json();
    assert.equal(recipeResult.recipe.ingredients.length, 3);
    assert.equal(Math.round(recipeResult.entry.nutrition.calories), 421);
    await hidden(page, 'recipe-dialog');
    await page.getByRole('button', {name:'Редактировать: Плов', exact:true}).waitFor();
    // The dish is a favorite too, so the chat bot can log it by weight.
    const dishes = async () => (await call(page, `favorites?q=${encodeURIComponent('плов')}`)).items;
    assert.equal((await dishes())[0].calories_per_100g, 2103 / 15);
    await page.locator('[data-view=more]').click();
    await page.locator('#recipes-button').click();
    await page.locator('#recipes .recipe-card').waitFor();
    assert.match(await text(page, '#recipes .recipe-card'), /Плов140 ккал\/100 г3 ингредиента · 1,5 кг готового≈ Б\s9,1 · Ж\s4 · У\s—/);
    await page.locator('#recipes .recipe-card').click();
    await shown(page, 'recipe-dialog');
    assert.equal(await text(page, '#recipe-title'), 'Плов');
    assert.equal(await page.evaluate(() => Telegram.WebApp.MainButton.text), 'Сохранить изменения');
    await ingredients.nth(1).getByRole('button', {name:'Убрать ингредиент Батончик ореховый'}).click();
    assert.equal(await ingredients.count(), 2);
    assert.equal(await text(page, '#dish-kcal'), '127');
    await mainButton(page);
    await page.locator('#recipes .recipe-card').filter({hasText:'127 ккал'}).waitFor();
    // An unsaved recipe survives closing and reloading as a draft.
    await page.locator('#recipe-new').click();
    await page.locator('#recipe-form [name=name]').fill('Суп');
    await ingredient(0, 'name').fill('Вода');
    await ingredient(0, 'grams').fill('1000');
    await ingredient(0, 'calories').fill('0');
    await backButton(page);
    await shown(page, 'recipes-dialog');
    await page.reload();
    await page.locator('#drafts').getByText('Блюдо · Суп').waitFor();
    await page.locator('#drafts').getByRole('button', {name:'Продолжить'}).click();
    assert.equal(await ingredient(0, 'grams').inputValue(), '1000');
    assert.equal(await page.locator('#recipe-form [name=name]').inputValue(), 'Суп');
    await page.locator('#recipe-dialog .close').click();
    await hidden(page, 'recipe-dialog');
    await page.locator('#drafts').getByRole('button', {name:'Убрать'}).click();
    await page.locator('[data-view=more]').click();
    await page.locator('#recipes-button').click();
    await page.locator('#recipes .recipe-card').click();
    await page.locator('#recipe-delete').click();
    await page.locator('#recipes .empty').waitFor();
    assert.equal((await dishes()).length, 0);
    await page.locator('#recipes-dialog .close').click();
    await hidden(page, 'recipes-dialog');
    // Telegram's back button leads from a section to the diary, then goes away.
    assert.ok(await page.evaluate(() => Telegram.WebApp.BackButton.isVisible));
    await backButton(page);
    await shown(page, 'diary-view');
    assert.ok(await page.evaluate(() => !Telegram.WebApp.BackButton.isVisible));

    // An hour after launch Telegram's signature has expired. Back from the
    // background the app says so at once, and the unsaved form stays a draft.
    await manual(page);
    await field(page, 'name').fill('Сырники');
    await field(page, 'calories').fill('220');
    await page.route('**/api/**', route => route.fulfill({status:401, contentType:'application/json',
      body:JSON.stringify({error:'Откройте приложение заново из Telegram.'})}));
    await page.evaluate(() => { resumedAt = -Infinity; Telegram.WebApp.emit('activated'); });
    await shown(page, 'expired');
    assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('kcalorie-drafts-123'))['food-form'].values.name), 'Сырники');
    await mainButton(page);
    await page.waitForFunction(() => document.querySelector('#food-form .form-error').textContent.includes('Сессия истекла'));
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    await page.locator('#drafts').getByText('Еда', {exact:false}).waitFor();
    await page.locator('#expired-close').click();
    assert.ok(await page.evaluate(() => Telegram.WebApp.closed));
  },

  /* The add sheet, logging in one tap, and what the numbers of a serving mean. */
  async adding({page, today}) {
    const yogurt = await call(page, 'entries', 'POST', {name:'Йогурт', unit:'serving', calories:100, protein:5, fat:2, carbs:10, amount:1, serving_grams:125, eaten_at:`${dayBefore(today)}T09:00`});
    assert.equal(yogurt.nutrition.grams, 125);
    await page.locator('#add-button').click();
    const row = page.locator('#foods .food').filter({hasText:'Йогурт'});
    await row.waitFor();
    assert.match(await row.textContent(), /Йогурт1 порц\. \(125 г\).*100 ккал/);
    // «+» logs at once with the last amount; the sheet stays for the next food.
    await row.locator('.food-plus').click();
    await page.locator('.undo-toast').filter({hasText:'Записано: Йогурт, 100 ккал'}).waitFor();
    assert.ok(await page.locator('#add-dialog').isVisible());
    await count(page, '#entries .entry', 1);
    assert.equal((await call(page, 'diary')).entries.items[0].nutrition.grams, 125);
    await page.getByRole('button', {name:'Отменить', exact:true}).click();
    await count(page, '#entries .entry', 0);
    // Only the amount changed: the serving still weighs what it weighed.
    await row.locator('.food-main').click();
    assert.equal(await field(page, 'serving_grams').inputValue(), '125');
    await field(page, 'grams').fill('2');
    assert.match(await text(page, '#food-total'), /^200 ккал/);
    assert.equal(await field(page, 'serving_grams').inputValue(), '125');
    // Per serving ↔ per 100 g with a known weight converts, and converts back exactly.
    await field(page, 'unit').selectOption('100g');
    const values = async () => [await field(page, 'grams').inputValue(), await field(page, 'calories').inputValue(), await field(page, 'protein').inputValue()];
    assert.deepEqual(await values(), ['250', '80', '4']);
    assert.match(await text(page, '#food-total'), /^200 ккал/);
    await field(page, 'unit').selectOption('serving');
    assert.deepEqual(await values(), ['2', '100', '5']);
    let posted = waitPost(page, 'entries');
    await mainButton(page);
    assert.equal((await (await posted).json()).nutrition.grams, 250);
    await hidden(page, 'food-dialog');
    // Another food: the weight of the yogurt must not become its weight.
    await page.locator('#add-button').click();
    await row.locator('.food-main').click();
    await field(page, 'name').fill('Батончик');
    await field(page, 'calories').fill('200');
    assert.equal(await field(page, 'serving_grams').inputValue(), '');
    assert.match(await text(page, '#food-unit-note'), /относился к «Йогурт»/);
    posted = waitPost(page, 'entries');
    await mainButton(page);
    const bar = await posted;
    assert.ok(!('serving_grams' in bar.request().postDataJSON()));
    assert.equal((await bar.json()).nutrition.grams, null);
    await hidden(page, 'food-dialog');
    // The search text becomes the name of a new food. Without a serving weight
    // the numbers of the other unit are cleared, until the weight is given.
    await page.locator('#add-button').click();
    await page.locator('#add-search').fill('Сырок');
    await page.locator('#add-manual').click();
    assert.equal(await field(page, 'name').inputValue(), 'Сырок');
    await field(page, 'calories').fill('400');
    await field(page, 'fat').fill('28');
    await field(page, 'unit').selectOption('serving');
    assert.equal(await field(page, 'calories').inputValue(), '');
    assert.equal(await field(page, 'fat').inputValue(), '');
    assert.match(await text(page, '#food-unit-note'), /были на 100 г/);
    await field(page, 'serving_grams').fill('50');
    await field(page, 'serving_grams').blur();
    assert.equal(await field(page, 'calories').inputValue(), '200');
    assert.equal(await field(page, 'fat').inputValue(), '14');
    await page.locator('#food-dialog .close').click();
    await hidden(page, 'food-dialog');
    // An empty search is the recent food; a query filters it.
    await page.locator('#add-button').click();
    await page.locator('#foods .food').nth(1).waitFor();
    await page.locator('#add-search').fill('батон');
    await count(page, '#foods .food', 1);
    // A hidden invalid time shows itself instead of blocking in silence. (WebKit
    // outside Apple's systems has no date fields, so nothing to check there.)
    if (await field(page, 'eaten_at').evaluate(el => el.type) !== 'datetime-local') return;
    await page.locator('#foods .food-main').click();
    await page.locator('#food-form .when-toggle').click();
    await field(page, 'eaten_at').fill(`${Number(today.slice(0, 4)) + 1}-01-01T10:00`);
    await mainButton(page);
    await page.waitForFunction(() => document.querySelector('#food-form .form-error').textContent.includes('Проверьте дату'));
  },

  /* One toast, about nine seconds, paused under a finger or focus. */
  async toasts({page, today}) {
    for (const name of ['Суп', 'Хлеб']) await call(page, 'entries', 'POST', food(name, 100, 100, today, '00:00'));
    await page.reload();
    await count(page, '#entries .entry', 2);
    await page.clock.install();
    const toasts = page.locator('#toasts .toast');
    await menu(page, 'Суп', 'Удалить');
    await count(page, '#entries .entry', 1);
    await menu(page, 'Хлеб', 'Удалить');
    await count(page, '#entries .entry', 0);
    assert.equal(await toasts.count(), 1);
    assert.match(await toasts.textContent(), /Удалено: Хлеб/);
    await page.clock.runFor(5000);
    assert.equal(await toasts.count(), 1);
    await toasts.hover();
    await page.clock.runFor(60000);
    assert.equal(await toasts.count(), 1);
    await toasts.locator('.toast-close').focus();
    await page.mouse.move(5, 5);
    await page.clock.runFor(60000);
    assert.equal(await toasts.count(), 1);
    await toasts.getByRole('button', {name:'Отменить'}).click();
    await count(page, '#entries .entry', 1);
    assert.equal(await toasts.count(), 0);
    await page.mouse.move(5, 5);
    await menu(page, 'Хлеб', 'Удалить');
    await count(page, '#entries .entry', 0);
    await page.mouse.move(5, 5);
    await page.clock.runFor(10500);
    assert.equal(await toasts.count(), 0);
  },

  /* What has to fit and be reachable by a thumb at 320 and 390 px. */
  async layout({page, today}) {
    await call(page, 'profile', 'PUT', {goals:{calories:2000, protein:140, fat:70, carbs:200}});
    await call(page, 'entries', 'POST', {name:'Очень длинное название домашнего обеда', unit:'100g', calories:123.4, protein:9.1, fat:6.8, carbs:null, grams:187.3, eaten_at:`${today}T00:00`});
    await call(page, 'weights', 'POST', {weight_kg:81.4, measured_at:`${today}T00:00`});
    await page.reload();
    await shown(page, 'app');
    assert.ok(!/maximum-scale|user-scalable/.test(await page.locator('meta[name=viewport]').getAttribute('content')));
    assert.ok(await page.locator('#today-button').isHidden());
    async function check(place) {
      const problems = await page.evaluate(() => {
        const found = [];
        const root = document.querySelector('dialog[open]') || document.body;
        if (document.documentElement.scrollWidth > innerWidth || root.scrollWidth > root.clientWidth) found.push('scrolls sideways');
        for (const el of root.querySelectorAll('button,.file-button,summary,.switch')) {
          const box = el.getBoundingClientRect();
          // Seven days share the narrow strip; each is still 44px tall.
          if (box.width && (box.height < 43.5 || (box.width < 43.5 && !el.matches('.week-day')))) found.push(`${el.id || el.className || el.textContent}: ${Math.round(box.width)}×${Math.round(box.height)}`);
        }
        for (const el of root.querySelectorAll('.macros strong,.macros small,.tabs span,.ways span')) {
          if (el.getClientRects().length && el.scrollWidth > el.clientWidth + 1) found.push(`cut: ${el.textContent}`);
        }
        if (/\d,\d+\sккал/.test(root.innerText)) found.push('decimals on calories');
        return found;
      });
      assert.deepEqual(problems, [], place);
    }
    for (const width of [320, 390]) {
      await page.setViewportSize({width, height:740});
      for (const id of ['protein', 'fat']) {
        const lines = await page.locator(`#${id}`).evaluate(el => Math.round(el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).lineHeight)));
        assert.equal(lines, 1);
        assert.match(await text(page, `#${id}-goal`), /^из \d+ г$/);
      }
      await check(`diary ${width}`);
      await page.locator('#add-button').click();
      await page.locator('#foods .food').waitFor();
      await check(`add ${width}`);
      await page.locator('#foods .food-main').click();
      await check(`form ${width}`);
      await page.locator('#food-dialog .close').click();
      await hidden(page, 'food-dialog');
      await page.locator('#add-button').click();
      await page.locator('#add-photo').click();
      await check(`photo ${width}`);
      await page.locator('#photo-dialog .close').click();
      await hidden(page, 'photo-dialog');
      for (const [view, ready] of [['stats', '#stats-content .chart svg'], ['weights', '#weight-chart svg'], ['more', '#settings-list']]) {
        await page.locator(`[data-view=${view}]`).click();
        await page.locator(ready).waitFor();
        await check(`${view} ${width}`);
        assert.equal(await page.locator(`[data-view=${view}]`).getAttribute('aria-current'), 'page');
      }
      await page.locator('[data-view=diary]').click();
    }
    // The way back to today is offered on other days only, by the date.
    await page.locator('#previous').click();
    await shown(page, 'today-button');
    assert.ok(await page.evaluate(() => document.getElementById('today-button').closest('.calendar')));
    await page.locator('#today-button').click();
    await hidden(page, 'today-button');
    assert.equal(await page.locator('#day').inputValue(), today);
    // Five taps on anything no longer turn on the zoom diagnostics.
    assert.equal(await page.locator('#zone').count(), 0);
  },

  /* A meal, or all of yesterday, once more. */
  async repeating({page, today}) {
    const yesterday = dayBefore(today), earlier = dayBefore(today, 3);
    for (const [name, time] of [['Каша', '08:10'], ['Кофе', '08:20'], ['Суп', '13:00']]) await call(page, 'entries', 'POST', food(name, 100, 200, yesterday, time));
    await page.reload();
    const again = page.getByRole('button', {name:/Повторить вчерашний день · 600 ккал/});
    await again.click();
    await count(page, '#entries .entry', 3);
    await page.locator('.undo-toast').filter({hasText:'Сегодня: 3 записи, 600 ккал'}).getByRole('button', {name:'Отменить'}).click();
    await count(page, '#entries .entry', 0);
    await again.waitFor();
    await page.locator('#previous').click();
    await count(page, '#entries .entry', 3);
    await menu(page, 'Завтрак', 'Повторить сегодня');
    await page.waitForFunction(day => document.getElementById('day').value === day, today);
    await count(page, '#entries .entry', 2);
    assert.equal((await call(page, 'diary')).stats.calories, 400);
    await page.locator('#previous').click();
    await count(page, '#entries .entry', 3);
    await menu(page, 'Обед', 'Повторить в другой день…');
    assert.match(await text(page, '#copy-note'), /^Обед: 1 запись, 200 ккал$/);
    assert.equal(await page.locator('#copy-form [name=day]').getAttribute('max'), today);
    await page.locator('#copy-form [name=day]').fill(earlier);
    await mainButton(page);
    await page.waitForFunction(day => document.getElementById('day').value === day, earlier);
    await count(page, '#entries .entry', 1);
    assert.match(await text(page, '#entries .entry-meta'), /^13:00/);
    await hidden(page, 'copy-dialog');
  },

  /* «Ещё»: favorites, reminders, time zone, export and the goal calculator. */
  async managing({page, log}) {
    await call(page, 'favorites', 'POST', {name:'Сыр', unit:'100g', calories:350, protein:25, fat:28, carbs:0});
    await call(page, 'recipes', 'POST', {name:'Плов', cooked_grams:null, ingredients:[{name:'Рис', grams:300, calories:340, protein:7, fat:1, carbs:78}]});
    await page.locator('[data-view=more]').click();
    await page.locator('#favorites-button').click();
    const favorites = page.locator('#favorites .item');
    await favorites.filter({hasText:'Сыр'}).click();
    const form = name => page.locator(`#favorite-edit-form [name=${name}]`);
    await form('name').fill('Сыр твёрдый');
    await form('calories').fill('360');
    await mainButton(page);
    await favorites.filter({hasText:/Сыр твёрдый360 ккал/}).waitFor();
    // A dish is changed through its recipe.
    await favorites.filter({hasText:'Плов'}).click();
    await shown(page, 'recipe-dialog');
    assert.equal(await page.locator('#recipe-form [name=name]').inputValue(), 'Плов');
    await backButton(page);
    await shown(page, 'favorites-dialog');
    await favorites.filter({hasText:'Сыр твёрдый'}).click();
    await page.locator('#favorite-delete').click();
    await page.locator('.message-toast').filter({hasText:'удалено из избранного'}).waitFor();
    await count(page, '#favorites .item', 1);
    await page.locator('#favorites-dialog .close').click();
    await hidden(page, 'favorites-dialog');

    await page.locator('#reminder-item').click();
    await page.locator('#reminder-form [name=time]').fill('21:30');
    await mainButton(page);
    await page.waitForFunction(() => document.getElementById('reminder-value').textContent.includes('21:30'));
    await page.locator('#reminder-item').click();
    await page.locator('#reminder-off').click();
    await page.waitForFunction(() => document.getElementById('reminder-value').textContent === 'выключено');
    const stored = page.waitForResponse(response => response.url().endsWith('/api/profile'));
    await page.locator('#weekly-summary').click();
    assert.deepEqual((await stored).request().postDataJSON(), {weekly_summary:true});
    assert.equal((await call(page, 'settings')).weekly_summary, true);
    await page.locator('#timezone-item').click();
    await page.locator('#timezone-search').fill('yekat');
    await page.locator('#timezone-list .item').filter({hasText:'Asia/Yekaterinburg'}).click();
    await page.waitForFunction(() => document.getElementById('timezone-value').textContent === 'Asia/Yekaterinburg');
    assert.match(await page.evaluate(() => Telegram.WebApp.asked), /соседний день/);
    assert.equal((await call(page, 'diary')).timezone, 'Asia/Yekaterinburg');
    await page.locator('#export-item').click();
    await page.locator('.message-toast').filter({hasText:'чат'}).waitFor();
    assert.equal(log.exports, 1);

    // The calculator asks for the missing weight, then suggests; applying is explicit.
    await page.locator('#plan-item').click();
    await shown(page, 'plan-form');
    await page.locator('#plan-add-weight').click();
    await page.locator('#weight-form [name=weight_kg]').fill('80');
    await mainButton(page);
    await shown(page, 'plan-form');
    await hidden(page, 'plan-add-weight');
    // The radio buttons themselves are invisible; their labels are the buttons.
    await page.locator('#plan-form label', {has:page.locator('[value=male]')}).click();
    await page.locator('#plan-form label', {has:page.locator('[value=lose]')}).click();
    await page.locator('#plan-form [name=birth_year]').fill('1985');
    await page.locator('#plan-form [name=height_cm]').fill('180');
    const sent = page.waitForRequest(request => request.url().endsWith('/api/profile'));
    await mainButton(page);
    assert.deepEqual((await sent).postDataJSON(), {body:{sex:'male', birth_year:1985, height_cm:180, activity:'sedentary', target:'lose', rate_kg_week:0.5}});
    await shown(page, 'plan-apply');
    const plan = (await call(page, 'goal-plan')).plan;
    assert.equal((await call(page, 'diary')).goals.calories, null);
    for (const note of plan.notes) assert.ok((await text(page, '#plan-result')).includes(note));
    await mainButton(page);
    await hidden(page, 'plan-dialog');
    const goals = (await call(page, 'diary')).goals;
    for (const key of ['calories', 'protein', 'fat', 'carbs']) assert.ok(Math.abs(goals[key] - plan[key]) < 0.01, key);
    await page.waitForFunction(() => /\d ккал/.test(document.getElementById('goals-value').textContent));
  },

  /* Photos: shrunk and turned here, recognized in the background, checked, saved. */
  async photos({page, log}) {
    const file = orientedJpeg(await page.evaluate(() => {
      const canvas = document.createElement('canvas');
      canvas.width = 2400; canvas.height = 1200;
      const context = canvas.getContext('2d');
      context.fillStyle = '#c33'; context.fillRect(0, 0, 1200, 1200);
      context.fillStyle = '#33c'; context.fillRect(1200, 0, 1200, 1200);
      return canvas.toDataURL('image/jpeg', 0.8).split(',')[1];
    }));
    log.analysis = {status:'pending'};
    await page.locator('#add-button').click();
    await page.locator('#add-photo').click();
    assert.match(await page.locator('#photo-form').textContent(), /отправим в Claude/);
    await mainButton(page);
    await page.waitForFunction(() => document.querySelector('#photo-form .form-error').textContent.includes('Добавьте фото'));
    await page.locator('#photo-gallery').setInputFiles([{name:'a.jpg', mimeType:'image/jpeg', buffer:file}, {name:'b.jpg', mimeType:'image/jpeg', buffer:file}]);
    await count(page, '#photo-list .thumb', 2);
    await page.getByRole('button', {name:'Убрать фото 2'}).click();
    await page.locator('#photo-form [name=text]').fill('обед');
    await mainButton(page);
    await shown(page, 'photo-wait');
    assert.ok(await page.evaluate(() => !Telegram.WebApp.MainButton.isVisible));
    await page.waitForFunction(() => analysis?.id);
    const [sent] = log.analyses;
    assert.equal(sent.text, 'обед');
    assert.equal(sent.eaten_at, null);
    assert.equal(sent.images.length, 1);
    assert.equal(sent.images[0].media_type, 'image/jpeg');
    // The camera held upright: 1200×2400 on screen, so 800×1600 is sent, red on top.
    assert.deepEqual(await page.evaluate(async data => {
      const image = new Image();
      image.src = `data:image/jpeg;base64,${data}`;
      await image.decode();
      const canvas = document.createElement('canvas');
      canvas.width = image.naturalWidth; canvas.height = image.naturalHeight;
      const context = canvas.getContext('2d');
      context.drawImage(image, 0, 0);
      const [red, , blue] = context.getImageData(400, 200, 1, 1).data;
      return [canvas.width, canvas.height, red > blue];
    }, sent.images[0].data), [800, 1600, true]);
    // Closed, reloaded: the job is remembered and its result finds the user.
    await page.locator('#photo-dialog .close').click();
    await page.reload();
    await page.locator('#analysis-card').filter({hasText:'Распознаём'}).waitFor();
    log.analysis = {status:'ready', error:null, result:mocks.ANALYSIS};
    await page.locator('#analysis-card').filter({hasText:'распознана'}).waitFor();
    await page.locator('#analysis-card').getByRole('button', {name:'Проверить'}).click();
    const guesses = page.locator('#guesses .guess');
    assert.equal(await guesses.count(), 3);
    assert.match(await guesses.nth(0).textContent(), /вес на глаз: 180–250 г.*КБЖУ на глаз/s);
    assert.ok(!(await guesses.nth(2).textContent()).includes('на глаз'));
    assert.equal(await text(page, '#photo-question'), 'Котлета жареная или на пару?');
    // The weight nobody could tell has to be filled in before saving.
    await mainButton(page);
    assert.ok(await page.locator('#photo-review').isVisible());
    assert.ok(await guesses.nth(1).locator('[data-field=amount]').evaluate(el => !el.checkValidity()));
    // A correction that failed says so and keeps both the list and the words.
    log.analysis = {...log.analysis, error:'Не удалось применить исправление.'};
    await page.locator('#photo-correction').fill('на пару');
    await page.locator('#photo-correct').click();
    await page.locator('#photo-review .form-error').filter({hasText:'Не удалось применить исправление.'}).waitFor();
    assert.equal(await page.locator('#photo-correction').inputValue(), 'на пару');
    assert.equal(await guesses.count(), 3);
    // One that worked goes back to Claude, and the new answer replaces the list.
    log.analysis = {...log.analysis, error:null};
    await page.locator('#photo-correct').click();
    await page.waitForFunction(() => document.getElementById('photo-correction').value === '' && !document.getElementById('photo-review').hidden);
    assert.deepEqual(log.corrections, ['на пару', 'на пару']);
    assert.equal(await text(page, '#photo-review .form-error'), '');
    await guesses.nth(1).locator('[data-field=amount]').fill('90');
    await guesses.nth(0).locator('[data-field=amount]').fill('200');
    assert.ok(!(await guesses.nth(0).textContent()).includes('вес на глаз'));
    await page.getByRole('button', {name:'Убрать: Йогурт'}).click();
    assert.match(await text(page, '#guess-total'), /^391 ккал/);
    // Edits outlive the app, too.
    await page.reload();
    await page.locator('#analysis-card').getByRole('button', {name:'Проверить'}).click();
    assert.equal(await guesses.nth(1).locator('[data-field=amount]').inputValue(), '90');
    const request = page.waitForRequest(item => item.url().endsWith('/api/entries/batch'));
    await mainButton(page);
    const batch = (await request).postDataJSON();
    assert.equal(batch.weight_kg, 82.4);
    assert.deepEqual(batch.items.map(item => [item.name, item.unit, item.grams]), [['Гречка отварная', '100g', 200], ['Котлета куриная', '100g', 90]]);
    await hidden(page, 'photo-dialog');
    await count(page, '#entries .entry', 2);
    assert.ok(await page.locator('#analysis-card').isHidden());
    assert.ok(log.deleted.includes('job-1-again'));
    assert.equal((await call(page, 'weights')).items.length, 1);
    await page.locator('.undo-toast').getByRole('button', {name:'Отменить'}).click();
    await count(page, '#entries .entry', 0);
    assert.equal((await call(page, 'weights')).items.length, 0);
    // Words alone are enough; waiting can be called off.
    log.analysis = {status:'pending'};
    await page.locator('#add-button').click();
    await page.locator('#add-photo').click();
    assert.equal(await page.locator('#photo-list .thumb').count(), 0);
    await page.locator('#photo-form [name=text]').fill('яблоко');
    await mainButton(page);
    await page.waitForFunction(() => analysis?.id === 'job-2');
    await page.locator('#photo-cancel').click();
    await shown(page, 'photo-form');
    assert.ok(log.deleted.includes('job-2'));
    // A failure is told, and the form is there again with what was typed.
    log.analysis = {status:'failed', error:'Claude сейчас не отвечает.', result:null};
    await mainButton(page);
    await shown(page, 'photo-failed');
    assert.equal(await text(page, '#photo-error'), 'Claude сейчас не отвечает.');
    await page.locator('#photo-again').click();
    assert.equal(await page.locator('#photo-form [name=text]').inputValue(), 'яблоко');
  },

  /* Barcodes from the camera, from a photo and typed; the camera never stays on. */
  async barcodes({page}) {
    await page.evaluate(`window.drawBarcode = ${drawBarcode}`);
    await page.evaluate(() => {
      window.streams = [];
      window.cameraCode = '4600000000015';
      if (!navigator.mediaDevices) Object.defineProperty(navigator, 'mediaDevices', {value:{}});
      navigator.mediaDevices.getUserMedia = async () => {
        if (!cameraCode) throw new DOMException('no', 'NotAllowedError');
        const canvas = drawBarcode(cameraCode === 'nothing' ? '' : cameraCode);
        const stream = canvas.captureStream(10);
        const timer = setInterval(() => { const context = canvas.getContext('2d'); context.fillRect(0, 0, 1, 1); }, 50);
        stream.getTracks()[0].addEventListener('ended', () => clearInterval(timer));
        streams.push(stream);
        return stream;
      };
    });
    const live = () => page.evaluate(() => streams.filter(stream => stream.getTracks().some(track => track.readyState === 'live')).length);
    const open = async () => { await page.locator('#add-button').click(); await page.locator('#add-barcode').click(); };
    // WebKit outside Apple's systems cannot make a video stream of a canvas.
    if (await page.evaluate(() => 'captureStream' in HTMLCanvasElement.prototype)) {
      await open();
      await shown(page, 'food-dialog');
      assert.equal(await field(page, 'name').inputValue(), 'Гречка (Мистраль)');
      assert.equal(await field(page, 'calories').inputValue(), '351');
      assert.equal(await live(), 0);
      await page.locator('#food-dialog .close').click();
      // Closing the sheet turns the camera off.
      await page.evaluate(() => { cameraCode = 'nothing'; });
      await open();
      await page.waitForFunction(() => document.getElementById('scan-status').textContent.includes('Наведите камеру'));
      assert.equal(await live(), 1);
      await page.locator('#scan-dialog .close').click();
      await hidden(page, 'scan-dialog');
      assert.equal(await live(), 0);
    }
    // No camera: a photo, even one lying on its side, or the digits.
    await page.evaluate(() => { cameraCode = ''; });
    await open();
    await page.waitForFunction(() => document.getElementById('scan-status').textContent.includes('Доступ к камере закрыт'));
    const photo = await page.evaluate(() => {
      const source = drawBarcode('4600000000015'), canvas = document.createElement('canvas');
      canvas.width = source.height; canvas.height = source.width;
      const context = canvas.getContext('2d');
      context.translate(0, canvas.height); context.rotate(-Math.PI / 2); context.drawImage(source, 0, 0);
      return canvas.toDataURL('image/png').split(',')[1];
    });
    await page.locator('#scan-photo').setInputFiles({name:'code.png', mimeType:'image/png', buffer:Buffer.from(photo, 'base64')});
    await shown(page, 'food-dialog');
    assert.equal(await field(page, 'name').inputValue(), 'Гречка (Мистраль)');
    await page.locator('#food-dialog .close').click();
    await open();
    await page.locator('#scan-form [name=barcode]').fill('4600000000016');
    await mainButton(page);
    await page.waitForFunction(() => document.querySelector('#scan-form .form-error').textContent.includes('Проверьте цифры'));
    // A product nobody has described yet goes to the manual form.
    await page.locator('#scan-form [name=barcode]').fill('4600 0000 00022');
    await mainButton(page);
    await shown(page, 'food-dialog');
    assert.match(await text(page, '#food-hint'), /4600000000022 нет в базе/);
    assert.equal(await field(page, 'name').inputValue(), '');
  },

  /* Charts: missing days are not zeros, and every number is there as text. */
  async charts({page, today}) {
    await call(page, 'profile', 'PUT', {goals:{calories:300, protein:30, fat:null, carbs:null}});
    for (const [ago, name, calories, grams] of [[1, 'Обед', 100, 200], [2, 'Вода', 0, 200], [4, 'Пир', 200, 200]]) await call(page, 'entries', 'POST', food(name, calories, grams, dayBefore(today, ago), '13:00'));
    for (const [ago, kilos] of [[1, 79], [2, 80], [20, 82]]) await call(page, 'weights', 'POST', {weight_kg:kilos, measured_at:`${dayBefore(today, ago)}T08:00`});
    await page.locator('[data-view=stats]').click();
    const chart = page.locator('#stats-content .chart');
    await chart.locator('svg').waitFor();
    assert.deepEqual(await chart.evaluate(el => ['.bar', '.bar.over', '.zero', '.no-data', '.goal'].map(name => el.querySelectorAll(name).length)), [2, 1, 1, 4, 1]);
    assert.match(await chart.getAttribute('aria-valuetext'), /: 200 ккал$/);
    await chart.focus();
    await page.keyboard.press('ArrowLeft');
    assert.match(await chart.getAttribute('aria-valuetext'), /: 0 ккал$/);
    await page.keyboard.press('ArrowLeft');
    assert.match(await text(page, '#stats-content .readout'), /^нет записей/);
    // Averages are per logged day: (200 + 0 + 400) / 3.
    assert.match(await text(page, '#stats-content .averages'), /По 3 дням с записями из 7.*Калории200 ккалцель 300 · 67%.*Белки20 гцель 30 · 67%/);
    await page.locator('#stats-content summary').click();
    assert.equal(await page.locator('#stats-content details .item').count(), 7);
    await page.locator('#stats-previous').click();
    await page.locator('#stats-content .empty').waitFor();
    assert.ok(await page.locator('#stats-next').isEnabled());
    await page.locator('#stats-next').click();
    await chart.locator('svg').waitFor();
    assert.ok(await page.locator('#stats-next').isDisabled());
    await page.locator('[data-stats-period=month]').click();
    await page.waitForFunction(() => document.querySelectorAll('#stats-content details .item').length !== 7 || new Date().getDate() === 7);
    await page.locator('[data-stats-period=week]').click();
    await count(page, '#stats-content details .item', 7);
    // A tap picks a day and shows its numbers, a tap on the picked day opens it.
    const box = await chart.boundingBox();
    const at = {position:{x:(box.width - 42) * 2.5 / 7, y:60}};
    await chart.click({position:{x:(box.width - 42) * 4.5 / 7, y:60}});
    if (await page.locator('#stats-view').isVisible()) {
      await chart.click(at);
      if (await page.locator('#stats-view').isVisible()) await chart.click(at);
    }
    await shown(page, 'diary-view');
    await page.waitForFunction(today => document.getElementById('day').value !== today, today);
    const opened = await page.locator('#day').inputValue();
    assert.ok([dayBefore(today, 4), dayBefore(today, 2)].includes(opened), opened);

    await page.locator('[data-view=weights]').click();
    const weights = page.locator('#weight-chart .chart');
    await weights.locator('svg').waitFor();
    assert.match(await weights.getAttribute('aria-valuetext'), /: 79 кг, тренд [\d,]+ кг$/);
    assert.equal(await weights.locator('.dot-mark:not(.active)').count(), 3);
    assert.equal(await weights.locator('.line').count(), 1);
    // The chart scales to the range shown: 80 and 79 kg must not look alike, and
    // days without a measurement keep their width.
    const dots = await weights.locator('.dot-mark:not(.active)').evaluateAll(all => all.map(dot => [Number(dot.getAttribute('cx')), Number(dot.getAttribute('cy'))]));
    assert.ok(dots[2][1] - dots[1][1] > 20, JSON.stringify(dots));
    assert.ok(dots[1][0] - dots[0][0] > 10 * (dots[2][0] - dots[1][0]), JSON.stringify(dots));
    // One measurement, or a flat series, sits mid-scale.
    assert.deepEqual(await page.evaluate(() => [weightScale([80]), weightScale([80, 80]), weightScale([79.2, 80])]),
      [{from:79.5, to:80.5}, {from:79.5, to:80.5}, {from:78.7, to:80.5}]);
    const asked = page.waitForRequest(request => request.url().includes('/api/weights?') && request.url().includes('period=365'));
    await page.locator('[data-weight-period="365"]').click();
    await asked;
    await page.waitForFunction(() => !document.querySelector('#weight-chart').hasAttribute('aria-busy'));
    await page.locator('#weight-list .entry-main').first().click();
    assert.ok(await page.locator('#weight-form .when-toggle').isDisabled());
    await page.locator('#weight-form [name=weight_kg]').fill('78.5');
    await mainButton(page);
    await page.waitForFunction(() => document.getElementById('weight-list').textContent.includes('78,5 кг'));
    await page.locator('#weight-add').click();
    assert.match(await text(page, '#weight-form .when-toggle'), /^Сейчас/);
    await page.locator('#weight-form [name=weight_kg]').fill('78');
    await mainButton(page);
    await count(page, '#weight-list .entry', 4);
    for (const remaining of [3, 2, 1, 0]) {
      await page.locator('#weight-list .more-button').first().click();
      await count(page, '#weight-list .entry', remaining);
    }
    assert.match(await text(page, '#weights-summary'), /Измерений пока нет/);
  },

  /* An older server: the newer parts say so, and the rest keeps working. */
  async degraded({page}) {
    await page.route(/\/api\/(foods|settings|goal-plan|export|analysis|entries\/copy|favorites\/\d+)/, route => route.fulfill({status:404, contentType:'application/json', body:'{"error":"Запрос не поддерживается."}'}));
    await call(page, 'favorites', 'POST', {name:'Сыр', unit:'100g', calories:350, protein:null, fat:null, carbs:null});
    await page.locator('#add-button').click();
    await page.waitForFunction(() => document.getElementById('foods-status').textContent.includes('пока этого не умеет'));
    await page.locator('#add-photo').click();
    await page.locator('#photo-form [name=text]').fill('суп');
    await mainButton(page);
    await page.waitForFunction(() => document.querySelector('#photo-form .form-error').textContent.includes('пока этого не умеет'));
    await backButton(page);
    await page.locator('#add-manual').click();
    await field(page, 'name').fill('Суп');
    await field(page, 'calories').fill('50');
    await mainButton(page);
    await count(page, '#entries .entry', 1);
    await menu(page, 'Суп', 'Записать ещё раз сегодня');
    await page.locator('.message-toast').waitFor();
    await page.locator('[data-view=more]').click();
    await page.waitForFunction(() => document.getElementById('settings-status').textContent.includes('пока этого не умеет'));
    assert.ok(await page.locator('#settings-list').isHidden());
    await page.locator('#export-item').click();
    await page.locator('.message-toast').filter({hasText:'Выгрузка'}).waitFor();
    await page.locator('#plan-item').click();
    await page.waitForFunction(() => document.getElementById('plan-status').textContent.includes('пока этого не умеет'));
    await page.locator('#plan-dialog .close').click();
    await page.locator('#goals-item').click();
    await page.locator('#goal-form [name=goal]').fill('1800');
    await mainButton(page);
    await page.waitForFunction(() => /1\s800 ккал/.test(document.getElementById('goals-value').textContent));
  },
};

/* An EAN-13 on white, as a camera or a scanner would see it. Runs in the page. */
function drawBarcode(code) {
  const canvas = document.createElement('canvas');
  canvas.width = 640; canvas.height = 360;
  const context = canvas.getContext('2d');
  context.fillStyle = '#fff'; context.fillRect(0, 0, 640, 360);
  context.fillStyle = '#000';
  if (!code) return canvas;
  const left = ['0001101', '0011001', '0010011', '0111101', '0100011', '0110001', '0101111', '0111011', '0110111', '0001011'];
  const flip = bits => bits.replace(/./g, bit => 1 - bit), mirror = bits => [...bits].reverse().join('');
  const parity = ['LLLLLL', 'LLGLGG', 'LLGGLG', 'LLGGGL', 'LGLLGG', 'LGGLLG', 'LGGGLL', 'LGLGLG', 'LGLGGL', 'LGGLGL'][code[0]];
  const bits = '101' + [...code.slice(1, 7)].map((digit, index) => parity[index] === 'L' ? left[digit] : mirror(flip(left[digit]))).join('') + '01010' + [...code.slice(7)].map(digit => flip(left[digit])).join('') + '101';
  [...bits].forEach((bit, index) => { if (bit === '1') context.fillRect(130 + index * 4, 80, 4, 200); });
  return canvas;
}
/* The same JPEG as a phone writes it: pixels sideways, «rotate me» in EXIF. */
function orientedJpeg(base64) {
  const jpeg = Buffer.from(base64, 'base64');
  const exif = Buffer.from('45786966000049492a000800000001001201030001000000060000000000000000', 'hex');
  const head = Buffer.from([0xff, 0xe1, 0, 0]);
  head.writeUInt16BE(exif.length + 2, 2);
  return Buffer.concat([jpeg.subarray(0, 2), head, exif, jpeg.subarray(2)]);
}

(async () => {
  const wanted = (process.env.MINIAPP_ONLY || '').split(',').filter(Boolean);
  const names = Object.keys(scenarios), queue = names.filter(name => !wanted.length || wanted.includes(name));
  assert.ok(queue.length, 'No scenario of that name');
  const browser = await (safari ? webkit : chromium).launch({headless: true, ...(!safari && process.env.CHROME_PATH ? {executablePath: process.env.CHROME_PATH} : {})});
  const failures = [];
  async function run(name) {
    const context = await browser.newContext({viewport:{width:320, height:740}, colorScheme:'light', isMobile:safari, hasTouch:safari});
    const page = await context.newPage(), errors = [], log = {}, start = Date.now();
    page.setDefaultTimeout(10000);
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', message => { if (/Content Security Policy/.test(message.text())) errors.push(message.text()); });
    try {
      await mocks.external(context, log);
      if (process.env.MINIAPP_UI_MOCKS === 'contract') await mocks.contract(context, log);
      await context.route('https://telegram.org/**', route => route.fulfill({contentType:'text/javascript', body:telegram(tokens[names.indexOf(name)], name === 'core' ? 'dark' : 'light')}));
      // A first load that fails every retry offers its own «Повторить».
      let failing = name === 'core' ? 3 : 0;
      const flaky = route => failing-- > 0 ? route.fulfill({status:502, body:'Bad Gateway'}) : route.fallback();
      await page.route('**/api/diary?*', flaky);
      await page.goto(url);
      if (name === 'core') await page.locator('#notice').getByRole('button', {name:'Повторить', exact:true}).click();
      await shown(page, 'app');
      await page.unroute('**/api/diary?*', flaky);
      await scenarios[name]({page, log, today:await page.locator('#day').inputValue()});
      assert.deepEqual(errors, []);
      console.log(`${name}: OK, ${((Date.now() - start) / 1000).toFixed(1)} s`);
    } catch (error) {
      failures.push(name);
      console.error(`${name}: FAILED\n`, error, errors);
      if (shots) await page.screenshot({path:path.join(shots, `failed-${name}.png`)}).catch(() => {});
    } finally {
      // Requests still in flight at the end belong to nobody.
      await page.unrouteAll({behavior:'ignoreErrors'});
      await context.unrouteAll({behavior:'ignoreErrors'});
      await context.close();
    }
  }
  try { await Promise.all(Array.from({length:4}, async () => { while (queue.length) await run(queue.shift()); })); }
  finally { await browser.close(); }
  if (failures.length) process.exitCode = 1;
})().catch(error => {console.error(error);process.exitCode=1});
