"""Tests for the Brazilian coatings (``brazil_coatings``) loader.

The CSVs are synthetic (smooth made-up curves in the real layout: header ``nm, %R``, 1126
rows from 2500 down to 250 nm in 2 nm steps), not Mendeley data.
"""

import dataclasses
import hashlib
import io
import urllib.error
import zipfile
from pathlib import Path

import pytest

from openspeclib.loaders import brazil_coatings as bc
from openspeclib.loaders.brazil_coatings import (
    SAMPLES,
    BrazilCoatingsLoader,
    CoatingsFormatError,
    file_name,
    read_spectrum_csv,
)
from openspeclib.models import Geometry, MaterialCategory, Quantity, WavelengthUnit
from openspeclib.storage import read_footer, write_collection


def _csv_text(scale: float = 1.0, header: str = "nm, %R", rows: int = 1126) -> str:
    lines = [header]
    for i in range(rows):
        wl = 2500.0 - 2.0 * i
        lines.append(f"{wl:.6f}, {(10.0 + 60.0 * (1 - wl / 2500.0)) * scale:.6f}")
    return "\n".join(lines) + "\n"


def _write_all(directory: Path) -> None:
    for code in SAMPLES:
        (directory / file_name(code)).write_text(_csv_text())


def test_loads_six_samples_with_fractional_reflectance(tmp_path: Path) -> None:
    _write_all(tmp_path)
    loader = BrazilCoatingsLoader()
    records = list(loader.load(tmp_path))
    assert loader.fatal_error_count == 0
    assert [r.original_id for r in records] == list(SAMPLES)
    r = records[0]
    assert r.id == "brazil_coatings:TC-01"
    assert r.license == "CC-BY-4.0"
    # percent / 100; at 2500 nm the synthetic value is 10 %.
    assert r.spectral_data.values[-1] == pytest.approx(0.10, rel=1e-9, abs=0)
    assert r.extra["source_reflectance_divisor"] == 100
    assert max(r.spectral_data.values) <= 1.0


def test_axis_is_ascending_nm_and_range(tmp_path: Path) -> None:
    _write_all(tmp_path)
    r = next(BrazilCoatingsLoader().load(tmp_path))
    wl = r.spectral_data.wavelengths
    assert r.spectral_data.wavelength_unit is WavelengthUnit.NANOMETERS
    assert (wl[0], wl[-1], len(wl)) == (250.0, 2500.0, 1126)
    assert all(b > a for a, b in zip(wl, wl[1:]))
    assert r.extra["source_axis_order"] == "descending"
    # first stored value is the file's last row (250 nm): 10 + 60*(1-0.1) = 64 %.
    assert r.spectral_data.values[0] == pytest.approx(0.64, rel=1e-9, abs=0)


def test_quantity_geometry_and_evidence(tmp_path: Path) -> None:
    _write_all(tmp_path)
    for r in BrazilCoatingsLoader().load(tmp_path):
        assert r.measurement.quantity is Quantity.REFLECTANCE
        assert r.measurement.geometry is Geometry.DIRECTIONAL_HEMISPHERICAL
        assert r.measurement.acquisition_method == "integrating_sphere"
        assert "Lambda 1050" in (r.measurement.instrument or "")
        assert "integrating sphere" in r.extra["geometry_evidence"]
        assert r.extra["reference_standard_stated"] is False
        assert r.material.category is MaterialCategory.MAN_MADE


def test_sample_metadata(tmp_path: Path) -> None:
    _write_all(tmp_path)
    by_id = {r.original_id: r for r in BrazilCoatingsLoader().load(tmp_path)}
    assert by_id["TC-01"].extra["colour"] == "black"
    assert by_id["TC-01"].extra["coating_type"] == "common acrylic paint"
    assert by_id["TSH-C1"].extra["coating_thickness_um_approx"] == 846.93
    assert by_id["TSH-R1"].extra["coating_type"] == "high-reflectance composite paint"
    steel = by_id["Uncoated steel plate"]
    assert steel.id == "brazil_coatings:Uncoated_steel_plate"
    assert steel.extra["coating_type"] == "none"
    assert "coating_thickness_um_approx" not in steel.extra
    assert steel.extra["substrate"] == "ABNT 1020 steel plate"


