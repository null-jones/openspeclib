"""Loader for paint spectra from the RGL-EPFL Material Database.

Source: Dupuy, J. and Jakob, W. (2018), *An Adaptive Parameterization for Efficient
Material Acquisition and Rendering*, ACM Transactions on Graphics 37(6) (Proceedings
of SIGGRAPH Asia 2018), doi:10.1145/3272127.3275059. The database is published by the
Realistic Graphics Lab (RGL), EPFL, at https://rgl.epfl.ch/materials; its FAQ
(https://rgl.epfl.ch/pages/lab/material-database) states: "Unless otherwise noted, all
material data is licensed under the Creative Commons Zero (CC0) license." The materials
page marks each material with the CC0 badge and notes no exception for the ones used
here. The data are used as published.

What the source holds
---------------------
Each of the 62 materials is a spectral BRDF, 360 to 1000 nm at about 3.3 nm
(195 wavelengths in the paints used here), measured with a gonio-photometer and a
spectrometer and stored as ``{name}_spec.bsdf`` (an RGB version ``{name}_rgb.bsdf`` and a
raw ``.pickle`` are also offered; this loader reads only the spectral ``.bsdf``).
OpenSpecLib stores spectra, not BRDFs, so each paint is stored as its
**directional-hemispherical reflectance**, computed by integrating the measured BRDF
over the outgoing hemisphere (see :mod:`openspeclib.loaders.rgl_epfl_bsdf` for the
equation, the method and its verified error).

What a record is
----------------
One record per (paint, incidence angle): ``theta_i`` = 0 degrees (normal incidence; a
stored slice of every file) and 45 degrees (between two stored slices, which the file's
own evaluation model interpolates linearly; ``extra.incidence_interpolated`` says so).
The spectrum keeps the file's full wavelength axis; nothing is resampled, smoothed or
masked.

Quantity and geometry (spec section 4.2)
----------------------------------------
``quantity`` = ``reflectance``. A BRDF integrated against ``cos(theta_o)`` over the
whole outgoing hemisphere for a single incident direction is the directional-
hemispherical reflectance (Schaepman-Strub et al. 2006, the "black-sky albedo"
quantity), which is also what an integrating sphere measures and what OpenSpecLib calls
``directional_hemispherical``. The evidence is the integral itself, not a label in the
source. The processing flag ``integrated_from_brdf`` records that the values were
computed from a BRDF (a free-text flag; the spec lets producers use flags beyond its
defined list). The spectra are not flagged ``simulated``: they are computed from
measurements, not modelled.

Paint selection (collection ``inclusion`` = ``subset``)
-------------------------------------------------------
The database's isotropic materials whose own description says paint: three car paints,
four wall-paint swatches, a ceiling paint and four paints from the props of
"Solo: A Star Wars Story". The rest (felt, paper, cardboard, a leaf, a reflectance
standard, vinyl wrapping films, metal sheets, foils, silk, a butterfly wing) are not
paints or coatings and are left out; the anisotropic materials are left out because the
integration supports only isotropic files.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import http.client
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from openspeclib.loaders.base import BaseLoader, mask_invalid_values, spectrum_id
from openspeclib.loaders.rgl_epfl_bsdf import (
    BsdfError,
    directional_hemispherical_reflectance,
    read_bsdf,
)
from openspeclib.models import (
    CollectionInfo,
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

COLLECTION_ID = "rgl_epfl"
PAPER_DOI = "10.1145/3272127.3275059"
LICENSE = "CC0-1.0"
PROCESSING_FLAG = "integrated_from_brdf"
INCIDENCE_ANGLES_DEG: tuple[float, ...] = (0.0, 45.0)
MEDIA_URL = "https://d38rqfq1h7iukm.cloudfront.net/media/materials"

CITATION = (
    "Dupuy, J. and Jakob, W.: An Adaptive Parameterization for Efficient Material "
    "Acquisition and Rendering, ACM Transactions on Graphics, 37(6), Proceedings of "
    f"SIGGRAPH Asia 2018, https://doi.org/{PAPER_DOI}, 2018. Data: RGL-EPFL Material "
    "Database, Realistic Graphics Lab, EPFL, https://rgl.epfl.ch/materials (CC0 1.0)."
)

QUALITY_NOTE = (
    "Computed from the measured BRDF; nothing was smoothed or masked. The source's "
    "measurement is noisier below about 400 nm and above about 750 nm than between 430 "
    "and 700 nm (band-to-band roughness is larger there in all 12 paints, mostly several "
    "times), so check those bands before using them."
)


@dataclass(frozen=True)
class Paint:
    """One paint of the database.

    Attributes:
        name: The database's material name (its identifier and file stem).
        title: Short English name for the record's material.
        description: The database's own description, verbatim (HTML entities decoded).
        subcategory: ``car paint``, ``wall paint``, ``ceiling paint`` or ``prop paint``.
        measured: Start date of the measurement, from the material's page.
        size: Size in bytes of ``{name}_spec.bsdf`` as downloaded.
        sha256: SHA-256 of that file.
        same_sample_as: Name of another entry that is the same physical sample.
    """

    name: str
    title: str
    description: str
    subcategory: str
    measured: _dt.date
    size: int
    sha256: str
    same_sample_as: str | None = None

    @property
    def filename(self) -> str:
        """Return the spectral BSDF file name."""
        return f"{self.name}_spec.bsdf"

    @property
    def url(self) -> str:
        """Return the file's download URL."""
        return f"{MEDIA_URL}/{self.name}/{self.filename}"


