//! Typo-tolerant scoring used by the search fallbacks.
//!
//! Direct (exact/substring) search remains authoritative. This module only runs
//! when a direct search produced no results, so matching can stay conservative:
//! every query token must match the same field, short tokens never take part in
//! approximate matches, and the allowed edit distance grows with token length.

pub(crate) const MIN_QUERY_CHARS: usize = 3;

fn tokenize(value: &str) -> Vec<&str> {
    value
        .split(|character: char| !character.is_alphanumeric())
        .filter(|token| !token.is_empty())
        .collect()
}

fn max_distance(left: usize, right: usize) -> usize {
    match left.max(right) {
        0..=3 => 0,
        4..=6 => 1,
        7..=10 => 2,
        _ => 3,
    }
}

/// Optimal-string-alignment distance (Levenshtein plus adjacent transpositions).
fn osa_distance(left: &str, right: &str) -> usize {
    let left: Vec<char> = left.chars().collect();
    let right: Vec<char> = right.chars().collect();
    if left == right {
        return 0;
    }
    if left.is_empty() {
        return right.len();
    }
    if right.is_empty() {
        return left.len();
    }

    let width = right.len();
    let mut before_previous = vec![0usize; width + 1];
    let mut previous: Vec<usize> = (0..=width).collect();
    for (row, left_char) in left.iter().enumerate() {
        let mut current = vec![0usize; width + 1];
        current[0] = row + 1;
        for (column, right_char) in right.iter().enumerate() {
            let cost = usize::from(left_char != right_char);
            let mut value = (current[column] + 1)
                .min(previous[column + 1] + 1)
                .min(previous[column] + cost);
            if row > 0 && column > 0 && left_char == &right[column - 1] && &left[row - 1] == right_char {
                value = value.min(before_previous[column - 1] + 1);
            }
            current[column + 1] = value;
        }
        before_previous = std::mem::replace(&mut previous, current);
    }
    previous[width]
}

fn token_score(token: &str, candidate: &str, weight: i64) -> i64 {
    if token == candidate {
        return weight;
    }
    if candidate.starts_with(token) {
        return weight * 9 / 10;
    }
    if candidate.contains(token) {
        return weight * 4 / 5;
    }

    let token_len = token.chars().count();
    let candidate_len = candidate.chars().count();
    if token_len < MIN_QUERY_CHARS || candidate_len == 0 {
        return 0;
    }
    let allowed = max_distance(token_len, candidate_len);
    if allowed == 0 || token_len.abs_diff(candidate_len) > allowed {
        return 0;
    }
    let distance = osa_distance(token, candidate);
    if distance > allowed {
        return 0;
    }
    let longest = token_len.max(candidate_len);
    let similarity = 1.0 - distance as f64 / longest as f64;
    if similarity < 0.6 {
        return 0;
    }
    (weight as f64 * similarity * 0.8).round() as i64
}

fn score_prepared(tokens: &[String], value: &str, weight: i64) -> i64 {
    if value.is_empty() || tokens.is_empty() {
        return 0;
    }
    let candidates = tokenize(value);
    if candidates.is_empty() {
        return 0;
    }

    let value_len = value.chars().count();
    let mut total = 0i64;
    for token in tokens {
        let mut best = 0i64;
        for candidate in &candidates {
            best = best.max(token_score(token, candidate, weight));
        }
        // Compare against the complete field too, so a query typed without
        // separators ("obsstudio") still finds "OBS Studio". Long descriptions
        // are skipped: their own token list is enough and the full comparison
        // would be needlessly expensive.
        if value_len <= 80 {
            best = best.max(token_score(token, value, weight));
        }
        if best == 0 {
            return 0;
        }
        total += best;
    }
    total / tokens.len() as i64
}

/// Score one lowercased field, applying the whole query to it.
pub(crate) fn score_field_lower(tokens: &[String], value: &str, weight: i64) -> i64 {
    score_prepared(tokens, value, weight)
}

/// Score one field, lowering its text first.
pub(crate) fn score_field(tokens: &[String], value: &str, weight: i64) -> i64 {
    if value.is_empty() {
        return 0;
    }
    score_prepared(tokens, &value.to_lowercase(), weight)
}

/// Score the best identity field, using the description only when nothing in
/// the identity matched. This keeps a repeated app name in a description from
/// outranking the application itself.
pub(crate) fn score_identity(
    tokens: &[String],
    identity: &[(&str, i64)],
    description: &str,
) -> i64 {
    let best = identity
        .iter()
        .map(|(value, weight)| score_field(tokens, value, *weight))
        .max()
        .unwrap_or(0);
    if best > 0 {
        best
    } else {
        score_field(tokens, description, 30)
    }
}

/// Prepare a query for fuzzy matching, returning ``None`` when it is too short.
pub(crate) fn prepare(query: &str) -> Option<Vec<String>> {
    let lowered = query.trim().to_lowercase();
    if lowered.chars().count() < MIN_QUERY_CHARS {
        return None;
    }
    let tokens: Vec<String> = tokenize(&lowered)
        .into_iter()
        .map(str::to_string)
        .collect();
    if tokens.is_empty() {
        None
    } else {
        Some(tokens)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn prepared(query: &str) -> Vec<String> {
        prepare(query).expect("query should be fuzzy-eligible")
    }

    #[test]
    fn rejects_short_queries() {
        assert!(prepare("ab").is_none());
        assert!(prepare("  ").is_none());
    }

    #[test]
    fn matches_typos_and_transpositions() {
        let query = prepared("kriat");
        assert!(score_field(&query, "krita", 100) > 0);

        let query = prepared("studoi");
        assert!(score_field(&query, "studio", 100) > 0);
    }

    #[test]
    fn matches_multi_token_names() {
        let query = prepared("obs studoi");
        assert!(score_field(&query, "OBS Studio", 100) >= 70);
    }

    #[test]
    fn matches_names_without_separators() {
        let query = prepared("obsstudio");
        assert!(score_field(&query, "OBS Studio", 100) > 0);
    }

    #[test]
    fn requires_every_token() {
        let query = prepared("gimp plugin");
        assert_eq!(score_field(&query, "GIMP", 100), 0);
    }

    #[test]
    fn ignores_unrelated_text() {
        let query = prepared("gimp");
        assert_eq!(score_field(&query, "firefox", 100), 0);
    }

    #[test]
    fn skips_candidates_outside_the_length_window() {
        let query = prepared("nonexistenttxz");
        assert_eq!(score_field(&query, "firefox", 30), 0);
        assert_eq!(score_field(&query, "tiny", 100), 0);
    }
}
