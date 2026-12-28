/**
 * Ultron WhatsApp Baileys Bridge
 *
 * JSON-line protocol on stdio (UTF-8). Nothing else may be written to stdout.
 *
 * Input commands (stdin):
 *   {"type":"send","jid":"<jid>","text":"<message>","ref":"<optional id>"}
 *   {"type":"lookup","number":"<digits>","ref":"<id>"}
 *   {"type":"logout"}
 *   {"type":"disconnect"}
 *
 * Output events (stdout):
 *   {"type":"message","jid","sender","text","message_id","name","ts","group","live"}
 *   {"type":"own_message","jid","text","message_id","ts","live"}   you, from another device
 *   {"type":"contacts","contacts":[{"jid","name","notify"}]}       people and groups
 *   {"type":"read","jid"} | {"type":"read","message_id"}           read on another device
 *   {"type":"sent","ref","ok","message_id"|"error"}
 *   {"type":"lookup","ref","jid"}                                  jid "" = not on WhatsApp
 *   {"type":"status","status":"connected"|"disconnected","me"}
 *   {"type":"qr","data":"<qr-string>","rows":["1011…"]}
 *   {"type":"logged_out"}
 *   {"type":"warning","message":"<description>"}                   the link still works
 *   {"type":"error","message":"<description>"}                     it doesn't
 */

import makeWASocket, {
  DisconnectReason,
  extractMessageContent,
  fetchLatestWaWebVersion,
  isJidGroup,
  isLidUser,
  jidNormalizedUser,
  useMultiFileAuthState,
  WAMessage,
  WASocket,
} from "@whiskeysockets/baileys";
import * as readline from "readline";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// libsignal prints whole session records, private keys included, with console.*.
// stdout is the protocol, so nothing but emit() may write there.
for (const level of ["log", "info", "warn", "error", "debug"] as const) {
  console[level] = () => undefined;
}

const silent: any = { level: "silent", child: () => silent };
for (const level of ["trace", "debug", "info", "warn", "error", "fatal"]) {
  silent[level] = () => undefined;
}

function emit(event: Record<string, unknown>): void {
  process.stdout.write(JSON.stringify(event) + "\n");
}

function parseArgs(): { authDir: string } {
  const args = process.argv.slice(2);
  let authDir = "./auth";
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--auth-dir" && i + 1 < args.length) {
      authDir = args[i + 1];
      break;
    }
  }
  return { authDir };
}

/** The QR as rows of 0/1, so the HUD can draw it without a QR library. */
function qrRows(data: string): string[] {
  try {
    const QRCode = require("qrcode-terminal/vendor/QRCode");
    const level = require("qrcode-terminal/vendor/QRCode/QRErrorCorrectLevel");
    const code = new QRCode(-1, level.L);
    code.addData(data);
    code.make();
    return code.modules.map((row: boolean[]) =>
      row.map((on) => (on ? "1" : "0")).join("")
    );
  } catch {
    return [];
  }
}

const KINDS: Record<string, string> = {
  imageMessage: "photo",
  videoMessage: "video",
  audioMessage: "voice message",
  documentMessage: "document",
  stickerMessage: "sticker",
  contactMessage: "contact card",
  locationMessage: "location",
  liveLocationMessage: "live location",
};

/** What a person would read in the chat, or "" for protocol messages. */
function textOf(msg: WAMessage): string {
  const content: any = extractMessageContent(msg.message);
  if (!content) return "";
  const plain = content.conversation || content.extendedTextMessage?.text;
  if (plain) return plain;
  for (const [key, label] of Object.entries(KINDS)) {
    if (content[key]) {
      const caption = content[key].caption || content[key].fileName || "";
      return caption ? `[${label}] ${caption}` : `[${label}]`;
    }
  }
  return "";
}

const skipped = (jid: string) =>
  !jid || jid.endsWith("@broadcast") || jid.endsWith("@newsletter");

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

