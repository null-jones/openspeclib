"""Loader for GHISA, the USGS Global Hyperspectral Imaging Spectral-library of Agricultural crops.

GHISA is published by the U.S. Geological Survey through NASA's Land Processes
Distributed Active Archive Center (LP DAAC) as three products, each with its
own DOI, user guide and Algorithm Theoretical Basis Document (ATBD):

* **GHISACONUS V001** (doi:10.5067/Community/GHISA/GHISACONUS.001): EO-1
  Hyperion pixel spectra of five crops in the conterminous United States,
  2008-2015, labelled by crop, growth stage and FAO agroecological zone.
  ``GHISACONUS_2008_001_speclib.csv``.
* **GHISACASIA V001** (doi:10.5067/Community/GHISA/GHISACASIA.001): crops of
  two irrigated farm areas in Uzbekistan, as EO-1 Hyperion pixel spectra of
  three 2007 scenes (``GHISACASIA_EO1_Hyperion_2007_001.xlsx``) and as field
  ASD spectroradiometer spectra of 2006-2007
  (``GHISACASIA_Spectroradiometer_2006_001.xlsx``).
* **GHISACCVDESIS V001** (doi:10.5067/Community/GHISA/GHISACCVDESIS.001):
  DESIS (ISS) pixel spectra of crop classes in California's Central Valley,
  August 2021-2023. ``GHISACCVDESIS_2021_001_speclib.xlsx``.

The collection ``ghisa`` is aggregated: each of the four files is a dataset
(``dataset_id``) with its product's DOI and citation. LP DAAC needs an
Earthdata login to download the files, so they are placed by hand
(:attr:`GhisaLoader.supports_auto_download` is ``False``), and the release
workflow copies them from a private mirror. :meth:`GhisaLoader.download`
checks each file against its SHA-256 in :data:`GHISA_SHA256`.

Evidence for each mapping (the documents are on the LP DAAC product pages):

* **Scale.** GHISACONUS: surface reflectance in percent. The product's GEE
  atmospheric-correction code (``GHISACONUS_V1_Codes.zip``,
  ``atm_corr_and_cloud_masking.txt``) computes ``refl = pi*L / (...) * 100``.
  GHISACASIA Hyperion: "surface reflectance (%)" (ATBD section IV).
  GHISACCVDESIS: "reflectance spectra in percent surface reflectance (0-100%)"
  (user guide section 2.0). All three are divided by 100. The GHISACASIA
  documents do not state the scale of the ASD spectra; their values are
  fractions (vegetation near-infrared plateaus of 0.3-0.8; in percent they
  would be impossibly dark), so they are not rescaled. Every spectrum's scale
  is checked against the data (:func:`_check_scale`): a spectrum whose level
  does not fit its product's scale is rejected and fails the ingest.
* **Wavelengths.** GHISACONUS column labels (``X427`` ...) are the published
  axis in nm. GHISACASIA Hyperion sheets label columns with Hyperion band
  numbers (8-220); they are mapped to the nominal Hyperion band centres listed
  in GHISA's own processing code (the ``lambda`` table of
  ``atm_corr_and_cloud_masking.txt``), which agree with the GHISACONUS column
  labels to within half a nanometre. The band numbers are kept in
  ``extra["hyperion_bands"]``. ASD and DESIS sheets give wavelengths in nm.
* **Missing bands.** GHISACONUS writes ``NA`` for the noisy bands the ATBD
  says were removed (933-963, 1114-1155, 1336-1498, 1780-2042 and 2365-2396
  nm, widened by one band by the 3-band moving average); they become NaN.
  GHISACASIA Hyperion sheets carry only the 158 retained bands.
* **Processing.** GHISACONUS spectra "were then smoothed using a 3-band moving
  average" (ATBD section IV.1a): ``smoothed``. The ASD spectra: "ASD
  Spectroradiometer wavelengths (1 nm) were averaged at 10 nm" (GHISACASIA
  ATBD, Table 1 note): ``resampled``.
* **Geometry.** Hyperion and DESIS spectra are atmospherically corrected
  surface reflectance of sunlit pixels seen from orbit: hemispherical (sun and
  sky) illumination and a directional view, ``hemispherical_directional``,
  with the reason in ``extra["geometry_rule"]``. The GHISACASIA documents do
  not describe the ASD foreoptic, viewing height or illumination, so the ASD
  spectra are ``unknown``.

Values are made OpenSpecLib-clean as follows, and each change is recorded in
the record's ``extra``:

* ``NA``, blank and non-numeric cells are NaN (``source_missing_band_count``).
* ASD cells of exactly ``0`` are fills, not measurements: a 10 nm average of
  ASD data is never exactly zero, and the zeros come in runs over whole
  detector ranges (e.g. 351-701 nm or 1781-2491 nm of one spectrum) and in the
  water-absorption bands. They are masked.
* After scaling, values outside the reflectance warning window of the
  OpenSpecLib quality profile (``-0.05`` to ``1.2``, ``schemas/format-v1/
  rules.json``) are masked: the ASD water-absorption bands (up to 3,183 in the
  source) and DESIS edge bands at 403-410 nm overcorrected to -73 %. The same
  window is used for EcoSIS field spectra (``loaders.ecosis_scales``).
  ``masked_band_count`` and ``masked_bands`` (``[wavelength, source_value]``
  pairs, the unscaled value) list every masked band.

One ASD column is left out: ``Cotton_Reflectance_Kuva_2006`` column BI (plot
C4B, day 235) has no ``Reflectance`` header, unlike every other spectrum
column, and its values are zeros from 351 to 701 nm and 901 to 961 nm with an
implausible curve elsewhere. Any such unlabelled column is excluded, and the
dataset and collection are then marked ``subset``.

Three labelled ASD spectra are also left out (``_ASD_REJECTED``), each because
the spectrum as a whole is not a usable crop reflectance, which band masking
cannot repair: one is flat at 0.85-1.2 from 451 to 2491 nm (a reference panel,
not a canopy), one has a near-infrared plateau of 1.26-1.34, and one has no red
absorption with near-infrared and SWIR reflectance near 0.8-0.96. They are
listed by id, not caught by a threshold: other cotton canopies legitimately
reach 0.95 in the near infrared with a normal vegetation shape.

Licence: LP DAAC states that each product "is openly shared, without
restriction, in accordance with the EOSDIS Data Use and Citation Guidance"
(``LicenseRef-NASA-EOSDIS-Open``).
"""

from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import logging
import math
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from openspeclib.loaders.base import BaseLoader, monotonic_axis, spectrum_id
from openspeclib.loaders.ecosis_scales import spectrum_level
from openspeclib.models import (
    CollectionInfo,
    DatasetInfo,
    Geometry,
    Inclusion,
    LicenseRef,
    Material,
    MaterialCategory,
    Measurement,
    Quantity,
    Sample,
    SpectralData,
    SpectrumRecord,
    WavelengthUnit,
)

logger = logging.getLogger(__name__)

COLLECTION_ID = "ghisa"
GHISA_VERSION = "V001"
GHISA_SEARCH_URL = "https://search.earthdata.nasa.gov/search?q=GHISA"

GHISA_LICENSE = "LicenseRef-NASA-EOSDIS-Open"
GHISA_LICENSE_REFS = {
    GHISA_LICENSE: LicenseRef(
        name="NASA EOSDIS data: openly shared, without restriction",
        text=(
            "This dataset is openly shared, without restriction, in accordance with the "
            "EOSDIS Data Use and Citation Guidance. (Statement on each GHISA product page "
            "at NASA Earthdata / LP DAAC.) Cite the product's DOI."
        ),
        url=(
            "https://www.earthdata.nasa.gov/engage/open-data-services-software-policies/"
            "data-use-guidance"
        ),
    )
}

