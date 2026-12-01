"""Loader for MADLib, the MArine Debris hyperspectral reference Library collection.

MADLib (Ohall, Bisson and Rivero-Calle, 2025; 4TU.ResearchData,
doi:10.4121/059551d3-2383-4e20-af2d-011c9a59d3ac.v1, CC BY 4.0) compiles the
reflectance of 3,032 marine-debris samples (plastic and non-plastic) from 13
published datasets, harmonised to one 280-2500 nm axis at 1 nm and paired with
standardised per-sample metadata. The data description is Ohall et al. (2025),
Earth Syst. Sci. Data 17, 7293-7311, doi:10.5194/essd-17-7293-2025.

Files (all from the 4TU record, version 1):

* ``MADLibSpectralData.csv``: one row per (DataType, DatasetNumber,
  SampleNumber). ``DataType`` is ``Mean``, ``Median`` or ``StDev`` (computed over
  the sample's replicate measurements; ``Replicates`` gives their number) or
  ``Single`` for the six samples without replicates. ``Flags`` is 1 when more
  than half of the source's original range is NaN. Band columns are ``x280`` to
  ``x2500`` (nm). Missing bands are ``NaN`` (the ReadMe's only missing-data code).
* ``MADLibMetaData.csv``: one row per sample, joined on DatasetNumber and
  SampleNumber (polymer, object type, colour, size, weathering, aqueous state,
  setting, instrument, lighting, reference panel, field of view, ...).
* ``ReadMe.txt``: the column definitions and the 13 dataset citations.

What a record is
----------------
One record per sample: the ``Mean`` row, flagged ``averaged`` and carrying the
sample's ``StDev`` row as ``values_stddev`` (NaN wherever the value is NaN;
``extra.stddev_masked_band_count`` counts bands where MADLib kept a deviation
for a removed value), or the ``Single`` row. ``Median``
rows are an alternative summary of the same replicates and are not included;
neither are ``Mean`` rows with no valid band (MADLib removed all of their data).
MADLib does not publish the individual replicates. Leading and trailing bands
that are NaN in the values are trimmed (the source pads every spectrum to
280-2500 nm with NaN); nothing is interpolated or resampled.

Scale
-----
MADLib does not state a unit for its spectra ("relative reflectance", ESSD
section 2.1). The published values are fractions: the valid values of the
whole file lie between -0.022 and 1.96, the per-dataset medians between 0.0007
(submerged plastics over a black background) and 0.39, and white pellets and
panels reach 0.9-1.0. A percent scale would put white plastic below 2 %. The
values are therefore stored unchanged, with
``extra["source_reflectance_divisor"] = 1``.

Geometry (spec section 4.2), from each sample's own metadata
------------------------------------------------------------
MADLib records the setup of every sample: ``Setting`` (Indoors/Outdoors),
``Lighting`` and ``FoV (deg)`` ("field of view of the bare fiber optic or fore
optic lens", ReadMe), measured with a point spectroradiometer at a fixed height
and ratioed to a reference panel (``Reference Standard``). ESSD section 2.4.6:
samples were measured "indoors using tungsten halogen lamps, or outdoors using
sunlight". So:

* Indoors, halogen lamp, a stated FoV: lamp illumination and a conical view,
  ``biconical`` (rule ``indoor_lamp_conical_view``).
* Outdoors, ambient sunlight, a stated FoV: sky illumination and a fore-optic,
  ``hemispherical_conical`` (rule ``outdoor_sun_conical_view``).
* Anything else (no FoV, or a setting and lighting that disagree):
  ``unknown`` (rule ``setup_not_documented``).

The rule is recorded per record in ``extra["geometry_rule"]``.

Licence: CC BY 4.0 for the whole compilation (4TU record). Each of the 13
source datasets is a dataset of the collection, with its own citation.
"""

from __future__ import annotations

import csv
import hashlib
import http.client
import logging
import math
import os
import re
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from openspeclib.loaders.base import (
    BaseLoader,
    TransientDownloadError,
    is_transient_http_status,
    mask_invalid_values,
    retry_transient,
    spectrum_id,
)
from openspeclib.models import (
    CollectionInfo,
    DatasetInfo,
    Geometry,
    Inclusion,
    Material,
    MaterialCategory,
    Measurement,
    Quality,
    Quantity,
    Sample,
    SpectralData,
    SpectrumRecord,
    WavelengthUnit,
)

logger = logging.getLogger(__name__)

COLLECTION_ID = "madlib"
MADLIB_VERSION = "1"
MADLIB_DOI = "10.4121/059551d3-2383-4e20-af2d-011c9a59d3ac.v1"
MADLIB_PAPER_DOI = "10.5194/essd-17-7293-2025"
MADLIB_LICENSE = "CC-BY-4.0"
MADLIB_ARTICLE_UUID = "059551d3-2383-4e20-af2d-011c9a59d3ac"

SPECTRA_FILE = "MADLibSpectralData.csv"
METADATA_FILE = "MADLibMetaData.csv"
README_FILE = "ReadMe.txt"


@dataclass(frozen=True)
class SourceFile:
    """One file of the 4TU.ResearchData record.

    Attributes:
        name: File name on disk.
        uuid: 4TU file uuid (part of the download URL).
        size: Size in bytes, as the 4TU API lists it.
        md5: MD5 checksum the 4TU API publishes (``computed_md5``).
    """

    name: str
    uuid: str
    size: int
    md5: str

    @property
    def url(self) -> str:
        """Return the file's download URL."""
        return f"https://data.4tu.nl/file/{MADLIB_ARTICLE_UUID}/{self.uuid}"


# From https://data.4tu.nl/v2/articles/059551d3-2383-4e20-af2d-011c9a59d3ac/files
# (version 1). A new 4TU version gets new file uuids, so these pin version 1.
MADLIB_FILES: tuple[SourceFile, ...] = (
    SourceFile(
        README_FILE,
        "9ba07f61-1e9d-42a9-a097-b72d4df6f319",
        7085,
        "1a33854f4ef071409807a3757e4b66e8",
    ),
    SourceFile(
        METADATA_FILE,
        "3f7cac62-bfcc-4b97-b171-7d493036accf",
        980639,
        "b580896895757e9a8592832e074a59a9",
    ),
    SourceFile(
        SPECTRA_FILE,
        "0032cfba-24be-4782-96e4-c246d7336c00",
        209264389,
        "c1c8486a023c6b09553334e56a8974e1",
    ),
)

