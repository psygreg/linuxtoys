#!/usr/bin/env python3
"""Latest stable release lookup for repository-list (git-release) apps.

``pkg_fromrelease`` in ``p3/libs/packages.bash`` installs an asset from a
forge release and ``latest_release_version`` re-checks that release from the
system updater. Both used to read only the forge REST API, so an exhausted
unauthenticated GitHub API quota (60 requests/hour/IP) or a network that
blocks ``api.github.com`` made a healthy release look unavailable.

This module keeps the REST API as the primary source and, for GitHub only,
falls back to the public ``/releases/latest`` redirect and the
``/releases/expanded_assets/<tag>`` page, matching the fallback used by
``install.sh`` and ``appimage_catalog.py``. Selecting and verifying the
downloaded asset remains the caller's job.
"""

from __future__ import annotations

import html
import json
import re
import subprocess
import sys
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

_API_ACCEPT = "application/json"
_WEB_ACCEPT = "text/html"
_USER_AGENT = "LinuxToys Release Resolver"
_WEB_TIMEOUT = 20
_MAX_PAGE_BYTES = 8 * 1024 * 1024
_GITHUB_NAME = re.compile(r"[A-Za-z0-9_.-]+")


class ReleaseLookupError(ValueError):
    """The latest stable release could not be resolved."""


class RepositoryURLError(ReleaseLookupError):
    """The repository URL is not a supported HTTPS forge project."""


def parse_repository(repository: str) -> tuple[str, list[str]]:
    """Validate a release repository URL and return ``(host, path parts)``.

    The accepted shape matches the shell contract that has always guarded
    ``pkg_fromrelease``: HTTPS only, no credentials, port, query or fragment,
    and a supported forge. GitHub and Codeberg releases live at
    ``<owner>/<repo>``; GitLab projects may be nested.
    """
    try:
        parsed = urlsplit(repository)
        port = parsed.port
    except ValueError as error:
        raise RepositoryURLError(f"Invalid repository URL: {repository}") from error
    if (
        parsed.scheme != "https"
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or port
    ):
        raise RepositoryURLError(
            "Repository URL must be a plain HTTPS GitHub, Codeberg, or GitLab project URL"
        )

    host = (parsed.hostname or "").lower()
    path = unquote(parsed.path).strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/") if path else []
    if any(not part or part in (".", "..") for part in parts):
        raise RepositoryURLError("Invalid repository name")

    if host in ("github.com", "codeberg.org"):
        if len(parts) != 2:
            raise RepositoryURLError(f"Expected https://{host}/OWNER/REPO")
        if host == "github.com" and not all(_GITHUB_NAME.fullmatch(part) for part in parts):
            # The web fallback interpolates these names into github.com URLs;
            # GitHub itself only allows this character set.
            raise RepositoryURLError("Invalid GitHub repository name")
        return host, parts

    if host == "gitlab.com":
        if len(parts) < 2:
            raise RepositoryURLError("Expected https://gitlab.com/NAMESPACE/PROJECT")
        return host, parts

    raise RepositoryURLError("Expected a github.com, codeberg.org, or gitlab.com repository URL")


def repository_api_url(host: str, parts: list[str]) -> str:
    """Return the latest-release REST endpoint for one parsed repository."""
    if host == "github.com":
        base = "https://api.github.com"
    elif host == "codeberg.org":
        base = "https://codeberg.org/api/v1"
    else:
        project = quote("/".join(parts), safe="")
        return f"https://gitlab.com/api/v4/projects/{project}/releases/permalink/latest"
    return f"{base}/repos/{quote(parts[0], safe='')}/{quote(parts[1], safe='')}/releases/latest"


