"""Loader for the Hovi and Rautiainen boreal leaf and needle spectra (``hovi_boreal_leaves``).

Source: Hovi, A. and Rautiainen, M. (2022), "Leaf and needle spectra for 25 boreal tree species",
Mendeley Data, V1, doi:10.17632/nvgjcn5nsx.1 (CC BY 4.0), described in Hovi, A., Raitio, P. and
Rautiainen, M. (2017), "A spectral analysis of 25 boreal tree species", Silva Fennica 51(4), 7753,
doi:10.14214/sf.7753. "README" below is the dataset's ``README.pdf``; "article" is Silva Fennica.

What is read. ``sample_list.csv`` (one row per sample) and the four ``*-filtered.csv`` files
(reflectance and transmittance of sides A and B; one row per sample in the same order, one column
per nm from 350 to 2500). The unfiltered files are not read.

Evidence for the mapping:

* **Filtered values.** README: the ``-filtered`` files are the spectra after a Savitzky-Golay
  filter, and are the ones analysed in the article. Article: second-order polynomial, 15 nm
  window up to 1000 nm and 39 nm above; in very noisy regions (above 2100 nm for broadleaves,
  2300 nm for conifers) an envelope fitting method instead. The unfiltered files carry noise of
  up to 5.7e6 in the broadleaf edge bands.
* **Valid range.** README and article: broadleaf data below 400 and above 2300 nm were too noisy
  and are NaN. Needle data cover 350-2500 nm. The NaN bands are kept.
* **Scale.** Fractions as published (divisor 1).
* **Geometry.** README and article: directional-hemispherical reflectance and transmittance
  measured with integrating spheres.
* **Instruments.** Article: broadleaves in an Ocean Optics SpectroClip-TR *double* integrating
  sphere; needles in an ASD RTS-3ZC integrating sphere (one sphere); both read by an ASD
  FieldSpec 4. The README names only the RTS-3ZC, without separating the leaf types; the
  article, which describes the two set-ups, is followed.
* **Gap fraction.** Article: all coniferous samples were corrected for the gaps between needles
  with the method of Mesarch et al. (1999). Technical details are in the article's supplement S1.
* **Sides.** README: A is adaxial (upper), B abaxial (lower). Spruce needles have no clearly
  defined sides, so only one side (marked A) was measured and side B is all NaN (not emitted).
  For *Larix laricina* the two sides could not be told apart reliably.
* **Negative values.** Kept as published: they are physically impossible but are noise around
  zero and, in needle transmittance, probably the gap-fraction correction overshooting (an
  inference). All are within the format's hard bounds. ``extra["negative_value_band_count"]``
  counts them.

Every record names its partner (same sample and side, other quantity) in
``extra["paired_spectrum_id"]``; the four spectra of one sample share ``sample.id``.
"""

from __future__ import annotations

import csv
import datetime as dt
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
from typing import Iterator, TextIO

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

COLLECTION_ID = "hovi_boreal_leaves"
LICENSE = "CC-BY-4.0"
DATASET_DOI = "10.17632/nvgjcn5nsx.1"
ARTICLE_DOI = "10.14214/sf.7753"

#: URL of the dataset version's "download all" archive (redirects to a signed S3 URL).
ZIP_URL = "https://data.mendeley.com/public-api/zip/nvgjcn5nsx/download/1"
ZIP_FOLDER = "nvgjcn5nsx-1/"
DOWNLOAD_TIMEOUT_S = 300
_CHUNK = 1 << 20

SAMPLE_LIST = "sample_list.csv"
SAMPLE_HEADER = ["date", "species", "tree_nr", "canopy_position", "age_cohort", "sample_nr"]
WAVELENGTHS_NM = [float(w) for w in range(350, 2501)]
SPECTRUM_HEADER = [f"wl{w:d}" for w in range(350, 2501)]

#: SHA-256 of the files read, pinned for download verification.
PINNED_SHA256: dict[str, str] = {
    "sample_list.csv": "dacebbf14535cc783d3fff73e33f4c9085fb4e1a46e5d61bd7cd482df87cf8c6",  # noqa: E501
    "reflectance_A-filtered.csv": "35a583c1495bc57132a37f59e6942461bb545f707e32817c3c48782f839c91c3",  # noqa: E501
    "transmittance_A-filtered.csv": "45667ed3a38d8bd61aa6444ca497643d3b942c9e7547b21ff22ec9b58fe5c69d",  # noqa: E501
    "reflectance_B-filtered.csv": "7397d26d9b7755eb33504c69d880efb634d5ef2973e7f2cd43cabc68358f2361",  # noqa: E501
    "transmittance_B-filtered.csv": "e87fe14012574d34abd30d7ef135fcc939057b24a8077d2b6b6acf8e302caf74",  # noqa: E501
}