MADLIB_CITATION = (
    "Ohall, A., Bisson, K., and Rivero-Calle, S.: MArine Debris hyperspectral reference Library "
    "collection (MADLib), Version 1, 4TU.ResearchData [dataset], "
    f"https://doi.org/{MADLIB_DOI}, 2025. Described in: Ohall, A., Bisson, K., Garaba, S. P., "
    "and Rivero-Calle, S.: The MArine Debris hyperspectral reference Library collection "
    f"(MADLib), Earth Syst. Sci. Data, 17, 7293-7311, https://doi.org/{MADLIB_PAPER_DOI}, 2025."
)

MADLIB_COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="MArine Debris hyperspectral reference Library collection (MADLib)",
    description=(
        "Reflectance of marine debris (plastic and non-plastic: pellets, sheets, fragments, "
        "rope, foam, bottles, glass, metal and more; pristine, lab-weathered, biofouled and "
        "ocean-harvested) measured dry, wet, floating and submerged, compiled from 13 "
        "published datasets. MADLib harmonised the spectra to 280-2500 nm at 1 nm, corrected "
        "detector splice steps by offsetting the outer detector regions to the middle one, "
        "and replaced noisy regions (visually identified) with NaN (Ohall et al. 2025, ESSD, "
        "section 2.3). Per-sample metadata (polymer, object, colour, size, weathering, aqueous "
        "state, water type, setup) is kept in extra."
    ),
    version=MADLIB_VERSION,
    url=f"https://doi.org/{MADLIB_DOI}",
    doi=MADLIB_DOI,
    publisher="4TU.ResearchData",
    license=MADLIB_LICENSE,
    citation=MADLIB_CITATION,
    inclusion=Inclusion.SUBSET,
    inclusion_notes="Set by the loader from the ingest.",
    keywords=["marine debris", "plastic", "polymer", "microplastic", "hyperspectral"],
)


@dataclass(frozen=True)
class SourceDataset:
    """One of the 13 datasets MADLib compiles (ReadMe, "Dataset 1" to "Dataset 13").

    Attributes:
        title: Title of the source dataset or article.
        authors: Authors, semicolon-delimited.
        doi: DOI of the source dataset or article.
        citation: The citation as the MADLib ReadMe gives it.
    """

    title: str
    authors: str
    doi: str
    citation: str


