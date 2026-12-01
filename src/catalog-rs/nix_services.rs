//! Nix service catalog.
//!
//! Service discovery writes a JSON snapshot (scope -> service -> options).
//! This module normalizes that snapshot once into a compact MessagePack cache
//! and serves the runtime catalog from it, mirroring the Nix package catalog:
//! a matching binary is read without parsing or validating the JSON snapshot
//! again, while a stale or missing binary is rebuilt from the source.
//!
//! The normalization rules mirror ``nix_services._clean_services``: only
//! top-level service attributes with a supported option type are offered,
//! option defaults are reduced to the structured types the UI can edit, and
//! options are deduplicated and sorted by path. Catalog entries are
//! materialized here as well so opening the Nix category does not rebuild them
//! in Python on every session.

use pyo3::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::shared::json_to_py;

/// Version of the binary cache layout (not the JSON snapshot schema).
const CACHE_SCHEMA: u32 = 1;
/// Keep in sync with ``nix_services.MAX_BYTES``.
const MAX_BYTES: u64 = 32 * 1024 * 1024;
/// Discovery levels, in the order the service catalog exposes them.
/// Keep in sync with ``nix_services.SERVICE_SCOPES``.
const SERVICE_SCOPES: [&str; 2] = ["home-manager", "system"];

#[derive(Clone, Serialize, Deserialize)]
struct NixServiceOption {
    path: String,
    kind: String,
    #[serde(rename = "type")]
    type_label: String,
    description: String,
    #[serde(default)]
    default: Value,
    #[serde(default)]
    choices: Vec<String>,
}

#[derive(Clone, Serialize, Deserialize)]
struct NixService {
    name: String,
    description: String,
    #[serde(default)]
    scope: String,
    #[serde(default)]
    options: Vec<NixServiceOption>,
}

#[derive(Serialize, Deserialize)]
struct CachedNixServices {
    schema: u32,
    key: String,
    source_schema: u32,
    system: String,
    hm_source: String,
    scopes: Vec<String>,
    services: BTreeMap<String, BTreeMap<String, NixService>>,
}

#[derive(Deserialize)]
struct RawServicesFile {
    schema: u32,
    #[serde(default)]
    system: String,
    #[serde(default)]
    hm_source: Option<String>,
    services: Value,
}

fn binary_path(path: &str) -> PathBuf {
    Path::new(path).with_extension("bin")
}

fn snapshot_key(source: &Path) -> Result<String, String> {
    let metadata = fs::metadata(source).map_err(|error| error.to_string())?;
    let modified = metadata
        .modified()
        .map_err(|error| error.to_string())?
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|error| error.to_string())?
        .as_nanos();
    Ok(format!("{}:{modified}", metadata.len()))
}

fn is_attr(value: &str) -> bool {
    let mut chars = value.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if !(first.is_ascii_alphabetic() || first == '_') {
        return false;
    }
    chars
        .all(|character| character.is_ascii_alphanumeric() || matches!(character, '_' | '\'' | '-'))
}

fn is_path(value: &str) -> bool {
    !value.is_empty() && value.split('.').all(is_attr)
}

/// Parse the quoted enum choices out of an ``one of "a", "b"`` type name.
fn quoted_choices(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let mut choices = Vec::new();
    let mut index = 0;
    while index < chars.len() {
        if chars[index] != '"' {
            index += 1;
            continue;
        }
        let mut value = String::new();
        let mut position = index + 1;
        let mut closed = false;
        while position < chars.len() {
            match chars[position] {
                '"' => {
                    closed = true;
                    position += 1;
                    break;
                }
                '\\' if position + 1 < chars.len() => {
                    value.push(chars[position]);
                    value.push(chars[position + 1]);
                    position += 2;
                }
                character => {
                    value.push(character);
                    position += 1;
                }
            }
        }
        if closed {
            choices.push(value);
            index = position;
        } else {
            index += 1;
        }
    }
    choices
}

