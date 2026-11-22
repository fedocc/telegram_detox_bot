import {safeWebUrl} from './content.mjs?v=31';

export function renderBotButtonStatus(status, result, document = globalThis.document) {
  status.textContent = result.notice || '';
  const url = safeWebUrl(result.url);
  if (url) {
    const link = document.createElement('a'); link.textContent = 'Открыть ссылку';
    link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer';
    status.append(link);
  }
}

export function renderBotKeyboard(rows, document = globalThis.document, onPress = null) {
  const node = (tag, className, text) => {
    const element = document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  };
  const keyboard = node('div', 'bot-keyboard'), controls = [];
  keyboard.setAttribute('role', 'group'); keyboard.setAttribute('aria-label', 'Кнопки бота');
  const status = node('div', 'bot-keyboard-status'); status.setAttribute('role', 'status');
  let pending = false;
  for (const items of rows) {
    const row = node('div', 'bot-button-row');
    for (const item of items) {
      const url = item.kind === 'url' ? safeWebUrl(item.url) : null;
      const button = node(url ? 'a' : 'button', 'bot-button', item.text);
      if (url) {
        button.href = url; button.target = '_blank'; button.rel = 'noopener noreferrer';
      } else {
        button.type = 'button';
        const enabled = item.kind === 'callback' && item.enabled && typeof onPress === 'function';
        button.disabled = !enabled;
        controls.push({button, enabled});
        if (!enabled) button.title = 'Эта кнопка пока доступна в Telegram.';
        button.onclick = async () => {
          if (pending || !enabled) return;
          pending = true; status.textContent = 'Ожидаю ответ бота…';
          for (const control of controls) control.button.disabled = true;
          try {
            const result = await onPress(item);
            renderBotButtonStatus(status, result, document);
          } catch (error) { status.textContent = error.message; }
          finally {
            pending = false;
            for (const control of controls) control.button.disabled = !control.enabled;
          }
        };
      }
      row.append(button);
    }
    keyboard.append(row);
  }
  keyboard.append(status);
  return keyboard;
}
