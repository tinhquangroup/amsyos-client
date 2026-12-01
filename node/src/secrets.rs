//! The organisation's secrets on this machine (spec v3 §20, the owner, 2026-12-01: "credential
//! node riêng + máy local mà client AI chạy"). AMSYOS keeps no value: the person at the machine
//! puts each one into the node folder's `.env` (`amsyos-node secret set NAME`), and the node
//! gives a job only the names its service declares (the job message's `secrets`), never more.
//!
//! - A job as `amsyos-job`: the values go into a file of the job's own folder
//!   (`.amsyos-secrets`, JSON) that `amsyos-job launch --secrets` (Linux) or `amsyos-job
//!   secrets-run` (Windows) reads, deletes, and puts into the command's environment before it
//!   starts: never on a command line.
//! - Whatever the node sends back of a job (its `said`, a hint) has each value of 6 characters
//!   or more replaced with `[secret NAME]` first.
//! - A connection (`connections.json`, the person's own: a name, the server's address, the
//!   name of its key) is called by the node itself, with the key from this `.env`.
//!
//! TODO(review): credentials — the file is the person's; the node reads it, gives a job only
//! what its service declares, and sends no value to AMSYOS.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub const FILE: &str = ".env";
pub const JOB_FILE: &str = ".amsyos-secrets";
pub const CONNECTIONS_FILE: &str = "connections.json";
pub const MOST: usize = 20;
pub const MASK_MIN: usize = 6;
pub const VALUE_MAX: usize = 4096;

/// A secret's name: an environment variable's, 2 to 64 of `A-Z`, `0-9`, `_`, a letter first.
pub fn is_name(s: &str) -> bool {
    let b = s.as_bytes();
    (2..=64).contains(&b.len())
        && b[0].is_ascii_uppercase()
        && b.iter().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || *c == b'_')
}

/// A connection's name, as AMSYOS has it: `[a-z][a-z0-9_]{0,31}`.
pub fn is_connection_name(s: &str) -> bool {
    let b = s.as_bytes();
    (1..=32).contains(&b.len())
        && b[0].is_ascii_lowercase()
        && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

pub fn path(node_dir: &Path) -> PathBuf {
    node_dir.join(FILE)
}

/// The `NAME=value` lines of a `.env`: `export ` allowed, `#` lines skipped, quotes taken off
/// (in "...", `\n`, `\"` and `\\` read), an unquoted value ends before ` #`. Only names.
pub fn parse(text: &str) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    for line in text.lines() {
        let line = line.trim_start_matches('\u{feff}').trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line.strip_prefix("export ").map(str::trim_start).unwrap_or(line);
        let Some((name, raw)) = line.split_once('=') else { continue };
        let (name, raw) = (name.trim(), raw.trim());
        if !is_name(name) {
            continue;
        }
        let value = if raw.len() >= 2 && raw.starts_with('"') && raw.ends_with('"') {
            unescape(&raw[1..raw.len() - 1])
        } else if raw.len() >= 2 && raw.starts_with('\'') && raw.ends_with('\'') {
            raw[1..raw.len() - 1].to_string()
        } else {
            raw.split(" #").next().unwrap_or("").trim().to_string()
        };
        if !value.is_empty() {
            out.insert(name.to_string(), value);
        }
    }
    out
}

fn unescape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next() {
            Some('n') => out.push('\n'),
            Some('"') => out.push('"'),
            Some('\\') => out.push('\\'),
            Some(other) => {
                out.push('\\');
                out.push(other);
            }
            None => out.push('\\'),
        }
    }
    out
}

fn quoted(value: &str) -> String {
    format!("\"{}\"", value.replace('\\', "\\\\").replace('"', "\\\"").replace('\n', "\\n"))
}

pub fn load(node_dir: &Path) -> BTreeMap<String, String> {
    std::fs::read_to_string(path(node_dir)).map(|t| parse(&t)).unwrap_or_default()
}

