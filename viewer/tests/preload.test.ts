import { describe, expect, test, vi } from 'vitest';
import { preloadFooters } from '../src/lib/data/spectra';
import type { DataEngine } from '../src/lib/data/engine';

describe('preloadFooters', () => {
  test('reads each footer once, in order, and goes on past failures', async () => {
    const rows = vi.fn(async (sql: string) => {
      if (sql.includes('b.parquet')) throw new Error('HTTP 500');
      return [];
    });
    const engine: DataEngine = { rows, columns: vi.fn() };
    await preloadFooters(engine, ['https://x/a.parquet', 'https://x/b.parquet', 'https://x/a.parquet', "https://x/c'd.parquet"]);
    expect(rows.mock.calls.map(([sql]) => sql)).toEqual([
      "SELECT num_rows FROM parquet_file_metadata('https://x/a.parquet')",
      "SELECT num_rows FROM parquet_file_metadata('https://x/b.parquet')",
      "SELECT num_rows FROM parquet_file_metadata('https://x/c''d.parquet')",
    ]);
  });
});
