# Processing pipeline

This page describes how the OpenSpecLib collection is built from the source libraries: **download → ingest → combine → validate → release**. Each step is an `openspeclib` command. The release workflow (`.github/workflows/build-release.yml`) runs them in order; [publishing.md](publishing.md) covers the publishing steps after the build.

```bash
for source in usgs ecostress ecosis; do
  openspeclib download --source "$source" --target "raw/$source"
  openspeclib ingest --source "$source" --input "raw/$source" --output processed/
done
openspeclib combine --input processed/ --output release/
openspeclib validate release/ --profile openspeclib --report release/validation-report.json
```

## 1. Download

```bash
openspeclib download --source <source> --target raw/<source>
```

| `--source` | Collection id | Fetched from | Automatic |
|---|---|---|---|
| `usgs` | `usgs_splib07` | Hugging Face mirror of the unmodified USGS ScienceBase archive | yes |
| `ecostress` | `ecostress` | Hugging Face mirror of the JPL archive | yes |
| `ecosis` | `ecosis` | EcoSIS API, one JSON bundle per curated package | yes |
| `ossl` | `ossl` | Three compressed CSV tables on Google Cloud Storage | yes |
| `dlr_german_urban` | `dlr_german_urban` | Zenodo record 12192460 (ENVI library `DLR.sli`/`DLR.hdr` and `lut.csv`), MD5-verified | yes |
| `madlib` | `madlib` | 4TU.ResearchData (two CSV files and the ReadMe, checked against the published MD5s) | yes |
| `slum` | `slum` | Zenodo record 4263842 (two CSVs and the documentation PDF), MD5-verified | yes |
| `rgl_epfl` | `rgl_epfl` | RGL-EPFL material database: the `*_spec.bsdf` files of 12 paints, checked against their SHA-256 | yes |
| `brazil_coatings` | `brazil_coatings` | Mendeley Data record gnhjwsf6jf v2 ("download all" archive of about 62 MB; only the six `Raw diffuse reflectance_*.csv` files are extracted and checked against pinned SHA-256s) | yes |
| `relab` | `relab` | PDS Geosciences Node | no: place the files in the target directory |
| `asu_tes` | `asu_tes` | ASU spectral library | no: place the files in the target directory |
| `bishop` | `bishop` | SETI Institute | no: place the files in the target directory |
| `ghisa` | `ghisa` | NASA Earthdata / LP DAAC (Earthdata login) | no: place the four product files in the target directory; `download` lists them |