# Dataset ids (one per product file).
CONUS = "GHISACONUS"
CASIA_HYPERION = "GHISACASIA_Hyperion"
CASIA_ASD = "GHISACASIA_Spectroradiometer"
CCV_DESIS = "GHISACCVDESIS"

GHISA_FILES: dict[str, str] = {
    CONUS: "GHISACONUS_2008_001_speclib.csv",
    CASIA_HYPERION: "GHISACASIA_EO1_Hyperion_2007_001.xlsx",
    CASIA_ASD: "GHISACASIA_Spectroradiometer_2006_001.xlsx",
    CCV_DESIS: "GHISACCVDESIS_2021_001_speclib.xlsx",
}

# SHA-256 of each V001 file as LP DAAC serves it. Checked against NASA's CMR
# granule metadata on 2026-12-01: every file's size matches, and so does the
# SHA-512 CMR gives for the DESIS file (the other granules carry no checksum).
# A file that differs is a login page, a partial download or another version.
GHISA_SHA256: dict[str, str] = {
    CONUS: "56f1db1487706dba4db3a2bc1e94e3c2d8824e28252c72c59fe77fadbf3a69fa",
    CASIA_HYPERION: "e84a02bf1994b6ff62bbd91df5e313cfda568996a7803b05e6411fca1e280c9d",
    CASIA_ASD: "0a015c3998fa7b29ae6a8733e0b8adb19a2fc75543234bf2d0aa763850639f85",
    CCV_DESIS: "8a3cae283eea7d9fa0f6604829ec6db04fdeadd1df2e74174205723d29e35834",
}

# Earthdata catalogue pages, where the files are downloaded (Earthdata login).
GHISA_PRODUCT_PAGES: dict[str, str] = {
    "GHISACONUS": "https://www.earthdata.nasa.gov/data/catalog/lpcloud-ghisaconus-001",
    "GHISACASIA": "https://www.earthdata.nasa.gov/data/catalog/lpcloud-ghisacasia-001",
    "GHISACCVDESIS": "https://www.earthdata.nasa.gov/data/catalog/lpcloud-ghisaccvdesis-001",
}

_CONUS_DOI = "10.5067/Community/GHISA/GHISACONUS.001"
_CASIA_DOI = "10.5067/Community/GHISA/GHISACASIA.001"
_DESIS_DOI = "10.5067/Community/GHISA/GHISACCVDESIS.001"

# Citations as LP DAAC gives them (APA style on each product page).
_CONUS_CITATION = (
    "Thenkabail, P., & Aneece, I. (2019). Global Hyperspectral Imaging Spectral-library of "
    "Agricultural crops for Conterminous United States V001 [Data set]. NASA Land Processes "
    f"Distributed Active Archive Center. https://doi.org/{_CONUS_DOI}"
)
_CASIA_CITATION = (
    "Mariotto, I., Thenkabail, P., & Aneece, I. (2020). Global Hyperspectral Imaging "
    "Spectral-library of Agricultural crops for Central Asia V001 [Data set]. NASA Land "
    f"Processes Distributed Active Archive Center. https://doi.org/{_CASIA_DOI}"
)
_DESIS_CITATION = (
    "Aneece, I., Thenkabail, P., Teluguntla, P., Oliphant, A., Foley, D., & Lawton, J. (2026). "
    "Global Hyperspectral Imaging Spectral-library of Agricultural crops for California's "
    "Central Valley Derived from DESIS V001 [Data set]. NASA Land Processes Distributed Active "
    f"Archive Center. https://doi.org/{_DESIS_DOI}"
)

_ORGANIZATION = "U.S. Geological Survey, Western Geographic Science Center"

# Static part of each dataset's footer entry; counts and inclusion are added
# after a load.
_DATASET_BASE: dict[str, dict[str, Any]] = {
    CONUS: {
        "title": "GHISA for the Conterminous United States V001 (EO-1 Hyperion)",
        "description": (
            "EO-1 Hyperion surface reflectance pixel spectra of corn, cotton, rice, soybean and "
            "winter wheat in seven agroecological zones of the conterminous United States, "
            "2008-2015, labelled with the USDA Cropland Data Layer and by growth stage (SAGE "
            "crop calendars). Atmospherically corrected with SMARTS in Google Earth Engine and "
            "smoothed with a 3-band moving average."
        ),
        "url": f"https://doi.org/{_CONUS_DOI}",
        "doi": _CONUS_DOI,
        "citation": _CONUS_CITATION,
        "authors": "Thenkabail, Prasad; Aneece, Itiya",
    },
    CASIA_HYPERION: {
        "title": "GHISA for Central Asia V001: EO-1 Hyperion (2007)",
        "description": (
            "EO-1 Hyperion surface reflectance pixel spectra (FLAASH) of cotton, maize and wheat "
            "plots on the Galaba and U.Yusupova farms, Uzbekistan, from scenes of 29 May, "
            "1 August and 6 August 2007; 158 of Hyperion's 198 calibrated bands."
        ),
        "url": f"https://doi.org/{_CASIA_DOI}",
        "doi": _CASIA_DOI,
        "citation": _CASIA_CITATION,
        "authors": "Mariotto, Isabella; Thenkabail, Prasad; Aneece, Itiya",
    },
    CASIA_ASD: {
        "title": "GHISA for Central Asia V001: ASD field spectroradiometer (2006-2007)",
        "description": (
            "Field ASD spectroradiometer reflectance of cotton, maize, wheat, rice and alfalfa "
            "plots on the Galaba and Kuva farms, Syr Darya basin, Uzbekistan, through the 2006 "
            "and 2007 growing seasons, averaged from 1 nm to 10 nm (351-2491 nm)."
        ),
        "url": f"https://doi.org/{_CASIA_DOI}",
        "doi": _CASIA_DOI,
        "citation": _CASIA_CITATION,
        "authors": "Mariotto, Isabella; Thenkabail, Prasad; Aneece, Itiya",
    },
    CCV_DESIS: {
        "title": "GHISA for California's Central Valley Derived from DESIS V001",
        "description": (
            "DESIS (ISS) Level 2A 4-bin surface reflectance pixel spectra (60 bands, 400-1000 "
            "nm) of crop classes in California's Central Valley from 75 images of August "
            "2021-2023, labelled with the USDA NASS Cropland Data Layer."
        ),
        "url": f"https://doi.org/{_DESIS_DOI}",
        "doi": _DESIS_DOI,
        "citation": _DESIS_CITATION,
        "authors": (
            "Aneece, Itiya; Thenkabail, Prasad; Teluguntla, Pardhasaradhi; Oliphant, Adam; "
            "Foley, Daniel; Lawton, Jake"
        ),
    },
}

GHISA_COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="Global Hyperspectral Imaging Spectral-library of Agricultural crops (GHISA)",
    description=(
        "USGS hyperspectral library of agricultural crops published through NASA LP DAAC: "
        "EO-1 Hyperion pixel spectra of the conterminous United States (GHISACONUS) and of "
        "Uzbekistan (GHISACASIA), field ASD spectra of Uzbekistan (GHISACASIA) and DESIS pixel "
        "spectra of California's Central Valley (GHISACCVDESIS), labelled by crop type and, "
        "where available, growth stage."
    ),
    version=GHISA_VERSION,
    url=GHISA_SEARCH_URL,
    publisher=(
        "U.S. Geological Survey; NASA Land Processes Distributed Active Archive Center (LP DAAC)"
    ),
    license=GHISA_LICENSE,
    license_refs=GHISA_LICENSE_REFS,
    citation=(
        "Cite the GHISA product each spectrum comes from (the dataset citation in the footer "
        f"datasets): {_CONUS_CITATION}; {_CASIA_CITATION}; {_DESIS_CITATION}."
    ),
    inclusion=Inclusion.COMPLETE,
    keywords=["agriculture", "crops", "hyperspectral", "Hyperion", "DESIS", "ASD"],
)

