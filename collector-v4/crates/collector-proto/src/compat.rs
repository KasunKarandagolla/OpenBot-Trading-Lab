//! Additive V4.1 backward-compatible protocol extensions.
//!
//! Keeps existing `collector-proto` structs untouched so unchanged hosted (`jackal-collector`)
//! and harness crates keep compiling cleanly while the local plugin and future V4.1 hosts
//! exchange optional `after_start_ms` (F-05) and `bin_step_ticks` (F-07) fields seamlessly.

use crate::{
    framing::{decode_prefix, CountingReader, FrameType, FRAME_PREFIX_LEN},
    sha256_hex, HostPressureState, PriceLevel, PullCursor, PullRange, PullRequest, PullTier,
    QualityStatus, RangeOutcome, RangeStatus, V4ErrorFrame, V4ManifestFrame, V4SegmentHeader,
    V4SummaryFrame,
};
use anyhow::{bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::io::Read;

/// V4.1 continuation cursor adding optional composite `after_start_ms` (F-05).
/// Serializes identically to legacy `PullCursor` when `after_start_ms` is `None`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PullCursorV41 {
    pub catalog_generation: u64,
    pub range_index: usize,
    pub after_id: String,
    pub newest_first: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub after_start_ms: Option<u64>,
}

impl PullCursorV41 {
    pub fn to_legacy(&self) -> PullCursor {
        PullCursor {
            catalog_generation: self.catalog_generation,
            range_index: self.range_index,
            after_id: self.after_id.clone(),
            newest_first: self.newest_first,
        }
    }

    pub fn dedup_key(&self) -> (usize, String, Option<u64>, bool) {
        (
            self.range_index,
            self.after_id.clone(),
            self.after_start_ms,
            self.newest_first,
        )
    }
}

impl From<PullCursor> for PullCursorV41 {
    fn from(c: PullCursor) -> Self {
        Self {
            catalog_generation: c.catalog_generation,
            range_index: c.range_index,
            after_id: c.after_id,
            newest_first: c.newest_first,
            after_start_ms: None,
        }
    }
}

/// V4.1 pull request carrying optional `PullCursorV41`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PullRequestV41 {
    pub schema_version: u8,
    pub shard: u8,
    pub request_id: String,
    pub max_payload_bytes: u64,
    pub max_segments: u32,
    pub max_duration_ms: u64,
    #[serde(default)]
    pub tier: PullTier,
    #[serde(default)]
    pub include_prior_boots: bool,
    pub ranges: Vec<PullRange>,
    #[serde(default)]
    pub exclude_ids: Vec<String>,
    #[serde(default)]
    pub continuation: Option<PullCursorV41>,
}

impl PullRequestV41 {
    pub fn to_legacy(&self) -> PullRequest {
        PullRequest {
            schema_version: self.schema_version,
            shard: self.shard,
            request_id: self.request_id.clone(),
            max_payload_bytes: self.max_payload_bytes,
            max_segments: self.max_segments,
            max_duration_ms: self.max_duration_ms,
            tier: self.tier,
            include_prior_boots: self.include_prior_boots,
            ranges: self.ranges.clone(),
            exclude_ids: self.exclude_ids.clone(),
            continuation: self.continuation.as_ref().map(PullCursorV41::to_legacy),
        }
    }

    pub fn validate(&self) -> Result<()> {
        self.to_legacy().validate()
    }
}

/// V4.1 wire row preserving optional `bin_step_ticks` coarsening metadata (F-07).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct WireRowV41 {
    pub symbol: String,
    pub minute_ms: u64,
    pub price_scale: u32,
    pub qty_scale: u32,
    pub tick_units: u64,
    pub open: u64,
    pub high: u64,
    pub low: u64,
    pub close: u64,
    pub open_ms: u64,
    pub close_ms: u64,
    pub buy: u128,
    pub sell: u128,
    pub quote: u128,
    pub count: u64,
    pub first_id: u64,
    pub last_id: u64,
    pub quality: String,
    pub levels: Vec<PriceLevel>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub order_tick_units: Option<u64>,
    #[serde(default)]
    pub off_order_tick_count: u64,
    #[serde(default)]
    pub metadata_epoch: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_recv_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_recv_ms: Option<u64>,
    #[serde(default)]
    pub verified_zero_activity: bool,
    /// Optional coarsening factor relative to base tick grid (`None` implies `1`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bin_step_ticks: Option<u64>,
}

