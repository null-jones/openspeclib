"""Loader for SLUM, the Spectral Library of impervious Urban Materials.

SLUM (Kotthaus, Smith, Wooster and Grimmond) holds 74 samples of impervious
urban surface materials collected in London (asphalt, concrete and cement,
brick, roofing tiles and shingles, metal and PVC roofing sheets, building
stone), each measured twice:

* short-wave (VIS-SWIR, about 350-2500 nm) reflectance, in
  ``LUMA_SLUM_SW.csv``;
* long-wave infrared (LWIR, 8-14 um) emissivity, in ``LUMA_SLUM_IR.csv``.

Both CSVs are "wide": the first column is ``wavelength`` and every other
column is one sample, named by its sample id (``A001``, ``L001u``, ...). The
loader emits one record per sample and spectral region, with ids
``slum:{sample}_sw`` and ``slum:{sample}_lw``; both records of a sample share
``original_id`` and ``sample_id`` (the upstream sample id) and point to each
other through ``extra["paired_spectrum_id"]``.

The data are archived on Zenodo, record 4263842 (doi:10.5281/zenodo.4263842,
version 1.0), with the documentation ``2013_LUMA_SLUM.pdf``: one data sheet per
sample with class, material, colour, status and dimensions, transcribed into
``slum_samples.json``.

Evidence for each metadata decision (spec section 4.2 asks for it):

* **Units.** Short-wave wavelengths in nm and long-wave wavelengths in um: the
  documentation plots are labelled "Wavelength [nm]" and "Wavelength [um]",
  and the record describes "short-wave reflactance (300-2500 nm) and long-wave
  (8-14 um) emissivity spectra". The loader checks that each axis lies in the
  expected range and refuses the file otherwise.
* **Scale.** Short-wave reflectance is in percent: the documentation plots are
  labelled "Reflectance [%]" and the values run from about 3 to 87. It is
  divided by 100 (``extra["source_reflectance_divisor"] = 100``). Emissivity
  is a fraction ("Emissivity" axis from 0.70 to 1.00; values 0.14-0.99) and
  is not rescaled. A spectrum whose values contradict its stated scale is
  rejected and counted in :attr:`SlumLoader.fatal_error_count`.
* **Final spectra are averages of laboratory measurements.** Documentation,
  page 3: for VNIR/SWIR "all samples collected in the field and in the
  laboratory (lab) are shown together with the average across the respective
  samples. The latter depicts the final result. Spectra measured in the field
  do not provide data across the atmospheric absorption windows. Hence,
  laboratory spectra are used"; for TIR, "All samples collected in the
  laboratory (lab) are shown together with their average. The latter depicts
  the final result." The published short-wave spectra are continuous across
  the 1400 and 1900 nm water bands, so they are the laboratory averages. Both
  regions therefore carry the ``averaged`` processing flag, and the venue is
  the laboratory (King's College London, Strand campus: Zenodo record
  2591975, "Inside Lab work").
* **Short-wave geometry: biconical.** The authors describe their VNIR/SWIR
  laboratory spectra as "bi-conical reflectance observations" (Kotthaus et al.,
  EMS Annual Meeting Abstracts 10, EMS2013-243, 2013); with a lamp and the
  spectroradiometer's conical field of view this is the Schaepman-Strub
  biconical case. The instrument, a Spectra Vista Corporation HR-1024
  spectroradiometer, is named in the paper's figure captions (Kotthaus et al.
  2014, as quoted by search indexes; the full text was behind a bot check when
  this loader was written, so the methods section was not read); its 988-band
  axis from 348 to 2506 nm, with detector junctions near 980 and 1880 nm,
  matches that instrument.
* **Long-wave geometry: directional.** Emissivity "derived using measurements
  made by a portable Fourier Transform InfraRed (FTIR) spectrometer" (a MIDAC
  FTIR, per the same figure captions) whose "radiometric calibration ... relies
  on external blackbody sources" (Kotthaus et al. 2014, abstract): an emission measurement
  of the sample viewed by the FTIR, ratioed to blackbody radiance. That is a
  directional emissivity with no illumination geometry, as for ``asu_tes``.
* **Material category.** Every sample is an urban construction material, so
  all are ``man_made`` (the vocabulary's "building materials"), including the
  natural-stone paving, cladding and slate samples; the sheet's class and
  material are kept in ``material_subcategory``, ``material_name`` and
  ``extra``.

Licence: the Zenodo record states MPL-2.0 (Mozilla Public License 2.0), a
software licence applied here to data. See ``docs/licensing.md``.
"""

