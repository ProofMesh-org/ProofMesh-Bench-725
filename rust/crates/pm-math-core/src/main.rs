//! Deterministic CLI for `pm-math-core`.
//!
//! Subcommands (all accept `[--timeout-secs <S>] [--out <FILE>]`):
//! * `pm-math-core vaughan-check --n <N> --u <U> --v <V>`
//! * `pm-math-core parity-spectrum --n <N> [--rough-z <Z>] [--small-cutoff <C>]`
//! * `pm-math-core minor-arc-energy --n <N> [--q-max <Q>] [--shift-len <L>] [--rough-z <Z>]`
//! * `pm-math-core verify-farkas --spec <FILE>`
//! * `pm-math-core harman-eval --alpha <A> --beta <B> [--grid <G>]`
//! * `pm-math-core cegis-eval --n <N> [--rough-z <Z>] [--u <U>] [--v <V>]`
//! * `pm-math-core dual-rep-eval --n <N> [--u <U>] [--v <V>] [--q-max <Q>] [--rough-z <Z>]`
//! * `pm-math-core tensor-sandbox --n <N> [--dim <D>] [--rough-z <Z>]`
//! * `pm-math-core sieve-deficit [--theta <T>] [--type2-lo <LO>] [--type2-hi <HI>]`
//! * `pm-math-core identity-synth --n <N> [--z <Z>] [--k <K>]`
//! * `pm-math-core expander-dispersion --n <N> [--p-min <P>] [--p-max <P>] [--q-max <Q>] [--u <U>] [--v <V>]`
//! * `pm-math-core inequality-audit --n <N> [--q-max <Q>]`
//! * `pm-math-core operator-discovery --n <N> [--z <Z>] [--u <U>] [--v <V>]`
//! * `pm-math-core large-sieve --n <N> [--q-max <Q>] [--q-split <S>] [--q-char <C>] [--rough-z <Z>] [--u <U>] [--v <V>]`
//! * `pm-math-core exceptional-set --n <N> [--rough-z <Z>] [--linnik-k <K>]`
//! * `pm-math-core harman-optimize [--theta-base <T>] [--grid-steps <G>] [--bisection-iters <B>] [--fixed-width <W>]`

use pm_math_core::adversary::{build_weight_vector, ControlKind, Normalization};
use pm_math_core::arithmetic::{vaughan_decomposition, ArithmeticBasis};
use pm_math_core::cegis::evaluate_cegis;
use pm_math_core::correlate::{compute_minor_arc_energy, evaluate_parity_spectrum};
use pm_math_core::dual_rep::evaluate_dual_representations;
use pm_math_core::exact::{verify_farkas_separator_with_deadline, Rational};
use pm_math_core::exceptional_set::{evaluate_exceptional_set, ExceptionalSetConfig};
use pm_math_core::expander_dispersion::{
    evaluate_expander_and_dispersion, ExpanderDispersionParams,
};
use pm_math_core::harman::evaluate_harman_region_with_deadline;
use pm_math_core::harman_optimizer::{run_harman_optimizer, HarmanOptimizeConfig};
use pm_math_core::identity_synth::synthesize_identity_and_obstruction;
use pm_math_core::inequality_engine::evaluate_inequality_audit;
use pm_math_core::large_sieve::{evaluate_large_sieve, LargeSieveParams};
use pm_math_core::operator_discovery::run_operator_discovery;
use pm_math_core::sieve_integral::evaluate_harman_parity_deficit_with_deadline;
use pm_math_core::tensor_sandbox::evaluate_tensor_sandbox;
use pm_math_core::{sha256_hex, CoreError, CoreResult, Deadline};
use serde::Deserialize;
use serde_json::json;
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::io::Write;
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

const USAGE: &str = "\
pm-math-core — deterministic analytic number theory engine (#725)

USAGE:
  pm-math-core <subcommand> [flags] [--timeout-secs <S>] [--out <FILE>]
  pm-math-core --help