# Names, descriptions and dates are from https://rgl.epfl.ch/materials (the material
# list the page embeds); every entry there is tagged "isotropic". Sizes and digests are
# those of the files downloaded when this loader was written.
PAINTS: tuple[Paint, ...] = (
    Paint(
        "irid_flake_paint1",
        "Iridescent flake car paint",
        'Iridescent flake car paint ("Dupli-color flip flop ultra") on top of aluminium with '
        "black primer",
        "car paint",
        _dt.date(2018, 5, 20),
        6951272,
        "57d25024fd3f58c99cd8510c86de1ddc910b1aa15537ff982398db1d6b1f36e7",
    ),
    Paint(
        "irid_flake_paint1_fine",
        "Iridescent flake car paint (finer outgoing resolution)",
        'Iridescent flake car paint ("Dupli-color flip flop ultra") on top of aluminium with '
        "black primer",
        "car paint",
        _dt.date(2018, 5, 20),
        14980712,
        "9f15d709cf1098db98c45933427daadfef94d9735e245b2142ec44727fab194e",
        same_sample_as="irid_flake_paint1",
    ),
    Paint(
        "irid_flake_paint2",
        "Iridescent flake car paint",
        "Iridescent car paint with flakes",
        "car paint",
        _dt.date(2018, 5, 24),
        6951208,
        "6a581962799bd23e1ebcb16c9d5e38a93f2d7e71bfc28c9d407f0ee7bf33d4e5",
    ),
    Paint(
        "colodur_azure_4e",
        "Wall paint, Azure 4E",
        "Coop Colodur wall paint sample swatch (Azure 4E)",
        "wall paint",
        _dt.date(2019, 1, 24),
        6951224,
        "d8ca82925eda09f9798c66b6380b3dcdca3e622bf48c8fa553196da155f544bb",
    ),
    Paint(
        "colodur_connemara_4c",
        "Wall paint, Connemara 4C",
        "Coop Colodur wall paint sample swatch (Connemara 4C)",
        "wall paint",
        _dt.date(2019, 1, 23),
        6951232,
        "784216c5cbb5ad5d042426fa1deefd31ea5778976ecefdb42a98ba7b03e5cd12",
    ),
    Paint(
        "colodur_kalahari_2a",
        "Wall paint, Kalahari 2A",
        "Coop Colodur wall paint sample swatch (Kalahari 2A)",
        "wall paint",
        _dt.date(2019, 1, 22),
        6951232,
        "baa9adc41745960c58002affe402eeabea91fead3e64f58c1a966caa80995154",
    ),
    Paint(
        "colodur_napoli_4f",
        "Wall paint, Napoli 4F",
        "Coop Colodur wall paint sample swatch (Napoli 4F)",
        "wall paint",
        _dt.date(2018, 12, 11),
        6951232,
        "f2b62135ea838c6c8e26720b14d3456489b81e37c2781675fdc185ac90ec87dc",
    ),
    Paint(
        "laika_ceiling_paint_18_gray",
        "Ceiling paint, 18 % gray",
        "Waterborne ceiling paint, ultra flat, custom color match to Kodak 18% gray card. "
        "Provided by LAIKA.",
        "ceiling paint",
        _dt.date(2018, 10, 18),
        6951280,
        "fc9b2fc0bb609ed7c1bb073f210ff0df8e8ec2811844107b633b214e1a23395f",
    ),
    Paint(
        "ilm_l3_37_dark_green",
        "Prop paint, dark green",
        'Dark green paint from L3-37 robot (from "Solo: A Star Wars Story", provided by ILM)',
        "prop paint",
        _dt.date(2018, 5, 29),
        6951264,
        "113f7e8b5ec3c164cdd9283a7b60473cfa185dec4dc64e2ca5d1236b40d83a52",
    ),
    Paint(
        "ilm_l3_37_matte",
        "Prop paint, matte",
        'Matte paint from L3-37 robot (from "Solo: A Star Wars Story", provided by ILM), '
        "top right swatch on sample",
        "prop paint",
        _dt.date(2018, 6, 1),
        6951288,
        "d0b9343e38c2b1e12b3827e14fc188319e493eeb08bf347d6b1a9d734f3a0373",
    ),
    Paint(
        "ilm_l3_37_metallic",
        "Prop paint, metallic",
        'Metallic paint from L3-37 robot (from "Solo: A Star Wars Story", provided by ILM), '
        "bottom right swatch",
        "prop paint",
        _dt.date(2018, 6, 1),
        6951280,
        "b07911afbede810e27d75824084c30135f4687ae6628a4a6b0b0eafd46aba4b7",
    ),
    Paint(
        "ilm_solo_millennium_falcon",
        "Prop paint, Millennium Falcon",
        'Millennium Falcon paint sample (from "Solo: A Star Wars Story", provided by ILM)',
        "prop paint",
        _dt.date(2018, 5, 24),
        6951256,
        "d5b4c4fd93c2cae44595042b1c6bd61cc223c507852a15577183634cd46cb1fe",
    ),
)