/// The values of `wanted`, in its order; or the names this `.env` lacks.
pub fn values(node_dir: &Path, wanted: &[String]) -> Result<Vec<(String, String)>, Vec<String>> {
    if wanted.is_empty() {
        return Ok(Vec::new());
    }
    let have = load(node_dir);
    let missing: Vec<String> = wanted.iter().filter(|n| !have.contains_key(*n)).cloned().collect();
    if !missing.is_empty() {
        return Err(missing);
    }
    Ok(wanted.iter().map(|n| (n.clone(), have[n].clone())).collect())
}

/// `text` with each value of `MASK_MIN` characters or more replaced with `[secret NAME]`,
/// the longest first (one that holds another).
pub fn mask(text: &str, values: &[(String, String)]) -> String {
    let mut by: Vec<&(String, String)> = values.iter().filter(|(_, v)| v.chars().count() >= MASK_MIN).collect();
    by.sort_by_key(|(_, v)| std::cmp::Reverse(v.len()));
    let mut out = text.to_string();
    for (name, value) in by {
        if out.contains(value.as_str()) {
            out = out.replace(value.as_str(), &format!("[secret {name}]"));
        }
    }
    out
}

/// The file a job's wrapper reads its secrets (and, on Windows, its command line) from.
pub fn job_file_body(values: &[(String, String)], line: Option<&str>) -> String {
    let env: serde_json::Map<String, Value> = values.iter().map(|(k, v)| (k.clone(), Value::String(v.clone()))).collect();
    let mut body = json!({ "env": env });
    if let Some(line) = line {
        body["line"] = Value::String(line.to_string());
    }
    body.to_string()
}

/// What a job's wrapper takes from its file, which it deletes at once: the variables and the
/// command line (Windows). Nothing when the file cannot be read.
pub fn take_job_file(file: &Path) -> (Vec<(String, String)>, Option<String>) {
    let text = std::fs::read_to_string(file).unwrap_or_default();
    let _ = std::fs::remove_file(file);
    let v: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
    let env = v
        .get("env")
        .and_then(Value::as_object)
        .map(|m| {
            m.iter()
                .filter(|(k, _)| is_name(k))
                .filter_map(|(k, v)| v.as_str().map(|s| (k.clone(), s.to_string())))
                .take(MOST)
                .collect()
        })
        .unwrap_or_default();
    (env, v.get("line").and_then(Value::as_str).map(String::from))
}

/// `NAME=value` into the node's `.env`: the line replaced, or added (private to the node's
/// account).
pub fn set(node_dir: &Path, name: &str, value: &str) -> Result<PathBuf, String> {
    if !is_name(name) {
        return Err(format!("{name:?}: a name is A-Z first, then A-Z, 0-9 or _ (2 to 64)"));
    }
    if value.is_empty() || value.len() > VALUE_MAX || value.contains('\0') {
        return Err(format!("the value: 1 to {VALUE_MAX} characters, no NUL"));
    }
    let file = path(node_dir);
    let text = std::fs::read_to_string(&file).unwrap_or_default();
    let mut lines: Vec<String> = text
        .lines()
        .filter(|l| {
            let l = l.trim();
            let l = l.strip_prefix("export ").map(str::trim_start).unwrap_or(l);
            l.split_once('=').map(|(n, _)| n.trim() != name).unwrap_or(true)
        })
        .map(String::from)
        .collect();
    lines.push(format!("{name}={}", quoted(value)));
    crate::util::write_file(&file, format!("{}\n", lines.join("\n")).as_bytes(), true).map_err(|e| format!("cannot write {}: {e}", file.display()))?;
    Ok(file)
}

pub fn remove(node_dir: &Path, name: &str) -> Result<bool, String> {
    let file = path(node_dir);
    let Ok(text) = std::fs::read_to_string(&file) else { return Ok(false) };
    let before = text.lines().count();
    let kept: Vec<&str> = text
        .lines()
        .filter(|l| {
            let l = l.trim();
            let l = l.strip_prefix("export ").map(str::trim_start).unwrap_or(l);
            l.split_once('=').map(|(n, _)| n.trim() != name).unwrap_or(true)
        })
        .collect();
    if kept.len() == before {
        return Ok(false);
    }
    crate::util::write_file(&file, format!("{}\n", kept.join("\n")).as_bytes(), true).map_err(|e| format!("cannot write {}: {e}", file.display()))?;
    Ok(true)
}