# Nominal EO-1 Hyperion band centres (nm) of the 198 calibrated bands (8-57
# VNIR, 77-224 SWIR), from the ``lambda`` table (in um) of GHISA's own GEE
# atmospheric-correction code (GHISACONUS_V1_Codes.zip,
# atm_corr_and_cloud_masking.txt). They agree with the GHISACONUS column labels
# to within 0.5 nm (the labels round 640.5 up to X641 and 2395.5 down to X2395).
HYPERION_BAND_CENTRES_NM: dict[int, float] = {
    8: 426.82, 9: 436.99, 10: 447.17, 11: 457.34, 12: 467.52, 13: 477.69, 14: 487.87,
    15: 498.04, 16: 508.22, 17: 518.39, 18: 528.57, 19: 538.74, 20: 548.92, 21: 559.09,
    22: 569.27, 23: 579.45, 24: 589.62, 25: 599.8, 26: 609.97, 27: 620.15, 28: 630.32,
    29: 640.5, 30: 650.67, 31: 660.85, 32: 671.02, 33: 681.2, 34: 691.37, 35: 701.55,
    36: 711.72, 37: 721.9, 38: 732.07, 39: 742.25, 40: 752.43, 41: 762.6, 42: 772.78,
    43: 782.95, 44: 793.13, 45: 803.3, 46: 813.48, 47: 823.65, 48: 833.83, 49: 844.0,
    50: 854.18, 51: 864.35, 52: 874.53, 53: 884.7, 54: 894.88, 55: 905.05, 56: 915.23,
    57: 925.41, 77: 912.45, 78: 922.54, 79: 932.64, 80: 942.73, 81: 952.82, 82: 962.91,
    83: 972.99, 84: 983.08, 85: 993.17, 86: 1003.3, 87: 1013.3, 88: 1023.4, 89: 1033.49,
    90: 1043.59, 91: 1053.69, 92: 1063.79, 93: 1073.89, 94: 1083.99, 95: 1094.09, 96: 1104.19,
    97: 1114.19, 98: 1124.28, 99: 1134.38, 100: 1144.48, 101: 1154.58, 102: 1164.68,
    103: 1174.77, 104: 1184.87, 105: 1194.97, 106: 1205.07, 107: 1215.17, 108: 1225.17,
    109: 1235.27, 110: 1245.36, 111: 1255.46, 112: 1265.56, 113: 1275.66, 114: 1285.76,
    115: 1295.86, 116: 1305.96, 117: 1316.05, 118: 1326.05, 119: 1336.15, 120: 1346.25,
    121: 1356.35, 122: 1366.45, 123: 1376.55, 124: 1386.65, 125: 1396.74, 126: 1406.84,
    127: 1416.94, 128: 1426.94, 129: 1437.04, 130: 1447.14, 131: 1457.23, 132: 1467.33,
    133: 1477.43, 134: 1487.53, 135: 1497.63, 136: 1507.73, 137: 1517.83, 138: 1527.92,
    139: 1537.92, 140: 1548.02, 141: 1558.12, 142: 1568.22, 143: 1578.32, 144: 1588.42,
    145: 1598.51, 146: 1608.61, 147: 1618.71, 148: 1628.81, 149: 1638.81, 150: 1648.9,
    151: 1659.0, 152: 1669.1, 153: 1679.2, 154: 1689.3, 155: 1699.4, 156: 1709.5, 157: 1719.6,
    158: 1729.7, 159: 1739.7, 160: 1749.79, 161: 1759.89, 162: 1769.99, 163: 1780.09,
    164: 1790.19, 165: 1800.29, 166: 1810.38, 167: 1820.48, 168: 1830.58, 169: 1840.58,
    170: 1850.68, 171: 1860.78, 172: 1870.87, 173: 1880.98, 174: 1891.07, 175: 1901.17,
    176: 1911.27, 177: 1921.37, 178: 1931.47, 179: 1941.57, 180: 1951.57, 181: 1961.66,
    182: 1971.76, 183: 1981.86, 184: 1991.96, 185: 2002.06, 186: 2012.15, 187: 2022.25,
    188: 2032.35, 189: 2042.45, 190: 2052.45, 191: 2062.55, 192: 2072.65, 193: 2082.75,
    194: 2092.84, 195: 2102.94, 196: 2113.04, 197: 2123.14, 198: 2133.24, 199: 2143.34,
    200: 2153.34, 201: 2163.43, 202: 2173.53, 203: 2183.63, 204: 2193.73, 205: 2203.83,
    206: 2213.93, 207: 2224.03, 208: 2234.12, 209: 2244.22, 210: 2254.22, 211: 2264.32,
    212: 2274.42, 213: 2284.52, 214: 2294.61, 215: 2304.71, 216: 2314.81, 217: 2324.91,
    218: 2335.01, 219: 2345.11, 220: 2355.21, 221: 2365.2, 222: 2375.3, 223: 2385.4,
    224: 2395.5,
}  # fmt: skip

# Scaled values outside this window are masked as bad bands: the reflectance
# warning bounds of the OpenSpecLib quality profile (rules.json qa_bounds).
VALID_MIN = -0.05
VALID_MAX = 1.2

# Scale check (see _check_scale): a spectrum's level is the 90th percentile of
# its finite source values between 400 and 1300 nm, a range free of strong
# water absorption. In percent the level of any crop or soil spectrum is far
# above 1.5; as a fraction it is at most about 1.
SCALE_LEVEL_RANGE_NM = (400.0, 1300.0)
FRACTION_MAX_LEVEL = 1.5

# Instrument lines the files must carry ("Instrument: ...").
_EXPECTED_INSTRUMENT = {
    CONUS: "Hyperion",
    CASIA_HYPERION: "Hyperion",
    CASIA_ASD: "ASD",
    CCV_DESIS: "DESIS",
}

_HYPERION = "EO-1 Hyperion"
_DESIS = "DESIS (DLR Earth Sensing Imaging Spectrometer) on the ISS"
_ASD = "ASD spectroradiometer"

_GEOMETRY_RULE_HYPERION = (
    "spaceborne_surface_reflectance: atmospherically corrected surface reflectance of a sunlit "
    "pixel imaged by EO-1 Hyperion from orbit; direct sun plus diffuse sky illumination "
    "(hemispherical) and one viewing direction (directional)"
)
_GEOMETRY_RULE_DESIS = (
    "spaceborne_surface_reflectance: DESIS Level 2A surface reflectance of a sunlit pixel "
    "imaged from the ISS; direct sun plus diffuse sky illumination (hemispherical) and one "
    "viewing direction (directional)"
)
_GEOMETRY_RULE_ASD = (
    "undocumented_field_setup: field ASD spectroradiometer measurement; the GHISACASIA user "
    "guide and ATBD do not state the foreoptic, viewing geometry or illumination"
)

# Crop growth stages of GHISACONUS (user guide, section 3.1).
_CONUS_STAGES = {
    "Emerge_VEarly": "emergence/very early vegetative",
    "Early_Mid": "early-mid vegetative",
    "Late": "late vegetative",
    "Critical": "critical",
    "Mature_Senesc": "maturing/senescence",
    "Harvest": "harvest",
}

