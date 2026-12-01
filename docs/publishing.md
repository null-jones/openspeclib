# Publishing a release

This page describes how an OpenSpecLib release is built, checked, and published to GitHub Releases, the R2 data host the viewer reads from, Zenodo and Hugging Face. It is written for maintainers.

A release has one version number, used for the `openspeclib` Python package, the git tag and the data (for example `0.2.0`, tag `v0.2.0`). The [specification](spec/format-v1.md) has its own version and is not bumped by a release unless an RFC changed it.

## What needs credentials

Building and checking a release needs no credentials and can run anywhere, given the raw files of any source that cannot be downloaded automatically (GHISA, RELAB, ASU TES, Bishop); the release workflow reads those from a private R2 bucket with the R2 token. Publishing the data needs credentials, and **every data-publishing step is started by a maintainer**. The release workflow copies the release to R2 with credentials stored as repository secrets; the other steps take credentials the maintainer supplies. The one automatic deployment is the viewer: `.github/workflows/deploy-viewer.yml` runs on every push to `main` that changes `viewer/**` (or the workflow itself), and serves the release named by `OPENSPECLIB_VERSION` in `viewer/src/constants/urls.ts`.

| Step | Credential | Who |
|---|---|---|
| Build, validate, checksum | none | anyone |
| Tag and GitHub Release | write access to `null-jones/openspeclib` (to run the release workflow) | maintainer |
| R2 data host and raw-source mirror | an R2 API token for both buckets, in repository secrets (one-time setup) | release workflow |
| Zenodo archive and DOI | a Zenodo account linked to the GitHub repository (one-time setup) | maintainer |
| Hugging Face mirror | a Hugging Face write token for the dataset repo, in `HF_TOKEN` | maintainer |

Never commit a token, and never put one in a workflow file or a script argument; the R2 token lives only in the repository's Actions secrets. `scripts/publish_huggingface.py` reads its token only from the `HF_TOKEN` environment variable.

## 1. Prepare

1. Make sure `main` passes CI (tests, black, ruff, mypy).
2. Set the version in `pyproject.toml`, `src/openspeclib/__init__.py` and `CITATION.cff` (`version`, and `date-released` on the day of release).
3. In `CHANGELOG.md`, replace `Unreleased` in the version's heading with the date (for example `## [0.2.0] - 2026-11-02`), change its compare link at the bottom from `...HEAD` to `...v0.2.0`, and add a fresh `## [Unreleased]` section with a `[Unreleased]: …/compare/v0.2.0...HEAD` link.
4. Update the counts table in `README.md` (marked `<!-- counts: updated at release build -->`). For a collection released for the first time, add its row there and take it out of the README's "Loaders also exist" sentence, and set its status in [`docs/spec/collections.md`](spec/collections.md) to `released` with the release it first appears in. The release workflow's `all` source list (`.github/workflows/build-release.yml`, step "Determine sources") names the collections a release includes.
5. Merge these changes to `main`. Do not change `OPENSPECLIB_VERSION` in `viewer/src/constants/urls.ts` to the new version yet: a merge that touches `viewer/**` triggers the viewer deployment, which fails while the release is not published (on GitHub, and on R2 when it is configured). Change it after the release workflow has finished (step 7).

## 2. Build

The **Build and Release Spectral Library** workflow (`.github/workflows/build-release.yml`) is started by hand: **Actions → Build and Release Spectral Library → Run workflow**, with the version (for example `0.2.0`). It:

1. runs the tests;
2. downloads and ingests each source;
3. runs `openspeclib combine`, which writes one Format v1 collection file per collection, the index file `openspeclib-index.parquet`, `id-migration.csv` and `checksums.txt`;
4. runs `openspeclib validate --profile openspeclib`, which checks the conformance rules and the OpenSpecLib quality profile. Any error stops the build. A spectrum is exempted only by an allowlist entry with a written reason. The report is saved as `validation-report.json`;
5. adds `validation-report.json` to `checksums.txt` (the SHA-256 of every release file, in `sha256sum` format) and verifies every checksum.

To build locally instead, run the same commands (see the README) and put the release files flat in one directory, for example `build/release/`. Check the checksums before publishing anything:

```bash
cd build/release && sha256sum --check checksums.txt
```

### Sources without automatic download (raw-source mirror)

