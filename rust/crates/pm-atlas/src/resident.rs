//! `pm-atlas` Rust 常驻倒排增量检索引擎（V3.0 / 1227 研究台核心）。
//!
//! 解决旧版“Python 读 JSON → 起子进程 → 重载全表扫描”的性能瓶颈，零新第三方 crate：
//! - 统一索引 Lean 声明、`kb/v3/` 10 类知识文档与内嵌 `pm-barrier-ledger` 障碍账本；
//! - 基于 `HashMap` 倒排索引 + 精确 ID/限定名哈希表 + 依赖图邻接表实现亚毫秒级检索；
//! - 严格区分 `unconditional` / `conditional` / `finite_numeric` / `counterexample` / `refuted`，
//!   杜绝把条件定理混标为无条件定理；
//! - 严格四态返回：`direct_hit` / `zero_direct_hits` / `kb_empty` / `query_failed`；
//! - `Arc<RwLock<ResidentSnapshot>>` 原子切换读视图，支持 `--stdio` 与回环 `--http` 双模常驻；
//! - 内置 `bench-resident` 压测子命令验证 10 万条 / 20 并发性能目标。

use crate::index::{build_atlas, CorpusRootSpec, IndexOptions};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{IpAddr, SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::thread;
use std::time::{Duration, Instant, UNIX_EPOCH};

const MIN_PARTIAL_EVIDENCE: f32 = 15.0;
const MAX_HTTP_BODY_BYTES: usize = 8 * 1024 * 1024;
const MAX_HTTP_CONNECTIONS: usize = 16;
const MAX_HTTP_LINE_BYTES: usize = 8 * 1024;
const MAX_HTTP_HEADER_BYTES: usize = 32 * 1024;
const MAX_HTTP_HEADERS: usize = 100;
const HTTP_IO_TIMEOUT: Duration = Duration::from_secs(10);
const HTTP_ACCEPT_POLL: Duration = Duration::from_millis(10);
const MAX_KB_FILE_BYTES: u64 = 2 * 1024 * 1024;
const SKIP_DIRS: [&str; 4] = [".git", ".lake", "target", "node_modules"];

/// 四态检索返回常量。
pub const STATUS_DIRECT_HIT: &str = "direct_hit";
pub const STATUS_ZERO_DIRECT_HITS: &str = "zero_direct_hits";
pub const STATUS_KB_EMPTY: &str = "kb_empty";
pub const STATUS_QUERY_FAILED: &str = "query_failed";

/// 统一可检索文档模型。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchDocument {
    pub doc_id: String,
    pub kind: String,
    pub title: String,
    pub summary: String,
    pub slot_id: String,
    pub source_path: String,
    pub line_no: u64,
    pub sha256: String,
    /// `unconditional` / `conditional` / `finite_numeric` / `counterexample` / `refuted` / `barrier`
    pub conditionality: String,
    pub verification_status: String,
    /// 四态可信度：`draft` / `reviewed` / `verified` / `refuted`。
    #[serde(default = "default_trust_state")]
    pub trust_state: String,
    /// 上游依赖被证伪或反驳时，由后台依赖传播自动置位。
    #[serde(default)]
    pub needs_recheck: bool,
    #[serde(default)]
    pub invalidated_by: Vec<String>,
    pub has_sorry: bool,
    pub primitive_only: bool,
    #[serde(default)]
    pub assumptions: Vec<String>,
    #[serde(default)]
    pub tags: Vec<String>,
    #[serde(default)]
    pub depends_on: Vec<String>,
    #[serde(default)]
    pub refutes: Vec<String>,
    #[serde(default)]
    pub supersedes: Vec<String>,
    #[serde(default)]
    pub derived_from: Vec<String>,
    /// 仅参与索引分词、不默认全量返回给 Agent 以节省 Token。
    #[serde(default, skip_serializing)]
    pub search_text: String,
}

impl SearchDocument {
    /// 严格无条件判定：除无前提、无 `sorry`、非猜想/障碍外，
    /// 必须已通过独立内核核验（`trust_state == "verified"`）且未受上游失活波及（`!needs_recheck`）。
    pub fn is_strict_unconditional(&self) -> bool {
        self.conditionality == "unconditional"
            && self.trust_state == "verified"
            && !self.needs_recheck
            && !self.has_sorry
            && self.assumptions.is_empty()
            && !matches!(
                self.kind.as_str(),
                "conjecture" | "barrier" | "counterexample" | "ledger_failure"
            )
    }

    pub fn is_barrier_like(&self) -> bool {
        matches!(
            self.kind.as_str(),
            "barrier" | "counterexample" | "ledger_failure"
        ) || matches!(self.conditionality.as_str(), "refuted" | "barrier")
    }

    fn all_edges(&self) -> Vec<(&'static str, &str)> {
        let mut out = Vec::with_capacity(
            self.depends_on.len()
                + self.refutes.len()
                + self.supersedes.len()
                + self.derived_from.len(),
        );
        for d in &self.depends_on {
            out.push(("depends_on", d.as_str()));
        }
        for r in &self.refutes {
            out.push(("refutes", r.as_str()));
        }
        for s in &self.supersedes {
            out.push(("supersedes", s.as_str()));
        }
        for v in &self.derived_from {
            out.push(("derived_from", v.as_str()));
        }
        out
    }
}

/// 查询请求参数。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ResidentQuery {
    #[serde(default)]
    pub query: String,
    #[serde(default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub conditionality: Option<String>,
    #[serde(default)]
    pub slot: Option<String>,
    #[serde(default)]
    pub tag: Option<String>,
    #[serde(default)]
    pub assumption: Option<String>,
    #[serde(default)]
    pub primitive_only: bool,
    #[serde(default)]
    pub unconditional_only: bool,
    #[serde(default = "default_true")]
    pub include_barriers: bool,
    /// 默认屏蔽未复核草稿，杜绝污染下游检索。
    #[serde(default)]
    pub include_drafts: bool,
    /// 最低可信度过滤：`draft` / `reviewed` / `verified`。
    #[serde(default)]
    pub min_trust: Option<String>,
    #[serde(default = "default_limit")]
    pub limit: usize,
}

fn default_trust_state() -> String {
    "draft".to_string()
}

fn trust_rank(state: &str) -> u8 {
    match state {
        "verified" => 3,
        "reviewed" => 2,
        "refuted" => 1,
        _ => 0,
    }
}

fn infer_trust_state(
    explicit: Option<&str>,
    verification_status: &str,
    conditionality: &str,
) -> String {
    if let Some(s) = explicit {
        match s {
            "draft" | "reviewed" | "verified" | "refuted" => return s.to_string(),
            _ => {}
        }
    }
    if conditionality == "refuted" || verification_status == "refuted" {
        return "refuted".to_string();
    }
    match verification_status {
        "verified" | "kernel_checked" => "verified".to_string(),
        "reviewed" | "accepted" | "static_parsed" => "reviewed".to_string(),
        _ => "draft".to_string(),
    }
}

fn default_true() -> bool {
    true
}

