"""Tests for the DLR German image spectral library (urban surface materials) loader."""

import hashlib
import http.client
import io
import math
import shutil
import urllib.error
from pathlib import Path

import numpy as np
import pytest

from openspeclib.loaders import dlr_german_urban as mod
from openspeclib.loaders.base import DOWNLOAD_ATTEMPTS
from openspeclib.loaders.dlr_german_urban import COLLECTION_ID, DlrGermanUrbanLoader
from openspeclib.models import Geometry, MaterialCategory, Quantity, WavelengthUnit

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "dlr_german_urban"


@pytest.fixture
def source(tmp_path):
    """A writable copy of the fixture library."""
    target = tmp_path / "src"
    shutil.copytree(FIXTURE_DIR, target)
    return target


def _edit_header(source: Path, old: str, new: str) -> None:
    header = source / "DLR.hdr"
    text = header.read_text()
    assert old in text
    header.write_text(text.replace(old, new))


def _records(source: Path = FIXTURE_DIR):
    loader = DlrGermanUrbanLoader()
    return loader, {r.original_id: r for r in loader.load(source)}


class TestParsing:
    def test_one_record_per_spectrum_with_ids(self):
        loader, records = _records()
        assert loader.fatal_error_count == 0
        assert sorted(r.id for r in records.values()) == [
            "dlr_german_urban:bsan_0",
            "dlr_german_urban:bsan_1",
            "dlr_german_urban:rtil_0",
            "dlr_german_urban:rtil_1",
            "dlr_german_urban:vlaw_0",
            "dlr_german_urban:wriv_0",
        ]
        for r in records.values():
            assert r.collection == COLLECTION_ID

    def test_original_id_kept_verbatim_including_missing_bracket(self):
        _, records = _records()
        assert "bsan   [0]" in records
        unterminated = records["bsan   [1"]
        assert unterminated.extra["source_name_missing_closing_bracket"] is True
        assert "source_name_missing_closing_bracket" not in records["bsan   [0]"].extra

    def test_wavelengths_native_micrometres_and_fwhm(self):
        _, records = _records()
        sd = records["bsan   [0]"].spectral_data
        assert sd.wavelength_unit == WavelengthUnit.MICROMETERS
        assert sd.wavelengths == [0.455, 0.469, 1.329, 1.39, 2.086, 2.449]
        assert sd.bandpass_fwhm == pytest.approx([0.015] * 6)

    def test_values_are_fractions_with_divisor_recorded(self):
        _, records = _records()
        r = records["bsan   [0]"]
        assert r.spectral_data.values[0] == pytest.approx(0.2061, abs=1e-6)
        assert r.extra["source_reflectance_divisor"] == 1.0
        assert r.measurement.quantity == Quantity.REFLECTANCE

    def test_nan_band_stays_nan_and_zero_is_kept(self):
        _, records = _records()
        values = records["wriv   [0"].spectral_data.values
        assert math.isnan(values[2])
        assert values[-1] == 0.0

    def test_identical_spectra_cross_referenced(self):
        _, records = _records()
        assert records["rtil   [0]"].extra["identical_values_original_ids"] == ["rtil   [1"]
        assert records["rtil   [1"].extra["identical_values_original_ids"] == ["rtil   [0]"]
        assert "identical_values_original_ids" not in records["bsan   [0]"].extra


class TestMetadata:
    def test_categories_and_labels(self):
        _, records = _records()
        tile = records["rtil   [0]"]
        assert tile.material.category == MaterialCategory.MAN_MADE
        assert tile.material.name == "Clay ceramic (roof)"
        assert tile.material.subcategory == "Clay ceramic"
        assert tile.name == "Clay ceramic (roof) (rtil 0)"
        assert tile.extra["class_code"] == "rtil"
        assert tile.extra["eagle_lcc"] == "Conventional buildings"
        assert tile.extra["genlib_material_group"] == "Ceramic"
        assert tile.extra["genlib_artificial_material_type"] == "Clay ceramic"
        assert records["bsan   [0]"].material.category == MaterialCategory.SOIL
        assert records["bsan   [0]"].material.subcategory == "Mineral"
        assert records["vlaw   [0"].material.category == MaterialCategory.VEGETATION
        assert records["wriv   [0"].material.category == MaterialCategory.WATER

    def test_geometry_and_instrument_with_evidence(self):
        _, records = _records()
        for r in records.values():
            assert r.measurement.geometry == Geometry.HEMISPHERICAL_DIRECTIONAL
            assert r.measurement.instrument_type == "imaging_spectrometer"
            assert r.measurement.processing == []
            rule = r.extra["geometry_rule"]
            assert "HDRF" in rule and "Jilge et al. 2017" in rule
            # Dresden and Potsdam reflectance conversion is documented in Heiden et al. 2007.
            assert "Heiden et al. 2007" in rule and "empirical line" in rule
            assert "sec. 2.1" in rule

    def test_license_and_collection_info(self):
        _, records = _records()
        assert {r.license for r in records.values()} == {"CC-BY-4.0"}
        info = DlrGermanUrbanLoader().collection_info()
        assert info.id == COLLECTION_ID
        assert info.license == "CC-BY-4.0"
        assert info.doi == "10.5281/zenodo.12192460"
        assert "Heiden" in info.citation
        assert DlrGermanUrbanLoader().datasets() == {}


