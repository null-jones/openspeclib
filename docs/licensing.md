# Licensing

> **The spectra keep their source's licence.** Licences differ between collections and, for EcoSIS, between datasets. Check the licence of every spectrum you use.

The OpenSpecLib code, specification and documentation are released under the [MIT License](../LICENSE). That licence does not cover the data.

## Where licences are recorded

In OpenSpecLib Format v1, licences are machine-readable in three places in every collection file:

| Where | What |
|---|---|
| `license` column | The licence of each spectrum. Authoritative. |
| Footer `collection.license` | The licence of the collection as a whole, or `NOASSERTION` when rows differ |
| Footer `datasets.<id>.license` | The licence of each contributing dataset (aggregated collections) |

Each value is one of (rule F11):

- an **SPDX licence expression**, such as `CC-BY-4.0` or `ODbL-1.0`;
- a **`LicenseRef-…` identifier**, for terms that have no SPDX id or a licence named without a version. Every `LicenseRef-` used in a file is defined in the footer's `collection.license_refs`, with a `name`, and where known a `url` and the terms as `text`;
- **`NOASSERTION`**, when the source does not say. The footer's `license_note` then explains.

There is no separate licence file. Releases up to v0.0.7 had none either (their licences were in the catalog JSON; `licenses.json` was only written by `openspeclib combine`). The footers and the index, whose footer copies every collection footer, hold this information now.

## Looking up a spectrum's licence

```python
import openspeclib

lib = openspeclib.open("ecosis.parquet")
spectrum = lib.get(lib.search(category="water")["id"][0].as_py())
license_id = spectrum.metadata["license"]
definition = lib.metadata["collection"].get("license_refs", {}).get(license_id)
dataset = lib.metadata["datasets"].get(spectrum.metadata["dataset_id"] or "", {})
print(license_id, definition, dataset.get("citation"))
```

The README quickstart does the same through the index. With SQL, `license` is an ordinary column, and the footer is in `parquet_kv_metadata` (see [reading.md](reading.md)).

## Per-collection licences

