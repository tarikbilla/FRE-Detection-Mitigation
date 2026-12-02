"""v3 dataset corrections (change requests of 1 Dec 2026): what the raw layer records."""
import dataclasses
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from fre_platform.config import ConfigError, Settings
from fre_platform.dsp.features import FSK_SHIFT_HZ, LEGACY_FEATURE_ALIASES, FeatureExtractor
from fre_platform.relay.monitor import RelayMonitor, relay_doc, relay_session_doc
from fre_platform.sources.base import IQBlock
from fre_platform.storage.buffer import LocalBuffer


# -- 1. tone columns carry the tone they measure --------------------------------
def _tone_block(cfg, offset_hz):
    ch = cfg.channels[1]
    n = cfg.block_samples
    t = np.arange(n) / cfg.sample_rate_hz
    f = ch.freq_hz - cfg.center_freq_hz + offset_hz
    rng = np.random.default_rng(1)
    x = 0.05 * np.exp(2j * np.pi * f * t) + 1e-4 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return ch, IQBlock(samples=x.astype(np.complex64), sample_rate_hz=cfg.sample_rate_hz,
                       center_freq_hz=cfg.center_freq_hz, ts_ns=1_000_000_000, seq=0, source="test")


@pytest.mark.parametrize("offset,strong,weak", [(-FSK_SHIFT_HZ, "lower_tone_rel_db", "upper_tone_rel_db"),
                                                (+FSK_SHIFT_HZ, "upper_tone_rel_db", "lower_tone_rel_db")])
def test_tone_columns_are_named_after_the_physical_tone(cfg, offset, strong, weak):
    """An idle EFR carrier sits on the LOWER tone (-170 Hz): its energy must land in lower_tone_rel_db."""
    ch, block = _tone_block(cfg, offset)
    fx = FeatureExtractor(cfg)
    band, _ = fx.band(block)
    feats = fx.channel(block, ch, band)
    assert feats[strong] > feats[weak] + 20
    assert "mark_rel_db" not in feats and "space_rel_db" not in feats


def test_models_trained_on_old_names_read_the_renamed_columns():
    from fre_platform.detection.ml import to_matrix
    row = {"lower_tone_rel_db": 52.0, "upper_tone_rel_db": 5.0}
    m = to_matrix([row], names=("mark_rel_db", "space_rel_db"))
    assert m.tolist() == [[5.0, 52.0]]          # mark = +170 Hz = upper, space = -170 Hz = lower
    assert LEGACY_FEATURE_ALIASES == {"mark_rel_db": "upper_tone_rel_db", "space_rel_db": "lower_tone_rel_db"}


# -- 3/5/6. session metadata ----------------------------------------------------
def test_session_is_written_once_and_only_updated_at_moves(cfg, tmp_path, mongomock_store):
    from fre_platform.pipeline import Collector
    from fre_platform.sources.simulated import SimulatedSource
    col = Collector(cfg, SimulatedSource(cfg, seed=1), LocalBuffer(tmp_path / "b.sqlite3"), None)
    _, first, mode = col.session_doc()
    assert mode == "keep_first"
    mongomock_store.upload("sessions", [(first["_id"], mode, dict(first))])
    later = dict(first, started_at=first["started_at"] + timedelta(days=3),
                 updated_at=first["updated_at"] + timedelta(days=3), description="changed")
    mongomock_store.upload("sessions", [(later["_id"], mode, dict(later))])
    doc = mongomock_store.db.sessions.find_one({"_id": cfg.experiment_id})
    def same(a, b):  # MongoDB keeps milliseconds
        return abs(a.replace(tzinfo=None) - b.replace(tzinfo=None)) < timedelta(milliseconds=1)
    assert same(doc["started_at"], first["started_at"])
    assert same(doc["updated_at"], later["updated_at"])
    assert doc["description"] == first["description"]


