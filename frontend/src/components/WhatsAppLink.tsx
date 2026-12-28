import { useCallback, useEffect, useState } from 'react';
import { authHeaders } from '../lib/api';

export type WhatsAppState = { state: 'connected' | 'scan' | 'starting' | 'error' | 'off'; linked: boolean; error: string };

const SAYS: Record<WhatsAppState['state'], string> = {
  connected: 'Linked. Ask “any new WhatsApp messages?”',
  scan: 'Scan the code on the page that opened: WhatsApp on your phone, Settings, Linked devices, Link a device.',
  starting: 'Connecting. The first time takes a minute.',
  error: '',
  off: 'Not linked. Ultron can read you new messages, and send one after your yes.',
};

/** On the PC: link WhatsApp, see how it is doing, unlink it. The code itself is on a page the PC opens. */
export function WhatsAppLink() {
  const [now, setNow] = useState<WhatsAppState | null>(null);
  const [asking, setAsking] = useState(false);

  const call = useCallback(async (method: 'GET' | 'POST' | 'DELETE') => {
    try {
      const r = await fetch('/v1/ultron/whatsapp', { method, headers: authHeaders() });
      if (r.ok) setNow(await r.json());
    } catch {
      setNow(null); // Ultron's server is off or restarting
    }
  }, []);

  useEffect(() => {
    void call('GET');
    const timer = setInterval(() => void call('GET'), 3000);
    return () => clearInterval(timer);
  }, [call]);

  return <WhatsAppView now={now} asking={asking} onAsk={setAsking} onCall={(m) => void call(m)} />;
}

export function WhatsAppView({ now, asking, onAsk, onCall }: {
  now: WhatsAppState | null;
  asking: boolean;
  onAsk: (on: boolean) => void;
  onCall: (method: 'POST' | 'DELETE') => void;
}) {
  if (!now) return <p className="jv-hint">Ultron’s server isn’t answering.</p>;
  const busy = now.state === 'scan' || now.state === 'starting';
  return (
    <>
      <p className="jv-hint" role="status">
        {now.state === 'off' && now.linked ? 'Linked, but not connected right now.' : now.error || SAYS[now.state]}
      </p>
      {!now.linked && !busy && <button className="jv-reset" onClick={() => onCall('POST')}>Link WhatsApp</button>}
      {now.linked && !asking && <button className="jv-reset" onClick={() => onAsk(true)}>Unlink WhatsApp</button>}
      {now.linked && asking && (
        <>
          <button className="jv-reset" onClick={() => (onAsk(false), onCall('DELETE'))}>Yes, unlink and delete the chats on this PC</button>
          <button className="jv-reset" onClick={() => onAsk(false)}>Keep it</button>
        </>
      )}
      <p className="jv-hint">
        It uses WhatsApp’s linked devices, not an official app connection, and WhatsApp can restrict accounts that
        automate it. Messages you ask about go to the AI you chose.
      </p>
    </>
  );
}