# Citations verbatim from MADLib's ReadMe.txt (DOIs as given there).
MADLIB_DATASETS: dict[int, SourceDataset] = {
    1: SourceDataset(
        "Indoor spectroradiometric characterization of plastic litters commonly polluting the "
        "Mediterranean Sea: toward the application of multispectral imagery",
        "Corbari, L.; Maltese, A.; Capodici, F.; Mangano, M. C.; Sarà, G.; Ciraolo, G.",
        "10.1038/s41598-020-74543-6",
        "Corbari, L., Maltese, A., Capodici, F., Mangano, M. C., Sarà, G., and Ciraolo, G.: "
        "Indoor spectroradiometric characterization of plastic litters commonly polluting the "
        "Mediterranean Sea: toward the application of multispectral imagery, Scientific "
        "Reports 2020 10:1, 10, https://doi.org/10.1038/s41598-020-74543-6, 2020.",
    ),
    2: SourceDataset(
        "Dataset of spectral reflectances and hypercubes of submerged plastic litter, including "
        "COVID-19 medical waste, pristine plastics, and ocean-harvested plastics",
        "de Vries, R. V. F.; Garaba, S. P.",
        "10.4121/769cc482-b104-4927-a94b-b16f6618c3b3.v1",
        "de Vries, R. V. F. and Garaba, S. P.: Dataset of spectral reflectances and hypercubes "
        "of submerged plastic litter, including COVID-19 medical waste, pristine plastics, and "
        "ocean-harvested plastics, 4TU.ResearchData [dataset], "
        "https://doi.org/10.4121/769cc482-b104-4927-a94b-b16f6618c3b3.v1, 2023.",
    ),
    3: SourceDataset(
        "Dataset of spectral reflectances and hypercubes of submerged biofouled, pristine, and "
        "ocean-harvested marine litter",
        "de Vries, R. V. F.; Garaba, S. P.; Royer, S.-J.",
        "10.4121/7c53b72a-be97-478b-9288-ff9c850de64b.v1",
        "de Vries, R. V. F., Garaba, S. P., and Royer, S.-J.: Dataset of spectral reflectances "
        "and hypercubes of submerged biofouled, pristine, and ocean-harvested marine litter, "
        "4TU.ResearchData. [dataset], "
        "https://doi.org/10.4121/7c53b72a-be97-478b-9288-ff9c850de64b.v1, 2023.",
    ),
    4: SourceDataset(
        "Field and laboratory measured floating matter reflectance initial results",
        "English, D. C.; Hu, C.",
        "10.21232/NxTTJsta",
        "English, D. C. and Hu, C.: Field and laboratory measured floating matter reflectance "
        "initial results, EcoSIS [dataset], https://doi.org/10.21232/NxTTJsta, 2020.",
    ),
    5: SourceDataset(
        "Concentration, anisotropic and apparent colour effects on optical reflectance "
        "properties of virgin and ocean-harvested plastics",
        "Garaba, S. P.; Arias, M.; Corradi, P.; Harmel, T.; de Vries, R.; Lebreton, L.",
        "10.1016/j.jhazmat.2020.124290",
        "Garaba, S. P., Arias, M., Corradi, P., Harmel, T., Vries, R. d., and Lebreton, L.: "
        "Concentration, anisotropic and apparent colour effects on optical reflectance "
        "properties of virgin and ocean-harvested plastics, Journal of Hazardous Materials, "
        "406, https://doi.org/10.1016/j.jhazmat.2020.124290, 2021.",
    ),
    6: SourceDataset(
        "Spectral reflectance measurements of dry and wet virgin plastics at varying water "
        "depth and water clarity from UV to SWIR (SEV-1)",
        "Garaba, S. P.; de Vries, R. V. F.; Knaeps, E.; Mijnendonckx, J.; Sterckx, S.",
        "10.4121/uuid:9ee3be54-9132-415a-aaf2-c7fbf32d2199",
        "Garaba, S. P., de Vries, R. V. F., Knaeps, E., Mijnendonckx, J., and Sterckx, S.: "
        "Spectral reflectance measurements of dry and wet virgin plastics at varying water "
        "depth and water clarity from UV to SWIR (SEV-1), 4TU.ResearchData [dataset], "
        "https://doi.org/10.4121/uuid:9ee3be54-9132-415a-aaf2-c7fbf32d2199, 2020.",
    ),
    7: SourceDataset(
        "Spectral reference library of 11 types of virgin plastic pellets common in marine "
        "plastic debris",
        "Garaba, S. P.; Dierssen, H. M.",
        "10.21232/C27H34",
        "Garaba, S. P. and Dierssen, H. M.: Spectral reference library of 11 types of virgin "
        "plastic pellets common in marine plastic debris, EcoSIS [dataset], "
        "https://doi.org/10.21232/C27H34, 2017.",
    ),
    8: SourceDataset(
        "Spectral reflectance of dry and wet marine-harvested microplastics from Kamilo Point, "
        "Pacific Ocean",
        "Garaba, S. P.; Dierssen, H. M.",
        "10.21232/r7gg-yv83",
        "Garaba, S. P. and Dierssen, H. M.: Spectral reflectance of dry and wet "
        "marine-harvested microplastics from Kamilo Point, Pacific Ocean., EcoSIS [dataset], "
        "https://doi.org/10.21232/r7gg-yv83, 2019a.",
    ),
    9: SourceDataset(
        "Spectral reflectance of dry marine-harvested microplastics from North Atlantic and "
        "Pacific Ocean",
        "Garaba, S. P.; Dierssen, H. M.",
        "10.21232/jyxq-1m66",
        "Garaba, S. P. and Dierssen, H. M.: Spectral reflectance of dry marine-harvested "
        "microplastics from North Atlantic and Pacific Ocean., EcoSIS [dataset], "
        "https://doi.org/10.21232/jyxq-1m66, 2019b.",
    ),
    10: SourceDataset(
        "Spectral reflectance of washed ashore macroplastics",
        "Garaba, S. P.; Dierssen, H. M.",
        "10.21232/ex5j-0z25",
        "Garaba, S. P. and Dierssen, H. M.: Spectral reflectance of washed ashore "
        "macroplastics., EcoSIS [dataset], https://doi.org/10.21232/ex5j-0z25, 2019c.",
    ),
    11: SourceDataset(
        "Spectral reflectance measurements of dry and wet plastic materials, asphalt, concrete "
        "klinker from UV-350 nm to SWIR-2500 nm around Spuikom, Belgium",
        "Garaba, S. P.; Castagna, A.; Devriese, L. I.; Dierssen, H. M.; Everaert, G.; "
        "Knaeps, E.; Sterckx, S.",
        "10.1594/PANGAEA.937185",
        "Garaba, S. P., Castagna, A., Devriese, L. I., Dierssen, H. M., Everaert, G., Knaeps, "
        "E., and Sterckx, S.: Spectral reflectance measurements of dry and wet plastic "
        "materials, asphalt, concrete klinker from UV-350 nm to SWIR-2500 nm around Spuikom, "
        "Belgium, PANGAEA [dataset], https://doi.org/10.1594/PANGAEA.937185, 2021.",
    ),
    12: SourceDataset(
        "Hyperspectral reflectance dataset for dry, wet and submerged plastics in clear and "
        "turbid water",
        "Leone, G.; Catarino, A. I.; De Keukelaere, L.; Bossaer, M.; Knaeps, E.; Everaert, G.",
        "10.14284/530",
        "Leone, G., Catarino, A. I., De Keukelaere, L., Bossaer, M., Knaeps, E., and Everaert, "
        "G.: Hyperspectral reflectance dataset for dry, wet and submerged plastics in clear and "
        "turbid water, Marine Data Archive [dataset], https://doi.org/10.14284/530, 2021.",
    ),
    13: SourceDataset(
        "Indoor laboratory experiments for beach litter spectroradiometric analyses",
        "Corbari, L.; Minacapilli, M.; Ciraolo, G.; Capodici, F.",
        "10.1038/s41598-024-74278-8",
        "Corbari, L., Minacapilli, M., Ciraolo, G., and Capodici, F.: Indoor laboratory "
        "experiments for beach litter spectroradiometric analyses, Scientific Reports 2024 "
        "14:1, 14, https://doi.org/10.1038/s41598-024-74278-8, 2024.",
    ),
}

DATASET_LICENSE_NOTE = (
    "Licence of the MADLib compilation (CC BY 4.0, 4TU.ResearchData), under which these "
    "spectra were republished. MADLib does not restate the licence of the original dataset; "
    "cite both MADLib and this dataset."
)

# The fixed columns before the band columns of MADLibSpectralData.csv.
SPECTRA_ID_COLUMNS = ("DataType", "DatasetNumber", "SampleNumber", "Replicates", "Flags")
_BAND_COLUMN = re.compile(r"^x([0-9]+(?:\.[0-9]+)?)$")

DATA_TYPE_MEAN = "Mean"
DATA_TYPE_MEDIAN = "Median"
DATA_TYPE_STDEV = "StDev"
DATA_TYPE_SINGLE = "Single"
_DATA_TYPES = {DATA_TYPE_MEAN, DATA_TYPE_MEDIAN, DATA_TYPE_STDEV, DATA_TYPE_SINGLE}

# The colour indicator columns of MADLibMetaData.csv (1 = present).
COLOR_COLUMNS = (
    "White",
    "Transparent",
    "Red",
    "Orange",
    "Yellow",
    "Green",
    "Blue",
    "Purple",
    "Brown",
    "Gray",
    "Black",
    "Multi",
)

