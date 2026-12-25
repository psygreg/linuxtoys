//! Native distribution package catalog.
//!
//! The package snapshot is a compact JSON inventory collected from the host's
//! package manager (Debian/Ubuntu APT, Fedora/RHEL DNF, Arch pacman). Packages
//! already represented by AppStream native components are excluded before the
//! catalog is built, so these rows only cover packages without AppStream
//! metadata. Cards are materialized on demand; the complete snapshot never
//! crosses the PyO3 boundary at once.

use pyo3::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs;

const NATIVE_CACHE_SCHEMA: u32 = 1;

#[derive(Clone, Serialize, Deserialize)]
struct NativePackage {
    name: String,
    #[serde(default)]
    summary: String,
    #[serde(default)]
    version: String,
}

fn json_to_py(py: Python<'_>, value: &Value) -> PyResult<Py<PyAny>> {
    crate::shared::json_to_py(py, value)
}

fn package_from_value(value: &Value) -> Option<NativePackage> {
    let item = value.as_object()?;
    let name = item
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if name.is_empty() {
        return None;
    }
    let summary = item
        .get("summary")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let version = item
        .get("version")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    Some(NativePackage {
        name,
        summary,
        version,
    })
}

fn load_native_packages(path: &str, excluded: &std::collections::HashSet<String>) -> Result<Vec<NativePackage>, String> {
    let text = fs::read_to_string(path).map_err(|error| error.to_string())?;
    let value: Value = serde_json::from_str(&text).map_err(|error| error.to_string())?;
    let rows = match &value {
        Value::Object(object) => {
            if let Some(schema) = object.get("schema").and_then(Value::as_u64) {
                if schema != NATIVE_CACHE_SCHEMA as u64 {
                    return Err("Unsupported native package snapshot schema".into());
                }
            }
            object
                .get("packages")
                .and_then(Value::as_array)
                .ok_or("Native package snapshot must contain packages")?
        }
        Value::Array(rows) => rows,
        _ => return Err("Native package snapshot must be an object or array".into()),
    };
    let mut packages: Vec<NativePackage> = Vec::with_capacity(rows.len());
    let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
    for row in rows {
        let Some(package) = package_from_value(row) else {
            continue;
        };
        let key = package.name.to_lowercase();
        if excluded.contains(&key) || !seen.insert(key) {
            continue;
        }
        packages.push(package);
    }
    if packages.is_empty() {
        return Err("No usable native packages".into());
    }
    packages.sort_by(|left, right| left.name.to_lowercase().cmp(&right.name.to_lowercase()));
    Ok(packages)
}

fn score_package(package: &NativePackage, query: &str) -> i64 {
    let name = package.name.to_lowercase();
    let summary = package.summary.to_lowercase();
    let mut score = 0i64;
    if name == query {
        score += 100;
    } else if name.starts_with(query) {
        score += 80;
    } else if name.contains(query) {
        score += 60;
    }
    if summary.contains(query) {
        score += 30;
    }
    if score > 0 && package.name.chars().count() < 20 {
        score += 5;
    }
    score
}

fn native_entry_value(package: &NativePackage) -> Value {
    let name = &package.name;
    let id = format!("native:{name}");
    let summary = &package.summary;
    serde_json::json!({
        "id": id,
        "appstream_id": id,
        "repo_app_id": id,
        "registry_name": name,
        "name": name,
        "appstream_canonical_name": name,
        "description": summary,
        "description_tag": "",
        "description_localized": false,
        "long_description": "",
        "long_description_blocks": [],
        "long_description_locale": "",
        "long_description_tag": "",
        "long_description_format": "appstream",
        "screenshots": [],
        "homepage_url": "",
        "donate": "",
        "donate_url": "",
        "license": "",
        "developer": "",
        "icon": "application-x-executable",
        "category": "",
        "type": "native",
        "package-name": [name],
        "repo": "",
        "revert": "yes",
        "reboot": "no",
        "is_script": true,
        "is_repo_entry": true,
        "is_appstream_entry": true,
        "is_subcategory": false,
        "appstream_launchable": "",
        "appstream_source": "native",
        "appstream_origin": "",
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
        "appstream_version": package.version,
        "review_rating": Value::Null,
        "review_count": Value::Null,
        "is_new": false,
        "is_verified": false,
        "native_distro_badge": "",
        "appstream_badge": "",
        "has_app_page": false,
        "path": format!("appstream://native/{id}"),
        "native_package_only": true,
    })
}

#[pyclass]
pub(crate) struct NativeCatalog {
    packages: Vec<NativePackage>,
}