| Collection | Licence id | Meaning |
|---|---|---|
| `usgs_splib07` | `LicenseRef-USGS-PublicDomain` | U.S. Government work, public domain. The USGS asks users who modify the data to describe their changes, and appreciates acknowledgement. |
| `ecostress` | `LicenseRef-ECOSTRESS-Terms` | No standard licence. JPL is operated by Caltech for NASA, so its works are not automatically U.S. Government public domain; the provider's terms at <https://speclib.jpl.nasa.gov> apply. Cite Meerdink et al. (2019). |
| `ecosis` | `NOASSERTION` at collection level | Varies by dataset; see below |
| `relab` (not released) | `LicenseRef-RELAB-ResearchUse` | Free for research use with citation |
| `asu_tes` (not released) | `LicenseRef-ASU-TES-ResearchUse` | Free for research use with citation |
| `bishop` (not released) | `LicenseRef-Bishop-NonCommercial` | Non-commercial use only, with citation |
| `ossl` (not released) | `CC-BY-4.0` | Creative Commons Attribution 4.0 |
| `dlr_german_urban` (not released) | `CC-BY-4.0` | Creative Commons Attribution 4.0 (Zenodo record licence) |
| `madlib` (not released) | `CC-BY-4.0` | Creative Commons Attribution 4.0 (the licence of the MADLib compilation on 4TU.ResearchData). Its 13 source datasets are datasets of the collection, each with its own citation; MADLib does not restate their original licences, so each dataset's `license_note` says so |
| `slum` (not released) | `MPL-2.0` | Mozilla Public License 2.0, a software licence applied to data; see below |
| `rgl_epfl` (not released) | `CC0-1.0` | Creative Commons Zero, as the RGL-EPFL database states for its material data unless otherwise noted (<https://rgl.epfl.ch/pages/lab/material-database>); no exception is noted for the paints included. Cite Dupuy and Jakob (2018). |
| `brazil_coatings` (not released) | `CC-BY-4.0` | Creative Commons Attribution 4.0 (Mendeley Data record gnhjwsf6jf, version 2) |

## SLUM: MPL-2.0 on data

The SLUM Zenodo record ([doi:10.5281/zenodo.4263842](https://doi.org/10.5281/zenodo.4263842)) states the [Mozilla Public License 2.0](https://www.mozilla.org/en-US/MPL/2.0/) for the data. MPL-2.0 is written for software, so OpenSpecLib records it exactly as stated (`MPL-2.0`) and reads it as follows:

- **Use and redistribution are allowed**, commercial use included. There is no non-commercial or no-derivatives restriction.
- **The copyleft applies per file.** A file that contains the SLUM data, whether the original CSVs, a modified copy or a converted file such as `slum.parquet`, stays under MPL-2.0 when you distribute it. Files distributed next to it, such as the other collections of a release, are not affected.
- **Keep the notices.** Distribute the licence (or its URL) with the files, and tell recipients where the source form is available: the Zenodo record.
- **Cite.** MPL-2.0 does not itself require a citation, but the authors ask that both the Zenodo record and Kotthaus et al. (2014) be cited.

The documentation PDF also refers to LUMA terms and conditions at `http://LondonClimate.info/LUMA/Conditions.html`; that address no longer resolves, and the Zenodo record's licence is the one recorded. The collection footer's `license_note` repeats this summary. It is not legal advice.
| `ghisa` (not released) | `LicenseRef-NASA-EOSDIS-Open` | LP DAAC: each product "is openly shared, without restriction, in accordance with the EOSDIS Data Use and Citation Guidance". Cite the product's DOI (the dataset `citation`). |

## EcoSIS: per-dataset licences

Each EcoSIS package states its own licence. OpenSpecLib maps the EcoSIS label to an identifier:

| EcoSIS label | Identifier |
|---|---|
| Open Data Commons Open Database License (ODbL) | `ODbL-1.0` |
| Open Data Commons Attribution License | `ODC-By-1.0` |
| Creative Commons Attribution | `LicenseRef-EcoSIS-CC-BY` (no version stated) |
| Creative Commons Attribution Share-Alike | `LicenseRef-EcoSIS-CC-BY-SA` (no version stated) |
| Creative Commons Non-Commercial (Any) | `LicenseRef-EcoSIS-CC-NC` |
| Other (Open) | `LicenseRef-EcoSIS-Other-Open` (an open licence the package does not name; check the package page) |
| anything else or none | `NOASSERTION`, with the original label in the dataset's `license_note` |

The Creative Commons labels become `LicenseRef-` identifiers rather than, for example, `CC-BY-4.0`, because EcoSIS does not say which version applies, and the specification asks producers not to guess (spec section 3).

The `ecosis` collection's footer is an **umbrella entry**: its `license` is `NOASSERTION` with a note that the per-row `license` and the dataset licences are authoritative, and its `citation` points to the per-dataset citations. Never apply the umbrella to a spectrum; use the row's `license` and its dataset's `citation`.

Some EcoSIS datasets are share-alike (`LicenseRef-EcoSIS-CC-BY-SA`) or non-commercial (`LicenseRef-EcoSIS-CC-NC`). Filter on `license` if your use needs it:

```sql
SELECT license, count(*) AS spectra FROM 'ecosis.parquet' GROUP BY license ORDER BY spectra DESC;
```

## Exported data

`openspeclib export` keeps the licence with the data: CSV rows carry `license` and an `attribution` column; ENVI headers carry the licence; and every export writes a `NAME.README.md` listing the licences and citations of the exported spectra. Keep it with the data when you share it. See [converting.md](converting.md).

## Attribution

Cite the source of each spectrum, and OpenSpecLib if you used its format or tools. See [provenance.md](provenance.md#what-to-cite).