# Metadata columns copied to ``extra`` as text: column -> extra key.
_TEXT_EXTRA = {
    "Polymer Type": "polymer_type",
    "Object Type": "object_type",
    "Object State": "object_state",
    "Categorical Size": "size_class",
    "Weathering State": "weathering_state",
    "Lab Weathering Type": "lab_weathering_type",
    "Aqueous State": "aqueous_state",
    "Water Type": "water_type",
    "Setting": "setting",
    "Lighting": "lighting",
    "Background": "background",
    "Reference Standard": "reference_standard",
}
# Metadata columns copied to ``extra`` as numbers: column -> extra key.
_NUMBER_EXTRA = {
    "Length (mm)": "length_mm",
    "Width (mm)": "width_mm",
    "Height (mm)": "height_mm",
    "Submergence Depth (mm)": "submergence_depth_mm",
    "TSM (mg/L)": "tsm_mg_per_l",
    "Algal Cell Density (cells/mL)": "algal_cell_density_cells_per_ml",
    "Pixel Coverage (%)": "pixel_coverage_percent",
    "Fixed Height from Sample (m)": "fixed_height_m",
    "FoV (deg)": "fov_deg",
    "Viewing Geometry (deg)": "viewing_angle_deg",
}

# Instruments MADLib names, and their instrument type (spec section 5): the
# ASD FieldSpec 4 and Spectral Evolution SR-3501 / SR-1901 are portable
# spectroradiometers. "Spectrix" (dataset 4, field) is not identified further
# by MADLib, so it gets no type.
_INSTRUMENT_TYPES = {
    "Analytical Spectral Devices (ASD) FieldSpec 4 Spectroradiometer": "field_spectrometer",
    "Spectral Evolution SR-3501 spectroradiometer": "field_spectrometer",
    "Spectral Evolution SR-1901 spectroradiometer": "field_spectrometer",
}

# Reference panels (``Reference Standard``) -> ``measurement_reference``. The
# SphereOptics Zenith Polymer and the Avian Fluorilon are PTFE targets; the
# verbatim name stays in ``extra["reference_standard"]``.
_REFERENCES = {
    "Labsphere 99 % Spectralon Lambertian Reflectance Panel": "spectralon",
    "Barium Sulphate reference panel": "barium_sulfate",
    "SphereOptics Zenith Polymer® SG3120 ≈99 % full material PTFE standard panel": "ptfe",
    '10" Fluorilon™ reflectance target from Avian Technologies (~98% reflectance factor)': "ptfe",
}

_LAMP_LIGHTING = "Halogen Tungsten Lamp(s)"
_SUN_LIGHTING_PREFIX = "Ambient Sunlight"

GEOMETRY_RULES: dict[str, Geometry] = {
    "indoor_lamp_conical_view": Geometry.BICONICAL,
    "outdoor_sun_conical_view": Geometry.HEMISPHERICAL_CONICAL,
    "setup_not_documented": Geometry.UNKNOWN,
}

# Object types that are not man-made debris. Everything else in MADLib is
# marine debris (manufactured or processed material: plastics, glass, metal,
# fabric, rubber, asphalt, concrete), which is ``man_made``.
_NPV_OBJECTS = {"Wood", "Cork"}
# Spectra of the measurement background or the reference panel itself.
_NON_TARGET_OBJECTS = {"Background", "Reference"}
_WATER_STATES = {"Submerged", "Floating"}


def _clean(value: str | None) -> str | None:
    """Strip a metadata cell and map MADLib's ``NaN`` (and empty) to ``None``.

    Args:
        value: The raw cell.

    Returns:
        The stripped text, or ``None`` when the cell is missing.
    """
    if value is None:
        return None
    text = value.strip()
    if not text or text == "NaN":
        return None
    return text


def _number(value: str | None) -> float | int | None:
    """Parse a numeric metadata cell.

    Args:
        value: The raw cell.

    Returns:
        An ``int`` for integral values, a ``float`` otherwise, ``None`` when
        missing.

    Raises:
        ValueError: If the cell is present but not a finite number.
    """
    text = _clean(value)
    if text is None:
        return None
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"not a finite number: {value!r}")
    return int(number) if number.is_integer() else number


def _humanise(object_type: str) -> str:
    """Turn a MADLib object type (``ManufacturedPlate``) into words (``manufactured plate``).

    Args:
        object_type: The ``Object Type`` value.

    Returns:
        Space-separated words; all-capital words (``COVID``) keep their case.
    """
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", object_type)
    return " ".join(w if w.isupper() else w.lower() for w in spaced.split())


def geometry_rule(meta: dict[str, str]) -> str:
    """Choose the geometry rule for a sample from its MADLib setup metadata.

    Args:
        meta: The sample's row of ``MADLibMetaData.csv``.

    Returns:
        A key of :data:`GEOMETRY_RULES` (see the module docstring for the
        evidence behind each).
    """
    setting = _clean(meta.get("Setting"))
    lighting = _clean(meta.get("Lighting")) or ""
    fov = _clean(meta.get("FoV (deg)"))
    if fov is None:
        return "setup_not_documented"
    if setting == "Indoors" and lighting == _LAMP_LIGHTING:
        return "indoor_lamp_conical_view"
    if setting == "Outdoors" and lighting.startswith(_SUN_LIGHTING_PREFIX):
        return "outdoor_sun_conical_view"
    return "setup_not_documented"


def material_for(meta: dict[str, str]) -> Material:
    """Describe what a MADLib sample is.

    Args:
        meta: The sample's row of ``MADLibMetaData.csv``.

    Returns:
        The material: name from polymer and object type, category
        ``man_made`` for debris (``npv`` for wood and cork, ``water`` for a
        submerged or floating background, ``other`` for a dry background or
        reference panel), the polymer or object type as subcategory.
    """
    polymer = _clean(meta.get("Polymer Type"))
    object_type = _clean(meta.get("Object Type"))
    aqueous = _clean(meta.get("Aqueous State"))
    words = _humanise(object_type) if object_type else None

    name: str | None
    subcategory: str | None
    if object_type in _NON_TARGET_OBJECTS:
        category = (
            MaterialCategory.WATER
            if object_type == "Background" and aqueous in _WATER_STATES
            else MaterialCategory.OTHER
        )
        name = "Water over black background" if category is MaterialCategory.WATER else words
        subcategory = "background" if object_type == "Background" else "reference panel"
    elif object_type in _NPV_OBJECTS:
        category = MaterialCategory.NPV
        name = f"{polymer} {words}" if polymer else words
        subcategory = words
    else:
        category = MaterialCategory.MAN_MADE
        if polymer and words:
            name = f"{polymer} {words}"
        elif polymer:
            name = f"{polymer} plastic"
        elif words:
            name = words
        else:
            name = "marine debris"
        subcategory = polymer or words
    keywords = ["marine debris"]
    if polymer:
        keywords += ["plastic", polymer.lower()]
    if words and words not in keywords:
        keywords.append(words)
    if aqueous:
        keywords.append(aqueous.lower())
    assert name is not None  # every branch above names the material
    return Material(
        name=name[0].upper() + name[1:],
        category=category,
        subcategory=subcategory,
        keywords=keywords,
    )