from __future__ import annotations

import csv
import hashlib
import http.client
import json
import logging
import math
import os
import statistics
import urllib.error
import urllib.request
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Iterator

from openspeclib.loaders.base import (
    GENERIC_SENTINELS,
    BaseLoader,
    TransientDownloadError,
    is_transient_http_status,
    mask_invalid_values,
    monotonic_axis,
    retry_transient,
    spectrum_id,
)
from openspeclib.models import (
    CollectionInfo,
    Geometry,
    Inclusion,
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

COLLECTION_ID = "slum"

ZENODO_RECORD_ID = "4263842"
ZENODO_DOI = "10.5281/zenodo.4263842"
ZENODO_URL = f"https://doi.org/{ZENODO_DOI}"
ZENODO_FILE_URL = "https://zenodo.org/api/records/{record}/files/{name}/content"
PAPER_DOI = "10.1016/j.isprsjprs.2014.05.005"

SLUM_LICENSE = "MPL-2.0"

SW_FILE = "LUMA_SLUM_SW.csv"
LW_FILE = "LUMA_SLUM_IR.csv"
DOC_FILE = "2013_LUMA_SLUM.pdf"


@dataclass(frozen=True)
class ZenodoFile:
    """A file of the Zenodo record, as listed by the Zenodo API.

    Attributes:
        name: File name (the Zenodo ``key``).
        size: Size in bytes.
        md5: Hex MD5 checksum published by Zenodo.
    """

    name: str
    size: int
    md5: str


# From https://zenodo.org/api/records/4263842 (version 1.0). The PDF is the
# documentation; it is fetched so the raw directory mirrors the record, but
# the loader reads its content from ``slum_samples.json``.
ZENODO_FILES: tuple[ZenodoFile, ...] = (
    ZenodoFile(SW_FILE, 1241561, "3c828f525b12c7bcbdc2476a056328f4"),
    ZenodoFile(LW_FILE, 745881, "231e6448de5195ca59ac4e2ff8608190"),
    ZenodoFile(DOC_FILE, 18243243, "f4cae8bb5269a8ad713f1d76ce8eaba8"),
)

DOWNLOAD_TIMEOUT_S = 120
_CHUNK = 1024 * 1024

SAMPLES_FILE = Path(__file__).parent / "slum_samples.json"

SLUM_CITATION = (
    "Kotthaus, S., Smith, T., Wooster, M. and Grimmond, S. (2013). Spectral Library of "
    "Impervious Urban Materials (Version 1.0) [Data set]. Zenodo. "
    f"https://doi.org/{ZENODO_DOI}. And: Kotthaus, S., Smith, T.E.L., Wooster, M.J. and "
    "Grimmond, C.S.B. (2014). Derivation of an urban materials spectral library through "
    "emittance and reflectance spectroscopy. ISPRS Journal of Photogrammetry and Remote "
    f"Sensing, 94, 194-212. https://doi.org/{PAPER_DOI}."
)

SLUM_COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="Spectral Library of Impervious Urban Materials (SLUM)",
    description=(
        "Short-wave (VIS-SWIR) reflectance and long-wave infrared (8-14 um) emissivity "
        "spectra of 74 samples of impervious urban surface materials from London "
        "(asphalt, concrete, brick, roofing tiles and shingles, metal and PVC sheets, "
        "building stone), measured in the laboratory at King's College London. Each "
        "spectrum is the average of the laboratory measurements of the sample. Part of "
        "the London Urban Micromet data Archive (LUMA)."
    ),
    version="1.0",
    url=ZENODO_URL,
    doi=ZENODO_DOI,
    publisher="King's College London / University of Reading (Zenodo)",
    license=SLUM_LICENSE,
    license_note=(
        "The Zenodo record states MPL-2.0 (Mozilla Public License 2.0), a software licence, "
        "for these data. MPL-2.0 is a file-level copyleft licence: the data may be used, "
        "modified and redistributed, commercially too, but every file that contains them "
        "(the source CSVs, or a converted file such as this collection file) must be "
        "distributed under MPL-2.0 with its notices kept, and recipients must be told where "
        "the source form is available (the Zenodo record). Other files distributed alongside, "
        "such as other collections of a release, are not affected. The authors ask that both "
        "the Zenodo record and the paper be cited."
    ),
    citation=SLUM_CITATION,
    inclusion=Inclusion.COMPLETE,
    inclusion_notes=(
        "Every spectrum of both CSV files: one short-wave reflectance and one long-wave "
        "emissivity spectrum for each of the 74 samples. The individual laboratory and "
        "field measurements shown in the documentation are not published."
    ),
    keywords=["urban", "impervious surfaces", "building materials", "emissivity", "LWIR"],
)

