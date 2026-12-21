"""Tests for the RGL-EPFL Material Database loader (paints).

No network and no real RGL-EPFL data: the BSDF files are synthetic Lambertian BRDFs with a
known albedo per wavelength (see ``rgl_epfl_synth``), so the expected reflectance is the
albedo itself.
"""

import datetime as dt
import hashlib
import io
import math
import re
import urllib.error
from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray
from rgl_epfl_synth import make_bsdf

from openspeclib.loaders import rgl_epfl
from openspeclib.loaders.rgl_epfl import (
    COLLECTION_ID,
    INCIDENCE_ANGLES_DEG,
    PAINTS,
    Paint,
    RglEpflLoader,
    download_file,
)
from openspeclib.models import Geometry, Inclusion, MaterialCategory, Quantity
from openspeclib.storage import iter_records, write_collection

WAVELENGTHS = (450.0, 550.0, 650.0, 850.0)
ALBEDOS = {
    "synthetic_red": (0.05, 0.08, 0.45, 0.55),
    "synthetic_gray": (0.18, 0.18, 0.18, 0.18),
}
GRID_DEG = tuple(float(x) for x in np.linspace(0.0, 89.99, 10))  # 0 is a stored slice, 45 is not


def _lambertian_for(name: str):  # type: ignore[no-untyped-def]
    albedo = ALBEDOS[name]

    def brdf(wi: NDArray, wo: NDArray, w: int) -> NDArray:
        return albedo[w] / math.pi * np.clip(wo[:, 2], 0.0, None)

    return brdf


def _density(tm: NDArray, pr: NDArray, ti: float) -> NDArray:
    return 0.3 + np.sin(tm) * np.sqrt(tm) * (1.0 + 0.3 * np.cos(pr))