def test_missing_file_is_fatal(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _write_all(tmp_path)
    (tmp_path / file_name("TC-02")).unlink()
    loader = BrazilCoatingsLoader()
    assert len(list(loader.load(tmp_path))) == 5
    assert loader.fatal_error_count == 1
    assert "TC-02" in caplog.text


def test_unexpected_file_is_fatal(tmp_path: Path) -> None:
    _write_all(tmp_path)
    (tmp_path / "Raw diffuse reflectance_NEW.csv").write_text(_csv_text())
    loader = BrazilCoatingsLoader()
    assert len(list(loader.load(tmp_path))) == 6
    assert loader.fatal_error_count == 1


@pytest.mark.parametrize(
    "text, message",
    [
        (_csv_text(header="nm, R"), "nm, %R"),
        (_csv_text(scale=2.0), "0-100"),
        (_csv_text(rows=10), "1126 rows"),
        ("nm, %R\n" + "abc, 1\n" * 1126, "not numeric"),
        (_csv_text().replace("2498.000000", "2500.000000", 1), "monotonic"),
    ],
)
def test_bad_files_rejected(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "x.csv"
    path.write_text(text)
    with pytest.raises(CoatingsFormatError, match=message):
        read_spectrum_csv(path)


def test_wrong_wavelength_range_rejected(tmp_path: Path) -> None:
    lines = _csv_text().splitlines()
    shifted = [lines[0]] + [
        f"{float(line.split(',')[0]) + 2}, {line.split(',')[1]}" for line in lines[1:]
    ]
    path = tmp_path / "x.csv"
    path.write_text("\n".join(shifted) + "\n")
    with pytest.raises(CoatingsFormatError, match="250"):
        read_spectrum_csv(path)


def test_bad_file_counted_and_skipped(tmp_path: Path) -> None:
    _write_all(tmp_path)
    (tmp_path / file_name("TC-01")).write_text(_csv_text(scale=2.0))
    loader = BrazilCoatingsLoader()
    assert len(list(loader.load(tmp_path))) == 5
    assert loader.fatal_error_count == 1


def test_collection_info() -> None:
    info = BrazilCoatingsLoader().collection_info()
    assert info.id == "brazil_coatings"
    assert info.license == "CC-BY-4.0"
    assert info.doi == "10.17632/gnhjwsf6jf.2"
    assert "10.1016/j.dib.2020.105445" in info.citation
    assert BrazilCoatingsLoader().source_name() == "brazil_coatings"
    assert BrazilCoatingsLoader().supports_auto_download


def test_written_file_is_conformant(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _write_all(src)
    loader = BrazilCoatingsLoader()
    out = tmp_path / "brazil_coatings.parquet"
    write_collection(list(loader.load(src)), out, loader.collection_info())
    footer = read_footer(out)
    assert footer["collection"]["license"] == "CC-BY-4.0"


def _make_zip(tmp_path: Path) -> tuple[bytes, dict[str, dataclasses.dataclass]]:  # type: ignore
    buf = io.BytesIO()
    patched = {}
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Thermal/readme.txt", "not read")
        for code, sheet in SAMPLES.items():
            data = _csv_text().encode()
            z.writestr(f"{bc.ZIP_FOLDER}{file_name(code)}", data)
            patched[code] = dataclasses.replace(sheet, sha256=hashlib.sha256(data).hexdigest())
    return buf.getvalue(), patched


class _Resp(io.BytesIO):
    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *a: object) -> None:
        self.close()


def test_download_extracts_and_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload, patched = _make_zip(tmp_path)
    monkeypatch.setattr(bc, "SAMPLES", patched)
    monkeypatch.setattr(bc.urllib.request, "urlopen", lambda req, timeout=0: _Resp(payload))
    target = tmp_path / "raw"
    assert BrazilCoatingsLoader().download(target) == target
    assert sorted(p.name for p in target.iterdir()) == sorted(file_name(c) for c in SAMPLES)
    # second call is a no-op even with the network failing
    monkeypatch.setattr(
        bc.urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")),
    )
    BrazilCoatingsLoader().download(target)


def test_download_rejects_checksum_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, _ = _make_zip(tmp_path)  # real pinned hashes do not match synthetic data
    monkeypatch.setattr(bc.urllib.request, "urlopen", lambda req, timeout=0: _Resp(payload))
    with pytest.raises(RuntimeError, match="differs from the pinned"):
        BrazilCoatingsLoader().download(tmp_path / "raw")


def test_download_rejects_non_zip_and_http_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bc.urllib.request, "urlopen", lambda req, timeout=0: _Resp(b"<html>challenge</html>")
    )
    with pytest.raises(RuntimeError, match="not a zip"):
        BrazilCoatingsLoader().download(tmp_path / "a")

    def boom(req: object, timeout: int = 0) -> None:
        raise urllib.error.HTTPError("u", 403, "Forbidden", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(bc.urllib.request, "urlopen", boom)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        BrazilCoatingsLoader().download(tmp_path / "b")


def test_dark_percent_spectrum_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text(_csv_text(scale=0.01))
    wl, vals = read_spectrum_csv(path)
    assert len(wl) == len(vals) == 1126


def test_non_finite_value_rejected(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text(_csv_text().replace("250.000000, 64.000000", "250.000000, nan"))
    with pytest.raises(CoatingsFormatError, match="finite"):
        read_spectrum_csv(path)


def test_row_with_three_columns_rejected(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text(_csv_text().replace("2500.000000, ", "2500.000000, 1, ", 1))
    with pytest.raises(CoatingsFormatError, match="two columns"):
        read_spectrum_csv(path)