impl WireRowV41 {
    pub fn effective_bin_step_ticks(&self) -> u64 {
        self.bin_step_ticks.unwrap_or(1).max(1)
    }
}

/// V4.1 segment header preserving optional `bin_step_ticks` coarsening metadata (F-07).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct V4SegmentHeaderV41 {
    pub id: String,
    pub shard: u8,
    pub boot_id: String,
    pub lane: String,
    pub start_ms: u64,
    pub end_ms: u64,
    pub interval_ms: u64,
    pub symbol_partition: u16,
    pub part: u16,
    pub expected_parts: u16,
    pub revision: u16,
    pub seq: u64,
    pub schema_version: u16,
    pub metadata_epoch: u32,
    pub compression: String,
    pub compressed_bytes: u64,
    pub sha256: String,
    pub row_count: u32,
    pub seal_ms: u64,
    pub publish_ms: u64,
    pub quality: QualityStatus,
    pub has_off_tick_prices: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub supersedes_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bin_step_ticks: Option<u64>,
}

impl V4SegmentHeaderV41 {
    pub fn to_legacy(&self) -> V4SegmentHeader {
        V4SegmentHeader {
            id: self.id.clone(),
            shard: self.shard,
            boot_id: self.boot_id.clone(),
            lane: self.lane.clone(),
            start_ms: self.start_ms,
            end_ms: self.end_ms,
            interval_ms: self.interval_ms,
            symbol_partition: self.symbol_partition,
            part: self.part,
            expected_parts: self.expected_parts,
            revision: self.revision,
            seq: self.seq,
            schema_version: self.schema_version,
            metadata_epoch: self.metadata_epoch,
            compression: self.compression.clone(),
            compressed_bytes: self.compressed_bytes,
            sha256: self.sha256.clone(),
            row_count: self.row_count,
            seal_ms: self.seal_ms,
            publish_ms: self.publish_ms,
            quality: self.quality,
            has_off_tick_prices: self.has_off_tick_prices,
            supersedes_sha256: self.supersedes_sha256.clone(),
        }
    }

    pub fn validate(&self, expected_payload_len: u64) -> Result<()> {
        if let Some(step) = self.bin_step_ticks {
            ensure!(step >= 1, "bin_step_ticks must be >= 1");
        }
        self.to_legacy().validate(expected_payload_len)
    }

    pub fn effective_bin_step_ticks(&self) -> u64 {
        self.bin_step_ticks.unwrap_or(1).max(1)
    }
}

/// V4.1 summary frame preserving optional `after_start_ms` in `continuation`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct V4SummaryFrameV41 {
    pub request_id: String,
    pub shard: u8,
    pub catalog_generation: u64,
    pub segments_sent: u32,
    pub payload_bytes_sent: u64,
    pub frame_bytes_sent: u64,
    pub truncated: bool,
    pub truncation_reason: Option<String>,
    pub continuation: Option<PullCursorV41>,
    pub ranges: Vec<RangeOutcome>,
    pub server_ms: u64,
    pub host_state: HostPressureState,
    pub retry_after_ms: Option<u64>,
}

impl V4SummaryFrameV41 {
    pub fn to_legacy(&self) -> V4SummaryFrame {
        V4SummaryFrame {
            request_id: self.request_id.clone(),
            shard: self.shard,
            catalog_generation: self.catalog_generation,
            segments_sent: self.segments_sent,
            payload_bytes_sent: self.payload_bytes_sent,
            frame_bytes_sent: self.frame_bytes_sent,
            truncated: self.truncated,
            truncation_reason: self.truncation_reason.clone(),
            continuation: self.continuation.as_ref().map(PullCursorV41::to_legacy),
            ranges: self.ranges.clone(),
            server_ms: self.server_ms,
            host_state: self.host_state,
            retry_after_ms: self.retry_after_ms,
        }
    }
}