INCLUSION_NOTES = (
    "A subset of the RGL-EPFL Material Database (62 spectral BRDFs): the 12 isotropic "
    "materials whose own description says paint: three iridescent-flake car paints "
    "(irid_flake_paint1, irid_flake_paint1_fine, a finer-resolution scan of the same "
    "sample, and irid_flake_paint2), four Coop Colodur wall-paint swatches "
    "(colodur_azure_4e, colodur_connemara_4c, colodur_kalahari_2a, colodur_napoli_4f), "
    "a LAIKA ceiling paint colour-matched to a Kodak 18 % gray card "
    "(laika_ceiling_paint_18_gray) and four paints from the props of 'Solo: A Star Wars "
    "Story' provided by ILM (ilm_l3_37_dark_green, ilm_l3_37_matte, ilm_l3_37_metallic, "
    "ilm_solo_millennium_falcon). Left out: felt, paper, cardboard, a leaf and a "
    "reflectance standard (not coatings); TeckWrap vinyl wrapping films (plastic films, "
    "not paints); one film prop whose description does not say paint (the m68 speeder "
    "material); and every anisotropic material (metal sheets, foils, silk, fabric and "
    "neoprene props, a butterfly wing, brushed steel), because the hemispherical "
    "integration supports only isotropic BRDFs. Each paint is stored as its "
    "directional-hemispherical reflectance at 0 and 45 degrees incidence, integrated "
    "from the measured BRDF over the outgoing hemisphere (processing flag "
    "integrated_from_brdf), on the file's own 195-band, 359-1002 nm axis."
)

RGL_EPFL_COLLECTION = CollectionInfo(
    id=COLLECTION_ID,
    title="RGL-EPFL Material Database (paints)",
    description=(
        "Directional-hemispherical reflectance of 12 paints (car, wall, ceiling and film-prop "
        "paints), computed by integrating the spectral BRDFs of the RGL-EPFL Material "
        "Database (Dupuy and Jakob 2018; gonio-photometer and spectrometer, 360-1000 nm) "
        "over the outgoing hemisphere at 0 and 45 degrees incidence."
    ),
    version="2018",
    url="https://rgl.epfl.ch/materials",
    doi=PAPER_DOI,
    publisher="Realistic Graphics Lab, EPFL",
    license=LICENSE,
    license_note=(
        "The database's FAQ states: 'Unless otherwise noted, all material data is licensed "
        "under the Creative Commons Zero (CC0) license.' The DOI is that of the paper."
    ),
    citation=CITATION,
    inclusion=Inclusion.SUBSET,
    inclusion_notes=INCLUSION_NOTES,
    keywords=["paint", "car paint", "coating", "BRDF", "hemispherical reflectance"],
)


@dataclass
class _Stats:
    """Counters for one ``load`` run."""

    files: int = 0
    records: int = 0
    rejected: list[str] = field(default_factory=list)


