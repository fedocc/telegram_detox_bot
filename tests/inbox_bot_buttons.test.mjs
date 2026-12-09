import assert from 'node:assert/strict';
import test from 'node:test';
import {renderBotKeyboard} from '../app/inbox/static/bot-buttons.mjs';
import {renderableMessages} from '../app/inbox/static/ui.mjs';

const document = {createElement: tag => ({
  tag, children: [], attributes: {},
  set textContent(value) { this.text = value; this.children = []; },
  get textContent() { return this.text || ''; },
  setAttribute(key, value) { this.attributes[key] = value; },
  append(...nodes) { this.children.push(...nodes); },
})};
const all = node => [node, ...node.children.flatMap(all)];
const callback = {kind: 'callback', enabled: true, text: '<Название книги>', id: 'hash', row: 0, column: 0};

test('book and format buttons preserve rows and safely render bot labels', () => {
  const card = renderBotKeyboard([[callback], ['.fb2', '.epub', '.mobi'].map(text => ({...callback, text}))],
    document, async () => ({}));
  const rows = all(card).filter(node => node.className === 'bot-button-row');
  assert.deepEqual(rows.map(row => row.children.length), [1, 3]);
  assert.equal(rows[0].children[0].textContent, '<Название книги>');
  assert.ok(!all(card).some(node => ['script', 'img', 'iframe'].includes(node.tag)));
  assert.deepEqual(renderableMessages([{id: 1, keyboard: [[callback]]}, {id: 2}]).map(item => item.id), [1]);
});

test('one pending callback disables all choices and prevents duplicate requests', async () => {
  let complete;
  const calls = [];
  const card = renderBotKeyboard([[callback, {...callback, text: 'Вторая'}]], document, item => {
    calls.push(item); return new Promise(resolve => { complete = resolve; });
  });
  const buttons = all(card).filter(node => node.tag === 'button');
  const pending = buttons[0].onclick();
  assert.ok(buttons.every(button => button.disabled));
  await buttons[1].onclick(); assert.equal(calls.length, 1);
  complete({notice: 'Готово', url: 'https://example.org/book'}); await pending;
  assert.ok(buttons.every(button => !button.disabled));
  const status = all(card).find(node => node.className === 'bot-keyboard-status');
  assert.equal(status.textContent, 'Готово');
  assert.equal(status.children[0].rel, 'noopener noreferrer');
});

test('disabled and unsupported buttons never invoke Telegram actions', async () => {
  let calls = 0;
  const card = renderBotKeyboard([[{...callback, enabled: false}, {...callback, kind: 'unsupported'},
    {kind: 'url', text: 'Опасная ссылка', url: 'javascript:alert(1)'}]], document, async () => calls++);
  for (const button of all(card).filter(node => node.tag === 'button')) {
    assert.equal(button.disabled, true); await button.onclick();
  }
  assert.equal(calls, 0);
  assert.ok(!all(card).some(node => node.tag === 'a'));
});

test('a failed callback is visible and controls recover for a retry', async () => {
  const card = renderBotKeyboard([[callback]], document, async () => { throw Error('Кнопки изменились'); });
  const button = all(card).find(node => node.tag === 'button');
  await button.onclick();
  assert.equal(button.disabled, false);
  assert.equal(all(card).find(node => node.className === 'bot-keyboard-status').textContent, 'Кнопки изменились');
});