fn classify_type(description: &str, type_name: &str) -> Option<(&'static str, Vec<String>)> {
    let text = description.trim();
    let name = type_name.trim();
    if text == "boolean" || name == "bool" {
        return Some(("bool", Vec::new()));
    }
    if text.starts_with("one of ") {
        let choices = quoted_choices(text);
        return if choices.is_empty() {
            None
        } else {
            Some(("enum", choices))
        };
    }
    if matches!(text, "string" | "non-empty string" | "single line string") {
        return Some(("text", Vec::new()));
    }
    if matches!(text, "absolute path" | "path" | "path not in the Nix store") {
        return Some(("text", Vec::new()));
    }
    if matches!(
        text,
        "signed integer"
            | "unsigned integer"
            | "positive integer, meaning >0"
            | "16 bit unsigned integer; between 0 and 65535 (both inclusive)"
    ) {
        return Some(("int", Vec::new()));
    }
    if text == "floating point number" {
        return Some(("float", Vec::new()));
    }
    if matches!(
        text,
        "list of string" | "list of non-empty string" | "list of absolute path"
    ) {
        return Some(("list", Vec::new()));
    }
    None
}

fn clean_default(kind: &str, value: &Value, choices: &[String]) -> Value {
    match kind {
        "bool" => {
            if value.is_boolean() {
                value.clone()
            } else {
                Value::Null
            }
        }
        "enum" => match value.as_str() {
            Some(text) if choices.iter().any(|choice| choice == text) => value.clone(),
            _ => Value::Null,
        },
        "int" => {
            if value.is_i64() || value.is_u64() {
                value.clone()
            } else {
                Value::Null
            }
        }
        "float" => match value.as_f64() {
            Some(number) if number.is_finite() => Value::from(number),
            _ => Value::Null,
        },
        "text" => {
            if value.is_string() {
                value.clone()
            } else {
                Value::Null
            }
        }
        "list" => match value.as_array() {
            Some(items) => Value::Array(
                items
                    .iter()
                    .filter(|item| item.is_string())
                    .cloned()
                    .collect(),
            ),
            None => Value::Null,
        },
        _ => Value::Null,
    }
}

fn clean_option(value: &Value) -> Option<NixServiceOption> {
    let object = value.as_object()?;
    let path = object
        .get("path")
        .and_then(Value::as_str)?
        .trim()
        .to_string();
    if !is_path(&path) {
        return None;
    }
    let type_label = object
        .get("type")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let type_name = object
        .get("typeName")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let (kind, choices) = classify_type(&type_label, type_name)?;
    let description = object
        .get("description")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let default = clean_default(
        kind,
        object.get("default").unwrap_or(&Value::Null),
        &choices,
    );
    Some(NixServiceOption {
        path,
        kind: kind.to_string(),
        type_label,
        description,
        default,
        choices,
    })
}

fn clean_service(name: &str, value: &Value, scope: &str) -> Option<NixService> {
    if !is_attr(name) {
        return None;
    }
    let object = value.as_object()?;
    let mut options = Vec::new();
    let mut seen = BTreeSet::new();
    if let Some(items) = object.get("options").and_then(Value::as_array) {
        for item in items {
            if let Some(option) = clean_option(item) {
                if seen.insert(option.path.clone()) {
                    options.push(option);
                }
            }
        }
    }
    options.sort_by(|left, right| left.path.cmp(&right.path));
    Some(NixService {
        name: name.to_string(),
        description: object
            .get("description")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string(),
        scope: scope.to_string(),
        options,
    })
}

fn clean_services(value: &Value) -> BTreeMap<String, BTreeMap<String, NixService>> {
    let mut scoped = BTreeMap::new();
    for scope in SERVICE_SCOPES {
        let Some(entries) = value.get(scope).and_then(Value::as_object) else {
            continue;
        };
        let mut services = BTreeMap::new();
        for (name, raw) in entries {
            if let Some(service) = clean_service(name, raw, scope) {
                services.insert(name.clone(), service);
            }
        }
        scoped.insert(scope.to_string(), services);
    }
    scoped
}

fn load_services(
    path: &str,
    source_schema: u32,
    system: &str,
) -> Result<CachedNixServices, String> {
    let source = Path::new(path);
    let metadata = fs::metadata(source).map_err(|error| error.to_string())?;
    if metadata.len() == 0 || metadata.len() > MAX_BYTES {
        return Err("Nix service metadata is empty or too large".into());
    }
    let key = snapshot_key(source)?;
    let binary = binary_path(path);
    if let Ok(bytes) = fs::read(&binary) {
        if let Ok(cache) = rmp_serde::from_slice::<CachedNixServices>(&bytes) {
            if cache.schema == CACHE_SCHEMA
                && cache.key == key
                && cache.source_schema == source_schema
                && cache.system == system
            {
                return Ok(cache);
            }
        }
    }

    let text = fs::read_to_string(source).map_err(|error| error.to_string())?;
    let raw: RawServicesFile = serde_json::from_str(&text).map_err(|error| error.to_string())?;
    if raw.schema != source_schema {
        return Err("Nix service metadata schema mismatch".into());
    }
    if raw.system != system {
        return Err("Nix service metadata was generated for another architecture".into());
    }
    if !raw.services.is_object() {
        return Err("Nix service metadata has an unexpected shape".into());
    }
    let services = clean_services(&raw.services);
    let cache = CachedNixServices {
        schema: CACHE_SCHEMA,
        key,
        source_schema,
        system: system.to_string(),
        hm_source: raw.hm_source.unwrap_or_default(),
        scopes: services.keys().cloned().collect(),
        services,
    };
    // A read-only cache directory must not hide the catalog; the binary is an
    // optimization and is rebuilt on the next process start when it is missing.
    let _ = publish_cache(&binary, &cache);
    Ok(cache)
}

