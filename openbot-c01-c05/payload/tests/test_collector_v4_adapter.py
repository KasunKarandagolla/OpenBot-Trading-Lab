"""Regression and integration tests for Collector V4 read-only WAL adapter and C03 consumer path."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path

import collector_evidence as ce
import collector_v4 as v4
import comp01_core as core
from c03_evidence import build_manifest_file_hashes, digest, write_json
from c03_research import Research


def _uleb128(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _encode_levels_compact(levels: list[tuple[int, int, int, int]]) -> bytes:
    buf = bytearray([v4.LEVEL_BLOB_MAGIC, v4.LEVEL_BLOB_VERSION])
    buf.extend(_uleb128(len(levels)))
    prev = 0
    for idx, (price_u, buy_u, sell_u, count) in enumerate(levels):
        delta = price_u if idx == 0 else price_u - prev
        prev = price_u
        buf.extend(_uleb128(delta))
        buf.extend(_uleb128(buy_u))
        buf.extend(_uleb128(sell_u))
        buf.extend(_uleb128(count))
    return zlib.compress(bytes(buf))


def _create_v4_db(db_path: Path, *, now_ms: int = 1_798_000_000_000) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE manifests (
            shard INTEGER PRIMARY KEY,
            boot_id TEXT NOT NULL,
            universe_sha256 TEXT NOT NULL,
            metadata_epoch INTEGER NOT NULL,
            updated_ms INTEGER NOT NULL,
            body_json TEXT NOT NULL
        );
        CREATE TABLE receipts (
            shard INTEGER NOT NULL,
            boot_id BLOB NOT NULL,
            lane TEXT NOT NULL,
            start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL,
            part INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            expected_parts INTEGER NOT NULL,
            segment_id TEXT NOT NULL UNIQUE,
            sha256 BLOB NOT NULL,
            compressed_bytes INTEGER NOT NULL,
            row_count INTEGER NOT NULL,
            metadata_epoch INTEGER NOT NULL,
            quality_code INTEGER NOT NULL,
            seal_ms INTEGER NOT NULL,
            publish_ms INTEGER NOT NULL,
            ingest_ms INTEGER NOT NULL,
            has_off_tick INTEGER NOT NULL,
            PRIMARY KEY (shard, boot_id, lane, start_ms, part, revision)
        ) WITHOUT ROWID;
        CREATE TABLE flow_rows (
            shard INTEGER NOT NULL, boot_id BLOB NOT NULL, symbol TEXT NOT NULL,
            start_ms INTEGER NOT NULL, part INTEGER NOT NULL, revision INTEGER NOT NULL,
            interval_ms INTEGER NOT NULL, observed_minutes INTEGER NOT NULL,
            price_scale INTEGER NOT NULL, qty_scale INTEGER NOT NULL,
            tick_units NOT NULL, order_tick_units,
            open_u NOT NULL, high_u NOT NULL, low_u NOT NULL, close_u NOT NULL,
            open_ms INTEGER NOT NULL, close_ms INTEGER NOT NULL,
            buy_u NOT NULL, sell_u NOT NULL, quote_u NOT NULL,
            agg_count NOT NULL, first_id NOT NULL, last_id NOT NULL,
            off_tick_count INTEGER NOT NULL, metadata_epoch INTEGER NOT NULL,
            quality_code INTEGER NOT NULL, verified_zero INTEGER NOT NULL,
            first_recv_ms INTEGER, last_recv_ms INTEGER,
            PRIMARY KEY (symbol, start_ms, shard, boot_id, part, revision)
        ) WITHOUT ROWID;
        CREATE TABLE profile_rows (
            lane TEXT NOT NULL, shard INTEGER NOT NULL, boot_id BLOB NOT NULL,
            symbol TEXT NOT NULL, start_ms INTEGER NOT NULL, part INTEGER NOT NULL,
            revision INTEGER NOT NULL, interval_ms INTEGER NOT NULL,
            observed_minutes INTEGER NOT NULL, price_scale INTEGER NOT NULL,
            qty_scale INTEGER NOT NULL, tick_units NOT NULL, order_tick_units,
            open_u NOT NULL, high_u NOT NULL, low_u NOT NULL, close_u NOT NULL,
            open_ms INTEGER NOT NULL, close_ms INTEGER NOT NULL,
            buy_u NOT NULL, sell_u NOT NULL, quote_u NOT NULL,
            agg_count NOT NULL, first_id NOT NULL, last_id NOT NULL,
            off_tick_count INTEGER NOT NULL, metadata_epoch INTEGER NOT NULL,
            quality_code INTEGER NOT NULL, verified_zero INTEGER NOT NULL,
            first_recv_ms INTEGER, last_recv_ms INTEGER,
            profile_available INTEGER NOT NULL, levels_blob BLOB,
            PRIMARY KEY (lane, symbol, start_ms, shard, boot_id, part, revision)
        ) WITHOUT ROWID;
        CREATE TABLE gaps (
            shard INTEGER NOT NULL, lane TEXT NOT NULL, start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL, reason TEXT NOT NULL, detail TEXT,
            recorded_ms INTEGER NOT NULL, resolved INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (shard, lane, start_ms, end_ms, reason)
        ) WITHOUT ROWID;
        CREATE TABLE coverage_intervals (
            shard INTEGER NOT NULL, lane TEXT NOT NULL, boot_id BLOB NOT NULL,
            start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, status TEXT NOT NULL,
            PRIMARY KEY (shard, lane, boot_id, start_ms)
        ) WITHOUT ROWID;
        CREATE TABLE daily_lineage (
            shard INTEGER NOT NULL, boot_id BLOB NOT NULL, symbol TEXT NOT NULL,
            day_ms INTEGER NOT NULL, source_lane TEXT NOT NULL, source_digest BLOB NOT NULL,
            source_records INTEGER NOT NULL, built_ms INTEGER NOT NULL,
            PRIMARY KEY (shard, boot_id, symbol, day_ms)
        ) WITHOUT ROWID;
        CREATE TABLE bandwidth_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
            shard INTEGER NOT NULL, endpoint TEXT NOT NULL, tx_bytes INTEGER NOT NULL,
            rx_bytes INTEGER NOT NULL, succeeded INTEGER NOT NULL,
            http_status INTEGER, note TEXT
        );
        CREATE TABLE quarantine_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
            shard INTEGER NOT NULL, reason TEXT NOT NULL
        );
        """
    )
    boot0_hex = "00" * 15 + "01"
    boot0 = bytes.fromhex(boot0_hex)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '4'), ('generation', '7')")
    conn.execute(
        "INSERT INTO manifests VALUES (0, ?, ?, 1, ?, ?)",
        (
            boot0_hex,
            "a" * 64,
            now_ms - 5_000,
            json.dumps({"phase": "steady", "assigned_symbols": ["BTCUSDT", "ETHUSDT"], "assigned_count": 2, "universe_count": 2}),
        ),
    )
    # Contiguous 15m window [1797999000000, 1797999900000) = 3 x 5m flow bars for BTCUSDT
    base = 1_797_998_400_000
    for i in range(3):
        s_ms = base + i * 300_000
        e_ms = s_ms + 300_000
        conn.execute(
            "INSERT INTO receipts VALUES (0,?,'flow',?,?,0,0,1,?,?,128,1,1,1,?,?,?,0)",
            (boot0, s_ms, e_ms, f"seg-flow-{i}", hashlib.sha256(f"f{i}".encode()).digest(), e_ms + 50, e_ms + 100, e_ms + 150),
        )
        conn.execute(
            "INSERT INTO flow_rows VALUES (0,?,'BTCUSDT',?,0,0,300000,5,1,3,1,1,100000,100100,99900,100050,?,?,2000,1000,300000000,25,1,25,0,1,1,0,?,?)",
            (boot0, s_ms, s_ms, e_ms - 1, s_ms + 10, e_ms - 5),
        )
    # Profile row for BTCUSDT at base (15m)
    levels = [(100000, 1500, 500, 10), (100010, 2500, 1500, 15), (100020, 500, 500, 5)]
    blob = _encode_levels_compact(levels)
    conn.execute(
        "INSERT INTO receipts VALUES (0,?,'profile',?,?,0,0,1,?,?,256,1,1,1,?,?,?,0)",
        (boot0, base, base + 900_000, "seg-prof-0", hashlib.sha256(b"p0").digest(), base + 900_050, base + 900_100, base + 900_150),
    )
    conn.execute(
        "INSERT INTO profile_rows VALUES ('profile',0,?,'BTCUSDT',?,0,0,900000,15,1,3,1,1,100000,100020,100000,100020,?,?,4500,2500,700070000,30,1,30,0,1,1,0,?,?,1,?)",
        (boot0, base, base, base + 899_999, base + 10, base + 899_990, blob),
    )
    # Partial coverage for ETHUSDT: only 1 of 3 flow bars + unresolved gap on shard 0
    conn.execute(
        "INSERT INTO flow_rows VALUES (0,?,'ETHUSDT',?,0,0,300000,5,2,3,1,1,300000,300100,299900,300050,?,?,1000,500,450000000,10,1,10,0,1,1,0,?,?)",
        (boot0, base, base, base + 299_999, base + 10, base + 299_990),
    )
    conn.execute(
        "INSERT INTO coverage_intervals VALUES (0,'flow',?,?,?,'complete')",
        (boot0, base, base + 900_000),
    )
    conn.execute(
        "INSERT INTO bandwidth_journal(ts_ms,shard,endpoint,tx_bytes,rx_bytes,succeeded,http_status,note) VALUES (?,0,'/segments',100,2048,1,200,'ok')",
        (now_ms - 10_000,),
    )
    conn.commit()
    conn.close()