fn default_limit() -> usize {
    10
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NeighborSummary {
    pub doc_id: String,
    pub relation: String,
    pub kind: String,
    pub conditionality: String,
    pub title: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResidentHit {
    pub score: f32,
    pub doc_id: String,
    pub kind: String,
    pub title: String,
    pub summary: String,
    pub slot_id: String,
    pub source_path: String,
    pub line_no: u64,
    pub sha256: String,
    pub conditionality: String,
    pub verification_status: String,
    pub trust_state: String,
    pub needs_recheck: bool,
    pub invalidated_by: Vec<String>,
    pub has_sorry: bool,
    pub primitive_only: bool,
    pub assumptions: Vec<String>,
    pub tags: Vec<String>,
    pub neighbors: Vec<NeighborSummary>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResidentQueryResponse {
    pub ok: bool,
    pub retrieval_status: String,
    pub total_indexed: usize,
    pub total_matched: usize,
    pub returned: usize,
    pub elapsed_us: u64,
    pub hits: Vec<ResidentHit>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stop_loss_hint: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResidentStats {
    pub doc_count: usize,
    pub token_count: usize,
    pub lean_doc_count: usize,
    pub kb_doc_count: usize,
    pub ledger_doc_count: usize,
    pub edge_count: usize,
    pub generation: u64,
    pub last_refresh_ms: u64,
}

/// 不可变内存快照（支持读写锁无锁感并发热读与原子切换）。
struct ResidentSnapshot {
    docs: Vec<SearchDocument>,
    id_to_idx: HashMap<String, usize>,
    /// 同一小写键下可能有不同 Lean 拼写或多个槽位。仅为冲突键保留其余候选。
    id_alternates: HashMap<String, Vec<usize>>,
    /// 词元 -> `(doc_idx, weight)` 倒排表，权重降序，同权重按 `doc_idx` 升序。
    inverted: HashMap<String, Vec<(u32, f32)>>,
    /// 邻接表：出边（当前文档引用/反驳/取代的目标）。
    graph_out: HashMap<String, Vec<(String, String)>>,
    /// 邻接表：入边（其他文档引用/反驳/取代当前文档）。
    graph_in: HashMap<String, Vec<(String, String)>>,
    lean_doc_count: usize,
    kb_doc_count: usize,
    ledger_doc_count: usize,
    edge_count: usize,
    generation: u64,
    last_refresh_ms: u64,
}

fn posting_order(a: &(u32, f32), b: &(u32, f32)) -> std::cmp::Ordering {
    b.1.total_cmp(&a.1).then_with(|| a.0.cmp(&b.0))
}

impl ResidentSnapshot {
    fn from_docs(docs: Vec<SearchDocument>, generation: u64, last_refresh_ms: u64) -> Self {
        let mut id_to_idx: HashMap<String, usize> = HashMap::with_capacity(docs.len());
        let mut id_alternates: HashMap<String, Vec<usize>> = HashMap::new();
        let mut inverted: HashMap<String, Vec<(u32, f32)>> = HashMap::new();
        let mut graph_out: HashMap<String, Vec<(String, String)>> = HashMap::new();
        let mut graph_in: HashMap<String, Vec<(String, String)>> = HashMap::new();
        let mut lean_doc_count = 0usize;
        let mut kb_doc_count = 0usize;
        let mut ledger_doc_count = 0usize;
        let mut edge_count = 0usize;

        for (idx, doc) in docs.iter().enumerate() {
            if let Some(other) = id_to_idx.insert(doc.doc_id.to_lowercase(), idx) {
                id_alternates
                    .entry(doc.doc_id.to_lowercase())
                    .or_default()
                    .push(other);
            }
            match doc.kind.as_str() {
                "lean_decl" => lean_doc_count += 1,
                "ledger_failure" => ledger_doc_count += 1,
                _ => kb_doc_count += 1,
            }
            for (token, weight) in doc_token_weights(doc) {
                inverted
                    .entry(token)
                    .or_default()
                    .push((idx as u32, weight));
            }
            for (rel, target) in doc.all_edges() {
                if target.trim().is_empty() {
                    continue;
                }
                edge_count += 1;
                let t_low = target.to_lowercase();
                graph_out
                    .entry(doc.doc_id.to_lowercase())
                    .or_default()
                    .push((rel.to_string(), t_low.clone()));
                graph_in
                    .entry(t_low)
                    .or_default()
                    .push((rel.to_string(), doc.doc_id.to_lowercase()));
            }
        }

        // 按权重降序排列倒排表，确保高频词元也能快速取出高分 Top-K 候选并顺序访存。
        for postings in inverted.values_mut() {
            postings.sort_unstable_by(posting_order);
        }

        let mut snap = Self {
            docs,
            id_to_idx,
            id_alternates,
            inverted,
            graph_out,
            graph_in,
            lean_doc_count,
            kb_doc_count,
            ledger_doc_count,
            edge_count,
            generation,
            last_refresh_ms,
        };
        snap.recompute_invalidation();
        snap
    }

    /// 沿 `depends_on` / `derived_from` 反向边传递传播失活标记（`needs_recheck`）。
    ///
    /// 失活起点：
    /// 1. 自身 `trust_state == "refuted"` 的文档；
    /// 2. 被任意已复核/已核验（`reviewed`/`verified`）文档的 `refutes` 边指向的目标 `doc_id`。
    fn recompute_invalidation(&mut self) {
        let mut seeds: Vec<(String, String)> = Vec::new();
        for doc in &self.docs {
            if doc.trust_state == "refuted" {
                seeds.push((doc.doc_id.to_lowercase(), doc.doc_id.clone()));
            }
            if matches!(doc.trust_state.as_str(), "reviewed" | "verified") {
                for target in &doc.refutes {
                    if !target.trim().is_empty() {
                        seeds.push((target.to_lowercase(), doc.doc_id.clone()));
                    }
                }
            }
        }
        if seeds.is_empty() {
            return;
        }
        self.propagate_from_seeds(seeds);
    }

    fn propagate_from_seeds(&mut self, seeds: Vec<(String, String)>) {
        use std::collections::VecDeque;
        let mut queue: VecDeque<(String, String)> = seeds.into_iter().collect();
        let mut visited: HashSet<(String, String)> = HashSet::new();

        while let Some((node_key, source_id)) = queue.pop_front() {
            if !visited.insert((node_key.clone(), source_id.clone())) {
                continue;
            }
            if let Some(&idx) = self.id_to_idx.get(&node_key) {
                let d = &mut self.docs[idx];
                d.needs_recheck = true;
                if !d.invalidated_by.iter().any(|x| x == &source_id) {
                    d.invalidated_by.push(source_id.clone());
                    d.invalidated_by.sort();
                }
            }
            if let Some(in_edges) = self.graph_in.get(&node_key) {
                let downstream: Vec<String> = in_edges
                    .iter()
                    .filter(|(rel, _)| rel == "depends_on" || rel == "derived_from")
                    .map(|(_, src)| src.clone())
                    .collect();
                for child_key in downstream {
                    queue.push_back((child_key, source_id.clone()));
                }
            }
        }
    }

    /// 查询某文档的传递影响范围（供 `impact` RPC 使用）。
    fn impact_of(&self, doc_id: &str) -> serde_json::Value {
        use std::collections::VecDeque;
        let root_key = doc_id.to_lowercase();
        let mut queue: VecDeque<String> = VecDeque::new();
        let mut seen: HashSet<String> = HashSet::new();
        seen.insert(root_key.clone());
        queue.push_back(root_key.clone());
        let mut impacted: Vec<serde_json::Value> = Vec::new();

        while let Some(cur) = queue.pop_front() {
            if let Some(in_edges) = self.graph_in.get(&cur) {
                for (rel, src) in in_edges {
                    if (rel == "depends_on" || rel == "derived_from") && seen.insert(src.clone()) {
                        if let Some(&idx) = self.id_to_idx.get(src) {
                            let d = &self.docs[idx];
                            impacted.push(serde_json::json!({
                                "doc_id": d.doc_id,
                                "kind": d.kind,
                                "trust_state": d.trust_state,
                                "needs_recheck": d.needs_recheck,
                                "invalidated_by": d.invalidated_by,
                                "relation": rel,
                            }));
                        } else {
                            impacted.push(serde_json::json!({
                                "doc_id": src,
                                "kind": "external_ref",
                                "relation": rel,
                            }));
                        }
                        queue.push_back(src.clone());
                    }
                }
            }
        }
        let (self_recheck, self_invalidated_by) = self
            .id_to_idx
            .get(&root_key)
            .map(|&i| {
                (
                    self.docs[i].needs_recheck,
                    self.docs[i].invalidated_by.clone(),
                )
            })
            .unwrap_or((false, Vec::new()));

        serde_json::json!({
            "ok": true,
            "doc_id": doc_id,
            "needs_recheck": self_recheck,
            "invalidated_by": self_invalidated_by,
            "impacted_count": impacted.len(),
            "impacted": impacted,
        })
    }

    /// 增量插入或覆盖单条文档（实时生效，无需全库重建）。
    fn upsert_in_place(&mut self, doc: SearchDocument) {
        let key = doc.doc_id.to_lowercase();
        let idx = if let Some(&old_idx) = self.id_to_idx.get(&key) {
            // 更新统计计数：先减旧后加新。
            let old = &self.docs[old_idx];
            match old.kind.as_str() {
                "lean_decl" => self.lean_doc_count = self.lean_doc_count.saturating_sub(1),
                "ledger_failure" => self.ledger_doc_count = self.ledger_doc_count.saturating_sub(1),
                _ => self.kb_doc_count = self.kb_doc_count.saturating_sub(1),
            }
            // 移除旧图边（防止邻居脏数据）。
            if let Some(old_edges) = self.graph_out.remove(&key) {
                self.edge_count = self.edge_count.saturating_sub(old_edges.len());
                for (rel, target) in old_edges {
                    if let Some(in_list) = self.graph_in.get_mut(&target) {
                        in_list.retain(|(r, src)| !(r == &rel && src == &key));
                    }
                }
            }
            // 先撤掉旧标题和旧标签的倒排项，避免旧词继续命中或被计入中文已知词表。
            for token in doc_token_weights(old).keys() {
                if let Some(list) = self.inverted.get_mut(token) {
                    list.retain(|&(idx, _)| idx as usize != old_idx);
                    if list.is_empty() {
                        self.inverted.remove(token);
                    }
                }
            }
            self.docs[old_idx] = doc;
            old_idx
        } else {
            let next_idx = self.docs.len();
            self.id_to_idx.insert(key.clone(), next_idx);
            self.docs.push(doc);
            next_idx
        };

        let doc_ref = &self.docs[idx];
        match doc_ref.kind.as_str() {
            "lean_decl" => self.lean_doc_count += 1,
            "ledger_failure" => self.ledger_doc_count += 1,
            _ => self.kb_doc_count += 1,
        }
        // 高频词仅扫描倒排表头部。增量写入须与整库重建保持同序。
        for (token, weight) in doc_token_weights(doc_ref) {
            let list = self.inverted.entry(token).or_default();
            let posting = (idx as u32, weight);
            let pos = list.partition_point(|p| posting_order(p, &posting).is_lt());
            list.insert(pos, posting);
        }
        for (rel, target) in doc_ref.all_edges() {
            if target.trim().is_empty() {
                continue;
            }
            self.edge_count += 1;
            let t_low = target.to_lowercase();
            self.graph_out
                .entry(key.clone())
                .or_default()
                .push((rel.to_string(), t_low.clone()));
            self.graph_in
                .entry(t_low)
                .or_default()
                .push((rel.to_string(), key.clone()));
        }
        let mut local_seeds: Vec<(String, String)> = Vec::new();
        if doc_ref.trust_state == "refuted" {
            local_seeds.push((key.clone(), doc_ref.doc_id.clone()));
        }
        if matches!(doc_ref.trust_state.as_str(), "reviewed" | "verified") {
            for target in &doc_ref.refutes {
                if !target.trim().is_empty() {
                    local_seeds.push((target.to_lowercase(), doc_ref.doc_id.clone()));
                }
            }
        }
        if !local_seeds.is_empty() {
            self.propagate_from_seeds(local_seeds);
        }
        self.generation += 1;
    }

    fn stats(&self) -> ResidentStats {
        ResidentStats {
            doc_count: self.docs.len(),
            token_count: self.inverted.len(),
            lean_doc_count: self.lean_doc_count,
            kb_doc_count: self.kb_doc_count,
            ledger_doc_count: self.ledger_doc_count,
            edge_count: self.edge_count,
            generation: self.generation,
            last_refresh_ms: self.last_refresh_ms,
        }
    }

    fn matches_filters(&self, doc: &SearchDocument, q: &ResidentQuery) -> bool {
        if !q.include_drafts && doc.trust_state == "draft" {
            return false;
        }
        if let Some(ref min_t) = q.min_trust {
            if !min_t.is_empty()
                && (doc.trust_state == "refuted"
                    || trust_rank(&doc.trust_state) < trust_rank(min_t))
            {
                return false;
            }
        }
        if !q.include_barriers && doc.is_barrier_like() {
            return false;
        }
        if q.unconditional_only && !doc.is_strict_unconditional() {
            return false;
        }
        if q.primitive_only && !doc.primitive_only {
            return false;
        }
        if let Some(ref kind) = q.kind {
            if !kind.is_empty() && !doc.kind.eq_ignore_ascii_case(kind) {
                return false;
            }
        }
        if let Some(ref cond) = q.conditionality {
            if !cond.is_empty() && !doc.conditionality.eq_ignore_ascii_case(cond) {
                return false;
            }
        }
        if let Some(ref slot) = q.slot {
            if !slot.is_empty() && &doc.slot_id != slot {
                return false;
            }
        }
        if let Some(ref tag) = q.tag {
            if !tag.is_empty() && !doc.tags.iter().any(|t| t.eq_ignore_ascii_case(tag)) {
                return false;
            }
        }
        if let Some(ref assumption) = q.assumption {
            if !assumption.is_empty()
                && !doc
                    .assumptions
                    .iter()
                    .any(|a| a.to_lowercase().contains(&assumption.to_lowercase()))
            {
                return false;
            }
        }
        true
    }

    fn gather_neighbors(&self, doc_id: &str) -> Vec<NeighborSummary> {
        let key = doc_id.to_lowercase();
        let mut seen: HashSet<(String, String)> = HashSet::new();
        let mut out: Vec<NeighborSummary> = Vec::new();
        let mut push_edge = |rel: &str, other_key: &str| {
            if out.len() >= 8 {
                return;
            }
            if !seen.insert((rel.to_string(), other_key.to_string())) {
                return;
            }
            if let Some(&idx) = self.id_to_idx.get(other_key) {
                let d = &self.docs[idx];
                out.push(NeighborSummary {
                    doc_id: d.doc_id.clone(),
                    relation: rel.to_string(),
                    kind: d.kind.clone(),
                    conditionality: d.conditionality.clone(),
                    title: d.title.clone(),
                });
            } else {
                out.push(NeighborSummary {
                    doc_id: other_key.to_string(),
                    relation: rel.to_string(),
                    kind: "external_ref".to_string(),
                    conditionality: "unknown".to_string(),
                    title: String::new(),
                });
            }
        };
        if let Some(edges) = self.graph_out.get(&key) {
            for (rel, target) in edges {
                push_edge(rel, target);
            }
        }
        if let Some(edges) = self.graph_in.get(&key) {
            for (rel, src) in edges {
                push_edge(&format!("rev_{rel}"), src);
            }
        }
        out
    }

    fn exact_match(&self, text: &str, q: &ResidentQuery) -> Option<usize> {
        if text.is_empty() {
            return None;
        }
        let key = text.to_lowercase();
        let primary = self.id_to_idx.get(&key)?;
        // 先做槽位、信任等过滤，再优先选择大小写完全相同的声明。
        self.id_alternates
            .get(&key)
            .into_iter()
            .flatten()
            .chain(std::iter::once(primary))
            .copied()
            .filter(|&idx| self.matches_filters(&self.docs[idx], q))
            .max_by_key(|&idx| self.docs[idx].doc_id == text)
    }

    fn query(&self, q: &ResidentQuery) -> ResidentQueryResponse {
        let t0 = Instant::now();
        let total_indexed = self.docs.len();
        if total_indexed == 0 {
            return ResidentQueryResponse {
                ok: true,
                retrieval_status: STATUS_KB_EMPTY.to_string(),
                total_indexed: 0,
                total_matched: 0,
                returned: 0,
                elapsed_us: t0.elapsed().as_micros() as u64,
                hits: Vec::new(),
                stop_loss_hint: Some("知识库当前为空，请先增量刷新或录入材料。".to_string()),
                error: None,
            };
        }

        let limit = if q.limit == 0 { 10 } else { q.limit.min(50) };
        let q_trim = q.query.trim();
        let (mut tokens, removed_stop_words) = tokenize_query(q_trim);
        // 中文双字切分会产生跨词片段。未知片段既不参与最低匹配数，也不计入覆盖率。
        tokens.retain(|t| !t.starts_with(is_cjk) || self.inverted.contains_key(t));

        let mut scored: Vec<(f32, usize)> = Vec::new();
        if q_trim.is_empty() {
            for (idx, doc) in self.docs.iter().enumerate() {
                if self.matches_filters(doc, q) {
                    let boost = if doc.is_strict_unconditional() {
                        1.1
                    } else {
                        1.0
                    };
                    scored.push((boost, idx));
                }
            }
        } else if !tokens.is_empty() {
            // 倒排表按权重降序排列；利用 thread_local! 稀疏累加器消除每次查询的 HashMap 分配与竞争。
            const HIGH_DF_CAP: usize = 4_096;
            let mut lists: Vec<_> = tokens
                .iter()
                .filter_map(|t| self.inverted.get(t).map(Vec::as_slice))
                .collect();
            lists.sort_by_key(|p| p.len());

            let total_f = total_indexed as f32;

            // 高频过滤查询（所有词元 df 都很高）时，按降序扫描有限候选池，避免 100k 全表扫描；
            // 有任意低 df 词元时，低 df 词元全量扫描，确保精准召回零损失。
            let all_high_df = !lists.is_empty() && lists[0].len() > HIGH_DF_CAP;
            let per_list_cap = if all_high_df {
                (limit * 64).clamp(1_024, HIGH_DF_CAP)
            } else {
                usize::MAX
            };

            struct QueryScratch {
                scores: Vec<f32>,
                hits: Vec<u16>,
                touched: Vec<u32>,
            }
            thread_local! {
                static SCRATCH: std::cell::RefCell<QueryScratch> = const {
                    std::cell::RefCell::new(QueryScratch {
                        scores: Vec::new(),
                        hits: Vec::new(),
                        touched: Vec::new(),
                    })
                };
            }

            // 保留两个已知关键词的并集查找。缺词或问句中的弱重叠需要额外核对。
            let missing = lists.len() < tokens.len();
            let keyword_pair = tokens.len() == 2 && !missing && !removed_stop_words;
            let min_terms = if keyword_pair {
                1
            } else {
                (tokens.len() * 2).div_ceil(3)
            };
            let check_fields =
                (tokens.len() == 2 && !keyword_pair) || (tokens.len() == 3 && missing);

            // 只在 CJK 查询需要额外匹配证据时核对原文中的标签，
            // 避免纯英文检索和完整词组检索在每个候选上重复分词。
            let cjk_query = tokens
                .iter()
                .any(|t| t.starts_with(is_cjk))
                .then(|| q_trim.to_ascii_lowercase());
            let mut touched_results: Vec<(f32, usize)> = Vec::new();
            SCRATCH.with(|cell| {
                let mut sc = cell.borrow_mut();
                if sc.scores.len() < total_indexed {
                    sc.scores.resize(total_indexed, 0.0);
                    sc.hits.resize(total_indexed, 0);
                }
                sc.touched.clear();

                // 若单高频词元且无严格过滤冲突，顺序扫描时一旦找到足够多命中候选立即止步。
                if all_high_df && tokens.len() == 1 {
                    let postings = lists[0];
                    let df = postings.len().max(1) as f32;
                    let idf = (1.0 + (total_f - df + 0.5) / (df + 0.5)).ln().max(0.1);
                    let target_collect = (limit * 4).max(64);
                    for &(doc_idx, w) in postings {
                        let idx = doc_idx as usize;
                        let doc = &self.docs[idx];
                        if !self.matches_filters(doc, q) {
                            continue;
                        }
                        let mut score = w * idf;
                        if doc.verification_status == "verified" {
                            score *= 1.15;
                        }
                        if doc.is_strict_unconditional() && !q.unconditional_only {
                            score *= 1.05;
                        }
                        touched_results.push((score, idx));
                        if touched_results.len() >= target_collect {
                            break;
                        }
                    }
                    return;
                }

                for (list_i, postings) in lists.iter().enumerate() {
                    let df = postings.len().max(1) as f32;
                    let idf = (1.0 + (total_f - df + 0.5) / (df + 0.5)).ln().max(0.1);
                    let slice = if list_i == 0 && !all_high_df {
                        *postings
                    } else if postings.len() > per_list_cap {
                        &postings[..per_list_cap]
                    } else {
                        *postings
                    };
                    for &(doc_idx, w) in slice {
                        let i = doc_idx as usize;
                        if sc.hits[i] == 0 {
                            sc.touched.push(doc_idx);
                        }
                        sc.scores[i] += w * idf;
                        sc.hits[i] = sc.hits[i].saturating_add(1);
                    }
                }

                for ti in 0..sc.touched.len() {
                    let idx = sc.touched[ti] as usize;
                    let base_score = sc.scores[idx];
                    let hit_terms = sc.hits[idx] as usize;
                    sc.scores[idx] = 0.0;
                    sc.hits[idx] = 0;

                    let doc = &self.docs[idx];
                    if !self.matches_filters(doc, q) {
                        continue;
                    }
                    let mut coverage = hit_terms as f32 / tokens.len() as f32;
                    if check_fields {
                        if hit_terms + 1 < tokens.len()
                            || !supports_short_query(doc, &tokens, base_score * coverage)
                        {
                            continue;
                        }
                    } else if hit_terms < min_terms {
                        // 扩库会让问句中的跨词双字片段进入已知词表，稀释主题词的覆盖率。
                        // 两个互不重叠的完整标签可缓和惩罚，仍须达到原有 IDF 门槛。
                        // 仅命中两个词时至少要覆盖半句，以排除长问句中的偶然重叠。
                        if hit_terms < 2 || (hit_terms == 2 && coverage < 0.5) {
                            continue;
                        }
                        let paired = base_score * coverage.sqrt() >= MIN_PARTIAL_EVIDENCE
                            && cjk_query
                                .as_deref()
                                .is_some_and(|text| matches_tag_pair(doc, text));
                        if paired {
                            coverage = coverage.sqrt();
                        } else if hit_terms < 3 || base_score * coverage < MIN_PARTIAL_EVIDENCE {
                            continue;
                        }
                    }
                    let mut score = base_score * (0.5 + 0.5 * coverage);
                    if doc.verification_status == "verified" {
                        score *= 1.15;
                    }
                    if doc.is_strict_unconditional() && !q.unconditional_only {
                        score *= 1.05;
                    }
                    touched_results.push((score, idx));
                }
            });
            scored = touched_results;
        }

        // 精确 ID 独立于分词和高频截断（如 R.x 会被拆成两个单字母）。
        // 仍须通过全部过滤，且同一文档只返回一次。
        if let Some(idx) = self.exact_match(q_trim, q) {
            let best = scored.iter().map(|&(score, _)| score).fold(0.0, f32::max);
            scored.retain(|&(_, i)| i != idx);
            scored.push((best + 20.0, idx));
        }
        let total_matched = scored.len();

        // 大量同分候选时只排序需要返回的部分，截断与排序使用同一全序。
        let rank = |a: &(f32, usize), b: &(f32, usize)| {
            b.0.total_cmp(&a.0)
                .then_with(|| self.docs[a.1].doc_id.cmp(&self.docs[b.1].doc_id))
                .then_with(|| a.1.cmp(&b.1))
        };
        if scored.len() > limit {
            scored.select_nth_unstable_by(limit, rank);
            scored.truncate(limit);
        }
        scored.sort_unstable_by(rank);

        let hits: Vec<ResidentHit> = scored
            .into_iter()
            .map(|(score, idx)| {
                let d = &self.docs[idx];
                ResidentHit {
                    score: (score * 100.0).round() / 100.0,
                    doc_id: d.doc_id.clone(),
                    kind: d.kind.clone(),
                    title: d.title.clone(),
                    summary: d.summary.clone(),
                    slot_id: d.slot_id.clone(),
                    source_path: d.source_path.clone(),
                    line_no: d.line_no,
                    sha256: d.sha256.clone(),
                    conditionality: d.conditionality.clone(),
                    verification_status: d.verification_status.clone(),
                    trust_state: d.trust_state.clone(),
                    needs_recheck: d.needs_recheck,
                    invalidated_by: d.invalidated_by.clone(),
                    has_sorry: d.has_sorry,
                    primitive_only: d.primitive_only,
                    assumptions: d.assumptions.clone(),
                    tags: d.tags.clone(),
                    neighbors: self.gather_neighbors(&d.doc_id),
                }
            })
            .collect();

        let returned = hits.len();
        let retrieval_status = if returned > 0 {
            STATUS_DIRECT_HIT
        } else {
            STATUS_ZERO_DIRECT_HITS
        };
        let stop_loss_hint = if returned == 0 {
            Some(
                "零直接命中：建议放宽过滤条件或改换数学同义词；切勿把空命中误作不存在障碍。"
                    .to_string(),
            )
        } else {
            None
        };

        ResidentQueryResponse {
            ok: true,
            retrieval_status: retrieval_status.to_string(),
            total_indexed,
            total_matched,
            returned,
            elapsed_us: t0.elapsed().as_micros() as u64,
            hits,
            stop_loss_hint,
            error: None,
        }
    }
}

/// 仅当文件内容的 SHA-256 相同时复用解析结果。
struct FileCacheRecord {
    sha256: String,
    docs: Vec<SearchDocument>,
}

/// 常驻索引引擎配置。
#[derive(Debug, Clone)]
pub struct ResidentConfig {
    pub lean_roots: Vec<CorpusRootSpec>,
    pub kb_v3_roots: Vec<PathBuf>,
    pub include_ledger: bool,
    pub threads: usize,
}

impl Default for ResidentConfig {
    fn default() -> Self {
        Self {
            lean_roots: Vec::new(),
            kb_v3_roots: Vec::new(),
            include_ledger: true,
            threads: 4,
        }
    }
}

/// 线程安全常驻检索服务核心。
pub struct ResidentEngine {
    cfg: ResidentConfig,
    file_cache: RwLock<HashMap<PathBuf, FileCacheRecord>>,
    ledger_docs: Vec<SearchDocument>,
    snapshot: Arc<RwLock<ResidentSnapshot>>,
}

impl ResidentEngine {
    pub fn open(cfg: ResidentConfig) -> Result<Self, String> {
        let ledger_docs = if cfg.include_ledger {
            load_barrier_ledger_docs()?
        } else {
            Vec::new()
        };
        let engine = Self {
            cfg,
            file_cache: RwLock::new(HashMap::new()),
            ledger_docs,
            snapshot: Arc::new(RwLock::new(ResidentSnapshot::from_docs(Vec::new(), 0, 0))),
        };
        engine.refresh()?;
        Ok(engine)
    }

    /// 仅用于测试或压测：从预构建文档集合直接加载。
    pub fn from_documents(docs: Vec<SearchDocument>) -> Self {
        let t0 = Instant::now();
        let snap = ResidentSnapshot::from_docs(docs, 1, t0.elapsed().as_millis() as u64);
        Self {
            cfg: ResidentConfig {
                include_ledger: false,
                ..ResidentConfig::default()
            },
            file_cache: RwLock::new(HashMap::new()),
            ledger_docs: Vec::new(),
            snapshot: Arc::new(RwLock::new(snap)),
        }
    }

    pub fn query(&self, q: &ResidentQuery) -> ResidentQueryResponse {
        match self.snapshot.read() {
            Ok(snap) => snap.query(q),
            Err(_) => ResidentQueryResponse {
                ok: false,
                retrieval_status: STATUS_QUERY_FAILED.to_string(),
                total_indexed: 0,
                total_matched: 0,
                returned: 0,
                elapsed_us: 0,
                hits: Vec::new(),
                stop_loss_hint: None,
                error: Some("snapshot lock poisoned".to_string()),
            },
        }
    }

    pub fn stats(&self) -> ResidentStats {
        self.snapshot.read().expect("snapshot lock").stats()
    }

    pub fn upsert(&self, doc: SearchDocument) -> Result<ResidentStats, String> {
        let mut snap = self
            .snapshot
            .write()
            .map_err(|_| "snapshot lock poisoned".to_string())?;
        snap.upsert_in_place(doc);
        Ok(snap.stats())
    }

    /// 执行增量刷新：校验每个 KB 文件的内容摘要，仅重解析变更文件；
    /// 无变更且已有快照时短路返回，`last_refresh_ms` 在读视图原子切换后诚实记录端到端耗时。
    pub fn refresh(&self) -> Result<ResidentStats, String> {
        let t0 = Instant::now();
        // 串行化并发刷新，避免缓存已更新但快照尚未切换时提前返回。
        let mut cache_guard = self
            .file_cache
            .write()
            .map_err(|_| "file cache lock poisoned".to_string())?;
        let cur_gen = self
            .snapshot
            .read()
            .map_err(|_| "snapshot lock poisoned".to_string())?
            .generation;
        let mut any_changed = cur_gen == 0;
        let mut lean_docs = Vec::new();

        // 1. Lean 语料：复用现有 `build_atlas` 的多线程解析与缓存。
        if !self.cfg.lean_roots.is_empty() {
            let existing_roots: Vec<CorpusRootSpec> = self
                .cfg
                .lean_roots
                .iter()
                .filter(|r| r.root.is_dir())
                .cloned()
                .collect();
            if !existing_roots.is_empty() {
                any_changed = true;
                let atlas = build_atlas(&IndexOptions {
                    roots: existing_roots,
                    threads: self.cfg.threads.max(1),
                    cache_path: None,
                    semantic_out: None,
                })?;
                for e in atlas.entries {
                    let cond = if e.unconditional && !e.has_sorry {
                        "unconditional"
                    } else {
                        "conditional"
                    };
                    let summary = truncate_chars(&e.triple.exact_signature, 260);
                    let search_text = format!(
                        "{} {} {} {} {}",
                        e.qualified_name,
                        e.triple.exact_signature,
                        e.triple.expanded_hypotheses.join(" "),
                        e.rel_path,
                        e.referenced_decls.join(" ")
                    );
                    let ver_status = if e.has_sorry {
                        "unverified"
                    } else {
                        "static_parsed"
                    };
                    lean_docs.push(SearchDocument {
                        doc_id: e.qualified_name.clone(),
                        kind: "lean_decl".to_string(),
                        title: e.qualified_name,
                        summary,
                        slot_id: e.slot_id,
                        source_path: e.rel_path,
                        line_no: e.line_no,
                        sha256: e.file_sha256,
                        conditionality: cond.to_string(),
                        verification_status: ver_status.to_string(),
                        // 静态语法解析未跑 Lean 内核校验，最高只标 reviewed。
                        trust_state: if e.has_sorry {
                            "draft".to_string()
                        } else {
                            "reviewed".to_string()
                        },
                        needs_recheck: false,
                        invalidated_by: Vec::new(),
                        has_sorry: e.has_sorry,
                        primitive_only: e.primitive_only,
                        assumptions: e.all_assumptions,
                        tags: vec![e.kind],
                        depends_on: e.referenced_decls,
                        refutes: Vec::new(),
                        supersedes: Vec::new(),
                        derived_from: Vec::new(),
                        search_text,
                    });
                }
            }
        }

        // 2. 即使长度和 mtime 完全相同，信任状态或 refutes 也可能已被改写。
        // 若任一正式 JSON 损坏，fail-closed 拒绝切换快照，避免反驳卡损坏时静默放行错题。
        let mut live_files = Vec::new();
        let mut corrupt_files: Vec<String> = Vec::new();

        for root in &self.cfg.kb_v3_roots {
            if !root.is_dir() {
                continue;
            }
            let mut files = Vec::new();
            collect_kb_files(root, &mut files);
            files.sort();
            for path in files {
                let Ok(meta) = fs::metadata(&path) else {
                    continue;
                };
                if !meta.is_file() || meta.len() > MAX_KB_FILE_BYTES {
                    continue;
                }
                let Ok(raw_bytes) = fs::read(&path) else {
                    continue;
                };
                let sha256 = sha256_hex(&raw_bytes);
                if cache_guard
                    .get(&path)
                    .is_none_or(|rec| rec.sha256 != sha256)
                {
                    match parse_kb_file_checked(root, &path, &raw_bytes, &sha256) {
                        Ok(docs) => {
                            cache_guard.insert(path.clone(), FileCacheRecord { sha256, docs });
                            any_changed = true;
                        }
                        Err(err) => {
                            corrupt_files.push(format!("{}: {}", path.display(), err));
                            continue;
                        }
                    }
                }
                live_files.push(path);
            }
        }
        if !corrupt_files.is_empty() {
            return Err(format!("corrupt_kb_json: {}", corrupt_files.join("; ")));
        }
        let live_set: HashSet<_> = live_files.iter().collect();
        let prev_cached_count = cache_guard.len();
        cache_guard.retain(|p, _| live_set.contains(p));
        any_changed |= cache_guard.len() != prev_cached_count;

        if !any_changed {
            let mut guard = self
                .snapshot
                .write()
                .map_err(|_| "snapshot lock poisoned".to_string())?;
            guard.last_refresh_ms = t0.elapsed().as_millis() as u64;
            return Ok(guard.stats());
        }

        // 无变更时无需克隆账本与缓存文档。重建时保持各根目录和文件的扫描顺序。
        let mut all_docs = self.ledger_docs.clone();
        all_docs.extend(lean_docs);
        for path in live_files {
            all_docs.extend(cache_guard[&path].docs.iter().cloned());
        }
        let next_gen = cur_gen + 1;
        let new_snap = ResidentSnapshot::from_docs(all_docs, next_gen, 0);
        let mut guard = self
            .snapshot
            .write()
            .map_err(|_| "snapshot lock poisoned".to_string())?;
        *guard = new_snap;
        // 诚实端到端计时：读视图已原子切换完毕、立即可检索后才止表。
        guard.last_refresh_ms = t0.elapsed().as_millis() as u64;
        Ok(guard.stats())
    }

    pub fn impact(&self, doc_id: &str) -> serde_json::Value {
        match self.snapshot.read() {
            Ok(snap) => snap.impact_of(doc_id),
            Err(_) => serde_json::json!({"ok": false, "error": "snapshot lock poisoned"}),
        }
    }
}

fn load_barrier_ledger_docs() -> Result<Vec<SearchDocument>, String> {
    let ledger = pm_barrier_ledger::load_failure_ledger()?;
    let mut docs = Vec::with_capacity(ledger.entry_count);
    for entry in &ledger.entries {
        let upper = entry.status.to_ascii_uppercase();
        let cond = if upper.contains("FALSE") {
            "refuted"
        } else if upper.contains("BARRIER") {
            "barrier"
        } else {
            "conditional"
        };
        let summary = truncate_chars(
            &format!("[{}] {} ({})", entry.status, entry.name, entry.track),
            260,
        );
        let search_text = format!(
            "{} {} {} {} {} {}",
            entry.id,
            entry.name,
            entry.track,
            entry.status,
            entry.tags.join(" "),
            entry.keywords
        );
        docs.push(SearchDocument {
            doc_id: format!("ledger:{}", entry.id),
            kind: "ledger_failure".to_string(),
            title: entry.name.clone(),
            summary,
            slot_id: "pm-barrier-ledger".to_string(),
            source_path: format!(
                "pm-barrier-ledger@{}",
                &ledger.pinned_commit[..ledger.pinned_commit.len().min(8)]
            ),
            line_no: 0,
            sha256: pm_barrier_ledger::LEDGER_SNAPSHOT_SHA256.to_string(),
            conditionality: cond.to_string(),
            verification_status: "verified".to_string(),
            trust_state: if cond == "refuted" {
                "refuted".to_string()
            } else {
                "verified".to_string()
            },
            needs_recheck: false,
            invalidated_by: Vec::new(),
            has_sorry: false,
            primitive_only: false,
            assumptions: Vec::new(),
            tags: entry.tags.clone(),
            depends_on: Vec::new(),
            refutes: Vec::new(),
            supersedes: Vec::new(),
            derived_from: Vec::new(),
            search_text,
        });
    }
    Ok(docs)
}

fn collect_kb_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(rd) = fs::read_dir(dir) else {
        return;
    };
    for ent in rd.flatten() {
        let p = ent.path();
        if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
            // 跳过隐藏目录与 `_drafts/` 等未复核草稿目录，确保草稿永不进入正式检索索引。
            if name.starts_with('.') || name.starts_with('_') || SKIP_DIRS.contains(&name) {
                continue;
            }
        }
        let Ok(ft) = ent.file_type() else {
            continue;
        };
        if ft.is_symlink() {
            continue;
        }
        if ft.is_dir() {
            collect_kb_files(&p, out);
        } else if ft.is_file() {
            if let Some(ext) = p.extension().and_then(|s| s.to_str()) {
                if ext.eq_ignore_ascii_case("json") || ext.eq_ignore_ascii_case("md") {
                    out.push(p);
                }
            }
        }
    }
}

fn infer_kind_from_rel_path(rel_path: &str) -> &'static str {
    let first = rel_path.split('/').next().unwrap_or("");
    match first {
        "problems" => "problem",
        "routes" => "route",
        "lemmas" => "lemma",
        "conjectures" => "conjecture",
        "barriers" => "barrier",
        "counterexamples" => "counterexample",
        "experiments" => "experiment",
        "tools" => "tool",
        "references" => "reference",
        "handoffs" => "handoff",
        _ => "kb_note",
    }
}

fn parse_string_vec(val: Option<&serde_json::Value>) -> Vec<String> {
    val.and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn parse_kb_file_checked(
    root: &Path,
    path: &Path,
    raw: &[u8],
    sha256: &str,
) -> Result<Vec<SearchDocument>, String> {
    let ext = path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if ext == "json" {
        let v = serde_json::from_slice::<serde_json::Value>(raw)
            .map_err(|e| format!("invalid json: {e}"))?;
        if !v.is_object() {
            return Err("json root must be an object".to_string());
        }
    }
    Ok(parse_kb_file(root, path, raw, sha256))
}

fn parse_kb_file(root: &Path, path: &Path, raw: &[u8], sha256: &str) -> Vec<SearchDocument> {
    let rel = path
        .strip_prefix(root)
        .unwrap_or(path)
        .to_string_lossy()
        .replace('\\', "/");
    let inferred_kind = infer_kind_from_rel_path(&rel);
    let ext = path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();

    if ext == "json" {
        let Ok(v) = serde_json::from_slice::<serde_json::Value>(raw) else {
            return Vec::new();
        };
        let Some(obj) = v.as_object() else {
            return Vec::new();
        };
        let doc_id = obj
            .get("id")
            .or_else(|| obj.get("canonical_id"))
            .or_else(|| obj.get("entry_id"))
            .and_then(|x| x.as_str())
            .filter(|s| !s.trim().is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| format!("kb:{rel}"));
        let kind = obj
            .get("kind")
            .and_then(|x| x.as_str())
            .unwrap_or(inferred_kind)
            .to_string();
        let title = obj
            .get("title")
            .or_else(|| obj.get("goal"))
            .and_then(|x| x.as_str())
            .unwrap_or(&doc_id)
            .to_string();
        let findings = obj
            .get("findings")
            .or_else(|| obj.get("summary"))
            .and_then(|x| x.as_str())
            .unwrap_or("");
        let barriers = obj.get("barriers").and_then(|x| x.as_str()).unwrap_or("");
        let goal = obj.get("goal").and_then(|x| x.as_str()).unwrap_or("");
        let assumptions = parse_string_vec(obj.get("assumptions"));
        let next_steps = parse_string_vec(obj.get("next_steps"));
        let tags = parse_string_vec(obj.get("tags"));
        let depends_on = parse_string_vec(obj.get("depends_on"));
        let refutes = parse_string_vec(obj.get("refutes"));
        let supersedes = parse_string_vec(obj.get("supersedes"));
        let derived_from = parse_string_vec(obj.get("derived_from"));

        let mut conditionality = obj
            .get("conditionality")
            .or_else(|| obj.get("dependency_tier"))
            .and_then(|x| x.as_str())
            .unwrap_or(match kind.as_str() {
                "barrier" => "barrier",
                "counterexample" => "counterexample",
                _ => "conditional",
            })
            .to_string();
        // 防混标：只要含实质前提或属于猜想/障碍，绝不允许保持 unconditional；
        // 反例卡本身可无前提（仍会被 is_strict_unconditional 排除在严格引理查询外）。
        if conditionality == "unconditional"
            && (!assumptions.is_empty() || matches!(kind.as_str(), "conjecture" | "barrier"))
        {
            conditionality = "conditional".to_string();
        }
        let verification_status = obj
            .get("verification_status")
            .or_else(|| obj.get("status"))
            .and_then(|x| x.as_str())
            .unwrap_or("unverified")
            .to_string();
        let trust_state = infer_trust_state(
            obj.get("trust_state").and_then(|x| x.as_str()),
            &verification_status,
            &conditionality,
        );
        let summary_src = if !findings.is_empty() {
            findings
        } else if !goal.is_empty() {
            goal
        } else {
            &title
        };
        let search_text = format!(
            "{} {} {} {} {} {} {} {}",
            doc_id,
            title,
            goal,
            findings,
            barriers,
            assumptions.join(" "),
            next_steps.join(" "),
            tags.join(" ")
        );
        return vec![SearchDocument {
            doc_id,
            kind,
            title: truncate_chars(&title, 180),
            summary: truncate_chars(summary_src, 260),
            slot_id: "kb-v3".to_string(),
            source_path: rel,
            line_no: 1,
            sha256: sha256.to_string(),
            conditionality,
            verification_status,
            trust_state,
            needs_recheck: false,
            invalidated_by: Vec::new(),
            has_sorry: false,
            primitive_only: false,
            assumptions,
            tags,
            depends_on,
            refutes,
            supersedes,
            derived_from,
            search_text,
        }];
    }

    // Markdown 文件按摘要文档收录。
    let text = String::from_utf8_lossy(raw);
    let title = text
        .lines()
        .find(|l| !l.trim().is_empty())
        .map(|l| l.trim().trim_start_matches('#').trim())
        .unwrap_or(&rel)
        .to_string();
    vec![SearchDocument {
        doc_id: format!("md:{rel}"),
        kind: inferred_kind.to_string(),
        title: truncate_chars(&title, 180),
        summary: truncate_chars(text.trim(), 260),
        slot_id: "kb-v3".to_string(),
        source_path: rel.clone(),
        line_no: 1,
        sha256: sha256.to_string(),
        conditionality: "conditional".to_string(),
        verification_status: "unverified".to_string(),
        trust_state: "draft".to_string(),
        needs_recheck: false,
        invalidated_by: Vec::new(),
        has_sorry: false,
        primitive_only: false,
        assumptions: Vec::new(),
        tags: vec![inferred_kind.to_string()],
        depends_on: Vec::new(),
        refutes: Vec::new(),
        supersedes: Vec::new(),
        derived_from: Vec::new(),
        search_text: format!("{rel} {text}"),
    }]
}

fn sha256_hex(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let digest = h.finalize();
    let mut out = String::with_capacity(64);
    for b in digest {
        out.push(char::from_digit(u32::from(b >> 4), 16).unwrap());
        out.push(char::from_digit(u32::from(b & 0x0f), 16).unwrap());
    }
    out
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    let mut out = String::new();
    for (i, ch) in s.chars().enumerate() {
        if i >= max_chars {
            out.push('…');
            break;
        }
        out.push(ch);
    }
    out
}

fn is_cjk(c: char) -> bool {
    matches!(c as u32,
        0x4E00..=0x9FFF | 0x3400..=0x4DBF | 0x3040..=0x30FF | 0xAC00..=0xD7AF
    )
}

/// 混合分词：ASCII 标识符按分隔符与驼峰拆分；CJK 输出双字 gram（单字仅作兜底）。
pub fn tokenize_text(input: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut ascii_buf = String::new();
    let mut cjk_buf: Vec<char> = Vec::new();

    let flush_ascii = |buf: &mut String, out: &mut Vec<String>| {
        if buf.is_empty() {
            return;
        }
        let lower = buf.to_lowercase();
        if lower.len() >= 2 {
            out.push(lower.clone());
        }
        // 简单驼峰切分（例如 `SelbergSieve` -> `selberg`, `sieve`）。
        let mut part = String::new();
        let mut prev_lower = false;
        for ch in buf.chars() {
            if ch.is_ascii_uppercase() && prev_lower && !part.is_empty() {
                let p = part.to_lowercase();
                if p.len() >= 2 && p != lower {
                    out.push(p);
                }
                part.clear();
            }
            prev_lower = ch.is_ascii_lowercase() || ch.is_ascii_digit();
            part.push(ch);
        }
        if !part.is_empty() {
            let p = part.to_lowercase();
            if p.len() >= 2 && p != lower {
                out.push(p);
            }
        }
        buf.clear();
    };

    let flush_cjk = |buf: &mut Vec<char>, out: &mut Vec<String>| {
        if buf.is_empty() {
            return;
        }
        if buf.len() == 1 {
            out.push(buf[0].to_string());
        } else {
            for w in buf.windows(2) {
                let mut bg = String::with_capacity(8);
                bg.push(w[0]);
                bg.push(w[1]);
                out.push(bg);
            }
        }
        buf.clear();
    };

    for ch in input.chars() {
        if ch.is_ascii_alphanumeric() {
            flush_cjk(&mut cjk_buf, &mut out);
            ascii_buf.push(ch);
        } else if is_cjk(ch) {
            flush_ascii(&mut ascii_buf, &mut out);
            cjk_buf.push(ch);
        } else {
            flush_ascii(&mut ascii_buf, &mut out);
            flush_cjk(&mut cjk_buf, &mut out);
        }
    }
    flush_ascii(&mut ascii_buf, &mut out);
    flush_cjk(&mut cjk_buf, &mut out);
    // 只由单字母、数字和运算符构成的数学标签会被普通分词丢弃。
    if input.contains(['±', '=', '+', '^', '_', '²', '₂']) {
        collect_math_atoms(input, &mut out);
    }
    out
}

fn collect_math_atoms(input: &str, out: &mut Vec<String>) {
    // 比较符和行内公式定界符分开相邻表达式。只连接运算符两侧的空白。
    const OPS: [char; 5] = ['=', '+', '±', '^', '_'];
    let mut atom = String::new();
    for part in input.split(|c: char| is_cjk(c) || "$<>≤≥,.?!;:，。？！；：".contains(c))
    {
        let mut words = part.split_whitespace().peekable();
        while let Some(first) = words.next() {
            atom.clear();
            atom.push_str(first);
            while let Some(next) = words.next_if(|w| atom.ends_with(OPS) || w.starts_with(OPS)) {
                atom.push_str(next);
            }
            let bare = atom
                .strip_prefix('(')
                .and_then(|s| s.strip_suffix(')'))
                .unwrap_or(&atom);
            match bare {
                "Λ(1±λ)" | "f(2)=0" | "1+1" | "1+2" => out.push(bare.to_string()),
                "L^2" | "L^{2}" | "L²" => out.push("l2".to_string()),
                "M_2" | "M_{2}" | "M₂" => out.push("m2".to_string()),
                _ => {}
            }
        }
    }
}

fn tokenize_query(query: &str) -> (Vec<String>, bool) {
    let mut seen = BTreeSet::new();
    let mut out = Vec::new();
    for tok in tokenize_text(query) {
        if seen.insert(tok.clone()) {
            out.push(tok);
        }
    }
    // 英文问句里的虚词不能累加为数学证据，保留短关键词和标识符查找。
    if query.contains(char::is_whitespace) {
        const STOP_WORDS: &[&str] = &[
            "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "how",
            "if", "in", "is", "its", "of", "on", "or", "the", "to", "what", "when", "which", "why",
            "with",
        ];
        out.retain(|t| !STOP_WORDS.contains(&t.as_str()));
    }
    let removed_stop_words = out.len() != seen.len();
    (out, removed_stop_words)
}

/// 只比较候选文档自己的标题和标签，不在整个词表里模糊展开。
fn near_word(typed: &str, word: &str) -> bool {
    if typed == word {
        return true;
    }
    if typed.len() < 3 || !typed.is_ascii() || !word.is_ascii() {
        return false;
    }
    let common = typed
        .bytes()
        .zip(word.bytes())
        .take_while(|(a, b)| a == b)
        .count();
    let (a, b) = (&typed.as_bytes()[common..], &word.as_bytes()[common..]);
    // 前缀、单字符增删改、相邻字符颠倒。
    a.is_empty()
        || a.get(1..) == Some(b)
        || b.get(1..) == Some(a)
        || a.get(1..) == b.get(1..)
        || (a.len() >= 2 && b.len() >= 2 && a[0] == b[1] && a[1] == b[0] && a[2..] == b[2..])
}

/// 短查询缺词时，正文中零散出现的通用词不足以判为直接命中。
fn supports_short_query(doc: &SearchDocument, terms: &[String], evidence: f32) -> bool {
    let mut fields = tokenize_text(&doc.title);
    if let [topic, _] = terms {
        // 标题或独立标签中的高分主题词可单独定位文档。
        if evidence >= MIN_PARTIAL_EVIDENCE
            && (fields.contains(topic)
                || doc.tags.iter().any(|tag| tag.eq_ignore_ascii_case(topic)))
        {
            return true;
        }
    }
    for tag in &doc.tags {
        fields.extend(tokenize_text(tag));
    }
    if let [topic, qualifier] = terms {
        return fields.contains(topic)
            && fields
                .iter()
                .any(|word| word != topic && near_word(qualifier, word));
    }
    terms.iter().filter(|term| fields.contains(term)).count() >= 2
}

/// 在原问句中定位完整标签，避免去重、删除未知双字后拼出并不存在的短语。
/// 使用每个标签的首次匹配区间，重复、嵌套和部分相交都不能算两份证据。
fn matches_tag_pair(doc: &SearchDocument, query: &str) -> bool {
    let mut first_end = usize::MAX;
    let mut last_start = 0;
    for tag in &doc.tags {
        let tag = tag.trim().to_ascii_lowercase();
        if tag.chars().filter(|c| c.is_alphanumeric()).nth(1).is_none() {
            continue;
        }
        let Some((start, _)) = query.match_indices(&tag).find(|&(i, _)| {
            let word = u8::is_ascii_alphanumeric;
            let split_word = |left: &str, right: &str| {
                left.as_bytes().last().is_some_and(word)
                    && right.as_bytes().first().is_some_and(word)
            };
            !split_word(&query[..i], &tag) && !split_word(&tag, &query[i + tag.len()..])
        }) else {
            continue;
        };
        let end = start + tag.len();
        if start >= first_end || end <= last_start {
            return true;
        }
        first_end = first_end.min(end);
        last_start = last_start.max(start);
    }
    false
}

fn doc_token_weights(doc: &SearchDocument) -> HashMap<String, f32> {
    // 长字段更容易偶然重叠。以固定词数为基准做平方根长度归一化，
    // 避免更新单篇文档时依赖全库平均长度。ID 和标题按词去重。
    fn field(weights: &mut HashMap<String, f32>, text: &str, boost: f32, pivot: usize, cap: u32) {
        let tokens = tokenize_text(text);
        let scale = boost * (pivot as f32 / tokens.len().max(pivot) as f32).sqrt();
        let mut counts = HashMap::new();
        for token in tokens {
            let count = counts.entry(token).or_insert(0u32);
            *count = (*count + 1).min(cap);
        }
        for (token, count) in counts {
            *weights.entry(token).or_default() += scale * (count as f32).sqrt();
        }
    }

    let mut weights = HashMap::new();
    field(&mut weights, &doc.doc_id, 4.0, 16, 1);
    field(&mut weights, &doc.title, 3.0, 16, 1);
    let tags: HashSet<_> = doc.tags.iter().flat_map(|tag| tokenize_text(tag)).collect();
    for token in tags {
        *weights.entry(token).or_default() += 3.0;
    }
    field(&mut weights, &doc.summary, 1.5, 64, 5);
    field(&mut weights, &doc.search_text, 1.0, 256, 5);
    weights
}

/// 分发单条 JSON 请求（供 `--stdio` 与 `--http` 共用）。
pub fn handle_rpc_request(
    engine: &ResidentEngine,
    req: &serde_json::Value,
    shutdown_flag: &AtomicBool,
) -> serde_json::Value {
    let op = req.get("op").and_then(|v| v.as_str()).unwrap_or("");
    match op {
        "ping" => serde_json::json!({"ok": true, "op": "ping", "service": "pm-atlas-resident/v3"}),
        "stats" => serde_json::json!({"ok": true, "stats": engine.stats()}),
        "refresh" => match engine.refresh() {
            Ok(stats) => serde_json::json!({"ok": true, "stats": stats}),
            Err(e) => serde_json::json!({"ok": false, "error": e}),
        },
        "query" => {
            let query_val = req.get("params").cloned().unwrap_or_else(|| req.clone());
            match serde_json::from_value::<ResidentQuery>(query_val) {
                Ok(q) => serde_json::to_value(engine.query(&q)).unwrap_or_else(|e| {
                    serde_json::json!({
                        "ok": false,
                        "retrieval_status": STATUS_QUERY_FAILED,
                        "error": format!("serialize error: {e}")
                    })
                }),
                Err(e) => serde_json::json!({
                    "ok": false,
                    "retrieval_status": STATUS_QUERY_FAILED,
                    "error": format!("invalid query params: {e}")
                }),
            }
        }
        "upsert" => {
            let Some(doc_val) = req.get("doc") else {
                return serde_json::json!({"ok": false, "error": "missing doc"});
            };
            match serde_json::from_value::<SearchDocument>(doc_val.clone()) {
                Ok(doc) => match engine.upsert(doc) {
                    Ok(stats) => serde_json::json!({"ok": true, "stats": stats}),
                    Err(e) => serde_json::json!({"ok": false, "error": e}),
                },
                Err(e) => serde_json::json!({"ok": false, "error": format!("invalid doc: {e}")}),
            }
        }
        "impact" => {
            let doc_id = req.get("doc_id").and_then(|v| v.as_str()).unwrap_or("");
            if doc_id.is_empty() {
                serde_json::json!({"ok": false, "error": "missing doc_id"})
            } else {
                engine.impact(doc_id)
            }
        }
        "shutdown" => {
            shutdown_flag.store(true, Ordering::SeqCst);
            serde_json::json!({"ok": true, "shutdown": true})
        }
        other => serde_json::json!({
            "ok": false,
            "error": format!("unknown op: {other}")
        }),
    }
}

/// 启动 `--stdio` 常驻长连接模式（每行一个 JSON 请求/响应）。
pub fn serve_stdio(engine: Arc<ResidentEngine>) -> Result<(), String> {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());
    let shutdown = AtomicBool::new(false);

    for line in stdin.lock().lines() {
        let line = line.map_err(|e| format!("stdin read failed: {e}"))?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let resp = match serde_json::from_str::<serde_json::Value>(trimmed) {
            Ok(req) => handle_rpc_request(&engine, &req, &shutdown),
            Err(e) => serde_json::json!({
                "ok": false,
                "retrieval_status": STATUS_QUERY_FAILED,
                "error": format!("invalid JSON: {e}")
            }),
        };
        let encoded = serde_json::to_string(&resp).map_err(|e| format!("encode error: {e}"))?;
        writeln!(out, "{encoded}").map_err(|e| format!("stdout write failed: {e}"))?;
        out.flush()
            .map_err(|e| format!("stdout flush failed: {e}"))?;
        if shutdown.load(Ordering::SeqCst) {
            break;
        }
    }
    Ok(())
}

/// 启动仅回环地址（`127.0.0.1` / `[::1]`）的轻量 HTTP 常驻服务。
pub fn serve_http(engine: Arc<ResidentEngine>, addr_str: &str) -> Result<(), String> {
    let addr: SocketAddr = addr_str
        .parse()
        .map_err(|e| format!("invalid --http address {addr_str:?}: {e}"))?;
    match addr.ip() {
        IpAddr::V4(ip) if ip.is_loopback() => {}
        IpAddr::V6(ip) if ip.is_loopback() => {}
        other => {
            return Err(format!(
                "refusing to bind non-loopback address {other}; use 127.0.0.1:PORT or [::1]:PORT"
            ))
        }
    }
    let listener = TcpListener::bind(addr).map_err(|e| format!("bind {addr} failed: {e}"))?;
    let actual_addr = listener.local_addr().map_err(|e| e.to_string())?;
    eprintln!("pm-atlas resident HTTP listening on http://{actual_addr}");

    serve_http_listener(engine, listener).map_err(|e| format!("resident HTTP failed: {e}"))
}

fn serve_http_listener(engine: Arc<ResidentEngine>, listener: TcpListener) -> io::Result<()> {
    // Poll shutdown even if no client connects after /shutdown.
    listener.set_nonblocking(true)?;
    let shutdown = Arc::new(AtomicBool::new(false));
    let mut workers: Vec<thread::JoinHandle<()>> = Vec::with_capacity(MAX_HTTP_CONNECTIONS);
    let result = loop {
        if shutdown.load(Ordering::SeqCst) {
            break Ok(());
        }
        workers.retain(|worker| !worker.is_finished());
        if workers.len() == MAX_HTTP_CONNECTIONS {
            // Leave excess connections in the bounded OS accept queue.
            thread::sleep(HTTP_ACCEPT_POLL);
            continue;
        }
        let stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::Interrupted
                        | io::ErrorKind::ConnectionAborted
                        | io::ErrorKind::ConnectionReset
                ) =>
            {
                continue;
            }
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                thread::sleep(HTTP_ACCEPT_POLL);
                continue;
            }
            Err(e) => break Err(e),
        };
        let eng = Arc::clone(&engine);
        let sd = Arc::clone(&shutdown);
        match thread::Builder::new().spawn(move || {
            let _ = handle_http_connection(stream, &eng, &sd);
        }) {
            Ok(worker) => workers.push(worker),
            Err(e) => break Err(e),
        }
    };
    drop(listener);
    for worker in workers {
        let _ = worker.join();
    }
    result
}