def _sample_preparation(meta: dict[str, str]) -> str | None:
    """Summarise a sample's condition (weathering and aqueous state) in words.

    Args:
        meta: The sample's row of ``MADLibMetaData.csv``.

    Returns:
        E.g. ``"Lab Weathered (UV Exposure - Dry); Submerged 20 mm in Seawater"``,
        or ``None`` when neither is recorded.
    """
    parts: list[str] = []
    weathering = _clean(meta.get("Weathering State"))
    lab_type = _clean(meta.get("Lab Weathering Type"))
    if weathering:
        parts.append(f"{weathering} ({lab_type})" if lab_type else weathering)
    aqueous = _clean(meta.get("Aqueous State"))
    if aqueous:
        depth = _clean(meta.get("Submergence Depth (mm)"))
        water = _clean(meta.get("Water Type"))
        text = aqueous
        if depth:
            text += f" {depth} mm"
        if water:
            text += f" in {water}"
        parts.append(text)
    return "; ".join(parts) or None


def _particle_size(meta: dict[str, str]) -> str | None:
    """Format the size class and dimensions of a sample.

    Args:
        meta: The sample's row of ``MADLibMetaData.csv``.

    Returns:
        E.g. ``"Macro; 40 x 20 x 2 mm"``, or ``None`` when nothing is recorded.
    """
    dims = [
        d for d in (_clean(meta.get(c)) for c in ("Length (mm)", "Width (mm)", "Height (mm)")) if d
    ]
    size_class = _clean(meta.get("Categorical Size"))
    parts = [p for p in (size_class, " x ".join(dims) + " mm" if dims else None) if p]
    return "; ".join(parts) or None


def metadata_extra(meta: dict[str, str]) -> dict[str, Any]:
    """Copy a sample's MADLib metadata into ``extra``.

    Args:
        meta: The sample's row of ``MADLibMetaData.csv``.

    Returns:
        The recorded metadata under snake_case keys; missing values are left
        out. Colours become a list, ``Glass Presence`` a boolean
        ``glass_present`` (G = a glass plate held the sample in place).

    Raises:
        ValueError: If a numeric column holds text.
    """
    extra: dict[str, Any] = {}
    for column, key in _TEXT_EXTRA.items():
        text = _clean(meta.get(column))
        if text is not None:
            extra[key] = text
    for column, key in _NUMBER_EXTRA.items():
        try:
            number = _number(meta.get(column))
        except ValueError as exc:
            raise ValueError(f"{column}: {exc}") from exc
        if number is not None:
            extra[key] = number
    colors = [c.lower() for c in COLOR_COLUMNS if _clean(meta.get(c)) == "1"]
    if colors:
        extra["colors"] = colors
    glass = _clean(meta.get("Glass Presence"))
    if glass in ("G", "N"):
        extra["glass_present"] = glass == "G"
    return extra


def _display_name(material: Material, meta: dict[str, str], dataset: int, sample: str) -> str:
    """Build a record's display label.

    Args:
        material: The sample's material.
        meta: The sample's row of ``MADLibMetaData.csv``.
        dataset: MADLib dataset number.
        sample: MADLib sample number.

    Returns:
        E.g. ``"PP sheet, submerged 20 mm (MADLib 12/36)"``.
    """
    conditions: list[str] = []
    aqueous = _clean(meta.get("Aqueous State"))
    if aqueous:
        depth = _clean(meta.get("Submergence Depth (mm)"))
        conditions.append(f"{aqueous.lower()} {depth} mm" if depth else aqueous.lower())
    weathering = _clean(meta.get("Weathering State"))
    if weathering and weathering != "Pristine":
        conditions.append(weathering.lower())
    label = ", ".join([material.name, *conditions])
    return f"{label} (MADLib {dataset}/{sample})"


