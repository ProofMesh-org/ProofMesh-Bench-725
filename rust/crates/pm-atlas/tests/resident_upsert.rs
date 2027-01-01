//! In-memory consistency checks for incremental Atlas updates (Bench #179).
use pm_atlas::{ResidentEngine, ResidentQuery, SearchDocument};
use serde_json::{json, to_value, Value};

fn doc(id: &str, slot: &str, title: &str) -> SearchDocument {
    serde_json::from_value(json!({
        "doc_id": id, "slot_id": slot, "title": title, "summary": "",
        "kind": "lean_decl", "source_path": "", "line_no": 1, "sha256": "",
        "conditionality": "unconditional", "verification_status": "verified",
        "trust_state": "verified", "has_sorry": false, "primitive_only": false,
    }))
    .unwrap()
}

fn query(e: &ResidentEngine, text: &str, slot: Option<&str>, strict: bool) -> Value {
    let mut result = to_value(e.query(&ResidentQuery {
        query: text.to_string(),
        slot: slot.map(str::to_owned),
        unconditional_only: strict,
        include_drafts: true,
        include_barriers: true,
        limit: 50,
        ..Default::default()
    }))
    .unwrap();
    result.as_object_mut().unwrap().remove("elapsed_us");
    result
}

#[test]
fn new_dependencies_and_retracted_refutations() {
    let mut root = doc("Root", "s", "root");
    root.trust_state = "refuted".into();
    let mut child = doc("Child", "s", "child");
    child.depends_on.push("Root".into());
    let mut leaf = doc("Leaf", "s", "leaf");
    leaf.derived_from.push("Child".into());
    let mut explicit = doc("Manual", "s", "manual");
    explicit.needs_recheck = true;
    explicit.invalidated_by = vec!["editor".into()];
    explicit.depends_on.push("Leaf".into());
    let e = ResidentEngine::from_documents(vec![root.clone(), leaf, explicit]);
    e.upsert(child).unwrap();
    assert_eq!(query(&e, "Child", None, true)["returned"], 0);
    assert_eq!(e.impact("Leaf")["invalidated_by"], json!(["Root"]));
    root.trust_state = "verified".into();
    e.upsert(root).unwrap();
    assert_eq!(query(&e, "Child", None, true)["returned"], 1);
    assert_eq!(e.impact("Leaf")["needs_recheck"], false);
    assert_eq!(e.impact("Manual")["invalidated_by"], json!(["editor"]));
}

#[test]
fn a_new_target_may_already_have_a_refutation() {
    let mut source = doc("Before", "s", "first");
    source.refutes.push("Late".into());
    let e = ResidentEngine::from_documents(vec![source]);
    e.upsert(doc("Late", "s", "second")).unwrap();
    assert_eq!(query(&e, "Late", None, true)["returned"], 0);
    let mut extra = doc("After", "s", "third");
    extra.refutes.push("Late".into());
    e.upsert(extra).unwrap();
    assert_eq!(
        e.impact("Late")["invalidated_by"],
        json!(["After", "Before"])
    );
    e.upsert(doc("Before", "s", "restored")).unwrap();
    assert_eq!(e.impact("Late")["invalidated_by"], json!(["After"]));
}

#[test]
fn slot_and_exact_spelling_select_only_one_document() {
    let old = doc("Topology.Chart", "old", "original");
    let new = doc("Topology.Chart", "new", "sibling");
    let e = ResidentEngine::from_documents(vec![old, new]);
    e.upsert(doc("Topology.Chart", "old", "revised")).unwrap();
    assert_eq!(
        query(&e, "", Some("new"), false)["hits"][0]["title"],
        "sibling"
    );
    e.upsert(doc("topology.chart", "new", "casefold")).unwrap();
    assert_eq!(e.stats().doc_count, 3);
    assert_eq!(query(&e, "", Some("new"), false)["returned"], 2);
}

#[test]
fn replacing_a_slot_keeps_sibling_edges() {
    let mut a = doc("A.b", "one", "first");
    a.depends_on.push("Parent".into());
    let mut b = doc("A.b", "two", "second");
    b.depends_on.push("Other".into());
    let e = ResidentEngine::from_documents(vec![a, b.clone()]);
    b.depends_on = vec!["Another".into()];
    e.upsert(b).unwrap();
    assert_eq!(e.stats().edge_count, 2);
    assert_eq!(e.impact("Parent")["impacted_count"], 1);
    assert_eq!(e.impact("Other")["impacted_count"], 0);
}