// One deadline per I/O phase. Partial progress never restarts the clock.
// Work inside the search engine is not charged against either I/O budget.
struct HttpIo {
    stream: TcpStream,
    deadline: Instant,
}

impl HttpIo {
    fn remaining(&self) -> io::Result<Duration> {
        self.deadline
            .checked_duration_since(Instant::now())
            .filter(|time| !time.is_zero())
            .ok_or_else(|| io::Error::from(io::ErrorKind::TimedOut))
    }
}

impl Read for HttpIo {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        self.stream.set_read_timeout(Some(self.remaining()?))?;
        self.stream.read(buf)
    }
}

impl Write for HttpIo {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.stream.set_write_timeout(Some(self.remaining()?))?;
        self.stream.write(buf)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

type HttpError = (u16, &'static str);

fn request_io_error(e: io::Error) -> HttpError {
    match e.kind() {
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => (408, "request_timeout"),
        _ => (400, "invalid_request"),
    }
}

fn http_line(
    reader: &mut impl BufRead,
    limit: usize,
    overflow: HttpError,
) -> Result<String, HttpError> {
    let mut line = String::new();
    let n = reader
        .take((limit + 1) as u64)
        .read_line(&mut line)
        .map_err(request_io_error)?;
    if n > limit {
        return Err(overflow);
    }
    if !line.ends_with('\n') {
        return Err((400, "incomplete_line"));
    }
    Ok(line)
}

fn read_http_request(mut reader: impl BufRead) -> Result<(String, String, Vec<u8>), HttpError> {
    let request = http_line(&mut reader, MAX_HTTP_LINE_BYTES, (414, "uri_too_long"))?;
    let mut parts = request.split_ascii_whitespace();
    let (Some(method), Some(path), Some("HTTP/1.0" | "HTTP/1.1"), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err((400, "invalid_request_line"));
    };
    let mut length = None;
    let mut remaining = MAX_HTTP_HEADER_BYTES;
    let overflow = (431, "headers_too_large");
    for n in 0..=MAX_HTTP_HEADERS {
        let line = http_line(&mut reader, remaining.min(MAX_HTTP_LINE_BYTES), overflow)?;
        remaining -= line.len();
        if matches!(line.as_str(), "\r\n" | "\n") {
            break;
        }
        if n == MAX_HTTP_HEADERS {
            return Err(overflow);
        }
        let (key, value) = line.split_once(':').ok_or((400, "invalid_header"))?;
        if key.is_empty()
            || key
                .bytes()
                .any(|c| c.is_ascii_whitespace() || c.is_ascii_control())
        {
            return Err((400, "invalid_header"));
        }
        if key.eq_ignore_ascii_case("transfer-encoding") {
            return Err((400, "unsupported_transfer_encoding"));
        }
        if key.eq_ignore_ascii_case("content-length") {
            let value = value.trim();
            let invalid = (400, "invalid_content_length");
            if length.is_some() || !value.bytes().all(|c| c.is_ascii_digit()) {
                return Err(invalid);
            }
            length = Some(value.parse::<usize>().map_err(|_| invalid)?);
        }
    }
    let length = length.unwrap_or(0);
    if length > MAX_HTTP_BODY_BYTES {
        return Err((413, "body_too_large"));
    }
    let mut body = vec![0u8; length];
    reader.read_exact(&mut body).map_err(request_io_error)?;
    Ok((method.to_owned(), path.to_owned(), body))
}

fn handle_http_connection(
    stream: TcpStream,
    engine: &ResidentEngine,
    shutdown: &AtomicBool,
) -> io::Result<()> {
    // Accepted sockets may inherit nonblocking mode on some platforms.
    stream.set_nonblocking(false)?;
    let mut stream = HttpIo {
        stream,
        deadline: Instant::now() + HTTP_IO_TIMEOUT,
    };
    let (method, path, body_bytes) = match read_http_request(BufReader::new(&mut stream)) {
        Ok(request) => request,
        Err((status, error)) => {
            return write_http_json(
                &mut stream,
                status,
                &serde_json::json!({"ok": false, "error": error}),
            );
        }
    };

    let (status, payload) = match (method.as_str(), path.as_str()) {
        ("GET", "/health") => (
            200,
            serde_json::json!({"ok": true, "service": "pm-atlas-resident/v3"}),
        ),
        ("GET", "/stats") => (
            200,
            serde_json::json!({"ok": true, "stats": engine.stats()}),
        ),
        ("POST", "/refresh") => {
            let v = handle_rpc_request(engine, &serde_json::json!({"op": "refresh"}), shutdown);
            (if v["ok"] == true { 200 } else { 500 }, v)
        }
        ("POST", "/shutdown") => {
            let v = handle_rpc_request(engine, &serde_json::json!({"op": "shutdown"}), shutdown);
            (200, v)
        }
        ("POST", "/query") => match serde_json::from_slice::<serde_json::Value>(&body_bytes) {
            Ok(params) => {
                let req = serde_json::json!({"op": "query", "params": params});
                let v = handle_rpc_request(engine, &req, shutdown);
                (if v["ok"] == true { 200 } else { 400 }, v)
            }
            Err(e) => (
                400,
                serde_json::json!({"ok": false, "retrieval_status": STATUS_QUERY_FAILED, "error": format!("invalid JSON: {e}")}),
            ),
        },
        ("POST", "/upsert") => match serde_json::from_slice::<serde_json::Value>(&body_bytes) {
            Ok(doc) => {
                let req = serde_json::json!({"op": "upsert", "doc": doc});
                let v = handle_rpc_request(engine, &req, shutdown);
                (if v["ok"] == true { 200 } else { 400 }, v)
            }
            Err(e) => (
                400,
                serde_json::json!({"ok": false, "error": format!("invalid JSON: {e}")}),
            ),
        },
        ("POST", "/impact") => match serde_json::from_slice::<serde_json::Value>(&body_bytes) {
            Ok(body) => {
                let doc_id = body.get("doc_id").and_then(|x| x.as_str()).unwrap_or("");
                let req = serde_json::json!({"op": "impact", "doc_id": doc_id});
                let v = handle_rpc_request(engine, &req, shutdown);
                (if v["ok"] == true { 200 } else { 400 }, v)
            }
            Err(e) => (
                400,
                serde_json::json!({"ok": false, "error": format!("invalid JSON: {e}")}),
            ),
        },
        _ => (404, serde_json::json!({"ok": false, "error": "not_found"})),
    };
    write_http_json(&mut stream, status, &payload)
}

fn write_http_json(stream: &mut HttpIo, status: u16, val: &serde_json::Value) -> io::Result<()> {
    let body = serde_json::to_vec(val).unwrap_or_else(|_| b"{}".to_vec());
    stream.deadline = Instant::now() + HTTP_IO_TIMEOUT;
    let reason = match status {
        200 => "OK",
        400 => "Bad Request",
        404 => "Not Found",
        408 => "Request Timeout",
        413 => "Payload Too Large",
        414 => "URI Too Long",
        431 => "Request Header Fields Too Large",
        _ => "Internal Server Error",
    };
    let head = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
        body.len()
    );
    stream.write_all(head.as_bytes())?;
    stream.write_all(&body)?;
    stream.flush()
}

/// 压测报告结构。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BenchmarkReport {
    pub entries: usize,
    pub concurrency: usize,
    pub queries_per_thread: usize,
    pub total_queries: usize,
    pub build_ms: u64,
    pub incremental_upsert_ms: u64,
    pub latency_p50_ms: f64,
    pub latency_p95_ms: f64,
    pub latency_p99_ms: f64,
    pub latency_max_ms: f64,
    pub p95_target_ms: f64,
    pub incremental_target_ms: u64,
    pub passed: bool,
    pub stats: ResidentStats,
}

