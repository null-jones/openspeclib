"""Tests for the SLUM (Spectral Library of impervious Urban Materials) loader."""

import hashlib
import http.client
import io
import logging
import math
import urllib.error
from pathlib import Path

import pytest

from openspeclib.loaders import slum
from openspeclib.loaders.slum import (
    LW_REGION,
    SW_REGION,
    SlumFormatError,
    SlumLoader,
    ZenodoFile,
    download_file,
    load_sample_table,
    read_wide_csv,
)
from openspeclib.models import Geometry, MaterialCategory, Quantity, WavelengthUnit

# The fixtures mirror the layout of the real CSVs (quoted header, a few rows of the real
# axes, including the 0.1 nm detector junction), with synthetic values, not SLUM data.
FIXTURES = Path(__file__).parent / "fixtures" / "slum"
FIXTURE_SAMPLES = ("A001", "L001u", "Z002")


def _fixture_table() -> dict:
    table = load_sample_table()
    return {k: table[k] for k in FIXTURE_SAMPLES}


def _load(source_dir: Path = FIXTURES, table: dict | None = None) -> tuple[list, SlumLoader]:
    loader = SlumLoader(sample_table=_fixture_table() if table is None else table)
    records = list(loader.load(source_dir))
    return records, loader


def _copy_fixtures(tmp_path: Path) -> Path:
    for name in ("LUMA_SLUM_SW.csv", "LUMA_SLUM_IR.csv"):
        (tmp_path / name).write_text((FIXTURES / name).read_text())
    return tmp_path


class TestSampleTable:
    def test_shipped_table_has_every_documented_sample(self) -> None:
        table = load_sample_table()
        assert len(table) == 74
        letters = {sid[0] for sid in table}
        assert letters == set("XSGACBLRZV")
        assert table["L001u"]["material"] == "Slate roofing shingle"
        assert table["Z007"]["material"] == "Lead"
        assert all(
            set(sheet)
            >= {"library_class", "class", "material", "colour", "status", "dimensions_mm"}
            for sheet in table.values()
        )


class TestParse:
    def test_reads_wide_csv(self) -> None:
        wavelengths, columns = read_wide_csv(FIXTURES / "LUMA_SLUM_SW.csv")
        assert list(columns) == list(FIXTURE_SAMPLES)
        assert wavelengths[0] == 348.1 and wavelengths[-1] == 2505.8
        assert len(columns["A001"]) == len(wavelengths) == 15

    def test_record_ids_and_pairing(self) -> None:
        records, loader = _load()
        assert loader.fatal_error_count == 0
        ids = sorted(r.id for r in records)
        assert ids == sorted(f"slum:{s}_{k}" for s in FIXTURE_SAMPLES for k in ("sw", "lw"))
        by_id = {r.id: r for r in records}
        sw, lw = by_id["slum:L001u_sw"], by_id["slum:L001u_lw"]
        assert sw.original_id == lw.original_id == "L001u"
        assert sw.sample.id == lw.sample.id == "L001u"
        assert sw.extra["paired_spectrum_id"] == "slum:L001u_lw"
        assert lw.extra["paired_spectrum_id"] == "slum:L001u_sw"
        assert sw.extra["slum_sample_id"] == "L001u"

    def test_short_wave_reflectance(self) -> None:
        records, _ = _load()
        rec = next(r for r in records if r.id == "slum:A001_sw")
        sd = rec.spectral_data
        assert sd.wavelength_unit == WavelengthUnit.NANOMETERS
        # Native axis kept, including the 0.1 nm step at the detector junction.
        assert sd.wavelengths[:3] == [348.1, 349.7, 351.3]
        assert 1881.6 in sd.wavelengths and 1881.7 in sd.wavelengths
        # Percent divided by 100, divisor recorded.
        assert sd.values[0] == pytest.approx(0.18000123456789)
        assert rec.extra["source_reflectance_divisor"] == 100.0
        assert rec.measurement.quantity == Quantity.REFLECTANCE
        assert rec.measurement.geometry == Geometry.BICONICAL
        assert rec.extra["source_geometry_term"] == "bi-conical reflectance"
        assert "EMS2013-243" in rec.extra["geometry_rule"]
        assert rec.measurement.instrument_type == "field_spectrometer"
        assert "HR-1024" in (rec.measurement.instrument or "")
        assert rec.measurement.processing == ["averaged"]
        assert rec.measurement.venue == "laboratory"
        assert rec.measurement.reference is None

    def test_long_wave_emissivity(self) -> None:
        records, _ = _load()
        rec = next(r for r in records if r.id == "slum:Z002_lw")
        sd = rec.spectral_data
        assert sd.wavelength_unit == WavelengthUnit.MICROMETERS
        assert sd.wavelengths[0] == pytest.approx(8.0022438291697)
        # Emissivity is already a fraction and is not rescaled.
        assert sd.values[0] == pytest.approx(0.1885563189035)
        assert "source_reflectance_divisor" not in rec.extra
        assert rec.measurement.quantity == Quantity.EMISSIVITY
        assert rec.measurement.geometry == Geometry.DIRECTIONAL
        assert rec.measurement.instrument_type == "ftir"
        assert rec.measurement.reference == "blackbody"
        assert rec.measurement.processing == ["averaged"]

    def test_material_and_sample_metadata(self) -> None:
        records, _ = _load()
        rec = next(r for r in records if r.id == "slum:A001_sw")
        assert rec.material.name == "Asphalt with stone aggregate"
        assert rec.material.category == MaterialCategory.MAN_MADE
        assert rec.material.subcategory == "Road asphalt"
        assert "asphalt" in rec.material.keywords
        assert rec.sample.description == (
            "Road asphalt: Asphalt with stone aggregate. Colour: Black/grey. "
            "Status: Weathered. Dimensions: 190 x 83 x 68 mm."
        )
        assert rec.extra["slum_documentation_page"] == 17
        assert rec.extra["slum_library_class"] == "Asphalt"
        assert rec.license == "MPL-2.0"

    def test_collection_info(self) -> None:
        info = SlumLoader().collection_info()
        assert info.id == "slum"
        assert info.license == "MPL-2.0"
        assert info.doi == "10.5281/zenodo.4263842"
        assert "10.1016/j.isprsjprs.2014.05.005" in info.citation
        assert "file-level copyleft" in (info.license_note or "")


