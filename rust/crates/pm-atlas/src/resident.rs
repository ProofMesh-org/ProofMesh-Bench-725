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
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use std::thread;
use std::time::{Duration, Instant};

const MAX_REQUEST_BYTES: usize = 8 * 1024 * 1024;
const MAX_HEADER_BYTES: u64 = 16 * 1024;
const MAX_CONNECTIONS: usize = 32;
const IO_TIMEOUT: Duration = Duration::from_secs(10);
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
    /// 严格无条件判定：任何带有前提、`sorry` 或猜想/障碍/反例标签的条目一律返回 `false`。
    pub fn is_strict_unconditional(&self) -> bool {
        self.conditionality == "unconditional"
            && self.verification_status == "verified"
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
    #[serde(default = "default_limit")]
    pub limit: usize,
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
    eligible: OnceLock<Vec<bool>>,
    /// 词元 -> `(doc_idx, weight)` 倒排表，按权重降序排列。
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

impl ResidentSnapshot {
    fn from_docs(docs: Vec<SearchDocument>, generation: u64, last_refresh_ms: u64) -> Self {
        let mut id_to_idx: HashMap<String, usize> = HashMap::with_capacity(docs.len());
        let mut inverted: HashMap<String, Vec<(u32, f32)>> = HashMap::new();
        let mut graph_out: HashMap<String, Vec<(String, String)>> = HashMap::new();
        let mut graph_in: HashMap<String, Vec<(String, String)>> = HashMap::new();
        let mut lean_doc_count = 0usize;
        let mut kb_doc_count = 0usize;
        let mut ledger_doc_count = 0usize;
        let mut edge_count = 0usize;

        for (idx, doc) in docs.iter().enumerate() {
            id_to_idx.insert(doc.doc_id.to_lowercase(), idx);
            match doc.kind.as_str() {
                "lean_decl" => lean_doc_count += 1,
                "ledger_failure" => ledger_doc_count += 1,
                _ => kb_doc_count += 1,
            }
            index_doc_tokens(idx as u32, doc, &mut inverted);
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
            postings.sort_unstable_by(|a, b| {
                b.1.partial_cmp(&a.1)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then_with(|| a.0.cmp(&b.0))
            });
        }

        Self {
            docs,
            id_to_idx,
            eligible: OnceLock::new(),
            inverted,
            graph_out,
            graph_in,
            lean_doc_count,
            kb_doc_count,
            ledger_doc_count,
            edge_count,
            generation,
            last_refresh_ms,
        }
    }

    /// 增量插入或覆盖单条文档（实时生效，无需全库重建）。
    fn upsert_in_place(&mut self, doc: SearchDocument) {
        let key = doc.doc_id.to_lowercase();
        self.eligible.take();
        let idx = if let Some(&old_idx) = self.id_to_idx.get(&key) {
            // 更新统计计数：先减旧后加新。
            let old = &self.docs[old_idx];
            match old.kind.as_str() {
                "lean_decl" => self.lean_doc_count = self.lean_doc_count.saturating_sub(1),
                "ledger_failure" => self.ledger_doc_count = self.ledger_doc_count.saturating_sub(1),
                _ => self.kb_doc_count = self.kb_doc_count.saturating_sub(1),
            }
            let mut previous = HashMap::new();
            collect_doc_token_weights(old, &mut previous);
            for token in previous.keys() {
                if let Some(list) = self.inverted.get_mut(token) {
                    list.retain(|(id, _)| *id != old_idx as u32);
                    if list.is_empty() {
                        self.inverted.remove(token);
                    }
                }
            }
            // 移除旧图边（防止邻居脏数据）。
            if let Some(old_edges) = self.graph_out.remove(&key) {
                self.edge_count = self.edge_count.saturating_sub(old_edges.len());
                for (rel, target) in old_edges {
                    if let Some(in_list) = self.graph_in.get_mut(&target) {
                        in_list.retain(|(r, src)| !(r == &rel && src == &key));
                        if in_list.is_empty() {
                            self.graph_in.remove(&target);
                        }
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
        let mut weights = HashMap::new();
        collect_doc_token_weights(doc_ref, &mut weights);
        for (token, weight) in weights {
            let list = self.inverted.entry(token).or_default();
            let pos = list.partition_point(|&(_, w)| w >= weight);
            list.insert(pos, (idx as u32, weight));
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

    // 仅从已核验且没有前提的根开始放行。缺失、歧义、环及其后代不会入队。
    // 声明名区分大小写，不能使用全文检索的折叠键解析依赖。
    fn eligible(&self) -> &[bool] {
        self.eligible.get_or_init(|| {
            let mut ids = HashMap::new();
            for (idx, doc) in self.docs.iter().enumerate() {
                ids.entry(doc.doc_id.as_str())
                    .and_modify(|slot| *slot = None)
                    .or_insert(Some(idx));
            }
            let mut allowed = vec![false; self.docs.len()];
            let mut pending = vec![0usize; self.docs.len()];
            let mut children = vec![Vec::new(); self.docs.len()];
            let mut ready = Vec::new();
            for (idx, doc) in self.docs.iter().enumerate() {
                if !doc.is_strict_unconditional() || ids[doc.doc_id.as_str()].is_none() {
                    continue;
                }
                for parent in doc.depends_on.iter().chain(&doc.derived_from) {
                    pending[idx] += 1;
                    if let Some(Some(p)) = ids.get(parent.as_str()) {
                        children[*p].push(idx);
                    }
                }
                if pending[idx] == 0 {
                    ready.push(idx);
                }
            }
            while let Some(idx) = ready.pop() {
                allowed[idx] = true;
                for &child in &children[idx] {
                    pending[child] -= 1;
                    if pending[child] == 0 {
                        ready.push(child);
                    }
                }
            }
            allowed
        })
    }

    fn matches_filters(&self, idx: usize, q: &ResidentQuery) -> bool {
        let doc = &self.docs[idx];
        if !q.include_barriers && doc.is_barrier_like() {
            return false;
        }
        if q.unconditional_only && !self.eligible()[idx] {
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

    fn gather_neighbors(&self, doc_id: &str, q: &ResidentQuery) -> Vec<NeighborSummary> {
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
                // 仍可提示明确标注的条件邻居，不能借邻居泄漏伪无条件标签。
                if (q.unconditional_only
                    && d.conditionality == "unconditional"
                    && !self.eligible()[idx])
                    || (!q.include_barriers && d.is_barrier_like())
                {
                    return;
                }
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
        let tokens = tokenize_query(q_trim);

        let mut scored: Vec<(f32, usize)> = Vec::new();
        if tokens.is_empty() {
            for (idx, doc) in self.docs.iter().enumerate() {
                if self.matches_filters(idx, q) {
                    let boost = if doc.is_strict_unconditional() {
                        1.1
                    } else {
                        1.0
                    };
                    scored.push((boost, idx));
                }
            }
        } else {
            // 倒排表按权重降序排列；利用 thread_local! 稀疏累加器消除每次查询的 HashMap 分配与竞争。
            const HIGH_DF_CAP: usize = 4_096;
            let mut lists: Vec<&[(u32, f32)]> = Vec::with_capacity(tokens.len());
            for tok in &tokens {
                if let Some(postings) = self.inverted.get(tok) {
                    lists.push(postings.as_slice());
                }
            }
            lists.sort_by_key(|p| p.len());

            let total_f = total_indexed as f32;
            let exact_idx_opt = self.id_to_idx.get(&q_trim.to_lowercase()).copied();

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

            let min_terms = if tokens.len() >= 3 {
                (tokens.len() * 2).div_ceil(3)
            } else {
                1
            };

            let mut touched_results: Vec<(f32, usize)> = Vec::new();
            SCRATCH.with(|cell| {
                let mut sc = cell.borrow_mut();
                if sc.scores.len() < total_indexed {
                    sc.scores.resize(total_indexed, 0.0);
                    sc.hits.resize(total_indexed, 0);
                }
                sc.touched.clear();

                // 若单高频词元且无严格过滤冲突，顺序扫描时一旦找到足够多命中候选立即止步。
                if all_high_df && lists.len() == 1 {
                    let postings = lists[0];
                    let df = postings.len().max(1) as f32;
                    let idf = (1.0 + (total_f - df + 0.5) / (df + 0.5)).ln().max(0.1);
                    let target_collect = (limit * 4).max(64);
                    for &(doc_idx, w) in postings {
                        let idx = doc_idx as usize;
                        let doc = &self.docs[idx];
                        if !self.matches_filters(idx, q) {
                            continue;
                        }
                        let mut score = w * idf;
                        if doc.verification_status == "verified" {
                            score *= 1.15;
                        }
                        if doc.is_strict_unconditional() && !q.unconditional_only {
                            score *= 1.05;
                        }
                        if Some(idx) == exact_idx_opt {
                            score += 20.0;
                        }
                        touched_results.push((score, idx));
                        if touched_results.len() >= target_collect {
                            break;
                        }
                    }
                    if let Some(exact_idx) = exact_idx_opt {
                        if !touched_results.iter().any(|(_, i)| *i == exact_idx)
                            && self.matches_filters(exact_idx, q)
                        {
                            touched_results.push((20.0, exact_idx));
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

                if let Some(exact_idx) = exact_idx_opt {
                    if sc.hits[exact_idx] == 0 {
                        sc.touched.push(exact_idx as u32);
                    }
                    sc.scores[exact_idx] += 20.0;
                    sc.hits[exact_idx] = tokens.len() as u16;
                }

                for ti in 0..sc.touched.len() {
                    let idx = sc.touched[ti] as usize;
                    let base_score = sc.scores[idx];
                    let hit_terms = sc.hits[idx] as usize;
                    sc.scores[idx] = 0.0;
                    sc.hits[idx] = 0;

                    let doc = &self.docs[idx];
                    if !self.matches_filters(idx, q) {
                        continue;
                    }
                    if hit_terms < min_terms && base_score < 15.0 {
                        continue;
                    }
                    let coverage = (hit_terms as f32) / (tokens.len() as f32);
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

        let total_matched = scored.len();
        scored.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| self.docs[a.1].doc_id.cmp(&self.docs[b.1].doc_id))
        });
        scored.truncate(limit);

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
                    has_sorry: d.has_sorry,
                    primitive_only: d.primitive_only,
                    assumptions: d.assumptions.clone(),
                    tags: d.tags.clone(),
                    neighbors: self.gather_neighbors(&d.doc_id, q),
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

/// 按文件指纹缓存解析结果，支持秒级增量刷新。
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
    file_cache: Mutex<HashMap<PathBuf, Arc<FileCacheRecord>>>,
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
            file_cache: Mutex::new(HashMap::new()),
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
            file_cache: Mutex::new(HashMap::new()),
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
        let _writer = self
            .file_cache
            .lock()
            .map_err(|_| "file cache lock poisoned")?;
        let mut snap = self
            .snapshot
            .write()
            .map_err(|_| "snapshot lock poisoned".to_string())?;
        snap.upsert_in_place(doc);
        Ok(snap.stats())
    }

    /// 执行增量刷新：按 SHA-256 仅重解析变更文件，随后原子切换读视图。
    pub fn refresh(&self) -> Result<ResidentStats, String> {
        let t0 = Instant::now();
        // 与 upsert 串行发布，整个构建期间旧快照仍可读。
        let mut cache = self
            .file_cache
            .lock()
            .map_err(|_| "file cache lock poisoned")?;
        let mut next_cache = HashMap::new();
        let mut all_docs: Vec<SearchDocument> = Vec::with_capacity(self.ledger_docs.len());
        all_docs.extend(self.ledger_docs.iter().cloned());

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
                    all_docs.push(SearchDocument {
                        doc_id: e.qualified_name.clone(),
                        kind: "lean_decl".to_string(),
                        title: e.qualified_name,
                        summary,
                        slot_id: e.slot_id,
                        source_path: e.rel_path,
                        line_no: e.line_no,
                        sha256: e.file_sha256,
                        conditionality: cond.to_string(),
                        verification_status: if e.has_sorry {
                            "unverified"
                        } else {
                            "static_parsed"
                        }
                        .to_string(),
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

        // 2. 即使时间戳与长度均相同也要核对内容。失败时丢弃暂存缓存。
        let mut kb_ids = HashSet::new();
        for root in &self.cfg.kb_v3_roots {
            if !root.try_exists().map_err(|e| e.to_string())? {
                continue;
            }
            let mut files = Vec::new();
            collect_kb_files(root, &mut files).map_err(|e| e.to_string())?;
            files.sort();
            for path in files {
                let mut raw = Vec::new();
                fs::File::open(&path)
                    .and_then(|file| file.take(MAX_KB_FILE_BYTES + 1).read_to_end(&mut raw))
                    .map_err(|e| format!("{}: {e}", path.display()))?;
                if raw.len() as u64 > MAX_KB_FILE_BYTES {
                    return Err(format!("oversized KB file: {}", path.display()));
                }
                let sha256 = sha256_hex(&raw);
                let rec = match cache.get(&path) {
                    Some(rec) if rec.sha256 == sha256 => Arc::clone(rec),
                    _ => {
                        let docs = parse_kb_file(root, &path, &raw, &sha256)
                            .map_err(|e| format!("{}: {e}", path.display()))?;
                        Arc::new(FileCacheRecord { sha256, docs })
                    }
                };
                for doc in &rec.docs {
                    if !kb_ids.insert(doc.doc_id.to_lowercase()) {
                        return Err(format!("duplicate KB id: {}", doc.doc_id));
                    }
                    all_docs.push(doc.clone());
                }
                next_cache.insert(path, rec);
            }
        }

        let next_gen = self
            .snapshot
            .read()
            .map_err(|_| "snapshot lock poisoned".to_string())?
            .generation
            + 1;
        let elapsed_ms = t0.elapsed().as_millis() as u64;
        let new_snap = ResidentSnapshot::from_docs(all_docs, next_gen, elapsed_ms);
        let stats = new_snap.stats();
        let mut guard = self
            .snapshot
            .write()
            .map_err(|_| "snapshot lock poisoned".to_string())?;
        *guard = new_snap;
        *cache = next_cache;
        Ok(stats)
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

fn collect_kb_files(dir: &Path, out: &mut Vec<PathBuf>) -> io::Result<()> {
    for ent in fs::read_dir(dir)? {
        let ent = ent?;
        let p = ent.path();
        if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
            if name.starts_with('.') || SKIP_DIRS.contains(&name) {
                continue;
            }
        }
        let ft = ent.file_type()?;
        if ft.is_symlink() {
            continue;
        }
        if ft.is_dir() {
            collect_kb_files(&p, out)?;
        } else if ft.is_file() {
            if let Some(ext) = p.extension().and_then(|s| s.to_str()) {
                if ext.eq_ignore_ascii_case("json") || ext.eq_ignore_ascii_case("md") {
                    out.push(p);
                }
            }
        }
    }
    Ok(())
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

// 文件和 RPC 共用边解析规则，不允许畸形字段被静默解释为空依赖。
fn dependency_fields(obj: &serde_json::Value) -> Result<Vec<String>, String> {
    let mut deps = Vec::new();
    for key in [
        "depends_on",
        "parent_ids",
        "referenced_decls",
        "derived_from",
        "assumptions",
    ] {
        if let Some(value) = obj.get(key) {
            let items = value.as_array().ok_or_else(|| format!("invalid {key}"))?;
            for item in items {
                let name = item
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(|| format!("invalid {key}"))?;
                if !matches!(key, "derived_from" | "assumptions") {
                    deps.push(name.to_owned());
                }
            }
        }
    }
    Ok(deps)
}

fn parse_kb_file(
    root: &Path,
    path: &Path,
    raw: &[u8],
    sha256: &str,
) -> Result<Vec<SearchDocument>, String> {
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
        let v: serde_json::Value = serde_json::from_slice(raw).map_err(|e| e.to_string())?;
        let obj = v.as_object().ok_or("expected KB object")?;
        let depends_on = dependency_fields(&v)?;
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
        // 防混标：只要含实质前提或属于猜想/障碍，绝不允许保持 unconditional。
        if conditionality == "unconditional"
            && (!assumptions.is_empty()
                || obj
                    .get("dependency_tier")
                    .is_some_and(|v| v != "unconditional")
                || matches!(
                    obj.get("status").and_then(|s| s.as_str()),
                    Some("refuted" | "counterexample" | "conditional" | "unverified" | "retracted")
                )
                || matches!(kind.as_str(), "conjecture" | "barrier" | "counterexample"))
        {
            conditionality = "conditional".to_string();
        }
        let verification_status = obj
            .get("verification_status")
            .or_else(|| obj.get("status"))
            .and_then(|x| x.as_str())
            .unwrap_or("unverified")
            .to_string();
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
        return Ok(vec![SearchDocument {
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
            has_sorry: obj.get("has_sorry").is_some_and(|v| v != false),
            primitive_only: false,
            assumptions,
            tags,
            depends_on,
            refutes,
            supersedes,
            derived_from,
            search_text,
        }]);
    }

    // Markdown 文件按摘要文档收录。
    let text = String::from_utf8_lossy(raw);
    let title = text
        .lines()
        .find(|l| !l.trim().is_empty())
        .map(|l| l.trim().trim_start_matches('#').trim())
        .unwrap_or(&rel)
        .to_string();
    Ok(vec![SearchDocument {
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
        has_sorry: false,
        primitive_only: false,
        assumptions: Vec::new(),
        tags: vec![inferred_kind.to_string()],
        depends_on: Vec::new(),
        refutes: Vec::new(),
        supersedes: Vec::new(),
        derived_from: Vec::new(),
        search_text: format!("{rel} {text}"),
    }])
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
    out
}

fn tokenize_query(query: &str) -> Vec<String> {
    let mut seen = BTreeSet::new();
    let mut out = Vec::new();
    for tok in tokenize_text(query) {
        if seen.insert(tok.clone()) {
            out.push(tok);
        }
    }
    out
}

fn collect_doc_token_weights(doc: &SearchDocument, weights: &mut HashMap<String, f32>) {
    for tok in tokenize_text(&doc.doc_id) {
        *weights.entry(tok).or_insert(0.0) += 4.0;
    }
    for tok in tokenize_text(&doc.title) {
        *weights.entry(tok).or_insert(0.0) += 3.0;
    }
    for tag in &doc.tags {
        for tok in tokenize_text(tag) {
            *weights.entry(tok).or_insert(0.0) += 2.0;
        }
    }
    for tok in tokenize_text(&doc.summary) {
        *weights.entry(tok).or_insert(0.0) += 1.5;
    }
    // 正文每词上限计权，避免超长文本淹没短标题匹配。
    let mut body_tf: HashMap<String, u32> = HashMap::new();
    for tok in tokenize_text(&doc.search_text) {
        let c = body_tf.entry(tok).or_insert(0);
        if *c < 5 {
            *c += 1;
        }
    }
    for (tok, tf) in body_tf {
        *weights.entry(tok).or_insert(0.0) += (tf as f32).sqrt();
    }
}

fn index_doc_tokens(
    doc_idx: u32,
    doc: &SearchDocument,
    inverted: &mut HashMap<String, Vec<(u32, f32)>>,
) {
    let mut weights: HashMap<String, f32> = HashMap::new();
    collect_doc_token_weights(doc, &mut weights);
    for (tok, w) in weights {
        inverted.entry(tok).or_default().push((doc_idx, w));
    }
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
            let parsed = dependency_fields(doc_val).and_then(|deps| {
                let mut doc: SearchDocument =
                    serde_json::from_value(doc_val.clone()).map_err(|e| e.to_string())?;
                doc.depends_on = deps;
                Ok(doc)
            });
            match parsed {
                Ok(doc) => match engine.upsert(doc) {
                    Ok(stats) => serde_json::json!({"ok": true, "stats": stats}),
                    Err(e) => serde_json::json!({"ok": false, "error": e}),
                },
                Err(e) => serde_json::json!({"ok": false, "error": format!("invalid doc: {e}")}),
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

    let mut input = stdin.lock();
    loop {
        let mut raw = Vec::new();
        let size = input
            .by_ref()
            .take(MAX_REQUEST_BYTES as u64 + 1)
            .read_until(b'\n', &mut raw)
            .map_err(|e| format!("stdin read failed: {e}"))?;
        if size == 0 {
            break;
        }
        if size > MAX_REQUEST_BYTES {
            // 关闭当前会话，绝不将超限帧的后缀当作另一条指令。
            let error = serde_json::json!({"ok":false, "retrieval_status":STATUS_QUERY_FAILED, "error":"body_too_large"});
            writeln!(out, "{error}")
                .and_then(|_| out.flush())
                .map_err(|e| e.to_string())?;
            break;
        }
        let line = std::str::from_utf8(&raw).map_err(|e| e.to_string())?;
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

    let shutdown = Arc::new(AtomicBool::new(false));
    for stream in listener.incoming() {
        if shutdown.load(Ordering::SeqCst) {
            break;
        }
        let Ok(stream) = stream else {
            continue;
        };
        // 单一 accept 循环，每个工作线程恰好持有一份 shutdown 引用。
        if Arc::strong_count(&shutdown) > MAX_CONNECTIONS {
            let mut stream = stream;
            let _ = stream.set_write_timeout(Some(IO_TIMEOUT));
            let _ = write_http_json(
                &mut stream,
                503,
                &serde_json::json!({
                    "ok": false, "retrieval_status": STATUS_QUERY_FAILED, "error": "busy"
                }),
            );
            continue;
        }
        let eng = Arc::clone(&engine);
        let sd = Arc::clone(&shutdown);
        thread::Builder::new()
            .spawn(move || {
                let _ = handle_http_connection(stream, &eng, &sd);
            })
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn handle_http_connection(
    mut stream: TcpStream,
    engine: &ResidentEngine,
    shutdown: &AtomicBool,
) -> io::Result<()> {
    stream.set_read_timeout(Some(IO_TIMEOUT))?;
    stream.set_write_timeout(Some(IO_TIMEOUT))?;
    let mut reader = BufReader::new(stream.try_clone()?).take(MAX_HEADER_BYTES);
    let mut req_line = String::new();
    if reader.read_line(&mut req_line)? == 0 {
        return Ok(());
    }
    let mut parts = req_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("");

    let bad_header = serde_json::json!({"ok":false,"retrieval_status":STATUS_QUERY_FAILED,"error":"invalid_headers"});
    let mut length = None;
    loop {
        let mut header = String::new();
        reader.read_line(&mut header)?;
        if !header.ends_with('\n') {
            return write_http_json(&mut stream, 400, &bad_header);
        }
        if header.trim().is_empty() {
            break;
        }
        let Some((k, v)) = header.split_once(':') else {
            return write_http_json(&mut stream, 400, &bad_header);
        };
        if k.trim().eq_ignore_ascii_case("transfer-encoding") {
            return write_http_json(&mut stream, 400, &bad_header);
        }
        if k.trim().eq_ignore_ascii_case("content-length") {
            if length.is_some() || !v.trim().bytes().all(|b| b.is_ascii_digit()) {
                return write_http_json(&mut stream, 400, &bad_header);
            }
            let Ok(n) = v.trim().parse::<usize>() else {
                return write_http_json(&mut stream, 400, &bad_header);
            };
            length = Some(n);
        }
    }
    let content_length = length.unwrap_or_default();
    if content_length > MAX_REQUEST_BYTES {
        return write_http_json(
            &mut stream,
            413,
            &serde_json::json!({"ok": false, "retrieval_status":STATUS_QUERY_FAILED,"error": "body_too_large"}),
        );
    }

    let mut body_bytes = vec![0u8; content_length];
    if content_length > 0 {
        reader.into_inner().read_exact(&mut body_bytes)?;
    }

    let (status, payload) = match (method, path) {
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
        _ => (404, serde_json::json!({"ok": false, "error": "not_found"})),
    };
    write_http_json(&mut stream, status, &payload)
}

fn write_http_json(stream: &mut TcpStream, status: u16, val: &serde_json::Value) -> io::Result<()> {
    let body = serde_json::to_vec(val).unwrap_or_else(|_| b"{}".to_vec());
    let reason = match status {
        200 => "OK",
        400 => "Bad Request",
        404 => "Not Found",
        413 => "Payload Too Large",
        503 => "Service Unavailable",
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

    fn temp_dir(tag: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("pm_atlas_resident_{tag}_{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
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
                verification_status: "unverified".into(),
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
                    verification_status: "unverified".into(),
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
    fn refresh_is_atomic_and_propagates_all_parent_edges() {
        let dir = temp_dir("isolation");
        let put = |id: &str, key: &str, parents: &[&str]| {
            let doc = serde_json::json!({
                "id":id, "kind":"lemma", "conditionality":"unconditional",
                "verification_status":"verified", key: parents
            });
            fs::write(dir.join(format!("{id}.json")), doc.to_string()).unwrap();
        };
        put("Base", "depends_on", &[]);
        put("Use", "referenced_decls", &["Base"]);
        put("Next", "parent_ids", &["Use"]);
        put("Final", "depends_on", &["Next"]);
        put("Cycle", "derived_from", &["Cycle"]);
        let engine = ResidentEngine::open(ResidentConfig {
            kb_v3_roots: vec![dir.clone()],
            include_ledger: false,
            ..Default::default()
        })
        .unwrap();
        let count = || {
            engine
                .query(&ResidentQuery {
                    unconditional_only: true,
                    limit: 20,
                    ..Default::default()
                })
                .returned
        };
        assert_eq!(count(), 4);
        let base = dir.join("Base.json");
        let good = fs::read(&base).unwrap();
        let before = engine.stats().generation;
        // 同一次刷新包含删除和坏文件时，原快照和代数都不能改变。
        fs::remove_file(&base).unwrap();
        fs::write(dir.join("broken.json"), "{").unwrap();
        assert!(engine.refresh().is_err());
        assert_eq!(engine.stats().generation, before);
        assert_eq!(count(), 4);
        fs::remove_file(dir.join("broken.json")).unwrap();
        engine.refresh().unwrap();
        assert_eq!(count(), 0);
        for (key, value) in [
            ("conditionality", "conditional"),
            ("conditionality", "refuted"),
            ("conditionality", "counterexample"),
            ("verification_status", "unverified"),
        ] {
            let mut doc: serde_json::Value = serde_json::from_slice(&good).unwrap();
            doc[key] = value.into();
            fs::write(&base, doc.to_string()).unwrap();
            engine.refresh().unwrap();
            assert_eq!(count(), 0);
        }
        fs::write(&base, good).unwrap();
        engine.refresh().unwrap();
        assert_eq!(count(), 4);
        let path = dir.join("Use.json");
        let stamp = fs::metadata(&path).unwrap().modified().unwrap();
        put("Use", "referenced_decls", &["Gone"]);
        fs::File::options()
            .write(true)
            .open(path)
            .unwrap()
            .set_modified(stamp)
            .unwrap();
        engine.refresh().unwrap();
        assert_eq!(count(), 1);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn rpc_upsert_replaces_tokens_and_invalidates_dependency_closure() {
        let eng = ResidentEngine::from_documents(vec![]);
        let write = |id: &str, title: &str, parents: Vec<&str>| {
            let req = serde_json::json!({"op":"upsert","doc":{
                "doc_id":id, "kind":"lemma", "title":title, "summary":"", "slot_id":"test",
                "source_path":"test", "line_no":1, "sha256":"", "has_sorry":false,
                "primitive_only":false, "conditionality":"unconditional",
                "verification_status":"verified", "parent_ids":[], "referenced_decls":parents
            }});
            assert_eq!(
                handle_rpc_request(&eng, &req, &AtomicBool::new(false))["ok"],
                true
            );
        };
        let strict = ResidentQuery {
            unconditional_only: true,
            limit: 10,
            ..Default::default()
        };
        write("child", "dependent", vec!["root"]);
        assert_eq!(eng.query(&strict).returned, 0);
        write("root", "oldword", vec![]);
        assert_eq!(eng.query(&strict).returned, 2);
        write("root", "newword", vec!["child"]);
        assert_eq!(eng.query(&strict).returned, 0);
        assert_eq!(
            eng.query(&ResidentQuery {
                query: "oldword".into(),
                ..Default::default()
            })
            .returned,
            0
        );
        assert_eq!(
            eng.query(&ResidentQuery {
                query: "newword".into(),
                ..Default::default()
            })
            .returned,
            1
        );
    }
}