async function main(): Promise<void> {
  const { authDir } = parseArgs();
  const { state, saveCreds } = await useMultiFileAuthState(authDir);
  // An outdated web version is refused; this falls back to the bundled one offline.
  const { version } = await fetchLatestWaWebVersion({
    signal: AbortSignal.timeout(8000),
  });

  let sock: WASocket | null = null;
  let closing = false;
  let failures = 0;

  /** One id per person: WhatsApp now mixes phone-number ids with private "lid" ids. */
  async function person(jid?: string | null, alt?: string | null): Promise<string> {
    if (!jid) return "";
    if (!isLidUser(jid)) return isJidGroup(jid) ? jid : jidNormalizedUser(jid);
    if (alt && !isLidUser(alt)) return jidNormalizedUser(alt);
    const known = await sock?.signalRepository?.lidMapping
      ?.getPNForLID(jid)
      .catch(() => null);
    return jidNormalizedUser(known || jid);
  }

  async function emitMessage(msg: WAMessage, live: boolean): Promise<void> {
    const key = msg.key;
    if (!msg.message || skipped(key.remoteJid || "")) return;
    const text = textOf(msg);
    if (!text) return;
    const group = !!isJidGroup(key.remoteJid || "");
    const jid = await person(key.remoteJid, key.remoteJidAlt);
    const common = {
      jid,
      text,
      message_id: key.id || "",
      ts: Number(msg.messageTimestamp || 0),
      live,
    };
    if (key.fromMe) {
      emit({ type: "own_message", ...common });
      return;
    }
    emit({
      type: "message",
      ...common,
      sender: group ? await person(key.participant, key.participantAlt) : jid,
      name: msg.pushName || "",
      group,
    });
  }

  async function emitContacts(list: any[]): Promise<void> {
    const contacts = [];
    for (const c of list) {
      const name = c.name || c.subject || c.verifiedName || "";
      if (skipped(c.id || "") || (!name && !c.notify)) continue;
      contacts.push({
        jid: await person(c.id, c.phoneNumber),
        name,
        notify: c.notify || "",
      });
    }
    if (contacts.length) emit({ type: "contacts", contacts });
  }

  const guarded =
    <T>(fn: (arg: T) => Promise<void>) =>
    (arg: T) =>
      void fn(arg).catch((err) =>
        emit({ type: "warning", message: `Event failed: ${err?.message}` })
      );

  function startSocket(): void {
    sock = makeWASocket({
      auth: state,
      version,
      logger: silent,
      // Staying "online" would silence notifications on the user's phone.
      markOnlineOnConnect: false,
      syncFullHistory: false,
    });
    const current = sock;

    current.ev.on("creds.update", saveCreds);

    current.ev.on("connection.update", (update) => {
      const { connection, lastDisconnect, qr } = update;
      if (qr) emit({ type: "qr", data: qr, rows: qrRows(qr) });

      if (connection === "open") {
        failures = 0;
        emit({
          type: "status",
          status: "connected",
          me: jidNormalizedUser(current.user?.id || ""),
        });
        // Group names are not part of the contact sync.
        current
          .groupFetchAllParticipating()
          .then((groups) => emitContacts(Object.values(groups)))
          .catch(() => undefined);
      } else if (connection === "close") {
        emit({ type: "status", status: "disconnected" });
        if (closing) return;
        // Baileys has no DisconnectReason.unknown; a missing code means a
        // transient failure and falls through to the reconnect branch.
        const code: number | undefined = (lastDisconnect?.error as any)?.output
          ?.statusCode;
        if (code === DisconnectReason.loggedOut) {
          emit({ type: "error", message: "Logged out from WhatsApp" });
          emit({ type: "logged_out" });
          process.exit(0);
        }
        if (code === DisconnectReason.connectionReplaced) {
          emit({ type: "error", message: "Another program took over this link" });
          process.exit(0);
        }
        // WhatsApp always asks for one restart right after the QR code is scanned.
        const wait =
          code === DisconnectReason.restartRequired
            ? 0
            : Math.min(30_000, 1000 * 2 ** failures++);
        setTimeout(startSocket, wait);
      }
    });

    current.ev.on(
      "messages.upsert",
      guarded(async (m) => {
        for (const msg of m.messages) await emitMessage(msg, m.type === "notify");
      })
    );
    current.ev.on(
      "messaging-history.set",
      guarded(async (h) => {
        await emitContacts([...h.contacts, ...h.chats]);
        for (const msg of h.messages) await emitMessage(msg, false);
      })
    );
    current.ev.on("contacts.upsert", guarded(emitContacts));
    current.ev.on("contacts.update", guarded(emitContacts));
    current.ev.on("groups.upsert", guarded(emitContacts));
    current.ev.on("groups.update", guarded(emitContacts));
    current.ev.on(
      "chats.update",
      guarded(async (chats) => {
        for (const c of chats) {
          if (c.unreadCount === 0 && c.id) {
            emit({ type: "read", jid: await person(c.id) });
          }
        }
      })
    );
    current.ev.on("messages.update", (updates) => {
      for (const u of updates) {
        // 4 = READ. On someone else's message: you read it on another device.
        if (!u.key.fromMe && Number(u.update.status || 0) >= 4) {
          emit({ type: "read", message_id: u.key.id || "" });
        }
      }
    });
  }

  startSocket();

  // -----------------------------------------------------------------------
  // Stdin command processing
  // -----------------------------------------------------------------------

  const stop = () => {
    closing = true;
    sock?.end(undefined);
    process.exit(0);
  };

  const rl = readline.createInterface({ input: process.stdin });

  rl.on("line", async (line: string) => {
    let cmd: Record<string, any>;
    try {
      cmd = JSON.parse(line);
    } catch {
      emit({ type: "error", message: "Invalid JSON on stdin" });
      return;
    }
    const ref = cmd.ref || "";

    if (cmd.type === "send") {
      try {
        if (!sock) throw new Error("not connected");
        const sent = await sock.sendMessage(cmd.jid, { text: cmd.text });
        emit({ type: "sent", ref, ok: true, message_id: sent?.key?.id || "" });
      } catch (err: any) {
        emit({ type: "sent", ref, ok: false, error: String(err?.message) });
        // Callers without a ref only hear about failures this way.
        if (!ref) emit({ type: "warning", message: `Send failed: ${err?.message}` });
      }
    } else if (cmd.type === "lookup") {
      let jid = "";
      try {
        const [hit] = (await sock?.onWhatsApp(String(cmd.number))) || [];
        if (hit?.exists) jid = await person(hit.jid);
      } catch {
        // treated as not found
      }
      emit({ type: "lookup", ref, jid });
    } else if (cmd.type === "logout") {
      closing = true;
      await sock?.logout().catch(() => undefined);
      emit({ type: "logged_out" });
      process.exit(0);
    } else if (cmd.type === "disconnect") {
      emit({ type: "status", status: "disconnected" });
      stop();
    }
  });

  rl.on("close", stop);
}

main().catch((err) => {
  emit({ type: "error", message: `Fatal: ${err.message}` });
  process.exit(1);
});