class TestCollectorV4Adapter(unittest.TestCase):
    def test_exact_numeric_and_compact_level_decoding(self):
        big_u64 = (1 << 63) + 42
        big_u128 = (1 << 100) + 123456789
        self.assertEqual(v4.decode_u64(big_u64.to_bytes(8, "big")), big_u64)
        self.assertEqual(v4.decode_u128(big_u128.to_bytes(16, "big")), big_u128)
        # Rust sql_num.rs stores u128 values above i64::MAX as MINIMAL big-endian
        # blobs (leading zero bytes stripped), so lengths 9..15 occur in live data.
        def _rust_encode_u128(v):
            be = v.to_bytes(16, "big")
            first_nz = next((i for i, b in enumerate(be) if b != 0), 15)
            return be[first_nz:]
        for v in [(1 << 64) + 5, (1 << 72) + 9, (1 << 100) + 123456789, (1 << 119) + 7]:
            enc = _rust_encode_u128(v)
            self.assertTrue(9 <= len(enc) <= 15, len(enc))
            self.assertEqual(v4.decode_u128(enc), v)
        # Minimal-length u64 blobs (1..8 bytes) must also decode per sql_num.rs.
        self.assertEqual(v4.decode_u64(((1 << 63) + 42).to_bytes(8, "big", signed=False).lstrip(b"\x00")), (1 << 63) + 42)
        with self.assertRaises(v4.CollectorV4Error):
            v4.decode_u128(b"")
        with self.assertRaises(v4.CollectorV4Error):
            v4.decode_u128(b"\x01" * 17)
        self.assertIsNone(v4.decode_opt_u64(None))
        levels = [(50000, 100, 200, 3), (50005, 500, 100, 7), (50100, 0, 999, 12)]
        blob = _encode_levels_compact(levels)
        self.assertEqual(v4.decode_levels_compact(blob), levels)

    def test_revision_selection_multipart_and_cross_boot_overlap(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector_v4.sqlite3"
            base = 1_797_998_400_000
            _create_v4_db(db, now_ms=base + 1_000_000)
            conn = sqlite3.connect(str(db))
            boot0 = bytes.fromhex("00" * 15 + "01")
            boot_old = bytes.fromhex("00" * 15 + "00")

            # 1. Insert correction revision=1 superseding revision=0 for BTCUSDT at base
            conn.execute(
                "INSERT INTO receipts VALUES (0,?,'flow',?,?,0,1,1,'seg-flow-0-rev1',?,128,1,1,9,?,?,?,0)",
                (boot0, base, base + 300_000, hashlib.sha256(b"f0r1").digest(), base + 300_060, base + 300_120, base + 300_200),
            )
            conn.execute(
                "INSERT INTO flow_rows VALUES (0,?,'BTCUSDT',?,0,1,300000,5,1,3,1,1,100000,100100,99900,100050,?,?,2500,1000,350000000,26,1,26,0,1,9,0,?,?)",
                (boot0, base, base, base + 299_999, base + 10, base + 299_995),
            )
            # 2. Cross-boot overlap: older boot_old also has a row at base
            conn.execute(
                "INSERT INTO receipts VALUES (0,?,'flow',?,?,0,0,1,'seg-flow-0-oldboot',?,128,1,1,1,?,?,?,0)",
                (boot_old, base, base + 300_000, hashlib.sha256(b"old").digest(), base + 300_010, base + 300_020, base + 300_030),
            )
            conn.execute(
                "INSERT INTO flow_rows VALUES (0,?,'BTCUSDT',?,0,0,300000,5,1,3,1,1,100000,100100,99900,100050,?,?,9999,9999,999999999,99,1,99,0,1,1,0,?,?)",
                (boot_old, base, base, base + 299_999, base + 10, base + 299_995),
            )
            # 3. Multipart incomplete on bar 2 (expected_parts=2, only part=0 present)
            conn.execute(
                "UPDATE receipts SET expected_parts=2 WHERE segment_id='seg-flow-2'"
            )
            conn.commit()
            conn.close()

            r = v4.open_v4(db)
            res = r.query_flow(symbol="BTCUSDT", start_ms=base, end_ms=base + 900_000, deduplicate_boots=True, now_ms=base + 1_000_000)
            self.assertEqual(res["superseded_revisions_dropped"], 1)
            self.assertTrue(res["cross_boot_overlap"])
            self.assertEqual(res["dropped_overlap_rows"], 1)
            self.assertEqual(len(res["rows"]), 3)
            # Bar 0 must be revision 1 from active boot0 (buy_u=2500, NOT 2000 and NOT 9999)
            row0 = res["rows"][0]
            self.assertEqual(row0["revision"], 1)
            self.assertEqual(row0["buy_u"], 2500)
            self.assertEqual(row0["available_ms"], base + 300_200)
            self.assertTrue(row0["multipart_complete"])
            # Bar 2 must be flagged multipart_complete=False and degraded to quality='partial'
            row2 = res["rows"][2]
            self.assertFalse(row2["multipart_complete"])
            self.assertEqual(row2["expected_parts"], 2)
            self.assertEqual(row2["present_parts"], 1)
            self.assertEqual(row2["quality"], "partial")

    def test_short_lived_wal_allows_concurrent_writer_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector_v4.sqlite3"
            base = 1_797_998_400_000
            _create_v4_db(db, now_ms=base + 1_000_000)
            writer = sqlite3.connect(str(db), isolation_level=None)
            try:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE meta SET value='8' WHERE key='generation'")
                writer.execute("COMMIT")
                r = v4.open_v4(db)
                out = r.query_flow(["BTCUSDT"], base, base + 900_000, now_ms=base + 1_000_000)
                self.assertEqual(out["row_count"], 3)
                busy, _, _ = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(busy, 0)
            finally:
                writer.close()

    def test_bounded_limit_validation(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector_v4.sqlite3"
            base = 1_797_998_400_000
            _create_v4_db(db, now_ms=base + 1_000_000)
            r = v4.open_v4(db)
            with self.assertRaises(v4.CollectorV4Error):
                r.query_flow(["BTCUSDT"], base, base + 300_000, limit=0)

    def test_end_to_end_c03_research_consumer_uses_v4_wal_cache(self):
        """Demonstrate active C03 Research.collector_market/cards/detail/reconcile over V4 WAL DB."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = 1_797_998_400_000
            cutoff = base + 900_000 - 1  # closed 15m bar at base + 900_000 - 1
            db = root / "collector_v4.sqlite3"
            _create_v4_db(db, now_ms=base + 1_000_000)

            # Build valid C03 live_closed evidence + receipt for BTCUSDT and ETHUSDT
            ev = root / "ev"
            kdir = ev / "klines"
            kdir.mkdir(parents=True)
            kline_path = kdir / "klines_BTCUSDT_15m.csv"
            core.save_klines_csv(
                kline_path,
                [{"t": base, "o": 10000.0, "h": 10010.0, "l": 9990.0, "c": 10005.0, "v": 9.0, "ct": cutoff, "qv": 90000.0, "n": 75, "tb": 6.0, "tq": 60000.0}],
            )
            eth_path = kdir / "klines_ETHUSDT_15m.csv"
            core.save_klines_csv(
                eth_path,
                [{"t": base, "o": 3000.0, "h": 3001.0, "l": 2999.0, "c": 3000.5, "v": 1.5, "ct": cutoff, "qv": 4500.0, "n": 10, "tb": 1.0, "tq": 3000.0}],
            )
            man_obj = {
                "schema": "c03-evidence-v1",
                "mode": "live_closed",
                "source": "binance_usdm_klines",
                "run_id": "research-20261223T000000Z-v4test01",
                "cutoff_ms": cutoff,
                "history_root": str(kdir),
                "symbols": ["BTCUSDT", "ETHUSDT"],
                "entries": [
                    {"symbol": "BTCUSDT", "lane": "15m", "file": "klines_BTCUSDT_15m.csv", "sha256": digest(kline_path)},
                    {"symbol": "ETHUSDT", "lane": "15m", "file": "klines_ETHUSDT_15m.csv", "sha256": digest(eth_path)},
                ],
            }
            man_path = ev / "manifest.json"
            write_json(man_path, man_obj)
            rec_path = ev / "acquisition_receipt.json"
            write_json(
                rec_path,
                {
                    "schema": "c03-acquisition-receipt-v1",
                    "run_id": "research-20261223T000000Z-v4test01",
                    "mode": "live_closed",
                    "archive_reconstruction": False,
                    "cutoff_ms": cutoff,
                    "manifest_sha256": digest(man_path),
                    "acquisition_start_ms": base,
                    "acquisition_end_ms": base + 900_000,
                    "entries_sha256": build_manifest_file_hashes(man_obj),
                },
            )

            binding = ce.bind(db)
            self.assertEqual(binding["status"], "v4_bound_readonly")
            self.assertEqual(binding["schema_version"], "4")

            cfg = {
                "run_id": "research-20261223T000000Z-v4test01",
                "manifest": str(man_path),
                "acquisition_receipt": str(rec_path),
                "output_dir": str(root / "out"),
                "collector_enabled": True,
                "collector_cache_path": str(db),
                "collector_binding": binding,
            }
            res_obj = Research(cfg)
            try:
                # 1. collector_market (broad flow across BTCUSDT complete + ETHUSDT partial)
                mkt = res_obj.collector_market(base, base + 900_000, ["BTCUSDT", "ETHUSDT"])
                by_sym = {r["symbol"]: r for r in mkt["preview"]}
                self.assertEqual(by_sym["BTCUSDT"]["schema_version"], "4")
                self.assertEqual(by_sym["BTCUSDT"]["quality"], "observed_contiguous_not_reconciled")
                self.assertEqual(by_sym["BTCUSDT"]["status"], "evaluated")
                self.assertEqual(by_sym["BTCUSDT"]["buy_units"], 6000)
                self.assertEqual(by_sym["BTCUSDT"]["sell_units"], 3000)
                self.assertEqual(by_sym["ETHUSDT"]["quality"], "partial")
                self.assertEqual(by_sym["ETHUSDT"]["status"], "insufficient")
                self.assertIn("freshness_ms", by_sym["BTCUSDT"])
                self.assertIn("available_ms_max", by_sym["BTCUSDT"])
                self.assertTrue(by_sym["BTCUSDT"]["retrieved_after_cutoff"])

                # 2. collector_cards detail=True on profile lane + collector_detail paging
                card = res_obj.collector_cards(["BTCUSDT"], "profile", base, base + 900_000, detail=True)
                self.assertTrue(card["preview"][0]["profile_available"])
                self.assertEqual(card["preview"][0]["profile"]["poc"], 100010)
                det = res_obj.collector_detail(card["handle"], "levels", 0, 10)
                self.assertEqual(det["total"], 3)
                self.assertEqual(det["items"][1]["price_u"], 100010)

                # 3. collector_reconcile against retained native 15m klines
                rec = res_obj.collector_reconcile(mkt["handle"], "15m")
                rec_by_sym = {r["symbol"]: r for r in res_obj.store.load(rec["handle"])["rows"]}
                self.assertEqual(rec_by_sym["BTCUSDT"]["comparison"], "matched_totals_diagnostic")
                self.assertEqual(rec_by_sym["ETHUSDT"]["status"], "unavailable")
            finally:
                res_obj.close()


if __name__ == "__main__":
    unittest.main()
