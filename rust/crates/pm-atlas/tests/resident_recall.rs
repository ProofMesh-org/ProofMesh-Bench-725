//! Synthetic, offline retrieval regressions. No external KB or evaluation labels.
use pm_atlas::{ResidentEngine, ResidentQuery, SearchDocument, STATUS_ZERO_DIRECT_HITS};
use serde_json::json;

fn card(id: &str, title: &str, tags: &[&str], text: &str) -> SearchDocument {
    serde_json::from_value(json!({
        "doc_id": id, "kind": "lemma", "title": title, "summary": "",
        "slot_id": "example", "source_path": "example.json", "line_no": 1, "sha256": "",
        "conditionality": "unconditional", "verification_status": "verified",
        "trust_state": "verified", "has_sorry": false, "primitive_only": false,
        "tags": tags, "search_text": format!("{id} {title} {} {text}", tags.join(" ")),
    }))
    .unwrap()
}

fn query(text: &str) -> ResidentQuery {
    ResidentQuery {
        query: text.into(),
        include_barriers: true,
        limit: 5,
        ..Default::default()
    }
}

fn expanded_index(target: SearchDocument, context: &str) -> ResidentEngine {
    // Make even the filler bigrams known, without putting the topic in the filler.
    let mut docs = vec![target];
    for (i, fragment) in pm_atlas::resident::tokenize_text(context)
        .iter()
        .enumerate()
    {
        docs.push(card(&format!("note-{i}"), "Notes", &[], fragment));
    }
    // Many unrelated records plus one verbose survey with repeated incidental terms.
    for i in 0..128 {
        docs.push(card(&format!("other-{i}"), "Unrelated", &[], "Independent"));
    }
    docs.push(card(
        "survey",
        "Overview",
        &[],
        &"有限 已知 得到 怎样 是否 可以 验证 情形 ".repeat(500),
    ));
    ResidentEngine::from_documents(docs)
}

#[test]
fn multilingual_topics_survive_vocabulary_growth() {
    let examples = [
        (
            ["紧致性", "开覆盖"],
            "已知紧致性，在一般拓扑空间里怎样才能从任意开覆盖中抽出有限个集合并验证是否仍能覆盖全空间？",
            "已知 在一般拓扑空间里怎样才能从任意 中抽出有限个集合并验证是否仍能覆盖全空间",
        ),
        (
            ["Haar", "平移不变"],
            "已知局部紧群上的 Haar 测度满足平移不变，怎样验证这种情形是否可以得到唯一性结论？",
            "已知局部紧群上的 测度满足 怎样验证这种情形是否可以得到唯一性结论",
        ),
    ];
    for (tags, text, context) in examples {
        let target = card("relevant", "A structural criterion", &tags, "");
        let engine = expanded_index(target, context);
        let response = engine.query(&query(text));
        assert_eq!(
            response.hits.first().map(|h| h.doc_id.as_str()),
            Some("relevant"),
            "{text}"
        );
    }
}

#[test]
fn incidental_body_overlap_does_not_answer_an_unrelated_question() {
    let text = "有限 已知 得到 怎样 是否 可以 验证 情形 类别 子集 等价 轨道 有界 范数 算子 连续 紧致 线性 谱系 维数";
    let engine = expanded_index(card("note", "Sparse notes", &[], "轨道"), text);
    assert_eq!(
        engine.query(&query(text)).retrieval_status,
        STATUS_ZERO_DIRECT_HITS
    );
}

#[test]
fn one_label_cannot_supply_two_independent_topics() {
    let context = "一般数学文献讨论复杂代数对象何时具有唯一分解结论以及可能出现哪些意外情况";
    let search = |tags: &[&str]| {
        let engine = expanded_index(card("partial", "拓扑空间", tags, ""), context);
        engine.query(&query(&format!("拓扑空间 {context}")))
    };
    // Same ID, title and query. Only distinct, disjoint labels supply the boost.
    assert_eq!(search(&["拓扑", "空间"]).hits[0].doc_id, "partial");
    for tags in [
        ["拓扑空间", "拓扑"],
        ["拓扑空间", "拓扑空间"],
        ["空间", "拓扑空间"],
        ["拓扑空", "空间"],
    ] {
        assert!(search(&tags).hits.is_empty(), "{tags:?}");
    }
}

