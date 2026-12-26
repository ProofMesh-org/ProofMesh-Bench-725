//! Durable campaign state: sealed checkpoint, layout helpers, event log.
//!
//! `checkpoint.json` is a self-verifying envelope:
//!
//! ```json
//! { "schema_version": 1, "sha256": "<digest>", "payload": { ... } }
//! ```
//!
//! `sha256` is the SHA-256 of the canonical JSON encoding of `payload`
//! (recursively sorted object keys). The payload is either a complete v1
//! snapshot or a commit record for a verified prefix of `checkpoint.jsonl`.
//! Use [`StateLayout::load_checkpoint`] to read either form during a run.
//! A normal stop always publishes a self-contained v1 snapshot.

mod journal;
pub(crate) use journal::{CheckpointWriter, Transition};

use crate::fsio::{atomic_write, atomic_write_json, canonical_sha256, now_unix_ms, sha256_hex};
use crate::spec::CampaignSpec;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const CHECKPOINT_ENVELOPE_SCHEMA_VERSION: u32 = 1;
pub const CHECKPOINT_SCHEMA_VERSION: u32 = 1;
pub const DAEMON_VERSION: &str = "1.3.0";

pub const STATUS_PENDING: &str = "pending";
pub const STATUS_IN_PROGRESS: &str = "in_progress";
pub const STATUS_COMPLETED: &str = "completed";
pub const STATUS_FAILED: &str = "failed";
pub const STATUS_BARRIER_SKIPPED: &str = "barrier_skipped";

pub const RUN_COMPLETED: &str = "completed";
pub const RUN_TIME_BUDGET_EXHAUSTED: &str = "time_budget_exhausted";
pub const RUN_MEMORY_WATERMARK_EXCEEDED: &str = "memory_watermark_exceeded";
pub const RUN_CANDIDATE_BUDGET_EXHAUSTED: &str = "candidate_budget_exhausted";

pub fn is_terminal_run_status(status: &str) -> bool {
    status == RUN_COMPLETED
}

