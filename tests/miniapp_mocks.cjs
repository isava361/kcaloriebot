'use strict';
/* Stand-ins for the Mini App browser test.

   external: what must never be called for real: Claude, Open Food Facts and
             Telegram, where an export is sent.
   contract: every endpoint of the API that the server under test lacks. They
             follow the contract and keep their data in the real database where
             an older endpoint can store it. MINIAPP_UI_MOCKS=contract adds them. */
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.resolve(__dirname, '../kcaloriebot/static');
const TYPES = {'.html':'text/html', '.js':'text/javascript', '.css':'text/css', '.svg':'image/svg+xml', '.wasm':'application/wasm', '.txt':'text/plain'};
const json = (route, body, status = 200) => route.fulfill({status, contentType:'application/json', body:JSON.stringify(body)});
const error = (route, status, text) => json(route, {error:text}, status);
const KEYS = ['calories', 'protein', 'fat', 'carbs'];

/* A call to the real server on behalf of the page. */
async function call(route, url, method = 'GET', data) {
  const request = route.request();
  const response = await route.fetch({url:new URL(url, request.url()).href, method,
    headers:{authorization:request.headers().authorization, 'content-type':'application/json', 'idempotency-key':`mock-${crypto.randomUUID()}`},
    postData:data === undefined ? undefined : JSON.stringify(data)});
  return {status:response.status(), body:await response.json()};
}

const PRODUCTS = {
  '4600000000015': {source:'openfoodfacts', code:'4600000000015', name:'Гречка (Мистраль)', title:'Гречка', brand:'Мистраль', calories:351, protein:12, fat:3.4, carbs:null},
};
const ANALYSIS = {foods:[
  {name:'Гречка отварная', unit:'100g', values:{calories:110, protein:4.2, fat:1.1, carbs:21.3}, amount:213.4, serving_grams:null, nutrition_source:'estimate', weight_estimated:true, grams_range:[180, 200, 250]},
  {name:'Котлета куриная', unit:'100g', values:{calories:190, protein:18, fat:11, carbs:6}, amount:null, serving_grams:null, nutrition_source:'saved', weight_estimated:false, grams_range:null},
  {name:'Йогурт', unit:'serving', values:{calories:95, protein:5, fat:2, carbs:14}, amount:1, serving_grams:125, nutrition_source:'label', weight_estimated:false, grams_range:null},
], weight_kg:82.4, comment:'На тарелке гречка и котлета, рядом стаканчик йогурта.', question:'Котлета жареная или на пару?', eaten_at:null};

/* `log` collects what the page sent; tests change `log.analysis` to steer a job. */
async function external(context, log) {
  Object.assign(log, {exports:0, searches:[], analyses:[], corrections:[], deleted:[], polls:0, analysis:{status:'ready', error:null, result:ANALYSIS}});
  await context.route('**/api/diary?*', async route => {
    if (log.ai === false) return route.fallback();
    const {status, body} = await call(route, route.request().url());
    return json(route, body.needs_timezone || status !== 200 ? body : {...body, ai:true, food_search:true}, status);
  });
  await context.route('**/api/export', route => { log.exports++; return json(route, {sent:['food', 'weight']}); });
  await context.route('**/api/food-search?*', route => {
    log.searches.push(new URL(route.request().url()).searchParams.get('q'));
    return json(route, {page:1, has_next:false, items:[PRODUCTS['4600000000015']]});
  });
  await context.route('**/api/products/*', route => {
    const item = PRODUCTS[route.request().url().split('/').pop()];
    return item ? json(route, item) : error(route, 404, 'Продукт не найден.');
  });
  await context.route(/\/api\/analysis(\/.*)?$/, route => {
    const request = route.request(), parts = new URL(request.url()).pathname.split('/').slice(3);
    if (!parts.length) { log.analyses.push(request.postDataJSON()); return json(route, {id:`job-${log.analyses.length}`}, 202); }
    if (parts[1] === 'correct') { log.corrections.push(request.postDataJSON().text); return json(route, {id:`job-${log.analyses.length}-again`}, 202); }
    if (request.method() === 'DELETE') { log.deleted.push(parts[0]); return json(route, {ok:true}); }
    log.polls++;
    return json(route, {error:null, result:null, ...log.analysis});
  });
}