/// 运行 10 万条级别内存倒排并发压测，验证 `P95 <= 200ms` 与增量更新 `<= 60s`。
pub fn run_resident_benchmark(
    entries: usize,
    concurrency: usize,
    queries_per_thread: usize,
) -> BenchmarkReport {
    let topics = [
        "goldbach",
        "selberg",
        "vaughan",
        "liouville",
        "parity",
        "bilinear",
        "harman",
        "buchstab",
        "sieve",
        "majorarc",
        "minorarc",
        "divisor",
        "ramanujan",
        "mobius",
        "zeta",
        "siegel",
        "dispersion",
        "largesieve",
    ];
    let mut docs = Vec::with_capacity(entries);
    for i in 0..entries {
        let t1 = topics[i % topics.len()];
        let t2 = topics[(i / 7 + 3) % topics.len()];
        let cond = match i % 5 {
            0 => "unconditional",
            1 | 2 => "conditional",
            3 => "finite_numeric",
            _ => "barrier",
        };
        let kind = if cond == "barrier" {
            "barrier"
        } else if i % 2 == 0 {
            "lean_decl"
        } else {
            "handoff"
        };
        let assumptions = if cond == "unconditional" {
            Vec::new()
        } else {
            vec!["GRH_assumption".to_string()]
        };
        let mut depends_on = Vec::new();
        if i >= 10 {
            depends_on.push(format!("doc_{}", i - 3));
        }
        docs.push(SearchDocument {
            doc_id: format!("doc_{i}"),
            kind: kind.to_string(),
            title: format!("{t1}_{t2}_lemma_{i}"),
            summary: format!("Synthetic {cond} bound for {t1} and {t2} index {i}"),
            slot_id: if i % 2 == 0 { "lean-main" } else { "kb-v3" }.to_string(),
            source_path: format!("synthetic/{kind}/{i}.json"),
            line_no: 1,
            sha256: "0".repeat(64),
            conditionality: cond.to_string(),
            verification_status: if cond == "unconditional" {
                "verified"
            } else {
                "unverified"
            }
            .to_string(),
            trust_state: if cond == "unconditional" {
                "verified".to_string()
            } else {
                "reviewed".to_string()
            },
            needs_recheck: false,
            invalidated_by: Vec::new(),
            has_sorry: false,
            primitive_only: i % 3 == 0,
            assumptions,
            tags: vec![t1.to_string(), t2.to_string()],
            depends_on,
            refutes: Vec::new(),
            supersedes: Vec::new(),
            derived_from: Vec::new(),
            search_text: format!("{t1} {t2} parity sieve 奇偶障碍 筛权 estimate bound {i}"),
        });
    }

    let t_build = Instant::now();
    let engine = Arc::new(ResidentEngine::from_documents(docs));
    let build_ms = t_build.elapsed().as_millis() as u64;

    // 增量 upsert 100 条新文档耗时。
    let t_inc = Instant::now();
    for k in 0..100usize {
        let _ = engine.upsert(SearchDocument {
            doc_id: format!("inc_{k}"),
            kind: "barrier".to_string(),
            title: format!("incremental_barrier_{k}"),
            summary: format!("新增奇偶墙反例边界 {k}"),
            slot_id: "kb-v3".to_string(),
            source_path: format!("barriers/inc_{k}.json"),
            line_no: 1,
            sha256: "1".repeat(64),
            conditionality: "barrier".to_string(),
            verification_status: "verified".to_string(),
            trust_state: "verified".to_string(),
            needs_recheck: false,
            invalidated_by: Vec::new(),
            has_sorry: false,
            primitive_only: false,
            assumptions: Vec::new(),
            tags: vec!["parity".to_string(), "incremental".to_string()],
            depends_on: Vec::new(),
            refutes: vec![format!("doc_{}", k + 1)],
            supersedes: Vec::new(),
            derived_from: Vec::new(),
            search_text: format!("incremental parity barrier 奇偶墙 反例 {k}"),
        });
    }
    let incremental_upsert_ms = t_inc.elapsed().as_millis() as u64;

    let sample_queries = [
        ResidentQuery {
            query: "selberg vaughan".to_string(),
            limit: 10,
            include_barriers: true,
            ..Default::default()
        },
        ResidentQuery {
            query: "goldbach parity".to_string(),
            unconditional_only: true,
            limit: 10,
            include_barriers: true,
            ..Default::default()
        },
        ResidentQuery {
            query: "奇偶障碍".to_string(),
            limit: 10,
            include_barriers: true,
            ..Default::default()
        },
        ResidentQuery {
            query: "inc_42".to_string(),
            limit: 5,
            include_barriers: true,
            ..Default::default()
        },
    ];

    let workers = concurrency.max(1);
    let q_per = queries_per_thread.max(1);
    let mut handles = Vec::with_capacity(workers);
    for w in 0..workers {
        let eng = Arc::clone(&engine);
        let qs = sample_queries.to_vec();
        handles.push(thread::spawn(move || {
            let mut lats = Vec::with_capacity(q_per);
            for j in 0..q_per {
                let q = &qs[(w + j) % qs.len()];
                let t = Instant::now();
                let resp = eng.query(q);
                assert!(resp.ok, "query failed during bench: {:?}", resp.error);
                lats.push(t.elapsed().as_secs_f64() * 1000.0);
            }
            lats
        }));
    }

    let mut all_lats = Vec::with_capacity(workers * q_per);
    for h in handles {
        all_lats.extend(h.join().expect("bench worker thread"));
    }
    all_lats.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let pct = |p: f64| -> f64 {
        let idx = (((all_lats.len() - 1) as f64) * p).round() as usize;
        ((all_lats[idx] * 1000.0).round()) / 1000.0
    };
    let p50 = pct(0.50);
    let p95 = pct(0.95);
    let p99 = pct(0.99);
    let max_ms = ((all_lats[all_lats.len() - 1] * 1000.0).round()) / 1000.0;
    let passed = p95 <= 200.0 && incremental_upsert_ms <= 60_000;

    BenchmarkReport {
        entries,
        concurrency: workers,
        queries_per_thread: q_per,
        total_queries: all_lats.len(),
        build_ms,
        incremental_upsert_ms,
        latency_p50_ms: p50,
        latency_p95_ms: p95,
        latency_p99_ms: p99,
        latency_max_ms: max_ms,
        p95_target_ms: 200.0,
        incremental_target_ms: 60_000,
        passed,
        stats: engine.stats(),
    }
}

