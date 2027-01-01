#![recursion_limit = "256"]

use pyo3::prelude::*;

mod repo;
mod appstream;
mod fuzzy;
mod shared;
mod popularity;
mod featured;
mod search;
mod scripts;
mod snap_ratings;
mod aur;
mod native;
mod nix;
mod nix_services;

#[pymodule]
fn _catalog_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(repo::file_signature, m)?)?;
    m.add_function(wrap_pyfunction!(repo::repo_app_id, m)?)?;
    m.add_function(wrap_pyfunction!(repo::normalize_git_repo_url, m)?)?;
    m.add_function(wrap_pyfunction!(repo::git_asset_architectures, m)?)?;
    m.add_function(wrap_pyfunction!(repo::normalize_appstream_overlay_id, m)?)?;
    m.add_function(wrap_pyfunction!(repo::scan_repo_tree, m)?)?;
    m.add_function(wrap_pyfunction!(repo::load_json_entries, m)?)?;
    m.add_function(wrap_pyfunction!(repo::prefilter_repo_entries, m)?)?;
    m.add_function(wrap_pyfunction!(repo::build_repo_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(appstream::load_appstream_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(appstream::build_appstream_catalog_index, m)?)?;
    m.add_function(wrap_pyfunction!(appstream::load_appstream_runtime_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(appstream::source_metadata_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(appstream::validate_homebrew_payload, m)?)?;
    m.add_class::<appstream::AppStreamGeneration>()?;
    m.add_class::<appstream::AppStreamCatalog>()?;
    m.add_function(wrap_pyfunction!(popularity::review_subscores, m)?)?;
    m.add_function(wrap_pyfunction!(popularity::featured_weighted_sample, m)?)?;
    m.add_function(wrap_pyfunction!(popularity::session_random_score, m)?)?;
    m.add_function(wrap_pyfunction!(popularity::score_for_item, m)?)?;
    m.add_function(wrap_pyfunction!(featured::featured_large_count, m)?)?;
    m.add_function(wrap_pyfunction!(featured::featured_big_count, m)?)?;
    m.add_function(wrap_pyfunction!(featured::featured_layout_plan, m)?)?;
    m.add_function(wrap_pyfunction!(featured::featured_big_layout_plan, m)?)?;
    m.add_function(wrap_pyfunction!(featured::app_page_featured_rank, m)?)?;
    m.add_function(wrap_pyfunction!(search::build_search_index, m)?)?;
    m.add_function(wrap_pyfunction!(search::search_index, m)?)?;
    m.add_function(wrap_pyfunction!(search::search_index_fuzzy, m)?)?;
    m.add_function(wrap_pyfunction!(scripts::build_script_tree_index, m)?)?;
    m.add_function(wrap_pyfunction!(snap_ratings::snap_bulk_ratings, m)?)?;
    m.add_function(wrap_pyfunction!(snap_ratings::snap_user_vote, m)?)?;
    m.add_function(wrap_pyfunction!(snap_ratings::submit_snap_vote, m)?)?;
    m.add_function(wrap_pyfunction!(aur::aur_cache_is_fresh, m)?)?;
    m.add_function(wrap_pyfunction!(aur::refresh_aur_archive, m)?)?;
    m.add_function(wrap_pyfunction!(aur::load_aur_catalog, m)?)?;
    m.add_class::<aur::AurCatalog>()?;
    m.add_class::<native::NativeCatalog>()?;
    m.add_function(wrap_pyfunction!(nix::nix_snapshot_valid, m)?)?;
    m.add_class::<nix::NixCatalog>()?;
    m.add_class::<nix_services::NixServiceCatalog>()?;
    Ok(())
}