Downloads skip files that are already complete, so a re-run fetches only what is missing. The EcoSIS downloader retries rate limits and server errors, and never leaves a partial bundle; see [ecosis-curation.md](ecosis-curation.md#download).

## 2. Ingest

```bash
openspeclib ingest --source <source> --input raw/<source> --output processed/
```

Each source has a loader in `src/openspeclib/loaders/` that implements `BaseLoader` and yields `SpectrumRecord` objects. Ingest writes two files:

- `{collection}.jsonl`: one record per line;
- `{collection}.collection.json`: the footer metadata (the `collection` object and, for aggregated collections, the `datasets`).

Both are written as `.part` files and renamed only when the run succeeds. A loader may skip a file it cannot interpret, but it counts skips that would leave the collection incomplete in `fatal_error_count`. If that count is above zero, ingest deletes its output and exits 1. So does an EcoSIS ingest that is missing a curated, non-excluded package. Deleting the output includes the `{collection}.jsonl` and `{collection}.collection.json` of any previous run, so `combine` cannot pick up a stale collection; an ingest that finds no spectra at all does the same, but warns and exits 0. An ingest interrupted by an exception leaves a previous run's pair untouched.

### Rules every loader follows

- **Ids.** `id` is `{collection}:{local_id}`. The local id is the upstream id with characters outside `[A-Za-z0-9._~-]` replaced by `_` (`loaders.base.make_local_id`). `original_id` keeps the upstream id unchanged.
- **Missing values** become NaN (`loaders.base.mask_invalid_values`): source sentinels, non-numeric values, and any finite value with magnitude above 1e10.
- **Scale.** Reflectance, transmittance and emissivity are divided to fractions using the scale the source states. The divisor is recorded in `extra.source_reflectance_divisor`.
- **Units.** Wavelengths stay in the source's unit.
- **Axes.** Format v1 needs a strictly monotonic axis (rule F8). A source axis with overlapping detectors is sorted, with values moved along (`loaders.base.sort_by_wavelength`); `extra` records `bands_reordered_by_wavelength` and `source_band_order`. When two bands have the same wavelength one is kept (the first with a finite value, so a NaN band never displaces a measured one) and `extra` records `duplicate_wavelength_bands_dropped` and `duplicate_wavelength_band_count`.
- **Geometry from evidence.** `geometry` is set only from something the source states: a header, a filename code backed by the source's documentation, or package metadata. The evidence is recorded with the rule (see below). Otherwise it is `unknown`.
- **Generators.** Loaders yield records one at a time, so large sources need not fit in memory.

### USGS Spectral Library Version 7 (`usgs_splib07`)

- **Included:** the measured spectra of splib07a. The oversampled splib07b copies, the spectra convolved or resampled to other instruments, and the error-bar files are derived from the same measurements and are left out (`inclusion: subset`).
- **Values:** single-column ASCII files; the wavelength and bandpass axes are in shared files per spectrometer. Values are already fractions. The deleted-channel marker −1.23e34 becomes NaN, and `extra.source_missing_band_count` records how many.
- **Quantity:** from the filename's data-type token. `AREF`, `RREF` and `RTGC` are reflectance; `TRAN` is transmittance.
- **Geometry:** `src/openspeclib/loaders/usgs_geometry.py` applies named rules based on the spectrometer code and, for the Beckman and ASD instruments, the spectrum's own description in the archive's `HTMLmetadata/` folder. The evidence is Kokaly et al. (2017), USGS Data Series 1035, which ships in the archive:
  - Nicolet (`NIC4`): biconical (DS1035 p. 7).
  - AVIRIS: hemispherical-conical (p. 7).
  - ASD: biconical in the laboratory (lamp and fibre probe, p. 4); hemispherical-conical in the field under natural light (p. 7). Laboratory or field is read from the description, the chapter, or a powder or sieved size fraction in the title.
  - Beckman: biconical for powders in a sample cup; bihemispherical for rock surfaces placed over the integrating-sphere port (p. 4).
  - A spectrum measured with a field spectrometer and convolved to AVIRIS channels (its description says so) follows the field-spectrometer rules, not the AVIRIS one, and has `measurement_instrument_type` `field_spectrometer`.
  - `unknown` when none of these establishes the setup, for `TRAN` spectra, and for computed spectra.
  - A few named exceptions override these rules, each with the evidence quoted in `usgs_geometry.py`. One gives `hemispherical_conical` (a Beckman-coded spectrum that its description says is an average of field spectra); the others give `unknown`.
  - The rule that fired is in `extra.geometry_rule` (for example `nicolet_bcrf`, `beckman_surface_over_port`, `asd_setup_not_stated`), so each value can be traced to its evidence.
- **Processing flags:** `simulated` for spectra the description says were calculated or computed (computed mixtures); `interpolated` where the description says the original data were interpolated; `resampled` where it says the spectrum was convolved to another instrument's channels (`extra.resampled_to_channels_of` names the channel set); `scaled_to_reference_level` for Nicolet reflectance spectra.
- **Names:** from the SPECPR record title on the first line of each data file (`Topaz Little_3_Mine_#41  BECKb AREF`). DS1035 describes it as "a short sample name and a unique sample identifier number/code", separated by a space; the filename writes that space as `_`, so it cannot show where the name ends. The first title word is `material_name` and the rest is `sample_id`: "Topaz" with sample id `Little_3_Mine_#41`, not "Topaz Little". The spectrum's HTMLmetadata page refines this. Its `TITLE` joins a name the record title splits ("Samarium Oxide"). Its `SAMPLE_ID` moves an id written onto the name into `sample_id` (`Vermillion_GDS779`) and supplies the id when the title has none (`1-2-3-Trimethylbenzene 85K` gets `SA-T73202`). Lower-case words between the name and that id belong to the name ("Iron oxide #4820"); when the id is not in the title, title words that `SAMPLE_ID` gives as material rather than id belong to the name (`BHVO-2F+7% Decane` with `SAMPLE_ID` `BHVO-2F, Decane SA-30550` is "BHVO-2F + 7% Decane" with sample id `SA-30550`). A supplier catalogue number written onto the name is the sample id (`Iron_Powder_SA-267953 <10 um` is "Iron Powder", `SA-267953_<10_um`). A measurement temperature goes to `extra.sample_temperature_k` rather than `sample_id` when it is a title word of its own (`85K`, `T~77K`) or is written onto a frost or grain-size descriptor (`MedFrost85K`, `fine fr86K`, `<75um85K`, whose descriptor stays in `sample_id`). A heating temperature (`Htd16hr 480K`) stays in `sample_id`, and so does a temperature glued to any other word. Names the USGS abbreviated to fit the 40-character title (DS1035 appendix 2) are kept as written.
- **Category:** from the chapter directory. The Liquids chapter is split into `water` and `snow_ice`. Chapter S ("Soils and Mixtures", whose HTMLmetadata document almost every sample as a mixture) is classified per spectrum from the title and description, with the rule in `extra.category_rule`. Laboratory mixtures (`AMX` series, samples made from pure phases) and coatings or precipitates on a substrate are `mixture`. A rock named in the title, or a description that says the sample is or was taken from a rock, is `rock`. Sands and playa surfaces are `soil`. A title naming one mineral whose description says the sample is that mineral ("Weathered Pyrite from …") or phases of that one mineral group ("contains two alunite phases") is `mineral` (`chapter_s_single_mineral`). Anything else stays `mixture`. In the other chapters, computed mixtures (`computed_mixture`) and measured laboratory mixtures (`laboratory_mixture`: an `AMX` title token, or a description of a sample prepared by mixing, e.g. antigorite with dry grass in chapter V, basalt BHVO-2F with an organic compound in chapter O, montmorillonite with a solvent in chapter A) get `mixture`, and a title that names one rock and nothing else (the unmixed basalt BHVO-2F reference in chapter O) gets `rock` (`rock_in_title`). The rule is kept in `extra.category_rule` and the chapter's category in `extra.original_category`. The 0% member of a laboratory mixture series (every component after a `+` is 0%, e.g. `Vermiculite+0wt%amph._GDS327`, the pure vermiculite of the vermiculite + amphibole series) is not a mixture: it keeps its chapter's category, with `extra.category_rule` `zero_fraction_reference`.

### ECOSTRESS (`ecostress`)

- **Values and quantity:** every file states its quantity and scale in the `Y Units` header, for example `Reflectance (percent)`. The loader accepts one quantity followed by `(percent)`, `(percentage)` or `(%)`, tolerating the archive's misspellings, and divides by 100. The same header sets `quantity`. A file whose `Y Units` is missing or unrecognised is rejected, and ingest fails.
- **Percent headers on fraction data:** some USGS Perkin-Elmer/Nicolet rock spectra say `percent` but hold fractions. A "percent" spectrum whose axis reaches below 2 µm but whose 90th-percentile level is 1.5 or less is taken to be fractions and not divided: no genuine percent VSWIR spectrum in the archive is that dark, while thermal-only spectra (dark meteorites near 1 %) are exempt. `extra` records `source_reflectance_divisor` 1, `declared_value_scale`, `value_scale_rule` and `source_value_level_p90`, and `quality_notes` says why.
- **Category:** from `Type`, unless `Class` itself names a more specific category (`Soil` / `Lunar` is `lunar`; `Water` / `Snow`, `Ice` or `Frost` is `snow_ice`), in which case `extra.original_category` keeps the `Type` category. `Type` and `Class` are kept verbatim in `extra.source_type` and `extra.source_class`; `material_subcategory` is the `Subclass` (or the `Class` when there is no `Subclass` key).
- **Geometry:** from the `Measurement` header, for reflectance only:
  - "Hemispherical reflectance" and "Directional hemispherical reflectance": `directional_hemispherical` (integrating-sphere laboratory spectrometers).
  - "Bidirectional reflectance": `biconical`. These are laboratory lamp-and-probe or FTIR-attachment measurements, which older libraries call bidirectional (spec section 5). The header's own wording is kept in `extra.source_geometry_term`.
  - Plain "Reflectance", transmittance spectra, and spectra spliced from segments with different geometries: `unknown`.
- **Sample description:** the `Description` header. The ECOSTRESS conversion appended parts from other ASTER fields to it ("Sample was …", "Particle size was …", "Collected by …", "Original ASTER Spectral Library name was …"), often with no separator ("white limestoneSample was Whole rock chips"). Each appended part is separated by ". ", or by a space after text already ending in a full stop. The rest of the text is kept as written.
- **Instrument and laboratory:** from the filename tokens (`<…>.<lab>.<instrument>.spectrum.txt`). Spectra joined from a dispersive VSWIR and a Nicolet TIR measurement have the `spliced` processing flag.

### EcoSIS (`ecosis`)

An aggregated collection: each EcoSIS package is a dataset with its own licence and citation. Which packages are included, and how, is set per package in `src/openspeclib/loaders/ecosis_datasets.json` and explained in [ecosis-curation.md](ecosis-curation.md). That page also covers the scale inference, the masking window, duplicates, and the `setup` blocks that give each package's geometry and instrument with their evidence.

### RELAB (`relab`, not in releases)

- Files placed by hand. `inclusion` is `subset`, because completeness depends on what was downloaded.
- Spectra from RELAB's bidirectional spectrometer (BD-VNIR) are `bidirectional`, with the incidence and emission angles in `extra` (`incidence_angle_deg`, `emission_angle_deg`; RELAB's standard angles as `nominal_*` keys when the header lacks them).
- FTIR spectra, and spectra spliced from BD-VNIR and FTIR segments (flagged `spliced`), are `unknown`.

