/** An open page notices that a newer dashboard was built and reloads itself, but never while somebody drives or types. */
export const busy = { driving: false };

const script = (html: string) => html.match(/assets\/index-[\w-]+\.js/)?.[0];
const EVERY_MS = 20_000;

async function check(mine: string) {
  try {
    const r = await fetch(`${import.meta.env.BASE_URL}index.html`, { cache: "no-store" });
    const newest = r.ok ? script(await r.text()) : undefined;
    if (!newest || newest === mine) return;
    const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName ?? "");
    // once per version: should the browser still hand out the old page, it must not reload for ever
    if (busy.driving || typing || sessionStorage.getItem("lms_updated_to") === newest) return;
    sessionStorage.setItem("lms_updated_to", newest);
    window.location.reload();
  } catch {
    /* server away or no session storage: look again later */
  }
}

export function keepUpToDate() {
  const mine = [...document.scripts].map((s) => script(s.src)).find(Boolean);
  if (mine) window.setInterval(() => check(mine), EVERY_MS); // none with the development server
}