#[pymethods]
impl NativeCatalog {
    #[new]
    #[pyo3(signature = (path, excluded=Vec::new()))]
    fn new(py: Python<'_>, path: &str, excluded: Vec<String>) -> PyResult<Self> {
        let path = path.to_string();
        let excluded: std::collections::HashSet<String> = excluded
            .into_iter()
            .map(|value| value.trim().to_lowercase())
            .filter(|value| !value.is_empty())
            .collect();
        let packages = py
            .allow_threads(move || load_native_packages(&path, &excluded))
            .map_err(pyo3::exceptions::PyValueError::new_err)?;
        Ok(Self { packages })
    }

    fn __len__(&self) -> usize {
        self.packages.len()
    }

    fn browse(&self, py: Python<'_>, offset: usize, limit: usize) -> PyResult<Vec<Py<PyAny>>> {
        let start = offset.min(self.packages.len());
        let end = start.saturating_add(limit).min(self.packages.len());
        let mut out = Vec::with_capacity(end.saturating_sub(start));
        for package in &self.packages[start..end] {
            out.push(json_to_py(py, &native_entry_value(package))?);
        }
        Ok(out)
    }

    #[pyo3(signature = (query, limit=100))]
    fn search(&self, py: Python<'_>, query: &str, limit: usize) -> PyResult<Vec<(Py<PyAny>, i64)>> {
        let query = query.trim().to_lowercase();
        if query.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        let mut matches: Vec<(&NativePackage, i64)> = self
            .packages
            .iter()
            .filter_map(|package| {
                let score = score_package(package, &query);
                (score > 0).then_some((package, score))
            })
            .collect();
        matches.sort_by(|(left, left_score), (right, right_score)| {
            right_score
                .cmp(left_score)
                .then_with(|| left.name.to_lowercase().cmp(&right.name.to_lowercase()))
        });
        matches.truncate(limit);
        let mut out = Vec::with_capacity(matches.len());
        for (package, score) in matches {
            out.push((json_to_py(py, &native_entry_value(package))?, score));
        }
        Ok(out)
    }

    #[pyo3(signature = (query, limit=100))]
    fn search_fuzzy(&self, py: Python<'_>, query: &str, limit: usize) -> PyResult<Vec<(Py<PyAny>, i64)>> {
        let Some(tokens) = crate::fuzzy::prepare(query) else {
            return Ok(Vec::new());
        };
        if limit == 0 {
            return Ok(Vec::new());
        }
        let mut matches: Vec<(&NativePackage, i64)> = self
            .packages
            .iter()
            .filter_map(|package| {
                let mut score = crate::fuzzy::score_identity(
                    &tokens,
                    &[(&package.name, 100)],
                    &package.summary,
                );
                if score > 0 && package.name.chars().count() < 20 {
                    score += 5;
                }
                (score > 0).then_some((package, score))
            })
            .collect();
        matches.sort_by(|(left, left_score), (right, right_score)| {
            right_score
                .cmp(left_score)
                .then_with(|| left.name.to_lowercase().cmp(&right.name.to_lowercase()))
        });
        matches.truncate(limit);
        let mut out = Vec::with_capacity(matches.len());
        for (package, score) in matches {
            out.push((json_to_py(py, &native_entry_value(package))?, score));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write_snapshot(directory: &std::path::Path, rows: Value) -> std::path::PathBuf {
        let path = directory.join("packages.json");
        fs::write(&path, rows.to_string()).unwrap();
        path
    }

    #[test]
    fn loads_dedupes_and_filters_excluded_packages() {
        let directory = std::env::temp_dir().join(format!("lt-native-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&directory);
        let path = write_snapshot(
            &directory,
            serde_json::json!({
                "schema": 1,
                "packages": [
                    {"name": "ripgrep", "summary": "Search tool", "version": "14"},
                    {"name": "gimp", "summary": "Image editor", "version": "3"},
                    {"name": "ripgrep", "summary": "Duplicate", "version": "14"},
                    {"name": "  ", "summary": "Invalid"}
                ]
            }),
        );
        let excluded: std::collections::HashSet<String> =
            ["gimp".to_string()].into_iter().collect();
        let packages = load_native_packages(path.to_str().unwrap(), &excluded).unwrap();
        assert_eq!(packages.len(), 1);
        assert_eq!(packages[0].name, "ripgrep");
        let _ = fs::remove_dir_all(&directory);
    }

    #[test]
    fn entry_shape_is_installable_native_package() {
        let entry = native_entry_value(&NativePackage {
            name: "ripgrep".into(),
            summary: "Search tool".into(),
            version: "14".into(),
        });
        assert_eq!(entry.get("appstream_source").and_then(Value::as_str), Some("native"));
        assert_eq!(entry.get("type").and_then(Value::as_str), Some("native"));
        assert_eq!(entry.get("native_package_only").and_then(Value::as_bool), Some(true));
        assert_eq!(entry.get("has_app_page").and_then(Value::as_bool), Some(false));
        assert_eq!(
            entry.get("package-name").and_then(Value::as_array).and_then(|rows| rows.first()).and_then(Value::as_str),
            Some("ripgrep")
        );
    }
}
