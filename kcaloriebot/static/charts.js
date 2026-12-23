"use strict";
/* Small SVG charts. The drawing itself is hidden from assistive technology: the
   chart is a slider over its days that reads the selected day aloud, and every
   chart comes with the same numbers as a list. */
function svg(tag, attributes = {}, text = "") {
  const item = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) item.setAttribute(name, value);
  if (text) item.textContent = text;
  return item;
}
/* Round steps, three or four of them, covering the range. */
function ticks(from, to) {
  const rough = (to - from) / 3;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map(factor => factor * power).find(value => value >= rough);
  const result = [];
  for (let value = Math.ceil(from / step - 1e-9) * step; value <= to + step * 1e-6; value += step) result.push(Number(value.toFixed(6)));
  return result;
}
const CHART = {height: 190, top: 14, bottom: 24, right: 40};
function chartFrame(width) {
  return {width, left: 2, right: width - CHART.right, top: CHART.top, bottom: CHART.height - CHART.bottom};
}
/* The shared shell: pointer and keyboard select a point; `draw` paints it all,
   `onSelect` updates the readout, `onOpen` runs on a second tap or Enter. */
function chart(host, {label, count, selected, position, describe, draw, onSelect, onOpen = null}) {
  let current = selected, frame, before = -1;
  const box = node("div", "", "chart");
  box.tabIndex = 0;
  box.setAttribute("role", "slider");
  box.setAttribute("aria-label", label);
  box.setAttribute("aria-valuemin", "1");
  box.setAttribute("aria-valuemax", String(count));
  function paint() {
    frame = chartFrame(box.clientWidth);
    const picture = svg("svg", {width: frame.width, height: CHART.height, viewBox: `0 0 ${frame.width} ${CHART.height}`, "aria-hidden": "true"});
    draw(picture, frame, current);
    box.replaceChildren(picture);
    box.setAttribute("aria-valuenow", String(current + 1));
    box.setAttribute("aria-valuetext", describe(current));
  }
  function select(index) {
    if (index === current || index < 0 || index >= count) return;
    current = index;
    paint();
    onSelect(index);
  }
  function nearest(event) {
    const x = event.clientX - box.getBoundingClientRect().left;
    let best = 0;
    for (let index = 1; index < count; index++) if (Math.abs(position(index, frame) - x) < Math.abs(position(best, frame) - x)) best = index;
    return best;
  }
  box.addEventListener("pointerdown", event => { before = current; select(nearest(event)); });
  box.addEventListener("pointermove", event => { if (event.pointerType === "mouse" || event.buttons) select(nearest(event)); });
  box.addEventListener("click", () => { if (onOpen && before === current) onOpen(current); });
  box.addEventListener("keydown", event => {
    const step = {ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1}[event.key];
    if (step) select(current + step);
    else if (event.key === "Home") select(0);
    else if (event.key === "End") select(count - 1);
    else if (event.key === "Enter" && onOpen) onOpen(current);
    else return;
    event.preventDefault();
  });
  host.append(box);
  paint();
  onSelect(current);
  // The drawing uses real pixels, so that text keeps its size: redraw on resize.
  let width = box.clientWidth;
  new ResizeObserver(() => {
    if (!box.clientWidth || box.clientWidth === width) return;
    width = box.clientWidth;
    paint();
  }).observe(box);
}
function drawGrid(picture, frame, values, y, format) {
  for (const value of values) {
    picture.append(svg("line", {x1: frame.left, x2: frame.right, y1: y(value), y2: y(value), class: "grid"}),
      svg("text", {x: frame.right + 6, y: y(value) + 4, class: "axis"}, format(value)));
  }
}
/* A column with only its top corners rounded; it always stands on the baseline. */
function column(x, width, top, bottom) {
  const radius = Math.min(4, width / 2, bottom - top);
  return `M${x} ${bottom}V${top + radius}Q${x} ${top} ${x + radius} ${top}H${x + width - radius}Q${x + width} ${top} ${x + width} ${top + radius}V${bottom}Z`;
}
/* Energy per day. A day without records is a hollow dot, a logged day of 0 kcal
   a flat line: missing data must not look like a fast. */