SIDES = ("A", "B")
QUANTITIES = (Quantity.REFLECTANCE, Quantity.TRANSMITTANCE)

# A spectrum whose median is outside these is not on the fraction scale.
_PLAUSIBLE_MEDIAN = (-0.2, 1.5)

# Measurements of these species on these dates used different needle carriers (README).
_CARRIER_SPECIES = ("PICABI", "PINSYL")
_CARRIER_DATES = (dt.date(2016, 7, 22), dt.date(2016, 8, 1))


@dataclass(frozen=True)
class Species:
    """One species code of the dataset.

    Attributes:
        scientific_name: Binomial (or variety) name without authority.
        authority: Author citation as the README gives it.
        common_name: English name.
        leaf_type: ``broadleaf`` or ``needle``.
    """

    scientific_name: str
    authority: str
    common_name: str
    leaf_type: str


def _sp(name: str, authority: str, common: str, leaf_type: str = "broadleaf") -> Species:
    """Build a :class:`Species`.

    Args:
        name: Scientific name.
        authority: Author citation.
        common: English name.
        leaf_type: ``broadleaf`` or ``needle``.

    Returns:
        The species.
    """
    return Species(name, authority, common, leaf_type)


#: The species codes, transcribed from the README.
SPECIES: dict[str, Species] = {
    "ABIBAL": _sp("Abies balsamea", "(L.) Mill.", "balsam fir", "needle"),
    "ABISIB": _sp("Abies sibirica", "Ledeb.", "Siberian fir", "needle"),
    "ACEPLA": _sp("Acer platanoides", "L.", "Norway maple"),
    "ALNGLU": _sp("Alnus glutinosa", "(L.) Gaertn.", "black alder"),
    "ALNINC": _sp("Alnus incana", "(L.) Moench", "grey alder"),
    "BETPAP": _sp("Betula papyrifera", "Marshall", "paper birch"),
    "BETPEN": _sp("Betula pendula", "Roth", "silver birch"),
    "LARGME": _sp("Larix gmelinii", "(Rupr.) Kuzen.", "Dahurian larch", "needle"),
    "LARLAR": _sp("Larix laricina", "(Du Roi) K. Koch", "tamarack", "needle"),
    "LARSIB": _sp("Larix sibirica", "Ledeb.", "Siberian larch", "needle"),
    "PICABI": _sp("Picea abies", "(L.) H. Karst", "Norway spruce", "needle"),
    "PICGLA": _sp("Picea glauca", "(Moench) Voss", "white spruce", "needle"),
    "PICGLAA": _sp("Picea glauca var. albertiana", "(S. Br.) Sarg.", "white spruce", "needle"),
    "PICMAR": _sp("Picea mariana", "(Mill.) Britton, Sterns & Poggenb.", "black spruce", "needle"),
    "PINBAN": _sp("Pinus banksiana", "Lamb.", "jack pine", "needle"),
    "PINCON": _sp("Pinus contorta", "Douglas ex Loudon", "lodgepole pine", "needle"),
    "PINSYL": _sp("Pinus sylvestris", "L.", "Scots pine", "needle"),
    "POPBAL": _sp("Populus balsamifera", "L.", "balsam poplar"),
    "POPTRE": _sp("Populus tremula", "L.", "European aspen"),
    "POPTRELS": _sp("Populus tremuloides", "Michx.", "trembling aspen"),
    "PRUPAD": _sp("Prunus padus", "L.", "European bird cherry"),
    "PSEMEN": _sp("Pseudotsuga menziesii", "(Mirb.) Franco", "Douglas fir", "needle"),
    "QUEROB": _sp("Quercus robur", "L.", "common oak"),
    "SALCAP": _sp("Salix caprea", "L.", "goat willow"),
    "SORAUC": _sp("Sorbus aucuparia", "L.", "rowan"),
    "TILCOR": _sp("Tilia cordata", "Mill.", "small-leaved linden"),
}

