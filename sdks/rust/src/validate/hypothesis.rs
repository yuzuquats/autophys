//! `hypothesis` records (the discovery harness, design rule 8): the payload
//! shape of each event and the fold that replays an investigation's events.
//!
//! This mirrors `sdks/python/src/autophys/workbook.py` (`hypothesis_shape`,
//! `HypothesisFold`) field for field, path for path and message for message;
//! both SDKs' tests read `tests/vectors/hypothesis.json`. Python is the
//! reference (DH-4): this crate accepts and checks the kind but runs no
//! discovery logic. Schema 0 is experimental.

use std::collections::{BTreeSet, HashMap};

use serde_json::{Map, Value};

use super::{MAX_ID_LEN, check_id, string_field};
use crate::canonical::{canonical, sha256_hex};
use crate::error::{Error, Result};

/// The experimental `payload.schema` of every hypothesis event.
pub const SCHEMA: i64 = 0;
/// `payload.event` of a `hypothesis` record.
pub const EVENTS: [&str; 12] = [
    "proposed",
    "rejected",
    "registered",
    "exposed",
    "scored",
    "adequacy",
    "claim_tested",
    "adopted",
    "retired",
    "verdict",
    "spent",
    "diagnostic",
];
pub const MOVES: [&str; 4] = ["refit", "select", "structure", "measurement"];
pub const PURPOSES: [&str; 7] = [
    "propose", "fit", "score", "adequacy", "claim", "design", "facts",
];
const RESOURCES: [&str; 3] = ["steps", "simulations", "tokens"];
/// Statuses a `verdict` event may set.
pub const VERDICT_STATUSES: [&str; 5] = [
    "scored",
    "supported",
    "refuted",
    "underdetermined",
    "inadequate",
];

/// Legal status transitions (review G7), equal to Python's `HYPOTHESIS_TRANSITIONS`.
pub fn transitions(from: &str) -> &'static [&'static str] {
    match from {
        "proposed" => &["scored", "retired", "inadequate", "underdetermined"],
        "scored" => &[
            "adopted",
            "supported",
            "refuted",
            "retired",
            "inadequate",
            "underdetermined",
            "scored",
        ],
        "adopted" => &[
            "supported",
            "refuted",
            "retired",
            "inadequate",
            "underdetermined",
            "scored",
        ],
        "underdetermined" => &["scored", "retired", "refuted"],
        "inadequate" => &["scored", "retired", "refuted"],
        "supported" => &["refuted", "retired"],
        _ => &[],
    }
}

const RESCORED: [&str; 4] = ["proposed", "scored", "underdetermined", "inadequate"];
const DEAD: [&str; 2] = ["refuted", "retired"];

type Obj = Map<String, Value>;

fn h_str<'a>(obj: &'a Obj, key: &str, at: &str, empty: bool) -> Result<&'a str> {
    match obj.get(key) {
        Some(Value::String(s)) if empty || !s.is_empty() => Ok(s),
        _ => Err(Error::invalid(
            format!("{at}.{key}"),
            if empty {
                "required string"
            } else {
                "required non-empty string"
            },
        )),
    }
}

fn id_value<'a>(path: &str, v: Option<&'a Value>) -> Result<&'a str> {
    match v {
        Some(Value::String(s)) => {
            check_id(path, s)?;
            Ok(s)
        }
        _ => Err(Error::invalid(
            path,
            format!("must be 1 to {MAX_ID_LEN} characters"),
        )),
    }
}

fn h_opt_id<'a>(obj: &'a Obj, key: &str) -> Result<Option<&'a str>> {
    match obj.get(key) {
        None | Some(Value::Null) => Ok(None),
        v => id_value(&format!("payload.{key}"), v).map(Some),
    }
}

fn finite(v: Option<&Value>) -> Option<f64> {
    v.and_then(Value::as_f64).filter(|n| n.is_finite())
}

fn h_number(obj: &Obj, key: &str, at: &str) -> Result<f64> {
    finite(obj.get(key))
        .ok_or_else(|| Error::invalid(format!("{at}.{key}"), "required finite number"))
}