# DESIS crop classes (user guide section 2.0 lists nine; the file splits tree
# crops further into almonds and pistachios). Fallow and "other" are
# Cropland Data Layer land-cover classes, not crops: they are recorded as
# ``other`` with the class as subcategory rather than guessed as soil.
_DESIS_CLASSES: dict[str, tuple[str, MaterialCategory]] = {
    "almonds": ("Almonds", MaterialCategory.VEGETATION),
    "cotton": ("Cotton", MaterialCategory.VEGETATION),
    "grapes": ("Grapes", MaterialCategory.VEGETATION),
    "hay": ("Hay", MaterialCategory.VEGETATION),
    "other_crops": ("Other crops", MaterialCategory.VEGETATION),
    "pistachios": ("Pistachios", MaterialCategory.VEGETATION),
    "tomatoes": ("Tomatoes", MaterialCategory.VEGETATION),
    "tree_crops": ("Tree crops", MaterialCategory.VEGETATION),
    "winter_wheat": ("Winter wheat", MaterialCategory.VEGETATION),
    "fallow": ("Fallow cropland", MaterialCategory.OTHER),
    "other": ("Other land cover", MaterialCategory.OTHER),
}

_CROP_SUBCATEGORY = "agricultural crop"
_UZBEKISTAN = "Uzbekistan"

_ASD_SHEET = re.compile(r"^(?P<crop>[A-Za-z]+)_Reflectance_(?P<area>.+)_(?P<year>\d{4})$")
_HYPERION_SHEET_DATE = re.compile(r"Hyperion\s+(?P<day>\d{1,2})(?P<mon>[A-Za-z]{3})\s+(?P<y>\d{4})")


class GhisaFormatError(ValueError):
    """A GHISA file does not have the layout the loader expects."""


class GhisaChecksumError(ValueError):
    """A GHISA file is not the published V001 file (its SHA-256 differs)."""


# ---------------------------------------------------------------------------
# Cell parsing and value handling
# ---------------------------------------------------------------------------