def test_session_records_both_fsk_numbers_and_an_honest_authorization(cfg, tmp_path):
    from fre_platform.pipeline import Collector, authorization
    from fre_platform.sources.simulated import SimulatedSource
    col = Collector(cfg, SimulatedSource(cfg, seed=1), LocalBuffer(tmp_path / "b.sqlite3"), None)
    _, doc, _ = col.session_doc()
    sig = doc["telegram_signal"]
    assert sig["deviation_hz"] == 170 and sig["tone_spacing_hz"] == 340 and sig["tones_hz"] == [-170, 170]
    assert "shift_hz" not in sig
    assert "lower_tone_rel_db" in doc["feature_names"] and "mark_rel_db" not in doc["feature_names"]
    assert doc["kind"] == "sdr" and doc["related_experiments"]["relay"] == cfg.relay_experiment_id
    assert doc["authorization"]["mode"] == "simulation" and doc["authorization"]["station_transmits"] is False

    live = dataclasses.replace(cfg, source="airspyhf", sample_rate_hz=192000)
    assert authorization(live)["transmission"] == "none" and authorization(live)["passive"]
    bench = dataclasses.replace(live, transmission="bench-dds-shielded")
    a = authorization(bench)
    assert a["transmission"] == "bench-dds-shielded" and a["passive"] is False and "bench-dds" in a["note"]


def test_sdr_and_relay_experiments_must_be_separate():
    with pytest.raises(ConfigError, match="must differ"):
        Settings.from_env(env={"FRE_EXPERIMENT_ID": "x", "FRE_RELAY_EXPERIMENT_ID": "x"})
    with pytest.raises(ConfigError, match="FRE_TRANSMISSION"):
        Settings.from_env(env={}, transmission=" ")
    assert Settings.from_env(env={"FRE_TRANSMISSION": "bench-dds-shielded"}).transmission == "bench-dds-shielded"


def test_relay_experiment_has_its_own_session(cfg):
    doc = relay_session_doc(cfg, "pi")
    assert doc["_id"] == cfg.relay_experiment_id != cfg.experiment_id
    assert doc["kind"] == "relay" and doc["authorization"]["transmission"] == "none"
    assert {"schema_version", "dataset_version", "station_id", "device", "config"} <= set(doc)


# -- 7. relay stream: measurements only ----------------------------------------
def test_esp_boot_noise_stays_in_files_but_is_not_uploaded(cfg, tmp_path):
    rcfg = dataclasses.replace(cfg, relay_data_dir=tmp_path / "relay", relay_port="/dev/fake-esp")
    buf = LocalBuffer(tmp_path / "b.sqlite3")
    mon = RelayMonitor(rcfg, buffer=buf)
    for line in ("ESP-ROM:esp32s3-20210327", "SPIWP:0xee", "mode:DIO, clock div:1"):
        mon.record(type="other", raw=line)
    mon.record(type="event", esp_ms=5, relay="K2", position="a", level_pct=60, raw="EVT,5,K2,a")
    mon.writer.close()
    assert buf.count_by_collection() == {"relay_events": 1}
    day = datetime.now(timezone.utc).date().isoformat()
    lines = [json.loads(x) for x in (tmp_path / "relay" / f"relays_{day}.jsonl").read_text().splitlines()]
    assert [r["type"] for r in lines] == ["other", "other", "other", "event"]   # files keep everything
    assert lines[-1]["level_pct"] == 60                                             # file format unchanged


def test_level_pct_is_a_derived_annotation_in_mongodb(cfg):
    rec = {"ts_utc": "2026-12-02T10:00:00.000+00:00", "host": "pi", "schema_version": 1, "type": "event",
           "esp_ms": 5, "relay": "K2", "position": "a", "level_pct": 60, "raw": "EVT,5,K2,a"}
    doc = relay_doc(rec, cfg)
    assert "level_pct" not in doc and doc["derived"]["level_pct"] == 60
    assert doc["relay"] == "K2" and doc["position"] == "a" and doc["schema_version"] == 1
    boot = relay_doc({**rec, "type": "boot", "level_pct": None, "relay": None, "position": None}, cfg)
    assert "derived" not in boot


# -- 9. no duplicated fields in telegrams ---------------------------------------
def test_telegram_documents_have_no_duplicate_fields(cfg, tmp_path, mongomock_store):
    from fre_platform.pipeline import Collector
    from fre_platform.sources.simulated import SimulatedSource
    from fre_platform.storage.uploader import Uploader
    buf = LocalBuffer(tmp_path / "b.sqlite3")
    src = SimulatedSource(cfg, scenario="normal", seed=5, emit_telegrams=True)
    Collector(cfg, src, buf, Uploader(buf, lambda: mongomock_store, cfg), keep_all_observations=True).run(max_blocks=30)
    tg = mongomock_store.db.telegrams.find_one({"kind": "time"})
    assert tg is not None and "received_ts" not in tg and "checksum_ok" not in tg["integrity"]
    assert isinstance(tg["checksum_ok"], bool) and tg["ts"] is not None