def _paint(name: str, path: Path, **overrides: object) -> Paint:
    base = dict(
        name=name,
        title=f"Synthetic paint {name}",
        description=f"Synthetic test paint {name}",
        subcategory="car paint",
        measured=dt.date(2018, 5, 20),
        size=path.stat().st_size,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    base.update(overrides)
    return Paint(**base)  # type: ignore[arg-type]


@pytest.fixture(scope="module")
def source_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("rgl")
    for name in ALBEDOS:
        make_bsdf(
            d / f"{name}_spec.bsdf",
            _lambertian_for(name),
            _density,
            theta_i_deg=GRID_DEG,
            wavelengths_nm=WAVELENGTHS,
            description=f"description of {name}",
        )
    return d


@pytest.fixture(scope="module")
def paints(source_dir: Path) -> dict[str, Paint]:
    return {n: _paint(n, source_dir / f"{n}_spec.bsdf") for n in ALBEDOS}


def _load(source_dir: Path, paints: dict[str, Paint], **kwargs: object):  # type: ignore[no-untyped-def]
    loader = RglEpflLoader(paints, n_u=128, n_v=256, **kwargs)  # type: ignore[arg-type]
    return list(loader.load(source_dir)), loader


class TestRecords:
    def test_one_record_per_paint_and_angle(self, source_dir: Path, paints: dict) -> None:
        records, loader = _load(source_dir, paints)
        assert len(records) == len(ALBEDOS) * len(INCIDENCE_ANGLES_DEG)
        assert loader.fatal_error_count == 0
        assert {r.id for r in records} == {
            f"rgl_epfl:{n}_{a:g}deg" for n in ALBEDOS for a in INCIDENCE_ANGLES_DEG
        }
        assert {r.original_id for r in records} == set(ALBEDOS)

    # AC: a Lambertian paint of albedo a gives a. Tolerance 1 %: the 0.1 % tabulation error
    # of a Lambertian BRDF on this grid plus 0.3 % between stored incidence slices
    # (tests/test_rgl_epfl_bsdf.py measures both), with a margin.
    def test_values_equal_the_known_albedo(self, source_dir: Path, paints: dict) -> None:
        records, _ = _load(source_dir, paints)
        for r in records:
            expected = ALBEDOS[r.original_id]
            assert r.spectral_data.values == pytest.approx(expected, rel=1e-2, abs=0)

    def test_axis_is_native_nm(self, source_dir: Path, paints: dict) -> None:
        records, _ = _load(source_dir, paints)
        for r in records:
            assert r.spectral_data.wavelength_unit.value == "nm"
            assert r.spectral_data.wavelengths == list(WAVELENGTHS)

    def test_quantity_geometry_and_processing(self, source_dir: Path, paints: dict) -> None:
        records, _ = _load(source_dir, paints)
        for r in records:
            assert r.measurement.quantity is Quantity.REFLECTANCE
            assert r.measurement.geometry is Geometry.DIRECTIONAL_HEMISPHERICAL
            assert r.measurement.processing == ["integrated_from_brdf"]
            assert "simulated" not in r.measurement.processing
            assert r.measurement.instrument_type == "goniometer"
            assert r.measurement.date == dt.date(2018, 5, 20)
            assert r.material.category is MaterialCategory.MAN_MADE
            assert r.material.subcategory == "car paint"
            assert r.license == "CC0-1.0"
            assert r.collection == COLLECTION_ID

    def test_extra_records_material_isotropy_and_incidence(
        self, source_dir: Path, paints: dict
    ) -> None:
        records, _ = _load(source_dir, paints)
        by_id = {r.id: r for r in records}
        e0 = by_id["rgl_epfl:synthetic_red_0deg"].extra
        e45 = by_id["rgl_epfl:synthetic_red_45deg"].extra
        assert e0["material_name"] == "synthetic_red"
        assert e0["source_reflectance_divisor"] == 1
        assert e0["isotropic"] is True
        assert e0["incidence_angle_deg"] == 0.0
        assert e0["incidence_interpolated"] is False
        assert e45["incidence_angle_deg"] == 45.0
        assert e45["incidence_interpolated"] is True
        assert e45["incidence_slices_used_deg"] == pytest.approx([40.0, 50.0], abs=0.01)
        assert e45["incidence_grid_deg"][0] == 0.0
        assert e0["source_file"] == "synthetic_red_spec.bsdf"
        assert re.fullmatch(r"[0-9a-f]{64}", e0["source_file_sha256"])
        assert e0["source_description"] == "description of synthetic_red"
        assert e0["integration"]["grid"] == [128, 256]
        assert e0["integration"]["max_abs_difference_vs_half_grid"] < 1e-3

    def test_deterministic(self, source_dir: Path, paints: dict) -> None:
        a, _ = _load(source_dir, paints)
        b, _ = _load(source_dir, paints)
        assert [r.model_dump_json() for r in a] == [r.model_dump_json() for r in b]

    def test_same_sample_marker(self, source_dir: Path, paints: dict) -> None:
        marked = {
            **paints,
            "synthetic_gray": _paint(
                "synthetic_gray",
                source_dir / "synthetic_gray_spec.bsdf",
                same_sample_as="synthetic_red",
            ),
        }
        records, _ = _load(source_dir, marked)
        gray = [r for r in records if r.original_id == "synthetic_gray"]
        assert all(r.extra["same_sample_as"] == "synthetic_red" for r in gray)

    def test_subdirectory_layout(self, tmp_path: Path, source_dir: Path, paints: dict) -> None:
        sub = tmp_path / COLLECTION_ID
        sub.mkdir()
        for p in source_dir.glob("*.bsdf"):
            (sub / p.name).write_bytes(p.read_bytes())
        records, _ = _load(tmp_path, paints)
        assert len(records) == 4

    def test_writes_a_conformant_collection(
        self, tmp_path: Path, source_dir: Path, paints: dict
    ) -> None:
        loader = RglEpflLoader(paints, n_u=64, n_v=128)
        out = tmp_path / "rgl_epfl.parquet"
        result = write_collection(loader.load(source_dir), out, loader.collection_info())
        assert result is not None
        rows = list(iter_records(out))
        assert len(rows) == 4
        assert rows[0].measurement.geometry is Geometry.DIRECTIONAL_HEMISPHERICAL


class TestRejection:
    def test_no_files_raises(self, tmp_path: Path, paints: dict) -> None:
        with pytest.raises(FileNotFoundError, match="rgl_epfl"):
            list(RglEpflLoader(paints).load(tmp_path))

    def test_missing_file_is_fatal(self, tmp_path: Path, source_dir: Path, paints: dict) -> None:
        (tmp_path / "synthetic_red_spec.bsdf").write_bytes(
            (source_dir / "synthetic_red_spec.bsdf").read_bytes()
        )
        records, loader = _load(tmp_path, paints)
        assert {r.original_id for r in records} == {"synthetic_red"}
        assert loader.fatal_error_count == 1

    def test_checksum_mismatch_is_rejected(
        self, tmp_path: Path, source_dir: Path, paints: dict, caplog: pytest.LogCaptureFixture
    ) -> None:
        wrong = {
            **paints,
            "synthetic_red": _paint(
                "synthetic_red", source_dir / "synthetic_red_spec.bsdf", sha256="0" * 64
            ),
        }
        records, loader = _load(source_dir, wrong)
        assert {r.original_id for r in records} == {"synthetic_gray"}
        assert loader.fatal_error_count == 1
        assert "SHA-256" in caplog.text

    def test_checksum_check_can_be_off(self, source_dir: Path, paints: dict) -> None:
        wrong = {
            **paints,
            "synthetic_red": _paint(
                "synthetic_red", source_dir / "synthetic_red_spec.bsdf", sha256="0" * 64
            ),
        }
        records, loader = _load(source_dir, wrong, verify_checksums=False)
        assert len(records) == 4 and loader.fatal_error_count == 0

    def test_corrupt_file_is_rejected(self, tmp_path: Path, source_dir: Path, paints: dict) -> None:
        raw = (source_dir / "synthetic_red_spec.bsdf").read_bytes()
        (tmp_path / "synthetic_red_spec.bsdf").write_bytes(raw[: len(raw) // 2])
        (tmp_path / "synthetic_gray_spec.bsdf").write_bytes(
            (source_dir / "synthetic_gray_spec.bsdf").read_bytes()
        )
        records, loader = _load(tmp_path, paints, verify_checksums=False)
        assert {r.original_id for r in records} == {"synthetic_gray"}
        assert loader.fatal_error_count == 1


class TestCollectionInfo:
    def test_info(self) -> None:
        info = RglEpflLoader().collection_info()
        assert info.id == "rgl_epfl"
        assert info.license == "CC0-1.0"
        assert info.doi == "10.1145/3272127.3275059"
        assert "Dupuy" in info.citation and "SIGGRAPH Asia 2018" in info.citation
        assert info.inclusion is Inclusion.SUBSET
        assert info.inclusion_notes
        for paint in PAINTS:
            assert paint.name in info.inclusion_notes
        assert "anisotropic" in info.inclusion_notes
        assert RglEpflLoader().source_name() == "rgl_epfl"

    def test_registered_in_cli_and_registry(self) -> None:
        from openspeclib.cli import LOADERS

        assert LOADERS["rgl_epfl"] == "openspeclib.loaders.rgl_epfl:RglEpflLoader"
        registry = (Path(__file__).parent.parent / "docs" / "spec" / "collections.md").read_text()
        assert "`rgl_epfl`" in registry


class TestPaintTable:
    def test_shipped_table(self) -> None:
        assert len(PAINTS) == 12
        names = [p.name for p in PAINTS]
        assert len(set(names)) == 12
        assert {p.subcategory for p in PAINTS} == {
            "car paint",
            "wall paint",
            "ceiling paint",
            "prop paint",
        }
        for p in PAINTS:
            assert re.fullmatch(r"[0-9a-f]{64}", p.sha256)
            assert p.filename == f"{p.name}_spec.bsdf"
            assert p.url.startswith("https://d38rqfq1h7iukm.cloudfront.net/media/materials/")
            assert p.url.endswith("_spec.bsdf")
            assert "pickle" not in p.url
            assert 1_000_000 < p.size < 20_000_000
        assert sum(p.subcategory == "car paint" for p in PAINTS) == 3


class _FakeResponse(io.BytesIO):
    def __enter__(self):  # type: ignore[no-untyped-def]
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


DATA = b"tensor_file\x00" * 100


def _data_paint() -> Paint:
    return Paint(
        "synthetic_red",
        "t",
        "d",
        "car paint",
        dt.date(2018, 1, 1),
        len(DATA),
        hashlib.sha256(DATA).hexdigest(),
    )


class TestDownload:
    def _patch(self, monkeypatch: pytest.MonkeyPatch, responses: list) -> list[str]:
        urls: list[str] = []

        def fake(request, timeout=None):  # type: ignore[no-untyped-def]
            urls.append(request.full_url)
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(rgl_epfl.urllib.request, "urlopen", fake)
        return urls

    def test_downloads_verifies_and_renames(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        urls = self._patch(monkeypatch, [_FakeResponse(DATA)])
        dest = tmp_path / "synthetic_red_spec.bsdf"
        download_file(_data_paint(), dest)
        assert dest.read_bytes() == DATA
        assert not dest.with_name(dest.name + ".part").exists()
        assert urls == [_data_paint().url]

    def test_complete_file_is_skipped(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        urls = self._patch(monkeypatch, [])
        dest = tmp_path / "synthetic_red_spec.bsdf"
        dest.write_bytes(DATA)
        download_file(_data_paint(), dest)
        assert urls == []

    def test_wrong_content_is_rejected_and_cleaned_up(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._patch(monkeypatch, [_FakeResponse(DATA[:-1] + b"x")])
        dest = tmp_path / "synthetic_red_spec.bsdf"
        with pytest.raises(RuntimeError, match="SHA-256"):
            download_file(_data_paint(), dest)
        assert list(tmp_path.iterdir()) == []

    def test_http_error(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        err = urllib.error.HTTPError("u", 404, "Not Found", None, None)  # type: ignore[arg-type]
        self._patch(monkeypatch, [err])
        with pytest.raises(RuntimeError, match="HTTP 404"):
            download_file(_data_paint(), tmp_path / "synthetic_red_spec.bsdf")
        assert list(tmp_path.iterdir()) == []

    def test_network_error(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._patch(monkeypatch, [urllib.error.URLError("no route")])
        with pytest.raises(RuntimeError, match="no route"):
            download_file(_data_paint(), tmp_path / "synthetic_red_spec.bsdf")

    def test_os_error(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._patch(monkeypatch, [ConnectionResetError("reset")])
        with pytest.raises(RuntimeError, match="download failed"):
            download_file(_data_paint(), tmp_path / "synthetic_red_spec.bsdf")

    def test_unexpected_file_name_refused(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._patch(monkeypatch, [])
        bad = Paint("../x", "t", "d", "car paint", dt.date(2018, 1, 1), 1, "0" * 64)
        with pytest.raises(RuntimeError, match="unexpected file name"):
            download_file(bad, tmp_path / "x")

    def test_loader_downloads_every_paint_spec_only(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        paint = _data_paint()
        urls = self._patch(monkeypatch, [_FakeResponse(DATA)])
        out = RglEpflLoader({paint.name: paint}).download(tmp_path / "raw")
        assert (out / "synthetic_red_spec.bsdf").is_file()
        assert all(u.endswith("_spec.bsdf") for u in urls)