def _number(cell: Any) -> float | None:
    """Parse a numeric cell.

    Args:
        cell: A CSV string or spreadsheet value.

    Returns:
        The number, or ``None`` for a blank, ``NA`` or non-numeric cell.
    """
    if cell is None or isinstance(cell, bool):
        return None
    if isinstance(cell, (int, float)):
        return float(cell)
    text = str(cell).strip()
    if not text or text.upper() in ("NA", "NAN", "N/A"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _text(cell: Any) -> str | None:
    """Return a cell as stripped text.

    Args:
        cell: A CSV string or spreadsheet value.

    Returns:
        The text, or ``None`` for a blank cell. Whole floats are written
        without a decimal part (``647.0`` becomes ``"647"``).
    """
    if cell is None:
        return None
    if isinstance(cell, float) and cell.is_integer():
        cell = int(cell)
    text = str(cell).strip()
    return text or None


def clean_values(
    wavelengths: Sequence[float],
    raw: Sequence[Any],
    divisor: float,
    *,
    zero_is_fill: bool = False,
) -> tuple[list[float], dict[str, Any]]:
    """Scale source values to fractions and mask missing and invalid bands.

    Args:
        wavelengths: The axis, aligned with ``raw``.
        raw: Source cells (numbers, ``NA``, blanks).
        divisor: The source scale (100 for percent, 1 for fractions).
        zero_is_fill: Treat values of exactly 0 as fills (ASD spectra).

    Returns:
        ``(values, extra)``: the values with NaN for every missing or masked
        band, and the ``extra`` keys describing what was changed
        (``source_reflectance_divisor``, ``source_missing_band_count``,
        ``masked_band_count``, ``masked_bands``).
    """
    values: list[float] = []
    missing = 0
    masked: list[list[float]] = []
    for wavelength, cell in zip(wavelengths, raw):
        number = _number(cell)
        if number is None or not math.isfinite(number):
            values.append(float("nan"))
            missing += 1
            continue
        scaled = number / divisor
        if (zero_is_fill and number == 0.0) or not VALID_MIN <= scaled <= VALID_MAX:
            values.append(float("nan"))
            masked.append([wavelength, number])
            continue
        values.append(scaled)
    extra: dict[str, Any] = {}
    if divisor != 1:
        extra["source_reflectance_divisor"] = divisor
    if missing:
        extra["source_missing_band_count"] = missing
    if masked:
        extra["masked_band_count"] = len(masked)
        extra["masked_bands"] = masked
    return values, extra


def _check_scale(wavelengths: Sequence[float], raw: Sequence[Any], divisor: float) -> str | None:
    """Check that a spectrum's source values fit its product's stated scale.

    Args:
        wavelengths: The axis in nm.
        raw: The source cells.
        divisor: 100 for a percent product, 1 for a fraction product.

    Returns:
        ``None`` when the values fit, otherwise the reason they do not.
    """
    low, high = SCALE_LEVEL_RANGE_NM
    window = [
        number
        for wavelength, cell in zip(wavelengths, raw)
        if low <= wavelength <= high and (number := _number(cell)) is not None and number != 0.0
    ]
    level = spectrum_level(window)
    if level is None:
        return "no values between 400 and 1300 nm"
    if divisor == 100 and level <= FRACTION_MAX_LEVEL:
        return f"level {level:.3g} looks like a fraction, but the product is in percent"
    if divisor == 1 and level > FRACTION_MAX_LEVEL:
        return f"level {level:.3g} looks like percent, but the spectra are fractions"
    return None


def _date_from_day_of_year(year: int, day: int) -> _dt.date | None:
    """Convert a year and day of year (the source's "Julian day") to a date.

    Args:
        year: Calendar year.
        day: Day of the year, 1-366.

    Returns:
        The date, or ``None`` when ``day`` is out of range.
    """
    try:
        date = _dt.date(year, 1, 1) + _dt.timedelta(days=day - 1)
    except (OverflowError, ValueError):
        return None
    return date if 1 <= day and date.year == year else None


def _label(raw: str) -> str:
    """Turn a source class label such as ``winter_wheat`` into ``Winter wheat``.

    Args:
        raw: The source label.

    Returns:
        A display label.
    """
    text = raw.replace("_", " ").strip()
    return text[:1].upper() + text[1:].lower()


def _preamble_value(lines: Sequence[str], key: str) -> str | None:
    """Find a ``Key: value`` line of a GHISA file preamble.

    Args:
        lines: The preamble's first cells.
        key: The key, e.g. ``"Instrument"``.

    Returns:
        The value, or ``None``.
    """
    prefix = key.lower() + ":"
    for line in lines:
        if line.lower().startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def _check_instrument(dataset_id: str, preamble: Sequence[str], where: str) -> None:
    """Check the ``Instrument:`` line of a file or sheet against its product.

    Args:
        dataset_id: The dataset the file belongs to.
        preamble: First cells of the preamble rows.
        where: File or sheet name, for the message.

    Raises:
        GhisaFormatError: If the line is missing or names another instrument.
    """
    instrument = _preamble_value(preamble, "Instrument")
    expected = _EXPECTED_INSTRUMENT[dataset_id]
    if instrument is None or expected.lower() not in instrument.lower():
        raise GhisaFormatError(
            f"{where}: expected an 'Instrument:' line naming {expected}, found {instrument!r}"
        )


# ---------------------------------------------------------------------------
# Spreadsheet access
# ---------------------------------------------------------------------------


def _read_workbook(path: Path) -> list[tuple[str, list[list[Any]]]]:
    """Read every sheet of an ``.xlsx`` workbook as rows of cell values.

    Args:
        path: The workbook.

    Returns:
        ``(sheet name, rows)`` per sheet, rows padded to equal length.

    Raises:
        ImportError: If ``openpyxl`` is not installed.
        GhisaFormatError: If the file is not a readable workbook (truncated,
            corrupt, or a saved web page rather than the product file).
    """
    try:
        import openpyxl
        from openpyxl.utils.exceptions import InvalidFileException
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ImportError(
            "Reading the GHISA .xlsx products needs openpyxl. Install it with "
            "pip install 'openspeclib[build]' (or pip install openpyxl)."
        ) from exc
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            sheets: list[tuple[str, list[list[Any]]]] = []
            for sheet in workbook.worksheets:
                rows = [list(row) for row in sheet.iter_rows(values_only=True)]
                width = max((len(row) for row in rows), default=0)
                sheets.append(
                    (str(sheet.title), [row + [None] * (width - len(row)) for row in rows])
                )
            return sheets
        finally:
            workbook.close()
    except (
        zipfile.BadZipFile,
        zlib.error,
        SyntaxError,  # XML parse errors (ElementTree and lxml)
        InvalidFileException,
        KeyError,
        EOFError,
    ) as exc:
        raise GhisaFormatError(
            f"{path.name}: not a readable .xlsx workbook ({type(exc).__name__}: {exc}); the "
            "file may be truncated or corrupt, or a web page saved in its place. Download it "
            "again from LP DAAC."
        ) from exc


def _column_letter(index: int) -> str:
    """Return the spreadsheet letter of a 0-based column index.

    Args:
        index: Column index, 0 for ``A``.

    Returns:
        The column letter(s), e.g. ``"BI"``.
    """
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _first_cells(rows: Sequence[Sequence[Any]], stop: int) -> list[str]:
    """Return the text of the first cell of each row before ``stop``.

    Args:
        rows: Sheet rows.
        stop: Row index to stop at.

    Returns:
        The non-empty first cells.
    """
    return [text for row in rows[:stop] if row and (text := _text(row[0])) is not None]


# ---------------------------------------------------------------------------
# Record assembly
# ---------------------------------------------------------------------------


@dataclass
class _Spectrum:
    """One parsed spectrum before it becomes a record."""

    dataset_id: str
    original_id: str
    local_id: str
    name: str
    material: Material
    sample: Sample
    measurement: Measurement
    wavelengths: list[float]
    raw: list[Any]
    divisor: float
    zero_is_fill: bool
    extra: dict[str, Any]


def _spaceborne_measurement(
    instrument: str, rule: str, date: _dt.date | None, processing: list[str]
) -> tuple[Measurement, dict[str, Any]]:
    """Build the measurement of an image pixel spectrum.

    Args:
        instrument: Instrument name.
        rule: The geometry rule text.
        date: Acquisition date, if known.
        processing: Processing flags.

    Returns:
        The measurement and the ``extra`` entry recording the geometry rule.
    """
    measurement = Measurement(
        quantity=Quantity.REFLECTANCE,
        geometry=Geometry.HEMISPHERICAL_DIRECTIONAL,
        instrument=instrument,
        instrument_type="imaging_spectrometer",
        date=date,
        processing=processing,
        light_source="sun",
        venue="spaceborne",
        acquisition_method="pixel",
    )
    return measurement, {"geometry_rule": rule}


def _crop_material(label: str, extra_keywords: Sequence[str] = ()) -> Material:
    """Build the material of a crop spectrum.

    Args:
        label: Display name of the crop.
        extra_keywords: Additional keywords.

    Returns:
        A vegetation material.
    """
    keywords = ["crop", "agriculture", label.lower()]
    keywords += [k for k in extra_keywords if k and k not in keywords]
    return Material(
        name=label,
        category=MaterialCategory.VEGETATION,
        subcategory=_CROP_SUBCATEGORY,
        keywords=keywords,
    )


# ---------------------------------------------------------------------------
# GHISACONUS (CSV)
# ---------------------------------------------------------------------------

_CONUS_COLUMNS = (
    "UniqueID",
    "Country",
    "AEZ",
    "Image",
    "Month",
    "Year",
    "jd",
    "long",
    "lat",
    "Crop",
    "Stage",
)
_CONUS_BAND = re.compile(r"^X(\d+(?:\.\d+)?)$")


def _iter_conus(path: Path) -> Iterator[_Spectrum]:
    """Parse ``GHISACONUS_2008_001_speclib.csv``.

    Args:
        path: The CSV file.

    Yields:
        One spectrum per data row.

    Raises:
        GhisaFormatError: If the header or preamble is not as expected.
    """
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    header_index = next(
        (i for i, row in enumerate(rows) if row and row[0].strip() == "UniqueID"), None
    )
    if header_index is None:
        raise GhisaFormatError(f"{path.name}: no header row starting with 'UniqueID'")
    _check_instrument(CONUS, _first_cells(rows, header_index), path.name)
    header = [cell.strip() for cell in rows[header_index]]
    missing = [c for c in _CONUS_COLUMNS if c not in header]
    if missing:
        raise GhisaFormatError(f"{path.name}: header lacks columns {missing}")
    col = {name: header.index(name) for name in _CONUS_COLUMNS}
    bands = [(j, float(m.group(1))) for j, h in enumerate(header) if (m := _CONUS_BAND.match(h))]
    if len(bands) < 2:
        raise GhisaFormatError(f"{path.name}: no band columns named like 'X427'")
    wavelengths = [w for _, w in bands]
    for line, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        if not any(cell.strip() for cell in row):
            continue
        # Every data row has exactly the header's cells. A shorter row is a
        # cut-off file (e.g. an interrupted download), not missing bands.
        if len(row) < len(header) or any(cell.strip() for cell in row[len(header) :]):
            raise GhisaFormatError(
                f"{path.name} line {line}: {len(row)} cells, the header has {len(header)}; "
                "the file may be truncated. Download it again from LP DAAC."
            )
        uid = row[col["UniqueID"]].strip()
        crop_raw = row[col["Crop"]].strip()
        stage_raw = row[col["Stage"]].strip()
        year = _number(row[col["Year"]])
        day = _number(row[col["jd"]])
        date = (
            _date_from_day_of_year(int(year), int(day))
            if year is not None and day is not None
            else None
        )
        country = row[col["Country"]].strip()
        aez_text = _text(row[col["AEZ"]])
        aez: int | str | None = int(aez_text) if aez_text and aez_text.isdigit() else aez_text
        image = row[col["Image"]].strip()
        crop = _label(crop_raw) if crop_raw else "Unlabelled crop"
        stage = _CONUS_STAGES.get(stage_raw, stage_raw)
        measurement, extra = _spaceborne_measurement(
            _HYPERION, _GEOMETRY_RULE_HYPERION, date, ["smoothed"]
        )
        extra.update(
            {
                "crop": crop_raw,
                "growth_stage": stage_raw,
                "agroecological_zone": aez,
                "image_id": image,
            }
        )
        latitude, longitude = _number(row[col["lat"]]), _number(row[col["long"]])
        if latitude is not None and longitude is not None:
            extra["latitude"] = latitude
            extra["longitude"] = longitude
        when = date.isoformat() if date else image
        yield _Spectrum(
            dataset_id=CONUS,
            original_id=uid,
            local_id=f"{CONUS}_{uid}",
            name=f"{crop}, {stage} stage (EO-1 Hyperion, {country} AEZ {aez}, {when})",
            material=_crop_material(crop, [stage]),
            sample=Sample(origin=f"{country}, FAO agroecological zone {aez}"),
            measurement=measurement,
            wavelengths=wavelengths,
            raw=[row[j] for j, _ in bands],
            divisor=100,
            zero_is_fill=False,
            extra=extra,
        )


# ---------------------------------------------------------------------------
# GHISACASIA Hyperion (xlsx, one sheet per scene)
# ---------------------------------------------------------------------------


def _hyperion_sheet_date(title_cell: str | None, sheet: str) -> _dt.date:
    """Parse the scene date from a cell such as ``Hyperion 29May 2007``.

    Args:
        title_cell: The cell left of the band numbers.
        sheet: Sheet name, for the message.

    Returns:
        The acquisition date.

    Raises:
        GhisaFormatError: If no date can be read.
    """
    match = _HYPERION_SHEET_DATE.search(title_cell or "")
    if match:
        try:
            return _dt.datetime.strptime(
                f"{match['day']} {match['mon']} {match['y']}", "%d %b %Y"
            ).date()
        except ValueError:
            pass
    raise GhisaFormatError(f"{sheet}: cannot read the scene date from {title_cell!r}")


def _iter_casia_hyperion(path: Path) -> Iterator[_Spectrum]:
    """Parse ``GHISACASIA_EO1_Hyperion_2007_001.xlsx``.

    Args:
        path: The workbook.

    Yields:
        One spectrum per plot row of each scene sheet.

    Raises:
        GhisaFormatError: If a sheet's layout or band numbers are not as expected.
    """
    for sheet, rows in _read_workbook(path):
        band_row = next(
            (i for i, row in enumerate(rows) if len(row) > 2 and _text(row[2]) == "band"), None
        )
        if band_row is None or band_row + 1 >= len(rows):
            raise GhisaFormatError(f"{sheet}: no row with 'band' in column C")
        preamble = _first_cells(rows, band_row)
        _check_instrument(CASIA_HYPERION, preamble, sheet)
        country = _preamble_value(preamble, "Country") or _UZBEKISTAN
        date = _hyperion_sheet_date(_text(rows[band_row][0]), sheet)
        labels = [_text(c) for c in rows[band_row + 1][:3]]
        if labels != ["Study Area", "Crop", "Plot ID"]:
            raise GhisaFormatError(f"{sheet}: expected Study Area, Crop, Plot ID; got {labels}")
        bands: list[tuple[int, int]] = []
        for j, cell in enumerate(rows[band_row][3:], start=3):
            number = _number(cell)
            if number is None:
                continue
            if not number.is_integer() or int(number) not in HYPERION_BAND_CENTRES_NM:
                raise GhisaFormatError(f"{sheet}: unknown Hyperion band number {cell!r}")
            bands.append((j, int(number)))
        wavelengths = [HYPERION_BAND_CENTRES_NM[b] for _, b in bands]
        band_numbers = [b for _, b in bands]
        for row in rows[band_row + 2 :]:
            if all(cell is None for cell in row):
                continue
            area = _text(row[0]) or ""
            crop_raw = _text(row[1]) or ""
            plot = _text(row[2]) or ""
            crop = _label(crop_raw) if crop_raw else "Unlabelled crop"
            measurement, extra = _spaceborne_measurement(
                _HYPERION, _GEOMETRY_RULE_HYPERION, date, []
            )
            extra.update(
                {
                    "crop": crop_raw,
                    "study_area": area,
                    "plot_id": plot,
                    "source_sheet": sheet,
                    "hyperion_bands": band_numbers,
                }
            )
            yield _Spectrum(
                dataset_id=CASIA_HYPERION,
                original_id=f"{sheet}/{plot}",
                local_id=f"{CASIA_HYPERION}_{date.isoformat()}_{plot}",
                name=f"{crop}, plot {plot} (EO-1 Hyperion, {area}, {date.isoformat()})",
                material=_crop_material(crop),
                sample=Sample(id=plot or None, origin=f"{area}, {country}"),
                measurement=measurement,
                wavelengths=wavelengths,
                raw=[row[j] for j, _ in bands],
                divisor=100,
                zero_is_fill=False,
                extra=extra,
            )


# ---------------------------------------------------------------------------
# GHISACASIA ASD spectroradiometer (xlsx, spectra in columns)
# ---------------------------------------------------------------------------


# ASD spectra left out because the whole spectrum is unusable (see the module
# docstring), keyed by ``original_id``; the reason goes into inclusion_notes.
_ASD_REJECTED: dict[str, str] = {
    "Wheat_Reflectance_Galaba_2006/W3B/127": (
        "flat at 0.85-1.2 across 451-2491 nm with no vegetation features, like a reference panel"
    ),
    "Cotton_Reflectance_Kuva_2006/C5A/221": (
        "near-infrared plateau of 1.26-1.34, above any canopy reflectance"
    ),
    "Wheat_Reflectance_Gal&Kuv_2007/GW2B/233": (
        "no red absorption (0.37 at 671 nm, above 0.29 at 551 nm) with reflectance of "
        "0.8-0.96 from 801 to 1651 nm"
    ),
}


@dataclass
class _AsdStats:
    """Columns of the ASD workbook that are not spectra, or are rejected."""

    empty_columns: int = 0
    unlabelled: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)


