/**
 * The hosted roster's parser and loader (kit/app-switcher.hosted.ts), without
 * a browser: the v1 contract, the same-site link rule, the URL rule, and the
 * loader's throttle and keep-the-last-good-roster behaviour, and how
 * attachHostedRoster latches a roster before an opening (on a stand-in switcher).
 *
 *   deno test --allow-all --no-check --config deno.json tento-brand-core-js/kit/app-switcher.hosted.deno.test.ts
 */

import { assert, assertEquals, assertThrows } from "jsr:@std/assert";

import {
  attachHostedRoster,
  HostedRosterLoader,
  hostedRosterSite,
  hostedRosterUrl,
  parseHostedRoster,
} from "./app-switcher.hosted.ts";

const URL_ = new URL("https://ui.example.com/app-switcher/v1/manifest.json");
/** The roster's links span example.com, so the host names it as the site. */
const SITE = "example.com";
const TILE = `tiles/${"a".repeat(64)}.png`;
const ROSTER = {
  schema: 1,
  revision: "r1",
  label: "Switch app",
  apps: [
    { id: "one", name: "One", href: "https://one.example.com", icon: TILE },
    { id: "two", name: "Two", href: "https://example.com/two", icon: TILE },
  ],
  footer: { label: "Studio", href: "https://studio.example.com/", detail: "studio.example.com" },
};
const text = (value: unknown): string => JSON.stringify(value);

Deno.test("a v1 roster parses, links normalized", () => {
  const roster = parseHostedRoster(text(ROSTER), URL_, SITE);
  assertEquals(roster.revision, "r1");
  assertEquals(roster.apps.map((a) => a.href), ["https://one.example.com/", "https://example.com/two"]);
  assertEquals(roster.footer?.detail, "studio.example.com");
  assertEquals(parseHostedRoster(text({ ...ROSTER, footer: undefined }), URL_, SITE).footer, undefined);
});

Deno.test("links must stay on the roster's site", () => {
  const off = (href: string) => text({ ...ROSTER, apps: [{ ...ROSTER.apps[0], href }] });
  for (const href of ["https://evil.test", "https://example.com.evil.test", "http://one.example.com", "https://a@example.com"]) {
    assertThrows(() => parseHostedRoster(off(href), URL_, SITE), Error);
  }
  assertThrows(() => parseHostedRoster(text({ ...ROSTER, footer: { ...ROSTER.footer, href: "https://evil.test/" } }), URL_, SITE), Error);
  // Without a named site, links must stay on the manifest's own host.
  assertThrows(() => parseHostedRoster(text(ROSTER), URL_), Error, "manifest's site");
  const own = { ...ROSTER, apps: [{ ...ROSTER.apps[0], href: "https://ui.example.com/one" }], footer: undefined };
  assertEquals(parseHostedRoster(text(own), URL_).apps[0].href, "https://ui.example.com/one");
});

Deno.test("the site is the manifest's host or a named parent domain, never a guess", () => {
  assertEquals(hostedRosterSite(URL_), "ui.example.com");
  assertEquals(hostedRosterSite(URL_, "example.com"), "example.com");
  assertEquals(hostedRosterSite(URL_, "ui.example.com"), "ui.example.com");
  // A public suffix is never derived: a manifest on example.co.uk keeps links on example.co.uk.
  assertEquals(hostedRosterSite(new URL("https://example.co.uk/m.json")), "example.co.uk");
  for (const site of ["evil.test", "ample.com", "com", "Example.com", "example.com.", ".example.com", "ui.example.com.evil"]) {
    assertThrows(() => hostedRosterSite(URL_, site), Error, "parent domain");
  }
  assertThrows(() => new HostedRosterLoader(URL_.href, { site: "evil.test" }), Error, "parent domain");
  // An IP address has no parent site; a trailing-dot host names a trailing-dot parent.
  assertThrows(() => hostedRosterSite(new URL("https://192.0.2.1/m.json"), "2.1"), Error, "parent domain");
  assertThrows(() => hostedRosterSite(new URL("https://192.0.2.1/m.json"), "0.2.1"), Error, "parent domain");
  assertEquals(hostedRosterSite(new URL("https://ui.example.com./m.json"), "example.com."), "example.com.");
});

