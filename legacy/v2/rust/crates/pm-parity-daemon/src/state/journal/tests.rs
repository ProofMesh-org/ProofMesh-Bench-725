use super::*;
use crate::fsio::sha256_hex;
use crate::state::{
    append_event, read_and_repair_events, StoredLimits, RUN_CANDIDATE_BUDGET_EXHAUSTED,
    STATUS_IN_PROGRESS,
};
use crate::{resume_campaign, CampaignSpec};
use std::fs;
use std::sync::atomic::{AtomicUsize, Ordering};

#[cfg(unix)]
use std::os::unix::fs::symlink;

struct Fixture {
    layout: StateLayout,
    payload: CheckpointPayload,
    writer: CheckpointWriter,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.layout.root).unwrap();
    }
}

impl Fixture {
    fn new(count: usize, budget: usize) -> Self {
        static ID: AtomicUsize = AtomicUsize::new(0);
        let layout = StateLayout::new(&std::env::temp_dir().join(format!(
            "pm-checkpoint-{}-{}",
            std::process::id(),
            ID.fetch_add(1, Ordering::Relaxed)
        )));
        fs::create_dir(&layout.root).unwrap();
        let subtasks = (0..count)
            .map(|index| {
                json!({
                    "subtask_id": format!("item-{index:06}"), "kind": "dual_rep",
                    "candidate_cost": 1, "fixture_path": "never-executed.json",
                    "target_domain": "FunctionFieldLargeShift",
                })
            })
            .collect::<Vec<_>>();
        let raw = json!({
            "schema_version": 1, "campaign_id": "budget-max", "candidate_budget": budget,
            "tasks": [{
                "task_id": "budget", "family_id": "budget-family",
                "parity_class": "level_of_dist_gt_half",
                "route_description": "finite combinatorial parallelogram identity on a rectangular grid",
                "subtasks": subtasks,
            }],
        }).to_string();
        fs::write(layout.spec(), &raw).unwrap();
        let spec = CampaignSpec::parse(&raw).unwrap();
        let payload = CheckpointPayload::initial(
            &spec,
            &sha256_hex(raw.as_bytes()),
            &StoredLimits {
                max_seconds: 3600,
                max_memory_mb: 512,
            },
            1,
        );
        layout.persist_checkpoint(&payload).unwrap();
        let writer = CheckpointWriter::new(&payload);
        Self {
            layout,
            payload,
            writer,
        }
    }

    fn complete(&mut self, index: usize) {
        self.commit_completion(index, "1".repeat(64));
    }