def _coordinates(lat: Any, lon: Any) -> dict[str, Any]:
    """Describe an ASD column's coordinates for ``extra``.

    The 2006 sheets give decimal degrees. The 2007 sheets label the rows
    ``Lat``/``Long`` but hold UTM metres (the GHISACASIA user guide gives the
    coordinate system as UTM, WGS84); the zone is not stated, so they are
    kept as published rather than converted.

    Args:
        lat: The ``Lat`` cell.
        lon: The ``Long`` cell.

    Returns:
        ``latitude``/``longitude``, or ``utm_northing_m``/``utm_easting_m``
        with a ``coordinate_note``, or nothing.
    """
    y, x = _number(lat), _number(lon)
    if y is None or x is None:
        return {}
    if abs(y) <= 90 and abs(x) <= 180:
        return {"latitude": y, "longitude": x}
    return {
        "utm_northing_m": y,
        "utm_easting_m": x,
        "coordinate_note": (
            "Published in rows labelled Lat/Long; the values are UTM metres (WGS84, per the "
            "GHISACASIA user guide). The UTM zone is not stated."
        ),
    }


def _iter_casia_asd(path: Path, stats: _AsdStats) -> Iterator[_Spectrum]:
    """Parse ``GHISACASIA_Spectroradiometer_2006_001.xlsx``.

    Each sheet holds one crop at one farm area and year. Rows give the
    wavelength (column B) and columns the spectra; rows above the ``band``
    row hold each column's ``Lat``, ``Long``, ``Julian Day``, ``Plot ID`` and
    (in one sheet) ``Corrected Plot ID``.

    Args:
        path: The workbook.
        stats: Accumulator for columns that are not spectra.

    Yields:
        One spectrum per column with a ``Reflectance`` header and values.

    Raises:
        GhisaFormatError: If a sheet's layout is not as expected.
    """
    for sheet, rows in _read_workbook(path):
        name = _ASD_SHEET.match(sheet)
        if name is None:
            raise GhisaFormatError(f"{sheet}: sheet name is not '<Crop>_Reflectance_<Area>_<Year>'")
        year = int(name["year"])
        band_row = next(
            (i for i, row in enumerate(rows) if len(row) > 1 and _text(row[1]) == "band"), None
        )
        if band_row is None:
            raise GhisaFormatError(f"{sheet}: no row with 'band' in column B")
        preamble = _first_cells(rows, band_row)
        _check_instrument(CASIA_ASD, preamble, sheet)
        country = _preamble_value(preamble, "Country") or _UZBEKISTAN
        study_area = _preamble_value(preamble, "Study area") or name["area"]
        label_rows = {text: i for i in range(band_row) if (text := _text(rows[i][0])) is not None}
        for required in ("Julian Day", "Plot ID"):
            if required not in label_rows:
                raise GhisaFormatError(f"{sheet}: no '{required}' row")
        data_rows = [row for row in rows[band_row + 1 :] if _number(row[1]) is not None]
        wavelengths = [float(row[1]) for row in data_rows]
        crop = _label(name["crop"])
        seen: set[str] = set()
        for j in range(2, len(rows[band_row])):
            raw = [row[j] for row in data_rows]
            if all(_number(cell) is None for cell in raw):
                # Spacer columns are blank; a few carry a header but no values.
                if _text(rows[band_row][j]) is not None:
                    stats.empty_columns += 1
                continue
            letter = _column_letter(j)
            header = _text(rows[band_row][j])
            meta = {label: rows[i][j] for label, i in label_rows.items()}
            plot = _text(meta.get("Plot ID"))
            corrected = _text(meta.get("Corrected Plot ID"))
            day_number = _number(meta.get("Julian Day"))
            day = int(day_number) if day_number is not None else None
            if header != "Reflectance":
                logger.warning(
                    "GHISA %s: column %s (plot %s, day %s) has no 'Reflectance' header; excluded",
                    sheet,
                    letter,
                    plot,
                    day,
                )
                stats.unlabelled.append(f"{sheet} column {letter} (plot {plot}, day {day})")
                continue
            key = f"{sheet}/{plot}/{day}" if plot and day is not None else f"{sheet}/{letter}"
            if key in seen:
                key = f"{key}/{letter}"
            seen.add(key)
            if key in _ASD_REJECTED:
                logger.warning("GHISA ASD spectrum %s left out: %s", key, _ASD_REJECTED[key])
                stats.rejected.append(f"{key} ({_ASD_REJECTED[key]})")
                continue
            date = _date_from_day_of_year(year, day) if day is not None else None
            sample_plot = corrected or plot
            extra: dict[str, Any] = {
                "geometry_rule": _GEOMETRY_RULE_ASD,
                "crop": name["crop"],
                "study_area": study_area,
                "plot_id": plot,
                "julian_day": day,
                "source_sheet": sheet,
                "source_column": letter,
            }
            if corrected:
                extra["corrected_plot_id"] = corrected
            extra.update(_coordinates(meta.get("Lat"), meta.get("Long")))
            when = date.isoformat() if date else str(year)
            yield _Spectrum(
                dataset_id=CASIA_ASD,
                original_id=key,
                local_id=f"{CASIA_ASD}_{key}",
                name=f"{crop}, plot {sample_plot} (ASD field spectrum, {study_area}, {when})",
                material=_crop_material(crop),
                sample=Sample(id=sample_plot, origin=f"{study_area}, {country}"),
                measurement=Measurement(
                    quantity=Quantity.REFLECTANCE,
                    geometry=Geometry.UNKNOWN,
                    instrument=_ASD,
                    instrument_type="field_spectrometer",
                    date=date,
                    processing=["resampled"],
                    venue="field",
                ),
                wavelengths=wavelengths,
                raw=raw,
                divisor=1,
                zero_is_fill=True,
                extra=extra,
            )