# Short-wave (VIS-SWIR) setup; evidence in the module docstring.
SW_GEOMETRY = Geometry.BICONICAL
SW_GEOMETRY_RULE = (
    "Laboratory VNIR/SWIR spectra described by the authors as 'bi-conical reflectance "
    "observations' (Kotthaus et al., EMS2013-243, 2013); final spectra are the laboratory "
    "averages (SLUM documentation, p. 3)."
)
SW_SOURCE_GEOMETRY_TERM = "bi-conical reflectance"
SW_INSTRUMENT = "Spectra Vista Corporation HR-1024"
SW_INSTRUMENT_TYPE = "field_spectrometer"
SW_REFLECTANCE_DIVISOR = 100.0

# Long-wave (LWIR) setup; evidence in the module docstring.
LW_GEOMETRY = Geometry.DIRECTIONAL
LW_GEOMETRY_RULE = (
    "Emissivity from a portable FTIR spectrometer viewing the sample, radiometrically "
    "calibrated with external blackbody sources (Kotthaus et al. 2014, abstract): "
    "directional emissivity, no illumination geometry."
)
LW_INSTRUMENT = "MIDAC portable FTIR spectrometer"
LW_INSTRUMENT_TYPE = "ftir"
LW_REFERENCE = "blackbody"

LABORATORY = "King's College London, Department of Geography"
VENUE = "laboratory"
PROCESSING = ["averaged"]

# Axis ranges each file must fall in, in its native unit. They confirm the
# unit the documentation states (nm for short-wave, um for long-wave).
SW_AXIS_RANGE_NM = (300.0, 2600.0)
LW_AXIS_RANGE_UM = (7.0, 15.0)

# A short-wave spectrum stated as percent whose 90th-percentile value is at or
# below this is really a fraction (the darkest SLUM sample, L002, lies between 3.9 and
# 5.4 %); an emissivity whose median exceeds it is not a fraction.
SCALE_CEILING = 1.5

# Cell spellings that mean "no value" (none occur in version 1.0).
_MISSING_CELLS = frozenset({"", "na", "nan", "n/a"})


class SlumFormatError(ValueError):
    """A SLUM CSV does not have the documented layout, unit or scale."""


@dataclass(frozen=True)
class _Region:
    """One spectral region of SLUM and how its file is interpreted.

    Attributes:
        key: Suffix of the local id (``sw`` or ``lw``).
        file_name: CSV file name.
        label: Human-readable region name for ``extra`` and messages.
        quantity: Quantity of the values.
        unit: Wavelength unit of the axis.
        axis_range: Inclusive range the axis must lie in (native unit).
        divisor: Divisor that brings the values to a fraction.
    """

    key: str
    file_name: str
    label: str
    quantity: Quantity
    unit: WavelengthUnit
    axis_range: tuple[float, float]
    divisor: float


SW_REGION = _Region(
    key="sw",
    file_name=SW_FILE,
    label="short-wave (VIS-SWIR) reflectance",
    quantity=Quantity.REFLECTANCE,
    unit=WavelengthUnit.NANOMETERS,
    axis_range=SW_AXIS_RANGE_NM,
    divisor=SW_REFLECTANCE_DIVISOR,
)
LW_REGION = _Region(
    key="lw",
    file_name=LW_FILE,
    label="long-wave infrared (LWIR) emissivity",
    quantity=Quantity.EMISSIVITY,
    unit=WavelengthUnit.MICROMETERS,
    axis_range=LW_AXIS_RANGE_UM,
    divisor=1.0,
)
REGIONS = (SW_REGION, LW_REGION)


