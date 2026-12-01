"""Loader for the DLR German image spectral library of urban surface materials.

Source: Heiden, U., Heldens, W., Jilge, M. and Ji, C. (2024), *German image
spectral library of urban surface materials*, version v1.0.0, Zenodo,
https://doi.org/10.5281/zenodo.12192460 (CC BY 4.0). The record ships three
files:

* ``DLR.sli`` + ``DLR.hdr``: an ENVI spectral library of 5102 float32
  spectra on the 113-band HyMap axis (0.455-2.449 um; the noisy first bands
  and the 1.33-1.39 um and 1.78-2.09 um water-vapour regions were removed by
  the authors, so no band is flagged bad). Besides ``spectra names`` the
  header carries three per-spectrum label fields: ``EAGLE_LCC`` (EAGLE land
  cover component), ``GENLIB_LCH_BuC_MG`` (material group) and
  ``GENLIB_LCH_BuC_AMT`` (artificial material type, empty for natural
  surfaces).
* ``lut.csv``: one row per class code (``lc_old``, e.g. ``rtil``) with its
  description (``Clay ceramic (roof)``) and the three labels.

Spectrum names have the form ``{class code}   [{index}]``, numbered from 0
within each class; the last name of every class lacks its closing bracket in
the header (``rtil   [588``). ``original_id`` keeps the name verbatim and the
local id is ``{code}_{index}``.

What the spectra are (Zenodo record description): single image pixels of
spectrally pure urban surface materials picked from HyMap airborne
imaging-spectrometer scenes of Dresden (18 May 1999, 1 August 2000, 20 July
2003), Potsdam (18 May 1999) and Munich (17 and 25 June 2007). Every scene
was converted from radiance to surface reflectance: the 1999 Dresden and
Potsdam scenes by empirical line calibration to ASD field spectra of ground
targets, the 2000 and 2003 Dresden scenes by a MODTRAN-based atmospheric
correction followed by an empirical line step (Heiden et al. 2007, Remote
Sensing of Environment 111(4), section 2), and the Munich scenes by ATCOR-4
with nadir normalisation (Jilge et al. 2017, Sensors 17(8), 1826, section
2.1). The library does not record per spectrum which scene a pixel comes
from. The header states ``reflectance scale factor = 1.0`` and the values are
fractions (0-0.98), so nothing is rescaled; the divisor 1 is recorded.

Geometry: an atmospherically corrected pixel of a sunlit surface seen by a
narrow-IFOV airborne sensor is a hemispherical-directional reflectance factor
(sun plus sky illumination, directional view; Schaepman-Strub et al. 2006,
case 7), the same rule the project applies to satellite surface-reflectance
pixels. It is recorded in ``extra["geometry_rule"]``.
"""

from __future__ import annotations

import csv
import hashlib
import http.client
import logging
import os
import re
import tempfile
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from openspeclib.convert.common import ConversionError, ImportReport
from openspeclib.convert.envi import envi_list, read_envi_library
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

COLLECTION_ID = "dlr_german_urban"

ZENODO_RECORD = "12192460"
ZENODO_DOI = "10.5281/zenodo.12192460"
ZENODO_VERSION = "v1.0.0"
ZENODO_FILE_URL = "https://zenodo.org/api/records/{record}/files/{key}/content"

# Files of Zenodo record 12192460 (version v1.0.0): name -> (size in bytes,
# MD5 hex digest), as published by the Zenodo API.
SOURCE_FILES: dict[str, tuple[int, str]] = {
    "DLR.hdr": (286971, "89a115d3e5ae8a550924d0511d8f3413"),
    "DLR.sli": (2306104, "7bc992a2e8586f59a57335e198cf05f8"),
    "lut.csv": (1196, "1f8d570067a9d5d448be234bfa270f78"),
}

HEADER_FILE = "DLR.hdr"
LUT_FILE = "lut.csv"

DOWNLOAD_TIMEOUT_S = 120
_CHUNK = 1024 * 1024

LICENSE = "CC-BY-4.0"