### ASU Thermal Emission Spectral Library (`asu_tes`, not in releases)

- Emissivity on a wavenumber axis (`cm-1`). Geometry is `directional` (emission viewed from above, ratioed to a blackbody, with no illumination geometry), and `measurement_reference` is `blackbody`.

### Bishop Spectral Library (`bishop`, not in releases)

- Reflectance. Geometry is `unknown`: the spectra come from more than one setup, and the files name neither instrument nor geometry.
- The wavelength unit is inferred from the axis range (values above 100 mean nm).

### OSSL (`ossl`, not in releases)

- One record per sample and technique: VisNIR reflectance (`nm`, local id `{uuid}_vnir`) and MIR absorbance (`cm-1`, `{uuid}_mir`). MIR absorbance is decadic, derived from reflectance, and not rescaled; its records carry `absorbance_from_reflectance` in `measurement_processing`.
- Each contributing soil library (KSSL, AfSIS, ICRAF-ISRIC, NEON, LUCAS, …) is a dataset. Licence CC-BY-4.0.
- Geometry is `unknown`: the contributing laboratories used different setups, and the tables carry no per-spectrum geometry.

### DLR German urban image library (`dlr_german_urban`)

- Image spectra: single HyMap pixels of urban surface materials from airborne scenes of Dresden, Potsdam and Munich, read from the ENVI library with the `openspeclib convert` ENVI reader. Wavelengths stay in `um` (113 bands, 0.455–2.449 µm; the source axis already leaves out the water-vapour regions, so there are no bad bands to mask). The header's `fwhm` (a uniform 0.015 µm) goes to `bandpass_fwhm`.
- Reflectance: the header states `reflectance scale factor = 1.0` and the values are fractions, so they are not rescaled; `extra.source_reflectance_divisor` is 1. The loader fails if the data's median is not a fraction.
- Geometry `hemispherical_directional`, instrument type `imaging_spectrometer`: atmospherically corrected pixels of sunlit scenes are hemispherical-directional reflectance factors, the rule used for satellite surface-reflectance pixels. `extra.geometry_rule` gives the evidence: the Zenodo record, Heiden et al. 2007 (empirical line calibration of the 1999 Dresden and Potsdam scenes, MODTRAN-based correction of the 2000 and 2003 Dresden scenes) and Jilge et al. 2017 (ATCOR-4 with nadir normalisation for Munich).
- Material category from the GENLIB material group of each class code (Mineral → `soil`; Plastic, Ceramic, Metal → `man_made`; Vegetation; Water). The class code, its description and the three source label sets (`eagle_lcc`, `genlib_material_group`, `genlib_artificial_material_type`) are kept in `extra`. A spectrum whose header labels disagree with `lut.csv`, whose class is unknown, or whose name repeats another's id is rejected and fails the ingest.
- `original_id` is the header's spectrum name verbatim (`rtil   [12]`; the last name of each class lacks its `]`, flagged `extra.source_name_missing_closing_bracket`); the local id is `{code}_{index}`. Spectra whose values are identical to others of the same class are all kept and list each other in `extra.identical_values_original_ids`. The scene (city and date) of a spectrum is not recorded in the source.

