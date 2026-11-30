import { describe, expect, test, vi } from 'vitest';
import { rangeReadsWork, remoteFileResolver } from '../src/lib/data/remote';

const PAR1 = new Uint8Array([0x50, 0x41, 0x52, 0x31]);
const FILE = new Uint8Array([...PAR1, 1, 2, 3, 4, 5, 6, 7, 8, ...PAR1]);
const URL_A = 'https://example.org/data/a.parquet?v=1';

function response(status: number, body: Uint8Array<ArrayBuffer> | null, headers: Record<string, string> = {}): Response {
  return new Response(body, { status, headers });
}

interface Host {
  /** Answer to the HEAD request with `Range: bytes=0-`. */
  head?: () => Response;
  /** Answer to the `Range: bytes=-4` request. */
  tail?: () => Response;
  /** Answer to the plain GET. */
  full?: () => Response;
}

/** A host that supports Range reads unless told otherwise. */
function host(over: Host = {}) {
  const head = over.head ?? (() => response(206, null, { 'Content-Length': String(FILE.length) }));
  const tail =
    over.tail ??
    (() => response(206, PAR1, { 'Content-Range': `bytes ${FILE.length - 4}-${FILE.length - 1}/${FILE.length}` }));
  const full = over.full ?? (() => response(200, FILE));
  return vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'HEAD') return head();
    return init?.headers ? tail() : full();
  });
}

describe('rangeReadsWork', () => {
  test('a sized HEAD and a 206 with the Parquet magic pass, past the HTTP cache', async () => {
    const fetchFn = host();
    expect(await rangeReadsWork(URL_A, fetchFn)).toBe(true);
    expect(fetchFn).toHaveBeenCalledWith(URL_A, { cache: 'no-store', method: 'HEAD', headers: { Range: 'bytes=0-' } });
    expect(fetchFn).toHaveBeenCalledWith(URL_A, { cache: 'no-store', headers: { Range: 'bytes=-4' } });
  });

  test('a hidden Content-Range (cross-origin) is not required', async () => {
    expect(await rangeReadsWork(URL_A, host({ tail: () => response(206, PAR1) }))).toBe(true);
  });

  test('a HEAD without Content-Length fails (Cloudflare with Accept-Encoding: identity)', async () => {
    const fetchFn = host({ head: () => response(200, null) });
    expect(await rangeReadsWork(URL_A, fetchFn)).toBe(false);
    expect(fetchFn).toHaveBeenCalledTimes(1);
  });

  test('a gzip HEAD or Range response fails (GitHub Pages)', async () => {
    const gzipHead = () => response(206, null, { 'Content-Length': '10', 'Content-Encoding': 'gzip' });
    expect(await rangeReadsWork(URL_A, host({ head: gzipHead }))).toBe(false);
    const gzipTail = () => response(206, PAR1, { 'Content-Encoding': 'gzip' });
    expect(await rangeReadsWork(URL_A, host({ tail: gzipTail }))).toBe(false);
  });

  test('a Range response from a file of another size fails', async () => {
    const tail = () => response(206, PAR1, { 'Content-Range': 'bytes 6-9/10' });
    expect(await rangeReadsWork(URL_A, host({ tail }))).toBe(false);
  });

  test('other bytes, a full 200 response, an empty body or a network error fail', async () => {
    expect(await rangeReadsWork(URL_A, host({ tail: () => response(206, new Uint8Array([0x1f, 0x8b, 8, 0])) }))).toBe(false);
    expect(await rangeReadsWork(URL_A, host({ tail: () => response(200, PAR1) }))).toBe(false);
    expect(await rangeReadsWork(URL_A, host({ tail: () => response(206, new Uint8Array()) }))).toBe(false);
    expect(
      await rangeReadsWork(URL_A, async () => {
        throw new TypeError('net::ERR_CONTENT_DECODING_FAILED');
      }),
    ).toBe(false);
  });
});

describe('remoteFileResolver', () => {
  test('a trusted data host passes through without requests', async () => {
    const fetchFn = vi.fn();
    const resolve = remoteFileResolver(vi.fn(), fetchFn, (url) => url.startsWith('https://data.example.org/'));
    expect(await resolve('https://data.example.org/v1/a.parquet')).toBe('https://data.example.org/v1/a.parquet');
    expect(fetchFn).not.toHaveBeenCalled();
    await resolve(URL_A).catch(() => undefined);
    expect(fetchFn).toHaveBeenCalled();
  });

  test('local and registered refs pass through without requests', async () => {
    const fetchFn = vi.fn();
    const resolve = remoteFileResolver(vi.fn(), fetchFn);
    expect(await resolve('release/openspeclib-index.parquet')).toBe('release/openspeclib-index.parquet');
    expect(fetchFn).not.toHaveBeenCalled();
  });

  test('a URL whose Range reads work is kept, and checked once', async () => {
    const fetchFn = host();
    const register = vi.fn();
    const resolve = remoteFileResolver(register, fetchFn);
    expect(await resolve(URL_A)).toBe(URL_A);
    expect(await resolve(URL_A)).toBe(URL_A);
    expect(fetchFn).toHaveBeenCalledTimes(2);
    expect(register).not.toHaveBeenCalled();
  });

  test('otherwise the file is downloaded once past the HTTP cache, even for concurrent callers', async () => {
    const fetchFn = host({ head: () => response(200, null) });
    const register = vi.fn(async () => undefined);
    const resolve = remoteFileResolver(register, fetchFn);
    const [a, b] = await Promise.all([resolve(URL_A), resolve(URL_A)]);
    expect(a).toBe(b);
    expect(a).not.toBe(URL_A);
    expect(fetchFn).toHaveBeenCalledTimes(2);
    expect(fetchFn).toHaveBeenLastCalledWith(URL_A, { cache: 'no-store' });
    expect(register).toHaveBeenCalledTimes(1);
    expect(register).toHaveBeenCalledWith(a, FILE);
  });

  test('a truncated download is refused, not registered', async () => {
    // What Chrome's cache returned for the deployed site: 200, one byte.
    const register = vi.fn(async () => undefined);
    const fetchFn = host({ head: () => response(200, null), full: () => response(200, new Uint8Array([0x50])) });
    await expect(remoteFileResolver(register, fetchFn)(URL_A)).rejects.toThrow(/1 bytes.*not a whole Parquet file/);
    expect(register).not.toHaveBeenCalled();
  });

  test('a failed download is reported and not cached', async () => {
    let fail = true;
    const fetchFn = host({
      head: () => response(200, null),
      full: () => (fail ? response(503, new Uint8Array()) : response(200, FILE)),
    });
    const resolve = remoteFileResolver(async () => undefined, fetchFn);
    await expect(resolve(URL_A)).rejects.toThrow(/HTTP 503/);
    fail = false;
    await expect(resolve(URL_A)).resolves.toMatch(/^remote-download\//);
  });
});