class TestMissingValues:
    def test_empty_cells_and_sentinels_become_nan(self, tmp_path: Path) -> None:
        src = _copy_fixtures(tmp_path)
        path = src / "LUMA_SLUM_SW.csv"
        text = path.read_text()
        text = text.replace("20.5771176625288", "").replace("21.4533312937515", "-9999")
        text = text.replace("9.5031741945205", "NA")
        path.write_text(text)
        records, loader = _load(src)
        assert loader.fatal_error_count == 0
        a001 = next(r for r in records if r.id == "slum:A001_sw")
        assert math.isnan(a001.spectral_data.values[1])
        assert math.isnan(a001.spectral_data.values[3])
        assert a001.extra["masked_sentinel_band_count"] == 1
        l001 = next(r for r in records if r.id == "slum:L001u_sw")
        assert sum(math.isnan(v) for v in l001.spectral_data.values) == 1
        assert all(abs(v) < 10 for v in a001.spectral_data.values if not math.isnan(v))


class TestRejections:
    def test_missing_file_is_fatal(self, tmp_path: Path) -> None:
        (tmp_path / "LUMA_SLUM_SW.csv").write_text((FIXTURES / "LUMA_SLUM_SW.csv").read_text())
        records, loader = _load(tmp_path)
        assert len(records) == 3
        assert loader.fatal_error_count == 1

    def test_sample_missing_from_file_is_fatal(self) -> None:
        table = _fixture_table()
        table["B001"] = load_sample_table()["B001"]
        records, loader = _load(table=table)
        assert len(records) == 6
        assert loader.fatal_error_count == 2  # absent from both CSVs

    def test_column_without_data_sheet_is_fatal(self) -> None:
        table = _fixture_table()
        del table["Z002"]
        records, loader = _load(table=table)
        assert len(records) == 4
        assert loader.fatal_error_count == 2

    def test_non_numeric_value_rejects_file(self, tmp_path: Path) -> None:
        src = _copy_fixtures(tmp_path)
        path = src / "LUMA_SLUM_IR.csv"
        path.write_text(path.read_text().replace("0.940327123365", "n.d."))
        with pytest.raises(SlumFormatError, match="not a number"):
            read_wide_csv(path)
        records, loader = _load(src)
        assert all(r.id.endswith("_sw") for r in records)
        assert loader.fatal_error_count == 1

    def test_non_utf8_file_is_fatal(self, tmp_path: Path) -> None:
        src = _copy_fixtures(tmp_path)
        (src / "LUMA_SLUM_SW.csv").write_bytes(b'"wavelength","A001"\n350,\xff\xfe12\n')
        records, loader = _load(src)
        assert all(r.id.endswith("_lw") for r in records)
        assert loader.fatal_error_count >= 1
        with pytest.raises(SlumFormatError, match="UTF-8"):
            read_wide_csv(src / "LUMA_SLUM_SW.csv")

    def test_short_row_rejects_file(self, tmp_path: Path) -> None:
        src = _copy_fixtures(tmp_path)
        path = src / "LUMA_SLUM_SW.csv"
        path.write_text(path.read_text().replace(",12.1673103040452,21.7283730372104", ""))
        with pytest.raises(SlumFormatError, match="2 cells, expected 4"):
            read_wide_csv(path)

    def test_bad_header_rejects_file(self, tmp_path: Path) -> None:
        path = tmp_path / "LUMA_SLUM_SW.csv"
        path.write_text('"wl","A001","A001"\n350,1,2\n351,1,2\n')
        with pytest.raises(SlumFormatError, match="wavelength"):
            read_wide_csv(path)
        path.write_text('"wavelength","A001","A001"\n350,1,2\n351,1,2\n')
        with pytest.raises(SlumFormatError, match="duplicate"):
            read_wide_csv(path)

    def test_axis_outside_documented_unit_is_fatal(self, tmp_path: Path) -> None:
        src = _copy_fixtures(tmp_path)
        path = src / "LUMA_SLUM_IR.csv"
        # An axis in nm instead of um must not be accepted as um.
        lines = path.read_text().splitlines()
        rows = [lines[0]]
        for line in lines[1:]:
            wl, rest = line.split(",", 1)
            rows.append(f"{float(wl) * 1000},{rest}")
        path.write_text("\n".join(rows) + "\n")
        records, loader = _load(src)
        assert all(r.id.endswith("_sw") for r in records)
        assert loader.fatal_error_count == 1

    def test_scale_contradiction_is_fatal(self, tmp_path: Path, caplog) -> None:
        # A short-wave column holding fractions although the file is percent.
        src = _copy_fixtures(tmp_path)
        path = src / "LUMA_SLUM_SW.csv"
        lines = path.read_text().splitlines()
        rows = [lines[0]]
        for line in lines[1:]:
            cells = line.split(",")
            cells[3] = str(float(cells[3]) / 100)
            rows.append(",".join(cells))
        path.write_text("\n".join(rows) + "\n")
        with caplog.at_level(logging.ERROR):
            records, loader = _load(src)
        assert "slum:Z002_sw" not in {r.id for r in records}
        assert loader.fatal_error_count == 1
        assert "stated as percent" in caplog.text

    def test_emissivity_in_percent_is_fatal(self, tmp_path: Path) -> None:
        src = _copy_fixtures(tmp_path)
        path = src / "LUMA_SLUM_IR.csv"
        lines = path.read_text().splitlines()
        rows = [lines[0]]
        for line in lines[1:]:
            cells = line.split(",")
            cells[1] = str(float(cells[1]) * 100)
            rows.append(",".join(cells))
        path.write_text("\n".join(rows) + "\n")
        records, loader = _load(src)
        assert "slum:A001_lw" not in {r.id for r in records}
        assert loader.fatal_error_count == 1


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _spec(name: str, payload: bytes) -> ZenodoFile:
    return ZenodoFile(name, len(payload), hashlib.md5(payload).hexdigest())