fn h_count(obj: &Obj, key: &str) -> Result<()> {
    match obj.get(key).and_then(Value::as_u64) {
        Some(_) => Ok(()),
        None => Err(Error::invalid(
            format!("payload.{key}"),
            "required integer >= 0",
        )),
    }
}

fn h_strings<'a>(obj: &'a Obj, key: &str, at: &str) -> Result<&'a Vec<Value>> {
    let Some(items) = obj.get(key).and_then(Value::as_array) else {
        return Err(Error::invalid(
            format!("{at}.{key}"),
            "required array of strings",
        ));
    };
    for (i, x) in items.iter().enumerate() {
        if !x.as_str().is_some_and(|s| !s.is_empty()) {
            return Err(Error::invalid(
                format!("{at}.{key}[{i}]"),
                "must be a non-empty string",
            ));
        }
    }
    Ok(items)
}

fn h_numbers(obj: &Obj, key: &str) -> Result<()> {
    let Some(map) = obj.get(key).and_then(Value::as_object) else {
        return Err(Error::invalid(format!("payload.{key}"), "required object"));
    };
    for (name, x) in map {
        if finite(Some(x)).is_none() {
            return Err(Error::invalid(
                format!("payload.{key}.{name}"),
                "must be a finite number",
            ));
        }
    }
    Ok(())
}

fn h_one_of<'a>(obj: &'a Obj, key: &str, allowed: &[&str]) -> Result<&'a str> {
    let v = h_str(obj, key, "payload", false)?;
    if !allowed.contains(&v) {
        return Err(Error::invalid(
            format!("payload.{key}"),
            format!("must be one of {}", allowed.join(", ")),
        ));
    }
    Ok(v)
}

fn h_object<'a>(obj: &'a Obj, key: &str) -> Result<&'a Obj> {
    obj.get(key)
        .and_then(Value::as_object)
        .ok_or_else(|| Error::invalid(format!("payload.{key}"), "required object"))
}

