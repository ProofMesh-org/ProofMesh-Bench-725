//! Single-writer checkpoint journal. A segment starts with a compact snapshot,
//! then one JSON line per transition. Sync the line before publishing its
//! length and running digest in the atomic checkpoint envelope. Recovery
//! ignores even a complete line past that boundary and rejects a short prefix.

use super::{
    seal_checkpoint, CheckpointPayload, StateLayout, SubtaskState, TaskState,
    STATUS_BARRIER_SKIPPED, STATUS_COMPLETED, STATUS_FAILED,
};
use crate::fsio::{atomic_write, atomic_write_json};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::borrow::Cow;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Write};

#[cfg(test)]
mod tests;

/// A task is checkpointed at most twice (barrier and terminal state). Only
/// successful subtask commits occur inside the potentially long inner loop.
#[derive(Clone, Copy)]
pub(crate) enum Transition {
    Task(usize),
    CompletedSubtask(usize, usize),
}

#[derive(Serialize, Deserialize)]
enum Change<'a> {
    Task(Cow<'a, TaskState>),
    CompletedSubtask(usize, Cow<'a, SubtaskState>),
}

#[derive(Serialize, Deserialize)]
struct Delta<'a> {
    sequence: usize,
    updated_at_unix_ms: u64,
    peak_memory_mb: u64,
    task_index: usize,
    change: Change<'a>,
}

#[derive(Serialize, Deserialize)]
struct Head {
    records: usize,
    bytes: u64,
    sha256: String,
}

#[derive(Default)]
struct Segment {
    records: usize,
    bytes: u64,
    hash: Sha256,
}

impl Segment {
    fn push(&mut self, layout: &StateLayout, value: &impl Serialize) -> Result<(), String> {
        let mut line = serde_json::to_vec(value).map_err(|e| e.to_string())?;
        line.push(b'\n');
        let path = layout.journal();
        if self.records == 0 {
            // The previous checkpoint is a self-contained snapshot. Any
            // leftover journal belongs to a retired or unpublished segment.
            atomic_write(&path, &line).map_err(|e| format!("start checkpoint journal: {e}"))?;
        } else {
            let mut file = File::options()
                .append(true)
                .open(&path)
                .map_err(|e| format!("open checkpoint journal: {e}"))?;
            if file.metadata().map_err(|e| e.to_string())?.len() != self.bytes {
                return Err("checkpoint journal length changed during run".into());
            }
            file.write_all(&line)
                .and_then(|()| file.sync_all())
                .map_err(|e| format!("append checkpoint journal: {e}"))?;
        }
        self.records += 1;
        self.bytes += line.len() as u64;
        self.hash.update(&line);
        let head = Head {
            records: self.records,
            bytes: self.bytes,
            sha256: format!("{:x}", self.hash.clone().finalize()),
        };
        atomic_write_json(
            &layout.checkpoint(),
            &seal_checkpoint(&json!({"journal": head})),
        )
        .map_err(|e| format!("publish checkpoint journal: {e}"))
    }
}

pub(crate) struct CheckpointWriter {
    interval: usize,
    segment: Segment,
}

impl CheckpointWriter {
    /// Start each invocation from a full snapshot, including after replay.
    /// A fixed batch size would still serialize O(n²) bytes as queues grow.
    /// Scale the interval to bound the number of full rewrites per run.
    pub(crate) fn new(payload: &CheckpointPayload) -> Self {
        let transitions: usize = payload
            .tasks
            .iter()
            .map(|task| 2 + task.subtasks.len())
            .sum();
        Self {
            // Small queues cost less to snapshot directly than to journal.
            interval: if transitions <= 16 {
                1
            } else {
                transitions.div_ceil(4)
            },
            segment: Segment::default(),
        }
    }

