#!/usr/bin/env python3
"""Apply the v3 dataset corrections (change requests of 1 Dec 2026) to records
already stored in ``fre_dataset_v3``. Idempotent - safe to run again.

New records are written correctly by the platform itself (v2.3.0); this brings
the v3 records stored before that release to the same layout, so v3 is
consistent from its first record on. The frozen v1/v2 databases are NOT touched
(the application cannot connect to them) - correct those at analysis time:
``mark_rel_db`` there is the UPPER tone (+170 Hz), ``space_rel_db`` the LOWER one.

  1. observations: ``features.mark_rel_db``  -> ``features.upper_tone_rel_db``
                   ``features.space_rel_db`` -> ``features.lower_tone_rel_db``  (lossless rename)
  2. telegrams:    an ``implausible`` verdict given while the receiver clock was not
                   NTP-synced becomes ``clock_unsynced`` (``time_plausible`` -> null)
  3. sessions:     the SDR session gets ``kind``, ``experiment_id``, the explicit FSK
                   numbers, the renamed ``feature_names``, the new ``authorization``
                   line, and ``started_at`` = its first record if that is earlier;
                   the relay session's ``started_at`` = its first relay record
  7. relay_events: ``other`` rows (ESP power-on noise; still in the daily files) are
                   deleted; ``level_pct`` moves to ``derived.level_pct``
  9. telegrams:    ``received_ts`` (always equal to ``ts``) and ``integrity.checksum_ok``
                   (equal to the top-level ``checksum_ok``) are removed - only where equal

Run with a fresh backup, ideally with the service stopped:

    fre backup
    FRE_ENV_FILE=/etc/fre-platform/fre.env .venv/bin/python tools/migrate_v3_corrections.py          # dry run
    FRE_ENV_FILE=/etc/fre-platform/fre.env .venv/bin/python tools/migrate_v3_corrections.py --apply
    ... --apply --antenna "Bonito Boni-Whip, active"   # also record the antenna of the session

A JSON report is written to ``<data_dir>/migrations/``.
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pymongo import MongoClient  # noqa: E402

from fre_platform import __version__  # noqa: E402
from fre_platform.config import Settings  # noqa: E402
from fre_platform.dsp.features import BAND_FEATURES, CHANNEL_FEATURES  # noqa: E402
from fre_platform.pipeline import authorization  # noqa: E402

V3 = "fre_dataset_v3"
OLD_TONE = {"features.mark_rel_db": "features.upper_tone_rel_db",
            "features.space_rel_db": "features.lower_tone_rel_db"}
LEVEL_BASIS = "nominal step of this relay on the Syna EK 393 sheet (label, not measured)"


def plan(db, cfg: Settings) -> dict:
    """Counts of what --apply would change (read-only)."""
    tg = db.telegrams
    return {
        "observations_tone_rename": db.observations.count_documents({"features.mark_rel_db": {"$exists": True}}),
        "telegrams_clock_unsynced": tg.count_documents({"integrity.assessment": "implausible",
                                                        "integrity.ntp_synced": False}),
        "telegrams_drop_received_ts": tg.count_documents({"received_ts": {"$exists": True},
                                                          "$expr": {"$eq": ["$received_ts", "$ts"]}}),
        "telegrams_received_ts_differs": tg.count_documents({"received_ts": {"$exists": True},
                                                             "$expr": {"$ne": ["$received_ts", "$ts"]}}),
        "telegrams_drop_integrity_checksum": tg.count_documents(
            {"integrity.checksum_ok": {"$exists": True}, "$expr": {"$eq": ["$integrity.checksum_ok", "$checksum_ok"]}}),
        "relay_other_delete": db.relay_events.count_documents({"type": "other"}),
        "relay_level_to_derived": db.relay_events.count_documents({"level_pct": {"$exists": True}}),
        "sdr_session": db.sessions.count_documents({"_id": cfg.experiment_id}),
        "relay_session": db.sessions.count_documents({"_id": cfg.relay_experiment_id}),
    }


def first_record_ts(db, experiment_id: str, collections=("observations", "spectra", "telegrams")):
    firsts = []
    for coll in collections:
        d = db[coll].find_one({"experiment_id": experiment_id}, {"ts": 1}, sort=[("ts", 1)])
        if d and d.get("ts"):
            firsts.append(d["ts"])
    return min(firsts) if firsts else None


def apply(db, cfg: Settings, antenna: str | None, location: str | None) -> dict:
    out: dict = {}
    # 1. tone columns: lossless rename
    out["observations_tone_rename"] = db.observations.update_many(
        {"features.mark_rel_db": {"$exists": True}}, {"$rename": OLD_TONE}).modified_count
    # 2. own reboots are not a security verdict
    out["telegrams_clock_unsynced"] = db.telegrams.update_many(
        {"integrity.assessment": "implausible", "integrity.ntp_synced": False},
        {"$set": {"integrity.assessment": "clock_unsynced", "integrity.time_plausible": None}}).modified_count
    # 9. duplicated fields (only where they really are duplicates)
    out["telegrams_drop_received_ts"] = db.telegrams.update_many(
        {"received_ts": {"$exists": True}, "$expr": {"$eq": ["$received_ts", "$ts"]}},
        {"$unset": {"received_ts": ""}}).modified_count
    out["telegrams_drop_integrity_checksum"] = db.telegrams.update_many(
        {"integrity.checksum_ok": {"$exists": True}, "$expr": {"$eq": ["$integrity.checksum_ok", "$checksum_ok"]}},
        {"$unset": {"integrity.checksum_ok": ""}}).modified_count
    # 7. relay stream: measurements only; level_pct is a derived label
    out["relay_other_delete"] = db.relay_events.delete_many({"type": "other"}).deleted_count
    out["relay_level_to_derived"] = db.relay_events.update_many(
        {"level_pct": {"$exists": True, "$ne": None}},
        [{"$set": {"derived": {"level_pct": "$level_pct", "basis": LEVEL_BASIS}}},
         {"$unset": "level_pct"}]).modified_count
    out["relay_level_null_removed"] = db.relay_events.update_many(
        {"level_pct": {"$exists": True}}, {"$unset": {"level_pct": ""}}).modified_count
    # 3/5/6. SDR session metadata
    sess = db.sessions.find_one({"_id": cfg.experiment_id})
    if sess:
        fix = {"kind": "sdr", "experiment_id": cfg.experiment_id,
               "feature_names": list(CHANNEL_FEATURES), "band_feature_names": list(BAND_FEATURES),
               "telegram_signal": {"modulation": "FSK", "deviation_hz": 170.0, "tone_spacing_hz": 340.0,
                                   "tones_hz": [-170.0, 170.0],
                                   "tones_note": "tones at carrier -/+170 Hz (deviation +/-170 Hz, spacing 340 Hz); "
                                                 "the EFR idle carrier rests on the lower tone",
                                   "tone_features": {"lower_tone_rel_db": -170.0, "upper_tone_rel_db": 170.0},
                                   "baud": 200, "coding": "8E1", "frame": "DIN 19244 / FT1.2 variable"},
               "authorization": authorization(cfg),
               "related_experiments": {"relay": cfg.relay_experiment_id}}
        first = first_record_ts(db, cfg.experiment_id)
        started = sess.get("started_at")
        if first and (started is None or first < started):
            fix["started_at"] = first
            out["session_started_at_corrected"] = {"from": str(started), "to": str(first)}
        if antenna:
            fix["config.antenna"] = antenna
        if location:
            fix["config.location_label"] = location
        out["session_updated"] = db.sessions.update_one({"_id": cfg.experiment_id}, {"$set": fix}).modified_count
    # the relay session is created by the platform at its first start after 2.3.0; its
    # experiment started with the first relay record in this database
    rsess = db.sessions.find_one({"_id": cfg.relay_experiment_id})
    rfirst = first_record_ts(db, cfg.relay_experiment_id, ("relay_events",))
    if rsess and rfirst and (rsess.get("started_at") is None or rfirst < rsess["started_at"]):
        db.sessions.update_one({"_id": cfg.relay_experiment_id}, {"$set": {"started_at": rfirst}})
        out["relay_session_started_at_corrected"] = {"from": str(rsess.get("started_at")), "to": str(rfirst)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run, counts only)")
    ap.add_argument("--antenna", help="also set config.antenna of the SDR session")
    ap.add_argument("--location", help="also set config.location_label of the SDR session")
    args = ap.parse_args()

    cfg = Settings.from_env()
    if cfg.mongodb_db != V3:
        print(f"refusing: FRE_MONGODB_DB is {cfg.mongodb_db!r}; this migration is for {V3!r} only")
        return 2
    client = MongoClient(cfg.mongodb_uri, appname="fre-migrate-v3", serverSelectionTimeoutMS=15000)
    db = client[cfg.mongodb_db]
    before = plan(db, cfg)
    print(json.dumps({"database": db.name, "would_change": before}, indent=2))
    if not args.apply:
        print("dry run - nothing written (use --apply)")
        return 0
    done = apply(db, cfg, args.antenna, args.location)
    after = plan(db, cfg)
    report = {"migration": "v3-corrections-2026-12-01", "database": db.name, "software_version": __version__,
              "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "before": before, "changed": done, "remaining": after}
    out_dir = Path(cfg.data_dir) / "migrations"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{datetime.now(timezone.utc):%Y-%m-%dT%H%M%SZ}-v3-corrections.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps(report, indent=2, default=str))
    print(f"report: {path}")
    client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
