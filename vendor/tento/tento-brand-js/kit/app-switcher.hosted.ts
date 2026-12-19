import type { AppSwitcher } from "./app-switcher";

/**
 * # A hosted roster: the switcher's apps, refreshed from a published manifest
 *
 * A packaged switcher (`app-switcher.packaged.ts`) carries the apps a site was
 * built with. A host can also name a hosted roster (`TENTO_APP_SWITCHER_URL`
 * in its untracked `.env`, read by tento-web's `AppSwitcherPlugin`): a v1
 * manifest published at an HTTPS URL, with PNG tiles beside it. The packaged
 * apps render at once; the loader fetches the manifest in the background, and
 * a validated revision replaces the apps just before the next opening, so an
 * open card never changes under the pointer. Any failure keeps what is
 * already shown.
 *
 * The v1 contract: `{ schema: 1, revision, label, apps: [{ id, name, href,
 * icon }], footer?: { label, href, detail? } }`, at most 32 KiB and 24 apps,
 * each `icon` a `tiles/<sha256>.png` path relative to the manifest (published
 * at `HOSTED_TILE_SIZE` px square, drawn at 48px). Every link is HTTPS on the
 * roster's site: that domain or a subdomain of it, or only the host itself
 * for a single-label host or an IP address. The site is the
 * manifest's host unless the host names a parent domain of it
 * (`TENTO_APP_SWITCHER_SITE`, e.g. `example.com` for a manifest on
 * `ui.example.com`). It is never guessed from the hostname, because a guess
 * could land on a public suffix such as `co.uk` or `github.io`.
 *
 * The parser and loader do not touch the DOM, so a release tool can validate
 * exactly what the browser accepts; `attachHostedRoster` is the browser half.
 */

export const HOSTED_ROSTER_LIMIT = 32 * 1024;
export const HOSTED_TILE_SIZE = 132;

export interface HostedRosterLink {
  readonly label: string;
  readonly href: string;
  readonly detail?: string;
}

export interface HostedRosterApp {
  readonly id: string;
  readonly name: string;
  readonly href: string;
  /** A `tiles/<sha256>.png` path, relative to the manifest URL. */
  readonly icon: string;
}

export interface HostedRoster {
  readonly schema: 1;
  readonly revision: string;
  readonly label: string;
  readonly apps: readonly HostedRosterApp[];
  readonly footer?: HostedRosterLink;
}

const ID = /^[a-z][a-z0-9-]{0,39}$/;
/**
 * A DNS name of two or more lowercase ASCII labels whose last label starts
 * with a letter (punycode for an IDN). Only such a site admits subdomains; a
 * single-label host (`localhost`, `dev`) or an IP literal admits only itself.
 */
const DOMAIN = /^(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*\.?$/;
const REVISION = /^[a-z0-9][a-z0-9-]{0,63}$/;
const TILE_PATH = /^tiles\/[a-f0-9]{64}\.png$/;

/** The manifest URL as the loader will request it: absolute HTTPS, no credentials, port or fragment. */
export function hostedRosterUrl(value: string): URL {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw Error("The hosted roster URL is not an absolute URL");
  }
  if (url.protocol !== "https:" || url.username || url.password || url.port || url.hash) {
    throw Error("The hosted roster URL must be HTTPS with no credentials, port or fragment");
  }
  return url;
}

/**
 * The domain a roster's links must stay on: the manifest's host by default.
 * A given `site` must be that host or a parent domain of it with at least two
 * lowercase ASCII labels (punycode for an IDN).
 */
export function hostedRosterSite(manifestUrl: URL, site?: string): string {
  // The host itself is always allowed, whatever its form (a trailing dot, localhost, an IP literal).
  if (site === undefined || site === manifestUrl.hostname) return manifestUrl.hostname;
  if (!DOMAIN.test(site) || !manifestUrl.hostname.endsWith(`.${site}`)) {
    throw Error("The hosted roster site must be the manifest's host or a parent domain of it");
  }
  return site;
}

function record(value: unknown, keys: readonly string[]): Record<string, unknown> {
  if (value == null || typeof value !== "object" || Array.isArray(value)) throw Error("Expected a manifest object");
  const object = value as Record<string, unknown>;
  if (Object.keys(object).some((key) => !keys.includes(key))) throw Error("Unknown manifest field");
  return object;
}

function label(value: unknown, limit = 40): string {
  if (
    typeof value !== "string" || !value.length || value.length > limit || value.trim() !== value ||
    /[\p{Cc}\p{Cf}]/u.test(value)
  ) throw Error("Invalid display label");
  return value;
}