CITATION = (
    "Heiden, U., Heldens, W., Jilge, M. and Ji, C. (2024). German image spectral library of "
    "urban surface materials (v1.0.0) [Data set]. Zenodo. "
    "https://doi.org/10.5281/zenodo.12192460. "
    "Please also cite Heiden, U., Segl, K., Roessner, S. and Kaufmann, H. (2007), Remote "
    "Sensing of Environment 111(4), 537-552, https://doi.org/10.1016/j.rse.2007.04.008, and "
    "Jilge, M., Heiden, U., Habermeyer, M., Mende, A. and Juergens, C. (2017), Sensors "
    "17(8), 1826, https://doi.org/10.3390/s17081826."
)

COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="German image spectral library of urban surface materials (DLR)",
    description=(
        "Labelled HyMap image spectra (single pixels, 0.455-2.449 um, 113 bands) of urban "
        "surface materials (roofing, pavements, sports surfaces, bare soil, vegetation, "
        "water) from airborne imaging spectroscopy of Dresden (1999, 2000, 2003), Potsdam "
        "(1999) and Munich (2007), Germany, published by the German Aerospace Center (DLR). "
        "Values are image-derived surface reflectance after atmospheric correction; the "
        "water-vapour regions near 1.4 and 1.9 um are absent from the source axis. Each "
        "spectrum carries the source's three label sets (EAGLE land cover component, GENLIB "
        "material group, GENLIB artificial material type) in extra. The scene a spectrum "
        "comes from is not recorded in the library."
    ),
    version=ZENODO_VERSION,
    url=f"https://doi.org/{ZENODO_DOI}",
    doi=ZENODO_DOI,
    publisher="Deutsches Zentrum für Luft- und Raumfahrt (DLR)",
    license=LICENSE,
    citation=CITATION,
    inclusion=Inclusion.COMPLETE,
    inclusion_notes=(
        "Every spectrum of DLR.sli. Some spectra have values identical to another spectrum "
        "of the same class; all are kept, and extra.identical_values_original_ids names "
        "the others. The source's lut.csv lists a 'shadow' class that has no spectra in "
        "this version."
    ),
    keywords=["urban", "HyMap", "imaging spectroscopy", "image spectra", "Germany"],
)

# Geometry of every spectrum (spec section 4.2), with the evidence written to
# ``extra["geometry_rule"]``.
GEOMETRY = Geometry.HEMISPHERICAL_DIRECTIONAL
GEOMETRY_RULE = (
    "hemispherical_directional: each spectrum is one pixel of sunlit HyMap airborne imaging "
    "spectroscopy scenes (Zenodo 10.5281/zenodo.12192460 description) converted from radiance "
    "to surface reflectance: Dresden and Potsdam 1999 by empirical line calibration to ASD "
    "field spectra of ground targets, Dresden 2000 and 2003 by MODTRAN-based atmospheric "
    "correction plus an empirical line step (Heiden et al. 2007, Remote Sens. Environ. "
    "111:537, sec. 2), Munich 2007 by ATCOR-4 with nadir normalisation (Jilge et al. 2017, "
    "Sensors 17:1826, sec. 2.1). Sun and sky (hemispherical) illumination viewed by a "
    "narrow-IFOV sensor is an HDRF (Schaepman-Strub et al. 2006, case 7), as for satellite "
    "surface-reflectance pixels"
)

INSTRUMENT = "HyMap airborne imaging spectrometer (HyVista)"
INSTRUMENT_TYPE = "imaging_spectrometer"

