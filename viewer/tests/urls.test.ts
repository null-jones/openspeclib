import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest';
import { dataBaseUrl } from '../src/constants/urls';

describe('dataBaseUrl', () => {
  test('unset or blank means public/data/', () => {
    expect(dataBaseUrl(undefined)).toBeNull();
    expect(dataBaseUrl('  ')).toBeNull();
  });

  test('a host is kept without trailing slashes', () => {
    expect(dataBaseUrl('https://data.example.org/')).toBe('https://data.example.org');
    expect(dataBaseUrl(' https://data.example.org/openspeclib// ')).toBe('https://data.example.org/openspeclib');
  });

  test('anything but an http(s) URL is refused', () => {
    expect(() => dataBaseUrl('data.example.org')).toThrow(/http\(s\) URL/);
  });
});

describe('dataFileUrl', () => {
  // urls.ts reads the setting when it loads: load it afresh in each test.
  beforeEach(() => {
    vi.resetModules();
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  test('with a data host, files live under the release version', async () => {
    vi.stubEnv('VITE_DATA_BASE_URL', 'https://data.example.org/');
    const { dataFileUrl, OPENSPECLIB_VERSION } = await import('../src/constants/urls');
    expect(dataFileUrl('ecosis.parquet')).toBe(`https://data.example.org/v${OPENSPECLIB_VERSION}/ecosis.parquet`);
  });

  test('onDataHost accepts only URLs under the data host', async () => {
    vi.stubEnv('VITE_DATA_BASE_URL', 'https://data.example.org');
    const { onDataHost } = await import('../src/constants/urls');
    expect(onDataHost('https://data.example.org/v1/ecosis.parquet')).toBe(true);
    expect(onDataHost('https://data.example.org.evil.test/v1/ecosis.parquet')).toBe(false);
    expect(onDataHost('https://other.example.org/v1/ecosis.parquet')).toBe(false);
  });

  test('without a data host, onDataHost accepts nothing', async () => {
    vi.stubEnv('VITE_DATA_BASE_URL', '');
    const { onDataHost } = await import('../src/constants/urls');
    expect(onDataHost('https://data.example.org/v1/ecosis.parquet')).toBe(false);
  });

  test('without one, files come from public/data/ with a version query', async () => {
    vi.stubEnv('VITE_DATA_BASE_URL', '');
    vi.stubGlobal('window', { location: { origin: 'https://viewer.example.org' } });
    const { dataFileUrl, OPENSPECLIB_VERSION } = await import('../src/constants/urls');
    expect(dataFileUrl('ecosis.parquet')).toBe(
      `https://viewer.example.org${import.meta.env.BASE_URL}data/ecosis.parquet?v=${OPENSPECLIB_VERSION}`,
    );
  });
});