#[test]
fn postings_remove_stale_words_and_preserve_high_frequency_ranking() {
    let docs = (0..4100)
        .map(|n| doc(&format!("item{n}"), "s", "frequent"))
        .collect();
    let e = ResidentEngine::from_documents(docs);
    e.upsert(doc("late", "s", "frequent frequent obsolete"))
        .unwrap();
    assert_eq!(
        query(&e, "frequent", None, false)["hits"][0]["doc_id"],
        "late"
    );
    e.upsert(doc("late", "s", "replacement")).unwrap();
    assert_eq!(query(&e, "obsolete", None, false)["returned"], 0);
}

#[test]
fn ambiguous_refutation_cannot_leak_earlier_slots_into_strict_results() {
    let aliases = [
        doc("A.b", "one", "first"),
        doc("A.b", "two", "second"),
        doc("a.B", "two", "third"),
    ];
    let mut revoke = doc("Counter", "s", "counter");
    revoke.refutes.push("A.b".into());
    for incremental in [false, true] {
        let mut docs = aliases.to_vec();
        docs.push(doc("Other", "s", "unrelated"));
        if !incremental {
            docs.push(revoke.clone());
        }
        let e = ResidentEngine::from_documents(docs);
        if incremental {
            e.upsert(revoke.clone()).unwrap();
        }
        for slot in ["one", "two"] {
            assert_eq!(query(&e, "", Some(slot), true)["returned"], 0);
            for hit in query(&e, "", Some(slot), false)["hits"].as_array().unwrap() {
                assert_eq!(hit["invalidated_by"], json!(["Counter"]));
            }
        }
        assert_eq!(query(&e, "Other", None, true)["returned"], 1);
        e.upsert(doc("Counter", "s", "restored")).unwrap();
        assert_eq!(query(&e, "", Some("one"), true)["returned"], 1);
        assert_eq!(query(&e, "", Some("two"), true)["returned"], 2);
    }
}

#[test]
fn successive_upserts_match_ordered_rebuilds() {
    let mut seed = 179u32;
    let mut roll = |n| {
        seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
        (seed >> 8) as usize % n
    };
    const IDS: [&str; 6] = ["A.b", "a.B", "Target", "Root", "Leaf", "Other"];
    let mut docs: Vec<SearchDocument> = vec![];
    let live = ResidentEngine::from_documents(vec![]);
    for step in 0..96 {
        let mut d = doc(
            IDS[roll(6)],
            ["one", "two"][roll(2)],
            &format!("word{step}"),
        );
        d.kind = ["lean_decl", "lemma", "ledger_failure"][roll(3)].into();
        d.trust_state = ["verified", "reviewed", "draft", "refuted"][roll(4)].into();
        for links in [
            &mut d.depends_on,
            &mut d.derived_from,
            &mut d.refutes,
            &mut d.supersedes,
        ] {
            if roll(2) == 0 {
                links.push(IDS[roll(6)].into());
            }
        }
        if let Some(old) = docs
            .iter_mut()
            .find(|x| x.doc_id == d.doc_id && x.slot_id == d.slot_id)
        {
            *old = d.clone();
        } else {
            docs.push(d.clone());
        }
        let stats = live.upsert(d).unwrap();
        assert_eq!(stats.generation, 2 + step);
        let full = ResidentEngine::from_documents(docs.clone());
        let mut expected = full.stats();
        expected.generation = stats.generation;
        expected.last_refresh_ms = stats.last_refresh_ms;
        assert_eq!(
            to_value(stats).unwrap(),
            to_value(expected).unwrap(),
            "step {step}"
        );
        for id in IDS {
            assert_eq!(live.impact(id), full.impact(id), "step {step}, {id}");
        }
        for (word, slot, strict) in [
            ("", None, false),
            ("", None, true),
            ("A.b", Some("one"), false),
            ("Root", Some("two"), false),
            ("word0", None, false),
        ] {
            assert_eq!(
                query(&live, word, slot, strict),
                query(&full, word, slot, strict),
                "step {step}, {word}"
            );
        }
    }
}