pub fn is_terminal_task_state(state: &str) -> bool {
    matches!(
        state,
        STATUS_COMPLETED | STATUS_FAILED | STATUS_BARRIER_SKIPPED
    )
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct StoredLimits {
    pub max_seconds: u64,
    pub max_memory_mb: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BarrierState {
    pub red_flag: bool,
    pub hit_ids: Vec<String>,
    pub hit_status_classes: Vec<String>,
    pub report_rel_path: String,
    pub checked_at_unix_ms: u64,
    pub ledger_source: String,
    pub ledger_pinned_commit: String,
    pub ledger_snapshot_sha256: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SubtaskState {
    pub subtask_id: String,
    pub kind: String,
    pub state: String,
    pub candidate_cost: u64,
    #[serde(default)]
    pub result_rel_path: Option<String>,
    #[serde(default)]
    pub result_sha256: Option<String>,
    #[serde(default)]
    pub summary: Option<Value>,
    #[serde(default)]
    pub elapsed_ms: u64,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub completed_at_unix_ms: Option<u64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskState {
    pub task_id: String,
    pub state: String,
    #[serde(default)]
    pub barrier: Option<BarrierState>,
    #[serde(default)]
    pub subtasks: Vec<SubtaskState>,
    #[serde(default)]
    pub request_rel_path: Option<String>,
    #[serde(default)]
    pub task_summary_rel_path: Option<String>,
    #[serde(default)]
    pub config_sha256: Option<String>,
    #[serde(default)]
    pub source_sha256: Option<String>,
    #[serde(default)]
    pub report_sha256: Option<String>,
    #[serde(default)]
    pub error: Option<String>,
    #[serde(default)]
    pub started_at_unix_ms: Option<u64>,
    #[serde(default)]
    pub completed_at_unix_ms: Option<u64>,
}

impl TaskState {
    pub fn subtask(&self, subtask_id: &str) -> Option<&SubtaskState> {
        self.subtasks
            .iter()
            .find(|subtask| subtask.subtask_id == subtask_id)
    }

    pub fn subtask_mut(&mut self, subtask_id: &str) -> Option<&mut SubtaskState> {
        self.subtasks
            .iter_mut()
            .find(|subtask| subtask.subtask_id == subtask_id)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CheckpointPayload {
    pub schema_version: u32,
    pub campaign_id: String,
    pub spec_sha256: String,
    pub limits: StoredLimits,
    pub status: String,
    pub stop_reason: Option<String>,
    pub run_count: u64,
    pub created_at_unix_ms: u64,
    pub updated_at_unix_ms: u64,
    pub candidate_budget: u64,
    pub candidate_cost_spent: u64,
    pub peak_memory_mb: u64,
    pub subtasks_completed: u64,
    pub tasks_completed: u64,
    pub tasks_skipped: u64,
    pub tasks_failed: u64,
    pub promotion_requests: u64,
    pub promoted: u64,
    pub tasks: Vec<TaskState>,
}

impl CheckpointPayload {
    pub fn initial(
        spec: &CampaignSpec,
        spec_sha256: &str,
        limits: &StoredLimits,
        now: u64,
    ) -> Self {
        let tasks: Vec<TaskState> = spec
            .tasks
            .iter()
            .map(|task| TaskState {
                task_id: task.task_id.clone(),
                state: STATUS_PENDING.to_string(),
                barrier: None,
                subtasks: task
                    .subtasks
                    .iter()
                    .map(|subtask| SubtaskState {
                        subtask_id: subtask.subtask_id.clone(),
                        kind: subtask.kind_label().to_string(),
                        state: STATUS_PENDING.to_string(),
                        candidate_cost: subtask.candidate_cost(),
                        result_rel_path: None,
                        result_sha256: None,
                        summary: None,
                        elapsed_ms: 0,
                        error: None,
                        completed_at_unix_ms: None,
                    })
                    .collect(),
                request_rel_path: None,
                task_summary_rel_path: None,
                config_sha256: None,
                source_sha256: None,
                report_sha256: None,
                error: None,
                started_at_unix_ms: None,
                completed_at_unix_ms: None,
            })
            .collect();
        Self {
            schema_version: CHECKPOINT_SCHEMA_VERSION,
            campaign_id: spec.campaign_id.clone(),
            spec_sha256: spec_sha256.to_string(),
            limits: limits.clone(),
            status: STATUS_IN_PROGRESS.to_string(),
            stop_reason: None,
            run_count: 1,
            created_at_unix_ms: now,
            updated_at_unix_ms: now,
            candidate_budget: spec.candidate_budget,
            candidate_cost_spent: 0,
            peak_memory_mb: 0,
            subtasks_completed: 0,
            tasks_completed: 0,
            tasks_skipped: 0,
            tasks_failed: 0,
            promotion_requests: 0,
            promoted: 0,
            tasks,
        }
    }

    /// Recompute the aggregate counters from the per-task state so resume can
    /// never drift from the durable truth.
    pub fn refresh_counters(&mut self) {
        self.subtasks_completed = 0;
        self.tasks_completed = 0;
        self.tasks_skipped = 0;
        self.tasks_failed = 0;
        self.promotion_requests = 0;
        self.candidate_cost_spent = 0;
        for task in &self.tasks {
            match task.state.as_str() {
                STATUS_COMPLETED => self.tasks_completed += 1,
                STATUS_BARRIER_SKIPPED => self.tasks_skipped += 1,
                STATUS_FAILED => self.tasks_failed += 1,
                _ => {}
            }
            if task.state == STATUS_COMPLETED && task.request_rel_path.is_some() {
                self.promotion_requests += 1;
            }
            for subtask in &task.subtasks {
                if subtask.state == STATUS_COMPLETED {
                    self.subtasks_completed += 1;
                    self.candidate_cost_spent = self
                        .candidate_cost_spent
                        .saturating_add(subtask.candidate_cost);
                }
            }
        }
        // The daemon never promotes; keep the field explicit and zero.
        self.promoted = 0;
    }
}

pub fn seal_checkpoint(payload: &Value) -> Value {
    json!({
        "schema_version": CHECKPOINT_ENVELOPE_SCHEMA_VERSION,
        "sha256": canonical_sha256(payload),
        "payload": payload,
    })
}

/// Verify a checkpoint envelope and return the payload.  Fails closed on any
/// schema, digest or shape mismatch.
pub fn verify_checkpoint_envelope(envelope: &Value) -> Result<Value, String> {
    let schema_version = envelope
        .get("schema_version")
        .and_then(Value::as_u64)
        .ok_or_else(|| "checkpoint envelope missing schema_version".to_string())?;
    if schema_version != u64::from(CHECKPOINT_ENVELOPE_SCHEMA_VERSION) {
        return Err(format!(
            "unsupported checkpoint envelope schema_version {schema_version}"
        ));
    }
    let recorded = envelope
        .get("sha256")
        .and_then(Value::as_str)
        .ok_or_else(|| "checkpoint envelope missing sha256".to_string())?;
    let payload = envelope
        .get("payload")
        .ok_or_else(|| "checkpoint envelope missing payload".to_string())?;
    let computed = canonical_sha256(payload);
    if computed != recorded {
        return Err(format!(
            "checkpoint digest mismatch: recorded {recorded}, computed {computed}"
        ));
    }
    Ok(payload.clone())
}

/// State-directory layout.  All durable paths are derived here.
#[derive(Debug, Clone)]
pub struct StateLayout {
    pub root: PathBuf,
}

// File::try_lock requires Rust 1.89. Lock the directory itself on Unix so
// checkpoint replacement and journal cleanup cannot replace the locked inode.
#[cfg(unix)]
fn lock_directory(root: &Path) -> io::Result<fs::File> {
    use std::os::fd::AsRawFd;
    const LOCK_EX: i32 = 2;
    const LOCK_NB: i32 = 4;
    unsafe extern "C" {
        fn flock(fd: i32, operation: i32) -> i32;
    }

    let directory = fs::File::open(root)?;
    // SAFETY: directory owns a live descriptor throughout the call.
    if unsafe { flock(directory.as_raw_fd(), LOCK_EX | LOCK_NB) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(directory)
}

#[cfg(windows)]
const LOCK_FILE: &str = ".campaign.lock";

#[cfg(windows)]
fn lock_directory(root: &Path) -> io::Result<fs::File> {
    use std::os::windows::fs::OpenOptionsExt;
    const ERROR_SHARING_VIOLATION: i32 = 32;
    // The open handle owns the lock. A leftover file is safe to reuse.
    fs::File::options()
        .write(true)
        .create(true)
        .truncate(false)
        .share_mode(0)
        .open(root.join(LOCK_FILE))
        .map_err(|error| match error.raw_os_error() {
            Some(ERROR_SHARING_VIOLATION) => io::ErrorKind::WouldBlock.into(),
            _ => error,
        })
}

#[cfg(not(any(unix, windows)))]
fn lock_directory(_: &Path) -> io::Result<fs::File> {
    Err(io::ErrorKind::Unsupported.into())
}

impl StateLayout {
    pub fn new(root: &Path) -> Self {
        Self {
            root: root.to_path_buf(),
        }
    }

    /// Keep the returned handle open through report and manifest publication.
    pub(crate) fn try_lock(&self) -> Result<fs::File, String> {
        lock_directory(&self.root).map_err(|error| {
            let root = self.root.display();
            if error.kind() == io::ErrorKind::WouldBlock {
                format!("state dir {root} is already locked by another campaign invocation")
            } else {
                format!("cannot lock state dir {root}: {error}")
            }
        })
    }

    pub(crate) fn verify_result(&self, task_id: &str, item: &SubtaskState) -> Result<(), String> {
        let relative = Self::result_rel(task_id, &item.subtask_id);
        let failure =
            |reason: &str| format!("committed result integrity error for {relative}: {reason}");
        if task_id.contains('/')
            || task_id.contains('\\')
            || task_id.contains("..")
            || item.subtask_id.contains('/')
            || item.subtask_id.contains('\\')
            || item.subtask_id.contains("..")
        {
            return Err(failure(
                "task_id and subtask_id must not contain path separators or '..'",
            ));
        }
        if item.result_rel_path.as_deref() != Some(&relative) {
            return Err(failure("missing or unexpected result_rel_path"));
        }
        let expected = item
            .result_sha256
            .as_deref()
            .ok_or_else(|| failure("missing result_sha256"))?;
        let tasks_dir = self.root.join("tasks");
        let task_dir = tasks_dir.join(task_id);
        for (path, label) in [
            (&tasks_dir, "tasks directory"),
            (&task_dir, "task directory"),
        ] {
            let metadata =
                fs::symlink_metadata(path).map_err(|error| failure(&error.to_string()))?;
            if metadata.file_type().is_symlink() {
                return Err(failure(&format!("{label} is a symlink")));
            }
            if !metadata.is_dir() {
                return Err(failure(&format!("{label} is not a directory")));
            }
        }
        let path = self.resolve(&relative);
        let metadata = fs::symlink_metadata(&path).map_err(|error| failure(&error.to_string()))?;
        if !metadata.is_file() {
            return Err(failure("expected a regular file"));
        }
        let actual = file_sha256(&path).map_err(|error| failure(&error))?;
        if actual != expected {
            return Err(failure(&format!(
                "SHA-256 digest mismatch: expected {expected}, found {actual}"
            )));
        }
        Ok(())
    }

    pub fn spec(&self) -> PathBuf {
        self.root.join("campaign_spec.json")
    }

    pub fn checkpoint(&self) -> PathBuf {
        self.root.join("checkpoint.json")
    }

    fn journal(&self) -> PathBuf {
        self.root.join("checkpoint.jsonl")
    }

    pub fn events(&self) -> PathBuf {
        self.root.join("campaign_events.jsonl")
    }

    pub fn report(&self) -> PathBuf {
        self.root.join("CAMPAIGN_REPORT.md")
    }

    pub fn hashes(&self) -> PathBuf {
        self.root.join("hashes.txt")
    }

    pub fn task_dir(&self, task_id: &str) -> PathBuf {
        self.root.join("tasks").join(task_id)
    }

    pub fn task_dir_rel(task_id: &str) -> String {
        format!("tasks/{task_id}")
    }

    pub fn result_rel(task_id: &str, subtask_id: &str) -> String {
        format!("tasks/{task_id}/{subtask_id}.json")
    }

    pub fn barrier_rel(task_id: &str) -> String {
        format!("tasks/{task_id}/barrier.json")
    }

    pub fn evidence_rel(task_id: &str) -> String {
        format!("tasks/{task_id}/evidence.json")
    }

    pub fn task_summary_rel(task_id: &str) -> String {
        format!("tasks/{task_id}/task_summary.json")
    }

    pub fn request_rel(candidate_id: &str) -> String {
        format!("requests/{candidate_id}.json")
    }

    pub fn resolve(&self, relative: &str) -> PathBuf {
        self.root.join(relative)
    }

    /// Publish a complete v1 snapshot. Only after the replacement is durable
    /// may the journal referenced by the previous commit be reclaimed.
    pub fn persist_checkpoint(&self, payload: &CheckpointPayload) -> Result<String, String> {
        let value = serde_json::to_value(payload)
            .map_err(|error| format!("checkpoint payload serialization failed: {error}"))?;
        let envelope = seal_checkpoint(&value);
        atomic_write_json(&self.checkpoint(), &envelope)
            .map_err(|error| format!("write checkpoint failed: {error}"))?;
        // A crash or failed cleanup here leaves an unreferenced file. It is
        // ignored on load and atomically replaced when a new segment starts.
        let _ = fs::remove_file(self.journal());
        Ok(envelope
            .get("sha256")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string())
    }

    /// Load and verify the checkpoint payload.
    pub fn load_checkpoint(&self) -> Result<CheckpointPayload, String> {
        let raw = fs::read(self.checkpoint())
            .map_err(|error| format!("read checkpoint failed: {error}"))?;
        let envelope: Value = serde_json::from_slice(&raw)
            .map_err(|error| format!("checkpoint is not valid JSON: {error}"))?;
        let payload = verify_checkpoint_envelope(&envelope)?;
        if let Some(head) = payload.get("journal") {
            return journal::replay(self, head);
        }
        serde_json::from_value(payload)
            .map_err(|error| format!("checkpoint payload does not match schema: {error}"))
    }
}

/// Append one event to `campaign_events.jsonl`; failures are surfaced as
/// strings because losing the audit trail is itself a campaign error.
pub fn append_event(layout: &StateLayout, event: Value) -> Result<(), String> {
    crate::fsio::append_jsonl(&layout.events(), &event)
        .map_err(|error| format!("append campaign event failed: {error}"))
}

/// Read `campaign_events.jsonl`, failing closed on any corrupted non-final line.
///
/// Splits raw bytes on `\n` *before* UTF-8 decoding so a mid-append crash that
/// tore a multi-byte UTF-8 character on the final line is cleanly stripped and
/// repaired atomically rather than wedging recovery permanently.
/// Returns `(valid_events, repaired_torn_tail)`.
pub fn read_and_repair_events(layout: &StateLayout) -> Result<(Vec<Value>, bool), String> {
    let path = layout.events();
    if !path.exists() {
        return Ok((Vec::new(), false));
    }
    let raw =
        fs::read(&path).map_err(|error| format!("read {} failed: {error}", path.display()))?;
    let non_empty: Vec<&[u8]> = raw
        .split(|&b| b == b'\n')
        .map(|slice| {
            let mut start = 0usize;
            let mut end = slice.len();
            while start < end && slice[start].is_ascii_whitespace() {
                start += 1;
            }
            while end > start && slice[end - 1].is_ascii_whitespace() {
                end -= 1;
            }
            &slice[start..end]
        })
        .filter(|slice| !slice.is_empty())
        .collect();
    let mut events = Vec::with_capacity(non_empty.len());
    let mut valid_lines: Vec<String> = Vec::with_capacity(non_empty.len());
    let mut repaired_torn_tail = false;

    for (idx, line_bytes) in non_empty.iter().enumerate() {
        let is_last = idx + 1 == non_empty.len();
        let parsed = std::str::from_utf8(line_bytes)
            .map_err(|err| format!("invalid UTF-8: {err}"))
            .and_then(|line| {
                serde_json::from_str::<Value>(line)
                    .map(|val| (line.to_string(), val))
                    .map_err(|err| err.to_string())
            });
        match parsed {
            Ok((line, val)) => {
                events.push(val);
                valid_lines.push(line);
            }
            Err(_) if is_last => {
                repaired_torn_tail = true;
            }
            Err(error) => {
                return Err(format!(
                    "corrupted campaign_events.jsonl line {}: {error}",
                    idx + 1
                ));
            }
        }
    }

    let missing_trailing_nl = !raw.is_empty() && !raw.ends_with(b"\n");
    if repaired_torn_tail || missing_trailing_nl {
        let mut rebuilt = String::new();
        for line in valid_lines {
            rebuilt.push_str(&line);
            rebuilt.push('\n');
        }
        atomic_write(&path, rebuilt.as_bytes())
            .map_err(|error| format!("repair {} failed: {error}", path.display()))?;
    }

    Ok((events, repaired_torn_tail))
}

pub fn event(run_id: &str, name: &str, fields: Value) -> Value {
    let mut object = serde_json::Map::new();
    object.insert("ts_unix_ms".to_string(), json!(now_unix_ms()));
    object.insert("run_id".to_string(), json!(run_id));
    object.insert("event".to_string(), json!(name));
    if let Value::Object(fields) = fields {
        for (key, value) in fields {
            object.insert(key, value);
        }
    }
    Value::Object(object)
}

/// SHA-256 of a file's raw bytes.
pub fn file_sha256(path: &Path) -> Result<String, String> {
    let bytes =
        fs::read(path).map_err(|error| format!("read {} failed: {error}", path.display()))?;
    Ok(sha256_hex(&bytes))
}

/// Atomically persist bytes and return their SHA-256 digest.
pub fn write_durable(path: &Path, bytes: &[u8]) -> Result<String, String> {
    atomic_write(path, bytes)
        .map_err(|error| format!("write {} failed: {error}", path.display()))?;
    Ok(sha256_hex(bytes))
}

/// Check that a state directory is fresh enough for a new `run-campaign`.
pub fn ensure_fresh_state_dir(root: &Path) -> Result<(), String> {
    if root.exists() {
        if !root.is_dir() {
            return Err(format!(
                "state path {} exists and is not a directory",
                root.display()
            ));
        }
        let mut entries =
            fs::read_dir(root).map_err(|error| format!("read state dir failed: {error}"))?;
        #[cfg(windows)]
        let mut entries = entries.by_ref().filter(|entry| {
            !entry
                .as_ref()
                .is_ok_and(|entry| entry.file_name() == LOCK_FILE)
        });
        if entries.next().is_some() {
            return Err(format!(
                "state dir {} is not empty; use resume-campaign for an existing campaign",
                root.display()
            ));
        }
        Ok(())
    } else {
        fs::create_dir_all(root).map_err(|error| format!("create state dir failed: {error}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn checkpoint_envelope_detects_tampering() {
        let payload = json!({"campaign_id": "c1", "tasks": []});
        let mut envelope = seal_checkpoint(&payload);
        assert_eq!(verify_checkpoint_envelope(&envelope).unwrap(), payload);
        envelope["payload"]["campaign_id"] = json!("tampered");
        let error = verify_checkpoint_envelope(&envelope).unwrap_err();
        assert!(error.contains("digest mismatch"), "{error}");
    }

    #[test]
    fn run_status_and_task_state_predicates_are_explicit() {
        assert!(is_terminal_run_status(RUN_COMPLETED));
        assert!(!is_terminal_run_status(RUN_TIME_BUDGET_EXHAUSTED));
        assert!(is_terminal_task_state(STATUS_FAILED));
        assert!(is_terminal_task_state(STATUS_BARRIER_SKIPPED));
        assert!(!is_terminal_task_state(STATUS_IN_PROGRESS));
    }
}