    fn complete_with_result(&mut self, index: usize) -> std::path::PathBuf {
        let task = &self.payload.tasks[0];
        let path = self.layout.resolve(&StateLayout::result_rel(
            &task.task_id,
            &task.subtasks[index].subtask_id,
        ));
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let bytes = format!(r#"{{"index":{index}}}"#);
        fs::write(&path, &bytes).unwrap();
        self.commit_completion(index, sha256_hex(bytes.as_bytes()));
        path
    }

    fn commit_completion(&mut self, index: usize, digest: String) {
        let item = &mut self.payload.tasks[0].subtasks[index];
        item.state = STATUS_COMPLETED.into();
        item.result_rel_path = Some(StateLayout::result_rel("budget", &item.subtask_id));
        item.result_sha256 = Some(digest);
        item.completed_at_unix_ms = Some(1);
        self.writer
            .commit(
                &self.layout,
                &mut self.payload,
                Transition::CompletedSubtask(0, index),
            )
            .unwrap();
    }

    fn assert_restored(&self) {
        let mut expected = self.payload.clone();
        expected.refresh_counters();
        let expected = serde_json::to_value(expected).unwrap();
        assert_eq!(serde_json::to_value(&self.payload).unwrap(), expected);
        let restored = self.layout.load_checkpoint().unwrap();
        assert_eq!(serde_json::to_value(restored).unwrap(), expected);
    }
}

#[test]
fn checkpoint_bytes_scale_with_queue_size_and_every_commit_reloads() {
    fn measure(count: usize) -> u64 {
        let mut fixture = Fixture::new(count, count);
        let checkpoint = fixture.layout.checkpoint();
        let mut bytes = fs::metadata(&checkpoint).unwrap().len();
        let mut previous = 0;
        let mut compactions = 0;
        for index in 0..count {
            fixture.complete(index);
            // Include every atomic publication and the newly written bytes
            // of each segment, including its base snapshot.
            bytes += fs::metadata(&checkpoint).unwrap().len();
            if fixture.layout.journal().exists() {
                let length = fs::metadata(fixture.layout.journal()).unwrap().len();
                bytes += length - previous;
                previous = length;
            } else {
                compactions += 1;
                previous = 0;
            }
            fixture.assert_restored();
        }
        assert!((1..=4).contains(&compactions));
        fixture.layout.persist_checkpoint(&fixture.payload).unwrap();
        assert!(!fixture.layout.journal().exists());
        fixture.assert_restored();
        let final_bytes = fs::metadata(checkpoint).unwrap().len();
        assert_eq!(final_bytes, if count == 128 { 58_604 } else { 116_076 });
        bytes + final_bytes
    }

    let small = measure(128);
    let large = measure(256);
    eprintln!("logical checkpoint bytes: 128={small}, 256={large}");
    // Same inputs as the full-snapshot baseline in #85.
    assert!(small < 6_785_832 && large < 26_842_920);
    assert!(2 * large < 5 * small, "128={small}, 256={large}");
}

#[test]
fn only_the_published_prefix_is_replayable_across_append_and_compaction() {
    let mut fixture = Fixture::new(32, 32);
    let checkpoint = fixture.layout.checkpoint();
    let journal = fixture.layout.journal();
    let original = fs::read(&checkpoint).unwrap();
    fixture.complete(0);
    let first = fs::read(&checkpoint).unwrap();
    fixture.complete(1);
    let second = fs::read(&checkpoint).unwrap();
    let segment = fs::read(&journal).unwrap();
    let count = || fixture.layout.load_checkpoint().unwrap().subtasks_completed;

    // Before the first head replacement even a synced segment is invisible.
    fs::write(&checkpoint, original).unwrap();
    assert_eq!(count(), 0);
    fs::write(&checkpoint, first).unwrap();
    fs::write(&journal, &segment[..segment.len() - 3]).unwrap();
    assert_eq!(count(), 1);
    fs::write(&journal, &segment).unwrap();
    assert_eq!(count(), 1);
    fs::write(&checkpoint, second).unwrap();
    assert_eq!(count(), 2);

    // Missing, truncated or syntactically valid but changed committed data
    // must never silently fall back to an earlier checkpoint.
    fs::remove_file(&journal).unwrap();
    assert!(fixture.layout.load_checkpoint().is_err());
    fs::write(&journal, &segment[..segment.len() - 1]).unwrap();
    assert!(fixture.layout.load_checkpoint().is_err());
    let mut damaged = segment.clone();
    let at = damaged
        .windows(64)
        .rposition(|bytes| bytes == [b'1'; 64])
        .unwrap();
    damaged[at] = b'2';
    fs::write(&journal, damaged).unwrap();
    assert!(fixture
        .layout
        .load_checkpoint()
        .unwrap_err()
        .contains("digest mismatch"));
    fs::write(&journal, segment).unwrap();

    let interval = fixture.writer.interval;
    for index in 2..interval - 1 {
        fixture.complete(index);
    }
    let retired = fs::read(&journal).unwrap();
    fixture.assert_restored();
    fixture.complete(interval - 1);
    assert!(!journal.exists());
    // Interruption after snapshot replacement, before journal cleanup.
    fs::write(&journal, retired).unwrap();
    fixture.assert_restored();
    fixture.complete(interval);
    fixture.assert_restored();
}

#[test]
fn task_boundaries_restore_success_failure_skip_and_budget_across_segments() {
    let mut fixture = Fixture::new(1, 8);
    let first = &fixture.payload.tasks[0];
    fixture.payload.tasks = (0..12)
        .map(|i| {
            let mut task = first.clone();
            task.task_id = format!("task-{i}");
            task
        })
        .collect();
    fixture.layout.persist_checkpoint(&fixture.payload).unwrap();
    fixture.writer = CheckpointWriter::new(&fixture.payload);
    let Fixture {
        layout,
        payload,
        writer,
    } = &mut fixture;
    for i in 0..payload.tasks.len() {
        payload.updated_at_unix_ms += 1;
        payload.peak_memory_mb += 1;
        payload.tasks[i].state = STATUS_IN_PROGRESS.into();
        writer.commit(layout, payload, Transition::Task(i)).unwrap();
        match i % 3 {
            0 => {
                payload.tasks[i].subtasks[0].state = STATUS_COMPLETED.into();
                writer
                    .commit(layout, payload, Transition::CompletedSubtask(i, 0))
                    .unwrap();
                payload.tasks[i].state = STATUS_COMPLETED.into();
                payload.tasks[i].request_rel_path = Some(format!("requests/task-{i}.json"));
            }
            1 => {
                payload.tasks[i].subtasks[0].state = STATUS_FAILED.into();
                payload.tasks[i].state = STATUS_FAILED.into();
                payload.tasks[i].error = Some("synthetic failure".into());
            }
            _ => payload.tasks[i].state = STATUS_BARRIER_SKIPPED.into(),
        }
        writer.commit(layout, payload, Transition::Task(i)).unwrap();
        assert_eq!(
            serde_json::to_value(layout.load_checkpoint().unwrap()).unwrap(),
            serde_json::to_value(&*payload).unwrap()
        );
    }
    assert_eq!(payload.promotion_requests, 4);
    assert_eq!(payload.tasks_failed, 4);
    assert_eq!(payload.tasks_skipped, 4);
    assert_eq!(payload.candidate_cost_spent, 4);
    fixture.assert_restored();
}

#[test]
fn campaign_rejects_overlapping_writers_until_lock_is_released() {
    use crate::{run_campaign, RunOptions};
    let fixture = Fixture::new(1, 1);
    let root = &fixture.layout.root;
    let options = RunOptions {
        max_seconds: 0,
        max_memory_mb: 512,
    };
    let fresh = root.join("fresh");
    fs::create_dir(&fresh).unwrap();
    let run = || run_campaign(&fixture.layout.spec(), &fresh, &options);
    let layout = StateLayout::new(&fresh);
    let lock = layout.try_lock().unwrap();
    let error = run().unwrap_err().message;
    assert!(error.contains("already locked"), "{error}");
    let error = resume_campaign(&fresh).unwrap_err().message;
    assert!(error.contains("already locked"), "{error}");
    drop(lock);
    run().unwrap();

    let lock = layout.try_lock().unwrap();
    let error = resume_campaign(&fresh).unwrap_err().message;
    assert!(error.contains("already locked"), "{error}");
    drop(lock);
    resume_campaign(&fresh).unwrap();
}

#[test]
fn resume_rejects_damaged_committed_result_before_recovery() {
    let mut fixture = Fixture::new(32, 32);
    fixture.payload.tasks[0].state = STATUS_IN_PROGRESS.into();
    for index in 0..31 {
        fixture.complete_with_result(index);
    }
    let path = fixture.complete_with_result(31);
    let layout = &fixture.layout;
    let original = fs::read(&path).unwrap();
    fs::write(layout.events(), br#"{"event":"subtask_comp"#).unwrap();
    let checkpoint = fs::read(layout.checkpoint()).unwrap();
    let journal = fs::read(layout.journal()).unwrap();
    let events = fs::read(layout.events()).unwrap();
    let assert_rejected = |reason: &str| {
        let error = resume_campaign(&layout.root).unwrap_err().message;
        assert!(error.contains("tasks/budget/item-000031.json"), "{error}");
        assert!(error.contains(reason), "{error}");
        assert_eq!(fs::read(layout.checkpoint()).unwrap(), checkpoint);
        assert_eq!(fs::read(layout.journal()).unwrap(), journal);
        assert_eq!(fs::read(layout.events()).unwrap(), events);
        assert!(!layout.hashes().exists());
        assert!(!layout.report().exists());
        assert!(!layout.root.join("requests").exists());
    };

    fs::remove_file(&path).unwrap();
    assert_rejected("integrity");
    fs::create_dir(&path).unwrap();
    assert_rejected("regular file");
    fs::remove_dir(&path).unwrap();
    fs::write(&path, &original[..original.len() - 1]).unwrap();
    assert_rejected("digest mismatch");
    fs::write(&path, &original).unwrap();
    assert_eq!(resume_campaign(&layout.root).unwrap().promotion_requests, 1);
}

#[cfg(unix)]
#[test]
fn resume_rejects_task_directory_symlinks_before_recovery() {
    fn assert_rejected(replace_tasks_dir: bool) {
        let mut fixture = Fixture::new(32, 32);
        let result = fixture.complete_with_result(0);
        let layout = &fixture.layout;
        let result_bytes = fs::read(&result).unwrap();
        let checkpoint = fs::read(layout.checkpoint()).unwrap();
        let journal = fs::read(layout.journal()).unwrap();
        fs::write(layout.events(), b"recovery sentinel\n").unwrap();
        let events = fs::read(layout.events()).unwrap();
        let external = layout.root.with_extension("external");
        fs::create_dir_all(&external).unwrap();

        if replace_tasks_dir {
            let external_task = external.join("budget");
            fs::create_dir_all(&external_task).unwrap();
            fs::write(external_task.join("item-000000.json"), &result_bytes).unwrap();
            fs::remove_dir_all(layout.root.join("tasks")).unwrap();
            symlink(&external, layout.root.join("tasks")).unwrap();
        } else {
            let external_result = external.join("item-000000.json");
            fs::write(&external_result, &result_bytes).unwrap();
            fs::remove_dir_all(layout.task_dir("budget")).unwrap();
            symlink(&external, layout.task_dir("budget")).unwrap();
        }

        let error = resume_campaign(&layout.root).unwrap_err().message;
        assert!(error.contains("integrity"), "{error}");
        assert_eq!(fs::read(layout.checkpoint()).unwrap(), checkpoint);
        assert_eq!(fs::read(layout.journal()).unwrap(), journal);
        assert_eq!(fs::read(layout.events()).unwrap(), events);
        assert!(!layout.hashes().exists());
        assert!(!layout.report().exists());
        assert!(!layout.root.join("requests").exists());

        fs::remove_dir_all(external).unwrap();
    }

    assert_rejected(true);
    assert_rejected(false);
}

#[test]
fn resume_checks_committed_results_of_terminal_tasks() {
    let mut fixture = Fixture::new(1, 1);
    let path = fixture.complete_with_result(0);
    fixture.payload.tasks[0].state = STATUS_COMPLETED.into();
    fixture.payload.refresh_counters();
    let layout = &fixture.layout;
    layout.persist_checkpoint(&fixture.payload).unwrap();
    let checkpoint = fs::read(layout.checkpoint()).unwrap();
    fs::write(path, br#"{"index":9}"#).unwrap();

    let error = resume_campaign(&layout.root).unwrap_err().message;
    assert!(error.contains("digest mismatch"), "{error}");
    assert_eq!(fs::read(layout.checkpoint()).unwrap(), checkpoint);
    assert!(!layout.events().exists());
    assert!(!layout.hashes().exists());
}

#[test]
fn resume_repairs_events_once_without_charging_or_restarting_committed_items() {
    let mut fixture = Fixture::new(32, 2);
    fixture.payload.tasks[0].state = STATUS_IN_PROGRESS.into();
    fixture.complete_with_result(0);
    append_event(
        &fixture.layout,
        json!({
            "event": "subtask_completed", "task_id": "budget", "subtask_id": "item-000000"
        }),
    )
    .unwrap();
    fixture.complete_with_result(1);
    File::options()
        .append(true)
        .open(fixture.layout.events())
        .unwrap()
        .write_all(br#"{"event":"subtask_comp"#)
        .unwrap();
    File::options()
        .append(true)
        .open(fixture.layout.journal())
        .unwrap()
        .write_all(br#"{"sequence":2,"change":"#)
        .unwrap();
    for _ in 0..2 {
        let result = resume_campaign(&fixture.layout.root).unwrap();
        assert_eq!(result.status, RUN_CANDIDATE_BUDGET_EXHAUSTED);
        assert_eq!(result.candidate_cost_spent, 2);
        assert_eq!(result.subtasks_completed, 2);
        assert!(!fixture.layout.journal().exists());
    }
    let (events, repaired) = read_and_repair_events(&fixture.layout).unwrap();
    assert!(!repaired);
    assert!(events.iter().all(|e| e["event"] != "subtask_start"));
    assert_eq!(
        events
            .iter()
            .filter(|e| e["event"] == "subtask_resumed_skip")
            .count(),
        4
    );
    let completed: Vec<_> = events
        .iter()
        .filter(|e| e["event"] == "subtask_completed")
        .collect();
    assert_eq!(completed.len(), 2);
    assert_eq!(completed[1]["subtask_id"], "item-000001");
    assert_eq!(completed[1]["compensated"], true);
}