The runner cannot download GHISA (LP DAAC requires an Earthdata login), RELAB, ASU TES or Bishop (placed by hand). Before its download step, the release workflow copies each of these sources that the run includes from a private R2 bucket, `raw-spectral-libraries`. The prefix `<source>/` in the bucket becomes `./raw/<source>/`, so upload a source's files laid out the way `openspeclib ingest --input raw/<source>` reads them. The download step then checks them: `openspeclib download --source ghisa` compares each GHISA file with the SHA-256 pinned in the loader (`GHISA_SHA256` in `src/openspeclib/loaders/ghisa.py`) and stops the build if a file is missing or differs. If the mirror is not configured, the step prints a warning and the build uses whatever the Actions cache restored. GitHub evicts a cache after 7 days without use, so a later run would fail.

Keep this bucket private: do not connect a custom domain or enable the `r2.dev` URL. Its files are build inputs. Only the collections built from them are published, under each collection's own licence. Upload only files whose terms let the project keep a copy; NASA's EOSDIS data policy puts no restriction on GHISA.

One-time setup:

1. **Bucket.** `raw-spectral-libraries`, with public access left off.
2. **Files.** Check the files locally first: `openspeclib download --source ghisa --target build/raw/ghisa` must report the directory without an error. Then, in the bucket, **Objects → Upload**, into a folder `ghisa`, upload `GHISACONUS_2008_001_speclib.csv`, `GHISACASIA_EO1_Hyperion_2007_001.xlsx`, `GHISACASIA_Spectroradiometer_2006_001.xlsx` and `GHISACCVDESIS_2021_001_speclib.xlsx`. With the AWS CLI and a write token for this bucket: `aws s3 cp build/raw/ghisa/ s3://raw-spectral-libraries/ghisa/ --recursive --endpoint-url https://<account id>.r2.cloudflarestorage.com`.
3. **Access.** The step uses the data host's R2 token (`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`; "R2 data host", step 5), so that token must cover this bucket as well as the data bucket. Only this step of the build job is given it. To use a bucket with another name, set the repository variable `R2_RAW_BUCKET`; it defaults to `raw-spectral-libraries`.

A new GHISA version comes with new file names and checksums. Update `GHISA_FILES` and `GHISA_SHA256`, then upload the new files to the mirror.

## 3. GitHub Release

The workflow creates the git tag `v<version>` and a GitHub Release with the release files as assets and generated release notes. Check the release page:

- every collection file, the index file, `id-migration.csv`, `validation-report.json` and `checksums.txt` are attached;
- the notes give the right counts and link to the specification at the tag.

Asset URLs have the form `https://github.com/null-jones/openspeclib/releases/download/v<version>/<file>`. Do not replace assets on a published release; publish a new version instead, so a URL always returns the same bytes.

## 4. R2 data host

The viewer reads release files from a Cloudflare R2 bucket, not from GitHub Pages. DuckDB-WASM reads single spectra with HTTP Range requests, and both GitHub Pages and the Cloudflare proxy in front of `elliej.dev` break those (gzip slices, and HEAD responses without `Content-Length`). R2 serves files exactly as uploaded.

Each release lives under its own prefix, `v<version>/`, with the same file names as the GitHub Release: `https://<data host>/v0.2.0/ecosis.parquet`. Files are uploaded with `Cache-Control: public, max-age=31536000, immutable` and are never replaced.

**Each release (automatic):** the release workflow ends with a `publish-r2` job (`.github/workflows/publish-r2.yml`). It downloads the GitHub Release's files, checks them against `checksums.txt`, uploads them to `v<version>/` (`checksums.txt` last, as the "complete" marker), and runs `scripts/check_data_host.sh` against the public URL. The job is skipped while the `R2_BUCKET` variable is unset. It refuses to overwrite a release that is already complete in the bucket with different checksums; a re-run for an identical, complete release uploads nothing, and a partial upload is redone.

To publish an existing release (for example the first one after this setup, or after a failed job): **Actions → Publish Release Data to R2 → Run workflow**, with the version.

### One-time setup

1. **Bucket.** In the Cloudflare dashboard, **R2 Object Storage → Create bucket**, for example `openspeclib-data`. The default location and the Standard storage class are fine.
2. **Public access through a custom domain.** In the bucket, **Settings → Custom Domains → Connect Domain**, for example `data.elliej.dev` (the zone is already on Cloudflare, so the DNS record is created for you). Do not use the `r2.dev` URL for the site: it is rate-limited and meant for testing.
3. **CORS.** The viewer reads the bucket from another origin, and sends a `Range` header, so the bucket needs a CORS policy. In the bucket, **Settings → CORS Policy → Add CORS policy**, and paste:

   ```json
   [
     {
       "AllowedOrigins": ["https://elliej.dev", "http://localhost:5173", "http://localhost:4173"],
       "AllowedMethods": ["GET", "HEAD"],
       "AllowedHeaders": ["Range"],
       "ExposeHeaders": ["Content-Length", "Content-Range", "Content-Encoding", "Accept-Ranges", "ETag", "Last-Modified"],
       "MaxAgeSeconds": 86400
     }
   ]
   ```

   The localhost origins are for `npm run dev` (5173) and `scripts/deploy_local.sh` (4173) with `VITE_DATA_BASE_URL` set; leave them out if you do not need them. The policy allows only `https://elliej.dev`, so the site must not be reachable over plain `http://`: in Cloudflare, turn on **SSL/TLS → Edge Certificates → Always Use HTTPS**. A visitor on `http://elliej.dev` would otherwise be refused by CORS.