# Material category per source class code (``lc_old`` in lut.csv). The
# category follows the GENLIB material group (``GENLIB_LCH_BuC_MG``), which is
# checked against ``expected group`` so a relabelled future version cannot be
# mapped silently: Mineral (sand, bare soil) -> soil; Plastic, Ceramic,
# Metal -> man_made; Vegetation -> vegetation; Water -> water. The source's
# ``shadow`` class has no spectra and no category, so it is not listed.
CLASS_CATEGORIES: dict[str, tuple[str, MaterialCategory]] = {
    "bsan": ("Mineral", MaterialCategory.SOIL),
    "bsoi": ("Mineral", MaterialCategory.SOIL),
    "fasp": ("Plastic", MaterialCategory.MAN_MADE),
    "fkun": ("Plastic", MaterialCategory.MAN_MADE),
    "ftar": ("Plastic", MaterialCategory.MAN_MADE),
    "pcon": ("Ceramic", MaterialCategory.MAN_MADE),
    "prlc": ("Ceramic", MaterialCategory.MAN_MADE),
    "ralu": ("Metal", MaterialCategory.MAN_MADE),
    "rbit": ("Plastic", MaterialCategory.MAN_MADE),
    "rcon": ("Ceramic", MaterialCategory.MAN_MADE),
    "rcop": ("Metal", MaterialCategory.MAN_MADE),
    "rpol": ("Plastic", MaterialCategory.MAN_MADE),
    "rpvc": ("Plastic", MaterialCategory.MAN_MADE),
    "rtar": ("Plastic", MaterialCategory.MAN_MADE),
    "rtil": ("Ceramic", MaterialCategory.MAN_MADE),
    "rzin": ("Metal", MaterialCategory.MAN_MADE),
    "vcon": ("Vegetation", MaterialCategory.VEGETATION),
    "vdec": ("Vegetation", MaterialCategory.VEGETATION),
    "vlaw": ("Vegetation", MaterialCategory.VEGETATION),
    "wpon": ("Water", MaterialCategory.WATER),
    "wpoo": ("Water", MaterialCategory.WATER),
    "wriv": ("Water", MaterialCategory.WATER),
}

# Header fields holding one label per spectrum, and the ``extra`` keys they go to.
LABEL_FIELDS: dict[str, str] = {
    "EAGLE_LCC": "eagle_lcc",
    "GENLIB_LCH_BuC_MG": "genlib_material_group",
    "GENLIB_LCH_BuC_AMT": "genlib_artificial_material_type",
}

# ``{code}   [{index}]``; the closing bracket is missing on the last name of
# each class in v1.0.0.
_NAME_RE = re.compile(r"^([a-z]+)\s+\[(\d+)(\]?)$")

# A plausible median for fractional reflectance; outside it the header's
# ``reflectance scale factor`` does not describe the data.
_FRACTION_MEDIAN_RANGE = (0.0, 1.5)


@dataclass(frozen=True)
class ClassInfo:
    """One row of ``lut.csv``.

    Attributes:
        code: Class code (``lc_old``).
        description: Human-readable class description.
        material_group: ``GENLIB_LCH_BuC_MG``.
        artificial_material_type: ``GENLIB_LCH_BuC_AMT`` (may be empty).
        eagle_lcc: ``EAGLE_LCC``.
    """

    code: str
    description: str
    material_group: str
    artificial_material_type: str
    eagle_lcc: str


