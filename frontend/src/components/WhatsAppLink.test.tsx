import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it } from 'vitest';
import { WhatsAppView, type WhatsAppState } from './WhatsAppLink';

const html = (now: WhatsAppState | null, asking = false) =>
  renderToStaticMarkup(<WhatsAppView now={now} asking={asking} onAsk={() => {}} onCall={() => {}} />);

it('offers to link only when there is nothing linked or on its way', () => {
  expect(html({ state: 'off', linked: false, error: '' })).toContain('Link WhatsApp');
  expect(html({ state: 'scan', linked: false, error: '' })).not.toContain('<button');
  expect(html({ state: 'connected', linked: true, error: '' })).not.toContain('>Link WhatsApp');
});

it('asks before unlinking, because it deletes the chats kept here', () => {
  const linked: WhatsAppState = { state: 'connected', linked: true, error: '' };
  expect(html(linked)).not.toContain('delete the chats');
  expect(html(linked, true)).toContain('Yes, unlink and delete the chats');
  expect(html(linked, true)).toContain('Keep it');
});

it('says what went wrong, and lets you try again', () => {
  const failed = html({ state: 'error', linked: false, error: 'Nobody scanned the code' });
  expect(failed).toContain('Nobody scanned the code');
  expect(failed).toContain('Link WhatsApp');
  expect(html(null)).toContain('isn’t answering');
});