/// 真实检索准确度评测集单题定义。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RetrievalEvalCase {
    pub id: String,
    pub query: String,
    #[serde(default)]
    pub expected_ids: Vec<String>,
    #[serde(default)]
    pub unconditional_only: bool,
    #[serde(default)]
    pub include_barriers: Option<bool>,
    #[serde(default)]
    pub min_trust: Option<String>,
    #[serde(default)]
    pub expect_zero_hits: bool,
    #[serde(default)]
    pub expect_needs_recheck_id: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RetrievalEvalSuite {
    #[serde(default)]
    pub queries: Vec<RetrievalEvalCase>,
    #[serde(default = "default_top5_target")]
    pub top5_target: f64,
}

fn default_top5_target() -> f64 {
    0.90
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RetrievalEvalReport {
    pub total_cases: usize,
    pub hit_cases: usize,
    pub hit_passed: usize,
    pub top5_hit_rate: f64,
    pub zero_hit_cases: usize,
    pub zero_hit_passed: usize,
    pub zero_hit_accuracy: f64,
    pub conditionality_mislabel_count: usize,
    pub recheck_propagation_cases: usize,
    pub recheck_propagation_passed: usize,
    pub real_file_refresh_e2e_ms: Option<u64>,
    pub top5_target: f64,
    pub passed: bool,
    pub failures: Vec<String>,
}

/// 在真实语料上运行检索准确度评测（`Top-5`、条件防混标、空命中、依赖失活传播与真实落盘端到端刷新耗时）。
pub fn eval_retrieval(
    cfg: ResidentConfig,
    suite: &RetrievalEvalSuite,
    probe_real_refresh: bool,
) -> Result<RetrievalEvalReport, String> {
    if suite.queries.is_empty() {
        return Err("eval-retrieval requires at least one query".into());
    }
    for case in &suite.queries {
        let expects_hit = !case.expected_ids.is_empty() || case.expect_needs_recheck_id.is_some();
        if !case.expect_zero_hits && !expects_hit {
            return Err(format!("{}: unscored query without expectations", case.id));
        }
        if case.expect_zero_hits && expects_hit {
            return Err(format!(
                "{}: conflicting hit and zero-hit expectations",
                case.id
            ));
        }
        if case
            .expected_ids
            .iter()
            .chain(&case.expect_needs_recheck_id)
            .any(|id| id.trim().is_empty())
        {
            return Err(format!("{}: blank expected document ID", case.id));
        }
    }
    let engine = ResidentEngine::open(cfg.clone())?;
    let mut hit_cases = 0usize;
    let mut hit_passed = 0usize;
    let mut zero_hit_cases = 0usize;
    let mut zero_hit_passed = 0usize;
    let mut conditionality_mislabel_count = 0usize;
    let mut recheck_propagation_cases = 0usize;
    let mut recheck_propagation_passed = 0usize;
    let mut failures: Vec<String> = Vec::new();

    for case in &suite.queries {
        let q = ResidentQuery {
            query: case.query.clone(),
            unconditional_only: case.unconditional_only,
            include_barriers: case.include_barriers.unwrap_or(true),
            min_trust: case.min_trust.clone(),
            limit: 5,
            ..Default::default()
        };
        let resp = engine.query(&q);
        if !resp.ok {
            return Err(format!("{}: retrieval failed: {:?}", case.id, resp.error));
        }
        if case.unconditional_only {
            for h in &resp.hits {
                if h.conditionality != "unconditional"
                    || h.trust_state != "verified"
                    || h.needs_recheck
                    || h.has_sorry
                    || !h.assumptions.is_empty()
                {
                    conditionality_mislabel_count += 1;
                    failures.push(format!(
                        "{}: unconditional_only returned invalid hit {} (cond={}, trust={}, recheck={})",
                        case.id, h.doc_id, h.conditionality, h.trust_state, h.needs_recheck
                    ));
                }
            }
        }
        if case.expect_zero_hits {
            zero_hit_cases += 1;
            if resp.retrieval_status == STATUS_ZERO_DIRECT_HITS && resp.hits.is_empty() {
                zero_hit_passed += 1;
            } else {
                failures.push(format!(
                    "{}: expected zero_direct_hits, got {} ({} hits)",
                    case.id, resp.retrieval_status, resp.returned
                ));
            }
        } else if !case.expected_ids.is_empty() {
            hit_cases += 1;
            let got_ids: HashSet<&str> = resp.hits.iter().map(|h| h.doc_id.as_str()).collect();
            if case
                .expected_ids
                .iter()
                .any(|e| got_ids.contains(e.as_str()))
            {
                hit_passed += 1;
            } else {
                failures.push(format!(
                    "{}: expected any of {:?} in top-5, got {:?}",
                    case.id,
                    case.expected_ids,
                    resp.hits.iter().map(|h| &h.doc_id).collect::<Vec<_>>()
                ));
            }
        }
        if let Some(ref recheck_id) = case.expect_needs_recheck_id {
            recheck_propagation_cases += 1;
            let ok = resp
                .hits
                .iter()
                .any(|h| &h.doc_id == recheck_id && h.needs_recheck);
            if ok {
                recheck_propagation_passed += 1;
            } else {
                failures.push(format!(
                    "{}: expected {} marked needs_recheck=true",
                    case.id, recheck_id
                ));
            }
        }
    }

    let mut real_file_refresh_e2e_ms: Option<u64> = None;
    let mut refresh_hit = true;
    if probe_real_refresh {
        let nanos = std::time::SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let tmp_dir = std::env::temp_dir().join(format!("pm_atlas_eval_refresh_{nanos}"));
        let handoffs_dir = tmp_dir.join("handoffs");
        fs::create_dir_all(&handoffs_dir).map_err(|e| format!("create tmp dir failed: {e}"))?;
        let mut probe_cfg = cfg;
        probe_cfg.kb_v3_roots.push(tmp_dir.clone());
        let probe_engine = ResidentEngine::open(probe_cfg)?;
        let marker = format!("probe_refresh_marker_{nanos}");
        let probe_id = format!("handoff:eval_refresh_probe_{nanos}");
        let sample = serde_json::json!({
            "id": probe_id,
            "kind": "handoff",
            "title": format!("Refresh probe {marker}"),
            "findings": "End-to-end real file refresh latency check.",
            "conditionality": "conditional",
            "trust_state": "reviewed",
            "verification_status": "reviewed"
        });
        let t0 = Instant::now();
        fs::write(
            handoffs_dir.join("eval_probe.json"),
            serde_json::to_vec(&sample).unwrap(),
        )
        .map_err(|e| format!("write probe file failed: {e}"))?;
        let _ = probe_engine.refresh()?;
        let r = probe_engine.query(&ResidentQuery {
            query: marker,
            limit: 5,
            include_barriers: true,
            ..Default::default()
        });
        let e2e_ms = t0.elapsed().as_millis() as u64;
        let _ = fs::remove_dir_all(&tmp_dir);
        refresh_hit =
            r.retrieval_status == STATUS_DIRECT_HIT && r.hits.iter().any(|h| h.doc_id == probe_id);
        if !refresh_hit {
            failures.push("real_file_refresh probe did not hit after refresh".to_string());
        }
        real_file_refresh_e2e_ms = Some(e2e_ms);
    }

    let top5_hit_rate = if hit_cases == 0 {
        1.0
    } else {
        (hit_passed as f64) / (hit_cases as f64)
    };
    let zero_hit_accuracy = if zero_hit_cases == 0 {
        1.0
    } else {
        (zero_hit_passed as f64) / (zero_hit_cases as f64)
    };
    let recheck_ok = recheck_propagation_passed == recheck_propagation_cases;
    let refresh_ok = real_file_refresh_e2e_ms.is_none_or(|ms| ms <= 60_000);
    // 保留未命中题的诊断。将 failures 作为一票否决会把任意 Top-5 目标变成 100%。
    let passed = top5_hit_rate >= suite.top5_target
        && zero_hit_accuracy >= 1.0
        && conditionality_mislabel_count == 0
        && recheck_ok
        && refresh_ok
        && refresh_hit;

    Ok(RetrievalEvalReport {
        total_cases: suite.queries.len(),
        hit_cases,
        hit_passed,
        top5_hit_rate: (top5_hit_rate * 10_000.0).round() / 10_000.0,
        zero_hit_cases,
        zero_hit_passed,
        zero_hit_accuracy: (zero_hit_accuracy * 10_000.0).round() / 10_000.0,
        conditionality_mislabel_count,
        recheck_propagation_cases,
        recheck_propagation_passed,
        real_file_refresh_e2e_ms,
        top5_target: suite.top5_target,
        passed,
        failures,
    })
}

/// 仅供 `kb/v3/` 文档按目录增量检查导出路径与计数，避免未使用警告。
#[allow(dead_code)]
pub fn _resident_schema_tag() -> &'static str {
    "pm-atlas-resident/v3"
}