#[test]
fn exact_lean_names_win_even_when_normal_tokenization_drops_them() {
    let mut target = card("R.x", "Projection", &[], "");
    target.kind = "lean_decl".into();
    let mut hidden = card("R.y", "Hidden", &[], "");
    hidden.trust_state = "draft".into();
    let engine = ResidentEngine::from_documents(vec![target, hidden]);
    assert_eq!(
        engine
            .query(&query("R.x"))
            .hits
            .first()
            .map(|h| h.doc_id.as_str()),
        Some("R.x")
    );
    assert!(engine.query(&query("R.y")).hits.is_empty());
    assert!(engine.query(&query("R.z")).hits.is_empty());
}

#[test]
fn exact_id_beats_repetitions_and_respects_filters() {
    let name = "Geometry.Sphere.closedBall_subset";
    let mut target = card(name, "Embedding", &[], "");
    target.kind = "lean_decl".into();
    let mut other = card(
        "notes",
        &name.repeat(20),
        &[name, name, name],
        &name.repeat(50),
    );
    other.summary = format!("{name} ").repeat(10);
    let engine = ResidentEngine::from_documents(vec![target, other]);
    let mut q = query(name);
    q.limit = 1;
    let exact = engine.query(&q);
    assert_eq!(exact.hits[0].doc_id, name);
    assert_eq!(exact.total_matched, 2);
    assert_eq!(exact.returned, 1);
    q.kind = Some("lemma".into());
    assert_eq!(engine.query(&q).hits[0].doc_id, "notes");
}

#[test]
fn retagging_drops_old_terms_and_keeps_new_terms_searchable() {
    let engine = ResidentEngine::from_documents(vec![card("stable", "Notes", &["振荡积分"], "")]);
    assert_eq!(engine.query(&query("振荡积分")).returned, 1);
    engine
        .upsert(card("stable", "Notes", &["正交多项式"], ""))
        .unwrap();
    assert_eq!(
        engine.query(&query("振荡积分")).retrieval_status,
        STATUS_ZERO_DIRECT_HITS
    );
    assert_eq!(engine.query(&query("正交多项式")).hits[0].doc_id, "stable");
}

#[test]
fn two_words_do_not_override_a_long_unrelated_question() {
    // "normal" and "distribution" also occur outside probability.
    let target = card(
        "normal-distribution",
        "Normal distribution",
        &["normal", "distribution"],
        "",
    );
    let engine = expanded_index(target, "Notes");
    let q = query("Is every normal subgroup preserved under a distribution of automorphisms of a finite group?");
    assert_eq!(engine.query(&q).retrieval_status, STATUS_ZERO_DIRECT_HITS);
}

#[test]
fn updated_high_frequency_postings_keep_the_same_order_as_a_rebuild() {
    let mut docs: Vec<_> = (0..4200)
        .map(|i| card(&format!("record-{i}"), "Notes", &[], "dense"))
        .collect();
    let engine = ResidentEngine::from_documents(docs.clone());
    let replacement = card("record-4199", "Dense embedding", &["dense"], "");
    engine.upsert(replacement.clone()).unwrap();
    docs[4199] = replacement;
    let fresh = ResidentEngine::from_documents(docs);
    let mut q = query("dense");
    q.limit = 1;
    assert_eq!(fresh.query(&q).hits[0].doc_id, "record-4199");
    assert_eq!(
        engine.query(&q).hits[0].doc_id,
        fresh.query(&q).hits[0].doc_id
    );
}