fn publish_cache(binary: &Path, cache: &CachedNixServices) -> Result<(), String> {
    let bytes = rmp_serde::to_vec_named(cache).map_err(|error| error.to_string())?;
    static TEMP_SEQUENCE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let sequence = TEMP_SEQUENCE.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let temporary = binary.with_extension(format!("bin.{}.{}.tmp", std::process::id(), sequence));
    let result = (|| -> std::io::Result<()> {
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temporary)?;
        file.write_all(&bytes)?;
        file.sync_all()?;
        drop(file);
        let written = fs::read(&temporary)?;
        let verified: CachedNixServices = rmp_serde::from_slice(&written).map_err(|error| {
            std::io::Error::new(std::io::ErrorKind::InvalidData, error.to_string())
        })?;
        if written != bytes
            || verified.schema != CACHE_SCHEMA
            || verified.key != cache.key
            || verified.source_schema != cache.source_schema
            || verified.system != cache.system
        {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "Nix service binary cache failed verification",
            ));
        }
        fs::rename(&temporary, binary)
    })();
    if let Err(error) = result {
        let _ = fs::remove_file(&temporary);
        return Err(format!(
            "Could not publish Nix service binary cache: {error}"
        ));
    }
    Ok(())
}

fn service_value(service: &NixService) -> Value {
    json!({
        "name": service.name,
        "description": service.description,
        "scope": service.scope,
        "options": service
            .options
            .iter()
            .map(|option| {
                json!({
                    "path": option.path,
                    "kind": option.kind,
                    "type": option.type_label,
                    "description": option.description,
                    "default": option.default,
                    "choices": option.choices,
                })
            })
            .collect::<Vec<_>>(),
    })
}

fn service_display_name(name: &str) -> String {
    let mut cleaned = String::new();
    let mut separator = false;
    for character in name.chars() {
        if character == '-' || character == '_' {
            separator = true;
            continue;
        }
        if separator {
            if !cleaned.is_empty() {
                cleaned.push(' ');
            }
            separator = false;
        }
        cleaned.push(character);
    }
    let cleaned = cleaned.trim();
    if cleaned.is_empty() {
        return name.to_string();
    }
    let mut characters = cleaned.chars();
    let Some(first) = characters.next() else {
        return name.to_string();
    };
    let mut display: String = first.to_uppercase().collect();
    display.extend(characters);
    display
}

/// First line using Python's ``str.splitlines`` boundaries.
fn first_line(text: &str) -> &str {
    for (index, character) in text.char_indices() {
        if matches!(
            character,
            '\n' | '\r'
                | '\u{0b}'
                | '\u{0c}'
                | '\u{1c}'
                | '\u{1d}'
                | '\u{1e}'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        ) {
            return &text[..index];
        }
    }
    text
}

fn strip_enable_prefix(text: &str) -> &str {
    const PREFIX: &str = "Whether to enable ";
    let Some(head) = text.get(..PREFIX.len()) else {
        return text;
    };
    if !head.eq_ignore_ascii_case(PREFIX) {
        return text;
    }
    let Some(rest) = text.get(PREFIX.len()..) else {
        return text;
    };
    if let Some(the) = rest.get(..4) {
        if the.eq_ignore_ascii_case("the ") {
            return rest.get(4..).unwrap_or(rest);
        }
    }
    rest
}

fn service_summary(name: &str, service: &NixService) -> String {
    let text = strip_enable_prefix(service.description.trim());
    let line = first_line(text).trim().trim_end_matches('.').trim();
    if line.chars().count() > 200 {
        let cut: String = line.chars().take(197).collect();
        let trimmed = cut.trim_end();
        return format!("{trimmed}...");
    }
    if line.is_empty() {
        return format!("{} service", service_display_name(name));
    }
    line.to_string()
}