/// Validate one `hypothesis` payload (Python `hypothesis_shape`).
pub fn shape(p: &Obj) -> Result<()> {
    let ev = string_field(p, "payload", "event")?;
    if !EVENTS.contains(&ev) {
        return Err(Error::invalid(
            "payload.event",
            format!("must be one of {}", EVENTS.join(", ")),
        ));
    }
    let schema = p
        .get("schema")
        .filter(|v| v.is_i64() || v.is_u64())
        .and_then(Value::as_i64);
    if schema != Some(SCHEMA) {
        return Err(Error::invalid(
            "payload.schema",
            format!("must be {SCHEMA} (the experimental hypothesis schema)"),
        ));
    }
    if ev == "rejected" {
        h_opt_id(p, "parent_id")?;
        for key in ["raw_hash", "reason", "proposer_id"] {
            h_str(p, key, "payload", false)?;
        }
        return Ok(());
    }
    if ev == "spent" {
        h_one_of(p, "resource", &RESOURCES)?;
        h_count(p, "amount")?;
        if p["amount"].as_u64() == Some(0) {
            return Err(Error::invalid("payload.amount", "must be > 0"));
        }
        h_str(p, "by", "payload", false)?;
        return Ok(());
    }
    if ev == "diagnostic" {
        h_str(p, "name", "payload", false)?;
        h_count(p, "dataset_version")?;
        h_object(p, "value")?;
        return Ok(());
    }
    if matches!(ev, "exposed" | "claim_tested") && p.get("shared").is_some_and(|v| !v.is_boolean()) {
        return Err(Error::invalid("payload.shared", "required boolean"));
    }
    let node = id_value("payload.node_id", p.get("node_id"))?;
    match ev {
        "proposed" => {
            h_opt_id(p, "parent_id")?;
            h_one_of(p, "move", &MOVES)?;
            let spec = h_object(p, "spec")?;
            h_str(spec, "text", "payload.spec", true)?;
            h_str(spec, "canonical", "payload.spec", false)?;
            h_str(spec, "name", "payload.spec", false)?;
            h_strings(spec, "param_names", "payload.spec")?;
            let Some(sibs) = p.get("sibling_set").and_then(Value::as_array) else {
                return Err(Error::invalid(
                    "payload.sibling_set",
                    "required array of node ids",
                ));
            };
            let mut ids = Vec::with_capacity(sibs.len());
            for (i, sib) in sibs.iter().enumerate() {
                ids.push(id_value(&format!("payload.sibling_set[{i}]"), Some(sib))?);
            }
            if !ids.contains(&node) {
                return Err(Error::invalid(
                    "payload.sibling_set",
                    "must contain node_id",
                ));
            }
            if ids.iter().collect::<BTreeSet<_>>().len() != ids.len() {
                return Err(Error::invalid(
                    "payload.sibling_set",
                    "must not repeat an id",
                ));
            }
            h_str(p, "proposer_id", "payload", false)?;
            h_str(p, "rationale", "payload", true)?;
            h_str(p, "production", "payload", true)?;
            // Required in schema 0 without a migration (experimental, no real
            // records): the belief subtracts it and a resume cannot recompute it.
            if h_number(p, "production_cost", "payload")? < 0.0 {
                return Err(Error::invalid("payload.production_cost", "must be >= 0"));
            }
        }
        "registered" => {
            h_opt_id(p, "null_id")?;
            if !(0.0..=1.0).contains(&h_number(p, "alpha_share", "payload")?) {
                return Err(Error::invalid(
                    "payload.alpha_share",
                    "must be between 0 and 1",
                ));
            }
        }
        "exposed" => {
            h_one_of(p, "purpose", &PURPOSES)?;
            h_strings(p, "observation_ids", "payload")?;
        }
        "scored" => {
            for key in ["log_evidence", "log_likelihood", "chi2_per_n"] {
                h_number(p, key, "payload")?;
            }
            for key in ["n_params", "n_obs"] {
                h_count(p, key)?;
            }
            h_numbers(p, "params")?;
            let prov = h_object(p, "provenance")?;
            h_str(prov, "scorer_id", "payload.provenance", false)?;
            h_str(prov, "scorer_version", "payload.provenance", false)?;
            if prov
                .get("seed")
                .is_some_and(|s| !(s.is_null() || s.is_i64() || s.is_u64()))
            {
                return Err(Error::invalid(
                    "payload.provenance.seed",
                    "must be an integer or null",
                ));
            }
            h_strings(prov, "observation_ids", "payload.provenance")?;
            h_str(prov, "fit_hash", "payload.provenance", true)?;
        }
        "adequacy" => {
            if !text(p, "score_hash").is_some_and(|h| {
                h.len() == 64 && h.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
            }) {
                return Err(Error::invalid("payload.score_hash", "must be a 64-hex sha256"));
            }
            h_str(p, "checker_id", "payload", false)?;
            if !p.get("passed").is_some_and(Value::is_boolean) {
                return Err(Error::invalid("payload.passed", "required boolean"));
            }
            h_number(p, "statistic", "payload")?;
            h_number(p, "p_value", "payload")?;
            h_strings(p, "observation_ids", "payload")?;
        }
        "claim_tested" => {
            h_str(p, "rule_id", "payload", false)?;
            h_str(p, "rule_version", "payload", false)?;
            h_opt_id(p, "null_id")?;
            for key in ["e_value", "alpha_spent"] {
                if h_number(p, key, "payload")? < 0.0 {
                    return Err(Error::invalid(format!("payload.{key}"), "must be >= 0"));
                }
            }
            let ids = h_strings(p, "observation_ids", "payload")?;
            let distinct: BTreeSet<_> = ids.iter().filter_map(Value::as_str).collect();
            if distinct.len() != ids.len() {
                return Err(Error::invalid(
                    "payload.observation_ids",
                    "must contain unique observation ids",
                ));
            }
        }
        "adopted" => {
            h_numbers(p, "params")?;
            let bounds = h_object(p, "bounds")?;
            for (name, pair) in bounds {
                let ok = pair.as_array().and_then(|a| match a.as_slice() {
                    [lo, hi] => Some((finite(Some(lo))?, finite(Some(hi))?)),
                    _ => None,
                });
                if !ok.is_some_and(|(lo, hi)| lo <= hi) {
                    return Err(Error::invalid(
                        format!("payload.bounds.{name}"),
                        "must be [lo, hi] with finite lo <= hi",
                    ));
                }
            }
            h_opt_id(p, "previous")?;
        }
        "retired" => {
            h_str(p, "reason", "payload", true)?;
        }
        "verdict" => {
            h_one_of(p, "status", &VERDICT_STATUSES)?;
            h_str(p, "reason", "payload", true)?;
            let ok = p
                .get("inputs_hash")
                .and_then(Value::as_str)
                .is_some_and(|h| {
                    h.len() == 64
                        && h.bytes()
                            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                });
            if !ok {
                return Err(Error::invalid(
                    "payload.inputs_hash",
                    "must be a 64-hex sha256",
                ));
            }
        }
        _ => unreachable!("event checked above"),
    }
    Ok(())
}

