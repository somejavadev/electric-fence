import { afterEach, describe, expect, it } from "vitest";
import { setMaskIps } from "../src/mask.ts";
import type { ScoreItem, Status } from "../src/types.ts";
import "../src/views/ef-activity.ts";
import "../src/views/ef-bans.ts";
import "../src/views/ef-settings.ts";
import { ban, fakeApi, login, status } from "./helpers.ts";
import type { FakeApi } from "./helpers.ts";

type Mounted = HTMLElement & { updateComplete: Promise<unknown> };

const score = (over: Partial<ScoreItem> = {}): ScoreItem => ({
  score: 87,
  reports: 412,
  isp: "<b>Example</b> Hosting",
  tor: true,
  last_reported_at: "2026-10-23T10:00:00+00:00",
  checked_at: "2026-10-24T10:00:00+00:00",
  ...over,
});

const shadow = (el: Element | null | undefined) => el?.shadowRoot as ShadowRoot;

async function settle(el: Mounted): Promise<void> {
  for (let i = 0; i < 4; i += 1) {
    for (let j = 0; j < 8; j += 1) {
      await Promise.resolve();
    }
    await el.updateComplete;
    for (const row of shadow(el).querySelectorAll("ef-login-row")) {
      await row.updateComplete;
    }
  }
}

async function mount(tag: string, api: FakeApi): Promise<Mounted> {
  const el = document.createElement(tag) as Mounted;
  (el as unknown as { hass: unknown }).hass = api.hass;
  document.body.append(el);
  await settle(el);
  return el;
}

const tidy = (node: Node | null | undefined): string =>
  (node?.textContent ?? "").replace(/\s+/g, " ").trim();

const activity = (items = [login()]) =>
  fakeApi({ logins: { items, next_before_id: null }, users: { items: [] } });

const tags = (root: ShadowRoot): (string | undefined)[] =>
  [...root.querySelectorAll(".tag")]
    .filter((t) => t.textContent.includes("Abuse score"))
    .map((t) => `${tidy(t)} ${t.className}`);

afterEach(() => {
  document.body.replaceChildren();
  setMaskIps(false);
});

describe("address scores", () => {
  it("show on a login only when there is one, in three tones", async () => {
    const items = [87, 25, 0].map((n, i) =>
      login({ id: i + 2, score: score({ score: n }) }),
    );
    const el = await mount("ef-activity", activity([...items, login()]));
    const rows = [...shadow(el).querySelectorAll("ef-login-row")];
    expect(rows.map((r) => tags(shadow(r)))).toEqual([
      ["Abuse score 87 tag bad"],
      ["Abuse score 25 tag warn"],
      ["Abuse score 0 tag "],
      [],
    ]);
  });

  it("spell out the details as text, without the provider while masking", async () => {
    const api = activity([login({ score: score() })]);
    const details = async (): Promise<Element | null> => {
      const el = await mount("ef-activity", api);
      const row = shadow(shadow(el).querySelector("ef-login-row"));
      row.querySelector<HTMLButtonElement>("button.toggle")?.click();
      await settle(el);
      return row.querySelector(".details");
    };
    const shown = await details();
    expect(tidy(shown)).toContain(
      "AbuseIPDB 87 out of 100, 412 reports in 90 days. Tor exit node. Internet provider: <b>Example</b> Hosting. Last reported",
    );
    expect(shown?.querySelector("b")).toBeNull();
    document.body.replaceChildren();
    setMaskIps(true);
    const masked = tidy(await details());
    expect(masked).toContain("87 out of 100");
    expect(masked).not.toContain("Hosting");
  });

  it("leave out what AbuseIPDB didn't say", async () => {
    const bare = score({
      reports: 1,
      isp: null,
      tor: false,
      last_reported_at: null,
    });
    const api = activity([login({ score: bare })]);
    const el = await mount("ef-activity", api);
    const row = shadow(shadow(el).querySelector("ef-login-row"));
    row.querySelector<HTMLButtonElement>("button.toggle")?.click();
    await settle(el);
    expect(tidy(row.querySelector(".details"))).toMatch(
      /87 out of 100, 1 report in 90 days\. Checked [^.]+\./,
    );
  });

  it("reach rows already shown when an answer comes in", async () => {
    const other = login({ id: 2, ip: "203.0.113.8" });
    const api = activity([login(), other]);
    const el = await mount("ef-activity", api);
    const ts = new Date().toISOString(); // within the shown range
    api.push({ type: "login", item: login({ id: null, ts }) });
    api.push({ type: "score", ip: "203.0.113.7", score: score() });
    await settle(el);
    const rows = [...shadow(el).querySelectorAll("ef-login-row")];
    expect(rows.map((r) => tags(shadow(r)).length)).toEqual([1, 1, 0]);
    expect(api.of("logins")).toHaveLength(1);
  });

  it("show on a ban and in its dialog", async () => {
    const items = [ban({ score: score() }), ban({ ip: "203.0.113.8" })];
    const el = await mount(
      "ef-bans",
      fakeApi({
        bans: { available: true, reason: null, items, next_before_id: null },
      }),
    );
    const rows = [
      ...shadow(el).querySelectorAll<HTMLButtonElement>("button.ban"),
    ];
    expect(rows.map((r) => tidy(r).includes("Abuse score 87"))).toEqual([
      true,
      false,
    ]);
    rows[0]?.click();
    await settle(el);
    expect(tidy(shadow(el).querySelector(".facts"))).toContain(
      "AbuseIPDB 87 out of 100",
    );
  });

  const settings = async (s: Status): Promise<string> =>
    tidy(shadow(await mount("ef-settings", fakeApi({ status: s }))));

  it("are off in the settings by default", async () => {
    const text = await settings(status());
    expect(text).toContain("Look up at AbuseIPDB Off");
    expect(text).toContain("Failed login from a reported address Off");
  });

  it("show how the lookups are doing", async () => {
    const s = status();
    s.settings.notify_reported_address = true;
    s.scores = {
      state: "daily_limit",
      used_today: 200,
      queued: 3,
      paused_until: "2026-10-25T00:00:00+00:00",
      last_error: null,
    };
    let text = await settings(s);
    expect(text).toContain("State Daily limit reached");
    expect(text).toContain("Looked up today 200 of 200 Queued 3 Tries again");
    expect(text).toContain("From a score of 75");
    for (const [state, label] of [
      ["ok", "Working"],
      ["key_refused", "API key refused"],
      ["failing", "Failing"],
    ] as const) {
      document.body.replaceChildren();
      s.scores = { ...s.scores, state, paused_until: null, last_error: "X" };
      text = await settings(s);
      expect(text).toContain(`State ${label}`);
      expect(text).not.toContain("Tries again");
    }
  });
});