def _read_metadata(path: Path) -> dict[tuple[int, str], dict[str, str]]:
    """Read ``MADLibMetaData.csv`` keyed by (dataset number, sample number).

    Args:
        path: Path to the metadata CSV.

    Returns:
        One row per sample.

    Raises:
        ValueError: If a required column is missing, a dataset number is not
            an integer, or a sample appears twice.
    """
    rows: dict[tuple[int, str], dict[str, str]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = {"DataSetNumber", "SampleNumber", "Setting", "Lighting", "FoV (deg)"} - set(
            reader.fieldnames or []
        )
        if missing:
            raise ValueError(f"{path.name}: missing column(s) {sorted(missing)}")
        for row in reader:
            try:
                dataset = int(row["DataSetNumber"])
            except (TypeError, ValueError):
                raise ValueError(
                    f"{path.name} line {reader.line_num}: DataSetNumber "
                    f"{row['DataSetNumber']!r} is not an integer"
                ) from None
            key = (dataset, (row["SampleNumber"] or "").strip())
            if key in rows:
                raise ValueError(f"{path.name}: sample {key} appears twice")
            rows[key] = row
    return rows


def _band_axis(header: list[str], path: Path) -> np.ndarray:
    """Check the spectral CSV header and parse its band wavelengths.

    Args:
        header: The header row.
        path: The file (for messages).

    Returns:
        The wavelengths (nm) of the band columns.

    Raises:
        ValueError: If the id columns or the band columns are not as expected.
    """
    n_id = len(SPECTRA_ID_COLUMNS)
    if tuple(c.strip() for c in header[:n_id]) != SPECTRA_ID_COLUMNS:
        raise ValueError(
            f"{path.name}: expected columns {list(SPECTRA_ID_COLUMNS)} first, got {header[:n_id]}"
        )
    wavelengths: list[float] = []
    for column in header[n_id:]:
        m = _BAND_COLUMN.match(column.strip())
        if not m:
            raise ValueError(f"{path.name}: unexpected band column {column!r}")
        wavelengths.append(float(m.group(1)))
    axis = np.asarray(wavelengths, dtype=np.float64)
    if axis.size < 2 or not np.all(np.diff(axis) > 0):
        raise ValueError(f"{path.name}: band columns are not a strictly increasing axis")
    return axis


def _parse_values(cells: list[str]) -> np.ndarray:
    """Parse band cells (``NaN`` for missing) into a float array.

    Args:
        cells: The band cells of one row.

    Returns:
        The values as float64.

    Raises:
        ValueError: If a cell is not a number or ``NaN``.
    """
    return np.asarray([float(c) for c in cells], dtype=np.float64)


def _row_key(row: list[str]) -> tuple[str, int, str]:
    """Return (data type, dataset number, sample number) of a spectral row.

    Args:
        row: A data row of the spectral CSV.

    Returns:
        The row's key.

    Raises:
        ValueError: If the data type is unknown or the dataset number is not
            an integer.
    """
    data_type = row[0].strip()
    if data_type not in _DATA_TYPES:
        raise ValueError(f"unknown DataType {data_type!r}")
    return data_type, int(row[1]), row[2].strip()


def _read_stdevs(path: Path, n_columns: int) -> dict[tuple[int, str], np.ndarray]:
    """Read the ``StDev`` rows of the spectral CSV (first pass).

    Args:
        path: Path to ``MADLibSpectralData.csv``.
        n_columns: Expected number of cells per row.

    Returns:
        float32 standard deviations per (dataset, sample), only for rows with
        at least one finite value. Malformed rows are left to the second pass,
        which reports them.
    """
    stdevs: dict[tuple[int, str], np.ndarray] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if not row or row[0].strip() != DATA_TYPE_STDEV or len(row) != n_columns:
                continue
            try:
                _, dataset, sample = _row_key(row)
                values = _parse_values(row[len(SPECTRA_ID_COLUMNS) :])
            except ValueError:
                continue
            if np.isfinite(values).any():
                stdevs[(dataset, sample)] = values.astype(np.float32)
    return stdevs


class MadlibLoader(BaseLoader):
    """Loader for MADLib (4TU.ResearchData, version 1)."""

    def __init__(self) -> None:
        """Initialise the per-run counters and dataset accumulator."""
        self.stats: dict[str, int] = {}
        self._datasets: dict[str, DatasetInfo] = {}
        self._available: dict[int, int] = {}
        self._no_data: dict[int, int] = {}

    @property
    def fatal_error_count(self) -> int:
        """Rows that could not be interpreted; these fail ``ingest``.

        Returns:
            Malformed rows, samples without metadata, duplicate rows, unknown
            datasets and records that failed validation in the last load.
        """
        return sum(
            self.stats.get(k, 0)
            for k in ("malformed_rows", "no_metadata", "duplicate_rows", "unknown_dataset")
        ) + self.stats.get("build_failed", 0)

    def source_name(self) -> str:
        """Return the collection id."""
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the MADLib collection metadata, with inclusion notes from the last load.

        Returns:
            The footer ``collection`` object.
        """
        no_data = self.stats.get("no_data", 0)
        by_dataset = ", ".join(f"{n} in dataset {d}" for d, n in sorted(self._no_data.items()) if n)
        notes = (
            "One spectrum per sample: MADLib's Mean row (flagged averaged, with the StDev row "
            "as values_stddev) or, for samples without replicates, its Single row. MADLib's "
            "Median rows, an alternative summary of the same replicates, are not included; "
            "MADLib does not publish the individual replicate measurements."
        )
        if no_data:
            notes += (
                f" {no_data} Mean rows in which every band is NaN ({by_dataset}) are not "
                "included: MADLib keeps the sample's metadata but no spectral data for them."
            )
        return MADLIB_COLLECTION.model_copy(update={"inclusion_notes": notes})

    def datasets(self) -> dict[str, DatasetInfo]:
        """Return the source datasets seen by the last :meth:`load`.

        Returns:
            Dataset metadata keyed by dataset id (``ds01`` to ``ds13``).
        """
        out: dict[str, DatasetInfo] = {}
        for key, info in sorted(self._datasets.items()):
            number = int(key[2:])
            available = self._available.get(number, 0)
            included = info.spectra_included or 0
            update: dict[str, Any] = {"spectra_available": available}
            if included < available:
                update["inclusion"] = Inclusion.SUBSET
                update["inclusion_notes"] = (
                    f"{available - included} of the dataset's samples have no spectral data in "
                    "MADLib (every band NaN)."
                )
            else:
                update["inclusion"] = Inclusion.COMPLETE
            out[key] = info.model_copy(update=update)
        return out

    def download(self, target_dir: Path) -> Path:
        """Download the MADLib files from 4TU.ResearchData into ``target_dir``.

        Files already present with the published size and MD5 are skipped; an
        interrupted download resumes from its ``.part`` file.

        Args:
            target_dir: Directory to download into.

        Returns:
            ``target_dir``.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        for source in MADLIB_FILES:
            retry_transient(partial(download_file, source, target_dir / source.name), source.name)
        return target_dir

    def load(self, source_dir: Path) -> Iterator[SpectrumRecord]:
        """Parse MADLib and yield one record per sample with spectral data.

        Args:
            source_dir: Directory holding ``MADLibSpectralData.csv`` and
                ``MADLibMetaData.csv`` (or a ``madlib/`` subdirectory that does).

        Yields:
            A ``SpectrumRecord`` per Mean or Single row with a valid band.

        Raises:
            FileNotFoundError: If either CSV is missing.
            ValueError: If the spectral CSV's header is not MADLib's layout.
        """
        base = source_dir / COLLECTION_ID if (source_dir / COLLECTION_ID).is_dir() else source_dir
        spectra_path = base / SPECTRA_FILE
        metadata_path = base / METADATA_FILE
        for path in (spectra_path, metadata_path):
            if not path.is_file():
                raise FileNotFoundError(
                    f"{path} not found. Run `openspeclib download --source madlib --target "
                    f"{base}` or fetch it from https://doi.org/{MADLIB_DOI}."
                )
        self.stats = {}
        self._datasets = {}
        self._available = {}
        self._no_data = {}

        metadata = _read_metadata(metadata_path)
        with open(spectra_path, newline="", encoding="utf-8-sig") as f:
            header = next(csv.reader(f), None)
        if not header:
            raise ValueError(f"{spectra_path.name}: empty file (no header row)")
        axis = _band_axis(header, spectra_path)
        n_columns = len(header)
        stdevs = _read_stdevs(spectra_path, n_columns)

        seen: set[tuple[str, int, str]] = set()
        samples: set[tuple[int, str]] = set()
        with open(spectra_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader)
            for line, row in enumerate(reader, start=2):
                if not row:
                    continue
                try:
                    if len(row) != n_columns:
                        raise ValueError(f"{len(row)} cells, expected {n_columns}")
                    data_type, dataset, sample = _row_key(row)
                    values = _parse_values(row[len(SPECTRA_ID_COLUMNS) :])
                except ValueError as exc:
                    self._bump("malformed_rows")
                    logger.error("%s line %d: malformed row: %s", spectra_path.name, line, exc)
                    continue
                key = (data_type, dataset, sample)
                if key in seen:
                    self._bump("duplicate_rows")
                    logger.error("%s line %d: duplicate row %s", spectra_path.name, line, key)
                    continue
                seen.add(key)
                if data_type == DATA_TYPE_MEDIAN:
                    self._bump("median_rows_excluded")
                    continue
                if data_type == DATA_TYPE_STDEV:
                    continue
                if (dataset, sample) in samples:
                    self._bump("duplicate_rows")
                    logger.error(
                        "%s line %d: sample %s has both a Mean and a Single row",
                        spectra_path.name,
                        line,
                        (dataset, sample),
                    )
                    continue
                samples.add((dataset, sample))
                if dataset not in MADLIB_DATASETS:
                    self._bump("unknown_dataset")
                    logger.error("%s line %d: unknown dataset %d", spectra_path.name, line, dataset)
                    continue
                meta = metadata.get((dataset, sample))
                if meta is None:
                    self._bump("no_metadata")
                    logger.error(
                        "%s line %d: no metadata for dataset %d sample %s",
                        spectra_path.name,
                        line,
                        dataset,
                        sample,
                    )
                    continue
                self._available[dataset] = self._available.get(dataset, 0) + 1
                masked = np.asarray(mask_invalid_values(values.tolist()), dtype=np.float64)
                finite = np.flatnonzero(np.isfinite(masked))
                if finite.size == 0:
                    self._bump("no_data")
                    self._no_data[dataset] = self._no_data.get(dataset, 0) + 1
                    continue
                try:
                    record = self._build_record(
                        row=row,
                        data_type=data_type,
                        dataset=dataset,
                        sample=sample,
                        meta=meta,
                        axis=axis,
                        values=masked,
                        stdev=stdevs.get((dataset, sample)),
                        span=(int(finite[0]), int(finite[-1]) + 1),
                    )
                except ValueError:
                    self._bump("build_failed")
                    logger.error(
                        "MADLib dataset %d sample %s: record failed validation",
                        dataset,
                        sample,
                        exc_info=True,
                    )
                    continue
                self._count_dataset(dataset)
                yield record
        logger.info("MADLib: %s", dict(sorted(self.stats.items())))

    def _bump(self, key: str) -> None:
        """Increase a counter in :attr:`stats`.

        Args:
            key: Counter name.
        """
        self.stats[key] = self.stats.get(key, 0) + 1

    def _count_dataset(self, dataset: int) -> None:
        """Add one included spectrum to a dataset's footer entry.

        Args:
            dataset: MADLib dataset number.
        """
        key = dataset_id(dataset)
        info = self._datasets.get(key)
        if info is None:
            source = MADLIB_DATASETS[dataset]
            self._datasets[key] = DatasetInfo(
                id=key,
                title=source.title,
                url=f"https://doi.org/{source.doi}",
                doi=source.doi,
                license=MADLIB_LICENSE,
                license_note=DATASET_LICENSE_NOTE,
                citation=source.citation,
                authors=source.authors,
                spectra_included=1,
            )
        else:
            info.spectra_included = (info.spectra_included or 0) + 1

    def _build_record(
        self,
        *,
        row: list[str],
        data_type: str,
        dataset: int,
        sample: str,
        meta: dict[str, str],
        axis: np.ndarray,
        values: np.ndarray,
        stdev: np.ndarray | None,
        span: tuple[int, int],
    ) -> SpectrumRecord:
        """Build the record of one Mean or Single row.

        Args:
            row: The spectral CSV row.
            data_type: ``Mean`` or ``Single``.
            dataset: MADLib dataset number.
            sample: MADLib sample number.
            meta: The sample's metadata row.
            axis: The band wavelengths (nm).
            values: The masked values (NaN = missing).
            stdev: The sample's StDev row, if it has any value.
            span: ``[start, stop)`` band range from the first to the last valid
                value; the NaN padding outside it is trimmed.

        Returns:
            The record.

        Raises:
            ValueError: If the metadata or the arrays are invalid.
        """
        start, stop = span
        rule = geometry_rule(meta)
        material = material_for(meta)
        extra: dict[str, Any] = {
            "madlib_dataset_number": dataset,
            "madlib_sample_number": sample,
            "madlib_data_type": data_type,
            "source_reflectance_divisor": 1,
            "geometry_rule": rule,
        }
        replicates = _number(row[3])
        if replicates is not None:
            extra["replicates"] = replicates
        flag = row[4].strip()
        if flag not in ("0", "1"):
            raise ValueError(f"Flags {flag!r} is not 0 or 1")
        extra["madlib_flag"] = int(flag)
        extra.update(metadata_extra(meta))

        stddev: list[float] | None = None
        if data_type == DATA_TYPE_MEAN and stdev is not None:
            window = stdev[start:stop].astype(np.float64)
            # MADLib cleaned its Mean and StDev rows separately, so a band can
            # keep a standard deviation after its value was removed; a
            # deviation without a value means nothing, so it is masked too.
            orphaned = np.isnan(values[start:stop]) & np.isfinite(window)
            window[orphaned] = np.nan
            if orphaned.any():
                extra["stddev_masked_band_count"] = int(orphaned.sum())
            if np.isfinite(window).any():
                stddev = window.tolist()

        instrument = _clean(meta.get("Instrument"))
        reference = _clean(meta.get("Reference Standard"))
        lighting = _clean(meta.get("Lighting")) or ""
        setting = _clean(meta.get("Setting"))
        light_source = (
            "lamp"
            if lighting == _LAMP_LIGHTING
            else "sun" if lighting.startswith(_SUN_LIGHTING_PREFIX) else None
        )
        original_id = f"{dataset}_{sample}"
        return SpectrumRecord(
            id=spectrum_id(COLLECTION_ID, original_id),
            collection=COLLECTION_ID,
            original_id=original_id,
            name=_display_name(material, meta, dataset, sample),
            license=MADLIB_LICENSE,
            dataset_id=dataset_id(dataset),
            material=material,
            sample=Sample(
                id=original_id,
                origin=_clean(meta.get("Origin")),
                particle_size=_particle_size(meta),
                preparation=_sample_preparation(meta),
            ),
            measurement=Measurement(
                quantity=Quantity.REFLECTANCE,
                geometry=GEOMETRY_RULES[rule],
                instrument=instrument,
                instrument_type=_INSTRUMENT_TYPES.get(instrument or ""),
                processing=["averaged"] if data_type == DATA_TYPE_MEAN else [],
                light_source=light_source,
                venue=setting.lower() if setting else None,
                reference=_REFERENCES.get(reference or ""),
            ),
            spectral_data=SpectralData(
                wavelength_unit=WavelengthUnit.NANOMETERS,
                wavelengths=axis[start:stop].tolist(),
                values=values[start:stop].tolist(),
                values_stddev=stddev,
            ),
            quality=Quality(
                notes=(
                    "MADLib flag: more than 50% of the source's original wavelength range is NaN."
                    if flag == "1"
                    else None
                )
            ),
            extra=extra,
        )


def dataset_id(dataset: int) -> str:
    """Return the footer dataset id of a MADLib dataset number.

    Args:
        dataset: MADLib dataset number (1-13).

    Returns:
        ``ds01`` to ``ds13``.
    """
    return f"ds{dataset:02d}"


def _file_md5(path: Path) -> str:
    """Compute a file's MD5 hex digest.

    Args:
        path: The file.

    Returns:
        The digest.
    """
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_complete(path: Path, source: SourceFile) -> bool:
    """Tell whether a file on disk has the published size and MD5.

    Args:
        path: The file.
        source: Its published size and checksum.

    Returns:
        ``True`` when both match.
    """
    return path.is_file() and path.stat().st_size == source.size and _file_md5(path) == source.md5


def download_file(source: SourceFile, dest: Path, *, timeout: float = 120.0) -> None:
    """Download one 4TU file to ``dest``, verifying its size and MD5.

    A complete file is left alone. Otherwise the download goes to
    ``dest.part`` (resumed with an HTTP Range request when one exists) and is
    renamed to ``dest`` only after its size and MD5 match. A download cut short
    (a dropped connection, a timeout or a body shorter than the file) keeps its
    ``.part`` file, so re-running resumes it.

    Args:
        source: The file to fetch.
        dest: Where to put it.
        timeout: Socket timeout in seconds.

    Raises:
        TransientDownloadError: On HTTP 429 or 5xx, a network error or a
            download that stops short (the partial file is kept, so
            :meth:`MadlibLoader.download`'s next attempt resumes it).
        RuntimeError: On any other HTTP error, or when the
            downloaded file is longer than published or its MD5 differs (the
            partial file is deleted in those cases).
    """
    if _is_complete(dest, source):
        logger.info("Already downloaded: %s", dest.name)
        return
    part = dest.with_name(dest.name + ".part")
    offset = part.stat().st_size if part.is_file() else 0
    if offset >= source.size:
        if offset == source.size and _file_md5(part) == source.md5:
            os.replace(part, dest)  # finished earlier but never renamed
            return
        part.unlink()
        offset = 0
    headers = {"User-Agent": "openspeclib"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    logger.info("Downloading %s -> %s (from byte %d)", source.url, dest, offset)
    request = urllib.request.Request(source.url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status == 206:
                mode = "ab"
            elif status == 200:
                mode = "wb"  # the server ignored the Range header: start over
            else:
                raise RuntimeError(f"{source.url}: unexpected HTTP status {status}")
            with open(part, mode) as f:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and offset:
            part.unlink(missing_ok=True)  # stale .part: retry from scratch once
            download_file(source, dest, timeout=timeout)
            return
        error = TransientDownloadError if is_transient_http_status(exc.code) else RuntimeError
        raise error(f"{source.url}: HTTP {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise TransientDownloadError(f"{source.url}: {exc.reason}") from exc
    except (OSError, http.client.HTTPException) as exc:
        # A timeout or dropped connection mid-body: keep the .part to resume.
        raise TransientDownloadError(
            f"{source.name}: download interrupted ({type(exc).__name__}: {exc}); "
            "re-run to resume"
        ) from exc
    size = part.stat().st_size
    if size < source.size:
        raise TransientDownloadError(
            f"{source.name}: download stopped at {size} of {source.size} bytes; re-run to resume"
        )
    if size != source.size:
        part.unlink()
        raise RuntimeError(
            f"{source.name}: downloaded {size} bytes, expected {source.size}; removed, re-run"
        )
    md5 = _file_md5(part)
    if md5 != source.md5:
        part.unlink()
        raise RuntimeError(f"{source.name}: MD5 {md5} does not match the published {source.md5}")
    os.replace(part, dest)


__all__ = ["MadlibLoader", "MADLIB_FILES", "MADLIB_DATASETS", "download_file"]
