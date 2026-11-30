/**
 * Remote collection files on hosts where DuckDB's HTTP Range reads fail.
 *
 * DuckDB-WASM reads a remote Parquet file with Range requests: it learns the
 * file size from a HEAD request (`Range: bytes=0-`), then reads the footer
 * and about one row group per spectrum. Some hosts break this:
 *
 * - GitHub Pages answers a Range request that accepts gzip (Firefox and
 *   Safari send one) with a slice of its gzip copy of the file
 *   (`Content-Encoding: gzip`, `Content-Range` counted in compressed bytes).
 * - Behind Cloudflare (the deployed site, elliej.dev), a HEAD request that
 *   does not accept gzip (Chrome sends `Accept-Encoding: identity` whenever a
 *   Range header is set) comes back without `Content-Length`. DuckDB then
 *   falls back to a whole-file XHR, which Chrome answers from its HTTP cache:
 *   after the 1-byte Range request DuckDB made first, that "full" response
 *   is 1 byte long.
 *
 * Either way DuckDB fails with "too small to be a Parquet file". So before
 * DuckDB reads a remote file, the same HEAD request checks the size is
 * there, and a 4-byte suffix Range request checks the file's last bytes come
 * back as the Parquet magic `PAR1` from a file of that size. If both hold,
 * DuckDB reads the URL with Range requests; if not, the whole file is
 * downloaded once, past the HTTP cache, and DuckDB reads it from memory.
 */

const PARQUET_MAGIC = [0x50, 0x41, 0x52, 0x31]; // "PAR1"

type FetchFn = typeof fetch;

/**
 * Requests here never use the HTTP cache: a cached Range response can turn
 * a later full read of the same URL into a truncated one (see above).
 */
const NO_CACHE: RequestInit = { cache: 'no-store' };

/** Whether `bytes` (at `offset`) are the Parquet magic. */
function isMagic(bytes: Uint8Array, offset: number): boolean {
  return PARQUET_MAGIC.every((b, i) => bytes[offset + i] === b);
}

/** Whether a response carries a body encoding (gzip, br, ...), as far as the page can see. */
function isEncoded(res: Response): boolean {
  const encoding = res.headers.get('Content-Encoding');
  return encoding !== null && encoding.trim().toLowerCase() !== 'identity';
}

/**
 * Whether DuckDB can read `url` with Range requests: a HEAD request with
 * `Range: bytes=0-` (DuckDB's own size check) gives an unencoded
 * `Content-Length`, and a Range request for the last 4 bytes returns the
 * Parquet magic, from a file of that length where the page can see
 * `Content-Range`. Any failure counts as no.
 */
export async function rangeReadsWork(url: string, fetchFn: FetchFn = fetch): Promise<boolean> {
  try {
    const head = await fetchFn(url, { ...NO_CACHE, method: 'HEAD', headers: { Range: 'bytes=0-' } });
    const length = Number(head.headers.get('Content-Length') ?? NaN);
    if (!head.ok || isEncoded(head) || !(length > 0)) return false;

    const res = await fetchFn(url, { ...NO_CACHE, headers: { Range: 'bytes=-4' } });
    if (res.status !== 206 || isEncoded(res)) {
      // The server ignored the Range header: do not download the whole body here.
      await res.body?.cancel().catch(() => undefined);
      return false;
    }
    // Content-Range is hidden cross-origin unless the server exposes it.
    const total = /\/(\d+)\s*$/.exec(res.headers.get('Content-Range') ?? '')?.[1];
    if (total !== undefined && Number(total) !== length) {
      await res.body?.cancel().catch(() => undefined);
      return false;
    }
    const bytes = new Uint8Array(await res.arrayBuffer());
    return bytes.length === 4 && isMagic(bytes, 0);
  } catch {
    return false;
  }
}

/**
 * Download a whole Parquet file, past the HTTP cache, and check it starts
 * and ends with the Parquet magic. Throws if the download fails or is not a
 * whole Parquet file.
 */
async function download(url: string, fetchFn: FetchFn): Promise<Uint8Array> {
  const res = await fetchFn(url, NO_CACHE);
  if (!res.ok) throw new Error(`Could not download ${url}: HTTP ${res.status}`);
  const bytes = new Uint8Array(await res.arrayBuffer());
  if (bytes.length < 12 || !isMagic(bytes, 0) || !isMagic(bytes, bytes.length - 4)) {
    throw new Error(`Downloaded ${url} (${bytes.length} bytes), but it is not a whole Parquet file`);
  }
  return bytes;
}

/**
 * Make a resolver from a file reference to one DuckDB can read. Local and
 * registered refs pass through; so do URLs `trusted` accepts (a data host
 * already known to serve Range reads, which saves the check's two round
 * trips). Any other http(s) URL is checked once, and if Range reads fail it
 * is downloaded and registered under a new name with `register`. Results are
 * cached per URL; a failure is not, so a retry can succeed.
 */
export function remoteFileResolver(
  register: (name: string, bytes: Uint8Array) => Promise<void>,
  fetchFn: FetchFn = fetch,
  trusted: (url: string) => boolean = () => false,
): (ref: string) => Promise<string> {
  const resolved = new Map<string, Promise<string>>();
  let counter = 0;
  return (ref) => {
    if (!/^https?:\/\//i.test(ref) || trusted(ref)) return Promise.resolve(ref);
    let pending = resolved.get(ref);
    if (!pending) {
      pending = (async () => {
        if (await rangeReadsWork(ref, fetchFn)) return ref;
        const bytes = await download(ref, fetchFn);
        const name = `remote-download/${++counter}.parquet`;
        await register(name, bytes);
        return name;
      })().catch((e) => {
        resolved.delete(ref);
        throw e;
      });
      resolved.set(ref, pending);
    }
    return pending;
  };
}