def _api_release(api_url: str) -> Any:
    """Fetch and decode one forge API response through curl.

    curl already carries the proxy, TLS and CA setup of the host and is used by
    the rest of the installer, so the API leg keeps that behavior.
    """
    try:
        response = subprocess.run(
            [
                "curl",
                "-fsSL",
                "--retry",
                "3",
                "--connect-timeout",
                "15",
                "--max-time",
                "60",
                "-H",
                f"Accept: {_API_ACCEPT}",
                "--",
                api_url,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except OSError as error:
        raise ReleaseLookupError(f"could not run curl ({error})") from error
    except subprocess.CalledProcessError as error:
        detail = " ".join((error.stderr or "").split())
        if detail:
            detail = f": {detail}"
        raise ReleaseLookupError(
            f"API request failed (curl exit status {error.returncode}){detail}"
        ) from error
    try:
        return json.loads(response.stdout)
    except ValueError as error:
        raise ReleaseLookupError("API response is not valid JSON") from error


def normalize_release(
    host: str, release: Any, *, require_assets: bool = True
) -> dict[str, Any]:
    """Validate one API release and normalize GitLab's asset links."""
    if not isinstance(release, dict):
        raise ReleaseLookupError("Release API returned invalid data")

    if host != "gitlab.com":
        if release.get("draft") or release.get("prerelease"):
            raise ReleaseLookupError("Latest release is not a stable published release")
        if require_assets and not isinstance(release.get("assets"), list):
            raise ReleaseLookupError("Release API returned no asset list")
        return release

    if not require_assets:
        return release

    gitlab_assets = release.get("assets", {})
    links = gitlab_assets.get("links", []) if isinstance(gitlab_assets, dict) else []
    if not isinstance(links, list):
        raise ReleaseLookupError("Release API returned no asset list")

    assets = []
    for link in links:
        if not isinstance(link, dict):
            continue
        name = link.get("name", "")
        url = link.get("direct_asset_url") or link.get("url", "")
        if isinstance(name, str) and isinstance(url, str):
            assets.append({"name": name, "browser_download_url": url})

    normalized = dict(release)
    normalized["assets"] = assets
    return normalized


def _http_failure_text(url: str, error: Exception) -> str:
    """One actionable sentence for a failed release-page request."""
    host = urlsplit(url).hostname or "the remote server"
    status = getattr(error, "code", None)
    if isinstance(status, int):
        if status == 404:
            return f"{host} returned HTTP 404 for {url} (release or repository not found)"
        if status == 403:
            return f"{host} returned HTTP 403 for {url} (access refused or rate limited)"
        return f"{host} returned HTTP {status} for {url}"
    if isinstance(error, TimeoutError):
        return f"Timed out fetching {url}"
    return f"Could not fetch {url}: {error}"


def _get_web_text(url: str) -> tuple[str, str]:
    """Fetch one GitHub HTML page without touching the rate-limited API."""
    request = Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": _WEB_ACCEPT},
    )
    try:
        with urlopen(request, timeout=_WEB_TIMEOUT) as response:
            data = response.read(_MAX_PAGE_BYTES + 1)
            final_url = response.geturl()
    except Exception as error:
        raise ReleaseLookupError(_http_failure_text(url, error)) from error
    if len(data) > _MAX_PAGE_BYTES:
        raise ReleaseLookupError(f"Release page exceeds the 8 MiB size limit ({url})")
    return data.decode("utf-8", "replace"), final_url


def github_release_from_web(
    owner: str, repo: str, *, require_assets: bool = True
) -> dict[str, Any]:
    """Resolve a GitHub release from its public pages, not the REST API.

    ``/releases/latest`` redirects to the stable tag and
    ``/releases/expanded_assets/<tag>`` lists that release's assets. The
    returned shape matches the REST API's fields consumed by callers:
    ``tag_name`` plus ``assets`` entries with ``name`` and
    ``browser_download_url``.
    """
    if not (_GITHUB_NAME.fullmatch(owner) and _GITHUB_NAME.fullmatch(repo)):
        raise ReleaseLookupError("Invalid GitHub repository name")

    base = f"https://github.com/{owner}/{repo}"
    _page, final_url = _get_web_text(f"{base}/releases/latest")
    parsed = urlsplit(final_url)
    marker = "/releases/tag/"
    if marker not in parsed.path:
        raise ReleaseLookupError(f"GitHub did not redirect to a release tag ({final_url})")
    tag_path = parsed.path.split(marker, 1)[1]
    tag = unquote(tag_path).strip("/")
    if not tag:
        raise ReleaseLookupError("GitHub release page has no tag name")

    project = [unquote(part) for part in parsed.path.split(marker, 1)[0].split("/") if part]
    if len(project) != 2 or not all(_GITHUB_NAME.fullmatch(part) for part in project):
        raise ReleaseLookupError(f"GitHub returned an unexpected project path ({final_url})")

    release: dict[str, Any] = {"tag_name": tag, "body": "", "assets": []}
    if not require_assets:
        return release

    assets_path = parsed.path.split(marker, 1)[0] + "/releases/expanded_assets/" + tag_path
    assets_url = urlunsplit((parsed.scheme, parsed.netloc, assets_path, "", ""))
    page, _assets_final = _get_web_text(assets_url)

    assets = []
    seen = set()
    for match in re.finditer(r'href="([^"]+)"', page):
        href = html.unescape(match.group(1))
        if "/releases/download/" not in href:
            continue
        url = urljoin("https://github.com/", href)
        asset_url = urlsplit(url)
        if asset_url.scheme != "https" or (asset_url.hostname or "").lower() != "github.com":
            continue
        parts = [unquote(part) for part in asset_url.path.split("/") if part]
        # GitHub owner/repo names are case-insensitive, and asset links use the
        # repository's canonical spelling even when another case was requested.
        if [part.lower() for part in parts[:2]] != [owner.lower(), repo.lower()]:
            continue
        if parts[2:4] != ["releases", "download"] or parts[4:5] != [tag]:
            continue
        name = "/".join(parts[5:]).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        assets.append({"name": name, "browser_download_url": url})
    if not assets:
        raise ReleaseLookupError(f"GitHub release page for {tag} lists no downloadable assets")
    release["assets"] = assets
    return release


def latest_release(repository: str, *, require_assets: bool = True) -> dict[str, Any]:
    """Return the latest stable release for a supported repository URL.

    The REST API is tried first. On GitHub, any API failure falls back to the
    public release pages so a rate-limited API does not hide a healthy
    release; other forges keep surfacing their API error because they have no
    equivalent fallback here.
    """
    host, parts = parse_repository(repository)
    api_url = repository_api_url(host, parts)
    try:
        release = normalize_release(
            host, _api_release(api_url), require_assets=require_assets
        )
    except ReleaseLookupError as api_error:
        if host != "github.com":
            raise ReleaseLookupError(
                f"Failed to fetch latest release from {repository}: {api_error}"
            ) from api_error
        try:
            release = github_release_from_web(
                parts[0], parts[1], require_assets=require_assets
            )
        except ReleaseLookupError as web_error:
            raise ReleaseLookupError(
                f"Failed to fetch latest release from {repository}: "
                f"{api_error} | release page: {web_error}"
            ) from web_error

    version = release.get("tag_name")
    if not isinstance(version, str) or not version:
        raise ReleaseLookupError(f"Latest release for {repository} has no tag name")
    return release


def latest_release_version(repository: str) -> str:
    """Return only the latest stable tag, for update checks."""
    return str(latest_release(repository, require_assets=False)["tag_name"])


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point: print the tag, or the whole release as JSON."""
    args = list(sys.argv[1:] if argv is None else argv)
    json_output = False
    if args and args[0] == "--json":
        json_output = True
        args = args[1:]
    if len(args) != 1:
        print("Usage: release_lookup.py [--json] REPOSITORY_URL", file=sys.stderr)
        return 2

    try:
        release = latest_release(args[0], require_assets=json_output)
    except RepositoryURLError as error:
        print(str(error), file=sys.stderr)
        return 2
    except ReleaseLookupError as error:
        print(str(error), file=sys.stderr)
        return 1

    if json_output:
        print(json.dumps(release))
    else:
        print(release["tag_name"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