### MADLib (`madlib`)

- One record per sample, local id `{DatasetNumber}_{SampleNumber}`: MADLib's `Mean` row, flagged `averaged`, with the sample's `StDev` row as `values_stddev`, or its `Single` row for samples without replicates. `Median` rows and `Mean` rows in which every band is NaN are left out (`inclusion: subset`). Each of MADLib's 13 source datasets is a dataset (`ds01` to `ds13`). Licence CC-BY-4.0.
- Reflectance in nm, stored as published: MADLib states no unit, but its values are fractions (the whole file lies between about −0.02 and 1.96; white pellets and panels reach 0.9–1.0), so `extra.source_reflectance_divisor` is 1. The NaN padding to MADLib's common 280–2500 nm axis is trimmed at either end; nothing is resampled.
- Geometry comes from each sample's own setup metadata (`Setting`, `Lighting`, `FoV (deg)`; ESSD section 2.4.6), recorded in `extra.geometry_rule`: indoors under halogen lamps with a stated field of view is `biconical` (`indoor_lamp_conical_view`), outdoors under sunlight with a stated field of view is `hemispherical_conical` (`outdoor_sun_conical_view`), anything else `unknown`. `measurement_reference` comes from the `Reference Standard` panel (`spectralon`, `barium_sulfate`, `ptfe`).
- Plastics and other debris are `man_made`, with the polymer (or object type) as subcategory; wood and cork are `npv`, a background measured under water is `water`, and a dry background or reference panel is `other`. Polymer, object, colour, size, weathering, aqueous state (dry, wet, floating, submerged), water type and the rest of the per-sample metadata are in `extra`; MADLib's ">50% NaN" flag is also in `quality_notes`.
### Brazilian coatings (`brazil_coatings`, not in releases)