class TestMalformed:
    def test_unknown_class_code_is_fatal(self, source):
        _edit_header(source, "vlaw   [0 }", "xxxx   [0 }")
        loader, records = _records(source)
        assert loader.fatal_error_count == 1
        assert len(records) == 5

    def test_label_disagreeing_with_lut_is_fatal(self, source):
        _edit_header(source, "Mineral , Mineral ,", "Mineral , Metal ,")
        loader, records = _records(source)
        assert loader.fatal_error_count == 1
        assert "bsan   [1" not in records

    def test_bad_name_is_fatal(self, source):
        _edit_header(source, "bsan   [0] ,", "sand zero ,")
        loader, records = _records(source)
        assert loader.fatal_error_count == 1
        assert len(records) == 5

    @pytest.mark.parametrize("renamed", ["rtil   [1] ,", "rtil   [01] ,", "rtil   [1 ,"])
    def test_name_repeating_an_id_is_fatal(self, source, renamed):
        # "rtil   [1]", "rtil   [01]" and "rtil   [1" all map to the local id rtil_1,
        # which the next spectrum ("rtil   [1") already has.
        _edit_header(source, "rtil   [0] ,", renamed)
        loader, records = _records(source)
        assert loader.fatal_error_count == 1
        ids = [r.id for r in records.values()]
        assert len(ids) == len(set(ids)) == 5
        assert "dlr_german_urban:rtil_0" not in ids

    def test_missing_scale_factor_raises(self, source):
        _edit_header(source, "reflectance scale factor = 1.0\n", "")
        with pytest.raises(ValueError, match="reflectance scale factor"):
            list(DlrGermanUrbanLoader().load(source))

    def test_scale_that_does_not_match_data_raises(self, source):
        data = np.fromfile(source / "DLR.sli", dtype="<f4") * 10000
        data.astype("<f4").tofile(source / "DLR.sli")
        with pytest.raises(ValueError, match="not a fraction"):
            list(DlrGermanUrbanLoader().load(source))

    def test_label_list_of_wrong_length_raises(self, source):
        _edit_header(source, "Water , Vegetation }", "Water }")
        with pytest.raises(ValueError, match="GENLIB_LCH_BuC_MG"):
            list(DlrGermanUrbanLoader().load(source))

    def test_missing_lut_raises(self, source):
        (source / "lut.csv").unlink()
        with pytest.raises(FileNotFoundError, match="lut.csv"):
            list(DlrGermanUrbanLoader().load(source))


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


@pytest.fixture
def fake_files(monkeypatch):
    """Serve fake content for each source file and pin SOURCE_FILES to it."""
    contents = {key: f"content of {key}".encode() for key in mod.SOURCE_FILES}
    monkeypatch.setattr(
        mod,
        "SOURCE_FILES",
        {k: (len(v), hashlib.md5(v).hexdigest()) for k, v in contents.items()},
    )
    calls: list[str] = []

    def fake_urlopen(url, timeout):
        assert timeout == mod.DOWNLOAD_TIMEOUT_S
        calls.append(url)
        key = url.split("/files/")[1].split("/")[0]
        return _Response(contents[key])

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    return contents, calls