function foodItem(source, id, version, name, unit, values, amount, servingGrams) {
  return {source, id, version, name, unit, values, amount, serving_grams:servingGrams ?? null, calories:values.calories * amount / (unit === 'serving' ? 1 : 100)};
}
const favoriteValues = item => Object.fromEntries(KEYS.map(key => [key, item[`${key}_per_100g`]]));

async function contract(context, log) {
  const settings = {timezone:'Europe/Moscow', timezones:['Europe/Kaliningrad', 'Europe/Moscow', 'Asia/Yekaterinburg', 'Asia/Vladivostok'], reminder:null, weekly_summary:false, ai:true, food_search:true};
  const edited = new Map(); // favorites changed or, as null, deleted here
  let body = null;
  Object.assign(log, {settings});
  await context.route('**/static/*', async route => {
    const file = path.join(STATIC, path.basename(new URL(route.request().url()).pathname));
    if (!fs.existsSync(file)) return route.continue();
    return route.fulfill({contentType:TYPES[path.extname(file)], body:fs.readFileSync(file)});
  });
  // Photos are read through blob: addresses, which the older policy forbids.
  await context.route(/^http:\/\/[^/]+\/$/, async route => {
    const response = await route.fetch(), headers = response.headers();
    headers['content-security-policy'] = headers['content-security-policy'].replace(/img-src[^;]*/, "img-src 'self' data: blob:");
    return route.fulfill({response, headers});
  });
  const favorites = async (route, query) => {
    const {body:page} = await call(route, `/api/favorites?${query}`);
    const recipes = (await call(route, '/api/recipes')).body.items;
    page.items = page.items.filter(item => edited.get(item.favorite_id) !== null).map(item => ({
      ...item, recipe_id:recipes.find(recipe => recipe.name === item.name)?.recipe_id ?? null, ...edited.get(item.favorite_id)}));
    return page;
  };
  await context.route('**/api/favorites?*', async route => json(route, await favorites(route, new URL(route.request().url()).searchParams)));
  await context.route('**/api/favorites/*', async route => {
    const request = route.request(), id = Number(request.url().split('/').pop()), data = request.postDataJSON();
    const item = (await favorites(route, '')).items.find(favorite => favorite.favorite_id === id);
    if (!item) return error(route, 404, 'Запись не найдена.');
    if (item.recipe_id) return error(route, 409, 'Это блюдо меняется через рецепт.');
    if (item.version !== data.version) return error(route, 409, 'Избранное изменилось. Откройте его заново.');
    if (request.method() === 'DELETE') { edited.set(id, null); return json(route, {ok:true}); }
    const changed = {name:data.name, unit:data.unit, serving_grams:data.serving_grams, version:crypto.randomUUID(), ...Object.fromEntries(KEYS.map(key => [`${key}_per_100g`, data[key]]))};
    edited.set(id, changed);
    return json(route, {...item, ...changed});
  });
  await context.route('**/api/foods?*', async route => {
    const query = new URL(route.request().url()).searchParams.get('q').toLowerCase();
    const recent = (await call(route, '/api/recent')).body.items;
    const items = new Map();
    for (const entry of recent) {
      const servings = entry.nutrition.servings;
      items.set(entry.name.toLowerCase(), foodItem('recent', entry.entry_id, entry.version, entry.name, entry.unit, entry.values,
        servings ?? entry.nutrition.grams, servings && entry.nutrition.grams ? entry.nutrition.grams / servings : null));
    }
    for (const item of (await favorites(route, '')).items) {
      const last = items.get(item.name.toLowerCase());
      const amount = last?.unit === item.unit ? last.amount : item.unit === 'serving' ? 1 : 100;
      items.set(item.name.toLowerCase(), foodItem(item.recipe_id ? 'recipe' : 'favorite', item.favorite_id, item.version, item.name, item.unit, favoriteValues(item), amount, item.serving_grams));
    }
    return json(route, {items:[...items.values()].filter(item => query.split(/\s+/).every(part => item.name.toLowerCase().includes(part))).slice(0, 30)});
  });
  const create = async (route, items) => {
    const entries = [];
    for (const item of items) {
      const result = await call(route, '/api/entries', 'POST', item);
      if (result.status !== 201) return {failed:result};
      entries.push(result.body);
    }
    return {entries};
  };
  await context.route('**/api/entries/batch', async route => {
    const data = route.request().postDataJSON();
    log.batch = data;
    const {entries, failed} = await create(route, data.items.map(item => ({...item, eaten_at:data.eaten_at})));
    if (failed) return json(route, failed.body, failed.status);
    const weight = data.weight_kg == null ? null : (await call(route, '/api/weights', 'POST', {weight_kg:data.weight_kg, measured_at:data.eaten_at})).body;
    return json(route, {entries, weight}, 201);
  });
  await context.route('**/api/entries/copy', async route => {
    const data = route.request().postDataJSON();
    log.copy = data;
    const diary = (await call(route, '/api/diary')).body;
    const items = [];
    for (const id of data.entry_ids) {
      const {status, body:entry} = await call(route, `/api/entries/${id}`);
      if (status !== 200) return json(route, entry, status);
      const time = new Date(entry.eaten_at_utc * 1000).toLocaleTimeString('en-GB', {timeZone:diary.timezone, hour:'2-digit', minute:'2-digit'});
      const eatenAt = `${data.day}T${time}`;
      const {servings, grams} = entry.nutrition;
      items.push({name:entry.name, unit:entry.unit, ...entry.values, eaten_at:eatenAt > diary.local_now ? diary.local_now : eatenAt,
        ...(servings == null ? {grams} : {amount:servings, serving_grams:grams == null ? null : grams / servings})});
    }
    const {entries, failed} = await create(route, items);
    return failed ? json(route, failed.body, failed.status) : json(route, {entries}, 201);
  });
  await context.route('**/api/statistics?*', async route => {
    const {status, body:result} = await call(route, route.request().url());
    if (status !== 200) return json(route, result, status);
    const goals = (await call(route, '/api/diary')).body.goals;
    const averages = Object.fromEntries(KEYS.map(key => [key, result.logged_days && result.totals[key] != null ? result.totals[key] / result.logged_days : null]));
    return json(route, {...result, averages, goals});
  });
  await context.route('**/api/weights?*', async route => {
    const url = new URL(route.request().url()), {status, body:result} = await call(route, url.href);
    if (status !== 200) return json(route, result, status);
    let trend = null;
    log.weightPeriod = url.searchParams.get('period');
    return json(route, {...result, period:Number(log.weightPeriod || 30), days:result.days.map(day => ({...day, trend:trend = trend == null ? day.weight_kg : trend + (day.weight_kg - trend) * 0.25}))});
  });
  await context.route('**/api/settings', async route => json(route, {...settings, timezone:(await call(route, '/api/diary')).body.timezone}));
  await context.route('**/api/profile', async route => {
    const data = route.request().postDataJSON();
    if ('reminder' in data) settings.reminder = data.reminder;
    else if ('weekly_summary' in data) settings.weekly_summary = data.weekly_summary;
    else if ('body' in data) body = data.body;
    else return route.continue();
    return json(route, {ok:true});
  });
  await context.route('**/api/goal-plan', async route => {
    const weight = (await call(route, '/api/weights')).body.latest?.weight_kg ?? null;
    const plan = body && weight != null ? {calories:1980, protein:131, fat:66, carbs:216, bmr:1720, tdee:2480, method:'formula',
      notes:['Дефицит около 500 ккал в день.', 'Белок: 1,6 г на килограмм веса.']} : null;
    return json(route, {body, weight_kg:weight, plan, reason:body ? weight == null ? 'Запишите вес хотя бы раз.' : null : 'Заполните данные о себе.',
      adaptive:{available:false, reason:'Чтобы считать по дневнику, нужно две недели записей и взвешиваний.', days_logged:3, weight_change_kg:null, tdee:null}});
  });
}

module.exports = {external, contract, PRODUCTS, ANALYSIS};