SUBCOMMANDS:
  vaughan-check       --n <N> --u <U> --v <V>
  parity-spectrum     --n <N> [--rough-z <Z>] [--small-cutoff <C>]
  minor-arc-energy    --n <N> [--q-max <Q>] [--shift-len <L>] [--rough-z <Z>]
  verify-farkas       --spec <FILE>
  harman-eval         --alpha <A> --beta <B> [--grid <G>]
  cegis-eval          --n <N> [--rough-z <Z>] [--u <U>] [--v <V>]
  dual-rep-eval       --n <N> [--u <U>] [--v <V>] [--q-max <Q>] [--rough-z <Z>]
  tensor-sandbox      --n <N> [--dim <D>] [--rough-z <Z>]
  sieve-deficit       [--theta <T>] [--type2-lo <LO>] [--type2-hi <HI>]
  identity-synth      --n <N> [--z <Z>] [--k <K>]
  expander-dispersion --n <N> [--p-min <P>] [--p-max <P>] [--q-max <Q>] [--u <U>] [--v <V>]
  inequality-audit    --n <N> [--q-max <Q>]
  operator-discovery  --n <N> [--z <Z>] [--u <U>] [--v <V>]
  large-sieve         --n <N> [--q-max <Q>] [--q-split <S>] [--q-char <C>] [--rough-z <Z>] [--u <U>] [--v <V>]
  exceptional-set     --n <N> [--rough-z <Z>] [--linnik-k <K>]
  harman-optimize     [--theta-base <T>] [--grid-steps <G>] [--bisection-iters <B>] [--fixed-width <W>]
";

static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Deserialize)]
struct FarkasSpec {
    dict_rows: Vec<Vec<String>>,
    target: Vec<String>,
    separator: Vec<String>,
}

fn canonicalize_json(value: &serde_json::Value) -> serde_json::Value {
    match value {
        serde_json::Value::Array(items) => {
            serde_json::Value::Array(items.iter().map(canonicalize_json).collect())
        }
        serde_json::Value::Object(map) => {
            let mut sorted: BTreeMap<&str, serde_json::Value> = BTreeMap::new();
            for (k, v) in map {
                sorted.insert(k.as_str(), canonicalize_json(v));
            }
            let mut out = serde_json::Map::with_capacity(sorted.len());
            for (k, v) in sorted {
                out.insert(k.to_string(), v);
            }
            serde_json::Value::Object(out)
        }
        other => other.clone(),
    }
}

fn canonical_compact_sha256(value: &serde_json::Value) -> CoreResult<String> {
    let canonical = canonicalize_json(value);
    let compact = serde_json::to_string(&canonical)
        .map_err(|e| CoreError::Invalid(format!("JSON serialize failed: {e}")))?;
    Ok(sha256_hex(compact.as_bytes()))
}

fn atomic_write_bytes(path: &Path, data: &[u8]) -> CoreResult<()> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(parent)?;
    let Some(file_name) = path.file_name().and_then(|n| n.to_str()) else {
        return Err(CoreError::Invalid(format!(
            "invalid output path: {}",
            path.display()
        )));
    };
    let pid = std::process::id();
    for _ in 0..64 {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp_path = parent.join(format!(".{file_name}.tmp-{pid}-{seq}"));
        match fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp_path)
        {
            Ok(mut file) => {
                let write_res = file.write_all(data).and_then(|()| file.sync_all());
                drop(file);
                if let Err(err) = write_res {
                    let _ = fs::remove_file(&tmp_path);
                    return Err(CoreError::from(err));
                }
                if let Err(err) = fs::rename(&tmp_path, path) {
                    let _ = fs::remove_file(&tmp_path);
                    return Err(CoreError::from(err));
                }
                return Ok(());
            }
            Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(CoreError::from(err)),
        }
    }
    Err(CoreError::Io(format!(
        "failed to allocate unique temp file for {}",
        path.display()
    )))
}

fn emit_json(value: serde_json::Value, out_path: Option<&str>) -> CoreResult<()> {
    let mut wrapped = canonicalize_json(&value);
    let digest = canonical_compact_sha256(&wrapped)?;
    if let Some(obj) = wrapped.as_object_mut() {
        obj.insert("content_sha256".into(), json!(digest));
    }
    let final_text = serde_json::to_string_pretty(&wrapped)
        .map_err(|e| CoreError::Invalid(format!("JSON serialize failed: {e}")))?
        + "\n";
    if let Some(path) = out_path {
        atomic_write_bytes(Path::new(path), final_text.as_bytes())?;
    } else {
        print!("{final_text}");
    }
    Ok(())
}

