//! `pm-atlas` CLI：`index` / `query` / `eval-assumptions`。

use pm_atlas::{
    build_atlas, eval_assumptions, eval_retrieval, query_atlas, run_resident_benchmark, serve_http,
    serve_stdio, AssumptionGroundTruth, AtlasIndex, CorpusRootSpec, IndexOptions, QueryOptions,
    ResidentConfig, ResidentEngine, RetrievalEvalSuite,
};
use std::fs;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

fn usage() -> &'static str {
    "Usage:
  pm-atlas index --root SLOT=PATH [--root SLOT=PATH ...] [--threads N] [--cache CACHE_JSON] --out ATLAS_JSON [--semantic-out SEMANTIC_JSON]
  pm-atlas query --atlas ATLAS_JSON [--query TEXT] [--slot SLOT] [--assumption TAG] [--primitive-only] [--unconditional-only] [--limit N]
  pm-atlas eval-assumptions --atlas ATLAS_JSON --truth TRUTH_JSON [--out REPORT_JSON]
  pm-atlas serve [--lean-root SLOT=PATH ...] [--kb-root PATH ...] [--no-ledger] [--threads N] (--stdio | --http 127.0.0.1:PORT)
  pm-atlas bench-resident [--entries N] [--concurrency N] [--queries-per-thread N]
  pm-atlas eval-retrieval [--lean-root SLOT=PATH ...] [--kb-root PATH ...] [--no-ledger] --eval EVAL_JSON [--no-refresh-probe]"
}

fn parse_root_spec(raw: &str) -> Result<CorpusRootSpec, String> {
    let Some((slot, path)) = raw.split_once('=') else {
        return Err(format!("invalid --root '{raw}', expected SLOT=PATH"));
    };
    if slot.trim().is_empty() || path.trim().is_empty() {
        return Err(format!(
            "invalid --root '{raw}', slot and path must be non-empty"
        ));
    }
    Ok(CorpusRootSpec {
        slot_id: slot.trim().to_string(),
        root: PathBuf::from(path.trim()),
    })
}

fn write_json<T: serde::Serialize>(val: &T, out: Option<&PathBuf>) -> Result<(), String> {
    let bytes = serde_json::to_vec_pretty(val).map_err(|e| format!("serialize error: {e}"))?;
    if let Some(p) = out {
        if let Some(parent) = p.parent() {
            let _ = fs::create_dir_all(parent);
        }
        fs::write(p, bytes).map_err(|e| format!("write {} failed: {e}", p.display()))?;
    } else {
        println!("{}", String::from_utf8_lossy(&bytes));
    }
    Ok(())
}

fn run_index(args: &[String]) -> Result<(), String> {
    let mut roots = Vec::new();
    let mut threads = 4usize;
    let mut cache_path = None;
    let mut out_path = None;
    let mut semantic_path = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--root" => {
                i += 1;
                let v = args.get(i).ok_or("--root requires SLOT=PATH")?;
                roots.push(parse_root_spec(v)?);
            }
            "--threads" => {
                i += 1;
                let v = args.get(i).ok_or("--threads requires an integer")?;
                threads = v
                    .parse::<usize>()
                    .map_err(|e| format!("bad --threads: {e}"))?;
            }
            "--cache" => {
                i += 1;
                let v = args.get(i).ok_or("--cache requires a path")?;
                cache_path = Some(PathBuf::from(v));
            }
            "--out" => {
                i += 1;
                let v = args.get(i).ok_or("--out requires a path")?;
                out_path = Some(PathBuf::from(v));
            }
            "--semantic-out" => {
                i += 1;
                let v = args.get(i).ok_or("--semantic-out requires a path")?;
                semantic_path = Some(PathBuf::from(v));
            }
            other => return Err(format!("unknown flag for index: {other}")),
        }
        i += 1;
    }
    if roots.is_empty() {
        return Err("at least one --root SLOT=PATH is required".to_string());
    }
    let out = out_path.ok_or("--out ATLAS_JSON is required")?;
    let atlas = build_atlas(&IndexOptions {
        roots,
        threads,
        cache_path,
        semantic_out: semantic_path,
    })?;
    write_json(&atlas, Some(&out))?;
    // 在 stderr 输出简洁统计摘要，方便调用方日志观察。
    eprintln!(
        "pm-atlas indexed {} files ({} decls, {} implicit-assumption, {} primitive-only, {} non-primitive) in {} ms [sha256={}]",
        atlas.stats.files_scanned,
        atlas.stats.decls_total,
        atlas.stats.decls_with_implicit_assumptions,
        atlas.stats.decls_primitive_only,
        atlas.stats.decls_non_primitive,
        atlas.stats.elapsed_ms,
        &atlas.entries_sha256[..12]
    );
    Ok(())
}

