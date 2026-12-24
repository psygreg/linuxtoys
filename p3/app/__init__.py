import os

# Global path resolver for the app
def get_app_resource_path(*path_parts):
    """
    Get the absolute path to an app resource (icons, etc.)
    
    Args:
        *path_parts: Path components relative to the app directory
    
    Returns:
        str: Absolute path to the resource
    """
    app_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(app_dir, *path_parts)

_icon_path_cache = {}
_icon_format_names = None


def _supported_icon_formats():
    """GdkPixbuf formats available on this host, cached once per process."""
    global _icon_format_names
    if _icon_format_names is None:
        try:
            from .gtk_common import GdkPixbuf
            _icon_format_names = {
                str(fmt.get_name()).lower()
                for fmt in GdkPixbuf.Pixbuf.get_formats()
            }
        except Exception:
            _icon_format_names = set()
    return _icon_format_names


def _validate_icon_file(path):
    """Cheap header check for the formats used by bundled app icons.

    GdkPixbuf's ``get_file_info`` probes each file through the loader registry,
    which costs a few milliseconds per icon and was paid repeatedly during
    window construction and sidebar/card builds. The bundled icons are PNG,
    WebP or SVG, so a magic-byte sniff plus the cached loader format list is
    equivalent for them; unknown extensions still use the full file-info probe.
    """
    try:
        if os.path.getsize(path) <= 0:
            return False
        with open(path, "rb") as handle:
            head = handle.read(2048)
        formats = _supported_icon_formats()
        extension = os.path.splitext(path)[1].lower()
        if extension == ".png":
            return "png" in formats and head[:8] == b"\x89PNG\r\n\x1a\n"
        if extension == ".webp":
            return (
                "webp" in formats
                and head[:4] == b"RIFF"
                and head[8:12] == b"WEBP"
            )
        if extension in (".jpg", ".jpeg"):
            return "jpeg" in formats and head[:3] == b"\xff\xd8\xff"
        if extension == ".svg":
            return "svg" in formats and b"<svg" in head.lower()
        from .gtk_common import GdkPixbuf
        return GdkPixbuf.Pixbuf.get_file_info(path) is not None
    except Exception:
        return False


def get_icon_path(icon_name):
    """
    Get the absolute path to an icon file.
    Tries the requested file, then falls back to .png if .svg fails to render.

    Results are memoized per name: probing the image header uses GdkPixbuf's
    format detection, and repeating it for every list/card row is unnecessary.

    Args:
        icon_name: Name of the icon file (e.g., 'app-icon.png')

    Returns:
        str: Absolute path to the icon, or None if not found or not renderable
    """
    try:
        return _icon_path_cache[icon_name]
    except KeyError:
        pass

    icon_path = get_app_resource_path('icons', icon_name)
    if os.path.exists(icon_path) and _validate_icon_file(icon_path):
        result = icon_path
    else:
        base_name = os.path.splitext(icon_name)[0]
        result = None
        for ext in ('.png', '.svg'):
            alt_name = base_name + ext
            alt_path = get_app_resource_path('icons', alt_name)
            if os.path.exists(alt_path) and _validate_icon_file(alt_path):
                result = alt_path
                break

    _icon_path_cache[icon_name] = result
    return result

def __getattr__(name: str):
    """Lazily expose the skills fetcher without importing it at startup."""
    if name == "skills_fetcher":
        import importlib
        try:
            module = importlib.import_module(f"{__name__}.skills_fetcher")
        except ImportError:
            module = None
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Make these functions available at package level
__all__ = ['get_app_resource_path', 'get_icon_path']