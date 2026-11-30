const BASE = import.meta.env.BASE_URL;

// The deploy workflow and scripts/deploy_local.sh read this exact line to
// pick the GitHub release to download; keep its form.
export const OPENSPECLIB_VERSION = '0.2.0';
export const RELEASE_URL = `https://github.com/null-jones/openspeclib/releases/tag/v${OPENSPECLIB_VERSION}`;

/**
 * Where release data is served from, set at build time.
 *
 * - `VITE_DATA_BASE_URL` set (the deployed site, e.g. `https://data.elliej.dev`):
 *   a data host holding each release under `v<version>/`, as the
 *   publish-r2.yml workflow uploads it. Paths are versioned and the files
 *   never change, so no cache-busting query is needed.
 * - Unset (local development, tests): `public/data/` on the viewer's own
 *   origin, with version-less names and a `?v=` query so clients holding a
 *   cached file from the previous release fetch it again.
 */
export const DATA_BASE_URL = dataBaseUrl(import.meta.env.VITE_DATA_BASE_URL);

/** The configured data host, without a trailing slash, or null for `public/data/`. */
export function dataBaseUrl(value: string | undefined): string | null {
  const trimmed = (value ?? '').trim().replace(/\/+$/, '');
  if (!trimmed) return null;
  if (!/^https?:\/\//i.test(trimmed)) throw new Error(`VITE_DATA_BASE_URL must be an http(s) URL, not ${trimmed}`);
  return trimmed;
}

/**
 * Whether `url` is on the configured data host. The deploy and publish
 * workflows check that host serves Range reads (scripts/check_data_host.sh),
 * so the viewer reads its files without checking again.
 */
export function onDataHost(url: string): boolean {
  return DATA_BASE_URL !== null && url.startsWith(`${DATA_BASE_URL}/`);
}

/** Absolute URL of a release data file (DuckDB needs absolute URLs). */
export function dataFileUrl(file: string): string {
  if (DATA_BASE_URL) return `${DATA_BASE_URL}/v${OPENSPECLIB_VERSION}/${encodeURIComponent(file)}`;
  return new URL(`${BASE}data/${file}?v=${OPENSPECLIB_VERSION}`, window.location.origin).href;
}

export const INDEX_FILE = 'openspeclib-index.parquet';
export const MIGRATION_FILE = 'id-migration.csv';
export const CHECKSUMS_FILE = 'checksums.txt';