// ------------------------------------------------------------------------------ connections

/// A connection the person switched on here: the server's address and its key's name.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Connection {
    pub url: String,
    pub secret: String,
}

pub fn connections(node_dir: &Path) -> BTreeMap<String, Connection> {
    std::fs::read_to_string(node_dir.join(CONNECTIONS_FILE))
        .ok()
        .and_then(|t| serde_json::from_str::<BTreeMap<String, Connection>>(&t).ok())
        .map(|m| m.into_iter().filter(|(n, c)| is_connection_name(n) && is_name(&c.secret)).collect())
        .unwrap_or_default()
}

pub fn save_connections(node_dir: &Path, all: &BTreeMap<String, Connection>) -> Result<(), String> {
    let file = node_dir.join(CONNECTIONS_FILE);
    let text = serde_json::to_string_pretty(all).map_err(|e| e.to_string())?;
    crate::util::write_file(&file, text.as_bytes(), true).map_err(|e| format!("cannot write {}: {e}", file.display()))
}

/// The connections a hello says: those switched on here whose key this `.env` holds.
pub fn ready_connections(node_dir: &Path) -> Vec<String> {
    let have = load(node_dir);
    connections(node_dir).into_iter().filter(|(_, c)| have.contains_key(&c.secret)).map(|(n, _)| n).take(MOST).collect()
}

/// An address the node may send a key to: http(s), a host, no name or password in it.
pub fn url_ok(raw: &str) -> Result<(), String> {
    let u = reqwest::Url::parse(raw).map_err(|_| format!("{raw:?} is no address"))?;
    if !matches!(u.scheme(), "http" | "https") || u.host_str().is_none() {
        return Err("the server's address is http(s)://host/…".into());
    }
    if !u.username().is_empty() || u.password().is_some() {
        return Err("no name or password in the address: the key goes in the .env".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_and_mask() {
        let got = parse("# c\nexport A_KEY=\"x\\\"y\\\\z\"\nB_KEY = plain value # note\nlower=1\nC_KEY='single'\nEMPTY=\n");
        assert_eq!(got.get("A_KEY").map(String::as_str), Some("x\"y\\z"));
        assert_eq!(got.get("B_KEY").map(String::as_str), Some("plain value"));
        assert_eq!(got.get("C_KEY").map(String::as_str), Some("single"));
        assert!(!got.contains_key("lower") && !got.contains_key("EMPTY"));
        let vals = vec![("K".to_string(), "sk-123456".to_string()), ("S".to_string(), "abc".to_string())];
        assert_eq!(mask("token sk-123456 abc", &vals), "token [secret K] abc");
    }

    #[test]
    fn set_remove_values_and_job_file() {
        let dir = std::env::temp_dir().join(format!("amsyos-secrets-test-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        set(&dir, "CRM_TOKEN", "v&a\"l%ue^1").unwrap();
        set(&dir, "OTHER", "two").unwrap();
        set(&dir, "CRM_TOKEN", "new value").unwrap();
        assert_eq!(values(&dir, &["CRM_TOKEN".into()]).unwrap(), vec![("CRM_TOKEN".into(), "new value".into())]);
        assert_eq!(values(&dir, &["NOPE_X".into()]).unwrap_err(), vec!["NOPE_X".to_string()]);
        assert!(remove(&dir, "OTHER").unwrap());
        let file = dir.join(JOB_FILE);
        std::fs::write(&file, job_file_body(&[("A_B".into(), "v&a\"l%ue^".into())], Some("/d /s /c \"x\""))).unwrap();
        let (env, line) = take_job_file(&file);
        assert_eq!(env, vec![("A_B".to_string(), "v&a\"l%ue^".to_string())]);
        assert_eq!(line.as_deref(), Some("/d /s /c \"x\""));
        assert!(!file.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