- Six CSVs (`nm, %R`, 1126 rows, 2500 to 250 nm, 2 nm), one per sample: five paints on ABNT 1020 steel (black and white common acrylic, three white high-reflectance composite paints) and the uncoated plate. Sample colour, paint type and approximate thickness come from the Data in Brief article.
- Values are percent reflectance (the header says `%R`) and are divided by 100 (`extra.source_reflectance_divisor = 100`). The axis is stored ascending (`extra.source_axis_order`).
- Geometry is `directional_hemispherical`: the article uses a PerkinElmer Lambda 1050 with a 60 mm integrating sphere (ASTM E903); the evidence is in `extra.geometry_evidence`. The article does not state the reference standard, so `measurement.reference` is empty and `extra.reference_standard_stated` is false.
- A missing, unexpected or malformed CSV is logged and counted in `fatal_error_count`, so ingest fails.

### SLUM (`slum`)

- Two wide CSVs (a `wavelength` column, then one column per sample): short-wave reflectance (`LUMA_SLUM_SW.csv`, `nm`, percent, divided by 100 with `extra.source_reflectance_divisor` = 100) and long-wave emissivity (`LUMA_SLUM_IR.csv`, `um`, already a fraction). The loader checks that each axis lies in its documented range and that each spectrum's values agree with the stated scale, and fails the ingest otherwise.
- One record per sample and region: `slum:{sample}_sw` and `slum:{sample}_lw`. Both share `original_id` and `sample_id` (the upstream sample id, e.g. `L001u`) and point to each other through `extra.paired_spectrum_id`.
- Sample metadata (class, material, colour, status, dimensions) is transcribed from the data sheets of the SLUM documentation into `src/openspeclib/loaders/slum_samples.json`. All samples are urban construction materials: `material_category` is `man_made`, with the sheet's class in `material_subcategory`.
- Every spectrum is the average of the laboratory measurements of the sample (documentation, page 3): processing flag `averaged`, venue `laboratory`.
- Short-wave geometry is `biconical`: the authors call their laboratory spectra "bi-conical reflectance observations" (EMS2013-243). Instrument: SVC HR-1024 (`field_spectrometer`). `extra.geometry_rule` and `extra.source_geometry_term` record the evidence.
- Long-wave geometry is `directional`: emissivity from a portable MIDAC FTIR calibrated against blackbodies (`ftir`, `measurement_reference` `blackbody`), as for `asu_tes`.
- The download fetches the three files of the record, checks each against the size and MD5 that Zenodo publishes, writes atomically and skips files already complete.
### RGL-EPFL paints (`rgl_epfl`, not in releases)

