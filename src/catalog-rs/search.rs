use pyo3::prelude::*;

#[derive(Clone, Debug)]
struct SearchRow {
    name: String,
    description: String,
    developer: String,
    aliases: Vec<String>,
    packages: Vec<String>,
    is_new: bool,
    is_official: bool,
}

#[pyclass]
pub(crate) struct SearchIndex {
    rows: Vec<SearchRow>,
}

#[pyfunction]
pub(crate) fn build_search_index(
    rows: Vec<(String, String, String, Vec<String>, Vec<String>, bool, bool)>,
) -> SearchIndex {
    SearchIndex {
        rows: rows.into_iter().map(|(name, description, developer, aliases, packages, is_new, is_official)| SearchRow {
            name, description, developer, aliases, packages, is_new, is_official,
        }).collect(),
    }
}

#[pyfunction]
pub(crate) fn search_index(
    index: PyRef<'_, SearchIndex>,
    query: &str,
    translated_new: &str,
    translated_official: &str,
) -> Vec<(usize, i64)> {
    let mut out = Vec::new();

    for (row_index, row) in index.rows.iter().enumerate() {
        let mut score = 0i64;

        if (query == "new" || query == translated_new) && row.is_new {
            score += 90;
        }
        if (query == "official" || query == translated_official) && row.is_official {
            score += 90;
        }

        if query == row.name {
            score += 100;
        } else if row.name.starts_with(query) {
            score += 80;
        } else if row.name.contains(query) {
            score += 60;
        }

        if row.aliases.iter().any(|alias| alias.contains(query)) {
            score += 60;
        }

        if row.packages.iter().any(|package| package == query) {
            score += 90;
        } else if row.packages.iter().any(|package| package.starts_with(query)) {
            score += 70;
        } else if row.packages.iter().any(|package| package.contains(query)) {
            score += 50;
        }

        if query == row.developer {
            score += 55;
        } else if row.developer.starts_with(query) {
            score += 45;
        } else if row.developer.contains(query) {
            score += 40;
        }

        if row.description.contains(query) {
            score += 30;
        }

        // Python len() counts Unicode code points, matching Rust chars().count().
        if score > 0 && row.name.chars().count() < 20 {
            score += 5;
        }

        if score > 0 {
            out.push((row_index, score));
        }
    }

    out
}

/// Typo-tolerant fallback used only when ``search_index`` returned nothing.
#[pyfunction]
pub(crate) fn search_index_fuzzy(
    index: PyRef<'_, SearchIndex>,
    query: &str,
    translated_new: &str,
    translated_official: &str,
) -> Vec<(usize, i64)> {
    let Some(tokens) = crate::fuzzy::prepare(query) else {
        return Vec::new();
    };
    let new_match = crate::fuzzy::score_field(&tokens, "new", 100) > 0
        || crate::fuzzy::score_field(&tokens, translated_new, 100) > 0;
    let official_match = crate::fuzzy::score_field(&tokens, "official", 100) > 0
        || crate::fuzzy::score_field(&tokens, translated_official, 100) > 0;

    let mut out = Vec::new();
    for (row_index, row) in index.rows.iter().enumerate() {
        let mut score = 0i64;
        if new_match && row.is_new {
            score += 90;
        }
        if official_match && row.is_official {
            score += 90;
        }

        let alias_score = row
            .aliases
            .iter()
            .map(|alias| crate::fuzzy::score_field_lower(&tokens, alias, 60))
            .max()
            .unwrap_or(0);
        let package_score = row
            .packages
            .iter()
            .map(|package| crate::fuzzy::score_field_lower(&tokens, package, 90))
            .max()
            .unwrap_or(0);
        let identity_score = crate::fuzzy::score_field_lower(&tokens, &row.name, 100)
            .max(crate::fuzzy::score_field_lower(&tokens, &row.developer, 55))
            .max(alias_score)
            .max(package_score);
        if identity_score > 0 {
            score += identity_score;
        } else {
            score += crate::fuzzy::score_field_lower(&tokens, &row.description, 30);
        }

        if score > 0 && row.name.chars().count() < 20 {
            score += 5;
        }
        if score > 0 {
            out.push((row_index, score));
        }
    }
    out
}
