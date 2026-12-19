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

    def _validate(path):
        try:
            from .gtk_common import GdkPixbuf
            # Header-only probing is enough to reject unsupported/corrupt
            # formats here. Fully decoding the pixbuf made the first Nix card
            # pay a 40-70 ms SVG/PNG rasterization on the GTK thread even
            # though the native card loader decodes the icon itself.
            if GdkPixbuf.Pixbuf.get_file_info(path) is None:
                return False
            return os.path.getsize(path) > 0
        except Exception:
            return False

    icon_path = get_app_resource_path('icons', icon_name)
    if os.path.exists(icon_path) and _validate(icon_path):
        result = icon_path
    else:
        base_name = os.path.splitext(icon_name)[0]
        result = None
        for ext in ('.png', '.svg'):
            alt_name = base_name + ext
            alt_path = get_app_resource_path('icons', alt_name)
            if os.path.exists(alt_path) and _validate(alt_path):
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