def load_sample_table(path: Path = SAMPLES_FILE) -> dict[str, dict[str, Any]]:
    """Read the per-sample metadata transcribed from the SLUM documentation.

    Args:
        path: Path to ``slum_samples.json``.

    Returns:
        Sample id -> data sheet fields (``library_class``, ``class``,
        ``material``, ``colour``, ``status``, ``dimensions_mm``,
        ``documentation_page``).

    Raises:
        ValueError: If the file does not have a ``samples`` object.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    samples = data.get("samples")
    if not isinstance(samples, dict) or not samples:
        raise ValueError(f"{path}: no 'samples' object")
    return samples


def _parse_cell(cell: str, *, file_name: str, line: int, column: str) -> float:
    """Parse one value cell, mapping documented "no value" spellings to NaN.

    Args:
        cell: Raw cell text.
        file_name: CSV name, for the error message.
        line: 1-based line number, for the error message.
        column: Column name, for the error message.

    Returns:
        The value, or NaN for an empty / NA cell.

    Raises:
        SlumFormatError: If the cell is neither a number nor a missing marker.
    """
    text = cell.strip()
    if text.lower() in _MISSING_CELLS:
        return float("nan")
    try:
        return float(text)
    except ValueError:
        raise SlumFormatError(
            f"{file_name} line {line}, column {column!r}: not a number: {cell!r}"
        ) from None


def read_wide_csv(path: Path) -> tuple[list[float], dict[str, list[float]]]:
    """Read a SLUM wide CSV (``wavelength`` column, then one column per sample).

    Args:
        path: Path to ``LUMA_SLUM_SW.csv`` or ``LUMA_SLUM_IR.csv``.

    Returns:
        ``(wavelengths, columns)``: the axis as published and, per sample id in
        header order, the raw values aligned with it (NaN for empty cells).

    Raises:
        SlumFormatError: If the file is not UTF-8 text readable as CSV, the
            header is not ``wavelength`` followed by unique sample ids, a row has
            the wrong number of cells, a wavelength is missing or not a positive
            finite number, or a value is not a number.
    """
    try:
        return _read_wide_csv(path)
    except (UnicodeDecodeError, csv.Error) as exc:
        raise SlumFormatError(f"{path.name}: not a readable UTF-8 CSV file: {exc}") from None


def _read_wide_csv(path: Path) -> tuple[list[float], dict[str, list[float]]]:
    """Read a SLUM wide CSV; see :func:`read_wide_csv`.

    Args:
        path: Path to the CSV.

    Returns:
        ``(wavelengths, columns)`` as for :func:`read_wide_csv`.

    Raises:
        SlumFormatError: If the layout is not the documented one.
        UnicodeDecodeError: If the file is not UTF-8.
        csv.Error: If the CSV cannot be parsed.
    """
    name = path.name
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        try:
            header = [h.strip() for h in next(reader)]
        except StopIteration:
            raise SlumFormatError(f"{name}: empty file") from None
        # Tolerate a trailing delimiter on the header line.
        while header and header[-1] == "":
            header.pop()
        if len(header) < 2 or header[0].lower() != "wavelength":
            raise SlumFormatError(f"{name}: first header cell must be 'wavelength', got {header!r}")
        ids = header[1:]
        if any(not i for i in ids):
            raise SlumFormatError(f"{name}: empty sample id in the header")
        if len(set(ids)) != len(ids):
            raise SlumFormatError(f"{name}: duplicate sample ids in the header")
        wavelengths: list[float] = []
        columns: dict[str, list[float]] = {i: [] for i in ids}
        for row in reader:
            line = reader.line_num
            if not any(c.strip() for c in row):
                continue
            cells = row[: len(header)]
            if len(row) > len(header) and any(c.strip() for c in row[len(header) :]):
                raise SlumFormatError(f"{name} line {line}: more cells than header columns")
            if len(cells) != len(header):
                raise SlumFormatError(
                    f"{name} line {line}: {len(cells)} cells, expected {len(header)}"
                )
            try:
                wavelength = float(cells[0])
            except ValueError:
                raise SlumFormatError(
                    f"{name} line {line}: wavelength is not a number: {cells[0]!r}"
                ) from None
            if not math.isfinite(wavelength) or wavelength <= 0:
                raise SlumFormatError(f"{name} line {line}: invalid wavelength {cells[0]!r}")
            wavelengths.append(wavelength)
            for sample_id, cell in zip(ids, cells[1:]):
                columns[sample_id].append(
                    _parse_cell(cell, file_name=name, line=line, column=sample_id)
                )
    if len(wavelengths) < 2:
        raise SlumFormatError(f"{name}: fewer than two spectral rows")
    return wavelengths, columns


def _check_axis(region: _Region, wavelengths: list[float], file_name: str) -> None:
    """Check that an axis lies in the range that confirms its documented unit.

    Args:
        region: The spectral region the file holds.
        wavelengths: The parsed axis.
        file_name: CSV name, for the error message.

    Raises:
        SlumFormatError: If the axis falls outside ``region.axis_range``.
    """
    low, high = region.axis_range
    if min(wavelengths) < low or max(wavelengths) > high:
        raise SlumFormatError(
            f"{file_name}: axis {min(wavelengths)}-{max(wavelengths)} is outside "
            f"{low}-{high} {region.unit.value}; the documented unit cannot be confirmed"
        )


def _scale_contradiction(region: _Region, values: list[float]) -> str | None:
    """Tell whether a spectrum's values contradict the scale its file states.

    Args:
        region: The spectral region (its ``divisor`` states the scale).
        values: Valid (finite) raw values of one spectrum.

    Returns:
        A description of the contradiction, or ``None`` when the values agree.
    """
    ordered = sorted(values)
    if region.divisor == 100.0:
        p90 = ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))]
        if p90 <= SCALE_CEILING:
            return f"stated as percent but the 90th-percentile value is {p90:.4g}"
        return None
    median = statistics.median(ordered)
    if median > SCALE_CEILING:
        return f"stated as a fraction but the median value is {median:.4g}"
    return None


def _sample_description(sheet: dict[str, Any]) -> str:
    """Compose a sample description from a documentation data sheet.

    Args:
        sheet: One entry of ``slum_samples.json``.

    Returns:
        E.g. ``"Road asphalt: Asphalt with stone aggregate. Colour: Black/grey.
        Status: Weathered. Dimensions: 190 x 83 x 68 mm."``
    """
    return (
        f"{sheet['class']}: {sheet['material']}. Colour: {sheet['colour']}. "
        f"Status: {sheet['status']}. Dimensions: {sheet['dimensions_mm']} mm."
    )


def _local_key(sample_id: str, region: _Region) -> str:
    """Return the upstream-derived key of one spectrum (``{sample}_{region}``).

    Args:
        sample_id: Upstream sample id.
        region: Spectral region.

    Returns:
        The key ``spectrum_id`` sanitises into the local id.
    """
    return f"{sample_id}_{region.key}"


def build_record(
    *,
    region: _Region,
    sample_id: str,
    sheet: dict[str, Any],
    wavelengths: list[float],
    raw_values: list[float],
) -> SpectrumRecord:
    """Build the record of one sample in one spectral region.

    Args:
        region: The spectral region (short-wave or long-wave).
        sample_id: Upstream sample id (the CSV column name).
        sheet: The sample's entry in ``slum_samples.json``.
        wavelengths: Axis as published.
        raw_values: The sample's values as published (NaN for empty cells).

    Returns:
        The ``SpectrumRecord``.

    Raises:
        SlumFormatError: If no value is valid, or the values contradict the
            scale the file states.
    """
    masked = mask_invalid_values(raw_values, sentinels=GENERIC_SENTINELS)
    valid = [v for v in masked if not math.isnan(v)]
    if not valid:
        raise SlumFormatError(f"{region.file_name}, sample {sample_id}: no valid value")
    contradiction = _scale_contradiction(region, valid)
    if contradiction:
        raise SlumFormatError(f"{region.file_name}, sample {sample_id}: {contradiction}")
    values = [v / region.divisor for v in masked]
    axis, values, axis_extra = monotonic_axis(wavelengths, values)

    other = SW_REGION if region is LW_REGION else LW_REGION
    extra: dict[str, Any] = {
        "slum_sample_id": sample_id,
        "slum_class_id": sample_id[0],
        "slum_library_class": sheet["library_class"],
        "slum_class": sheet["class"],
        "slum_material": sheet["material"],
        "slum_colour": sheet["colour"],
        "slum_status": sheet["status"],
        "slum_dimensions_mm": sheet["dimensions_mm"],
        "slum_documentation_page": sheet["documentation_page"],
        "slum_spectral_region": region.label,
        "source_file": region.file_name,
        "paired_spectrum_id": spectrum_id(COLLECTION_ID, _local_key(sample_id, other)),
        "geometry_rule": SW_GEOMETRY_RULE if region is SW_REGION else LW_GEOMETRY_RULE,
    }
    masked_count = sum(1 for r, m in zip(raw_values, masked) if not math.isnan(r) and math.isnan(m))
    if masked_count:
        extra["masked_sentinel_band_count"] = masked_count
    if region is SW_REGION:
        extra["source_geometry_term"] = SW_SOURCE_GEOMETRY_TERM
        extra["source_reflectance_divisor"] = region.divisor
        extra["source_value_unit"] = "percent"
    extra.update(axis_extra)

    material = str(sheet["material"])
    return SpectrumRecord(
        id=spectrum_id(COLLECTION_ID, _local_key(sample_id, region)),
        collection=COLLECTION_ID,
        original_id=sample_id,
        name=f"{material} {sample_id}",
        license=SLUM_LICENSE,
        material=Material(
            name=material,
            category=MaterialCategory.MAN_MADE,
            subcategory=str(sheet["class"]),
            keywords=sorted(
                {"urban", "impervious surface", str(sheet["library_class"]).lower()},
            ),
        ),
        sample=Sample(
            id=sample_id,
            description=_sample_description(sheet),
            origin="London, United Kingdom",
        ),
        measurement=Measurement(
            quantity=region.quantity,
            geometry=SW_GEOMETRY if region is SW_REGION else LW_GEOMETRY,
            instrument=SW_INSTRUMENT if region is SW_REGION else LW_INSTRUMENT,
            instrument_type=SW_INSTRUMENT_TYPE if region is SW_REGION else LW_INSTRUMENT_TYPE,
            laboratory=LABORATORY,
            venue=VENUE,
            processing=list(PROCESSING),
            reference=None if region is SW_REGION else LW_REFERENCE,
        ),
        spectral_data=SpectralData(
            wavelength_unit=region.unit,
            wavelengths=axis,
            values=values,
        ),
        extra=extra,
    )


def _md5(path: Path) -> str:
    """Compute the hex MD5 of a file.

    Args:
        path: File to hash.

    Returns:
        The hex digest.
    """
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_complete(path: Path, spec: ZenodoFile) -> bool:
    """Tell whether a downloaded file is present with the published size and MD5.

    Args:
        path: Local file path.
        spec: The file as listed on Zenodo.

    Returns:
        ``True`` when the file exists and matches.
    """
    return path.is_file() and path.stat().st_size == spec.size and _md5(path) == spec.md5


def download_file(spec: ZenodoFile, target_dir: Path) -> Path:
    """Download one file of the Zenodo record, verified and written atomically.

    The file is streamed to ``{name}.part`` and renamed into place only when
    its size and MD5 match the published ones. A file already present and
    complete is left alone.

    Args:
        spec: The file to fetch.
        target_dir: Directory to write it to.

    Returns:
        Path of the downloaded file.

    Raises:
        TransientDownloadError: On HTTP 429 or 5xx or a network error (the
            partial file is removed); :meth:`SlumLoader.download` tries again.
        RuntimeError: On any other HTTP error, or a size / checksum mismatch
            (the partial file is removed).
    """
    dest = target_dir / spec.name
    if _is_complete(dest, spec):
        logger.info("Already downloaded and verified: %s", spec.name)
        return dest
    url = ZENODO_FILE_URL.format(record=ZENODO_RECORD_ID, name=spec.name)
    tmp = dest.with_name(dest.name + ".part")
    logger.info("Downloading %s (%d bytes) from %s", spec.name, spec.size, url)
    digest = hashlib.md5(usedforsecurity=False)
    size = 0
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "openspeclib"})
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as resp:
            with tmp.open("wb") as f:
                for chunk in iter(lambda: resp.read(_CHUNK), b""):
                    f.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
    except urllib.error.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        error = TransientDownloadError if is_transient_http_status(exc.code) else RuntimeError
        raise error(f"Download of {url} failed: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        # HTTPException covers a response cut off mid-body (IncompleteRead on a
        # chunked transfer), which is not an OSError.
        tmp.unlink(missing_ok=True)
        raise TransientDownloadError(f"Download of {url} failed: {exc!r}") from exc
    if size != spec.size or digest.hexdigest() != spec.md5:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"Download of {url} is corrupt: got {size} bytes, MD5 {digest.hexdigest()}; "
            f"expected {spec.size} bytes, MD5 {spec.md5}"
        )
    os.replace(tmp, dest)
    return dest


class SlumLoader(BaseLoader):
    """Loader for SLUM, the Spectral Library of impervious Urban Materials."""

    def __init__(self, sample_table: dict[str, dict[str, Any]] | None = None) -> None:
        """Initialise the loader.

        Args:
            sample_table: Per-sample data sheets keyed by sample id; defaults to
                ``slum_samples.json``. Every sample in it must appear in both
                CSVs, and every CSV column must have an entry.
        """
        self._sample_table = sample_table
        self._fatal_errors = 0

    @property
    def fatal_error_count(self) -> int:
        """Number of spectra or files rejected, leaving the collection incomplete."""
        return self._fatal_errors

    def source_name(self) -> str:
        """Return the collection id."""
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the footer ``collection`` object."""
        return SLUM_COLLECTION

    def download(self, target_dir: Path) -> Path:
        """Download the Zenodo record's files, verifying size and MD5.

        Args:
            target_dir: Directory to download into.

        Returns:
            ``target_dir``, which then holds the two CSVs and the documentation.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        for spec in ZENODO_FILES:
            retry_transient(partial(download_file, spec, target_dir), spec.name)
        return target_dir

    def load(self, source_dir: Path) -> Iterator[SpectrumRecord]:
        """Parse both SLUM CSVs and yield one record per sample and region.

        A missing or malformed file, a sample id with no data sheet, a sample
        absent from one file, and a spectrum whose values contradict the stated
        scale are logged and counted in :attr:`fatal_error_count`.

        Args:
            source_dir: Directory holding ``LUMA_SLUM_SW.csv`` and
                ``LUMA_SLUM_IR.csv``.

        Yields:
            ``SpectrumRecord`` objects, short-wave first.
        """
        self._fatal_errors = 0
        sheets = self._sample_table if self._sample_table is not None else load_sample_table()
        for region in REGIONS:
            path = source_dir / region.file_name
            if not path.is_file():
                logger.error("SLUM: %s not found in %s", region.file_name, source_dir)
                self._fatal_errors += 1
                continue
            try:
                wavelengths, columns = read_wide_csv(path)
                _check_axis(region, wavelengths, region.file_name)
            except SlumFormatError as exc:
                logger.error("SLUM: %s", exc)
                self._fatal_errors += 1
                continue
            for missing in sorted(set(sheets) - set(columns)):
                logger.error("SLUM: sample %s is missing from %s", missing, region.file_name)
                self._fatal_errors += 1
            for sample_id, raw_values in columns.items():
                sheet = sheets.get(sample_id)
                if sheet is None:
                    logger.error(
                        "SLUM: %s has sample %s, which has no data sheet in %s",
                        region.file_name,
                        sample_id,
                        SAMPLES_FILE.name,
                    )
                    self._fatal_errors += 1
                    continue
                try:
                    yield build_record(
                        region=region,
                        sample_id=sample_id,
                        sheet=sheet,
                        wavelengths=wavelengths,
                        raw_values=raw_values,
                    )
                except SlumFormatError as exc:
                    logger.error("SLUM: %s", exc)
                    self._fatal_errors += 1