fn service_entry_value(name: &str, capabilities: &[(String, &NixService)]) -> Value {
    let Some((active_scope, active)) = capabilities.first() else {
        return Value::Null;
    };
    let available: Vec<String> = capabilities
        .iter()
        .map(|(scope, _)| scope.clone())
        .collect();
    let id = format!("nix:{name}");
    let display_name = service_display_name(name);
    let summary = service_summary(name, active);
    let long_description = if active.description.is_empty() {
        summary.clone()
    } else {
        active.description.clone()
    };
    let homepage = format!(
        "https://search.nixos.org/options?channel=unstable&show=services.{name}\
         &from=0&size=50&sort=relevance&type=options&query=services.{name}"
    );
    let mut entry = json!({
        "id": id,
        "appstream_id": id,
        "repo_app_id": id,
        "registry_name": id,
        "name": display_name,
        "appstream_canonical_name": name,
        "description": summary,
        "description_tag": "",
        "description_localized": false,
        "long_description": long_description,
        "long_description_blocks": [{"type": "paragraph", "spans": [{"text": summary}]}],
        "long_description_locale": "",
        "long_description_tag": "",
        "long_description_format": "appstream",
        "screenshots": [],
        "homepage_url": homepage,
        "donate": "",
        "donate_url": "",
        "license": "",
        "developer": "Nixpkgs",
        "icon": "nix.svg",
        "category": "nix",
        "type": "nix",
        "package-name": name,
        "repo": "nixpkgs",
        "revert": "yes",
        "reboot": "no",
        "is_script": true,
        "is_repo_entry": true,
        "is_appstream_entry": true,
        "is_subcategory": false,
        "appstream_launchable": "",
        "appstream_source": "nix",
        "appstream_origin": "nixpkgs",
        "flatpak_remote": "",
        "flatpak_scope": "",
        "flatpak_installation": "",
        "flatpak_ref": "",
        "flatpak_arch": "",
        "flatpak_branch": "",
        "snap_name": "",
        "snap_id": "",
        "snap_channel": "",
        "snap_confinement": "",
        "overrides": {},
        "appstream_version": "",
        "review_rating": null,
        "review_count": null,
        "is_new": false,
        "is_verified": false,
        "native_distro_badge": "",
        "appstream_badge": "nix.png",
        "has_app_page": true,
        "path": format!("appstream://nix/{name}"),
        "nix_name": name,
        "nix_pname": name,
        "nix_version": "",
        "nix_scope": active_scope,
        "nix_scopes": available,
        "nix_service": true,
        "nix_service_scope": active_scope,
        "nix_service_scopes": available,
    });
    if available.len() > 1 {
        let mut options = Vec::with_capacity(available.len());
        for scope in &available {
            let mut option = entry.clone();
            if let Some(object) = option.as_object_mut() {
                object.remove("source_options");
                object.remove("recommended_source");
                object.insert("nix_scope".into(), Value::String(scope.clone()));
                object.insert("nix_service_scope".into(), Value::String(scope.clone()));
            }
            options.push(option);
        }
        if let Some(object) = entry.as_object_mut() {
            object.insert("source_options".into(), Value::Array(options));
            object.insert(
                "recommended_source".into(),
                Value::String(format!("nix:{active_scope}")),
            );
        }
    }
    entry
}

#[pyclass]
pub(crate) struct NixServiceCatalog {
    cache: Arc<CachedNixServices>,
}

impl NixServiceCatalog {
    fn services_value(&self) -> Value {
        let mut scopes = Map::new();
        for (scope, entries) in &self.cache.services {
            let mut services = Map::new();
            for (name, service) in entries {
                services.insert(name.clone(), service_value(service));
            }
            scopes.insert(scope.clone(), Value::Object(services));
        }
        Value::Object(scopes)
    }
}

#[pymethods]
impl NixServiceCatalog {
    #[new]
    #[pyo3(signature = (path, source_schema, system))]
    fn new(py: Python<'_>, path: &str, source_schema: u32, system: &str) -> PyResult<Self> {
        let path = path.to_string();
        let system = system.to_string();
        let cache = py
            .allow_threads(move || load_services(&path, source_schema, &system))
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
        Ok(Self {
            cache: Arc::new(cache),
        })
    }

