"""Loader for the Brazilian high-reflectance and common coatings dataset (``brazil_coatings``).

Source: da Silva, A.C.R. and Calado, C.R., "Thermal and optical behaviour data of surfaces
coated with high reflectance and common materials used in Brazil under different conditions",
Mendeley Data, V2, doi:10.17632/gnhjwsf6jf.2 (CC BY 4.0), described in Data in Brief 30 (2020)
105445, doi:10.1016/j.dib.2020.105445.

What is read. The dataset's ``Diffuse reflectance data`` folder holds six two-column CSV files
(``Raw diffuse reflectance_<sample>.csv``), one per sample: five paints applied to ABNT 1020
steel plates and the uncoated plate. Each file has the header ``nm, %R`` and 1126 rows from
2500 down to 250 nm in 2 nm steps. The temperature logs, thermographic images, optical images,
datasheets and the ``Diffuse reflectance versus wavelength graphs.xlsx`` workbook (charts of the
same data) are not spectra and are not read.

Evidence for the mapping (the article, PMC7132077, and the files):

* **Quantity and scale.** The header ``%R`` states percent reflectance, so values are divided by
  100 (``extra["source_reflectance_divisor"] = 100``). All values lie within 0-100.
* **Geometry.** The article measures diffuse reflectance with a PerkinElmer Lambda 1050
  spectrophotometer and a 60 mm integrating sphere, following ASTM E903. An integrating sphere
  is ``directional_hemispherical`` under the repository's geometry rules. The source term
  ("diffuse reflectance") is kept in ``extra["source_geometry_term"]``.
* **Reference standard.** The article does not name the reference (white standard) the %R is
  relative to, so ``measurement.reference`` is left empty and
  ``extra["reference_standard_stated"] = False``. The values are what the spectrophotometer
  exported as %R, not a re-derivation.
* **Samples.** Colour, paint type and coating thickness come from the article's sample table
  (transcribed in :data:`SAMPLES`). Thicknesses are approximate, as the article gives them.

The wavelength axis is stored ascending (the files list it descending); this is recorded in
``extra["source_axis_order"]``. Values are not resampled or altered otherwise.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import math
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from openspeclib.loaders.base import BaseLoader, mask_invalid_values, spectrum_id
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

COLLECTION_ID = "brazil_coatings"
LICENSE = "CC-BY-4.0"
DATASET_DOI = "10.17632/gnhjwsf6jf.2"
ARTICLE_DOI = "10.1016/j.dib.2020.105445"

#: URL of the dataset version's "download all" archive (redirects to a signed S3 URL).
ZIP_URL = "https://data.mendeley.com/public-api/zip/gnhjwsf6jf/download/2"
ZIP_FOLDER = "Diffuse reflectance data/"
DOWNLOAD_TIMEOUT_S = 300
_CHUNK = 1 << 20

HEADER = ("nm", "%R")
EXPECTED_ROWS = 1126
EXPECTED_RANGE_NM = (250.0, 2500.0)

INSTRUMENT = "PerkinElmer Lambda 1050 spectrophotometer with 60 mm integrating sphere"

COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="Diffuse reflectance of high-reflectance and common coatings on steel (Brazil)",
    description=(
        "Six laboratory diffuse reflectance spectra (250 to 2500 nm, 2 nm step, integrating "
        "sphere): a black and a white common acrylic paint, three white high-reflectance "
        "composite paints, and the uncoated ABNT 1020 steel plate they were applied to."
    ),
    version="2",
    url="https://data.mendeley.com/datasets/gnhjwsf6jf/2",
    doi=DATASET_DOI,
    publisher="Mendeley Data (Centro Federal de Educacao Tecnologica de Minas Gerais)",
    license=LICENSE,
    citation=(
        "da Silva, A.C.R. (2020). Thermal and optical behaviour data of surfaces coated with "
        "high reflectance and common materials used in Brazil under different conditions, "
        f"Version 2. Mendeley Data. https://doi.org/{DATASET_DOI}; described in da Silva, "
        "A.C.R. and Calado, C.R. (2020), Data in Brief, 30, 105445, "
        f"https://doi.org/{ARTICLE_DOI}"
    ),
    inclusion=Inclusion.COMPLETE,
    inclusion_notes=(
        "Every spectrum in the dataset's diffuse reflectance CSV files. The dataset's "
        "temperature logs, thermographic and optical images, datasheets and the chart "
        "workbook are not spectra and are left out."
    ),
    keywords=["paint", "coating", "high reflectance", "cool roof", "steel", "Brazil"],
)


@dataclass(frozen=True)
class SampleSheet:
    """Article-stated description of one measured sample.

    Attributes:
        code: Sample code as used in the file name.
        name: Display name.
        colour: Colour stated by the article, or ``None`` (uncoated steel).
        coating: ``common acrylic paint``, ``high-reflectance composite paint`` or ``None``.
        thickness_um: Approximate coating thickness in micrometres, or ``None``.
        sha256: SHA-256 of the CSV, pinned for download verification.
    """

    code: str
    name: str
    colour: str | None
    coating: str | None
    thickness_um: float | None
    sha256: str


SAMPLES: dict[str, SampleSheet] = {
    s.code: s
    for s in (
        SampleSheet(
            "TC-01",
            "Black common acrylic paint on steel (TC-01)",
            "black",
            "common acrylic paint",
            591.52,
            "0563ba35054b71c07dac69ce63c7cef3da24ec3aac31604eb62bbe7283620a66",
        ),
        SampleSheet(
            "TC-02",
            "White common acrylic paint on steel (TC-02)",
            "white",
            "common acrylic paint",
            649.32,
            "ea8c641c6881613f4098d9defb6a3cfc320f8d32fde439837bae8d6245f09b9c",
        ),
        SampleSheet(
            "TSH-C1",
            "White high-reflectance composite paint on steel (TSH-C1)",
            "white",
            "high-reflectance composite paint",
            846.93,
            "c4272ede44c4f718f708a97d39a8628c2f69fa792f8b975d60cc00ec9f77f5d1",
        ),
        SampleSheet(
            "TSH-C2",
            "White high-reflectance composite paint on steel (TSH-C2)",
            "white",
            "high-reflectance composite paint",
            812.17,
            "4effade2588f4261224c8cde57bc27ad1779475de8aa0273b6f6c4d8c2e3ac1d",
        ),
        SampleSheet(
            "TSH-R1",
            "White high-reflectance composite paint on steel (TSH-R1)",
            "white",
            "high-reflectance composite paint",
            596.98,
            "5ea2a6a2fe336935b3e249b2da73d5a77dee949c18ba02d2c1c31d8e0038ea16",
        ),
        SampleSheet(
            "Uncoated steel plate",
            "Uncoated ABNT 1020 steel plate",
            None,
            None,
            None,
            "2fc01142e00ea9321c02b7db4fc5b0de25a02149414164814c7e3f050b75aeff",
        ),
    )
}

FILE_PREFIX = "Raw diffuse reflectance_"


def file_name(code: str) -> str:
    """Return the CSV file name for a sample code.

    Args:
        code: Sample code (a key of :data:`SAMPLES`).

    Returns:
        The file name inside the dataset's ``Diffuse reflectance data`` folder.
    """
    return f"{FILE_PREFIX}{code}.csv"


class CoatingsFormatError(ValueError):
    """A file does not have the layout or scale this loader was written for."""


def read_spectrum_csv(path: Path) -> tuple[list[float], list[float]]:
    """Read one ``nm, %R`` CSV and check its layout.

    Args:
        path: The CSV file.

    Returns:
        ``(wavelengths_nm, reflectance_percent)`` in file order.

    Raises:
        CoatingsFormatError: If the header is not ``nm, %R``, a row is not two numbers, the
            axis is not strictly monotonic or lies outside 250-2500 nm, the row count is not
            1126, or a value is outside 0-100 (the stated scale is percent).
    """
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    if not lines or tuple(p.strip() for p in lines[0].split(",")) != HEADER:
        raise CoatingsFormatError(
            f"{path.name}: first line must be 'nm, %R' (percent reflectance vs wavelength in "
            f"nm); got {lines[0] if lines else 'an empty file'!r}"
        )
    wl: list[float] = []
    vals: list[float] = []
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        parts = line.split(",")
        if len(parts) != 2:
            raise CoatingsFormatError(f"{path.name}: line {n} must have two columns: {line!r}")
        try:
            wl.append(float(parts[0]))
            vals.append(float(parts[1]))
        except ValueError as exc:
            raise CoatingsFormatError(f"{path.name}: line {n} is not numeric: {line!r}") from exc
    if len(wl) != EXPECTED_ROWS:
        raise CoatingsFormatError(f"{path.name}: expected {EXPECTED_ROWS} rows, found {len(wl)}")
    steps = [b - a for a, b in zip(wl, wl[1:])]
    if not (all(s > 0 for s in steps) or all(s < 0 for s in steps)):
        raise CoatingsFormatError(f"{path.name}: wavelengths are not strictly monotonic")
    if not all(math.isfinite(w) for w in wl) or (min(wl), max(wl)) != EXPECTED_RANGE_NM:
        raise CoatingsFormatError(
            f"{path.name}: wavelengths must span {EXPECTED_RANGE_NM[0]:g}-"
            f"{EXPECTED_RANGE_NM[1]:g} nm; got {min(wl):g}-{max(wl):g}"
        )
    finite = [v for v in vals if math.isfinite(v)]
    if len(finite) != len(vals) or min(finite) < 0 or max(finite) > 100:
        raise CoatingsFormatError(
            f"{path.name}: values must be finite percent reflectance within 0-100"
        )
    return wl, vals


def build_record(
    sheet: SampleSheet, wavelengths_nm: list[float], percent: list[float]
) -> SpectrumRecord:
    """Build the record for one sample.

    Args:
        sheet: The article's description of the sample.
        wavelengths_nm: Axis in nm, as in the file (descending).
        percent: Reflectance in percent, aligned with the axis.

    Returns:
        A ``SpectrumRecord`` with ascending axis and fractional reflectance.
    """
    descending = wavelengths_nm[0] > wavelengths_nm[-1]
    wl = wavelengths_nm[::-1] if descending else list(wavelengths_nm)
    pct = percent[::-1] if descending else list(percent)
    values = [v / 100.0 for v in mask_invalid_values(pct)]
    is_paint = sheet.coating is not None
    description = (
        f"{sheet.colour.capitalize()} {sheet.coating} on an ABNT 1020 steel plate"
        if is_paint and sheet.colour
        else "Uncoated ABNT 1020 steel plate (bare substrate of the coated samples)"
    )
    extra: dict[str, object] = {
        "source_file": file_name(sheet.code),
        "source_reflectance_divisor": 100,
        "source_axis_order": "descending" if descending else "ascending",
        "source_geometry_term": "diffuse reflectance",
        "geometry_evidence": (
            "Data in Brief 30 (2020) 105445: PerkinElmer Lambda 1050 with a 60 mm integrating "
            "sphere, ASTM E903; integrating sphere maps to directional_hemispherical"
        ),
        "reference_standard_stated": False,
        "substrate": "ABNT 1020 steel plate",
        "sample_code": sheet.code,
    }
    if sheet.coating:
        extra["coating_type"] = sheet.coating
        extra["colour"] = sheet.colour
        extra["coating_thickness_um_approx"] = sheet.thickness_um
    else:
        extra["coating_type"] = "none"
    return SpectrumRecord(
        id=spectrum_id(COLLECTION_ID, sheet.code),
        collection=COLLECTION_ID,
        original_id=sheet.code,
        name=sheet.name,
        license=LICENSE,
        material=Material(
            name=sheet.name,
            category=MaterialCategory.MAN_MADE,
            subcategory="paint" if is_paint else "steel",
            keywords=["paint", "coating"] if is_paint else ["steel", "metal"],
        ),
        sample=Sample(
            id=sheet.code,
            description=description,
            owner="Federal Centre for Technological Education of Minas Gerais (CEFET-MG)",
        ),
        measurement=Measurement(
            quantity=Quantity.REFLECTANCE,
            geometry=Geometry.DIRECTIONAL_HEMISPHERICAL,
            instrument=INSTRUMENT,
            instrument_type="laboratory_spectrometer",
            venue="laboratory",
            acquisition_method="integrating_sphere",
        ),
        spectral_data=SpectralData(
            wavelength_unit=WavelengthUnit.NANOMETERS, wavelengths=wl, values=values
        ),
        extra=extra,
    )


def _sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file.

    Args:
        path: File to hash.

    Returns:
        Lower-case hex digest.
    """
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_csvs(zip_path: Path, target_dir: Path) -> None:
    """Extract only the six pinned CSVs from the dataset archive, verifying SHA-256.

    Member names are matched exactly and written under fixed names, so nothing else in the
    archive (the RAR archives, PDFs, workbooks) is read and no archive path is trusted.

    Args:
        zip_path: The downloaded archive.
        target_dir: Directory to write the CSVs to.

    Raises:
        RuntimeError: If the archive is not a zip, lacks a member, or a checksum differs.
    """
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"{zip_path} is not a zip archive: {exc}") from exc
    with archive:
        for sheet in SAMPLES.values():
            member = f"{ZIP_FOLDER}{file_name(sheet.code)}"
            try:
                data = archive.read(member)
            except KeyError as exc:
                raise RuntimeError(f"archive has no {member!r}") from exc
            digest = hashlib.sha256(data).hexdigest()
            if digest != sheet.sha256:
                raise RuntimeError(
                    f"{member}: SHA-256 {digest} differs from the pinned {sheet.sha256}"
                )
            (target_dir / file_name(sheet.code)).write_bytes(data)