#: Species measured on side A only.
SPRUCE_CODES = frozenset({"PICABI", "PICGLA", "PICGLAA", "PICMAR"})

COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="Leaf and needle spectra for 25 boreal tree species (Hovi and Rautiainen)",
    description=(
        "Paired laboratory reflectance and transmittance (350 to 2500 nm, 1 nm step, "
        "integrating spheres) of leaves and needles of 25 boreal tree species from southern "
        "Finland, May to October 2016, with canopy position, needle age and both sides of the "
        "sample. Needle spectra are corrected by the authors for the gaps between needles."
    ),
    version="1",
    url="https://data.mendeley.com/datasets/nvgjcn5nsx/1",
    doi=DATASET_DOI,
    publisher="Mendeley Data (Aalto University)",
    license=LICENSE,
    citation=(
        "Hovi, A. and Rautiainen, M. (2022). Leaf and needle spectra for 25 boreal tree "
        f"species. Mendeley Data, V1. https://doi.org/{DATASET_DOI}; Hovi, A., Raitio, P. and "
        "Rautiainen, M. (2017). A spectral analysis of 25 boreal tree species. Silva Fennica, "
        f"51(4), 7753. https://doi.org/{ARTICLE_DOI}"
    ),
    inclusion=Inclusion.SUBSET,
    inclusion_notes=(
        "Every sample's Savitzky-Golay filtered reflectance and transmittance. The unfiltered "
        "versions of the same measurements are left out, as are the all-empty side B rows of "
        "spruce."
    ),
    keywords=["leaf", "needle", "boreal forest", "conifer", "broadleaf", "transmittance"],
)


class HoviFormatError(ValueError):
    """A file does not have the layout or content this loader was written for."""


@dataclass(frozen=True)
class SampleRow:
    """One row of ``sample_list.csv``.

    Attributes:
        row: 1-based data row number (also the row of the spectrum files).
        date: Measurement date.
        code: Species code.
        tree: Tree number within the species.
        canopy: ``TOP`` or ``BOTTOM``.
        cohort: ``c0`` (current year) or ``c1`` (one year old).
        number: Sample number within tree, position and cohort.
    """

    row: int
    date: dt.date
    code: str
    tree: int
    canopy: str
    cohort: str
    number: int

    @property
    def key(self) -> str:
        """Identifier of the physical sample, unique within the dataset."""
        return (
            f"{self.code}_{self.date.isoformat()}_t{self.tree}_{self.canopy}_"
            f"{self.cohort}_s{self.number}"
        )


def _parse_date(text: str) -> dt.date:
    """Parse a ``16-May-2016`` date without depending on the locale.

    Args:
        text: The date as written.

    Returns:
        The date.

    Raises:
        ValueError: If the text is not such a date.
    """
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    day, month, year = text.split("-")
    return dt.date(int(year), months.index(month) + 1, int(day))


def read_sample_list(path: Path) -> list[SampleRow]:
    """Read ``sample_list.csv``.

    Args:
        path: The file.

    Returns:
        The samples in file order.

    Raises:
        HoviFormatError: If the header, a value or a species code is not as documented, or two
            rows describe the same sample.
    """
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.reader(f) if r]
    if not rows or rows[0] != SAMPLE_HEADER:
        raise HoviFormatError(f"{path.name}: header must be {','.join(SAMPLE_HEADER)}")
    samples: list[SampleRow] = []
    for n, row in enumerate(rows[1:], start=1):
        try:
            date, code, tree, canopy, cohort, number = row
            sample = SampleRow(n, _parse_date(date), code, int(tree), canopy, cohort, int(number))
        except ValueError as exc:
            raise HoviFormatError(f"{path.name}: row {n} is malformed: {row!r}") from exc
        if code not in SPECIES:
            raise HoviFormatError(f"{path.name}: row {n} has unknown species code {code!r}")
        if canopy not in ("TOP", "BOTTOM") or cohort not in ("c0", "c1"):
            raise HoviFormatError(f"{path.name}: row {n} must use TOP/BOTTOM and c0/c1: {row!r}")
        samples.append(sample)
    if len({s.key for s in samples}) != len(samples):
        raise HoviFormatError(f"{path.name}: two rows describe the same sample")
    return samples