Deno.test("the contract rejects unknown fields, bad tiles, ids, revisions and sizes", () => {
  const bad = [
    { ...ROSTER, schema: 2 },
    { ...ROSTER, revision: "Bad Rev" },
    { ...ROSTER, extra: true },
    { ...ROSTER, apps: [] },
    { ...ROSTER, apps: Array.from({ length: 25 }, (_, i) => ({ ...ROSTER.apps[0], id: `a${i}` })) },
    { ...ROSTER, apps: [ROSTER.apps[0], ROSTER.apps[0]] },
    { ...ROSTER, apps: [{ ...ROSTER.apps[0], icon: "tiles/x.png" }] },
    { ...ROSTER, apps: [{ ...ROSTER.apps[0], icon: `../${TILE}` }] },
    { ...ROSTER, apps: [{ ...ROSTER.apps[0], name: " padded" }] },
    { ...ROSTER, apps: [{ ...ROSTER.apps[0], color: "red" }] },
  ];
  for (const value of bad) assertThrows(() => parseHostedRoster(text(value), URL_, SITE), Error);
  assertThrows(() => parseHostedRoster(" ".repeat(33 * 1024), URL_, SITE), Error, "byte limit");
  // The parser applies the loader's URL rule too.
  assertThrows(() => parseHostedRoster(text(ROSTER), new URL("http://ui.example.com/m.json"), SITE), Error, "HTTPS");
});

Deno.test("the manifest URL must be plain HTTPS", () => {
  assertEquals(hostedRosterUrl("https://ui.example.com/m.json").href, "https://ui.example.com/m.json");
  for (const value of ["http://ui.example.com/m.json", "https://u:p@ui.example.com/m.json", "https://ui.example.com:8443/m.json", "https://ui.example.com/m.json#x", "/m.json"]) {
    assertThrows(() => hostedRosterUrl(value), Error);
  }
});

function response(body: string, init: ResponseInit = {}): Response {
  return new Response(body, { status: 200, headers: { "Content-Type": "application/json" }, ...init });
}

Deno.test("the loader adopts a valid roster, keeps it through failures and throttles to once a minute", async () => {
  let clock = 0;
  const replies: (() => Response)[] = [
    () => response(text(ROSTER)),
    () => response("not json"),
    () => response(text({ ...ROSTER, revision: "r2" }), { headers: { "Content-Type": "text/html" } }),
    () => {
      throw new TypeError("offline");
    },
  ];
  const seen: RequestInit[] = [];
  const loader = new HostedRosterLoader(URL_.href, {
    site: SITE,
    request: (_url, init) => {
      seen.push(init ?? {});
      return Promise.resolve().then(() => replies.shift()!());
    },
    now: () => clock,
  });
  await loader.refresh();
  assertEquals(loader.latest?.revision, "r1");
  assertEquals(seen[0].credentials, "omit");
  assertEquals(seen[0].redirect, "error");
  await loader.refresh();
  assertEquals(seen.length, 1, "a second refresh within a minute does not fetch");
  for (let i = 0; i < 3; i++) {
    clock += 60_000;
    await loader.refresh();
    assertEquals(loader.latest?.revision, "r1", "a failed fetch keeps the last good roster");
  }
  assertEquals(seen.length, 4);
});

Deno.test("the loader refuses a bad URL at construction", () => {
  assertThrows(() => new HostedRosterLoader("http://ui.example.com/m.json"), Error, "HTTPS");
});