# ---------------------------------------------------------------------------
# GHISACCVDESIS (xlsx)
# ---------------------------------------------------------------------------

_DESIS_COLUMNS = ("Unique_id", "Sensor", "Year", "Month", "class", "long", "lat")


def _iter_desis(path: Path) -> Iterator[_Spectrum]:
    """Parse ``GHISACCVDESIS_2021_001_speclib.xlsx``.

    Args:
        path: The workbook.

    Yields:
        One spectrum per data row.

    Raises:
        GhisaFormatError: If the layout is not as expected or a crop class is
            unknown.
    """
    sheets = _read_workbook(path)
    if not sheets:
        raise GhisaFormatError(f"{path.name}: no sheets")
    sheet, rows = sheets[0]
    header_index = next(
        (i for i, row in enumerate(rows) if row and _text(row[0]) == "Unique_id"), None
    )
    if header_index is None:
        raise GhisaFormatError(f"{sheet}: no header row starting with 'Unique_id'")
    preamble = _first_cells(rows, header_index)
    _check_instrument(CCV_DESIS, preamble, sheet)
    header = rows[header_index]
    names = [_text(h) for h in header]
    missing = [c for c in _DESIS_COLUMNS if c not in names]
    if missing:
        raise GhisaFormatError(f"{sheet}: header lacks columns {missing}")
    col = {c: names.index(c) for c in _DESIS_COLUMNS}
    bands = [(j, float(h)) for j, h in enumerate(header) if isinstance(h, (int, float))]
    wavelengths = [w for _, w in bands]
    for row in rows[header_index + 1 :]:
        if all(cell is None for cell in row):
            continue
        uid = _text(row[col["Unique_id"]]) or ""
        class_raw = _text(row[col["class"]]) or ""
        if class_raw not in _DESIS_CLASSES:
            raise GhisaFormatError(f"{sheet}: unknown crop class {class_raw!r} (row {uid})")
        label, category = _DESIS_CLASSES[class_raw]
        year = _text(row[col["Year"]])
        month = _text(row[col["Month"]])
        measurement, extra = _spaceborne_measurement(_DESIS, _GEOMETRY_RULE_DESIS, None, [])
        extra.update(
            {
                "crop_class": class_raw,
                "sensor_product": _text(row[col["Sensor"]]),
                "acquisition_year": int(year) if year and year.isdigit() else year,
                "acquisition_month": month,
            }
        )
        latitude, longitude = _number(row[col["lat"]]), _number(row[col["long"]])
        if latitude is not None and longitude is not None:
            extra["latitude"] = latitude
            extra["longitude"] = longitude
        if category is MaterialCategory.VEGETATION:
            material = _crop_material(label)
        else:
            material = Material(
                name=label,
                category=category,
                subcategory=f"Cropland Data Layer class: {class_raw}",
                keywords=["agriculture", class_raw.replace("_", " ")],
            )
        yield _Spectrum(
            dataset_id=CCV_DESIS,
            original_id=uid,
            local_id=f"{CCV_DESIS}_{uid}",
            name=f"{label} (DESIS, California Central Valley, {month} {year})",
            material=material,
            sample=Sample(origin="California's Central Valley, United States of America"),
            measurement=measurement,
            wavelengths=wavelengths,
            raw=[row[j] for j, _ in bands],
            divisor=100,
            zero_is_fill=False,
            extra=extra,
        )


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def _manual_download_message(target: Path, missing: Sequence[str]) -> str:
    """Explain where to get the GHISA files and where to put them.

    Args:
        target: The directory the files belong in.
        missing: File names not found there.

    Returns:
        The message.
    """
    pages = "\n".join(f"  {short}: {url}" for short, url in GHISA_PRODUCT_PAGES.items())
    files = "\n".join(f"  {name}" for name in GHISA_FILES.values())
    return (
        "GHISA cannot be downloaded automatically: LP DAAC requires an Earthdata login "
        "(https://urs.earthdata.nasa.gov). Download these four files from the product pages\n"
        f"{pages}\n"
        f"and place them in {target}:\n{files}\n"
        f"Missing now: {', '.join(missing)}."
    )