/// Compute effective local range status (F-23).
/// Never reports `Satisfied` without complete verified coverage and a valid terminal `SUMMARY`.
pub fn effective_range_status(
    outcome: &RangeOutcome,
    stream_ok: bool,
    summary: Option<&V4SummaryFrameV41>,
    residual_missing: bool,
) -> RangeStatus {
    if outcome.status != RangeStatus::Satisfied {
        return outcome.status;
    }
    let Some(sum) = summary else {
        return RangeStatus::Partial;
    };
    if !stream_ok
        || !outcome.missing_intervals.is_empty()
        || residual_missing
        || outcome.sent_segments < outcome.matched_segments
        || outcome.evicted_before_fetch > 0
        || (sum.truncated && sum.segments_sent == 0 && outcome.matched_segments > 0)
    {
        return RangeStatus::Partial;
    }
    RangeStatus::Satisfied
}

pub struct StreamReadOutcomeV41 {
    pub manifest: Option<V4ManifestFrame>,
    pub segments: Vec<(V4SegmentHeaderV41, Vec<u8>)>,
    pub summary: Option<V4SummaryFrameV41>,
    pub errors: Vec<V4ErrorFrame>,
    /// Exact bytes returned by the underlying reader, including partial/corrupt frames.
    pub wire_bytes: u64,
    pub stream_error: Option<String>,
    /// Set when a segment header advertised `payload_len` exceeding `max_single_payload`.
    pub oversized_payload_needed: Option<u64>,
}

enum V41Frame {
    Manifest(V4ManifestFrame),
    Segment(V4SegmentHeaderV41, Vec<u8>),
    Summary(V4SummaryFrameV41),
    Error(V4ErrorFrame),
}

fn read_frame_v41<R: Read>(
    r: &mut R,
    max_single_payload: Option<u64>,
) -> Result<(Option<V41Frame>, Option<u64>)> {
    let mut prefix = [0u8; FRAME_PREFIX_LEN];
    let mut got = 0usize;
    while got < FRAME_PREFIX_LEN {
        let n = r.read(&mut prefix[got..])?;
        if n == 0 {
            if got == 0 {
                return Ok((None, None));
            }
            bail!("truncated OBC4 prefix ({got}/{FRAME_PREFIX_LEN} bytes)");
        }
        got += n;
    }
    let meta = decode_prefix(&prefix)?;
    if meta.frame_type == FrameType::Segment {
        if let Some(cap) = max_single_payload {
            if meta.payload_len > cap {
                return Ok((None, Some(meta.payload_len)));
            }
        }
    }
    let mut hdr_bytes = vec![0u8; meta.header_len];
    r.read_exact(&mut hdr_bytes)
        .context("truncated OBC4 header")?;
    match meta.frame_type {
        FrameType::Manifest => {
            let m: V4ManifestFrame =
                serde_json::from_slice(&hdr_bytes).context("bad manifest JSON")?;
            Ok((Some(V41Frame::Manifest(m)), None))
        }
        FrameType::Summary => {
            let s: V4SummaryFrameV41 =
                serde_json::from_slice(&hdr_bytes).context("bad summary JSON")?;
            Ok((Some(V41Frame::Summary(s)), None))
        }
        FrameType::Error => {
            let e: V4ErrorFrame = serde_json::from_slice(&hdr_bytes).context("bad error JSON")?;
            Ok((Some(V41Frame::Error(e)), None))
        }
        FrameType::Segment => {
            let header: V4SegmentHeaderV41 =
                serde_json::from_slice(&hdr_bytes).context("bad segment header JSON")?;
            header.validate(meta.payload_len)?;
            let mut gzip_bytes = vec![0u8; meta.payload_len as usize];
            r.read_exact(&mut gzip_bytes)
                .context("truncated OBC4 segment payload")?;
            let actual_sha = sha256_hex(&gzip_bytes);
            ensure!(
                actual_sha == header.sha256,
                "OBC4 segment sha256 mismatch: expected {} got {}",
                header.sha256,
                actual_sha
            );
            Ok((Some(V41Frame::Segment(header, gzip_bytes)), None))
        }
    }
}