fn load_atlas(path: &PathBuf) -> Result<AtlasIndex, String> {
    let raw = fs::read(path).map_err(|e| format!("read {} failed: {e}", path.display()))?;
    serde_json::from_slice(&raw).map_err(|e| format!("invalid atlas JSON {}: {e}", path.display()))
}

fn run_query(args: &[String]) -> Result<(), String> {
    let mut atlas_path = None;
    let mut opts = QueryOptions::default();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--atlas" => {
                i += 1;
                atlas_path = Some(PathBuf::from(args.get(i).ok_or("--atlas requires a path")?));
            }
            "--query" => {
                i += 1;
                opts.query = args.get(i).ok_or("--query requires text")?.clone();
            }
            "--slot" => {
                i += 1;
                opts.slot = Some(args.get(i).ok_or("--slot requires id")?.clone());
            }
            "--assumption" => {
                i += 1;
                opts.assumption = Some(args.get(i).ok_or("--assumption requires tag")?.clone());
            }
            "--primitive-only" => opts.primitive_only = true,
            "--unconditional-only" => opts.unconditional_only = true,
            "--limit" => {
                i += 1;
                let v = args.get(i).ok_or("--limit requires integer")?;
                opts.limit = v
                    .parse::<usize>()
                    .map_err(|e| format!("bad --limit: {e}"))?;
            }
            other => return Err(format!("unknown flag for query: {other}")),
        }
        i += 1;
    }
    let path = atlas_path.ok_or("--atlas ATLAS_JSON is required")?;
    let atlas = load_atlas(&path)?;
    let resp = query_atlas(&atlas, &opts);
    write_json(&resp, None)
}

fn run_eval(args: &[String]) -> Result<(), String> {
    let mut atlas_path = None;
    let mut truth_path = None;
    let mut out_path = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--atlas" => {
                i += 1;
                atlas_path = Some(PathBuf::from(args.get(i).ok_or("--atlas requires a path")?));
            }
            "--truth" => {
                i += 1;
                truth_path = Some(PathBuf::from(args.get(i).ok_or("--truth requires a path")?));
            }
            "--out" => {
                i += 1;
                out_path = Some(PathBuf::from(args.get(i).ok_or("--out requires a path")?));
            }
            other => return Err(format!("unknown flag for eval-assumptions: {other}")),
        }
        i += 1;
    }
    let a_path = atlas_path.ok_or("--atlas ATLAS_JSON is required")?;
    let t_path = truth_path.ok_or("--truth TRUTH_JSON is required")?;
    let atlas = load_atlas(&a_path)?;
    let t_raw = fs::read(&t_path).map_err(|e| format!("read {} failed: {e}", t_path.display()))?;
    let truth: AssumptionGroundTruth = serde_json::from_slice(&t_raw)
        .map_err(|e| format!("invalid truth JSON {}: {e}", t_path.display()))?;
    let report = eval_assumptions(&atlas, &truth);
    write_json(&report, out_path.as_ref())
}

fn run_serve(args: &[String]) -> Result<(), String> {
    let mut cfg = ResidentConfig::default();
    let mut use_stdio = false;
    let mut http_addr: Option<String> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--lean-root" => {
                i += 1;
                let v = args.get(i).ok_or("--lean-root requires SLOT=PATH")?;
                cfg.lean_roots.push(parse_root_spec(v)?);
            }
            "--kb-root" => {
                i += 1;
                let v = args.get(i).ok_or("--kb-root requires PATH")?;
                cfg.kb_v3_roots.push(PathBuf::from(v));
            }
            "--no-ledger" => cfg.include_ledger = false,
            "--threads" => {
                i += 1;
                let v = args.get(i).ok_or("--threads requires an integer")?;
                cfg.threads = v
                    .parse::<usize>()
                    .map_err(|e| format!("bad --threads: {e}"))?;
            }
            "--stdio" => use_stdio = true,
            "--http" => {
                i += 1;
                http_addr = Some(args.get(i).ok_or("--http requires 127.0.0.1:PORT")?.clone());
            }
            other => return Err(format!("unknown flag for serve: {other}")),
        }
        i += 1;
    }
    if use_stdio == http_addr.is_some() {
        return Err("serve requires exactly one of --stdio or --http 127.0.0.1:PORT".to_string());
    }
    let engine = Arc::new(ResidentEngine::open(cfg)?);
    if use_stdio {
        serve_stdio(engine)
    } else {
        serve_http(engine, http_addr.as_deref().unwrap())
    }
}