function link(value: unknown, site: string): string {
  if (
    typeof value !== "string" || value.length > 2048 || !/^https:\/\//.test(value) ||
    /[\s\\\p{Cc}\p{Cf}]/u.test(value) || value.slice(8).split(/[/?#]/, 1)[0].includes("@")
  ) {
    throw Error("Invalid destination URL");
  }
  const url = new URL(value);
  if (
    url.protocol !== "https:" || url.port || url.username || url.password ||
    !(url.hostname === site || (DOMAIN.test(site) && url.hostname.endsWith(`.${site}`)))
  ) {
    throw Error("Destination must be an HTTPS origin on the manifest's site");
  }
  return url.href;
}

/**
 * Validates a v1 manifest fetched from `manifestUrl`, with links on `site`
 * (see `hostedRosterSite`). The URL gets the same checks as the loader's
 * (`hostedRosterUrl`), and anything outside the contract throws.
 */
export function parseHostedRoster(text: string, manifestUrl: URL, site?: string): HostedRoster {
  const boundary = hostedRosterSite(hostedRosterUrl(manifestUrl.href), site);
  if (new TextEncoder().encode(text).length > HOSTED_ROSTER_LIMIT) throw Error("Manifest exceeds the byte limit");
  const input = record(JSON.parse(text), ["schema", "revision", "label", "apps", "footer"]);
  if (input.schema !== 1 || typeof input.revision !== "string" || !REVISION.test(input.revision)) {
    throw Error("Unknown manifest schema or invalid revision");
  }
  if (!Array.isArray(input.apps) || input.apps.length < 1 || input.apps.length > 24) {
    throw Error("Expected between 1 and 24 switcher apps");
  }
  const ids = new Set<string>();
  const apps = input.apps.map((value) => {
    const app = record(value, ["id", "name", "href", "icon"]);
    if (typeof app.id !== "string" || !ID.test(app.id) || ids.has(app.id)) throw Error("Invalid or duplicate app ID");
    ids.add(app.id);
    if (typeof app.icon !== "string" || !TILE_PATH.test(app.icon)) throw Error("Invalid tile path");
    return Object.freeze({ id: app.id, name: label(app.name), href: link(app.href, boundary), icon: app.icon });
  });
  const roster = {
    schema: 1 as const,
    revision: input.revision,
    label: label(input.label),
    apps: Object.freeze(apps),
  };
  if (!Object.hasOwn(input, "footer")) return Object.freeze(roster);
  const footer = record(input.footer, ["label", "href", "detail"]);
  return Object.freeze({
    ...roster,
    footer: Object.freeze({
      label: label(footer.label, 80),
      href: link(footer.href, boundary),
      ...(Object.hasOwn(footer, "detail") ? { detail: label(footer.detail) } : {}),
    }),
  });
}

async function readRoster(response: Response, manifestUrl: URL, site: string): Promise<HostedRoster> {
  if (
    !response.ok || response.redirected ||
    response.headers.get("Content-Type")?.split(";", 1)[0].trim().toLowerCase() !== "application/json" ||
    Number(response.headers.get("Content-Length")) > HOSTED_ROSTER_LIMIT || !response.body
  ) {
    await response.body?.cancel();
    throw Error("Invalid hosted manifest response");
  }
  const reader = response.body.getReader();
  const bytes = new Uint8Array(HOSTED_ROSTER_LIMIT);
  let length = 0;
  try {
    for (;;) {
      const part = await reader.read();
      if (part.done) break;
      if (length + part.value.length > HOSTED_ROSTER_LIMIT) {
        await reader.cancel();
        throw Error("Hosted manifest exceeds the byte limit");
      }
      bytes.set(part.value, length);
      length += part.value.length;
    }
    return parseHostedRoster(new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(0, length)), manifestUrl, site);
  } finally {
    reader.releaseLock();
  }
}

export interface HostedRosterLoaderOptions {
  /** The domain the roster's links must stay on (`hostedRosterSite`); the manifest's host when absent. */
  readonly site?: string;
  /** For tests: the fetch to use, and the clock the throttle reads. */
  readonly request?: typeof fetch;
  readonly now?: () => number;
}

/** One per manifest URL and document. Opening a menu never waits for it. */
export class HostedRosterLoader {
  readonly url: URL;
  readonly site: string;
  /** The last roster that validated, or `undefined` before the first. */
  latest: HostedRoster | undefined;
  private attemptedAt = -Infinity;
  private pending: Promise<void> | undefined;

  private readonly request: typeof fetch;
  private readonly now: () => number;

  /** Throws when `url` or `options.site` breaks the rules of `hostedRosterUrl` and `hostedRosterSite`. */
  constructor(url: string, options: HostedRosterLoaderOptions = {}) {
    this.url = hostedRosterUrl(url);
    this.site = hostedRosterSite(this.url, options.site);
    this.request = options.request ?? ((resource, init) => fetch(resource, init));
    this.now = options.now ?? (() => performance.now());
  }

  /** Fetches the manifest, at most once a minute; a failure keeps `latest`. */
  refresh(): Promise<void> {
    if (this.pending) return this.pending;
    if (this.now() - this.attemptedAt < 60_000) return Promise.resolve();
    this.attemptedAt = this.now();
    this.pending = this.load().finally(() => {
      this.pending = undefined;
    });
    return this.pending;
  }

  private async load(): Promise<void> {
    try {
      const response = await this.request(this.url.href, {
        cache: "no-cache",
        credentials: "omit",
        referrerPolicy: "no-referrer",
        redirect: "error",
        signal: AbortSignal.timeout(1_500),
      });
      this.latest = await readRoster(response, this.url, this.site);
    } catch {
      // The packaged apps and the previous good roster stay usable.
    }
  }
}

/**
 * Keeps `switcher`'s apps, label and footer on the loader's latest roster (a
 * roster without a footer clears the footer). Each roster is adopted just
 * before an opening, never while the card is open, and the loader refreshes
 * when the page becomes visible again. Tiles are 48px images from the
 * manifest's `tiles/`; one that fails to load becomes a neutral square. Attach
 * one loader per switcher. A `prepareOpen` hook the switcher already had still
 * runs first, with the switcher as `this`, and it is restored as it was once
 * every attachment has detached. Returns a function that detaches (the apps
 * shown stay).
 */
export function attachHostedRoster(switcher: AppSwitcher, loader: HostedRosterLoader): () => void {
  const doc = switcher.ownerDocument;
  let shown: HostedRoster | undefined;
  const wake = (): void => {
    if (doc.visibilityState === "visible") void loader.refresh();
  };
  const adopt = (): void => {
    // Latch a complete roster synchronously, before the sheet opens.
    const next = loader.latest;
    if (next && next !== shown) {
      shown = next;
      switcher.apps = next.apps.map((app) => ({
        id: app.id,
        name: app.name,
        href: app.href,
        icon: () => {
          const image = new Image(48, 48);
          image.alt = "";
          image.crossOrigin = "anonymous";
          image.referrerPolicy = "no-referrer";
          image.addEventListener("error", () => {
            const placeholder = doc.createElement("span");
            placeholder.style.cssText =
              "display:block;width:32px;height:32px;border-radius:6px;background:currentColor;opacity:.15";
            image.replaceWith(placeholder);
          }, { once: true });
          image.src = new URL(app.icon, loader.url).href;
          return image;
        },
      }));
      switcher.setAttribute("label", next.label);
      switcher.footer = next.footer ?? null;
    }
    wake();
  };
  const hooks = dispatcherFor(switcher);
  hooks.add(adopt);
  doc.addEventListener("visibilitychange", wake);
  doc.defaultView?.addEventListener("pageshow", wake);
  wake();
  return () => {
    doc.removeEventListener("visibilitychange", wake);
    doc.defaultView?.removeEventListener("pageshow", wake);
    hooks.delete(adopt);
  };
}

interface Dispatch {
  readonly run: () => void;
  readonly original: (() => void) | undefined;
  readonly hooks: Set<() => void>;
}

const dispatches = new WeakMap<AppSwitcher, Dispatch>();

/**
 * The attachments' hooks on `switcher`, run by one `prepareOpen` after the
 * hook the switcher had before, which is called with the switcher as `this`.
 * When the last attachment detaches, that earlier hook is put back as it was,
 * unless something else has replaced the dispatcher since.
 */
function dispatcherFor(switcher: AppSwitcher): { add(hook: () => void): void; delete(hook: () => void): void } {
  let dispatch = dispatches.get(switcher);
  if (dispatch == null || switcher.prepareOpen !== dispatch.run) {
    const original = switcher.prepareOpen;
    const hooks = new Set<() => void>();
    const run = (): void => {
      original?.call(switcher);
      // A hook detached by an earlier one in this same run does not run.
      for (const hook of [...hooks]) if (hooks.has(hook)) hook();
    };
    dispatch = { run, original, hooks };
    dispatches.set(switcher, dispatch);
    switcher.prepareOpen = run;
  }
  const own = dispatch;
  return {
    add: (hook) => own.hooks.add(hook),
    delete: (hook) => {
      own.hooks.delete(hook);
      if (own.hooks.size > 0) return;
      if (switcher.prepareOpen === own.run) switcher.prepareOpen = own.original;
      if (dispatches.get(switcher) === own) dispatches.delete(switcher);
    },
  };
}