class RglEpflLoader(BaseLoader):
    """Loader for the paints of the RGL-EPFL Material Database."""

    def __init__(
        self,
        paints: Mapping[str, Paint] | None = None,
        *,
        verify_checksums: bool = True,
        n_u: int = 512,
        n_v: int = 1024,
    ) -> None:
        """Create the loader.

        Args:
            paints: Paint table by name (default: the shipped :data:`PAINTS`); tests pass
                their own for synthetic files.
            verify_checksums: Reject a file whose SHA-256 differs from the table's. Tests
                with synthetic files turn this off.
            n_u: Integration grid points along the polar half-vector axis.
            n_v: Integration grid points along the azimuthal half-vector axis.
        """
        self._paints = dict(paints) if paints is not None else {p.name: p for p in PAINTS}
        self._verify = verify_checksums
        self._n_u = n_u
        self._n_v = n_v
        self._stats = _Stats()

    @property
    def fatal_error_count(self) -> int:
        """Return the number of paint files that were missing or rejected."""
        return len(self._stats.rejected)

    def source_name(self) -> str:
        """Return the collection id."""
        return COLLECTION_ID

    def collection_info(self) -> CollectionInfo:
        """Return the footer ``collection`` object."""
        return RGL_EPFL_COLLECTION

    def download(self, target_dir: Path) -> Path:
        """Download the paints' spectral ``.bsdf`` files into ``target_dir``.

        Only ``*_spec.bsdf`` files of the selected paints are fetched (never the raw
        ``.pickle`` files, which would execute code when unpickled). Every file is
        checked against the size and SHA-256 recorded in :data:`PAINTS`.

        Args:
            target_dir: Directory to download into.

        Returns:
            ``target_dir``.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        for paint in self._paints.values():
            download_file(paint, target_dir / paint.filename)
        return target_dir

    def load(self, source_dir: Path) -> Iterator[SpectrumRecord]:
        """Integrate each paint's BRDF and yield one record per incidence angle.

        Args:
            source_dir: Directory holding the ``*_spec.bsdf`` files (or a ``rgl_epfl/``
                subdirectory that does).

        Yields:
            A ``SpectrumRecord`` per paint and incidence angle.

        Raises:
            FileNotFoundError: If none of the selected paints' files is present.
        """
        base = source_dir / COLLECTION_ID if (source_dir / COLLECTION_ID).is_dir() else source_dir
        self._stats = _Stats()
        present = [p for p in self._paints.values() if (base / p.filename).is_file()]
        if not present:
            raise FileNotFoundError(
                f"No RGL-EPFL paint files found in {base}. Run `openspeclib download --source "
                f"rgl_epfl --target {base}` or fetch the *_spec.bsdf files from "
                "https://rgl.epfl.ch/materials."
            )
        for paint in self._paints.values():
            path = base / paint.filename
            if not path.is_file():
                logger.error("%s: file not found in %s", paint.filename, base)
                self._stats.rejected.append(paint.filename)
                continue
            try:
                records = list(self._records_for(paint, path))
            except (BsdfError, OSError) as exc:
                logger.error("%s: rejected: %s", paint.filename, exc)
                self._stats.rejected.append(paint.filename)
                continue
            self._stats.files += 1
            yield from records

    def _records_for(self, paint: Paint, path: Path) -> Iterator[SpectrumRecord]:
        """Read one file and build its records.

        Args:
            paint: The paint's table entry.
            path: Its ``.bsdf`` file.

        Yields:
            One record per incidence angle.

        Raises:
            BsdfError: If the file does not match the table's digest or cannot be read.
        """
        digest = _sha256(path)
        if self._verify and digest != paint.sha256:
            raise BsdfError(
                f"{path.name}: SHA-256 {digest} differs from the {paint.sha256} this loader "
                "was written for; the file is a different version, so its metadata may not apply"
            )
        bsdf = read_bsdf(path)
        wavelengths = bsdf.wavelengths_nm.tolist()
        grid_deg = np.degrees(bsdf.theta_i_rad)
        for angle in INCIDENCE_ANGLES_DEG:
            result = directional_hemispherical_reflectance(
                bsdf, angle, n_u=self._n_u, n_v=self._n_v
            )
            values = mask_invalid_values(result.values.astype(np.float32).tolist())
            on_grid = bool(np.any(np.isclose(grid_deg, angle, atol=1e-3)))
            below = grid_deg[grid_deg <= angle + 1e-9]
            above = grid_deg[grid_deg >= angle - 1e-9]
            extra: dict[str, Any] = {
                "material_name": paint.name,
                "isotropic": True,
                "incidence_angle_deg": angle,
                "incidence_interpolated": not on_grid,
                "incidence_grid_deg": [round(float(a), 3) for a in grid_deg],
                "incidence_slices_used_deg": (
                    [round(float(below[-1]), 3), round(float(above[0]), 3)]
                    if below.size and above.size
                    else []
                ),
                # a BRDF integrated over solid angle is already a fraction: not rescaled
                "source_reflectance_divisor": 1,
                "source_file": path.name,
                "source_file_sha256": digest,
                "integration": {
                    "method": "midpoint rule over the half-vector unit square (u, v)",
                    "grid": [result.n_u, result.n_v],
                    "max_abs_difference_vs_half_grid": result.max_abs_difference,
                },
                "source_description": _clean_text(bsdf.description),
                "source_geometry_term": "BRDF (integrated over the outgoing hemisphere)",
            }
            if paint.same_sample_as:
                extra["same_sample_as"] = paint.same_sample_as
            original_id = paint.name
            local = f"{paint.name}_{angle:g}deg"
            yield SpectrumRecord(
                id=spectrum_id(COLLECTION_ID, local),
                collection=COLLECTION_ID,
                original_id=original_id,
                name=f"{paint.title}, {angle:g}° incidence",
                license=LICENSE,
                material=Material(
                    name=paint.title,
                    category=MaterialCategory.MAN_MADE,
                    subcategory=paint.subcategory,
                    keywords=["paint", "coating", paint.subcategory],
                ),
                sample=Sample(id=paint.name, description=paint.description),
                measurement=Measurement(
                    quantity=Quantity.REFLECTANCE,
                    geometry=Geometry.DIRECTIONAL_HEMISPHERICAL,
                    instrument="Gonio-photometer with spectrometer (Dupuy and Jakob 2018)",
                    instrument_type="goniometer",
                    laboratory="Realistic Graphics Lab, EPFL",
                    date=paint.measured,
                    processing=[PROCESSING_FLAG],
                    venue="laboratory",
                    acquisition_method="gonio-photometric BRDF scan",
                ),
                spectral_data=SpectralData(
                    wavelength_unit=WavelengthUnit.NANOMETERS,
                    wavelengths=wavelengths,
                    values=values,
                ),
                quality=Quality(notes=QUALITY_NOTE),
                extra=extra,
            )


def _clean_text(text: str, limit: int = 300) -> str:
    """Make free text from a file safe to store: printable characters only, bounded length.

    Args:
        text: Text read from an untrusted file.
        limit: Maximum length kept.

    Returns:
        The text with control characters replaced by spaces, trimmed and truncated.
    """
    return "".join(c if c.isprintable() else " " for c in text).strip()[:limit]


def _sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file.

    Args:
        path: The file.

    Returns:
        The digest.
    """
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(paint: Paint, dest: Path, *, timeout: float = 120.0) -> None:
    """Download one ``.bsdf`` file to ``dest``, verifying its size and SHA-256.

    A complete, matching file is left alone. Otherwise the file goes to ``dest.part`` and is
    renamed only after the check passes; a mismatch deletes the partial file.

    Args:
        paint: The paint whose file to fetch.
        dest: Where to put it.
        timeout: Socket timeout in seconds.

    Raises:
        RuntimeError: On an HTTP or network error, or when the size or digest differs
            from the table.
    """
    if dest.is_file() and dest.stat().st_size == paint.size and _sha256(dest) == paint.sha256:
        logger.info("Already downloaded: %s", dest.name)
        return
    if not re.fullmatch(r"[a-z0-9_]+_spec\.bsdf", paint.filename):
        raise RuntimeError(f"refusing to download unexpected file name {paint.filename!r}")
    part = dest.with_name(dest.name + ".part")
    logger.info("Downloading %s -> %s", paint.url, dest)
    request = urllib.request.Request(paint.url, headers={"User-Agent": "openspeclib"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, open(part, "wb") as f:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
    except urllib.error.HTTPError as exc:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{paint.url}: HTTP {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{paint.url}: {exc.reason}") from exc
    except (OSError, http.client.HTTPException) as exc:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{paint.url}: download failed: {exc}") from exc
    if part.stat().st_size != paint.size or _sha256(part) != paint.sha256:
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"{paint.url}: the downloaded file is not the {paint.size}-byte file with SHA-256 "
            f"{paint.sha256} this loader was written for"
        )
    os.replace(part, dest)