class TestDownload:
    def test_downloads_and_verifies(self, tmp_path, fake_files):
        contents, calls = fake_files
        out = DlrGermanUrbanLoader().download(tmp_path / "raw")
        for key, data in contents.items():
            assert (out / key).read_bytes() == data
        assert len(calls) == 3
        assert all(u.startswith("https://zenodo.org/api/records/12192460/files/") for u in calls)
        assert not list(out.glob("*.part"))

    def test_skips_complete_files_and_replaces_corrupt_ones(self, tmp_path, fake_files):
        contents, calls = fake_files
        target = tmp_path / "raw"
        DlrGermanUrbanLoader().download(target)
        calls.clear()
        (target / "lut.csv").write_bytes(b"corrupt!")
        DlrGermanUrbanLoader().download(target)
        assert len(calls) == 1 and "lut.csv" in calls[0]
        assert (target / "lut.csv").read_bytes() == contents["lut.csv"]

    def test_checksum_mismatch_leaves_no_file(self, tmp_path, fake_files, monkeypatch):
        contents, _ = fake_files
        key = "DLR.hdr"
        pinned = dict(mod.SOURCE_FILES)
        pinned[key] = (len(contents[key]), "0" * 32)
        monkeypatch.setattr(mod, "SOURCE_FILES", pinned)
        with pytest.raises(RuntimeError, match="MD5"):
            DlrGermanUrbanLoader().download(tmp_path / "raw")
        assert not (tmp_path / "raw" / key).exists()
        assert not list((tmp_path / "raw").glob("*.part"))

    def test_size_mismatch_raises(self, tmp_path, fake_files, monkeypatch):
        contents, _ = fake_files
        pinned = dict(mod.SOURCE_FILES)
        pinned["DLR.hdr"] = (len(contents["DLR.hdr"]) + 1, pinned["DLR.hdr"][1])
        monkeypatch.setattr(mod, "SOURCE_FILES", pinned)
        with pytest.raises(RuntimeError, match="bytes"):
            DlrGermanUrbanLoader().download(tmp_path / "raw")

    def test_http_error_raises_clearly(self, tmp_path, monkeypatch):
        calls = []

        def failing(url, timeout):
            calls.append(url)
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)

        monkeypatch.setattr(mod.urllib.request, "urlopen", failing)
        with pytest.raises(RuntimeError, match="HTTP 503"):
            DlrGermanUrbanLoader().download(tmp_path / "raw")
        assert len(calls) == DOWNLOAD_ATTEMPTS  # retried, then reported
        assert not list((tmp_path / "raw").iterdir())

    def test_transient_server_error_is_retried(self, tmp_path, fake_files, monkeypatch):
        # Zenodo answered HTTP 500 for DLR.hdr during the 0.3.0 release build.
        contents, calls = fake_files
        serve = mod.urllib.request.urlopen
        failures = {"DLR.hdr": 2}

        def flaky(url, timeout):
            key = url.split("/files/")[1].split("/")[0]
            if failures.get(key):
                failures[key] -= 1
                calls.append(url)
                raise urllib.error.HTTPError(url, 500, "INTERNAL SERVER ERROR", {}, None)
            return serve(url, timeout)

        monkeypatch.setattr(mod.urllib.request, "urlopen", flaky)
        out = DlrGermanUrbanLoader().download(tmp_path / "raw")
        for key, data in contents.items():
            assert (out / key).read_bytes() == data
        assert sum("DLR.hdr" in u for u in calls) == 3
        assert not list(out.glob("*.part")) and not list(out.glob(".*"))

    def test_not_found_is_not_retried(self, tmp_path, monkeypatch):
        calls = []

        def missing(url, timeout):
            calls.append(url)
            raise urllib.error.HTTPError(url, 404, "NOT FOUND", {}, None)

        monkeypatch.setattr(mod.urllib.request, "urlopen", missing)
        with pytest.raises(RuntimeError, match="HTTP 404"):
            DlrGermanUrbanLoader().download(tmp_path / "raw")
        assert len(calls) == 1

    def test_broken_chunked_transfer_raises_clearly(self, tmp_path, monkeypatch):
        class _Truncated(_Response):
            def read(self, *args):
                raise http.client.IncompleteRead(b"partial")

        monkeypatch.setattr(mod.urllib.request, "urlopen", lambda url, timeout: _Truncated(b""))
        with pytest.raises(RuntimeError, match="IncompleteRead|partial"):
            DlrGermanUrbanLoader().download(tmp_path / "raw")
        assert not list((tmp_path / "raw").iterdir())

    def test_pinned_checksums_match_record(self):
        assert mod.SOURCE_FILES == {
            "DLR.hdr": (286971, "89a115d3e5ae8a550924d0511d8f3413"),
            "DLR.sli": (2306104, "7bc992a2e8586f59a57335e198cf05f8"),
            "lut.csv": (1196, "1f8d570067a9d5d448be234bfa270f78"),
        }