/// The content address of a proposed node (review R6): 32 hex of
/// `sha256(canonical + "\n" + (parent_id or "") + "\n" + move + "\n" + proposer_id)`.
pub fn node_id(canonical: &str, parent_id: Option<&str>, mv: &str, proposer_id: &str) -> String {
    let text = format!(
        "{canonical}\n{}\n{mv}\n{proposer_id}",
        parent_id.unwrap_or("")
    );
    sha256_hex([text.as_bytes()])[..32].to_owned()
}

fn conflict(message: String) -> Error {
    Error::conflict("conflict", message)
}

fn text<'a>(p: &'a Obj, key: &str) -> Option<&'a str> {
    p.get(key).and_then(Value::as_str)
}

fn ids(v: Option<&Value>) -> Vec<String> {
    v.and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default()
}

/// Replays one investigation's hypothesis events in order, refusing an
/// illegal sequence (Python `HypothesisFold`): statuses under
/// [`transitions`], parents, registration, the canonical dedup index, the
/// incumbent, and exposure. `scored`, `adequacy` and `claim_tested` expose
/// their own observations; a claim's observations must be fresh: never
/// exposed to the node, nor to an ancestor before the node was proposed.
#[derive(Clone, Debug, Default)]
pub struct Fold {
    pub status: HashMap<String, String>,
    parent: HashMap<String, Option<String>>,
    canonical: HashMap<String, String>,
    null: HashMap<String, Option<String>>,
    proposed_at: HashMap<String, usize>,
    exposures: Vec<(String, Vec<String>, usize)>,
    shared: BTreeSet<String>,
    scores: HashMap<String, (String, Vec<String>)>,
    pub incumbent: Option<String>,
    events: usize,
}

impl Fold {
    fn ancestors(&self, node: &str) -> Vec<&str> {
        let mut out = Vec::new();
        let mut cur = self.parent.get(node).and_then(Option::as_deref);
        while let Some(p) = cur {
            out.push(p);
            cur = self.parent.get(p).and_then(Option::as_deref);
        }
        out
    }

    /// Observations exposed to `node` or, before it was proposed, to an ancestor.
    fn blocked(&self, node: &str) -> BTreeSet<&str> {
        let anc = self.ancestors(node);
        let at = self.proposed_at.get(node).copied();
        self.exposures
            .iter()
            .filter(|(n, _, t)| {
                n == node || (anc.contains(&n.as_str()) && at.is_some_and(|a| *t < a))
            })
            .flat_map(|(_, ids, _)| ids.iter().map(String::as_str))
            .chain(self.shared.iter().map(String::as_str))
            .collect()
    }

    fn known(&self, node: Option<&str>) -> Result<()> {
        match node {
            Some(n) if !self.status.contains_key(n) => Err(conflict(format!("unknown node {n}"))),
            _ => Ok(()),
        }
    }

    fn transition(&self, node: &str, new: &str) -> Result<()> {
        let st = &self.status[node];
        if !transitions(st).contains(&new) {
            return Err(conflict(format!(
                "node {node} is {st}; {new} is not allowed"
            )));
        }
        Ok(())
    }

    fn alive(&self, node: &str, ev: &str) -> Result<()> {
        let st = &self.status[node];
        if DEAD.contains(&st.as_str()) {
            return Err(conflict(format!(
                "node {node} is {st}; {ev} is not allowed"
            )));
        }
        Ok(())
    }