class TestDownload:
    def test_downloads_and_verifies(self, tmp_path: Path, monkeypatch) -> None:
        payload = b'"wavelength","A001"\n350,1\n'
        calls: list[str] = []

        def fake_urlopen(request, timeout):
            calls.append(request.full_url)
            assert timeout == slum.DOWNLOAD_TIMEOUT_S
            return _FakeResponse(payload)

        monkeypatch.setattr(slum.urllib.request, "urlopen", fake_urlopen)
        spec = _spec("LUMA_SLUM_SW.csv", payload)
        path = download_file(spec, tmp_path)
        assert path.read_bytes() == payload
        assert calls == ["https://zenodo.org/api/records/4263842/files/LUMA_SLUM_SW.csv/content"]
        assert not list(tmp_path.glob("*.part"))

        # Present and complete: not fetched again.
        download_file(spec, tmp_path)
        assert len(calls) == 1

    def test_incomplete_file_is_replaced(self, tmp_path: Path, monkeypatch) -> None:
        payload = b"complete content"
        (tmp_path / "f.csv").write_bytes(b"compl")
        monkeypatch.setattr(
            slum.urllib.request, "urlopen", lambda r, timeout: _FakeResponse(payload)
        )
        download_file(_spec("f.csv", payload), tmp_path)
        assert (tmp_path / "f.csv").read_bytes() == payload

    def test_checksum_mismatch_leaves_nothing(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(
            slum.urllib.request, "urlopen", lambda r, timeout: _FakeResponse(b"tampered!!")
        )
        spec = ZenodoFile("f.csv", 10, "0" * 32)
        with pytest.raises(RuntimeError, match="corrupt"):
            download_file(spec, tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_http_error_is_reported(self, tmp_path: Path, monkeypatch) -> None:
        def fail(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "NOT FOUND", {}, None)

        monkeypatch.setattr(slum.urllib.request, "urlopen", fail)
        with pytest.raises(RuntimeError, match="HTTP 404"):
            download_file(_spec("f.csv", b"x"), tmp_path)
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize(
        "error",
        [
            http.client.IncompleteRead(b"x" * 10, 90),  # chunked body cut off
            TimeoutError("timed out"),
            ConnectionResetError("reset by peer"),
        ],
    )
    def test_connection_lost_mid_file_leaves_nothing(
        self, tmp_path: Path, monkeypatch, error: Exception
    ) -> None:
        class _Breaks(_FakeResponse):
            def read(self, size: int = -1) -> bytes:
                if self.tell():
                    raise error
                return super().read(10)

        monkeypatch.setattr(slum.urllib.request, "urlopen", lambda r, timeout: _Breaks(b"y" * 100))
        with pytest.raises(RuntimeError, match="failed"):
            download_file(_spec("f.csv", b"y" * 100), tmp_path)
        assert list(tmp_path.iterdir()) == []

    def test_loader_download_fetches_every_record_file(self, tmp_path: Path, monkeypatch) -> None:
        files = {"a.csv": b"aaa", "b.pdf": b"bbbb"}
        monkeypatch.setattr(slum, "ZENODO_FILES", tuple(_spec(n, p) for n, p in files.items()))

        def fake_urlopen(request, timeout):
            name = request.full_url.rsplit("/", 2)[-2]
            return _FakeResponse(files[name])

        monkeypatch.setattr(slum.urllib.request, "urlopen", fake_urlopen)
        out = SlumLoader().download(tmp_path / "raw")
        assert out == tmp_path / "raw"
        assert {p.name: p.read_bytes() for p in out.iterdir()} == files

    def test_loader_download_retries_server_errors(self, tmp_path: Path, monkeypatch) -> None:
        files = {"a.csv": b"aaa"}
        monkeypatch.setattr(slum, "ZENODO_FILES", tuple(_spec(n, p) for n, p in files.items()))
        outcomes: list = [
            urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None),
            ConnectionResetError("reset by peer"),
            _FakeResponse(b"aaa"),
        ]

        def flaky(request, timeout):
            result = outcomes.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(slum.urllib.request, "urlopen", flaky)
        out = SlumLoader().download(tmp_path / "raw")
        assert (out / "a.csv").read_bytes() == b"aaa"
        assert outcomes == []
        assert [p.name for p in out.iterdir()] == ["a.csv"]

    def test_loader_download_does_not_retry_not_found(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(slum, "ZENODO_FILES", (_spec("a.csv", b"aaa"),))
        calls = []

        def missing(request, timeout):
            calls.append(1)
            raise urllib.error.HTTPError(request.full_url, 404, "NOT FOUND", {}, None)

        monkeypatch.setattr(slum.urllib.request, "urlopen", missing)
        with pytest.raises(RuntimeError, match="HTTP 404"):
            SlumLoader().download(tmp_path / "raw")
        assert calls == [1]

    def test_published_checksums_cover_the_data_files(self) -> None:
        names = {f.name for f in slum.ZENODO_FILES}
        assert {SW_REGION.file_name, LW_REGION.file_name} <= names
        assert all(len(f.md5) == 32 and f.size > 0 for f in slum.ZENODO_FILES)