function columnChart(host, {days, goal, selected, label, describe, onSelect, onOpen}) {
  const highest = Math.max(1, goal || 0, ...days.map(day => day.calories || 0));
  const scale = ticks(0, highest * 1.08);
  const top = Math.max(highest * 1.08, scale.at(-1));
  const slot = (frame) => (frame.right - frame.left) / days.length;
  const position = (index, frame) => frame.left + slot(frame) * (index + 0.5);
  chart(host, {label, count: days.length, selected, position, describe, onSelect, onOpen, draw(picture, frame, current) {
    const y = (value) => frame.bottom - value / top * (frame.bottom - frame.top);
    drawGrid(picture, frame, scale, y, whole);
    const width = Math.min(26, Math.max(3, slot(frame) - (days.length > 14 ? 2 : 10)));
    days.forEach((day, index) => {
      const x = position(index, frame);
      const active = index === current;
      if (active) picture.append(svg("rect", {x: x - slot(frame) / 2, width: slot(frame), y: frame.top - 6, height: frame.bottom - frame.top + 6, rx: 6, class: "picked"}));
      if (day.calories == null) picture.append(svg("circle", {cx: x, cy: frame.bottom - 6, r: Math.min(3, width / 2), class: "no-data"}));
      else if (!day.calories) picture.append(svg("line", {x1: x - width / 2, x2: x + width / 2, y1: frame.bottom - 1, y2: frame.bottom - 1, class: "zero"}));
      else picture.append(svg("path", {d: column(x - width / 2, width, Math.min(frame.bottom - 2, y(day.calories)), frame.bottom), class: `bar${goal && day.calories > goal ? " over" : ""}${active ? " active" : ""}`}));
      const number = Number(day.day.slice(8));
      const text = days.length <= 7 ? inUtc(day.day, {weekday: "short"}) : number === 1 || number % 5 === 0 ? String(number) : "";
      if (text) picture.append(svg("text", {x, y: CHART.height - 6, "text-anchor": "middle", class: active ? "axis strong" : "axis"}, text));
    });
    if (goal) picture.append(svg("line", {x1: frame.left, x2: frame.right, y1: y(goal), y2: y(goal), class: "goal"}));
  }});
}
/* Bars from zero make 80 and 79.2 kg look the same. Scale them to the days
   shown, with room around the extremes (at least ±0.5 kg, so a single or flat
   series sits mid-scale instead of filling or emptying the chart). */
function weightScale(values) {
  const low = Math.min(...values), high = Math.max(...values);
  const pad = Math.max(0.5, (high - low) * 0.2);
  return {from: Math.max(0, Math.floor((low - pad) * 10) / 10), to: Math.ceil((high + pad) * 10) / 10};
}
/* Daily weight as dots and its smoothed trend as a line, on a true time axis:
   a week without the scales is a gap, not one step. */
function weightChart(host, {days, selected, label, describe, onSelect}) {
  const values = days.flatMap(day => day.trend == null ? [day.weight_kg] : [day.weight_kg, day.trend]);
  const scale = weightScale(values);
  const time = (day) => Date.parse(`${day}T12:00:00Z`) / 86400000;
  const first = time(days[0].day), span = Math.max(1, time(days.at(-1).day) - first);
  const inset = 6;
  const position = (index, frame) => days.length === 1 ? (frame.left + frame.right) / 2
    : frame.left + inset + (time(days[index].day) - first) / span * (frame.right - frame.left - 2 * inset);
  chart(host, {label, count: days.length, selected, position, describe, onSelect, draw(picture, frame, current) {
    const y = (value) => frame.bottom - (value - scale.from) / (scale.to - scale.from) * (frame.bottom - frame.top);
    drawGrid(picture, frame, ticks(scale.from, scale.to), y, fmt);
    const x = position(current, frame);
    picture.append(svg("line", {x1: x, x2: x, y1: frame.top - 6, y2: frame.bottom, class: "crosshair"}));
    const radius = days.length > 60 ? 2.5 : 4;
    days.forEach((day, index) => picture.append(svg("circle", {cx: position(index, frame), cy: y(day.weight_kg), r: radius, class: "dot-mark"})));
    const trend = days.map((day, index) => day.trend == null ? null : `${position(index, frame)} ${y(day.trend)}`).filter(Boolean);
    if (trend.length > 1) picture.append(svg("path", {d: `M${trend.join("L")}`, class: "line"}));
    picture.append(svg("circle", {cx: x, cy: y(days[current].weight_kg), r: 5, class: "dot-mark active"}));
    const marks = days.length === 1 ? [0] : [0, days.length - 1];
    marks.forEach((index, order) => picture.append(svg("text", {x: days.length === 1 ? position(0, frame) : order ? frame.right : frame.left, y: CHART.height - 6,
      "text-anchor": days.length === 1 ? "middle" : order ? "end" : "start", class: "axis"}, prettyDay(days[index].day))));
  }});
}