def _sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file.

    Args:
        path: The file.

    Returns:
        The digest.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class GhisaLoader(BaseLoader):
    """Loader for the GHISA products (CONUS, Central Asia, California Central Valley DESIS)."""

    def __init__(self) -> None:
        """Initialise the per-load accounting."""
        self._counts: dict[str, int] = {}
        self._available: dict[str, int] = {}
        self._fatal = 0
        self._excluded: list[str] = []

    @property
    def supports_auto_download(self) -> bool:
        """GHISA needs an Earthdata login, so files are placed by hand."""
        return False

    @property
    def fatal_error_count(self) -> int:
        """Files and spectra rejected in a way that leaves the collection incomplete.

        Returns:
            Missing or unreadable product files, plus spectra whose scale does
            not fit their product or whose record failed validation.
        """
        return self._fatal

    def source_name(self) -> str:
        """Return the collection id."""
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the collection metadata, marked ``subset`` if spectra were left out.

        Returns:
            The footer ``collection`` object.
        """
        if not self._excluded:
            return GHISA_COLLECTION
        return GHISA_COLLECTION.model_copy(
            update={
                "inclusion": Inclusion.SUBSET,
                "inclusion_notes": "Every spectrum of the three GHISA V001 products except: "
                + "; ".join(self._excluded)
                + ".",
            }
        )

    def datasets(self) -> dict[str, DatasetInfo]:
        """Return the product files seen by the last :meth:`load`.

        Returns:
            Dataset metadata keyed by dataset id, for datasets with spectra.
        """
        out: dict[str, DatasetInfo] = {}
        for dataset_id, base in _DATASET_BASE.items():
            included = self._counts.get(dataset_id, 0)
            if not included:
                continue
            available = self._available.get(dataset_id, included)
            subset = available != included
            out[dataset_id] = DatasetInfo(
                id=dataset_id,
                license=GHISA_LICENSE,
                organization=_ORGANIZATION,
                inclusion=Inclusion.SUBSET if subset else Inclusion.COMPLETE,
                inclusion_notes=(
                    f"{available - included} of {available} spectra left out; see the "
                    "collection's inclusion_notes."
                    if subset
                    else None
                ),
                spectra_available=available,
                spectra_included=included,
                **base,
            )
        return out

    def download(self, target_dir: Path) -> Path:
        """Check that the GHISA files have been placed in ``target_dir``.

        Like the other manual-download loaders, this creates ``target_dir``
        so the files can be placed there.

        Args:
            target_dir: Directory holding (or meant to hold) the four files,
                directly or in a ``ghisa/`` subdirectory.

        Returns:
            The directory holding the files.

        Raises:
            FileNotFoundError: If any file is missing; the message lists the
                files, the Earthdata product pages and the target directory.
            GhisaChecksumError: If a file's SHA-256 is not the one in
                :data:`GHISA_SHA256`.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        base = self._base_dir(target_dir)
        missing = [name for name in GHISA_FILES.values() if not (base / name).is_file()]
        if missing:
            raise FileNotFoundError(_manual_download_message(target_dir, missing))
        wrong = [
            f"{name} (SHA-256 {actual}, expected {GHISA_SHA256[dataset_id]})"
            for dataset_id, name in GHISA_FILES.items()
            if (actual := _sha256(base / name)) != GHISA_SHA256[dataset_id]
        ]
        if wrong:
            raise GhisaChecksumError(
                f"GHISA files in {base} are not the published V001 files: "
                + "; ".join(wrong)
                + ". Download them again from the LP DAAC product pages: an Earthdata "
                "login page saved under the file name, or an interrupted download, "
                "looks like this."
            )
        logger.info("All GHISA files present and verified in %s", base)
        return base

    @staticmethod
    def _base_dir(source_dir: Path) -> Path:
        """Accept either the directory of the files or its parent.

        Args:
            source_dir: Directory given by the user.

        Returns:
            ``source_dir/ghisa`` when that exists, else ``source_dir``.
        """
        sub = source_dir / COLLECTION_ID
        return sub if sub.is_dir() else source_dir

    def load(self, source_dir: Path) -> Iterator[SpectrumRecord]:
        """Parse the four GHISA files and yield one record per spectrum.

        A missing or unreadable file is logged and counted in
        :attr:`fatal_error_count`, and the other files are still read.

        Args:
            source_dir: Directory holding the files (or its parent).

        Yields:
            A ``SpectrumRecord`` per spectrum.
        """
        base = self._base_dir(source_dir)
        self._counts = {}
        self._available = {}
        self._fatal = 0
        self._excluded = []
        asd_stats = _AsdStats()
        parsers: dict[str, Callable[[Path], Iterator[_Spectrum]]] = {
            CONUS: _iter_conus,
            CASIA_HYPERION: _iter_casia_hyperion,
            CASIA_ASD: lambda p: _iter_casia_asd(p, asd_stats),
            CCV_DESIS: _iter_desis,
        }
        seen_ids: set[str] = set()
        for dataset_id, filename in GHISA_FILES.items():
            path = base / filename
            if not path.is_file():
                logger.error("GHISA file missing: %s", path)
                self._fatal += 1
                continue
            logger.info("Reading %s", path.name)
            try:
                for spectrum in parsers[dataset_id](path):
                    self._available[dataset_id] = self._available.get(dataset_id, 0) + 1
                    record = self._build(spectrum, seen_ids)
                    if record is not None:
                        self._counts[dataset_id] = self._counts.get(dataset_id, 0) + 1
                        yield record
            except (GhisaFormatError, OSError, csv.Error) as exc:
                logger.error("Cannot read GHISA file %s: %s", path.name, exc)
                self._fatal += 1
        if asd_stats.unlabelled:
            self._available[CASIA_ASD] = self._available.get(CASIA_ASD, 0) + len(
                asd_stats.unlabelled
            )
            self._excluded.append(
                f"{len(asd_stats.unlabelled)} ASD column(s) without the 'Reflectance' header "
                "every spectrum column carries, whose values are not a usable spectrum ("
                + ", ".join(asd_stats.unlabelled)
                + ")"
            )
        if asd_stats.rejected:
            self._available[CASIA_ASD] = self._available.get(CASIA_ASD, 0) + len(asd_stats.rejected)
            self._excluded.append(
                f"{len(asd_stats.rejected)} ASD spectra that are unusable as a whole: "
                + "; ".join(asd_stats.rejected)
            )
        if asd_stats.empty_columns:
            logger.info(
                "GHISA ASD: %d columns with a header but no values ignored",
                asd_stats.empty_columns,
            )

    def _build(self, spectrum: _Spectrum, seen_ids: set[str]) -> SpectrumRecord | None:
        """Turn a parsed spectrum into a record, or reject it.

        Args:
            spectrum: The parsed spectrum.
            seen_ids: Record ids already produced (duplicates are rejected).

        Returns:
            The record, or ``None`` when it is rejected (counted as fatal).
        """
        where = f"{spectrum.dataset_id} {spectrum.original_id}"
        problem = _check_scale(spectrum.wavelengths, spectrum.raw, spectrum.divisor)
        if problem is not None:
            logger.error("GHISA %s: scale check failed: %s", where, problem)
            self._fatal += 1
            return None
        values, value_extra = clean_values(
            spectrum.wavelengths,
            spectrum.raw,
            spectrum.divisor,
            zero_is_fill=spectrum.zero_is_fill,
        )
        if all(math.isnan(v) for v in values):
            logger.error("GHISA %s: no valid values", where)
            self._fatal += 1
            return None
        wavelengths, values, axis_extra = monotonic_axis(spectrum.wavelengths, values)
        record_id = spectrum_id(COLLECTION_ID, spectrum.local_id)
        if record_id in seen_ids:
            logger.error("GHISA %s: duplicate id %s", where, record_id)
            self._fatal += 1
            return None
        extra = {**spectrum.extra, **value_extra, **axis_extra}
        try:
            record = SpectrumRecord(
                id=record_id,
                collection=COLLECTION_ID,
                original_id=spectrum.original_id,
                name=spectrum.name,
                license=GHISA_LICENSE,
                dataset_id=spectrum.dataset_id,
                material=spectrum.material,
                sample=spectrum.sample,
                measurement=spectrum.measurement,
                spectral_data=SpectralData(
                    wavelength_unit=WavelengthUnit.NANOMETERS,
                    wavelengths=wavelengths,
                    values=values,
                ),
                extra=extra,
            )
        except ValueError as exc:
            logger.error("GHISA %s: record failed validation: %s", where, exc)
            self._fatal += 1
            return None
        seen_ids.add(record_id)
        return record


__all__ = [
    "GhisaLoader",
    "GHISA_FILES",
    "GHISA_PRODUCT_PAGES",
    "GHISA_SHA256",
    "GhisaChecksumError",
    "HYPERION_BAND_CENTRES_NM",
    "clean_values",
]
