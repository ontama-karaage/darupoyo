import test from 'node:test';
import assert from 'node:assert/strict';
import { TALK, talkKey, pickLine } from '../src/gal-talk.js';
import { GAL_IDS } from '../src/data.js';

test('every gal has lines for every place', () => {
  const keys = ['meal_eating', 'meal_finished', 'garbage', 'dryer', 'laundry', 'room'];
  for (const gal of GAL_IDS) for (const key of keys) assert.ok(TALK[gal][key].length >= 2, gal + ' ' + key);
});

test('lines follow the chore, the meal phase, and the room', () => {
  assert.equal(talkKey({ chore: 'meal', phase: 'eating' }), 'meal_eating');
  assert.equal(talkKey({ chore: 'meal', phase: 'finished' }), 'meal_finished');
  assert.equal(talkKey({ chore: 'dryer', phase: 'done' }), 'dryer');
  assert.equal(talkKey({ chore: 'laundry', phase: 'done' }, true), 'room');
});

test('the same line never comes twice in a row', () => {
  const first = pickLine('heisei', 'dryer', undefined, () => 0);
  for (let i = 0; i < 10; i++) assert.notEqual(pickLine('heisei', 'dryer', first, Math.random), first);
  assert.equal(pickLine('nobody', 'room', undefined, () => 0), TALK.reiwa.room[0]);
});