struct ArgParser<'a> {
    flags: BTreeMap<&'a str, &'a str>,
}

impl<'a> ArgParser<'a> {
    fn parse(args: &'a [String]) -> CoreResult<Self> {
        let mut flags = BTreeMap::new();
        let mut i = 0usize;
        while i < args.len() {
            let key = args[i].as_str();
            if !key.starts_with("--") || key.len() <= 2 {
                return Err(CoreError::Invalid(format!(
                    "unexpected positional or malformed argument '{key}'"
                )));
            }
            let val = args
                .get(i + 1)
                .ok_or_else(|| CoreError::Invalid(format!("missing value for {key}")))?;
            if flags.insert(key, val.as_str()).is_some() {
                return Err(CoreError::Invalid(format!("duplicate flag {key}")));
            }
            i += 2;
        }
        Ok(Self { flags })
    }

    fn take_opt(&mut self, flag: &str) -> Option<&'a str> {
        self.flags.remove(flag)
    }

    fn take_required(&mut self, flag: &str) -> CoreResult<&'a str> {
        self.take_opt(flag)
            .ok_or_else(|| CoreError::Invalid(format!("missing required flag {flag}")))
    }

    fn take_u32(&mut self, flag: &str, default: Option<u32>) -> CoreResult<u32> {
        match self.take_opt(flag) {
            Some(v) => v
                .parse::<u32>()
                .map_err(|e| CoreError::Invalid(format!("invalid {flag}={v}: {e}"))),
            None => match default {
                Some(v) => Ok(v),
                None => Err(CoreError::Invalid(format!("missing required flag {flag}"))),
            },
        }
    }

    fn take_f64(&mut self, flag: &str, default: Option<f64>) -> CoreResult<f64> {
        match self.take_opt(flag) {
            Some(v) => v
                .parse::<f64>()
                .map_err(|e| CoreError::Invalid(format!("invalid {flag}={v}: {e}"))),
            None => match default {
                Some(v) => Ok(v),
                None => Err(CoreError::Invalid(format!("missing required flag {flag}"))),
            },
        }
    }

    fn finish(self) -> CoreResult<()> {
        if let Some((unknown, _)) = self.flags.iter().next() {
            return Err(CoreError::Invalid(format!("unknown flag '{unknown}'")));
        }
        Ok(())
    }
}