fn run_bench_resident(args: &[String]) -> Result<(), String> {
    let mut entries = 100_000usize;
    let mut concurrency = 20usize;
    let mut queries_per_thread = 50usize;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--entries" => {
                i += 1;
                let v = args.get(i).ok_or("--entries requires an integer")?;
                entries = v
                    .parse::<usize>()
                    .map_err(|e| format!("bad --entries: {e}"))?;
            }
            "--concurrency" => {
                i += 1;
                let v = args.get(i).ok_or("--concurrency requires an integer")?;
                concurrency = v
                    .parse::<usize>()
                    .map_err(|e| format!("bad --concurrency: {e}"))?;
            }
            "--queries-per-thread" => {
                i += 1;
                let v = args
                    .get(i)
                    .ok_or("--queries-per-thread requires an integer")?;
                queries_per_thread = v
                    .parse::<usize>()
                    .map_err(|e| format!("bad --queries-per-thread: {e}"))?;
            }
            other => return Err(format!("unknown flag for bench-resident: {other}")),
        }
        i += 1;
    }
    let report = run_resident_benchmark(entries, concurrency, queries_per_thread);
    write_json(&report, None)?;
    if !report.passed {
        return Err(format!(
            "benchmark target not met: p95={}ms (<=200ms), incremental={}ms (<=60000ms)",
            report.latency_p95_ms, report.incremental_upsert_ms
        ));
    }
    Ok(())
}

fn run_eval_retrieval(args: &[String]) -> Result<(), String> {
    let mut cfg = ResidentConfig::default();
    let mut eval_path: Option<PathBuf> = None;
    let mut probe_refresh = true;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--lean-root" => {
                i += 1;
                let v = args.get(i).ok_or("--lean-root requires SLOT=PATH")?;
                cfg.lean_roots.push(parse_root_spec(v)?);
            }
            "--kb-root" => {
                i += 1;
                let v = args.get(i).ok_or("--kb-root requires PATH")?;
                cfg.kb_v3_roots.push(PathBuf::from(v));
            }
            "--no-ledger" => cfg.include_ledger = false,
            "--no-refresh-probe" => probe_refresh = false,
            "--eval" => {
                i += 1;
                eval_path = Some(PathBuf::from(
                    args.get(i).ok_or("--eval requires EVAL_JSON")?,
                ));
            }
            other => return Err(format!("unknown flag for eval-retrieval: {other}")),
        }
        i += 1;
    }
    let path = eval_path.ok_or("--eval EVAL_JSON is required")?;
    let raw = fs::read(&path).map_err(|e| format!("read {} failed: {e}", path.display()))?;
    let suite: RetrievalEvalSuite = serde_json::from_slice(&raw)
        .map_err(|e| format!("invalid eval JSON {}: {e}", path.display()))?;
    let report = eval_retrieval(cfg, &suite, probe_refresh)?;
    write_json(&report, None)?;
    if !report.passed {
        return Err(format!(
            "eval-retrieval failed: top5={} mislabel={} zero_acc={} failures={:?}",
            report.top5_hit_rate,
            report.conditionality_mislabel_count,
            report.zero_hit_accuracy,
            report.failures
        ));
    }
    Ok(())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.is_empty() {
        eprintln!("{}", usage());
        return ExitCode::from(2);
    }
    let res = match args[0].as_str() {
        "index" => run_index(&args[1..]),
        "query" => run_query(&args[1..]),
        "eval-assumptions" => run_eval(&args[1..]),
        "serve" => run_serve(&args[1..]),
        "bench-resident" => run_bench_resident(&args[1..]),
        "eval-retrieval" => run_eval_retrieval(&args[1..]),
        "-h" | "--help" | "help" => {
            println!("{}", usage());
            Ok(())
        }
        other => Err(format!("unknown subcommand '{other}'\n{}", usage())),
    };
    match res {
        Ok(()) => ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("pm-atlas error: {msg}");
            ExitCode::FAILURE
        }
    }
}