The RGL-EPFL Material Database publishes, per material, a spectral BRDF (360-1000 nm, 195 wavelengths) measured with a gonio-photometer. OpenSpecLib stores spectra, so each of 12 paints is stored as **directional-hemispherical reflectance**, computed from the BRDF. The download fetches only the `*_spec.bsdf` files of those paints (never the `.pickle` files), checked by size and SHA-256. The files are parsed by the loader's own bounds-checked reader (`loaders/rgl_epfl_bsdf.py`), following the authors' reference loader, [rgl-epfl/brdf-loader](https://github.com/rgl-epfl/brdf-loader).

- **Integral.** For one incidence direction, rho(lambda) = integral over the outgoing hemisphere of f_r(wi, wo, lambda) cos(theta_o) dwo. It is evaluated with the midpoint rule on a 512 x 1024 grid over the half-vector coordinates of the file's parameterization (dwo = 4 (wi.wm) dwm), counting only directions above the horizon.
- **Records.** One per paint and incidence angle, `rgl_epfl:{material}_0deg` and `_45deg`; both share `original_id` (the database's material name). 0 degrees is a stored incidence slice; 45 degrees lies between two, which the file's model interpolates linearly (`extra.incidence_interpolated`, `extra.incidence_slices_used_deg`).
- **Labels.** `quantity` `reflectance`, `geometry` `directional_hemispherical` (what the integral is), `measurement_processing` `integrated_from_brdf`: a flag of this collection meaning the values were computed by integrating a measured BRDF over the outgoing hemisphere. They are not `simulated`. `measurement_date` is the start date on the material's page.
- **Accuracy**, measured on synthetic files with known answers (`tests/test_rgl_epfl_bsdf.py`): quadrature error about 1e-4 absolute or less (per spectrum in `extra.integration`); error from interpolating the file's tables about 0.1 % of the value for a diffuse (Lambertian) surface at a stored angle and 0.3 % between angles 11 degrees apart; for a glossy lobe 0.4 %, 0.7 %, 1.7 % and 4.9 % of the lobe's reflectance at half-vector widths of 11.5, 5.7, 2.9 and 1.1 degrees, so a very sharp highlight would carry the larger figures. These bounds cover the integration only, not the measurement.
- **Independent check.** The evaluation code is a port, so it was compared with another implementation: the same integral computed by Monte Carlo (400,000 directions) through Mitsuba 3's own reader of these files (`measured` BSDF). For all 12 paints, at 0 and 45 degrees and at 450, 550, 650 and 850 nm (96 values), the two agree within Mitsuba's sampling error, which is below 0.001 for the smooth paints and up to 0.008 for the metallic one. The near-infrared drop of the gray ceiling paint is present there too, so it is in the source data.
- **Measurement noise.** Nothing is smoothed or masked. The source is noisier below about 400 nm and above about 750 nm; in the worst case seen (`laika_ceiling_paint_18_gray` at 0 degrees) the near-infrared values of a neutral gray paint drop from about 0.14 to near 0, while its 45-degree spectrum stays near 0.19. Every record says so in `quality_notes`.
- **Selection.** The 12 isotropic materials whose description says paint; the collection's `inclusion_notes` lists them and what was left out.

### GHISA (`ghisa`)

The USGS Global Hyperspectral Imaging Spectral-library of Agricultural crops, from NASA LP DAAC. LP DAAC needs an Earthdata login, so the four files are placed by hand; `openspeclib download --source ghisa` checks that they are there and are the published V001 files (SHA-256), and otherwise lists them with their product pages. The release workflow copies them from a private mirror ([publishing](publishing.md)). Each file is a dataset: `GHISACONUS` (EO-1 Hyperion, conterminous US, 2008–2015), `GHISACASIA_Hyperion` (EO-1 Hyperion, Uzbekistan, three 2007 scenes), `GHISACASIA_Spectroradiometer` (field ASD spectra, Uzbekistan, 2006–2007) and `GHISACCVDESIS` (DESIS on the ISS, California's Central Valley, August 2021–2023). Reading the `.xlsx` files needs `openpyxl` (in the `build` and `dev` extras). The evidence for each point below is quoted in `src/openspeclib/loaders/ghisa.py`.

- **Scale.** Hyperion and DESIS values are percent surface reflectance (GHISACONUS processing code multiplies by 100; GHISACASIA ATBD "surface reflectance (%)"; GHISACCVDESIS user guide "percent surface reflectance (0-100%)") and are divided by 100. The ASD spectra are already fractions and are not rescaled. Every spectrum is checked against its product's scale, and a mismatch fails the ingest.
- **Wavelengths.** GHISACONUS column labels (`X427` …) and the ASD and DESIS wavelength rows are kept as published (nm). The GHISACASIA Hyperion sheets name Hyperion band numbers; these become the nominal band centres from GHISA's own processing code (they agree with the GHISACONUS labels to within 0.5 nm), with the band numbers in `extra.hyperion_bands`.
- **Missing and invalid bands.** `NA` and blank cells are NaN (`extra.source_missing_band_count`); in GHISACONUS these are the noisy bands the ATBD removed. ASD values of exactly 0 are fills (runs over whole detector ranges and water bands) and are masked. After scaling, values outside the reflectance warning window (−0.05 to 1.2) are masked: ASD water-absorption spikes and DESIS edge bands at 403–410 nm overcorrected to −73 %. `extra.masked_bands` lists each masked band with its source value.
- **Geometry.** Hyperion and DESIS pixels are surface reflectance of sunlit ground seen from orbit: `hemispherical_directional`, with the reason in `extra.geometry_rule`. The GHISACASIA documents do not describe the ASD foreoptic or illumination, so the ASD spectra are `unknown`.
- **Processing.** GHISACONUS spectra are flagged `smoothed` (3-band moving average); the ASD spectra `resampled` (1 nm averaged to 10 nm).
- **Material.** Crops are `vegetation` with the source's crop label as the name. The DESIS `fallow` and `other` classes are land-cover classes of the Cropland Data Layer, not crops, and are `other` with the class in `material_subcategory`.
- **Metadata in `extra`.** Crop label, growth stage and FAO agroecological zone (GHISACONUS), Hyperion scene id, study area and plot id, ASD day of year and corrected plot id, coordinates as `latitude`/`longitude`. The 2007 ASD sheets give UTM metres under `Lat`/`Long` without a zone; they are kept as `utm_northing_m`/`utm_easting_m`.
- **Left out.** One ASD column (`Cotton_Reflectance_Kuva_2006` column BI) has no `Reflectance` header and no usable spectrum; columns like it are excluded. Three labelled ASD spectra are also left out by id, because each is unusable as a whole rather than band by band: `Wheat_Reflectance_Galaba_2006/W3B/127` (flat at 0.85–1.2, like a reference panel), `Cotton_Reflectance_Kuva_2006/C5A/221` (near-infrared plateau of 1.26–1.34) and `Wheat_Reflectance_Gal&Kuv_2007/GW2B/233` (no red absorption, 0.8–0.96 from 801 to 1651 nm). They are listed rather than caught by a threshold, since healthy cotton canopies also reach 0.95 in the near infrared. The dataset and collection are marked `subset`, with each left-out spectrum and its reason in `inclusion_notes`.

## 3. Combine

```bash
openspeclib combine --input processed/ --output release/ [--release VERSION]
```

Combine reads every `{collection}.jsonl` with its `{collection}.collection.json` and writes the release directory:

1. **One collection file per collection**, through `openspeclib.storage`. Rows are sorted by `id`, in row groups of 100, with BYTE_STREAM_SPLIT and zstd on the array columns (recommendations R1–R3). Only extension columns that hold values are written, and only their extensions are declared. Datasets with no rows are left out of the footer.
2. **The writer checks its own output.** Each file is written to `{name}.part` and checked with the conformance checker (`openspeclib.conformance`). If any must-rule fails, the file is deleted and combine stops with the rule ids and examples. A non-conformant file is never written.
3. **Id collisions.** If sanitising two upstream ids gives the same local id, the later one (in a fixed order) gets a `~2`, `~3`, … suffix. The result depends only on the records, so a rebuild gives the same ids.
4. **The index**, `openspeclib-index.parquet`, with each file's SHA-256 and the release version in its footer.
5. **`id-migration.csv`**: `old_id,new_id` for every spectrum whose id differs from its v0 id.
6. **`checksums.txt`** for every file above.

## 4. Validate

```bash
openspeclib validate release/ --profile openspeclib --report release/validation-report.json
```

The `format` profile (the default) checks conformance to the specification. The `openspeclib` profile adds the quality rules Q1–Q4, with the allowlist. The release build uses `openspeclib`, and any error stops it. See [validation.md](validation.md).

## 5. Release

The release workflow then:

1. adds `validation-report.json` to the directory and to `checksums.txt`, and verifies every checksum;
2. writes release notes from the index footer;
3. creates the git tag `v<version>` and a GitHub Release with the collection files, the index, `id-migration.csv`, `validation-report.json` and `checksums.txt`.

Zenodo and the Hugging Face mirror are manual steps; see [publishing.md](publishing.md).