def spectrum_file(quantity: Quantity, side: str) -> str:
    """Return the file name of one quantity and side.

    Args:
        quantity: Reflectance or transmittance.
        side: ``A`` or ``B``.

    Returns:
        E.g. ``reflectance_A-filtered.csv``.
    """
    return f"{quantity.value}_{side}-filtered.csv"


def _read_rows(handle: TextIO, name: str) -> Iterator[list[float]]:
    """Check the header of a spectrum file and yield its rows as floats.

    Args:
        handle: The open file.
        name: File name, for error messages.

    Yields:
        One list of 2151 values (NaN allowed) per data row.

    Raises:
        HoviFormatError: If the header is not ``wl350 .. wl2500`` or a row is not 2151 numbers.
    """
    if handle.readline().strip().split(",") != SPECTRUM_HEADER:
        raise HoviFormatError(f"{name}: header must be wl350,...,wl2500")
    for n, line in enumerate((ln for ln in handle if ln.strip()), start=1):
        try:
            values = [float(x) for x in line.split(",")]
        except ValueError as exc:
            raise HoviFormatError(f"{name}: row {n} is not numeric") from exc
        if len(values) != len(SPECTRUM_HEADER):
            raise HoviFormatError(
                f"{name}: row {n} has {len(values)} values, expected {len(SPECTRUM_HEADER)}"
            )
        yield values