#[allow(dead_code)]
pub fn _summarize_kinds(docs: &[SearchDocument]) -> BTreeMap<String, usize> {
    let mut map = BTreeMap::new();
    for d in docs {
        *map.entry(d.kind.clone()).or_insert(0) += 1;
    }
    map
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn http_request_exact_limits_and_framing() {
        let request = b"POST /query HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}";
        let (method, path, body) = read_http_request(&request[..]).unwrap();
        assert_eq!(
            (method.as_str(), path.as_str(), body.as_slice()),
            ("POST", "/query", &b"{}"[..])
        );
        let check = |headers: &str| {
            let text = format!("POST /query HTTP/1.1\r\n{headers}\r\n");
            read_http_request(text.as_bytes()).unwrap_err().0
        };
        assert_eq!(check("Content-Length: 1\r\n"), 400);
        assert_eq!(check("Content-Length: +2\r\n"), 400);
        assert_eq!(check("Content-Length: 0\r\nContent-Length: 0\r\n"), 400);
        assert_eq!(check("Transfer-Encoding: chunked\r\n"), 400);
        assert_eq!(
            check(&format!("Content-Length: {}\r\n", MAX_HTTP_BODY_BYTES + 1)),
            413
        );
        assert_eq!(
            read_http_request(&b"GET /health HTTP/1.0\n"[..])
                .unwrap_err()
                .0,
            400
        );
        let mut lines = std::io::Cursor::new(vec![b'a'; MAX_HTTP_LINE_BYTES * 2]);
        assert_eq!(read_http_request(&mut lines).unwrap_err().0, 414);
        assert_eq!(lines.position(), (MAX_HTTP_LINE_BYTES + 1) as u64);
    }

    #[test]
    fn http_header_count_and_total_include_the_terminator() {
        let parse = |headers: &str| {
            let text = format!("GET /health HTTP/1.1\r\n{headers}\r\n");
            read_http_request(text.as_bytes())
        };
        let full = "X: x\r\n".repeat(MAX_HTTP_HEADERS);
        assert!(parse(&full).is_ok());
        assert_eq!(parse(&(full + "Y: y\r\n")).unwrap_err().0, 431);
        let field = |len: usize| format!("X:{}\r\n", "x".repeat(len - 4));
        assert!(parse(&field(MAX_HTTP_LINE_BYTES)).is_ok());
        assert_eq!(parse(&field(MAX_HTTP_LINE_BYTES + 1)).unwrap_err().0, 431);
        let bulk =
            field(MAX_HTTP_LINE_BYTES).repeat(MAX_HTTP_HEADER_BYTES / MAX_HTTP_LINE_BYTES - 1);
        assert!(parse(&(bulk.clone() + &field(MAX_HTTP_LINE_BYTES - 2))).is_ok());
        assert_eq!(
            parse(&(bulk + &field(MAX_HTTP_LINE_BYTES - 1)))
                .unwrap_err()
                .0,
            431
        );
    }

    #[test]
    fn http_shutdown_drains_without_another_accept() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = listener.local_addr().unwrap();
        let (done, stopped) = std::sync::mpsc::channel();
        let server = thread::spawn(move || {
            let engine = Arc::new(ResidentEngine::from_documents(Vec::new()));
            let _ = done.send(serve_http_listener(engine, listener));
        });
        let call = |method: &str, path: &str| {
            let mut client = TcpStream::connect_timeout(&addr, Duration::from_secs(3)).unwrap();
            client
                .set_read_timeout(Some(Duration::from_secs(3)))
                .unwrap();
            write!(
                client,
                "{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n"
            )
            .unwrap();
            let mut text = String::new();
            client.read_to_string(&mut text).unwrap();
            assert!(text.starts_with("HTTP/1.1 200 OK"));
            serde_json::from_str::<serde_json::Value>(text.split_once("\r\n\r\n").unwrap().1)
                .unwrap()
        };
        assert_eq!(call("GET", "/health")["ok"], true);
        assert_eq!(call("POST", "/shutdown")["shutdown"], true);
        stopped
            .recv_timeout(Duration::from_secs(3))
            .unwrap()
            .unwrap();
        server.join().unwrap();
    }

    fn temp_dir(tag: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("pm_atlas_resident_{tag}_{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn partial_english_qualifier_allows_a_prefix_or_one_edit() {
        for typed in ["siev", "seive", "sievve", "sive", "siewe"] {
            assert!(near_word(typed, "sieve"), "{typed}");
        }
        for typed in ["si", "side", "series", "筛法"] {
            assert!(!near_word(typed, "sieve"), "{typed}");
        }
    }

    #[test]
    fn short_math_queries_keep_topic_and_reject_incidental_overlap() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR"));
        let kb_root = std::env::var_os("PM1227_KB_V3_ROOT")
            .map(PathBuf::from)
            .filter(|p| p.is_dir())
            .or_else(|| {
                let ext = base.join("../../../external_kb/kb/v3");
                ext.is_dir().then_some(ext)
            })
            .unwrap_or_else(|| base.join("../../../kb/v3"));
        if !kb_root.join("references").is_dir() {
            return;
        }
        let engine = ResidentEngine::open(ResidentConfig {
            kb_v3_roots: vec![kb_root],
            ..Default::default()
        })
        .unwrap();
        let search = |query: &str| {
            engine.query(&ResidentQuery {
                query: query.into(),
                include_barriers: true,
                limit: 5,
                ..Default::default()
            })
        };
        for (query, expected) in [
            ("Selberg 筛法", "ref-selberg-linear-sieve"),
            ("Selberg seive", "ref-selberg-linear-sieve"),
            ("Selberg siev", "ref-selberg-linear-sieve"),
            ("Parseval 公式", "lemma-parseval-four"),
            ("小弧上的Parseval", "bar-minor-arc-l2"),
            ("筛权法", "lemma-mobius-sieve-bounds"),
            ("M_2<2", "bar-maynard-tao-m2"),
            ("f(2) = 0", "bar-linear-sieve-endpoint"),
            ("$L^2$", "bar-minor-arc-l2"),
        ] {
            let result = search(query);
            assert!(
                result.hits.iter().any(|h| h.doc_id == expected),
                "{query}: missing {expected}"
            );
        }
        let doc_ids = |query| {
            search(query)
                .hits
                .into_iter()
                .map(|h| h.doc_id)
                .collect::<Vec<_>>()
        };
        // 真实外部 KB 会随科研增长引入「上的」「弧上」「权法」等常见中文词，故此处验证核心主题召回与顺序稳定。
        let parseval_with_aux = doc_ids("小弧上的Parseval");
        let parseval_plain = doc_ids("小弧 Parseval");
        assert!(parseval_with_aux.len() >= 3 && parseval_plain.len() >= 3);
        assert_eq!(&parseval_with_aux[..3], &parseval_plain[..3]);
        assert!(parseval_with_aux
            .iter()
            .any(|id| id == "lemma-parseval-four"));
        assert!(parseval_with_aux.iter().any(|id| id == "bar-minor-arc-l2"));
        assert!(doc_ids("筛权法")
            .iter()
            .any(|id| id == "lemma-mobius-sieve-bounds"));
        assert!(doc_ids("筛权")
            .iter()
            .any(|id| id == "lemma-mobius-sieve-bounds"));
        for query in [
            "Hodge conjecture",
            "BSD rank parity for elliptic curves",
            "quantum parity check",
            "Navier–Stokes",
            "∯",
        ] {
            assert_eq!(
                search(query).retrieval_status,
                STATUS_ZERO_DIRECT_HITS,
                "{query}"
            );
        }

        // 用最小确定性 fixture 独立验证 L661 未知中文双字过滤逻辑，不受外部大仓增长影响。
        let fx_dir = temp_dir("unknown_cjk_bigrams");
        std::fs::write(
            fx_dir.join("lemma-parseval-four.json"),
            r#"{"id":"lemma-parseval-four","title":"小弧 Parseval 能量估计","kind":"lemma","conditionality":"unconditional","trust_state":"verified"}"#,
        )
        .unwrap();
        std::fs::write(
            fx_dir.join("bar-minor-arc-l2.json"),
            r#"{"id":"bar-minor-arc-l2","title":"小弧 Parseval 障碍","kind":"barrier","conditionality":"conditional","trust_state":"reviewed"}"#,
        )
        .unwrap();
        std::fs::write(
            fx_dir.join("lemma-mobius-sieve-bounds.json"),
            r#"{"id":"lemma-mobius-sieve-bounds","title":"筛权 边界估计","kind":"lemma","conditionality":"unconditional","trust_state":"reviewed"}"#,
        )
        .unwrap();
        let fx_engine = ResidentEngine::open(ResidentConfig {
            kb_v3_roots: vec![fx_dir.clone()],
            include_ledger: false,
            ..Default::default()
        })
        .unwrap();
        let fx_scores = |query: &str| {
            fx_engine
                .query(&ResidentQuery {
                    query: query.into(),
                    include_barriers: true,
                    limit: 5,
                    ..Default::default()
                })
                .hits
                .into_iter()
                .map(|h| (h.doc_id, h.score))
                .collect::<Vec<_>>()
        };
        assert_eq!(fx_scores("小弧上的Parseval"), fx_scores("小弧 Parseval"));
        assert_eq!(fx_scores("筛权法"), fx_scores("筛权"));
        let _ = std::fs::remove_dir_all(fx_dir);
    }

    #[test]
    fn refresh_reloads_downgrade_even_with_identical_file_metadata() {
        let dir = temp_dir("same_stat");
        let path = dir.join("lemma.json");
        let before = r#"{"id":"lemma:energy","title":"Parseval","kind":"lemma","conditionality":"unconditional","trust_state":"verified"}"#;
        let after = before.replace("verified", "reviewed");
        assert_eq!(before.len(), after.len());
        let write = |contents: &str| {
            fs::write(&path, contents).unwrap();
            let file = fs::OpenOptions::new().write(true).open(&path).unwrap();
            file.set_modified(UNIX_EPOCH + std::time::Duration::new(1_700_000_000, 100_000_000))
                .unwrap();
            file.metadata().unwrap().modified().unwrap()
        };
        let mtime = write(before);
        let engine = ResidentEngine::open(ResidentConfig {
            kb_v3_roots: vec![dir.clone()],
            include_ledger: false,
            ..Default::default()
        })
        .unwrap();
        let search = |unconditional_only| {
            engine.query(&ResidentQuery {
                query: "Parseval".into(),
                unconditional_only,
                ..Default::default()
            })
        };
        let generation = engine.stats().generation;
        assert_eq!(search(true).hits[0].sha256, sha256_hex(before.as_bytes()));
        assert_eq!(write(&after), mtime);
        assert_eq!(engine.refresh().unwrap().generation, generation + 1);
        assert_eq!(search(true).retrieval_status, STATUS_ZERO_DIRECT_HITS);
        let hit = &search(false).hits[0];
        assert_eq!(hit.trust_state, "reviewed");
        assert_eq!(hit.sha256, sha256_hex(after.as_bytes()));
        assert_eq!(engine.refresh().unwrap().generation, generation + 1);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn strict_unconditional_filter_and_cjk_search() {
        let docs = vec![
            SearchDocument {
                doc_id: "lemma:uncond_1".into(),
                kind: "lemma".into(),
                title: "无条件素数间距下界".into(),
                summary: "仅依赖 Lean 标准公理".into(),
                slot_id: "kb-v3".into(),
                source_path: "lemmas/uncond_1.json".into(),
                line_no: 1,
                sha256: "a".repeat(64),
                conditionality: "unconditional".into(),
                verification_status: "verified".into(),
                trust_state: "verified".into(),
                needs_recheck: false,
                invalidated_by: vec![],
                has_sorry: false,
                primitive_only: true,
                assumptions: vec![],
                tags: vec!["sieve".into()],
                depends_on: vec![],
                refutes: vec![],
                supersedes: vec![],
                derived_from: vec![],
                search_text: "无条件 素数 奇偶 sieve".into(),
            },
            SearchDocument {
                doc_id: "handoff:cond_1".into(),
                kind: "handoff".into(),
                title: "GRH 条件奇偶估计".into(),
                summary: "假设广义黎曼猜想".into(),
                slot_id: "kb-v3".into(),
                source_path: "handoffs/cond_1.json".into(),
                line_no: 1,
                sha256: "b".repeat(64),
                conditionality: "conditional".into(),
                verification_status: "reviewed".into(),
                trust_state: "reviewed".into(),
                needs_recheck: false,
                invalidated_by: vec![],
                has_sorry: false,
                primitive_only: false,
                assumptions: vec!["GRH".into()],
                tags: vec!["sieve".into()],
                depends_on: vec!["lemma:uncond_1".into()],
                refutes: vec![],
                supersedes: vec![],
                derived_from: vec![],
                search_text: "条件 GRH 奇偶 sieve".into(),
            },
            SearchDocument {
                doc_id: "barrier:b_1".into(),
                kind: "barrier".into(),
                title: "奇偶障碍反例".into(),
                summary: "排除线性筛法".into(),
                slot_id: "kb-v3".into(),
                source_path: "barriers/b_1.json".into(),
                line_no: 1,
                sha256: "c".repeat(64),
                conditionality: "barrier".into(),
                verification_status: "verified".into(),
                trust_state: "verified".into(),
                needs_recheck: false,
                invalidated_by: vec![],
                has_sorry: false,
                primitive_only: false,
                assumptions: vec![],
                tags: vec!["parity".into()],
                depends_on: vec![],
                refutes: vec!["handoff:cond_1".into()],
                supersedes: vec![],
                derived_from: vec![],
                search_text: "奇偶障碍 反例 sieve".into(),
            },
        ];

        let eng = ResidentEngine::from_documents(docs);

        // unconditional_only 必须只返回严格无条件条目。
        let r1 = eng.query(&ResidentQuery {
            query: "sieve".into(),
            unconditional_only: true,
            limit: 10,
            include_barriers: true,
            ..Default::default()
        });
        assert_eq!(r1.retrieval_status, STATUS_DIRECT_HIT);
        assert_eq!(r1.hits.len(), 1);
        assert_eq!(r1.hits[0].doc_id, "lemma:uncond_1");
        assert!(r1.hits[0]
            .neighbors
            .iter()
            .any(|n| n.doc_id == "handoff:cond_1"));

        // CJK 检索命中反例障碍。
        let r2 = eng.query(&ResidentQuery {
            query: "奇偶障碍".into(),
            limit: 10,
            include_barriers: true,
            ..Default::default()
        });
        assert_eq!(r2.retrieval_status, STATUS_DIRECT_HIT);
        assert_eq!(r2.hits[0].doc_id, "barrier:b_1");

        // include_barriers=false 时排除障碍。
        let r3 = eng.query(&ResidentQuery {
            query: "奇偶障碍".into(),
            limit: 10,
            include_barriers: false,
            ..Default::default()
        });
        assert_eq!(r3.retrieval_status, STATUS_ZERO_DIRECT_HITS);
        assert!(r3.stop_loss_hint.is_some());
    }

    #[test]
    fn loads_barrier_ledger_and_incremental_refresh_picks_up_new_kb_file() {
        let dir = temp_dir("inc");
        let barriers = dir.join("barriers");
        fs::create_dir_all(&barriers).unwrap();

        let eng = ResidentEngine::open(ResidentConfig {
            lean_roots: vec![],
            kb_v3_roots: vec![dir.clone()],
            include_ledger: true,
            threads: 2,
        })
        .unwrap();
        let st1 = eng.stats();
        assert!(
            st1.ledger_doc_count >= 300,
            "ledger should load 351 entries"
        );

        // 写入新障碍 JSON 后执行增量刷新。
        let sample = serde_json::json!({
            "id": "barrier:parity_test_xyz",
            "kind": "barrier",
            "title": "Test unique parity wall obstruction zqx99",
            "findings": "Refuted naive weight shift.",
            "conditionality": "unconditional",
            "assumptions": ["must_not_stay_unconditional"],
            "trust_state": "reviewed",
            "verification_status": "reviewed",
            "tags": ["parity", "test"]
        });
        fs::write(
            barriers.join("b.json"),
            serde_json::to_vec_pretty(&sample).unwrap(),
        )
        .unwrap();

        let st2 = eng.refresh().unwrap();
        assert_eq!(st2.kb_doc_count, 1);

        let r = eng.query(&ResidentQuery {
            query: "zqx99".into(),
            limit: 5,
            include_barriers: true,
            ..Default::default()
        });
        assert_eq!(r.retrieval_status, STATUS_DIRECT_HIT);
        assert_eq!(r.hits[0].doc_id, "barrier:parity_test_xyz");
        // 防混标规则：含 assumptions 且 kind=barrier 自动降级为 conditional。
        assert_eq!(r.hits[0].conditionality, "conditional");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn concurrent_reads_and_upsert_are_safe() {
        let eng = Arc::new(ResidentEngine::from_documents(Vec::new()));
        // 空库返回 kb_empty。
        assert_eq!(
            eng.query(&ResidentQuery {
                query: "abc".into(),
                ..Default::default()
            })
            .retrieval_status,
            STATUS_KB_EMPTY
        );

        let mut threads = Vec::new();
        for i in 0..8usize {
            let e = Arc::clone(&eng);
            threads.push(thread::spawn(move || {
                e.upsert(SearchDocument {
                    doc_id: format!("conc_{i}"),
                    kind: "handoff".into(),
                    title: format!("并发交接 {i}"),
                    summary: "parallel test".into(),
                    slot_id: "kb-v3".into(),
                    source_path: format!("handoffs/{i}.json"),
                    line_no: 1,
                    sha256: "0".repeat(64),
                    conditionality: "conditional".into(),
                    verification_status: "reviewed".into(),
                    trust_state: "reviewed".into(),
                    needs_recheck: false,
                    invalidated_by: vec![],
                    has_sorry: false,
                    primitive_only: false,
                    assumptions: vec![],
                    tags: vec!["conc".into()],
                    depends_on: vec![],
                    refutes: vec![],
                    supersedes: vec![],
                    derived_from: vec![],
                    search_text: format!("parallel concurrency 并发 {i}"),
                })
                .unwrap();
                let r = e.query(&ResidentQuery {
                    query: "parallel".into(),
                    limit: 10,
                    include_barriers: true,
                    ..Default::default()
                });
                assert_eq!(r.retrieval_status, STATUS_DIRECT_HIT);
            }));
        }
        for t in threads {
            t.join().unwrap();
        }
        assert_eq!(eng.stats().doc_count, 8);
    }

    #[test]
    fn drafts_are_isolated_and_invalidation_propagates_transitively() {
        let dir = temp_dir("trust_inv");
        let drafts = dir.join("_drafts");
        let lemmas = dir.join("lemmas");
        let barriers = dir.join("barriers");
        fs::create_dir_all(&drafts).unwrap();
        fs::create_dir_all(&lemmas).unwrap();
        fs::create_dir_all(&barriers).unwrap();

        // 草稿即使写在 _drafts/ 且伪造 verified 也必须被索引跳过。
        fs::write(
            drafts.join("draft_poison.json"),
            serde_json::to_vec(&serde_json::json!({
                "id": "lemma:draft_poison",
                "kind": "lemma",
                "title": "Unreviewed poison secret_tok_d99",
                "conditionality": "unconditional",
                "trust_state": "verified",
                "verification_status": "verified"
            }))
            .unwrap(),
        )
        .unwrap();

        fs::write(
            lemmas.join("a.json"),
            serde_json::to_vec(&serde_json::json!({
                "id": "lemma:a",
                "kind": "lemma",
                "title": "Upstream lemma A",
                "conditionality": "unconditional",
                "trust_state": "verified",
                "verification_status": "verified"
            }))
            .unwrap(),
        )
        .unwrap();
        fs::write(
            lemmas.join("b.json"),
            serde_json::to_vec(&serde_json::json!({
                "id": "lemma:b",
                "kind": "lemma",
                "title": "Downstream lemma B marker_b_77",
                "conditionality": "unconditional",
                "trust_state": "verified",
                "verification_status": "verified",
                "depends_on": ["lemma:a"]
            }))
            .unwrap(),
        )
        .unwrap();
        fs::write(
            lemmas.join("c.json"),
            serde_json::to_vec(&serde_json::json!({
                "id": "lemma:c",
                "kind": "lemma",
                "title": "Leaf lemma C marker_c_88",
                "conditionality": "unconditional",
                "trust_state": "verified",
                "verification_status": "verified",
                "derived_from": ["lemma:b"]
            }))
            .unwrap(),
        )
        .unwrap();
        fs::write(
            barriers.join("r1.json"),
            serde_json::to_vec(&serde_json::json!({
                "id": "barrier:r1",
                "kind": "barrier",
                "title": "Refutes lemma A",
                "conditionality": "barrier",
                "trust_state": "reviewed",
                "verification_status": "reviewed",
                "refutes": ["lemma:a"]
            }))
            .unwrap(),
        )
        .unwrap();

        let eng = ResidentEngine::open(ResidentConfig {
            lean_roots: vec![],
            kb_v3_roots: vec![dir.clone()],
            include_ledger: false,
            threads: 2,
        })
        .unwrap();

        // 1. 草稿彻底隔离。
        let rd = eng.query(&ResidentQuery {
            query: "secret_tok_d99".into(),
            include_drafts: true,
            ..Default::default()
        });
        assert_eq!(rd.retrieval_status, STATUS_ZERO_DIRECT_HITS);

        // 2. 传递失活传播：barrier:r1 -> lemma:a -> lemma:b -> lemma:c。
        let rc = eng.query(&ResidentQuery {
            query: "marker_c_88".into(),
            ..Default::default()
        });
        assert_eq!(rc.retrieval_status, STATUS_DIRECT_HIT);
        assert!(rc.hits[0].needs_recheck);
        assert!(rc.hits[0]
            .invalidated_by
            .contains(&"barrier:r1".to_string()));

        // 3. unconditional_only 必须排除已失活条目 lemma:c。
        let ru = eng.query(&ResidentQuery {
            query: "marker_c_88".into(),
            unconditional_only: true,
            ..Default::default()
        });
        assert_eq!(ru.retrieval_status, STATUS_ZERO_DIRECT_HITS);

        // 4. impact RPC 返回完整下游清单。
        let imp = eng.impact("lemma:a");
        assert_eq!(imp["impacted_count"], 2);

        // 5. 无变更 refresh() 短路且不递增 generation。
        let g1 = eng.stats().generation;
        let st2 = eng.refresh().unwrap();
        assert_eq!(st2.generation, g1);

        // 6. eval_retrieval 夹具自测通过。
        let suite = RetrievalEvalSuite {
            top5_target: 0.90,
            queries: vec![
                RetrievalEvalCase {
                    id: "q_recheck".into(),
                    query: "marker_c_88".into(),
                    expected_ids: vec!["lemma:c".into()],
                    unconditional_only: false,
                    include_barriers: None,
                    min_trust: None,
                    expect_zero_hits: false,
                    expect_needs_recheck_id: Some("lemma:c".into()),
                },
                RetrievalEvalCase {
                    id: "q_zero".into(),
                    query: "nonexistent_zeta_99999".into(),
                    expected_ids: vec![],
                    unconditional_only: true,
                    include_barriers: None,
                    min_trust: None,
                    expect_zero_hits: true,
                    expect_needs_recheck_id: None,
                },
            ],
        };
        let report = eval_retrieval(
            ResidentConfig {
                lean_roots: vec![],
                kb_v3_roots: vec![dir.clone()],
                include_ledger: false,
                threads: 2,
            },
            &suite,
            true,
        )
        .unwrap();
        assert!(report.passed, "eval failures: {:?}", report.failures);
        assert!(report.real_file_refresh_e2e_ms.is_some());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn unconditional_counterexample_keeps_label_but_is_excluded_from_strict_mode() {
        let dir = std::env::temp_dir().join(format!(
            "pm_atlas_cex_uncond_{}",
            std::time::SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let cex_dir = dir.join("counterexamples");
        fs::create_dir_all(&cex_dir).unwrap();
        let card = serde_json::json!({
            "id": "cex-uncond-probe-99",
            "title": "S24 unconditional counterexample cex_uncond_tok",
            "kind": "counterexample",
            "conditionality": "unconditional",
            "trust_state": "reviewed",
            "assumptions": [],
            "findings": "Finite explicit witness without assumptions."
        });
        fs::write(
            cex_dir.join("cex-uncond-probe-99.json"),
            serde_json::to_string_pretty(&card).unwrap(),
        )
        .unwrap();

        let eng = ResidentEngine::open(ResidentConfig {
            lean_roots: vec![],
            kb_v3_roots: vec![dir.clone()],
            include_ledger: false,
            threads: 2,
        })
        .unwrap();

        let normal = eng.query(&ResidentQuery {
            query: "cex_uncond_tok".into(),
            include_barriers: true,
            limit: 5,
            ..Default::default()
        });
        assert_eq!(normal.hits.len(), 1);
        assert_eq!(normal.hits[0].doc_id, "cex-uncond-probe-99");
        assert_eq!(normal.hits[0].conditionality, "unconditional");

        let strict = eng.query(&ResidentQuery {
            query: "cex_uncond_tok".into(),
            include_barriers: true,
            unconditional_only: true,
            limit: 5,
            ..Default::default()
        });
        assert_eq!(strict.hits.len(), 0);

        let _ = fs::remove_dir_all(&dir);
    }
}