    /// Called once for each new transition. A failed commit aborts the run,
    /// before the matching audit event or the next subtask can start.
    pub(crate) fn commit(
        &mut self,
        layout: &StateLayout,
        payload: &mut CheckpointPayload,
        transition: Transition,
    ) -> Result<(), String> {
        let (task_index, change) = match transition {
            Transition::Task(i) => {
                let task = &payload.tasks[i];
                match task.state.as_str() {
                    STATUS_COMPLETED => {
                        payload.tasks_completed += 1;
                        payload.promotion_requests += u64::from(task.request_rel_path.is_some());
                    }
                    STATUS_BARRIER_SKIPPED => payload.tasks_skipped += 1,
                    STATUS_FAILED => payload.tasks_failed += 1,
                    _ => {}
                }
                (i, Change::Task(Cow::Borrowed(task)))
            }
            Transition::CompletedSubtask(i, j) => {
                let subtask = &payload.tasks[i].subtasks[j];
                payload.subtasks_completed += 1;
                payload.candidate_cost_spent = payload
                    .candidate_cost_spent
                    .saturating_add(subtask.candidate_cost);
                (i, Change::CompletedSubtask(j, Cow::Borrowed(subtask)))
            }
        };
        if self.segment.records + 1 >= self.interval {
            layout.persist_checkpoint(payload)?;
            self.segment = Segment::default();
            return Ok(());
        }
        if self.segment.records == 0 {
            return self.segment.push(layout, payload);
        }
        let delta = Delta {
            sequence: self.segment.records,
            updated_at_unix_ms: payload.updated_at_unix_ms,
            peak_memory_mb: payload.peak_memory_mb,
            task_index,
            change,
        };
        self.segment.push(layout, &delta)
    }
}

pub(super) fn replay(layout: &StateLayout, head: &Value) -> Result<CheckpointPayload, String> {
    let head: Head = serde_json::from_value(head.clone())
        .map_err(|e| format!("invalid checkpoint journal head: {e}"))?;
    let file = File::open(layout.journal()).map_err(|e| format!("open checkpoint journal: {e}"))?;
    let mut reader = BufReader::new(file.take(head.bytes));
    let mut line = Vec::new();
    let mut hash = Sha256::new();
    let mut next = |line: &mut Vec<u8>| -> Result<(), String> {
        line.clear();
        reader
            .read_until(b'\n', line)
            .map_err(|e| format!("read checkpoint journal: {e}"))?;
        if !line.ends_with(b"\n") {
            return Err("truncated checkpoint journal".into());
        }
        hash.update(line);
        Ok(())
    };
    next(&mut line)?;
    let mut payload: CheckpointPayload = serde_json::from_slice(&line)
        .map_err(|e| format!("invalid checkpoint journal snapshot: {e}"))?;
    for sequence in 1..head.records {
        next(&mut line)?;
        let delta: Delta = serde_json::from_slice(&line)
            .map_err(|e| format!("invalid checkpoint delta {sequence}: {e}"))?;
        if delta.sequence != sequence {
            return Err(format!("checkpoint delta out of order at {sequence}"));
        }
        let task = payload
            .tasks
            .get_mut(delta.task_index)
            .ok_or("checkpoint delta references a missing task")?;
        match delta.change {
            Change::Task(state) if task.task_id == state.task_id => *task = state.into_owned(),
            Change::CompletedSubtask(index, state) => {
                let subtask = task
                    .subtasks
                    .get_mut(index)
                    .ok_or("checkpoint delta references a missing subtask")?;
                if subtask.subtask_id != state.subtask_id
                    || subtask.kind != state.kind
                    || subtask.candidate_cost != state.candidate_cost
                    || subtask.state == STATUS_COMPLETED
                    || state.state != STATUS_COMPLETED
                {
                    return Err("invalid checkpoint subtask transition".into());
                }
                *subtask = state.into_owned();
            }
            _ => return Err("checkpoint delta task mismatch".into()),
        }
        payload.updated_at_unix_ms = delta.updated_at_unix_ms;
        payload.peak_memory_mb = delta.peak_memory_mb;
    }
    if head.records == 0
        || !reader.buffer().is_empty()
        || reader.get_ref().limit() != 0
        || format!("{:x}", hash.finalize()) != head.sha256
    {
        return Err("checkpoint journal length or digest mismatch".into());
    }
    payload.refresh_counters();
    Ok(payload)
}