    /// Refuse `p` (already shape-checked) without changing the fold.
    pub fn check(&self, p: &Obj) -> Result<()> {
        let ev = text(p, "event").unwrap_or("");
        if matches!(ev, "spent" | "diagnostic") {
            return Ok(());
        }
        if ev == "rejected" {
            return self.known(text(p, "parent_id"));
        }
        let node = text(p, "node_id").unwrap_or("");
        if ev == "proposed" {
            if self.status.contains_key(node) {
                return Err(conflict(format!("node {node} already exists")));
            }
            let canon = p["spec"]["canonical"].as_str().unwrap_or("");
            if let Some(existing) = self.canonical.get(canon) {
                return Err(conflict(format!(
                    "canonical spec is already node {existing}"
                )));
            }
            let parent = text(p, "parent_id");
            self.known(parent)?;
            let want = node_id(
                canon,
                parent,
                text(p, "move").unwrap_or(""),
                text(p, "proposer_id").unwrap_or(""),
            );
            if node != want {
                return Err(conflict(format!(
                    "node_id {node} is not the content address {want}"
                )));
            }
            return Ok(());
        }
        self.known(Some(node))?;
        let st = self.status[node].as_str();
        match ev {
            "registered" => {
                if self.null.contains_key(node) {
                    return Err(conflict(format!("node {node} is already registered")));
                }
                if st != "proposed" {
                    return Err(conflict(format!(
                        "node {node} is {st}; registration happens while proposed"
                    )));
                }
                let null = text(p, "null_id");
                self.known(null)?;
                if null == Some(node) {
                    return Err(conflict(format!("node {node} cannot be its own null")));
                }
            }
            "scored" => self.alive(node, ev)?,
            "adequacy" => {
                self.alive(node, ev)?;
                let mut observations = ids(p.get("observation_ids"));
                observations.sort();
                if !self.scores.get(node).is_some_and(|(hash, recorded)| {
                    Some(hash.as_str()) == text(p, "score_hash") && recorded == &observations
                }) {
                    return Err(conflict(format!("adequacy for node {node} does not match current evidence")));
                }
            }
            "claim_tested" => {
                self.alive(node, ev)?;
                let Some(want) = self.null.get(node) else {
                    return Err(conflict(format!("node {node} is not registered")));
                };
                let null = text(p, "null_id");
                if null != want.as_deref() {
                    return Err(conflict(format!(
                        "claim null {} is not the registered null {}",
                        null.unwrap_or("none"),
                        want.as_deref().unwrap_or("none")
                    )));
                }
                let blocked = self.blocked(node);
                let claimed = ids(p.get("observation_ids"));
                let stale = claimed
                    .iter()
                    .map(String::as_str)
                    .filter(|i| blocked.contains(i))
                    .min();
                if let Some(s) = stale {
                    return Err(conflict(format!(
                        "observation {s} is not fresh for node {node}"
                    )));
                }
            }
            "adopted" => {
                self.transition(node, "adopted")?;
                if self.incumbent.as_deref() == Some(node) {
                    return Err(conflict(format!("node {node} is already the incumbent")));
                }
                let prev = text(p, "previous");
                if prev != self.incumbent.as_deref() {
                    return Err(conflict(format!(
                        "previous incumbent is {}, not {}",
                        self.incumbent.as_deref().unwrap_or("none"),
                        prev.unwrap_or("none")
                    )));
                }
            }
            "retired" => self.transition(node, "retired")?,
            "verdict" => self.transition(node, text(p, "status").unwrap_or(""))?,
            _ => {}
        }
        Ok(())
    }