/// Read an entire `OBC4` stream preserving V4.1 optional metadata and counting
/// every byte actually read from `r` even on mid-frame truncation, corruption, or cap abort.
pub fn read_pack_stream_v41<R: Read>(
    r: &mut R,
    max_single_payload: Option<u64>,
) -> StreamReadOutcomeV41 {
    let mut counted = CountingReader::new(r);
    let mut out = StreamReadOutcomeV41 {
        manifest: None,
        segments: Vec::new(),
        summary: None,
        errors: Vec::new(),
        wire_bytes: 0,
        stream_error: None,
        oversized_payload_needed: None,
    };
    loop {
        match read_frame_v41(&mut counted, max_single_payload) {
            Ok((None, Some(needed))) => {
                out.oversized_payload_needed = Some(needed);
                out.stream_error = Some(format!(
                    "segment payload_len {needed} exceeds reserved read cap {}",
                    max_single_payload.unwrap_or(0)
                ));
                break;
            }
            Ok((None, None)) => {
                if out.summary.is_none() {
                    out.stream_error = Some("missing terminal SUMMARY frame".into());
                }
                break;
            }
            Ok((Some(frame), _)) => match frame {
                V41Frame::Manifest(m) => {
                    if out.manifest.is_some() {
                        out.stream_error = Some("duplicate MANIFEST frame".into());
                        break;
                    }
                    out.manifest = Some(m);
                }
                V41Frame::Segment(header, gzip_bytes) => {
                    out.segments.push((header, gzip_bytes));
                }
                V41Frame::Error(e) => {
                    out.errors.push(e);
                }
                V41Frame::Summary(s) => {
                    out.summary = Some(s);
                    break;
                }
            },
            Err(e) => {
                out.stream_error = Some(format!("{e:#}"));
                break;
            }
        }
    }
    out.wire_bytes = counted.bytes_read();
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{framing::read_pack_stream, sha256_hex};
    use std::path::PathBuf;

    fn fixtures_dir() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join("fixtures")
    }

    #[test]
    fn golden_obc4_pack_remains_byte_identical_and_decodes_v41() {
        let path = fixtures_dir().join("v4_golden").join("golden_pack_v4.obc4");
        let bytes = std::fs::read(&path).expect("read golden_pack_v4.obc4");
        assert_eq!(bytes.len(), 16_538);
        assert_eq!(
            sha256_hex(&bytes),
            "ba0a234e9ac91ba2de096fd56e4f21487e66d6d07bb37fc2d707cc5250b827d6"
        );
        let legacy = read_pack_stream(&mut std::io::Cursor::new(&bytes));
        assert!(legacy.stream_error.is_none());
        let v41 = read_pack_stream_v41(&mut std::io::Cursor::new(&bytes), None);
        assert!(v41.stream_error.is_none());
        assert_eq!(v41.wire_bytes, bytes.len() as u64);
        assert_eq!(v41.segments.len(), legacy.segments.len());
        assert!(v41
            .segments
            .iter()
            .all(|(h, _)| h.effective_bin_step_ticks() == 1));
    }

    #[test]
    fn v41_compat_golden_fixtures_parse_for_old_and_new_schemas() {
        let dir = fixtures_dir().join("v4_compat");

        // 1. Composite cursor + F-04 zero-segment deadline
        let cur_doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(dir.join("cursor_composite_v41.json")).unwrap())
                .unwrap();
        let c_new: PullCursorV41 =
            serde_json::from_value(cur_doc["cursor_after_page_1_v41"].clone()).unwrap();
        assert_eq!(c_new.after_start_ms, Some(1_800_000_000_000));
        let c_old_from_new: PullCursor =
            serde_json::from_value(cur_doc["cursor_after_page_1_v41"].clone()).unwrap();
        assert_eq!(c_old_from_new.after_id, c_new.after_id);
        let c_leg: PullCursorV41 =
            serde_json::from_value(cur_doc["cursor_after_page_1_legacy"].clone()).unwrap();
        assert_eq!(c_leg.after_start_ms, None);
        let leg_json = serde_json::to_value(&c_leg).unwrap();
        assert!(leg_json.get("after_start_ms").is_none());
        let f04_old: V4SummaryFrameV41 = serde_json::from_value(
            cur_doc["f04_zero_segment_deadline_summary_old_host"].clone(),
        )
        .unwrap();
        assert_eq!(
            effective_range_status(&f04_old.ranges[0], true, Some(&f04_old), false),
            RangeStatus::Partial
        );

        // 2. SUMMARY grace & F-23 downgrade
        let sum_doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(dir.join("summary_grace_v41.json")).unwrap())
                .unwrap();
        let trunc: V4SummaryFrameV41 = serde_json::from_value(
            sum_doc["truncated_pack_with_satisfied_range_outcome"]["summary"].clone(),
        )
        .unwrap();
        assert_eq!(
            effective_range_status(&trunc.ranges[0], false, Some(&trunc), false),
            RangeStatus::Partial
        );
        assert_eq!(
            effective_range_status(&trunc.ranges[0], false, None, false),
            RangeStatus::Partial
        );
        let grace: V4SummaryFrameV41 = serde_json::from_value(
            sum_doc["complete_pack_with_grace_summary"]["summary"].clone(),
        )
        .unwrap();
        assert_eq!(
            effective_range_status(&grace.ranges[0], true, Some(&grace), false),
            RangeStatus::Partial
        );
        let ok_sum: V4SummaryFrameV41 =
            serde_json::from_value(sum_doc["satisfied_complete_range"]["summary"].clone()).unwrap();
        assert_eq!(
            effective_range_status(&ok_sum.ranges[0], true, Some(&ok_sum), false),
            RangeStatus::Satisfied
        );

        // 3. bin_step_ticks optional metadata
        let bin_doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(dir.join("bin_step_ticks_v41.json")).unwrap())
                .unwrap();
        let old_row: WireRowV41 =
            serde_json::from_value(bin_doc["legacy_row_without_bin_step"].clone()).unwrap();
        assert_eq!(old_row.effective_bin_step_ticks(), 1);
        let new_row: WireRowV41 =
            serde_json::from_value(bin_doc["v41_coarsened_row_with_bin_step"].clone()).unwrap();
        assert_eq!(new_row.effective_bin_step_ticks(), 2);
        let _old_reader_accepts_new_row: crate::WireRow =
            serde_json::from_value(bin_doc["v41_coarsened_row_with_bin_step"].clone()).unwrap();
        let hdr_v41: V4SegmentHeaderV41 =
            serde_json::from_value(bin_doc["v41_segment_header_with_bin_step"].clone()).unwrap();
        assert_eq!(hdr_v41.effective_bin_step_ticks(), 2);
        let _old_reader_accepts_new_hdr: V4SegmentHeader =
            serde_json::from_value(bin_doc["v41_segment_header_with_bin_step"].clone()).unwrap();

        // 4. status_compat_v41 fixture valid JSON with expected fields
        let st_doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(dir.join("status_compat_v41.json")).unwrap())
                .unwrap();
        assert_eq!(
            st_doc["v41_status_200_advertising_capabilities"]["status_compact_supported"]
                .as_bool(),
            Some(true)
        );
        assert_eq!(
            st_doc["expected_304_behavior"]["response_status"].as_u64(),
            Some(304)
        );
    }
}
