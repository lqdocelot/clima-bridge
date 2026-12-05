// Test dell'orologio della bacheca (deno test --allow-env valtown/). Nessuna chiamata vera: fetch finto.
import { assert, assertEquals, assertRejects } from "jsr:@std/assert@1";
import { cron } from "./bacheca_orologio.ts";

function finto(opz: { telegram?: "ok" | "errore" | "rotto"; github?: number } = {}) {
  const chiamate: { url: string; body: any }[] = [];
  const f = ((url: string, init?: RequestInit) => {
    chiamate.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : null });
    if (String(url).includes("api.telegram.org")) {
      if (opz.telegram === "rotto") return Promise.reject(new Error("rete giù"));
      return Promise.resolve(new Response("{}", { status: opz.telegram === "errore" ? 500 : 200 }));
    }
    return Promise.resolve(new Response(null, { status: opz.github ?? 204 }));
  }) as typeof fetch;
  return { f, chiamate };
}
const tg = (c: { url: string }[]) => c.filter((x) => x.url.includes("api.telegram.org"));
const gh = (c: { url: string }[]) => c.filter((x) => x.url.includes("api.github.com"));

Deno.test("alle 7 parte la domanda con i due pulsanti, prima del dispatch", async () => {
  const { f, chiamate } = finto();
  await cron(7, f, "TOK", "111, 222", "pat");
  assertEquals(chiamate.length, 2);
  assertEquals(chiamate[0].url, "https://api.telegram.org/botTOK/sendMessage");
  assertEquals(chiamate[0].body, {
    chat_id: "111",
    text: "🏋️ Oggi ti alleni?",
    reply_markup: { inline_keyboard: [[
      { text: "Allenamento", callback_data: "D:allenamento" },
      { text: "Riposo", callback_data: "D:riposo" },
    ]] },
  });
  assert(chiamate[1].url.includes("api.github.com"));
});

Deno.test("alle 8 niente domanda, solo il dispatch", async () => {
  const { f, chiamate } = finto();
  await cron(8, f, "TOK", "111", "pat");
  assertEquals(tg(chiamate).length, 0);
  assertEquals(gh(chiamate).length, 1);
});

Deno.test("se Telegram fallisce il dispatch parte comunque", async () => {
  for (const telegram of ["errore", "rotto"] as const) {
    const { f, chiamate } = finto({ telegram });
    await cron(7, f, "TOK", "111", "pat");
    assertEquals(gh(chiamate).length, 1);
  }
});

Deno.test("senza token o senza chat id niente messaggio, dispatch sì", async () => {
  for (const [token, chats] of [["", "111"], ["TOK", ""], ["TOK", " , "]]) {
    const { f, chiamate } = finto();
    await cron(7, f, token, chats, "pat");
    assertEquals(tg(chiamate).length, 0);
    assertEquals(gh(chiamate).length, 1);
  }
});

Deno.test("se il dispatch fallisce lancia l'errore, come prima", async () => {
  const { f } = finto({ github: 500 });
  await assertRejects(() => cron(7, f, "TOK", "111", "pat"), Error, "dispatch 500");
});