    fn hm_source(&self) -> &str {
        &self.cache.hm_source
    }

    fn scopes(&self) -> Vec<String> {
        self.cache.scopes.clone()
    }

    fn __len__(&self) -> usize {
        self.cache
            .services
            .values()
            .map(|entries| entries.len())
            .sum()
    }

    fn services(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        json_to_py(py, &self.services_value())
    }

    fn scope_names(&self, scope: &str) -> Vec<String> {
        self.cache
            .services
            .get(scope)
            .map(|entries| entries.keys().cloned().collect())
            .unwrap_or_default()
    }

    fn capabilities(&self, py: Python<'_>, name: &str) -> PyResult<Py<PyAny>> {
        let name = name.trim();
        let mut capabilities = Map::new();
        if !name.is_empty() {
            for scope in SERVICE_SCOPES {
                if let Some(service) = self
                    .cache
                    .services
                    .get(scope)
                    .and_then(|entries| entries.get(name))
                {
                    capabilities.insert(scope.to_string(), service_value(service));
                }
            }
        }
        json_to_py(py, &Value::Object(capabilities))
    }

    fn catalog_entries(&self, py: Python<'_>, scopes: Vec<String>) -> PyResult<Vec<Py<PyAny>>> {
        let mut available = Vec::new();
        for scope in scopes {
            if SERVICE_SCOPES.contains(&scope.as_str()) && !available.contains(&scope) {
                available.push(scope);
            }
        }
        if available.is_empty() {
            return Ok(Vec::new());
        }
        let mut names = BTreeSet::new();
        for scope in &available {
            if let Some(entries) = self.cache.services.get(scope) {
                names.extend(entries.keys().cloned());
            }
        }
        let mut names: Vec<String> = names.into_iter().collect();
        names.sort_by_key(|name| name.to_lowercase());
        let mut entries = Vec::with_capacity(names.len());
        for name in names {
            let mut capabilities: Vec<(String, &NixService)> = Vec::new();
            for scope in &available {
                if let Some(service) = self
                    .cache
                    .services
                    .get(scope)
                    .and_then(|entries| entries.get(&name))
                {
                    capabilities.push((scope.clone(), service));
                }
            }
            if capabilities.is_empty() {
                continue;
            }
            let value = service_entry_value(&name, &capabilities);
            entries.push(json_to_py(py, &value)?);
        }
        Ok(entries)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Value {
        json!({
            "schema": 4,
            "system": "x86_64-linux",
            "hm_source": "/nix/store/source",
            "services": {
                "home-manager": {
                    "amberol": {
                        "name": "amberol",
                        "description": "Whether to enable the Amberol music player.",
                        "scope": "home-manager",
                        "options": [
                            {
                                "path": "enableRecoloring",
                                "kind": "bool",
                                "type": "boolean",
                                "description": "Recolor using album art.",
                                "default": true,
                                "choices": []
                            },
                            {
                                "path": "replaygain",
                                "kind": "enum",
                                "type": "one of \"album\", \"track\", \"off\"",
                                "description": "ReplayGain mode.",
                                "default": "track",
                                "choices": ["album", "track", "off"]
                            }
                        ]
                    }
                },
                "system": {
                    "amberol": {
                        "name": "amberol",
                        "description": "Whether to enable the Amberol music player.",
                        "scope": "system",
                        "options": [
                            {
                                "path": "enableRecoloring",
                                "kind": "bool",
                                "type": "boolean",
                                "description": "Recolor using album art.",
                                "default": true,
                                "choices": []
                            }
                        ]
                    },
                    "cups": {
                        "name": "cups",
                        "description": "Whether to enable the CUPS printing service.",
                        "scope": "system",
                        "options": [
                            {
                                "path": "listenAddresses",
                                "kind": "list",
                                "type": "list of string",
                                "description": "Listen addresses.",
                                "default": ["localhost:631", 3],
                                "choices": []
                            }
                        ]
                    }
                }
            }
        })
    }

    fn write_fixture(directory: &Path) -> PathBuf {
        let path = directory.join("services.json");
        fs::write(&path, fixture().to_string()).unwrap();
        path
    }

    #[test]
    fn cleans_and_classifies_services() {
        let raw: RawServicesFile = serde_json::from_value(fixture()).unwrap();
        let services = clean_services(&raw.services);
        assert_eq!(services.len(), 2);
        let amberol = &services["home-manager"]["amberol"];
        assert_eq!(amberol.scope, "home-manager");
        assert_eq!(amberol.options.len(), 2);
        assert_eq!(amberol.options[0].path, "enableRecoloring");
        assert_eq!(amberol.options[0].kind, "bool");
        assert_eq!(amberol.options[0].default, Value::Bool(true));
        assert_eq!(amberol.options[1].kind, "enum");
        assert_eq!(
            amberol.options[1].choices,
            vec!["album".to_string(), "track".to_string(), "off".to_string()]
        );
        let cups = &services["system"]["cups"];
        assert_eq!(
            cups.options[0].default,
            json!(["localhost:631"]),
            "non-string list defaults are dropped"
        );
    }

    #[test]
    fn drops_unusable_services_and_options() {
        let raw = json!({
            "home-manager": {
                "bad name": {"description": "invalid", "options": []},
                "valid": {
                    "description": "Valid service",
                    "options": [
                        {"path": "not a path", "type": "boolean", "default": true},
                        {"path": "nested.value", "type": "boolean", "default": true},
                        {"path": "nested.value", "type": "string", "default": "later"},
                        {"path": "unsupported", "type": "attribute set", "default": {}},
                    ],
                },
            },
        });
        let services = clean_services(&raw);
        let home = &services["home-manager"];
        assert!(!home.contains_key("bad name"));
        assert_eq!(home["valid"].options.len(), 1);
        assert_eq!(home["valid"].options[0].path, "nested.value");
        assert_eq!(home["valid"].options[0].kind, "bool");
    }

    #[test]
    fn loads_and_caches_snapshot() {
        let directory =
            std::env::temp_dir().join(format!("lt-nix-services-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        fs::create_dir_all(&directory).unwrap();
        let source = write_fixture(&directory);
        let cache = load_services(source.to_str().unwrap(), 4, "x86_64-linux").unwrap();
        assert_eq!(cache.scopes, vec!["home-manager", "system"]);
        assert!(source.with_extension("bin").is_file());
        let cached = load_services(source.to_str().unwrap(), 4, "x86_64-linux").unwrap();
        assert_eq!(cached.services.len(), 2);
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn rejects_foreign_system_and_stale_schema() {
        let directory =
            std::env::temp_dir().join(format!("lt-nix-services-arch-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&directory);
        fs::create_dir_all(&directory).unwrap();
        let source = write_fixture(&directory);
        let path = source.to_str().unwrap();
        assert!(load_services(path, 4, "aarch64-linux").is_err());
        assert!(load_services(path, 3, "x86_64-linux").is_err());
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn builds_service_entries_with_both_scopes() {
        let raw: RawServicesFile = serde_json::from_value(fixture()).unwrap();
        let services = clean_services(&raw.services);
        let available = vec!["home-manager".to_string(), "system".to_string()];
        let capabilities = vec![
            (
                "home-manager".to_string(),
                &services["home-manager"]["amberol"],
            ),
            ("system".to_string(), &services["system"]["amberol"]),
        ];
        let entry = service_entry_value("amberol", &capabilities);
        assert_eq!(entry["appstream_source"], "nix");
        assert_eq!(entry["appstream_badge"], "nix.png");
        assert_eq!(entry["nix_scope"], "home-manager");
        assert_eq!(entry["nix_service"], true);
        assert_eq!(entry["source_options"].as_array().unwrap().len(), 2);
        assert_eq!(entry["recommended_source"], "nix:home-manager");
        assert_eq!(entry["nix_scopes"], json!(available));
    }

    #[test]
    fn single_scope_entries_do_not_advertise_other_levels() {
        let raw: RawServicesFile = serde_json::from_value(fixture()).unwrap();
        let services = clean_services(&raw.services);
        let capabilities = vec![("system".to_string(), &services["system"]["amberol"])];
        let entry = service_entry_value("amberol", &capabilities);
        assert_eq!(entry["nix_scope"], "system");
        assert_eq!(entry["nix_scopes"], json!(["system"]));
        assert!(entry.get("source_options").is_none());
    }

    #[test]
    fn summarizes_service_descriptions() {
        let service = NixService {
            name: "cups".into(),
            description: "Whether to enable the CUPS printing service.".into(),
            scope: "system".into(),
            options: Vec::new(),
        };
        assert_eq!(service_summary("cups", &service), "CUPS printing service");
        assert_eq!(
            service_display_name("linux-wallpaperengine"),
            "Linux wallpaperengine"
        );
        assert_eq!(service_display_name("activitywatch"), "Activitywatch");
    }
}