fn run_cli(args: &[String]) -> CoreResult<()> {
    let Some(cmd) = args.first().map(String::as_str) else {
        return Err(CoreError::Invalid(format!("missing subcommand\n{USAGE}")));
    };
    if matches!(cmd, "-h" | "--help" | "help") {
        print!("{USAGE}");
        return Ok(());
    }
    let rest = &args[1..];
    if rest.len() == 1 && matches!(rest[0].as_str(), "-h" | "--help") {
        print!("{USAGE}");
        return Ok(());
    }
    let mut parser = ArgParser::parse(rest)?;
    let out = parser.take_opt("--out");
    let timeout = parser.take_u32("--timeout-secs", Some(120))?;
    let deadline = Deadline::from_secs(u64::from(timeout));

    match cmd {
        "vaughan-check" => {
            let n = parser.take_u32("--n", None)?;
            let u = parser.take_u32("--u", None)?;
            let v = parser.take_u32("--v", None)?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let dec = vaughan_decomposition(&basis, n, u, v, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "vaughan_check",
                    "summary": dec.summary,
                }),
                out,
            )
        }
        "parity-spectrum" => {
            let n = parser.take_u32("--n", None)?;
            let rough_z = parser.take_u32("--rough-z", Some(10))?;
            let small_cutoff = parser.take_u32("--small-cutoff", Some(7))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_parity_spectrum(&basis, rough_z, small_cutoff, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "parity_spectrum",
                    "summary": rep,
                }),
                out,
            )
        }
        "minor-arc-energy" => {
            let n = parser.take_u32("--n", None)?;
            let q_max = parser.take_u32("--q-max", Some(16))?;
            let shift_len = parser.take_u32("--shift-len", Some(8))?;
            let rough_z = match parser.take_opt("--rough-z") {
                Some(v) => Some(
                    v.parse::<u32>()
                        .map_err(|e| CoreError::Invalid(format!("invalid --rough-z={v}: {e}")))?,
                ),
                None => None,
            };
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let lam = build_weight_vector(&basis, ControlKind::VonMangoldt, Normalization::Raw)?;
            let lam_rep = compute_minor_arc_energy(
                "von_mangoldt",
                &lam.values,
                n,
                q_max,
                shift_len,
                &deadline,
            )?;
            let mut reports = vec![lam_rep];
            if let Some(z) = rough_z {
                let rough_even = build_weight_vector(
                    &basis,
                    ControlKind::RoughEvenLambda { z },
                    Normalization::MassMatched,
                )?;
                reports.push(compute_minor_arc_energy(
                    &rough_even.label(),
                    &rough_even.values,
                    n,
                    q_max,
                    shift_len,
                    &deadline,
                )?);
            }
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "minor_arc_energy",
                    "summary": {
                        "basis_fingerprint": basis.fingerprint(),
                        "reports": reports,
                    },
                }),
                out,
            )
        }
        "verify-farkas" => {
            let spec_path = parser.take_required("--spec")?;
            parser.finish()?;
            deadline.check("verify-farkas")?;
            let raw = fs::read_to_string(spec_path)?;
            let spec: FarkasSpec = serde_json::from_str(&raw)
                .map_err(|e| CoreError::Invalid(format!("invalid farkas spec JSON: {e}")))?;
            let parse_row = |row: &[String]| -> CoreResult<Vec<Rational>> {
                deadline.check("verify-farkas")?;
                row.iter().map(|s| Rational::parse(s)).collect()
            };
            let dict_rows: CoreResult<Vec<Vec<Rational>>> =
                spec.dict_rows.iter().map(|r| parse_row(r)).collect();
            let cert = verify_farkas_separator_with_deadline(
                &dict_rows?,
                &parse_row(&spec.target)?,
                &parse_row(&spec.separator)?,
                &deadline,
            )?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "verify_farkas",
                    "summary": {
                        "certificate": cert,
                    },
                }),
                out,
            )
        }
        "harman-eval" => {
            let alpha = parser.take_f64("--alpha", None)?;
            let beta = parser.take_f64("--beta", None)?;
            let grid = parser.take_u32("--grid", Some(256))? as usize;
            parser.finish()?;
            deadline.check("harman-eval")?;
            let rep = evaluate_harman_region_with_deadline(alpha, beta, grid, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "harman_eval",
                    "summary": rep,
                }),
                out,
            )
        }
        "cegis-eval" => {
            let n = parser.take_u32("--n", None)?;
            let rough_z = parser.take_u32("--rough-z", Some(10))?;
            let u = parser.take_u32("--u", Some(20))?;
            let v = parser.take_u32("--v", Some(25))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_cegis(&basis, rough_z, u, v, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "cegis_eval",
                    "summary": rep,
                }),
                out,
            )
        }
        "dual-rep-eval" => {
            let n = parser.take_u32("--n", None)?;
            let u = parser.take_u32("--u", Some(15))?;
            let v = parser.take_u32("--v", Some(20))?;
            let q_max = parser.take_u32("--q-max", Some(12))?;
            let rough_z = parser.take_u32("--rough-z", Some(10))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_dual_representations(&basis, n, u, v, q_max, rough_z, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "dual_rep_eval",
                    "summary": rep,
                }),
                out,
            )
        }
        "tensor-sandbox" => {
            let n = parser.take_u32("--n", None)?;
            let dim = parser.take_u32("--dim", Some(32))? as usize;
            let rough_z = parser.take_u32("--rough-z", Some(10))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_tensor_sandbox(&basis, n, dim, rough_z, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "tensor_sandbox",
                    "summary": rep,
                }),
                out,
            )
        }
        "sieve-deficit" => {
            let theta = parser.take_f64("--theta", Some(0.5))?;
            let lo = parser.take_f64("--type2-lo", Some(0.35))?;
            let hi = parser.take_f64("--type2-hi", Some(0.65))?;
            parser.finish()?;
            let rep = evaluate_harman_parity_deficit_with_deadline(theta, lo, hi, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "sieve_deficit",
                    "summary": rep,
                }),
                out,
            )
        }
        "identity-synth" => {
            let n = parser.take_u32("--n", None)?;
            let z = parser.take_u32("--z", Some(10))?;
            let k = parser.take_u32("--k", Some(3))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = synthesize_identity_and_obstruction(&basis, n, z, k, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "identity_synth",
                    "summary": rep,
                }),
                out,
            )
        }
        "expander-dispersion" => {
            let n = parser.take_u32("--n", None)?;
            let p_min = parser.take_u32("--p-min", Some(2))?;
            let p_max = parser.take_u32("--p-max", Some(29))?;
            let q_max = parser.take_u32("--q-max", Some(24))?;
            let u = parser.take_u32("--u", Some(15))?;
            let v = parser.take_u32("--v", Some(20))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_expander_and_dispersion(
                &basis,
                ExpanderDispersionParams {
                    n,
                    p_min,
                    p_max,
                    q_max,
                    u,
                    v,
                },
                &deadline,
            )?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "expander_dispersion",
                    "summary": rep,
                }),
                out,
            )
        }
        "inequality-audit" => {
            let n = parser.take_u32("--n", None)?;
            let q_max = parser.take_u32("--q-max", Some(16))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_inequality_audit(&basis, n, q_max, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "inequality_audit",
                    "summary": rep,
                }),
                out,
            )
        }
        "operator-discovery" => {
            let n = parser.take_u32("--n", None)?;
            let z = parser.take_u32("--z", Some(17))?;
            let u = parser.take_u32("--u", Some(15))?;
            let v = parser.take_u32("--v", Some(20))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = run_operator_discovery(&basis, n, z, u, v, &deadline)?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "operator_discovery",
                    "summary": rep,
                }),
                out,
            )
        }
        "large-sieve" => {
            let n = parser.take_u32("--n", None)?;
            let q_max = parser.take_u32("--q-max", Some(32))?;
            let q_split = parser.take_u32("--q-split", Some(8))?;
            let q_char = parser.take_u32("--q-char", Some(47))?;
            let rough_z = parser.take_u32("--rough-z", Some(10))?;
            let u = parser.take_u32("--u", Some(15))?;
            let v = parser.take_u32("--v", Some(20))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_large_sieve(
                &basis,
                LargeSieveParams {
                    n,
                    q_max,
                    q_split,
                    q_char,
                    rough_z,
                    u,
                    v,
                },
                &deadline,
            )?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "large_sieve",
                    "summary": rep,
                }),
                out,
            )
        }
        "exceptional-set" => {
            let n = parser.take_u32("--n", None)?;
            let rough_z = parser.take_u32("--rough-z", Some(17))?;
            let linnik_k = parser.take_u32("--linnik-k", Some(10))?;
            parser.finish()?;
            let basis = ArithmeticBasis::build(n, &deadline)?;
            let rep = evaluate_exceptional_set(
                &basis,
                ExceptionalSetConfig {
                    n,
                    rough_z,
                    linnik_k,
                },
                &deadline,
            )?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "exceptional_set",
                    "summary": rep,
                }),
                out,
            )
        }
        "harman-optimize" => {
            let theta_base = parser.take_f64("--theta-base", Some(0.5))?;
            let grid_steps = parser.take_u32("--grid-steps", Some(14))? as usize;
            let bisection_iters = parser.take_u32("--bisection-iters", Some(14))? as usize;
            let fixed_width = parser.take_f64("--fixed-width", Some(0.40))?;
            parser.finish()?;
            let rep = run_harman_optimizer(
                HarmanOptimizeConfig {
                    theta_base,
                    grid_steps,
                    bisection_iters,
                    fixed_width,
                },
                &deadline,
            )?;
            emit_json(
                json!({
                    "schema_version": 1,
                    "engine": "pm-math-core",
                    "mode": "harman_optimize",
                    "summary": rep,
                }),
                out,
            )
        }
        other => Err(CoreError::Invalid(format!("unknown subcommand '{other}'"))),
    }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if let Err(err) = run_cli(&args) {
        eprintln!("pm-math-core error: {err}");
        std::process::exit(2);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|item| (*item).to_string()).collect()
    }

    #[test]
    fn arg_parser_rejects_unknown_duplicate_missing_and_positional_flags() {
        assert!(ArgParser::parse(&s(&["positional"])).is_err());
        assert!(ArgParser::parse(&s(&["--n"])).is_err());
        assert!(ArgParser::parse(&s(&["--n", "100", "--n", "200"])).is_err());

        let args = s(&["--n", "100", "--bogus", "1"]);
        let mut p = ArgParser::parse(&args).unwrap();
        assert_eq!(p.take_u32("--n", None).unwrap(), 100);
        assert!(matches!(p.finish(), Err(CoreError::Invalid(_))));
    }

    #[test]
    fn usage_lists_all_sixteen_subcommands() {
        for sub in [
            "vaughan-check",
            "parity-spectrum",
            "minor-arc-energy",
            "verify-farkas",
            "harman-eval",
            "cegis-eval",
            "dual-rep-eval",
            "tensor-sandbox",
            "sieve-deficit",
            "identity-synth",
            "expander-dispersion",
            "inequality-audit",
            "operator-discovery",
            "large-sieve",
            "exceptional-set",
            "harman-optimize",
        ] {
            assert!(USAGE.contains(sub), "USAGE missing subcommand {sub}");
        }
        assert!(run_cli(&s(&["--help"])).is_ok());
    }

    #[test]
    fn emit_json_hashes_canonical_compact_json_and_writes_atomically() {
        let dir = env::temp_dir().join(format!("pm-math-core-test-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let out = dir.join("out.json");
        let payload = json!({
            "z": 1,
            "a": {"d": 4, "b": 2},
            "summary": {"ok": true}
        });
        emit_json(payload.clone(), Some(out.to_str().unwrap())).unwrap();
        let raw = fs::read_to_string(&out).unwrap();
        let mut parsed: serde_json::Value = serde_json::from_str(&raw).unwrap();
        let obj = parsed.as_object_mut().unwrap();
        let got_sha = obj.remove("content_sha256").unwrap();
        let expected_sha = canonical_compact_sha256(&payload).unwrap();
        assert_eq!(got_sha.as_str().unwrap(), expected_sha);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn minor_arc_and_verify_farkas_emit_uniform_summary_and_enforce_deadlines() {
        let dir = env::temp_dir().join(format!("pm-math-core-cli-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();

        let minor_out = dir.join("minor.json");
        let minor_str = minor_out.to_str().unwrap();
        let minor_args = s(&[
            "minor-arc-energy",
            "--n",
            "120",
            "--q-max",
            "8",
            "--shift-len",
            "4",
            "--out",
            minor_str,
        ]);
        run_cli(&minor_args).unwrap();
        let minor_raw = fs::read_to_string(&minor_out).unwrap();
        let minor_val: serde_json::Value = serde_json::from_str(&minor_raw).unwrap();
        let minor_summary = minor_val.get("summary").unwrap();
        assert!(minor_summary.get("reports").is_some());
        assert!(minor_summary.get("basis_fingerprint").is_some());

        let spec_path = dir.join("farkas.json");
        let spec_str = spec_path.to_str().unwrap();
        fs::write(
            &spec_path,
            r#"{"dict_rows":[["1","0"]],"target":["1","1"],"separator":["0","1"]}"#,
        )
        .unwrap();
        let farkas_out = dir.join("farkas-out.json");
        let out_s = farkas_out.to_str().unwrap();
        let farkas_args = s(&["verify-farkas", "--spec", spec_str, "--out", out_s]);
        run_cli(&farkas_args).unwrap();
        let farkas_raw = fs::read_to_string(&farkas_out).unwrap();
        let farkas_val: serde_json::Value = serde_json::from_str(&farkas_raw).unwrap();
        let farkas_summary = farkas_val.get("summary").unwrap();
        let cert = farkas_summary.get("certificate").unwrap();
        assert_eq!(cert.get("valid").and_then(|v| v.as_bool()), Some(true));

        let vf_timeout = s(&[
            "verify-farkas",
            "--spec",
            spec_str,
            "--timeout-secs",
            "0",
        ]);
        assert!(matches!(run_cli(&vf_timeout), Err(CoreError::Timeout(_))));

        let sd_timeout = s(&["sieve-deficit", "--timeout-secs", "0"]);
        assert!(matches!(run_cli(&sd_timeout), Err(CoreError::Timeout(_))));

        let bad_flag = s(&["sieve-deficit", "--bogus-flag", "1"]);
        assert!(matches!(run_cli(&bad_flag), Err(CoreError::Invalid(_))));

        let _ = fs::remove_dir_all(&dir);
    }
}