#[test]
fn tag_pair_cannot_override_strict_trust_or_refutation() {
    let tags = ["紧致性", "开覆盖"];
    let question = "在一般拓扑空间里怎样利用紧致性把任意开覆盖化为有限子覆盖？";
    let context = "在一般拓扑空间里怎样利用 把任意 化为有限子覆盖";
    let mut stale = card("stale", "Local criterion", &tags, "");
    stale.depends_on.push("withdrawn".into());
    let engine = expanded_index(stale, context);
    let mut rejected = card("withdrawn", "Earlier result", &[], "");
    rejected.trust_state = "refuted".into();
    engine.upsert(rejected).unwrap();
    let mut draft = card("draft", "Draft", &tags, "");
    draft.trust_state = "draft".into();
    engine.upsert(draft).unwrap();
    let mut q = query(question);
    let visible = engine.query(&q);
    assert_eq!(visible.returned, 1);
    assert_eq!(visible.hits[0].doc_id, "stale");
    assert!(visible.hits[0].needs_recheck);
    q.unconditional_only = true;
    q.include_drafts = true;
    assert_eq!(engine.query(&q).retrieval_status, STATUS_ZERO_DIRECT_HITS);
}

#[test]
fn disjoint_tag_support_never_glues_across_unrelated_terms() {
    let context = "一般数学文献讨论复杂代数对象何时具有唯一分解结论以及可能出现哪些意外情况";
    let engine = expanded_index(
        card("partial", "拓扑空间", &["拓扑", "局部 空间"], ""),
        context,
    );
    let text = format!("拓扑 局部 霜雪 空间 {context}");
    // Even if both bigrams occur, dropping an unindexed one must not create a phrase.
    assert!(engine.query(&query(&text)).hits.is_empty());
}

#[test]
fn unrelated_qualifiers_do_not_turn_an_english_partial_into_a_hit() {
    let target = card(
        "normal-distribution",
        "Normal distribution",
        &["normal", "distribution"],
        "",
    );
    let engine = expanded_index(target, "Notes");
    assert!(engine
        .query(&query("normal subgroup distribution automorphisms"))
        .hits
        .is_empty());
}

#[test]
fn top_k_preserves_ties_counts_and_exact_matches() {
    let docs: Vec<_> = (0..120)
        .rev()
        .map(|i| card(&format!("item-{i:03}"), "Common title", &["bundle"], ""))
        .collect();
    let engine = ResidentEngine::from_documents(docs);
    let mut q = query("bundle");
    for limit in [1, 5, 50, 300] {
        q.limit = limit;
        let visible = engine.query(&q);
        assert_eq!(visible.total_matched, 120);
        assert_eq!(visible.returned, limit.min(50));
        for (i, hit) in visible.hits.iter().enumerate() {
            assert_eq!(hit.doc_id, format!("item-{i:03}"));
        }
    }
    let mut q = query("item-119");
    q.limit = 1;
    let visible = engine.query(&q);
    assert_eq!(visible.total_matched, 120);
    assert_eq!(visible.hits[0].doc_id, "item-119");
}

#[test]
fn lean_spelling_and_slot_disambiguate_folded_collisions() {
    let decl = |name: &str, slot: &str| {
        let mut doc = card(name, name, &[], "");
        doc.kind = "lean_decl".into();
        doc.slot_id = slot.into();
        doc.verification_status = "static_parsed".into();
        doc.trust_state = "reviewed".into();
        doc
    };
    let engine = ResidentEngine::from_documents(vec![
        decl("Topology.Chart", "old"),
        decl("Topology.chart", "old"),
        decl("Topology.Chart", "new"),
        decl("T.x", "old"),
        decl("T.X", "new"),
    ]);
    for (name, slot) in [
        ("Topology.Chart", "old"),
        ("Topology.chart", "old"),
        ("Topology.Chart", "new"),
        ("T.x", "old"),
        ("T.X", "new"),
    ] {
        let mut q = query(name);
        q.limit = 1;
        q.slot = Some(slot.to_owned());
        let response = engine.query(&q);
        assert_eq!(response.hits.first().map(|h| h.doc_id.as_str()), Some(name));
        assert_eq!(response.hits[0].slot_id, slot);
        q.unconditional_only = true;
        assert_eq!(engine.query(&q).returned, 0);
    }
}