def read_lut(path: Path) -> dict[str, ClassInfo]:
    """Read the class look-up table ``lut.csv``.

    Args:
        path: Path to ``lut.csv``.

    Returns:
        Class information keyed by class code.

    Raises:
        ValueError: If a required column is missing or a code repeats.
    """
    required = ("lc_old", "description", "GENLIB_LCH_BuC_MG", "GENLIB_LCH_BuC_AMT", "EAGLE_LCC")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [c for c in required if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{path}: missing column(s) {', '.join(missing)}")
        out: dict[str, ClassInfo] = {}
        for row in reader:
            code = (row["lc_old"] or "").strip()
            if not code:
                continue
            if code in out:
                raise ValueError(f"{path}: class code {code!r} appears twice")
            out[code] = ClassInfo(
                code=code,
                description=(row["description"] or "").strip(),
                material_group=(row["GENLIB_LCH_BuC_MG"] or "").strip(),
                artificial_material_type=(row["GENLIB_LCH_BuC_AMT"] or "").strip(),
                eagle_lcc=(row["EAGLE_LCC"] or "").strip(),
            )
    return out


def _md5(path: Path) -> str:
    """Compute the MD5 hex digest of a file.

    Args:
        path: The file.

    Returns:
        The lower-case hex digest.
    """
    digest = hashlib.md5()  # noqa: S324 - matches the checksum Zenodo publishes
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_complete(path: Path, size: int, md5: str) -> bool:
    """Tell whether a downloaded file is present with the published size and MD5.

    Args:
        path: The local file.
        size: Expected size in bytes.
        md5: Expected MD5 hex digest.

    Returns:
        ``True`` when the file exists and matches.
    """
    return path.is_file() and path.stat().st_size == size and _md5(path) == md5


def _download_file(url: str, dest: Path, size: int, md5: str) -> None:
    """Download one file atomically and verify its size and MD5.

    The data is written to a temporary file in the destination directory and
    renamed into place only after the checks pass, so an interrupted or
    corrupt download never leaves a file that looks complete.

    Args:
        url: Source URL.
        dest: Destination path.
        size: Expected size in bytes.
        md5: Expected MD5 hex digest.

    Raises:
        TransientDownloadError: On HTTP 429 or 5xx, a network error or a body
            cut short; :func:`retry_transient` tries again.
        RuntimeError: On any other HTTP error, or if the file does not match.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=dest.parent)
    tmp = Path(tmp_name)
    try:
        digest = hashlib.md5()  # noqa: S324 - matches the checksum Zenodo publishes
        written = 0
        with os.fdopen(fd, "wb") as out:
            try:
                with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_S) as response:
                    while True:
                        chunk = response.read(_CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
            except urllib.error.HTTPError as exc:
                error = (
                    TransientDownloadError if is_transient_http_status(exc.code) else RuntimeError
                )
                raise error(f"Download of {url} failed: HTTP {exc.code} {exc.reason}") from exc
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as exc:
                raise TransientDownloadError(f"Download of {url} failed: {exc}") from exc
        if written < size:
            raise TransientDownloadError(
                f"{dest.name}: downloaded {written} bytes, expected {size}"
            )
        if written != size:
            raise RuntimeError(f"{dest.name}: downloaded {written} bytes, expected {size}")
        if digest.hexdigest() != md5:
            raise RuntimeError(
                f"{dest.name}: MD5 {digest.hexdigest()} does not match the published {md5}"
            )
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def _split_name(name: str) -> tuple[str, int, bool] | None:
    """Split a spectrum name into class code and index.

    Args:
        name: The ``spectra names`` entry, e.g. ``"rtil   [12]"``.

    Returns:
        ``(code, index, closing_bracket_present)``, or ``None`` when the name
        does not have the expected form.
    """
    match = _NAME_RE.match(name.strip())
    if match is None:
        return None
    return match.group(1), int(match.group(2)), bool(match.group(3))


class DlrGermanUrbanLoader(BaseLoader):
    """Loader for the DLR German image spectral library of urban surface materials."""

    def __init__(self) -> None:
        """Initialise the loader's error counter and id register."""
        self._fatal_errors = 0
        self._seen_ids: dict[str, str] = {}

    @property
    def fatal_error_count(self) -> int:
        """Number of spectra rejected (unknown class, inconsistent labels, bad or repeated name)."""
        return self._fatal_errors

    def source_name(self) -> str:
        """Return the collection id.

        Returns:
            ``"dlr_german_urban"``.
        """
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the footer ``collection`` object.

        Returns:
            The collection metadata.
        """
        return COLLECTION

    def download(self, target_dir: Path) -> Path:
        """Download the record's files from Zenodo, verifying size and MD5.

        Files already present with the published size and MD5 are kept.

        Args:
            target_dir: Directory to download into.

        Returns:
            ``target_dir``.

        Raises:
            RuntimeError: If a download fails or does not match its checksum.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        for key, (size, md5) in SOURCE_FILES.items():
            dest = target_dir / key
            if _is_complete(dest, size, md5):
                logger.info("Already downloaded: %s", dest.name)
                continue
            url = ZENODO_FILE_URL.format(record=ZENODO_RECORD, key=key)
            logger.info("Downloading %s -> %s", url, dest)
            retry_transient(partial(_download_file, url, dest, size, md5), dest.name)
        return target_dir

    def load(self, source_dir: Path) -> Iterator[SpectrumRecord]:
        """Parse the ENVI library and yield one record per spectrum.

        Args:
            source_dir: Directory holding ``DLR.hdr``, ``DLR.sli`` and ``lut.csv``.

        Yields:
            One ``SpectrumRecord`` per spectrum, in file order.

        Raises:
            FileNotFoundError: If a source file is missing.
            ValueError: If the header does not describe the data as expected
                (no scale factor, values not fractions, wrong unit, label
                lists of the wrong length).
        """
        self._fatal_errors = 0
        self._seen_ids = {}
        header_path = source_dir / HEADER_FILE
        lut_path = source_dir / LUT_FILE
        for path in (header_path, lut_path):
            if not path.is_file():
                raise FileNotFoundError(
                    f"{path} not found; run 'openspeclib download --source {COLLECTION_ID}' "
                    f"or fetch {', '.join(SOURCE_FILES)} from https://doi.org/{ZENODO_DOI}"
                )
        lut = read_lut(lut_path)
        try:
            library = read_envi_library(header_path, report=ImportReport())
        except ConversionError as exc:
            raise ValueError(str(exc)) from exc

        if library.wavelength_unit != "um":
            raise ValueError(
                f"{header_path}: expected wavelength units in micrometres, got "
                f"{library.wavelength_unit!r}"
            )
        divisor = library.scale_factor
        if divisor is None:
            raise ValueError(
                f"{header_path}: no 'reflectance scale factor'; the value scale is unknown"
            )
        values = library.values / divisor
        median = float(np.nanmedian(values))
        low, high = _FRACTION_MEDIAN_RANGE
        if not low <= median <= high:
            raise ValueError(
                f"{header_path}: median value {median:.4g} after dividing by the reflectance "
                f"scale factor {divisor:g} is not a fraction; the stated scale does not "
                f"match the data"
            )

        n_spectra = values.shape[0]
        labels: dict[str, list[str]] = {}
        for field_name in LABEL_FIELDS:
            items = envi_list(library.header.get(field_name.lower()))
            if items is None or len(items) != n_spectra:
                raise ValueError(
                    f"{header_path}: '{field_name}' has "
                    f"{'no' if items is None else len(items)} entries for {n_spectra} spectra"
                )
            labels[field_name] = items
        names = library.names
        if len(names) != n_spectra or not all(names):
            raise ValueError(f"{header_path}: 'spectra names' does not name every spectrum")

        identical = _identical_rows(library.values, names)
        wavelengths = [float(w) for w in library.wavelengths]
        fwhm = None if library.fwhm is None else [float(f) for f in library.fwhm]

        for row, name in enumerate(names):
            record = self._build(
                row=row,
                name=name,
                lut=lut,
                labels={field_name: labels[field_name][row] for field_name in LABEL_FIELDS},
                wavelengths=wavelengths,
                values=values[row],
                fwhm=fwhm,
                divisor=divisor,
                identical=identical.get(row, []),
            )
            if record is not None:
                yield record
        if self._fatal_errors:
            logger.error(
                "%d %s spectra rejected; the collection would be incomplete",
                self._fatal_errors,
                COLLECTION_ID,
            )

    def _build(
        self,
        *,
        row: int,
        name: str,
        lut: dict[str, ClassInfo],
        labels: dict[str, str],
        wavelengths: list[float],
        values: np.ndarray,
        fwhm: list[float] | None,
        divisor: float,
        identical: list[str],
    ) -> SpectrumRecord | None:
        """Build the record for one spectrum, or count it as rejected.

        Args:
            row: Line index in the library (0-based).
            name: The ``spectra names`` entry.
            lut: The class look-up table.
            labels: This spectrum's header labels keyed by header field.
            wavelengths: The shared axis in micrometres.
            values: The spectrum, already divided by ``divisor``.
            fwhm: Per-band FWHM in micrometres, if the header gives it.
            divisor: The reflectance scale factor divided out.
            identical: Original ids of other spectra with identical values.

        Returns:
            The record, or ``None`` when the spectrum is rejected (logged and
            counted in :attr:`fatal_error_count`).
        """
        parsed = _split_name(name)
        if parsed is None:
            logger.error("Spectrum %d: name %r is not '{code} [{index}]'", row, name)
            self._fatal_errors += 1
            return None
        code, index, closed = parsed
        local_id = f"{code}_{index}"
        if local_id in self._seen_ids:
            logger.error(
                "Spectrum %d: name %r gives the id %r, already used by %r",
                row,
                name,
                local_id,
                self._seen_ids[local_id],
            )
            self._fatal_errors += 1
            return None
        self._seen_ids[local_id] = name
        info = lut.get(code)
        mapping = CLASS_CATEGORIES.get(code)
        if info is None or mapping is None:
            logger.error(
                "Spectrum %r: class code %r has no %s",
                name,
                code,
                "lut.csv row" if info is None else "material category mapping",
            )
            self._fatal_errors += 1
            return None
        expected_group, category = mapping
        lut_labels = {
            "EAGLE_LCC": info.eagle_lcc,
            "GENLIB_LCH_BuC_MG": info.material_group,
            "GENLIB_LCH_BuC_AMT": info.artificial_material_type,
        }
        if labels != lut_labels or info.material_group != expected_group:
            logger.error(
                "Spectrum %r: header labels %s disagree with lut.csv %s or the expected "
                "material group %r",
                name,
                labels,
                lut_labels,
                expected_group,
            )
            self._fatal_errors += 1
            return None

        description = info.description or code
        extra: dict[str, Any] = {
            "class_code": code,
            "class_description": info.description,
            "class_index": index,
            "library_row": row,
            **{key: labels[field_name] for field_name, key in LABEL_FIELDS.items()},
            "source_reflectance_divisor": divisor,
            "geometry_rule": GEOMETRY_RULE,
        }
        if not closed:
            extra["source_name_missing_closing_bracket"] = True
        if identical:
            extra["identical_values_original_ids"] = identical
        keywords = [
            k
            for k in (
                info.material_group,
                info.artificial_material_type,
                info.eagle_lcc,
                "urban",
            )
            if k
        ]
        return SpectrumRecord(
            id=spectrum_id(COLLECTION_ID, local_id),
            collection=COLLECTION_ID,
            original_id=name,
            name=f"{description} ({code} {index})",
            license=LICENSE,
            material=Material(
                name=description,
                category=category,
                subcategory=info.artificial_material_type or info.material_group,
                keywords=keywords,
            ),
            sample=Sample(
                origin="Germany: Dresden, Potsdam or Munich (scene not recorded per spectrum)",
            ),
            measurement=Measurement(
                quantity=Quantity.REFLECTANCE,
                geometry=GEOMETRY,
                instrument=INSTRUMENT,
                instrument_type=INSTRUMENT_TYPE,
                venue="airborne",
                light_source="sun",
            ),
            spectral_data=SpectralData(
                wavelength_unit=WavelengthUnit.MICROMETERS,
                wavelengths=wavelengths,
                values=mask_invalid_values(float(v) for v in values),
                bandpass_fwhm=fwhm,
            ),
            extra=extra,
        )


def _identical_rows(values: np.ndarray, names: list[str]) -> dict[int, list[str]]:
    """Find spectra whose values are identical to another spectrum's.

    Args:
        values: ``(spectra, bands)`` array as read from the file.
        names: Spectrum names (original ids), aligned with ``values``.

    Returns:
        For each row that has twins, the names of the other identical rows.
    """
    groups: dict[bytes, list[int]] = defaultdict(list)
    for row in range(values.shape[0]):
        groups[np.ascontiguousarray(values[row]).tobytes()].append(row)
    out: dict[int, list[str]] = {}
    for rows in groups.values():
        if len(rows) > 1:
            for row in rows:
                out[row] = [names[other] for other in rows if other != row]
    return out