4. **No security challenges on the data host.** Cloudflare's bot protection must never challenge requests to the data host. The viewer's `fetch` and DuckDB requests, DuckDB or Python reading the data, and the workflows' checks from GitHub's runners cannot solve a challenge; a challenged request fails with `403` and `cf-mitigated: challenge`.
   - **Bot Fight Mode** (**Security → Bots**) is zone-wide and, on the Free plan, cannot be skipped for one host: turn it **off**. It challenged GitHub's runners (`curl`, Microsoft ASN) on the first publish. Turn off **Block AI bots** there as well if it is on.
   - On a paid plan with Super Bot Fight Mode instead, or for any other security feature (managed rules, custom rules, Security Level, Browser Integrity Check), add a WAF custom rule (**Security → WAF → Custom rules**) with expression `(http.host eq "data.elliej.dev")`, action **Skip**, skipping every component offered, placed first.

   If a check fails with `cf-mitigated: challenge`, `scripts/check_data_host.sh` prints the `cf-ray`; **Security → Events** shows which feature issued the challenge.
5. **API token.** **R2 Object Storage → Manage API tokens → Create API token**: permission **Object Read & Write**, applied to the `openspeclib-data` bucket and the raw-source bucket `raw-spectral-libraries` (see "Sources without automatic download"). Copy the **Access Key ID** and **Secret Access Key** (shown once) and the **account ID** (in the endpoint `https://<account id>.r2.cloudflarestorage.com`). A token created elsewhere (**My Profile → API Tokens**) shows only a token value; for one with R2 permissions, the Access Key ID is the token's id (`result.id` from the `tokens/verify` API) and the Secret Access Key is the SHA-256 hash of the token value.
6. **GitHub configuration.** In the repository, **Settings → Secrets and variables → Actions**:
   - secrets: `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`;
   - variables: `R2_BUCKET` (`openspeclib-data`) and `DATA_BASE_URL` (`https://data.elliej.dev`, no trailing slash);
   - optional variable `VIEWER_ORIGIN`: the origin the viewer is served from, for the deployment's CORS check. Without it the check uses the GitHub Pages origin, upgraded to `https://` (GitHub reports `http://` for a custom domain whose HTTPS Cloudflare provides).
