// Orologio della bacheca del frigo (cron di val.town, ogni ora al minuto 5).
// Il programmatore di GitHub Actions salta o ritarda i lanci orari: da qui si chiede
// a GitHub di rigenerare le pagine (workflow genera.yml del repo lqdocelot/bacheca-frigo).
// Alle 7 (ora italiana) manda anche su Telegram «Oggi ti alleni?» con i pulsanti Allenamento / Riposo:
// le risposte (D:allenamento, D:riposo) le gestisce il bot di main.ts, che prima delle 20 le applica a oggi.
// Env vars: GH_PAT, TELEGRAM_TOKEN, ALLOWED_CHATS (lista separata da virgole: la domanda va alla prima).
const GH_PAT = Deno.env.get("GH_PAT") || "";
const URL = "https://api.github.com/repos/lqdocelot/bacheca-frigo/actions/workflows/genera.yml/dispatches";
const ORA_DOMANDA = 7;

type Fetch = typeof fetch;

// Manda la domanda del mattino. Senza token o senza chat id: niente messaggio, solo un log.
export async function domandaAllenamento(
  ora: number,
  fetchFn: Fetch = fetch,
  token = Deno.env.get("TELEGRAM_TOKEN") || "",
  chats = Deno.env.get("ALLOWED_CHATS") || "287353790",
): Promise<void> {
  if (ora !== ORA_DOMANDA) return;
  const chat = chats.split(",").map((s) => s.trim()).find((s) => s !== "");
  if (!token || !chat) {
    console.log("bacheca: domanda allenamento non inviata (token o chat id mancanti)");
    return;
  }
  const r = await fetchFn(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: chat,
      text: "🏋️ Oggi ti alleni?",
      reply_markup: {
        inline_keyboard: [[
          { text: "Allenamento", callback_data: "D:allenamento" },
          { text: "Riposo", callback_data: "D:riposo" },
        ]],
      },
    }),
  });
  console.log("bacheca: domanda allenamento", r.status);
}

// Un errore di Telegram non deve fermare la rigenerazione.
export async function cron(
  ora: number,
  fetchFn: Fetch = fetch,
  token?: string,
  chats?: string,
  ghPat = GH_PAT,
): Promise<void> {
  try {
    await domandaAllenamento(ora, fetchFn, token, chats);
  } catch (e) {
    console.log("bacheca: domanda allenamento non riuscita:", String(e));
  }
  const r = await fetchFn(URL, {
    method: "POST",
    headers: {
      Authorization: "Bearer " + ghPat,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  console.log("bacheca: ora", ora, "dispatch", r.status);
  if (r.status >= 300) throw new Error(`dispatch ${r.status}: ${await r.text()}`);
}

export default async function () {
  // anche di notte: col tasto il Kindle si sveglia a qualsiasi ora e deve trovare la pagina del giorno giusto
  const ora = Number(
    new Intl.DateTimeFormat("it-IT", { timeZone: "Europe/Rome", hour: "2-digit", hourCycle: "h23" })
      .format(new Date()),
  );
  await cron(ora);
}