class BrazilCoatingsLoader(BaseLoader):
    """Loader for the Brazilian coatings diffuse reflectance dataset."""

    def __init__(self) -> None:
        """Initialise the loader."""
        self._fatal_errors = 0

    @property
    def fatal_error_count(self) -> int:
        """Number of expected files that were missing or unreadable."""
        return self._fatal_errors

    def source_name(self) -> str:
        """Return the collection id."""
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the footer ``collection`` object."""
        return COLLECTION

    def download(self, target_dir: Path) -> Path:
        """Download the dataset archive and keep only the six reflectance CSVs.

        The Mendeley Data "download all" archive (about 62 MB, mostly thermographic images)
        is streamed to a temporary file, the six pinned CSVs are extracted and verified by
        SHA-256, and the archive is deleted.

        Args:
            target_dir: Directory to write the CSVs to.

        Returns:
            ``target_dir``.

        Raises:
            RuntimeError: On a network error or a failed check.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        if all(
            (target_dir / file_name(s.code)).is_file()
            and _sha256(target_dir / file_name(s.code)) == s.sha256
            for s in SAMPLES.values()
        ):
            logger.info("Already downloaded and verified: %s", target_dir)
            return target_dir
        request = urllib.request.Request(ZIP_URL, headers={"User-Agent": "openspeclib"})
        with tempfile.TemporaryDirectory(dir=target_dir) as tmp:
            zip_path = Path(tmp) / "dataset.zip"
            try:
                with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as resp:
                    with zip_path.open("wb") as f:
                        for chunk in iter(lambda: resp.read(_CHUNK), b""):
                            f.write(chunk)
            except urllib.error.HTTPError as exc:
                raise RuntimeError(
                    f"Download of {ZIP_URL} failed: HTTP {exc.code} {exc.reason}"
                ) from exc
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                raise RuntimeError(f"Download of {ZIP_URL} failed: {exc!r}") from exc
            extract_csvs(zip_path, target_dir)
        return target_dir

    def load(self, source_dir: Path) -> Iterator[SpectrumRecord]:
        """Yield one record per sample CSV.

        A missing, unexpected or malformed CSV is logged and counted in
        :attr:`fatal_error_count`.

        Args:
            source_dir: Directory holding the six ``Raw diffuse reflectance_*.csv`` files
                (searched recursively).

        Yields:
            One ``SpectrumRecord`` per sample, in a fixed order.
        """
        self._fatal_errors = 0
        found = {p.name: p for p in sorted(source_dir.rglob(f"{FILE_PREFIX}*.csv"))}
        expected = {file_name(code) for code in SAMPLES}
        for extra_name in sorted(set(found) - expected):
            logger.error("brazil_coatings: unexpected file %s (no sample sheet)", extra_name)
            self._fatal_errors += 1
        for sheet in SAMPLES.values():
            path = found.get(file_name(sheet.code))
            if path is None:
                logger.error(
                    "brazil_coatings: %s not found in %s", file_name(sheet.code), source_dir
                )
                self._fatal_errors += 1
                continue
            try:
                wl, pct = read_spectrum_csv(path)
            except CoatingsFormatError as exc:
                logger.error("brazil_coatings: %s", exc)
                self._fatal_errors += 1
                continue
            yield build_record(sheet, wl, pct)