Deno.test("an oversized streamed response with no Content-Length is cut off and ignored", async () => {
  let clock = 0;
  let pulled = 0;
  const chunk = new TextEncoder().encode(" ".repeat(8 * 1024));
  const replies = [
    () => response(text(ROSTER)),
    () =>
      new Response(
        new ReadableStream<Uint8Array>({
          pull(controller) {
            pulled++;
            if (pulled > 64) controller.close();
            else controller.enqueue(chunk);
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
  ];
  const loader = new HostedRosterLoader(URL_.href, {
    site: SITE,
    request: () => Promise.resolve(replies.shift()!()),
    now: () => clock,
  });
  await loader.refresh();
  clock += 60_000;
  await loader.refresh();
  assertEquals(loader.latest?.revision, "r1");
  assert(pulled <= 6, `read ${pulled} chunks past the limit`);
});

Deno.test("attachHostedRoster adopts a roster only before an opening, and refreshes on wake", async () => {
  let fetches = 0;
  let body = text(ROSTER);
  let clock = 0;
  const loader = new HostedRosterLoader(URL_.href, {
    site: SITE,
    request: () => {
      fetches++;
      return Promise.resolve(new Response(body, { headers: { "content-type": "application/json" } }));
    },
    now: () => clock,
  });
  const doc = Object.assign(new EventTarget(), { visibilityState: "visible", defaultView: null });
  const attrs = new Map<string, string>();
  const switcher = {
    ownerDocument: doc,
    apps: [{ id: "packaged" }] as unknown[],
    footer: { href: "https://packaged.example.com/", label: "Packaged" } as unknown,
    prepareOpen: undefined as (() => void) | undefined,
    setAttribute: (name: string, value: string) => attrs.set(name, value),
  };
  const detach = attachHostedRoster(switcher as never, loader);
  assertEquals(fetches, 1); // attaching starts the first load
  assertEquals((switcher.apps[0] as { id: string }).id, "packaged"); // nothing changes until an opening
  await loader.refresh();
  switcher.prepareOpen!();
  assertEquals(switcher.apps.map((a) => (a as { id: string }).id), ["one", "two"]);
  assertEquals(typeof (switcher.apps[0] as { icon: unknown }).icon, "function");
  assertEquals(attrs.get("label"), "Switch app");
  assertEquals((switcher.footer as { label: string }).label, "Studio");
  // A newer roster without a footer is adopted at the next opening, after a wake past the throttle.
  body = text({ ...ROSTER, revision: "r2", apps: [ROSTER.apps[1]], footer: undefined });
  clock = 61_000;
  doc.dispatchEvent(new Event("visibilitychange"));
  assertEquals(fetches, 2);
  await loader.refresh();
  assertEquals(switcher.apps.length, 2); // still the opened roster
  switcher.prepareOpen!();
  assertEquals(switcher.apps.map((a) => (a as { id: string }).id), ["two"]);
  assertEquals(switcher.footer, null);
  // Hidden pages do not fetch; detaching removes the hook and the listener.
  clock = 200_000;
  doc.visibilityState = "hidden";
  doc.dispatchEvent(new Event("visibilitychange"));
  assertEquals(fetches, 2);
  detach();
  assertEquals(switcher.prepareOpen, undefined);
  doc.visibilityState = "visible";
  doc.dispatchEvent(new Event("visibilitychange"));
  assertEquals(fetches, 2);
});

Deno.test("attachHostedRoster keeps the host's prepareOpen hook, with its this, and restores it in any detach order", async () => {
  const fixed = (revision: string, id: string) =>
    new HostedRosterLoader(URL_.href, {
      site: SITE,
      request: () =>
        Promise.resolve(
          new Response(text({ ...ROSTER, revision, apps: [{ ...ROSTER.apps[0], id }] }), {
            headers: { "content-type": "application/json" },
          }),
        ),
    });
  const doc = Object.assign(new EventTarget(), { visibilityState: "visible", defaultView: null });
  const seen: unknown[] = [];
  const switcher = {
    ownerDocument: doc,
    apps: [] as unknown[],
    footer: null as unknown,
    prepareOpen: undefined as (() => void) | undefined,
    setAttribute: () => {},
  };
  // A regular function that reads `this`, as AppSwitcher.open() calls it.
  const host = function (this: typeof switcher) {
    seen.push(this.apps.length);
  };
  switcher.prepareOpen = host;
  const ids = () => switcher.apps.map((x) => (x as { id: string }).id);
  for (const order of [["a", "b"], ["b", "a"]]) {
    switcher.apps = [];
    seen.length = 0;
    const loaders = { a: fixed("ra", "from-a"), b: fixed("rb", "from-b") };
    const detach = { a: attachHostedRoster(switcher as never, loaders.a), b: attachHostedRoster(switcher as never, loaders.b) };
    await Promise.all([loaders.a.refresh(), loaders.b.refresh()]);
    switcher.prepareOpen!.call(switcher);
    assertEquals(seen, [0], "the host's hook ran first, with the switcher as this");
    assertEquals(ids(), ["from-b"], "the later attachment adopts last");
    detach[order[0] as "a" | "b"]();
    switcher.apps = [];
    switcher.prepareOpen!.call(switcher);
    // The remaining loader has shown its roster already; the detached one must not adopt its own.
    assertEquals(ids(), [], "a detached loader adopts nothing");
    assertEquals(seen, [0, 0], "the host's hook still runs");
    // The survivor still adopts a fresh roster.
    const survivor = order[1] as "a" | "b";
    loaders[survivor].latest = { ...loaders[survivor].latest!, revision: "fresh", apps: [{ ...ROSTER.apps[1], id: `fresh-${survivor}` }] };
    switcher.prepareOpen!.call(switcher);
    assertEquals(ids(), [`fresh-${survivor}`], "the attached loader still adopts");
    detach[order[1] as "a" | "b"]();
    assertEquals(switcher.prepareOpen, host, `detaching ${order.join(" then ")} restores the host's hook`);
  }
  // A hook set by someone else after attaching is left alone on detach.
  const other = () => {};
  const off = attachHostedRoster(switcher as never, fixed("rc", "from-c"));
  switcher.prepareOpen = other;
  off();
  assertEquals(switcher.prepareOpen, other);
});

Deno.test("the manifest's own host is a valid site in any form, end to end", async () => {
  for (const host of ["ui.example.com.", "localhost", "[::1]"]) {
    const url = new URL(`https://${host}/m.json`);
    assertEquals(hostedRosterSite(url), url.hostname);
    assertEquals(hostedRosterSite(url, url.hostname), url.hostname);
    const roster = { ...ROSTER, apps: [{ ...ROSTER.apps[0], href: `https://${host}/one` }], footer: undefined };
    const loader = new HostedRosterLoader(url.href, {
      request: () => Promise.resolve(new Response(text(roster), { headers: { "content-type": "application/json" } })),
    });
    await loader.refresh();
    assertEquals(loader.latest?.apps[0].href, `https://${host}/one`, host);
  }
  // A single-label host or an IP literal admits only itself, never names under it.
  for (const [host, under] of [["dev", "evil.dev"], ["dev.", "evil.dev."], ["localhost", "a.localhost"], ["192.0.2.1", "10.0.2.1"]]) {
    const roster = { ...ROSTER, apps: [{ ...ROSTER.apps[0], href: `https://${under}/one` }], footer: undefined };
    assertThrows(() => parseHostedRoster(text(roster), new URL(`https://${host}/m.json`)), Error, "manifest's site", host);
  }
  // A multi-label host still admits its subdomains.
  const sub = { ...ROSTER, apps: [{ ...ROSTER.apps[0], href: "https://a.ui.example.com/" }], footer: undefined };
  assertEquals(parseHostedRoster(text(sub), URL_).apps[0].href, "https://a.ui.example.com/");
});

Deno.test("a hook detached during the same opening does not run", async () => {
  const doc = Object.assign(new EventTarget(), { visibilityState: "visible", defaultView: null });
  const make = (id: string) =>
    new HostedRosterLoader(URL_.href, {
      site: SITE,
      request: () =>
        Promise.resolve(new Response(text({ ...ROSTER, apps: [{ ...ROSTER.apps[0], id }] }), { headers: { "content-type": "application/json" } })),
    });
  let detachB = () => {};
  const switcher = {
    ownerDocument: doc,
    apps: [] as unknown[],
    footer: null as unknown,
    prepareOpen: undefined as (() => void) | undefined,
    // Adopting A's label detaches B, as a host's attribute callback might.
    setAttribute: () => detachB(),
  };
  const a = make("from-a");
  const b = make("from-b");
  attachHostedRoster(switcher as never, a);
  detachB = attachHostedRoster(switcher as never, b);
  await Promise.all([a.refresh(), b.refresh()]);
  switcher.prepareOpen!();
  assertEquals(switcher.apps.map((x) => (x as { id: string }).id), ["from-a"]);
});