def _check_values(sample: SampleRow, name: str, values: list[float]) -> None:
    """Check that a spectrum is present and on the fraction scale.

    Args:
        sample: The sample.
        name: File name, for error messages.
        values: Masked values.

    Raises:
        HoviFormatError: If no value is finite or the median is not a plausible fraction.
    """
    valid = sorted(v for v in values if not math.isnan(v))
    if not valid:
        raise HoviFormatError(f"{name}: row {sample.row} ({sample.key}) has no value")
    median = valid[len(valid) // 2]
    if not _PLAUSIBLE_MEDIAN[0] <= median <= _PLAUSIBLE_MEDIAN[1]:
        raise HoviFormatError(f"{name}: row {sample.row} is not a fraction (median {median:g})")


def _side_anatomy(code: str, side: str) -> str:
    """Return what side A or B is anatomically.

    Args:
        code: Species code.
        side: ``A`` or ``B``.

    Returns:
        ``adaxial``, ``abaxial``, ``not_defined`` (spruce) or ``unreliable`` (tamarack).
    """
    if code in SPRUCE_CODES:
        return "not_defined"
    if code == "LARLAR":
        return "unreliable"
    return "adaxial" if side == "A" else "abaxial"


def quality_notes(sample: SampleRow) -> list[str]:
    """Return the dataset's cautions that apply to one sample.

    Args:
        sample: The sample.

    Returns:
        Zero or more sentences.
    """
    notes: list[str] = []
    first, last = _CARRIER_DATES
    if sample.code in _CARRIER_SPECIES and first <= sample.date <= last:
        notes.append(
            "Measured 22 July to 1 August 2016 with slightly different needle carriers; the "
            "authors advise caution when comparing with other samples."
        )
    if sample.code == "PICGLAA":
        notes.append("Long-needled form, Picea glauca var. albertiana (one tree).")
    if sample.code in SPRUCE_CODES:
        notes.append(
            "Spruce needles have no clearly defined sides; only one side (marked A) was measured."
        )
    if sample.code == "LARLAR":
        notes.append("Sides A and B could not be reliably told apart for Larix laricina.")
    return notes


def _local_key(sample: SampleRow, side: str, quantity: Quantity) -> str:
    """Return the key of one spectrum.

    Args:
        sample: The sample.
        side: ``A`` or ``B``.
        quantity: Reflectance or transmittance.

    Returns:
        The key ``spectrum_id`` turns into the local id.
    """
    return f"{sample.key}_{side}_{quantity.value}"


def build_record(
    sample: SampleRow, side: str, quantity: Quantity, values: list[float]
) -> SpectrumRecord:
    """Build the record of one quantity of one side of one sample.

    Args:
        sample: The sample.
        side: ``A`` or ``B``.
        quantity: Reflectance or transmittance.
        values: The 2151 filtered fractions, NaN where the source has none.

    Returns:
        The ``SpectrumRecord``.
    """
    species = SPECIES[sample.code]
    needle = species.leaf_type == "needle"
    organ = "needle" if needle else "leaf"
    partner = QUANTITIES[1 - QUANTITIES.index(quantity)]
    anatomy = _side_anatomy(sample.code, side)
    extra: dict[str, object] = {
        "species_code": sample.code,
        "species_scientific_name": species.scientific_name,
        "species_authority": species.authority,
        "species_common_name": species.common_name,
        "leaf_type": species.leaf_type,
        "tree_number": sample.tree,
        "canopy_position": sample.canopy.lower(),
        "age_cohort": sample.cohort,
        "sample_number": sample.number,
        "side": side,
        "side_anatomy": anatomy,
        "paired_spectrum_id": spectrum_id(COLLECTION_ID, _local_key(sample, side, partner)),
        "source_file": spectrum_file(quantity, side),
        "source_row": sample.row,
        "source_reflectance_divisor": 1,
        "value_filtering": (
            "Savitzky-Golay, second order, 15 nm window to 1000 nm and 39 nm above; envelope "
            f"fitting above {2300 if needle else 2100} nm (applied by the authors)"
        ),
        "geometry_evidence": (
            "Dataset README and doi:10.14214/sf.7753 state directional-hemispherical values "
            "measured with an integrating sphere"
        ),
    }
    if needle:
        extra["gap_fraction_correction"] = "Mesarch et al. (1999), applied by the authors"
    negative = sum(1 for v in values if v < 0)
    if negative:
        extra["negative_value_band_count"] = negative
    notes = quality_notes(sample)
    if notes:
        extra["quality_notes"] = notes

    position = "top" if sample.canopy == "TOP" else "bottom"
    age = "current-year" if sample.cohort == "c0" else "one-year-old"
    name = (
        f"{species.scientific_name} {organ} {quantity.value}, side {side}, "
        f"{sample.date.isoformat()}, tree {sample.tree}, {position} of canopy, {age}, "
        f"sample {sample.number}"
    )
    sphere = (
        "ASD RTS-3ZC integrating sphere"
        if needle
        else "Ocean Optics SpectroClip-TR double integrating sphere"
    )
    processing = ["interpolated", "smoothed"] + (["gap_fraction_corrected"] if needle else [])
    return SpectrumRecord(
        id=spectrum_id(COLLECTION_ID, _local_key(sample, side, quantity)),
        collection=COLLECTION_ID,
        original_id=f"{sample.key}_{side}_{quantity.value}",
        name=name,
        license=LICENSE,
        material=Material(
            name=f"{species.scientific_name} ({species.common_name}) {organ}",
            category=MaterialCategory.VEGETATION,
            subcategory=organ,
            keywords=[
                species.scientific_name,
                species.common_name,
                organ,
                "conifer" if needle else "broadleaf",
                "boreal",
            ],
        ),
        sample=Sample(
            id=sample.key,
            description=(
                f"{species.scientific_name} {organ}, {age}, from the {position} of the canopy "
                f"of tree {sample.tree}"
            ),
            origin="Helsinki area, southern Finland",
            preparation=(
                "Detached from branches kept watered, cool and dark, within 12 hours of "
                "collection, and measured immediately"
            ),
        ),
        measurement=Measurement(
            quantity=quantity,
            geometry=Geometry.DIRECTIONAL_HEMISPHERICAL,
            instrument=f"ASD FieldSpec 4 Standard-Res spectroradiometer with {sphere}",
            instrument_type="laboratory_spectrometer",
            date=sample.date,
            processing=processing,
            light_source=f"{10 if needle else 20} W halogen lamp",
            venue="laboratory",
            acquisition_method="integrating_sphere",
        ),
        spectral_data=SpectralData(
            wavelength_unit=WavelengthUnit.NANOMETERS,
            wavelengths=list(WAVELENGTHS_NM),
            values=values,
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
    """Extract only the pinned CSVs from the dataset archive, verifying SHA-256.

    Member names are matched exactly and written under fixed names, so no archive path is
    trusted.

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
        for name, expected in PINNED_SHA256.items():
            member = f"{ZIP_FOLDER}{name}"
            try:
                data = archive.read(member)
            except KeyError as exc:
                raise RuntimeError(f"archive has no {member!r}") from exc
            digest = hashlib.sha256(data).hexdigest()
            if digest != expected:
                raise RuntimeError(f"{member}: SHA-256 {digest} differs from the pinned {expected}")
            (target_dir / name).write_bytes(data)


class HoviBorealLeavesLoader(BaseLoader):
    """Loader for the boreal leaf and needle reflectance and transmittance spectra."""

    def __init__(self) -> None:
        """Initialise the loader."""
        self._fatal_errors = 0

    @property
    def fatal_error_count(self) -> int:
        """Number of files or rows rejected, leaving the collection incomplete."""
        return self._fatal_errors

    def source_name(self) -> str:
        """Return the collection id."""
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the footer ``collection`` object."""
        return COLLECTION

    def download(self, target_dir: Path) -> Path:
        """Download the dataset archive and keep the five CSVs the loader reads.

        The "download all" archive (about 31 MB) is streamed to a temporary file, the files are
        extracted and verified by SHA-256, and the archive is deleted.

        Args:
            target_dir: Directory to write the CSVs to.

        Returns:
            ``target_dir``.

        Raises:
            RuntimeError: On a network error or a failed check.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        if all(
            (target_dir / name).is_file() and _sha256(target_dir / name) == digest
            for name, digest in PINNED_SHA256.items()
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
        """Yield reflectance and transmittance of every measured side of every sample.

        The all-NaN side B rows of spruce are skipped, as documented. Anything else unexpected
        (a missing or malformed file, a row count that differs from the sample list, a missing
        spectrum, or data for a spruce side B) is logged and counted in
        :attr:`fatal_error_count`.

        Args:
            source_dir: Directory holding ``sample_list.csv`` and the ``*-filtered.csv`` files.

        Yields:
            The records, in sample order, side A before B, reflectance before transmittance.
        """
        self._fatal_errors = 0
        names = {(s, q): spectrum_file(q, s) for s in SIDES for q in QUANTITIES}
        missing = [n for n in (SAMPLE_LIST, *names.values()) if not (source_dir / n).is_file()]
        if missing:
            logger.error("%s: not found in %s: %s", COLLECTION_ID, source_dir, missing)
            self._fatal_errors += len(missing)
            return
        handles: list[TextIO] = []
        try:
            samples = read_sample_list(source_dir / SAMPLE_LIST)
            readers: dict[tuple[str, Quantity], Iterator[list[float]]] = {}
            for key, name in names.items():
                handles.append((source_dir / name).open(encoding="utf-8-sig"))
                readers[key] = _read_rows(handles[-1], name)
            for sample in samples:
                for side in SIDES:
                    yield from self._side_records(sample, side, readers, names)
            for key, reader in readers.items():
                if next(reader, None) is not None:
                    raise HoviFormatError(f"{names[key]}: more rows than {SAMPLE_LIST}")
        except (HoviFormatError, UnicodeDecodeError) as exc:
            logger.error("%s: %s", COLLECTION_ID, exc)
            self._fatal_errors += 1
        finally:
            for handle in handles:
                handle.close()

    def _side_records(
        self,
        sample: SampleRow,
        side: str,
        readers: dict[tuple[str, Quantity], Iterator[list[float]]],
        names: dict[tuple[str, Quantity], str],
    ) -> Iterator[SpectrumRecord]:
        """Yield the pair of records of one side of one sample.

        Args:
            sample: The sample.
            side: ``A`` or ``B``.
            readers: Row iterators of the spectrum files, advanced by one row each.
            names: File names, for error messages.

        Yields:
            Reflectance then transmittance, or nothing for the unmeasured side of spruce.

        Raises:
            HoviFormatError: If a file ends early.
        """
        rows: dict[Quantity, list[float]] = {}
        for quantity in QUANTITIES:
            row = next(readers[side, quantity], None)
            if row is None:
                raise HoviFormatError(f"{names[side, quantity]}: fewer rows than {SAMPLE_LIST}")
            rows[quantity] = mask_invalid_values(row)
        if side == "B" and sample.code in SPRUCE_CODES:
            if any(not math.isnan(v) for values in rows.values() for v in values):
                logger.error(
                    "%s: row %d is spruce but has side B values", COLLECTION_ID, sample.row
                )
                self._fatal_errors += 1
            return
        try:
            for quantity in QUANTITIES:
                _check_values(sample, names[side, quantity], rows[quantity])
        except HoviFormatError as exc:
            # Both halves of the pair are dropped, so no record names a missing partner.
            logger.error("%s: %s", COLLECTION_ID, exc)
            self._fatal_errors += 1
            return
        for quantity in QUANTITIES:
            yield build_record(sample, side, quantity, rows[quantity])