    /// Check `p`, then fold it in.
    pub fn apply(&mut self, p: &Obj) -> Result<()> {
        self.check(p)?;
        let ev = text(p, "event").unwrap_or("");
        let at = self.events;
        self.events += 1;
        if matches!(ev, "rejected" | "spent" | "diagnostic") {
            return Ok(());
        }
        if matches!(ev, "exposed" | "claim_tested") && p.get("shared").and_then(Value::as_bool) == Some(true) {
            self.shared.extend(ids(p.get("observation_ids")));
        }
        let node = text(p, "node_id").unwrap_or("").to_owned();
        match ev {
            "proposed" => {
                self.status.insert(node.clone(), "proposed".into());
                self.parent
                    .insert(node.clone(), text(p, "parent_id").map(str::to_owned));
                self.canonical.insert(
                    p["spec"]["canonical"].as_str().unwrap_or("").to_owned(),
                    node.clone(),
                );
                self.proposed_at.insert(node, at);
            }
            "registered" => {
                self.null
                    .insert(node, text(p, "null_id").map(str::to_owned));
            }
            "exposed" | "adequacy" | "claim_tested" => {
                self.exposures
                    .push((node, ids(p.get("observation_ids")), at));
            }
            "scored" => {
                let mut observations = ids(p["provenance"].get("observation_ids"));
                self.exposures.push((node.clone(), observations.clone(), at));
                observations.sort();
                let hash = sha256_hex([canonical(&Value::Object(p.clone())).as_bytes()]);
                self.scores.insert(node.clone(), (hash, observations));
                if RESCORED.contains(&self.status[&node].as_str()) {
                    self.status.insert(node, "scored".into());
                }
            }
            "adopted" => {
                if let Some(prev) = self.incumbent.take() {
                    if self.status[&prev] == "adopted" {
                        self.status.insert(prev, "scored".into());
                    }
                }
                self.status.insert(node.clone(), "adopted".into());
                self.incumbent = Some(node);
            }
            "retired" | "verdict" => {
                let new = if ev == "retired" {
                    "retired"
                } else {
                    text(p, "status").unwrap_or("")
                };
                if DEAD.contains(&new) && self.incumbent.as_deref() == Some(node.as_str()) {
                    self.incumbent = None;
                }
                self.status.insert(node, new.to_owned());
            }
            _ => {}
        }
        Ok(())
    }
}

/// Shape-check and fold one investigation's hypothesis payloads, in order.
pub fn check_log<'a>(payloads: impl IntoIterator<Item = &'a Value>) -> Result<Fold> {
    let mut fold = Fold::default();
    for p in payloads {
        super::payload_shape(super::Kind::Hypothesis, p)?;
        fold.apply(p.as_object().expect("payload_shape checked the object"))?;
    }
    Ok(fold)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vectors() -> Value {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/vectors/hypothesis.json");
        serde_json::from_str(&std::fs::read_to_string(path).expect("shared vectors"))
            .expect("vectors are JSON")
    }

    fn outcome(r: Result<()>) -> Value {
        match r {
            Ok(()) => Value::Null,
            Err(Error::Invalid { path, .. }) => {
                serde_json::json!({"code": "invalid", "path": path})
            }
            Err(Error::Conflict { code, message }) => {
                serde_json::json!({"code": code, "message": message})
            }
            Err(other) => panic!("unexpected error {other:?}"),
        }
    }

    #[test]
    fn shared_vectors_match_python() {
        let doc = vectors();
        let shapes = doc["shape"].as_array().unwrap();
        let seqs = doc["sequences"].as_array().unwrap();
        assert!(shapes.len() >= 20 && seqs.len() >= 8);
        for case in shapes {
            let got = outcome(super::super::payload_shape(
                super::super::Kind::Hypothesis,
                &case["payload"],
            ));
            assert_eq!(got, case["error"], "{}", case["name"]);
        }
        for case in seqs {
            let got = outcome(check_log(case["sequence"].as_array().unwrap()).map(|_| ()));
            assert_eq!(got, case["error"], "{}", case["name"]);
        }
    }

    #[test]
    fn node_ids_are_content_addresses() {
        assert_eq!(node_id("c-a", None, "structure", "grammar").len(), 32);
        assert_eq!(
            node_id("c-a", None, "structure", "grammar"),
            sha256_hex([b"c-a\n\nstructure\ngrammar".as_slice()])[..32]
        );
    }

    #[test]
    fn the_kind_round_trips() {
        assert_eq!(
            super::super::Kind::parse("hypothesis"),
            Some(super::super::Kind::Hypothesis)
        );
        assert_eq!(super::super::Kind::Hypothesis.as_str(), "hypothesis");
    }
}
