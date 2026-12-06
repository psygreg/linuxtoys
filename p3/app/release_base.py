"""Release baseline for live-catalog API compatibility.

``p3/update_version.py`` records the master commit the release was built on
*before* it bumps the version. The installed application compares that
baseline with the current master libraries when the script cache updates, so
scripts/listings that use library functions added or changed after the release
stay hidden until the application is updated.

An empty value disables the compatibility filter (older builds and development
checkouts that were never produced by the release helper).
"""

RELEASE_BASE_COMMIT = "40415660a04106109b761a5798463439517bc3e4"
