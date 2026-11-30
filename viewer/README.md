# OpenSpecLib Viewer

A browser app for the OpenSpecLib data release. It lets you search the
release's spectra and plot them. You can export a selection with its licences
and citations, and open your own files in the OpenSpecLib Format. The Format
area holds the format reference and a conformance checker that runs in the
browser.

Everything runs client-side. DuckDB-WASM reads the release index
(`openspeclib-index.parquet`). It then fetches single spectra from the
collection files with HTTP Range requests, about one row group per spectrum,
where the host supports them. The deployed site reads the release from a
Cloudflare R2 bucket, which does; the viewer reads the collection files'
footers there while you browse the list, so a first spectrum fetches only its
row group. Not all hosts support Range reads: GitHub Pages answers a
gzip-accepting Range request with a slice of its gzip copy, and behind
Cloudflare's proxy a HEAD request loses its `Content-Length`, which DuckDB
needs. On such hosts the viewer downloads a collection file whole, once, the
first time it needs a spectrum from it (`src/lib/data/remote.ts`). There is
no server. Files you check or open are read in place and never uploaded.

React 19, TypeScript, Vite, Tailwind CSS, DuckDB-WASM, Plotly.

## Develop

```bash
npm install
npm run dev        # http://localhost:5173/openspeclib/
npm run lint       # ESLint
npm test           # Vitest: checker, data layer, exports, HTTP Range reads
npm run build      # type-check and build into dist/
npm run preview    # serve dist/
```

The format reference and the conformance checker are built from the normative
spec files in `../schemas/format-v1/`, imported through the Vite alias
`@spec`. The quality profile uses the allowlist that `openspeclib validate`
ships with (`../src/openspeclib/validation_allowlist.json`, alias
`@allowlist`). Nothing is copied, so there is one source of truth.

## Data

The viewer serves one data release, set by `OPENSPECLIB_VERSION` in
`src/constants/urls.ts`. Where it reads the release from is set at build time
by `VITE_DATA_BASE_URL`:

- set (the deployed site, e.g. `https://data.elliej.dev`): a data host with
  each release under `v<version>/`, as `publish-r2.yml` uploads it. Setup and
  CORS policy: `../docs/publishing.md`, "R2 data host";
- unset (development): `public/data/` on the viewer's own origin. The release
  files go there: the collection `.parquet` files,
  `openspeclib-index.parquet`, `id-migration.csv` and `checksums.txt`. They
  come from the GitHub release and are not committed.

In development, a small middleware in `vite.config.ts` serves
`public/data/*.parquet` with HTTP Range support, as the deployed site does.
It lists the requests it served at `/openspeclib/__data-requests`.

## Deploy

`../scripts/deploy_local.sh` downloads the release data into `public/data/`,
builds the viewer and serves it at http://localhost:4173. Pass `--tag` to pick
a release, `--skip-data` to keep the data already there, or `--no-serve` to
build only. With `VITE_DATA_BASE_URL` set it downloads nothing and reads the
data host instead. The `deploy-viewer.yml` GitHub Actions workflow does the
same for GitHub Pages; with the repository variable `DATA_BASE_URL` set, it
first checks the host with `../scripts/check_data_host.sh`, then builds against
it without bundling the data.

## Tests

- `tests/corpus.test.ts` checks every file in `../tests/conformance/` and
  compares the verdicts with that corpus's `expected.json`. Set
  `CONFORMANCE_CORPUS` to use another directory.
- `tests/quality/` compares the quality profile (Q1 to Q4, including
  allowlist waivers) with `openspeclib validate --profile openspeclib`. Run
  `python viewer/tests/quality/generate_expected.py` from the repository root
  after changing the validator, the bounds or the allowlist.
- `tests/http-range.test.ts` checks that reading one spectrum over HTTP uses
  Range requests only, and that on a host that gzips Range responses (as GitHub
  Pages does) or drops `Content-Length` from HEAD responses (as Cloudflare
  does) the collection file is downloaded once instead. It also checks that
  with the footer preloaded, a spectrum reads nothing from the footer.