7. **Upload the current release:** **Actions → Publish Release Data to R2 → Run workflow** with the version the viewer serves (`OPENSPECLIB_VERSION`).
8. **Redeploy the viewer:** **Actions → Deploy Viewer to GitHub Pages → Run workflow**. With `DATA_BASE_URL` set, the deployment first runs `scripts/check_data_host.sh` (including CORS for the site's origin), then builds the viewer with `VITE_DATA_BASE_URL` and no longer bundles the data into the site.

Check a host by hand at any time; it fails on missing `Content-Length`, gzip-encoded responses, broken Range requests, security challenges or missing CORS:

```bash
scripts/check_data_host.sh https://data.elliej.dev 0.2.0 https://elliej.dev
```

Removing the `DATA_BASE_URL` variable and redeploying puts the viewer back on data bundled into GitHub Pages.

## 5. Zenodo (DOI)

Zenodo archives each GitHub Release and gives it a DOI through Zenodo's GitHub integration.

**One-time setup (manual, maintainer):** sign in to Zenodo with GitHub, open *GitHub* in the Zenodo account settings, and switch on `null-jones/openspeclib`. From then on, every published GitHub Release triggers an archive. Zenodo reads the record's metadata (title, creators, licence, keywords) from `.zenodo.json` in the repository root.

**Each release:**

1. After the GitHub Release is published, check on Zenodo that a new version appeared under the OpenSpecLib record, with the right version and metadata.
2. Note the DOIs. Zenodo issues a *concept DOI* (always resolves to the latest version, the same for every release) and a *version DOI* (this release only).
3. After the first release, add the concept DOI to `CITATION.cff` (`identifiers`, or `doi`) and to the README, in a follow-up pull request.

What Zenodo archives: the integration stores a snapshot of the **repository source** at the tag (code, specification, schemas, documentation), under the MIT licence. It does not copy the data files attached to the GitHub Release. The data stays under each source's own licence and is distributed through GitHub Releases and Hugging Face. Uploading the data to Zenodo as well would be a separate, manual deposit; it would have to state that each collection keeps its source's licence (`license` per row and in each file's footer), and should only be done for collections whose licences allow it.

## 6. Hugging Face mirror

`scripts/publish_huggingface.py` mirrors a release directory to a Hugging Face dataset repository. Each release goes into its own folder, `v<version>/`, in one commit, and that commit is tagged `v<version>`. The script refuses to upload if the folder or the tag already exists, so a published URL never changes. It also writes the repo's `README.md` (the dataset card) from the collection footers or the index file: collections, counts, licences, citations, file checksums and URLs.

**One-time setup (manual, maintainer):** create the dataset repository on Hugging Face. The script does not create repositories.

**Each release:**

1. Download the release assets from GitHub into an empty directory (or use your local build directory), and verify them with `sha256sum --check checksums.txt`.
2. Dry run. Nothing is uploaded and no token is needed. The script verifies `checksums.txt` and prints every file it would upload, with size and SHA-256, and the full dataset card:

   ```bash
   python scripts/publish_huggingface.py build/release --repo-id OWNER/NAME
   ```

   The version comes from the index file's footer (`release`); pass `--version 0.2.0` if the directory has no index file. Read the output: the file list and card are exactly what will be uploaded.
3. Upload (manual, needs a write token):

   ```bash
   read -rs HF_TOKEN && export HF_TOKEN   # paste a write token; it is not echoed or saved
   python scripts/publish_huggingface.py build/release --repo-id OWNER/NAME --yes
   ```

4. Check the dataset page, and that a file opens at its immutable URL:

   ```
   https://huggingface.co/datasets/OWNER/NAME/resolve/v<version>/v<version>/<file>
   ```

   The first `v<version>` is the tag (the revision); the second is the folder. Links using `resolve/main/v<version>/<file>` also keep working, because releases never overwrite each other's folders, but only the tagged form is pinned to one commit.

Run `python scripts/publish_huggingface.py --help` for all options.

The hand-written per-source cards that described the older standalone re-uploads (`huggingface_cards/`) have been removed; the script's generated card replaces them.

## 7. After the release

- Point the viewer at the new release. Publishing a release does not redeploy the viewer. Check that the release workflow's `publish-r2` job passed, then set `OPENSPECLIB_VERSION` in `viewer/src/constants/urls.ts` to the new version and merge it (the push to `main` deploys the viewer), or, if it is already set, run **Actions → Deploy Viewer to GitHub Pages → Run workflow** by hand. Then check that the viewer loads the new release.
- Announce the release with links to the GitHub Release, the Zenodo DOI and the Hugging Face dataset.

## If something goes wrong

- **The download step failed for a manual-download source:** for GHISA, the error names each missing file or each file whose SHA-256 differs from the pinned one. Upload the right files to `raw-spectral-libraries/<source>/` (see "Sources without automatic download") and run the workflow again. If the mirror step warned that it is not configured, check the `R2_*` secrets; an access error means the token does not cover the raw-source bucket.
- **The R2 upload failed:** fix the cause (often a missing secret or variable; the job names it) and run **Actions → Publish Release Data to R2** for the version. A partial upload is redone; a complete one is left as it is.
- **The R2 check failed with `HEAD answered 403` and `cf-mitigated: challenge`:** Cloudflare's bot protection challenged the runner. See "R2 data host", step 4, then re-run **Publish Release Data to R2**; the files are already uploaded, so it only re-runs the check.
- **A data error in a published release:** do not replace assets, the R2 folder or the Hugging Face folder. Fix it, publish a new patch release, and say in the changelog what was wrong and which versions are affected.
- **The Hugging Face upload failed:** the script uploads everything in one commit, so a failed upload leaves nothing behind. Run it again. If the commit succeeded but creating the tag failed, the script will refuse a re-run (the folder exists); create the tag `v<version>` on that commit by hand in the Hugging Face web interface or with `huggingface_hub`.
- **Zenodo did not archive the release:** check that the integration is still switched on for the repository, and look at the webhook deliveries in the GitHub repository settings. A missed release can be archived by a manual upload to the same Zenodo record as a new version.
