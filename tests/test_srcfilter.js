// Run the actual filter with a minimal DOM; layout is checked separately in Python.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const boxes = ['a', 'b'].map(value => ({value, checked: true,
  addEventListener(type, handler) { this[type] = handler; }}));
const items = [...Array(6)].map(() => ({dataset: {source: 'a'}, hidden: false}));
items.push({dataset: {source: 'b'}, hidden: true});
const badge = {};
const card = {dataset: {counts: JSON.stringify({a: 70, b: 12}), preview: '6'},
  querySelectorAll() { return items; }, querySelector() { return badge; }};
const toggle = {addEventListener(type, handler) { this[type] = handler; }};
const bar = {querySelectorAll() { return boxes; }};
const document = {body: {dataset: {region: 'journals'}},
  getElementById(id) { return ({srcbar: bar, srcToggle: toggle})[id] || null; },
  querySelectorAll(selector) { return selector === '.cat-card' ? [card] : []; }};
vm.runInNewContext(fs.readFileSync('templates/srcfilter.js', 'utf8'), {
  document, window: {}, localStorage: {getItem() { return null; }, setItem() {}}
});
assert.equal(items.filter(i => !i.hidden).length, 6);
boxes[0].checked = false;
boxes[0].change();
assert.equal(card.hidden, false);
assert.equal(badge.textContent, 12);
assert.deepEqual(items.filter(i => !i.hidden).map(i => i.dataset.source), ['b']);
boxes[1].checked = false;
boxes[1].change();
assert.equal(card.hidden, true);
assert.equal(badge.textContent, 0);
toggle.click();
assert.equal(card.hidden, false);
assert.equal(items.filter(i => !i.hidden).length, 6);
console.log('PASS: journal source filter, counts, empty card and restore');
