"""Adapt cached AppStream components to LinuxToys repository-style entries."""

from __future__ import annotations

import os
import json
import re
import threading

from . import appstream_cache, fuzzy_search, repo_parser, homebrew_catalog, nix_catalog, nix_extensions, nix_metadata
from . import _catalog_rs as _catalog_rs
from .compat import get_system_compat_keys
from .lang_utils import detect_system_language


_CACHE_LOCK = threading.RLock()
_RUNTIME_CACHE = {}  # cache-key -> Rust AppStreamCatalog
_RUNTIME_INFLIGHT = {}  # cache-key -> threading.Event for the resolving owner
_RUNTIME_CACHE_GENERATION = 0
_RUNTIME_CATALOG_TOKEN = 0
_DERIVED_REFRESHING = set()
_NIX_RUNTIME_CACHE = {}  # (path, scopes, stat) -> Rust NixCatalog

# Persistent acceleration cache for the final LinuxToys-ready AppStream entries.
# catalog.json remains authoritative; this file is disposable and regenerated
# whenever any input represented by the runtime cache key changes.
RUNTIME_CACHE_SCHEMA = 54
RUNTIME_CACHE_PATH = appstream_cache.CACHE_DIR / "runtime-entries-rs.bin"

# Most recent inputs used to build the live runtime catalog. This is process-local
# only; it lets the AppStream refresh worker prewarm a newly published catalog
# before GTK is told to switch to it.
_LAST_LOAD_CONTEXT = None


def _enrich_nix_entries(entries):
    """Decorate materialized entries with cached Nix Software metadata.

    Nix-selected cards can live in any LinuxToys category (and in search and
    Featured results), not only in the standalone Nix category. Applying the
    cached index here keeps their icons, names and summaries consistent with
    the app pages and the Nix catalog, and normalizes their Action Registry
    identity even when the API index has no record for the attribute.
    """
    return [
        nix_metadata.enrich_index(info)
        if str(info.get("appstream_source") or "").strip() == "nix"
        else info
        for info in entries
    ]


# Developer-facing source preference filter. Flatpak wins by default when the
# same application exists in both catalogs. Add exceptions here by AppStream ID
# (preferred) or exact display name. Values may be a source string or an OS map.
#
# Examples:
#   "org.example.App": "native",
#   "Example App": {"fedora": "native", "arch": "native", "all": "flatpak"},
#
# Valid source values: "flatpak", "native" and "appimage".
APPSTREAM_SOURCE_PREFERENCE = {
    "default": "flatpak",
    "apps": {
        "org.kde.ghostwriter": {"all": "native"},
        "com.helix_editor.Helix": {"all": "native"},
        "org.gimp.GIMP": {"all": "flatpak"},
        "com.obsproject.Studio": {"all": "flatpak"},
        "org.wireshark.Wireshark": {"all": "appimage"}
    },
}

# Developer-facing category override for AppStream entries whose upstream
# categories resolve to the wrong LinuxToys destination. Match by AppStream ID;
# a trailing .desktop is ignored and matching is case-insensitive.
#
# Values are LinuxToys category paths (for example "utils", "game/emu", etc.).
# The destination must exist in the active scripts tree.
APPSTREAM_CATEGORY_OVERRIDE = {
    "com.valvesoftware.Steam": "game",
    "com.obsproject.Studio": "media",
    "com.dec05eba.gpu_screen_recorder": "media",
    "dev.qwery.AddWater": "theming",
    "com.mattjakeman.ExtensionManager": "theming",
    "io.github.swordpuffin.rewaita": "theming",
    "gnome-tweaks": "theming"
}

# Developer-facing exceptions for adult classification. Match by AppStream ID,
# Flatpak app ID, native package name or display name; a trailing .desktop is
# ignored and matching is case-insensitive. Leave both sets empty in releases.
# FORCE_OFF keeps entries with an adult rating/category (or false positives)
# visible as ordinary apps. FORCE_ON applies the adult classification and
# gating to entries that are targeted at adults without adult metadata.
# When an entry is present in both sets, FORCE_OFF wins.
#
# Examples:
#   APPSTREAM_ADULT_FORCE_OFF = {"org.example.RatedEighteenButSafe"}
#   APPSTREAM_ADULT_FORCE_ON = {"org.example.AdultsOnlyUtility"}
APPSTREAM_ADULT_FORCE_OFF = set()
APPSTREAM_ADULT_FORCE_ON = { "net.krafting.Lovaflow" }

# Developer-facing hard lock for applications that must use the system Flathub
# installation. Match by AppStream/Flatpak application ID; a trailing .desktop
# is ignored. The lock is applied only when a system-scope Flathub entry exists.
# When active, native and user-scope Flatpak alternatives are intentionally hidden.
SYSTEM_FLATPAK_ONLY = {
    "io.github.ilya_zlobintsev.LACT",
    "com.dec05eba.gpu_screen_recorder"
}

# Developer-facing denylist for AppStream applications that must not be offered
# through the generic AppStream installer. Use this when LinuxToys has (or needs)
# a dedicated installation procedure for an application. Match by AppStream ID,
# Flatpak application ID, or native package name. AppStream IDs ending in
# .desktop are normalized automatically. Matching is case-insensitive.
#
# Accepted shapes:
#   - a dict mapping system tags to id collections: each tag scopes its ids;
#   - a collection (tuple/list/set) of entries, where each entry is a plain
#     string (omitted on every system) or one of those tag->ids dicts.
# Tags are LinuxToys compatibility keys or os-release family keys ("arch",
# "cachy", "fedora", "ostree", "steamos", ...). A plain tag omits its ids only
# on matching systems; a tag prefixed with "!" is an exception and omits its
# ids on every system EXCEPT the matching one (several "!" tags OR together),
# and an exception always wins over any other omit for the same id.
#
# Examples:
#   ("virtualbox",                                   # omitted everywhere
#    {"arch": {"code"}},                             # omitted only on arch-family
#    {"!ostree": {"appimage.community.virtualbox-kvm"}})   # omitted everywhere but ostree
APPSTREAM_OMIT = (
    "virtualbox",
    "virt-manager",
    "org.virt_manager.virt-manager",
    # gregOS and NixOS use VS Code from Nix packages
    {"!gregos": "code",
     "!nixos": "code"},
    # KVM AppImage variant: only offered where the regular VirtualBox package
    # route is unavailable (immutable/SteamOS systems); omitted on the rest.
    {"!ostree": "appimage.community.virtualbox-kvm",
     "!ublue": "appimage.community.virtualbox-kvm",
     "!steamos": "appimage.community.virtualbox-kvm"},
    "appimage.community.Winboat",
    "homebrew.rust",
    {"gregos": "com.raggesilver.BlackBox"},
)

# AppStream uses the freedesktop.org Desktop Menu category registry. Keep Main
# and Additional categories separate so the finer Additional mappings can be
# tuned independently without changing the broad Main-category fallback.
#
# Candidate directory names are LinuxToys category directories. The first one
# that exists in the active scripts tree wins.
MAIN_CATEGORY_CANDIDATES = {
    "AudioVideo": ("media", "multimedia"),
    "Audio": ("audio", "multimedia"),
    "Video": ("video", "multimedia"),
    "Development": ("devs", "development"),
    "Education": ("edu", "education"),
    "HealthFitness": ("health", "utilities"),
    "Game": ("game", "games"),
    "Graphics": ("creative", "graphics", "office"),
    "Network": ("network", "utils"),
    "Office": ("office", "productivity"),
    "Science": ("edu", "science", "education"),
    "Settings": ("sysadm", "system", "utils"),
    "System": ("sysadm", "system", "utils"),
    "Utility": ("utils", "utilities"),
    # AppImage community feed vocabulary. Every feed entry must resolve to a
    # destination, otherwise the app is silently dropped from the catalog.
    # Keys that also exist in ADDITIONAL_CATEGORY_CANDIDATES are shadowed here
    # on purpose: main_priority consults only cfg["main"], and some additional
    # tuples point at leaves that do not exist (e.g. Qt -> misc).
    "None": ("utils",),
    "Application": ("utils",),
    "X-Tool": ("utils",),
    "X-Utilities": ("utils",),
    "Qt": ("utils",),
    "GNOME": ("utils",),
    "GTK": ("utils",),
    "KDE": ("utils",),
    "HamRadio": ("chat", "network"),
    "InstantMessaging": ("chat", "network"),
    "VideoConference": ("chat", "network"),
    "Chat": ("chat", "network"),
    "News": ("browsers", "network"),
    "Photography": ("photo", "graphics"),
    "Music": ("audio",),
    "Sequencer": ("audio",),
    "Player": ("players", "media"),
    "Viewer": ("viewer", "office"),
    "TextEditor": ("txt", "devs"),
    "TerminalEmulator": ("txt", "utils"),
    "Security": ("sec", "utils"),
    "Engineering": ("eng", "office"),
    "Electronics": ("eng", "office"),
    "Astronomy": ("nature", "edu"),
    "ArtificialIntelligence": ("ai_agents", "devs"),
    "WebDevelopment": ("devs", "development"),
    "Database": ("utils",),
    "Finance": ("fin", "office"),
    "WordProcessor": ("document", "office"),
    "ProjectManagement": ("planning", "office"),
    "AdventureGame": ("game",),
    "StrategyGame": ("game",),
    "Sports": ("game",),
    # ConsoleOnly describes a text/terminal interface, not a game genre.
    "ConsoleOnly": ("utils",),
    "Emulator": ("emu", "game"),
}

ADDITIONAL_CATEGORY_CANDIDATES = {
    # Development
    "Building": ("tools", "development"),
    "Debugger": ("tools", "development"),
    "IDE": ("ides", "development"),
    "GUIDesigner": ("ides", "development"),
    "Profiling": ("tools", "development"),
    "RevisionControl": ("tools", "development"),
    "Translation": ("tools", "development"),

    # Office / productivity
    "Calendar": ("planning", "productivity"),
    "ContactManagement": ("chat", "productivity"),
    "Database": ("planning", "devs", "development", "media", "multimedia"),
    "Dictionary": ("langs", "utils", "utilities"),
    "Chart": ("planning", "productivity"),
    "Email": ("chat", "network", "productivity"),
    "Finance": ("fin", "productivity"),
    "FlowChart": ("planning", "productivity"),
    "PDA": ("planning", "productivity"),
    "ProjectManagement": ("planning", "devs", "development", "productivity"),
    "Presentation": ("document", "productivity"),
    "Spreadsheet": ("document", "productivity"),
    "WordProcessor": ("document", "productivity"),

    # Graphics
    "2DGraphics": ("draw", "graphics", "office"),
    "VectorGraphics": ("draw", "graphics", "office"),
    "RasterGraphics": ("draw", "graphics", "office"),
    "3DGraphics": ("creative", "graphics", "office"),
    "Scanning": ("document", "graphics", "office"),
    "OCR": ("creative", "graphics", "office"),
    "Photography": ("photo", "graphics", "office"),
    "Publishing": ("creative", "graphics", "office"),
    "Viewer": ("viewer", "graphics", "office"),
    "TextTools": ("document", "utilities"),

    # Settings
    "DesktopSettings": ("sysadm", "system", "utils"),
    "HardwareSettings": ("sysadm", "system", "utils"),
    "Printing": ("document", "system", "utils"),
    "PackageManager": ("sysadm", "system", "utils"),

    # Network
    "Dialup": ("network", "utils"),
    "InstantMessaging": ("chat", "utils"),
    "Chat": ("chat", "utils"),
    "IRCClient": ("chat", "utils"),
    "Feed": ("network", "utils"),
    "FileTransfer": ("p2p", "utils"),
    "HamRadio": ("tv", "office", "audio", "multimedia"),
    "News": ("network", "utils"),
    "P2P": ("p2p", "utils"),
    "RemoteAccess": ("remote", "utils"),
    "Telephony": ("network", "utils"),
    "TelephonyTools": ("network", "utilities"),
    "VideoConference": ("chat", "utils"),
    "WebBrowser": ("browsers", "utils"),
    "WebDevelopment": ("devs", "development", "network"),

    # Audio / video
    "Midi": ("audio", "multimedia", "media"),
    "Mixer": ("audio", "multimedia", "media"),
    "Sequencer": ("audio", "multimedia", "media"),
    "Tuner": ("tv", "audio", "multimedia", "media"),
    "TV": ("tv", "video", "multimedia", "media"),
    "AudioVideoEditing": ("video", "multimedia", "office"),
    "Player": ("players", "multimedia", "office"),
    "Recorder": ("rec", "multimedia", "office"),
    "DiscBurning": ("rec", "multimedia"),

    # Games
    "ActionGame": ("action", "games"),
    "AdventureGame": ("action", "games"),
    "ArcadeGame": ("classic", "games"),
    "BoardGame": ("classic", "games"),
    "BlocksGame": ("kids", "games"),
    "CardGame": ("classic", "games"),
    "KidsGame": ("kids", "games"),
    "LogicGame": ("kids", "games"),
    "RolePlaying": ("sim", "games"),
    "Shooter": ("action", "games"),
    "Simulation": ("sim", "games"),
    "SportsGame": ("sports", "games"),
    "StrategyGame": ("strategy", "games"),

    # Education / science
    "Art": ("edu", "science", "education"),
    "Construction": ("edu", "science", "education"),
    "Music": ("audio", "education", "media", "multimedia"),
    "Languages": ("langs", "science", "education"),
    "ArtificialIntelligence": ("tech", "science", "education"),
    "Astronomy": ("nature", "science", "education"),
    "Biology": ("nature", "science", "education"),
    "Chemistry": ("nature", "science", "education"),
    "ComputerScience": ("tech", "science", "education"),
    "DataVisualization": ("tech", "science", "education"),
    "Economy": ("math", "science", "education"),
    "Electricity": ("tech", "science", "education"),
    "Geography": ("geo", "science", "education"),
    "Geology": ("nature", "science", "education"),
    "Geoscience": ("nature", "science", "education"),
    "History": ("edu", "science", "education"),
    "Humanities": ("geo", "science", "education"),
    "ImageProcessing": ("photo", "science", "education"),
    "Literature": ("langs", "science", "education"),
    "Maps": ("geo", "science", "education", "utils"),
    "Math": ("math", "science", "education"),
    "NumericalAnalysis": ("math", "science", "education"),
    "MedicalSoftware": ("health", "science", "education"),
    "Physics": ("math", "science", "education"),
    "Robotics": ("tech", "science", "education"),
    "Spirituality": ("health", "science", "education", "utils"),
    "Sports": ("health", "science", "education"),
    "ParallelComputing": ("tech", "science", "education"),

    # General utility / system categories
    "Amusement": ("game", "utilities"),
    "Archiving": ("archive", "utilities"),
    "Compression": ("archive", "utilities"),
    "Electronics": ("eng", "utilities"),
    "Emulator": ("emu", "system", "game", "games"),
    "Engineering": ("eng", "utilities"),
    "FileTools": ("p2p", "sysadm", "system"),
    "FileManager": ("archive", "system", "utils"),
    "TerminalEmulator": ("sys", "system", "utils"),
    "Filesystem": ("sys", "system", "utils"),
    "Monitor": ("sec", "system", "network", "utils"),
    "Security": ("sec", "system", "utils"),
    "Accessibility": ("accessibility", "utils"),
    "Calculator": ("fin", "utilities"),
    "Clock": ("office", "utilities"),
    "TextEditor": ("txt", "utilities"),
    "Documentation": ("misc"),
    "Adult": ("utils", "utilities"),
    "Core": ("sys", "system", "utils"),

    # Toolkit / implementation hints
    "KDE": ("misc", "utilities"),
    "GNOME": ("misc", "utilities"),
    "XFCE": ("misc", "utilities"),
    "GTK": ("misc", "utilities"),
    "Qt": ("misc", "utilities"),
    "Motif": ("misc", "utilities"),
    "Java": ("devs", "utilities"),
    "ConsoleOnly": ("devs", "utilities"),
}

# AppStream categories are tags rather than a strict taxonomy. The resolver
# chooses a preferred Main category, then accepts an expression only when it
# refines that Main (or explicitly includes it). This prevents unrelated tags
# from winning while retaining useful Main+Additional specializations.
# LinuxToys still chooses one destination, so rules are ordered: first eligible
# match wins.
#
# A few cross-main overrides come first for cases where the functional tag is more
# informative than the broad main tag (CAD/engineering is the canonical example).
CATEGORY_EXPRESSION_RULES = (
    # Cross-main semantic overrides.
    (("Engineering", "3DGraphics"), ("eng", "utilities")),
    (("Engineering", "2DGraphics"), ("eng", "utilities")),
    (("Engineering", "VectorGraphics"), ("eng", "utilities")),
    (("Engineering", "Graphics"), ("eng", "utilities")),
    (("Electronics", "Graphics"), ("eng", "utilities")),
    (("Development", "Database"), ("devs", "development")),
    (("Development", "Engineering"), ("eng", "devs", "development")),
    (("Development", "Electronics"), ("eng", "devs", "development")),

    # Development.
    (("Development", "IDE"), ("ides", "development")),
    # A few game-creation tools are also tagged as games. Require the full
    # combination so this specific development classification can beat Game.
    (("Game", "Development", "IDE"), ("ides", "development")),
    (("Development", "GUIDesigner"), ("ides", "development")),
    (("Development", "Building"), ("tools", "development")),
    (("Development", "Debugger"), ("tools", "development")),
    (("Development", "Profiling"), ("tools", "development")),
    (("Development", "RevisionControl"), ("tools", "development")),
    (("Development", "Translation"), ("tools", "development")),
    (("Development", "WebDevelopment"), ("devs", "development")),

    # Office / productivity.
    (("Office", "Calendar"), ("planning", "productivity")),
    (("Office", "ContactManagement"), ("chat", "productivity")),
    (("Office", "Database"), ("planning", "productivity")),
    (("Office", "Chart"), ("planning", "productivity")),
    (("Office", "Finance"), ("fin", "productivity")),
    (("Office", "FlowChart"), ("planning", "productivity")),
    (("Office", "PDA"), ("planning", "productivity")),
    (("Office", "ProjectManagement"), ("planning", "productivity")),
    (("Office", "Presentation"), ("document", "productivity")),
    (("Office", "Spreadsheet"), ("document", "productivity")),
    (("Office", "WordProcessor"), ("document", "productivity")),
    (("Office", "Email"), ("chat", "network", "productivity")),
    (("Office", "Chat"), ("chat", "utils")),
    (("Office", "InstantMessaging"), ("chat", "utils")),
    (("Office", "TextEditor"), ("document", "office")),

    # Graphics. Engineering overrides above deliberately beat 3D graphics.
    (("Graphics", "Photography"), ("photo", "graphics", "office")),
    (("Graphics", "ImageProcessing"), ("photo", "graphics", "office")),
    (("Graphics", "2DGraphics"), ("draw", "graphics", "office")),
    # Tux Paint and similar kid-focused drawing tools can also carry Game.
    (("Game", "Graphics", "2DGraphics"), ("draw", "graphics", "office")),
    (("Graphics", "VectorGraphics"), ("draw", "graphics", "office")),
    (("Graphics", "RasterGraphics"), ("draw", "graphics", "office")),
    (("Graphics", "3DGraphics"), ("creative", "graphics", "office")),
    (("Graphics", "Scanning"), ("document", "graphics", "office")),
    (("Graphics", "OCR"), ("creative", "graphics", "office")),
    (("Graphics", "Publishing"), ("creative", "graphics", "office")),
    (("Graphics", "Viewer"), ("viewer", "graphics", "office")),

    # Settings / system.
    (("Settings", "DesktopSettings"), ("sysadm", "system", "utils")),
    (("Settings", "HardwareSettings"), ("sysadm", "system", "utils")),
    (("Settings", "Printing"), ("document", "system", "utils")),
    (("Settings", "PackageManager"), ("sysadm", "system", "utils")),
    (("System", "PackageManager"), ("sysadm", "system", "utils")),
    (("System", "FileManager"), ("sysadm", "system", "utils")),
    (("System", "FileTools"), ("sysadm", "system", "utils")),
    (("System", "TerminalEmulator"), ("sys", "system", "utils")),
    (("System", "Filesystem"), ("sys", "system", "utils")),
    (("System", "Monitor"), ("sec", "system", "network", "utils")),
    (("System", "Security"), ("sec", "system", "utils")),
    (("System", "Emulator"), ("emu", "system", "game", "games")),

    # Network / communication.
    (("Network", "WebBrowser"), ("browsers", "utils")),
    (("Network", "InstantMessaging"), ("chat", "utils")),
    (("Network", "Chat"), ("chat", "utils")),
    (("Network", "IRCClient"), ("chat", "utils")),
    (("Network", "Email"), ("chat", "network", "productivity")),
    (("Network", "VideoConference"), ("chat", "utils")),
    (("Network", "RemoteAccess"), ("remote", "utils")),
    (("Network", "P2P"), ("p2p", "utils")),
    (("Network", "FileTransfer"), ("p2p", "utils")),
    (("Network", "Feed"), ("network", "utils")),
    (("Network", "News"), ("network", "utils")),
    (("Network", "Dialup"), ("network", "utils")),
    (("Network", "Telephony"), ("network", "utils")),
    (("Network", "TelephonyTools"), ("network", "utilities")),
    (("Network", "WebDevelopment"), ("devs", "development", "network")),

    # Audio / video.
    (("Audio", "Midi"), ("audio", "multimedia", "media")),
    (("Audio", "Mixer"), ("audio", "multimedia", "media")),
    (("Audio", "Sequencer"), ("audio", "multimedia", "media")),
    (("Audio", "Tuner"), ("tv", "audio", "multimedia", "media")),
    (("Video", "TV"), ("tv", "video", "multimedia", "media")),
    (("AudioVideo", "Audio", "AudioVideoEditing"), ("audio", "multimedia", "media")),
    (("AudioVideo", "AudioVideoEditing"), ("video", "multimedia", "office")),
    (("AudioVideo", "Player"), ("players", "multimedia", "office")),
    (("AudioVideo", "Recorder"), ("rec", "multimedia", "office")),
    (("AudioVideo", "DiscBurning"), ("rec", "multimedia")),
    # AudioVideo is a broad umbrella; use narrower tags when no more specific
    # expression (for example Player, TV, or Recorder) matched first.
    (("AudioVideo", "Network", "Telephony"), ("network", "utils")),
    (("AudioVideo", "Audio"), ("audio", "multimedia", "media")),
    (("AudioVideo", "Video"), ("video", "multimedia", "media")),

    # Games.
    (("Game", "Education", "Astronomy"), ("nature", "science", "education")),
    (("Game", "Education", "Languages"), ("langs", "science", "education")),
    # Package managers paired with Game describe launchers/stores, not game
    # genres such as ActionGame or Simulation.
    (("Game", "PackageManager"), ("game",)),
    (("Game", "ActionGame"), ("action", "games")),
    (("Game", "AdventureGame"), ("action", "games")),
    (("Game", "ArcadeGame"), ("classic", "games")),
    (("Game", "BoardGame"), ("classic", "games")),
    (("Game", "BlocksGame"), ("kids", "games")),
    (("Game", "CardGame"), ("classic", "games")),
    (("Game", "KidsGame"), ("kids", "games")),
    (("Game", "LogicGame"), ("kids", "games")),
    (("Game", "RolePlaying"), ("sim", "games")),
    (("Game", "Shooter"), ("action", "games")),
    (("Game", "Simulation"), ("sim", "games")),
    (("Game", "SportsGame"), ("sports", "games")),
    (("Game", "StrategyGame"), ("strategy", "games")),

    # Education / science. Accept either main tag where the desktop spec allows
    # the subject to appear in both contexts.
    (("Education", "Languages"), ("langs", "science", "education")),
    (("Education", "Literature"), ("langs", "science", "education")),
    (("Education", "Astronomy"), ("nature", "science", "education")),
    (("Education", "Engineering"), ("eng", "office")),
    (("Science", "Engineering"), ("eng", "office")),
    (("Education", "Electronics"), ("eng", "office")),
    (("Science", "Electronics"), ("eng", "office")),
    (("Education", "Biology"), ("nature", "science", "education")),
    (("Education", "Chemistry"), ("nature", "science", "education")),
    (("Education", "Geography"), ("geo", "science", "education")),
    (("Education", "Math"), ("math", "science", "education")),
    (("Education", "NumericalAnalysis"), ("math", "science", "education")),
    (("Science", "ArtificialIntelligence"), ("tech", "science", "education")),
    (("Science", "Astronomy"), ("nature", "science", "education")),
    (("Science", "Biology"), ("nature", "science", "education")),
    (("Science", "Chemistry"), ("nature", "science", "education")),
    (("Science", "ComputerScience"), ("tech", "science", "education")),
    (("Science", "DataVisualization"), ("tech", "science", "education")),
    (("Science", "Economy"), ("math", "science", "education")),
    (("Science", "Electricity"), ("tech", "science", "education")),
    (("Science", "Geography"), ("geo", "science", "education")),
    (("Science", "Geology"), ("nature", "science", "education")),
    (("Science", "Geoscience"), ("nature", "science", "education")),
    (("Science", "ImageProcessing"), ("photo", "science", "education")),
    (("Science", "Maps"), ("geo", "science", "education", "utils")),
    (("Science", "Math"), ("math", "science", "education")),
    (("Science", "NumericalAnalysis"), ("math", "science", "education")),
    (("Science", "MedicalSoftware"), ("health", "science", "education")),
    (("Science", "Physics"), ("math", "science", "education")),
    (("Science", "Robotics"), ("tech", "science", "education")),
    (("Science", "ParallelComputing"), ("tech", "science", "education")),

    # Utility expressions. Implementation/toolkit hints (KDE, GNOME, GTK, Qt,
    # Java, etc.) are intentionally absent: they describe how an app is built,
    # not what the app is for.
    (("Utility", "Archiving"), ("archive", "utilities")),
    (("Utility", "Compression"), ("archive", "utilities")),
    (("Utility", "Engineering"), ("eng", "utilities")),
    (("Utility", "Electronics"), ("eng", "utilities")),
    (("Utility", "Accessibility"), ("accessibility", "utils")),
    (("Utility", "Calculator"), ("fin", "utilities")),
    (("Utility", "TextEditor"), ("txt", "utilities")),
    (("Utility", "TextTools"), ("document", "utilities")),
)

# A deliberately small escape hatch for useful purpose tags found in imperfect
# metadata without a suitable Main category.  Unlike the old Additional-category
# table, these do not include capability or implementation hints.
STANDALONE_PURPOSE_PRIORITY = (
    "Engineering", "Electronics", "MedicalSoftware", "PackageManager",
    "TerminalEmulator", "FileManager", "WebBrowser", "RemoteAccess",
    "IDE", "GUIDesigner", "ProjectManagement", "Finance", "Photography",
    "TextEditor", "Accessibility", "Archiving", "Compression",
)


MAIN_CATEGORY_PRIORITY = (
    # Consultation order: the first key present in a component's categories
    # decides its primary destination. ConsoleOnly is a weak UI-mode hint, not
    # a game category, so it stays with the generic fallback tags at the end.
    "Game",
    "Sports",
    "AdventureGame",
    "StrategyGame",
    "Emulator",
    "Development",
    "WebDevelopment",
    "Graphics",
    "AudioVideo",
    "Audio",
    "Music",
    "Sequencer",
    "Video",
    "Photography",
    "Viewer",
    "Office",
    "Finance",
    "WordProcessor",
    "ProjectManagement",
    "Education",
    "Science",
    "Astronomy",
    "HealthFitness",
    "Network",
    "News",
    "Chat",
    "InstantMessaging",
    "VideoConference",
    "HamRadio",
    "Settings",
    "System",
    "Security",
    "TerminalEmulator",
    "Engineering",
    "Electronics",
    "TextEditor",
    "Database",
    "ArtificialIntelligence",
    "Player",
    "Utility",
    "ConsoleOnly",
    "Qt",
    "GNOME",
    "GTK",
    "KDE",
    "Application",
    "None",
    "X-Tool",
    "X-Utilities",
)

# Broad or implementation-only Main tags may be refined by standalone purpose
# tags (for example Utility + PackageManager -> sysadm). They must not override
# a specific Main category such as Game, Network, or Development.
GENERIC_MAIN_CATEGORIES = (
    "Utility", "ConsoleOnly", "TerminalEmulator",
    "Qt", "GNOME", "GTK", "KDE", "Application", "None", "X-Tool", "X-Utilities",
)

# Website of every catalog repository the app exposes, keyed by the origin
# token a catalog entry carries in its "repo" field ("flathub", "snapcraft",
# "homebrew/core", ...). Repository-list entries and AUR packages carry their
# own URL in "repo" instead, so they never need a registration here. Flatpak
# remotes are configured dynamically, so their entries carry the homepage/URL
# reported by ``flatpak remotes`` in "flatpak_remote_url" and link that value
# directly; the two built-in hubs stay listed here as a fallback. Native distro
# packages are deliberately absent: they have no website specific to them and
# their entries stay unlinked.
#
# When adding a new repository/catalog source to the app, register its URL
# here so app pages link it (standardized in .ai/AGENTS.md -> Catalog
# repository links).
CATALOG_REPOSITORY_URLS = {
    "flathub": "https://flathub.org",
    "flatpark": "https://flatpark.org/",
    "snapcraft": "https://snapcraft.io/store",
    "homebrew": "https://brew.sh/",
    "homebrew/core": "https://brew.sh/",
    "appimage": "https://appimage.github.io/",
    "appimage-community": "https://appimage.github.io/",
    "aur": "https://aur.archlinux.org/",
    "nix": "https://search.nixos.org/packages",
    "nixpkgs": "https://search.nixos.org/packages",
}

# Fallback keyed by "appstream_source", for catalog sources whose website does
# not depend on the origin token. Flatpak is deliberately absent: a Flatpak
# entry must link its actual remote through "flatpak_remote_url" (or the
# registered Flathub/FlatPark fallback), never a guessed source-level website.
CATALOG_SOURCE_URLS = {
    "snap": "https://snapcraft.io/store",
    "homebrew": "https://brew.sh/",
    "appimage": "https://appimage.github.io/",
    "aur": "https://aur.archlinux.org/",
    "nix": "https://search.nixos.org/packages",
}


def _browser_url(value: str) -> str:
    """Return a browser-safe http(s) URL, dropping an ``oci+`` transport prefix."""
    value = str(value or "").strip()
    if value.casefold().startswith("oci+"):
        value = value[4:]
    if value.casefold().startswith(("https://", "http://")):
        return value
    return ""


def repository_link(entry: dict) -> str:
    """URL an app page should link for ``entry``'s repository, "" for none.

    Repository-list entries and AUR packages carry the upstream URL directly
    in "repo". Catalog entries carry an origin token instead ("flathub",
    "snapcraft", "homebrew/core", ...), resolved through
    ``CATALOG_REPOSITORY_URLS``. A leading ``oci+`` transport prefix is stripped
    from a URL before linking. Native distro packages ("appstream") have no
    website of their own and stay unlinked.

    Args:
        entry: One LinuxToys catalog entry (any source).

    Returns:
        str: The absolute http(s) URL to link, or "" when the repository
        label must stay plain text.
    """
    repo = str(entry.get("repo", "") or "").strip()
    browser_url = _browser_url(repo)
    if browser_url:
        return browser_url
    if not entry.get("is_appstream_entry"):
        return ""
    # Every configured Flatpak remote carries the homepage/URL it reported to
    # ``flatpak remotes``. Prefer it over the known-hub map so custom remotes
    # link their own site instead of falling back to Flathub.
    browser_url = _browser_url(str(entry.get("flatpak_remote_url", "") or ""))
    if browser_url:
        return browser_url
    link = CATALOG_REPOSITORY_URLS.get(repo.casefold())
    if link:
        return link
    source = str(entry.get("appstream_source", "") or "").strip().casefold()
    return CATALOG_SOURCE_URLS.get(source, "")


_FLATPAK_REMOTE_LABELS = {"flathub": "Flathub", "flatpark": "FlatPark"}


def flatpak_remote_label(entry, remote="") -> str:
    """Return the display name for one Flatpak remote.

    The remote-provided title is authoritative for custom remotes; the two
    built-in hubs keep their established brand spelling, and an untitled remote
    falls back to its capitalized name.
    """
    title = ""
    if isinstance(entry, dict):
        title = str(entry.get("flatpak_remote_title", "") or "").strip()
        remote = str(entry.get("flatpak_remote", "") or remote or "").strip()
    else:
        remote = str(entry or remote or "").strip()
    if title:
        return title
    return (
        _FLATPAK_REMOTE_LABELS.get(remote.casefold())
        or remote.capitalize()
        or "Flatpak"
    )


def repository_label(entry: dict) -> str:
    """Return the app-page repository label for one catalog entry."""
    if (
        isinstance(entry, dict)
        and str(entry.get("appstream_source", "") or "").strip() == "flatpak"
    ):
        return flatpak_remote_label(entry)
    return str(entry.get("repo", "") or "").strip() if isinstance(entry, dict) else ""


def odrs_rating_app_id(entry: dict) -> str:
    """Return the AppStream id used for an ODRS review.

    Nix rows identify themselves as ``nix:<attribute>``. When such a row is
    merged with another catalog source, its ODRS ratings came from that
    source's AppStream data, so reviews must target the donor's real
    AppStream id instead of the Nix attribute.
    """
    if not isinstance(entry, dict):
        return ""
    source = str(
        entry.get("appstream_source") or entry.get("source") or ""
    ).strip()
    app_id = str(entry.get("appstream_id") or "").strip()
    if source != "nix":
        return app_id or str(entry.get("id") or "").strip()
    for option in entry.get("source_options") or ():
        if not isinstance(option, dict):
            continue
        option_source = str(
            option.get("appstream_source") or option.get("source") or ""
        ).strip()
        if option_source in ("nix", "snap", "homebrew"):
            continue
        candidate = str(
            option.get("appstream_id") or option.get("id") or ""
        ).strip()
        if candidate and not candidate.startswith("nix:"):
            return candidate
    if app_id and not app_id.startswith("nix:"):
        return app_id
    return ""


def _normalized_source_id(value) -> str:
    value = str(value or "").strip()
    if value.lower().endswith(".desktop"):
        value = value[:-8]
    return value.strip().lower()


def _normalized_source_name(value) -> str:
    return "".join(
        character for character in str(value or "").lower() if character.isalnum()
    )


def source_option_key(entry: dict) -> str:
    """Stable key identifying one install source of an AppStream entry.

    Matches the key the Rust catalog stores in ``recommended_source``, so a
    selected option can be compared with the recommended one. Flatpak
    sources are told apart by scope, installation and remote (the same app
    can be offered by several remotes); AppImage sources by component
    identity; every other source by its source name alone ("native",
    "snap", "homebrew", "aur", ...).

    Args:
        entry: One AppStream catalog entry or ``source_options`` member.

    Returns:
        str: The stable source key ("" when the entry has no source).
    """
    source = str(
        entry.get("appstream_source") or entry.get("source") or ""
    ).strip()
    if source == "nix":
        scope = str(entry.get("nix_scope", "") or "").strip()
        return f"nix:{scope}"
    if source == "appimage":
        identity = _normalized_source_id(
            entry.get("appstream_id") or entry.get("id")
        )
        name = _normalized_source_name(
            entry.get("appstream_canonical_name") or entry.get("name")
        )
        if identity:
            return f"appimage:{identity}:{name}" if name else f"appimage:{identity}"
        return f"appimage:{name}" if name else source
    if source != "flatpak":
        return source
    return "flatpak:{}:{}:{}".format(
        str(entry.get("flatpak_scope", "") or "").strip(),
        str(entry.get("flatpak_installation", "") or "").strip(),
        str(entry.get("flatpak_remote", "") or "").strip(),
    )


def source_option_label(entry: dict, flatpak_scopes=None) -> str:
    """Human-facing label for one install source (app-page source picker).

    Args:
        entry: One AppStream catalog entry or ``source_options`` member.
        flatpak_scopes: Every Flatpak scope on offer; a system-scope option
            is marked when user-scope and system-scope alternatives coexist.

    Returns:
        str: Display label such as "Flathub", "Native" or "AppImage (foo)".
    """
    source = str(
        entry.get("appstream_source") or entry.get("source") or ""
    ).strip()
    if source == "flatpak":
        label = flatpak_remote_label(entry)
        scope = str(entry.get("flatpak_scope", "") or "").strip()
        if scope == "system" and flatpak_scopes is not None and len(flatpak_scopes) > 1:
            label += " (system)"
        return label
    if source == "native":
        return "Native"
    if source == "snap":
        return "Snap"
    if source == "aur":
        return "AUR"
    if source == "homebrew":
        return "Homebrew"
    if source == "nix":
        scope = str(entry.get("nix_scope", "") or "").strip()
        if entry.get("nix_hardware"):
            return "Nix hardware (system)"
        try:
            from . import nix_services

            service_scope = nix_services.service_scope_for_entry(entry)
        except Exception:
            service_scope = ""
        if service_scope:
            if service_scope == "system":
                return "Nix service (system)"
            return "Nix service (home-manager)"
        if scope == "system":
            return "Nix (system)"
        return "Nix (home-manager)"
    if source == "appimage":
        package_names = _flatten_package_names(entry.get("package-name"))
        package = package_names[0] if package_names else ""
        return f"AppImage ({package})" if package else "AppImage"
    return source.capitalize() or "Native"


def clear_runtime_cache():
    global _RUNTIME_CACHE_GENERATION, _RUNTIME_CATALOG_TOKEN
    with _CACHE_LOCK:
        _RUNTIME_CACHE.clear()
        _NIX_RUNTIME_CACHE.clear()
        _RUNTIME_CACHE_GENERATION += 1
        _RUNTIME_CATALOG_TOKEN += 1


def runtime_catalog_token():
    """Return a monotonic token that changes whenever the live catalog swaps."""
    with _CACHE_LOCK:
        return _RUNTIME_CATALOG_TOKEN


def _flatten_package_names(value):
    result = []
    if isinstance(value, str):
        value = value.strip()
        if value:
            result.append(value)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            result.extend(_flatten_package_names(item))
    elif isinstance(value, dict):
        for item in value.values():
            result.extend(_flatten_package_names(item))
    return result


def _curated_identity_sets(curated_entries):
    ids = set()
    packages = set()
    names = set()

    for entry in curated_entries or ():
        name = str(entry.get("name", "") or "").strip()
        if name:
            names.add(name.casefold())

        for key in ("appstream-id", "appstream_id"):
            value = str(entry.get(key, "") or "").strip()
            if value:
                ids.add(value.casefold())

        # Curated LinuxToys entries always win. Package IDs are authoritative for
        # both native packages and Flatpak application IDs.
        packages.update(
            package.casefold()
            for package in _flatten_package_names(entry.get("package-name"))
        )

    return ids, packages, names

def _host_os_keys():
    values = set()
    try:
        data = {}
        with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                if "=" not in raw:
                    continue
                key, value = raw.rstrip().split("=", 1)
                data[key] = value.strip().strip('"').strip("'")
        for field in ("ID", "ID_LIKE"):
            values.update(part.casefold() for part in data.get(field, "").split() if part)
    except OSError:
        pass
    # Match LinuxToys' common family keys used by repository-list OS maps.
    aliases = {
        "manjaro": "arch", "endeavouros": "arch",
        "rhel": "fedora", "centos": "fedora", "rocky": "fedora", "almalinux": "fedora",
        "linuxmint": "ubuntu", "pop": "ubuntu",
        "opensuse-tumbleweed": "suse", "opensuse-leap": "suse", "opensuse": "suse",
    }
    values.update(aliases[key] for key in tuple(values) if key in aliases)
    return values

def _normalize_omit_key(value):
    key = str(value or "").strip().casefold()
    if key.endswith(".desktop"):
        key = key[:-8]
    return key


def _adult_curation_keys(values):
    """Normalize a manual adult-classification exception list."""
    if isinstance(values, str):
        values = (values,)
    return {key for key in (_normalize_omit_key(value) for value in values) if key}


def _appstream_omit_keys(host_keys=None):
    """Resolve APPSTREAM_OMIT to the flat omit-key set for this system.

    Plain string entries are omitted everywhere. Dict entries map system tags
    to id collections: a plain tag omits its ids only on matching systems,
    while a "!"-prefixed tag is an exception that omits its ids on every
    system EXCEPT the matching one. A matching exception always wins over any
    other omit declared for the same id. Tags match LinuxToys compatibility
    keys ("arch", "cachy", "ostree", "steamos", ...) and os-release family
    keys ("debian", "ubuntu", "suse", ...).
    """
    if host_keys is None:
        host_keys = _host_os_keys() | get_system_compat_keys()
    host_keys = {str(key or "").strip().casefold() for key in host_keys}
    host_keys.discard("")

    # A dict may be APPSTREAM_OMIT itself (one tag->ids mapping) or one entry
    # inside a collection; both forms resolve to the same spec shape.
    omit_spec = (APPSTREAM_OMIT,) if isinstance(APPSTREAM_OMIT, dict) else APPSTREAM_OMIT

    def spec_ids(values):
        if isinstance(values, str):
            values = (values,)
        else:
            values = tuple(values) if isinstance(values, (list, tuple, set, frozenset)) else ()
        return {key for key in (_normalize_omit_key(value) for value in values) if key}

    result = set()
    exceptions = set()
    for spec in omit_spec:
        if isinstance(spec, str):
            key = _normalize_omit_key(spec)
            if key and key not in exceptions:
                result.add(key)
            continue
        if not isinstance(spec, dict):
            continue

        for tag, values in spec.items():
            ids = spec_ids(values)
            if not ids:
                continue
            tag_key = str(tag or "").strip().casefold()
            negated = tag_key.startswith("!")
            tag_key = tag_key.lstrip("!").strip()
            if not tag_key:
                continue

            if negated:
                if tag_key == "all" or tag_key in host_keys:
                    # Matching exception tag: these ids are never omitted here.
                    result -= ids
                    exceptions |= ids
                else:
                    # Non-matching exception tag: omit on every other system.
                    result |= ids - exceptions
            elif tag_key == "all" or tag_key in host_keys:
                result |= ids - exceptions
            # A positive tag that does not match this host omits nothing.
    return result


def _system_flatpak_lock_ids():
    result = set()
    for value in SYSTEM_FLATPAK_ONLY:
        component_id = str(value or "").strip().casefold()
        if component_id.endswith(".desktop"):
            component_id = component_id[:-8]
        if component_id:
            result.add(component_id)
    return result












_DISTRO_BADGES = (
    ("cachy", "cachy.webp"),
    ("manjaro", "manjaro.webp"),
    ("ubuntu", "ubuntu.webp"),
    ("debian", "debian.webp"),
    ("rhel", "redhat.webp"),
    ("fedora", "fedora.webp"),
    ("suse", "suse.webp"),
    ("solus", "solus.webp"),
    ("arch", "arch.webp"),
)


def _native_distro_badge():
    """Return the LinuxToys distro badge selected from host compatibility keys."""
    compat_keys = get_system_compat_keys()
    for key, filename in _DISTRO_BADGES:
        if key in compat_keys:
            return f"distros/{filename}"
    return ""


def _runtime_catalog(
    scripts_dir,
    curated_entries=None,
    category_paths=None,
    *,
    force_rebuild=False,
    require_current=False,
):
    """Return the Rust-owned, indexed AppStream runtime catalog."""
    global _LAST_LOAD_CONTEXT

    if category_paths is None:
        # Callers that omit the category context must never receive — or
        # publish — a degenerate generation: the Rust category mapping drops
        # every non-Homebrew component when no category paths exist, and a
        # stale-key derived rebuild would persist that generation. Default to
        # the managed tree's indexed paths (lazy import: parser imports this
        # module). Explicit empty tuples remain explicit.
        try:
            from .parser import _indexed_category_paths
            category_paths = _indexed_category_paths()
        except Exception:
            category_paths = ()

    scripts_dir = os.path.realpath(scripts_dir)
    _LAST_LOAD_CONTEXT = (
        scripts_dir,
        [dict(entry) for entry in (curated_entries or ())],
        tuple(str(path) for path in (category_paths or ())),
    )
    try:
        catalog_mtime = appstream_cache.CATALOG_PATH.stat().st_mtime_ns
    except OSError:
        catalog_mtime = 0

    curated_entries = list(curated_entries or ())
    appstream_overlays = repo_parser.load_appstream_overlays(scripts_dir)
    overlay_signature = tuple(sorted((key, repr(value)) for key, value in appstream_overlays.items()))
    lang_code = detect_system_language()
    nix_path = nix_catalog.cached_path()
    nix_path_value = os.fspath(nix_path) if nix_path else ""
    nix_scopes = nix_catalog.scopes() if nix_path else []
    nix_signature = nix_catalog.fingerprint() if nix_path else "unavailable"
    nix_identities = nix_metadata.index_merge_identities() if nix_path else {}
    nix_identity_signature = (
        nix_metadata.index_identity_fingerprint(nix_identities)
        if nix_path
        else "unavailable"
    )
    nix_bonuses = nix_metadata.index_bonus_map() if nix_path else {}
    nix_bonus_signature = (
        nix_metadata.index_bonus_fingerprint(nix_bonuses)
        if nix_path
        else "unavailable"
    )
    nix_categories, nixos = (
        nix_catalog.catalog_metadata() if nix_path else ({}, False)
    )
    nix_category_signature = (
        nix_metadata.index_category_fingerprint(nix_categories)
        if nix_path and nixos
        else "unavailable"
    )
    curated_signature = tuple(sorted((
        str(entry.get("name", "")), str(entry.get("type", "")),
        repr(entry.get("package-name")),
        str(entry.get("appstream-id", entry.get("appstream_id", ""))),
    ) for entry in curated_entries))
    category_paths = tuple(sorted(str(path) for path in (category_paths or ())))
    cache_key = (
        homebrew_catalog.enabled(),
        nix_path_value,
        tuple(nix_scopes),
        nix_signature,
        nix_identity_signature,
        nix_bonus_signature,
        nix_category_signature,
        nixos,
        tuple(sorted(_system_flatpak_lock_ids())),
        tuple(sorted(_appstream_omit_keys())),
        tuple(sorted(_adult_curation_keys(APPSTREAM_ADULT_FORCE_OFF))),
        tuple(sorted(_adult_curation_keys(APPSTREAM_ADULT_FORCE_ON))),
        scripts_dir,
        catalog_mtime,
        curated_signature,
        overlay_signature,
        lang_code,
        category_paths,
    )
    inflight_event = None
    owner_generation = None
    if not force_rebuild and not require_current:
        while True:
            with _CACHE_LOCK:
                cached = _RUNTIME_CACHE.get(cache_key)
                if cached is not None:
                    return cached
                event = _RUNTIME_INFLIGHT.get(cache_key)
                if event is None:
                    event = threading.Event()
                    _RUNTIME_INFLIGHT[cache_key] = event
                    inflight_event = event
                    owner_generation = _RUNTIME_CACHE_GENERATION
                    break
            event.wait()

    try:
        if owner_generation is None:
            with _CACHE_LOCK:
                owner_generation = _RUNTIME_CACHE_GENERATION
        curated_ids, curated_packages, curated_names = _curated_identity_sets(curated_entries)
        omit_keys = _appstream_omit_keys()
        category_config = {
            "homebrew_enabled": homebrew_catalog.enabled(),
            "main": MAIN_CATEGORY_CANDIDATES,
            "additional": ADDITIONAL_CATEGORY_CANDIDATES,
            "expressions": CATEGORY_EXPRESSION_RULES,
            "standalone_priority": STANDALONE_PURPOSE_PRIORITY,
            "main_priority": MAIN_CATEGORY_PRIORITY,
            "generic_main_categories": GENERIC_MAIN_CATEGORIES,
            "overrides": APPSTREAM_CATEGORY_OVERRIDE,
            "adult_force_off": sorted(_adult_curation_keys(APPSTREAM_ADULT_FORCE_OFF)),
            "adult_force_on": sorted(_adult_curation_keys(APPSTREAM_ADULT_FORCE_ON)),
        }
        rust_cache_key = json.dumps({
            "schema": RUNTIME_CACHE_SCHEMA,
            "catalog_mtime": catalog_mtime,
            "omit": sorted(omit_keys),
            "category_paths": list(category_paths),
            "category_config": category_config,
            "source_preferences": APPSTREAM_SOURCE_PREFERENCE,
            "system_flatpak_locks": sorted(_system_flatpak_lock_ids()),
            "host_os_keys": sorted(_host_os_keys()),
            "compat_keys": sorted(get_system_compat_keys()),
            "language": lang_code,
            "curated_ids": sorted(curated_ids),
            "curated_packages": sorted(curated_packages),
            "curated_names": sorted(curated_names),
            "overlays": appstream_overlays,
            "native_badge": _native_distro_badge(),
            "nix": {
                "path": nix_path_value,
                "scopes": list(nix_scopes),
                "fingerprint": nix_signature,
                "identities": nix_identity_signature,
                "bonuses": nix_bonus_signature,
                "categories": nix_category_signature,
                "nixos": nixos,
            },
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        def build_index(force_flag):
            return _catalog_rs.build_appstream_catalog_index(
                os.fspath(appstream_cache.CATALOG_PATH), sorted(omit_keys), list(category_paths),
                json.dumps(category_config, ensure_ascii=False, separators=(",", ":")),
                json.dumps(APPSTREAM_SOURCE_PREFERENCE, ensure_ascii=False, separators=(",", ":")),
                sorted(_system_flatpak_lock_ids()), sorted(_host_os_keys()),
                sorted(get_system_compat_keys()), lang_code, sorted(curated_ids),
                sorted(curated_packages), sorted(curated_names),
                json.dumps(appstream_overlays, ensure_ascii=False, separators=(",", ":")),
                _native_distro_badge(), nix_path_value, list(nix_scopes),
                json.dumps(nix_bonuses, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                json.dumps(nix_identities, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                json.dumps(nix_categories, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                nixos,
                os.fspath(RUNTIME_CACHE_PATH), rust_cache_key,
                force_flag,
            )

        catalog = build_index(force_rebuild)

        # Interactive search cannot consume the stale-while-revalidate generation:
        # after a language change that would expose old localized names/descriptions
        # until some unrelated later refresh. Rebuild synchronously on this worker
        # only when the persisted generation does not match the requested key.
        if require_current and not catalog.cache_is_current(rust_cache_key):
            catalog = build_index(True)

        # A freshly built catalog leaves glibc arenas fragmented around its
        # temporary normalization maps. Drop it, return those pages, then load
        # the compact binary generation written moments ago so the catalog kept
        # for the session matches a warm start's footprint.
        if callable(getattr(catalog, "is_fresh_build", None)) and catalog.is_fresh_build():
            loader = getattr(_catalog_rs, "load_appstream_runtime_catalog", None)
            if callable(loader):
                catalog = None
                appstream_cache.trim_heap()
                reloaded = loader(os.fspath(RUNTIME_CACHE_PATH), rust_cache_key)
                catalog = reloaded if reloaded is not None else build_index(True)

        with _CACHE_LOCK:
            if _RUNTIME_CACHE_GENERATION == owner_generation:
                global _RUNTIME_CATALOG_TOKEN
                _RUNTIME_CACHE.clear()
                _RUNTIME_CACHE[cache_key] = catalog
                _RUNTIME_CATALOG_TOKEN += 1

        # The build transiently holds whole serde maps of catalog.json; release
        # the freed arena pages immediately so the GUI does not keep the peak
        # resident for the rest of the session.
        appstream_cache.trim_heap()

        # A stale but complete binary generation is intentionally returned immediately.
        # Refresh it off-thread so startup/category/search callers never block on the
        # authoritative JSON rebuild merely because policy, locale, or catalog mtime
        # changed. The forced worker atomically publishes the replacement generation.
        if not force_rebuild and not require_current and not catalog.cache_is_current(rust_cache_key):
            refresh_token = rust_cache_key
            with _CACHE_LOCK:
                should_start = refresh_token not in _DERIVED_REFRESHING
                if should_start:
                    _DERIVED_REFRESHING.add(refresh_token)
            if should_start:
                def _refresh_stale_generation():
                    try:
                        _runtime_catalog(
                            scripts_dir,
                            curated_entries=curated_entries,
                            category_paths=category_paths,
                            force_rebuild=True,
                        )
                    finally:
                        with _CACHE_LOCK:
                            _DERIVED_REFRESHING.discard(refresh_token)

                threading.Thread(
                    target=_refresh_stale_generation,
                    name="linuxtoys-appstream-derived-cache",
                    daemon=True,
                ).start()
        return catalog
    finally:
        if inflight_event is not None:
            with _CACHE_LOCK:
                if _RUNTIME_INFLIGHT.get(cache_key) is inflight_event:
                    del _RUNTIME_INFLIGHT[cache_key]
            inflight_event.set()


def load_entries(scripts_dir, curated_entries=None, category_paths=None):
    """Compatibility API: materialize the complete Rust-owned catalog."""
    return _enrich_nix_entries(
        list(_runtime_catalog(scripts_dir, curated_entries, category_paths).all_entries())
    )

def prepare_runtime_cache():
    """Prebuild the derived cache for the currently published AppStream catalog.

    Intended for the AppStream refresh worker after catalog.json has been
    atomically replaced and before GTK is notified. The UI can keep using its
    existing in-memory entries while this runs.

    Returns True when a live parser context was available and the new catalog was
    successfully adapted/cached, otherwise False.
    """
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT

    if context is None:
        return False

    scripts_dir, curated_entries, category_paths = context

    # Keep the previous in-memory/binary generation available while this worker
    # builds the replacement. Rust writes the new binary cache to a temporary
    # file and atomically renames it only after the complete payload is synced.
    # _runtime_catalog() swaps the process cache only after that rebuild returns.
    try:
        _runtime_catalog(
            scripts_dir,
            curated_entries=curated_entries,
            category_paths=category_paths,
            force_rebuild=True,
        )
    except Exception:
        return False
    return True


def find_candidates_for_names(scripts_dir, names, curated_entries=None, category_paths=None):
    """Return entries whose identity fields match any of the given names."""
    wanted = [str(name).strip() for name in names if str(name).strip()]
    if not wanted:
        return []
    return _enrich_nix_entries(
        list(
            _runtime_catalog(
                scripts_dir, curated_entries, category_paths
            ).candidates_for_names(wanted)
        )
    )


def find_entry_by_id(scripts_dir, appstream_id, curated_entries=None, category_paths=None):
    """Return the already source-selected AppStream entry matching a component ID."""
    target = str(appstream_id or "").strip().casefold()
    if not target:
        return None

    entry = _enrich_nix_match(
        _runtime_catalog(scripts_dir, curated_entries, category_paths).find_by_id(target)
    )
    if entry is not None:
        return entry
    return _find_native_package_entry(target)


def _find_native_package_entry(target):
    """Resolve standalone native package rows by package/appstream ID."""
    try:
        from . import native_catalog
    except Exception:
        return None
    try:
        for entry, _score in native_catalog.search_entries(target, limit=25):
            if target in (
                str(entry.get("appstream_id") or "").strip().casefold(),
                str(entry.get("repo_app_id") or "").strip().casefold(),
                str(entry.get("name") or "").strip().casefold(),
            ):
                return entry
    except Exception:
        return None
    return None


def find_entry_by_name(scripts_dir, name, curated_entries=None, category_paths=None):
    """Resolve an exact AppStream pretty name after normal source selection.

    Both the localized LinuxToys display name and the canonical/default AppStream
    name are accepted. Matching is case-insensitive but deliberately not fuzzy.
    """
    target = str(name or "").strip().casefold()
    if not target:
        return None

    entry = _enrich_nix_match(
        _runtime_catalog(scripts_dir, curated_entries, category_paths).find_by_name(target)
    )
    if entry is not None:
        return entry
    return _find_native_package_entry(target)


def find_entry_by_nix_attr(attr):
    """Resolve the merged AppStream card whose sources include a Nix attribute."""
    target = str(attr or "").strip()
    if not target:
        return None
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return None
    scripts_dir, curated_entries, category_paths = context
    return _enrich_nix_match(
        _runtime_catalog(scripts_dir, curated_entries, category_paths)
        .find_by_nix_package(target)
    )


def _is_nix_source_entry(entry):
    return str(
        entry.get("appstream_source") or entry.get("source") or ""
    ).strip() == "nix"


def _is_native_source_entry(entry):
    return str(
        entry.get("appstream_source") or entry.get("source") or ""
    ).strip() == "native"


def native_entry_with_source_options(info):
    """Return a Native category row with the native source selected.

    Native Packages lists merged applications by their AppStream category, but
    opening the page from that category must behave like the merged entry with
    the native option preselected (the same way the standalone Nix browser
    promotes its Nix source). Native package-only rows have no alternatives and
    pass through unchanged.
    """
    if not isinstance(info, dict):
        return info
    if _is_native_source_entry(info):
        return info
    options = [
        option
        for option in (info.get("source_options") or ())
        if isinstance(option, dict)
    ]
    native_option = next(
        (option for option in options if _is_native_source_entry(option)),
        None,
    )
    if native_option is None:
        return info
    result = dict(native_option)
    if options:
        result["source_options"] = options
    result["recommended_source"] = source_option_key(native_option)
    return result


def nix_entry_with_source_options(info):
    """Return a Nix catalog row with the merged app's full source selector.

    The standalone Nix Packages browser is built from the host Nix snapshot and
    only knows Nix sources. When the shared AppStream catalog merged the same
    application with another source, its app page should still offer every
    source while keeping the Nix entry selected, so opening the page from the
    Nix category behaves like the merged entry with Nix preselected.

    Args:
        info: A materialized Nix catalog row (possibly already merged).

    Returns:
        dict: The Nix source entry carrying the merged ``source_options``, or
        the original row when there is no merged application to borrow from.
    """
    if not isinstance(info, dict) or not _is_nix_source_entry(info):
        return info
    # Service and hardware rows are configuration entries, not package
    # sources, and rows built for an installed Nix package already carry the
    # merged selector.
    if (
        info.get("nix_service")
        or info.get("nix_service_scope")
        or info.get("nix_hardware")
    ):
        return info
    if any(
        isinstance(option, dict) and not _is_nix_source_entry(option)
        for option in (info.get("source_options") or ())
    ):
        return info

    attr = nix_metadata.nix_attr(info)
    if not attr:
        return info
    merged = find_entry_by_nix_attr(attr)
    if not isinstance(merged, dict):
        return info
    options = [
        option
        for option in (merged.get("source_options") or ())
        if isinstance(option, dict)
    ]
    merged_is_nix = _is_nix_source_entry(merged)
    if merged_is_nix and not any(
        not _is_nix_source_entry(option) for option in options
    ):
        return info

    candidates = ([merged] if merged_is_nix else []) + options
    target_key = source_option_key(info)
    selected = next(
        (
            candidate
            for candidate in candidates
            if _is_nix_source_entry(candidate)
            and nix_metadata.nix_attr(candidate) == attr
            and source_option_key(candidate) == target_key
        ),
        None,
    )
    if selected is None:
        selected = next(
            (
                candidate
                for candidate in candidates
                if _is_nix_source_entry(candidate)
                and nix_metadata.nix_attr(candidate) == attr
            ),
            None,
        )
    if selected is None:
        return info

    result = dict(selected)
    if options:
        result["source_options"] = options
    # The TUI picks ``recommended_source`` when nothing is installed, and both
    # UIs mark that source with the LinuxToys badge. Inside the Nix category the
    # Nix entry is the recommended/default source, while another source still
    # wins when it owns the current installation.
    result["recommended_source"] = source_option_key(selected)
    return result


def get_entries_for_category(
    scripts_dir,
    category_path,
    curated_entries=None,
    category_paths=None,
):
    try:
        category = os.path.relpath(
            os.path.realpath(category_path),
            os.path.realpath(scripts_dir),
        ).replace(os.sep, "/")
    except ValueError:
        return []

    if category == "." or category.startswith("../"):
        return []

    return _enrich_nix_entries(
        list(
            _runtime_catalog(scripts_dir, curated_entries, category_paths)
            .entries_for_category(category)
        )
    )


def get_browse_entries_for_category(
    scripts_dir,
    category_path,
    structural_items,
    known_popular,
    curated_entries=None,
    category_paths=None,
):
    """Rank and materialize one complete browse category inside Rust.

    Only the comparatively small structural LinuxToys slice crosses into Rust;
    AppStream entries remain indexed/native until the final ordered result is
    materialized back to Python.
    """
    try:
        category = os.path.relpath(
            os.path.realpath(category_path),
            os.path.realpath(scripts_dir),
        ).replace(os.sep, "/")
    except ValueError:
        return list(structural_items or ())
    if category == "." or category.startswith("../"):
        return list(structural_items or ())
    return _enrich_nix_entries(
        list(
            _runtime_catalog(scripts_dir, curated_entries, category_paths)
            .browse_entries_for_category(
                category,
                list(structural_items or ()),
                sorted({str(value) for value in (known_popular or ()) if str(value).strip()}),
            )
        )
    )

def search_entries(
    scripts_dir,
    query,
    translated_new="new",
    translated_official="official",
    curated_entries=None,
    category_paths=None,
    fuzzy=False,
    max_per_category=0,
    excluded_nix_attrs=None,
    included_sources=None,
    excluded_sources=None,
):
    """Search AppStream without blocking on a derived-catalog rebuild.

    Keep using the previous complete generation while a newly published catalog
    is adapted in the background. _runtime_catalog() atomically publishes the
    replacement only after it is ready, so interactive searches never have to
    synchronously rebuild the AppStream search index. ``fuzzy`` selects the
    typo-tolerant fallback and must only be used after a direct search returned
    no results.

    A positive ``max_per_category`` asks Rust to rank the direct matches and
    keep only that many per category before decoding payloads. Its returned
    scores already include the Python search layer's word-boundary bonus and
    exclude adult entries plus the unavailable Nix wrappers passed in
    ``excluded_nix_attrs``; the default zero preserves the uncapped base-score
    behavior.
    """
    catalog = _runtime_catalog(
        scripts_dir,
        curated_entries,
        category_paths,
    )
    included = [
        str(source or "").strip().lower()
        for source in (included_sources or ())
        if str(source or "").strip()
    ]
    excluded = [
        str(source or "").strip().lower()
        for source in (excluded_sources or ())
        if str(source or "").strip()
    ]
    if fuzzy:
        results = catalog.search_fuzzy(
            str(query or ""),
            str(translated_new or ""),
            str(translated_official or ""),
            included_sources=included,
            excluded_sources=excluded,
        )
    elif max_per_category > 0:
        results = catalog.search_ranked(
            str(query or ""),
            str(translated_new or ""),
            str(translated_official or ""),
            int(max_per_category),
            excluded_nix_attrs=[
                str(attr or "")
                for attr in (excluded_nix_attrs or ())
                if str(attr or "").strip()
            ],
            included_sources=included,
            excluded_sources=excluded,
        )
    else:
        results = catalog.search(
            str(query or ""),
            str(translated_new or ""),
            str(translated_official or ""),
            included_sources=included,
            excluded_sources=excluded,
        )
    return [
        (
            nix_metadata.enrich_index(info)
            if nix_metadata.entry_has_nix(info)
            else info,
            score,
        )
        for info, score in results
    ]


def _enrich_nix_match(entry):
    if entry is not None and nix_metadata.entry_has_nix(entry):
        return nix_metadata.enrich_index(entry)
    return entry


def get_featured_descriptors(scripts_dir, curated_entries=None, category_paths=None):
    """Return lightweight review-eligible Featured metadata without decoding payloads."""
    return list(
        _runtime_catalog(scripts_dir, curated_entries, category_paths)
        .featured_descriptors()
    )


def materialize_featured_entries(scripts_dir, indices, curated_entries=None, category_paths=None):
    """Decode only selected AppStream Featured payloads."""
    clean_indices = sorted({
        int(index) for index in (indices or ())
        if isinstance(index, int) or str(index).isdigit()
    })
    if not clean_indices:
        return []
    return _enrich_nix_entries(
        list(
            _runtime_catalog(scripts_dir, curated_entries, category_paths)
            .materialize_featured(clean_indices)
        )
    )


def materialize_featured_entries_by_ids(
    scripts_dir, appstream_ids, curated_entries=None, category_paths=None
):
    """Resolve Featured entries by stable AppStream ID in the current catalog.

    Featured descriptors may outlive a runtime-catalog rebuild (notably across a
    language change). Their numeric ``_appstream_featured_index`` is local to the
    catalog generation that produced it, so it must not be used after such a swap.
    Resolve the selected stable component IDs against one current catalog snapshot
    instead.
    """
    clean_ids = []
    seen = set()
    for appstream_id in appstream_ids or ():
        value = str(appstream_id or "").strip()
        key = value.casefold()
        if not value or key in seen:
            continue
        seen.add(key)
        clean_ids.append(value)

    if not clean_ids:
        return []

    catalog = _runtime_catalog(scripts_dir, curated_entries, category_paths)
    result = []
    for appstream_id in clean_ids:
        entry = catalog.find_by_id(appstream_id.casefold())
        if entry is not None:
            result.append(entry)
    return _enrich_nix_entries(result)



def get_installed_entries(
    scripts_dir,
    native_packages,
    flatpak_ids,
    executed_names=(),
    snap_names=None,
    curated_entries=None,
    category_paths=None,
    homebrew_names=None,
):
    """Materialize only AppStream entries matching observed/Registry installs."""
    if snap_names is None or homebrew_names is None:
        from . import installed_packages

        snapshot = installed_packages.snapshot()
        if snap_names is None:
            snap_names = snapshot.get("snap", ())
        if homebrew_names is None:
            homebrew_names = snapshot.get("homebrew", ())
    return _enrich_nix_entries(
        list(
            _runtime_catalog(scripts_dir, curated_entries, category_paths).installed_entries(
                sorted({str(value) for value in (native_packages or ()) if str(value).strip()}),
                sorted({str(value) for value in (flatpak_ids or ()) if str(value).strip()}),
                sorted({str(value) for value in (executed_names or ()) if str(value).strip()}),
                sorted({str(value) for value in (snap_names or ()) if str(value).strip()}),
                sorted({str(value) for value in (homebrew_names or ()) if str(value).strip()}) if homebrew_catalog.enabled() else [],
            )
        )
    )


class HomebrewEntriesView:
    """Keep a generation alive and decode only requested category slices."""
    def __init__(self, catalog, excluded=()):
        self._catalog = catalog
        self._excluded = tuple(sorted({
            str(value).strip().casefold()
            for value in (excluded or ())
            if str(value).strip()
        }))
        self._length = int(
            catalog.homebrew_filtered_entry_count(list(self._excluded))
            if self._excluded
            else catalog.category_entry_count("homebrew")
        )

    def __len__(self):
        return self._length

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(self._length)
            if step != 1:
                return [self[index] for index in range(start, stop, step)]
            if stop <= start:
                return []
            if self._excluded:
                return self._catalog.homebrew_filtered_entry_slice(
                    list(self._excluded), start, stop - start
                )
            return self._catalog.category_entry_slice("homebrew", start, stop - start)
        import operator
        index = operator.index(key)
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError(index)
        if self._excluded:
            return self._catalog.homebrew_filtered_entry_slice(
                list(self._excluded), index, 1
            )[0]
        return self._catalog.category_entry_slice("homebrew", index, 1)[0]


def get_homebrew_entries():
    """Browse the independent Homebrew category in the current runtime context."""
    if not homebrew_catalog.enabled():
        return []
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    catalog = _runtime_catalog(scripts_dir, curated_entries, category_paths)
    return HomebrewEntriesView(catalog)


def _installed_homebrew_names():
    """Return the current installed Homebrew formula names."""
    if not homebrew_catalog.enabled():
        return []
    from . import installed_packages

    return sorted(
        {
            str(value).strip()
            for value in (installed_packages.snapshot().get("homebrew") or ())
            if str(value).strip()
        }
    )


def get_homebrew_available_entries():
    """Browse Homebrew entries excluding the ones in the Installed tab."""
    if not homebrew_catalog.enabled():
        return []
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    catalog = _runtime_catalog(scripts_dir, curated_entries, category_paths)
    return HomebrewEntriesView(catalog, _installed_homebrew_names())


def get_installed_homebrew_entries():
    """Materialize only installed Homebrew formulae for the Installed tab."""
    if not homebrew_catalog.enabled():
        return []
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    names = _installed_homebrew_names()
    if not names:
        return []
    scripts_dir, curated_entries, category_paths = context
    return list(
        _runtime_catalog(scripts_dir, curated_entries, category_paths)
        .installed_entries([], [], [], [], names)
    )


def search_homebrew_entries(query, fuzzy=False):
    """Search only Homebrew in Rust, converting only matching entries."""
    if not homebrew_catalog.enabled():
        return []
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    catalog = _runtime_catalog(scripts_dir, curated_entries, category_paths)
    if fuzzy:
        return list(
            catalog.search_fuzzy(
                str(query or ""), "new", "official", "homebrew"
            )
        )
    # Rust catalog search first (direct/fuzzy).
    results = list(catalog.search(str(query or ""), "new", "official", "homebrew"))
    if results:
        return results
    # When fuzzy is False and catalog yields no results, fall back to tap search.
    return homebrew_catalog.search_tap_entries(query)


def _nix_catalog_index():
    """Return the Rust Nix catalog for the current snapshot and setup."""
    path = nix_catalog.cached_path()
    scopes = nix_catalog.scopes() if path else []
    if not path or not scopes:
        return None
    categories, nixos = nix_catalog.catalog_metadata()
    category_signature = (
        nix_metadata.index_category_fingerprint(categories)
        if nixos
        else "unavailable"
    )
    key = (
        os.fspath(path),
        tuple(scopes),
        nix_catalog.fingerprint(),
        category_signature,
        nixos,
    )
    with _CACHE_LOCK:
        cached = _NIX_RUNTIME_CACHE.get(key)
        if cached is not None:
            return cached
    catalog = _catalog_rs.NixCatalog(
        os.fspath(path),
        list(scopes),
        json.dumps(
            categories,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
        nixos,
    )
    with _CACHE_LOCK:
        _NIX_RUNTIME_CACHE.clear()
        _NIX_RUNTIME_CACHE[key] = catalog
    return catalog


def warm_nix_runtime_catalog():
    """Build and cache the Rust catalog used by Nix category views.

    Category browsing uses its own generation cache (``_NIX_RUNTIME_CACHE``)
    because it is also keyed by the selected scopes and API category map. The
    startup/refresh worker warms it so the first Nix category entry never
    constructs a 23k-package catalog on the GTK thread.
    """
    try:
        _nix_catalog_index()
        # Warm the composed exclusion set (service-backed attributes, wrapper
        # variants and installed rows) so the first category view does not
        # build it on the GTK thread.
        _nix_package_excluded(include_installed=True)
    except Exception:
        pass


nix_catalog.register_catalog_warmer(warm_nix_runtime_catalog)


class NixEntriesView:
    """Keep a generation alive and decode only requested category slices."""
    def __init__(self, catalog, excluded=()):
        self._catalog = catalog
        self._excluded = tuple(sorted({
            str(value).strip().casefold()
            for value in (excluded or ())
            if str(value).strip()
        }))
        self._length = int(
            catalog.filtered_entry_count(list(self._excluded))
            if self._excluded
            else len(catalog)
        )

    def __len__(self):
        return self._length

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(self._length)
            if step != 1:
                return [self[index] for index in range(start, stop, step)]
            if stop <= start:
                return []
            if self._excluded:
                entries = self._catalog.filtered_entry_slice(
                    list(self._excluded), start, stop - start
                )
            else:
                entries = self._catalog.entry_slice(start, stop - start)
            return [nix_metadata.enrich_index(entry) for entry in entries]
        import operator
        index = operator.index(key)
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError(index)
        if self._excluded:
            entry = self._catalog.filtered_entry_slice(
                list(self._excluded), index, 1
            )[0]
        else:
            entry = self._catalog.entry_slice(index, 1)[0]
        return nix_metadata.enrich_index(entry)


def _nix_package_excluded(include_installed=False):
    """Attributes hidden from a Nix package list.

    ``package`` tabs exclude every service-backed attribute (it belongs to the
    Services tab), plugin wrapper rows and service levels unavailable here.
    """
    from . import installed_packages, nix_services

    excluded = {name.casefold() for name in nix_extensions.catalog_wrappers()}
    excluded.update(
        name.casefold() for name in nix_services.unavailable_service_attrs()
    )
    excluded.update(
        name.casefold() for name in nix_services.available_service_attrs()
    )
    if include_installed:
        excluded.update(
            str(value).strip().casefold()
            for value in (installed_packages.snapshot().get("nix") or ())
            if str(value).strip()
        )
    return excluded


def get_nix_service_entries():
    """Materialize every Nix service available at a manageable scope."""
    from . import nix_services

    return [
        nix_metadata.enrich_index(entry)
        for entry in nix_services.service_catalog_entries()
    ]


def get_available_nix_service_entries():
    """Materialize Nix services excluding the ones in the Installed tab."""
    from . import nix_services

    installed = set()
    for scope in nix_services.SERVICE_SCOPES:
        installed.update(nix_services.installed_services(scope))
    return [
        entry
        for entry in get_nix_service_entries()
        if str(entry.get("nix_name") or "") not in installed
    ]


def get_nix_hardware_entries():
    """Materialize every NixOS hardware module available on this host."""
    from . import nix_hardware

    return [
        nix_metadata.enrich_index(entry)
        for entry in nix_hardware.hardware_catalog_entries()
    ]


def get_available_nix_hardware_entries():
    """Materialize NixOS hardware excluding the ones in the Installed tab."""
    from . import nix_hardware

    installed = nix_hardware.installed_hardware()
    return [
        entry
        for entry in get_nix_hardware_entries()
        if str(entry.get("nix_name") or "") not in installed
    ]


def get_nix_entries(kind="package"):
    """Browse Nix packages, services or hardware in the current setup."""
    if kind == "service":
        return get_nix_service_entries()
    if kind == "hardware":
        return get_nix_hardware_entries()
    catalog = _nix_catalog_index()
    if catalog is None:
        return []
    return NixEntriesView(catalog, sorted(_nix_package_excluded()))


def get_available_nix_entries(kind="package"):
    """Browse Nix packages/services/hardware excluding installed rows."""
    if kind == "service":
        return get_available_nix_service_entries()
    if kind == "hardware":
        return get_available_nix_hardware_entries()
    catalog = _nix_catalog_index()
    if catalog is None:
        return []
    return NixEntriesView(
        catalog, sorted(_nix_package_excluded(include_installed=True))
    )


def _nix_service_search_score(entry, query):
    attr = str(entry.get("nix_name") or "").casefold()
    name = str(entry.get("name") or "").casefold()
    description = str(entry.get("description") or "").casefold()
    score = 0
    if attr == query:
        score += 100
    elif attr.startswith(query):
        score += 80
    elif query in attr:
        score += 60
    if name == query:
        score += 95
    elif name.startswith(query):
        score += 75
    elif query in name:
        score += 55
    if query in description:
        score += 30
    if score > 0 and len(attr) < 20:
        score += 5
    return score


def _nix_entry_fuzzy_score(entry, prepared):
    """Score one Nix service/hardware entry with the shared fuzzy matcher."""
    return prepared.score_identity(
        (
            (str(entry.get("nix_name") or ""), 100),
            (str(entry.get("name") or ""), 95),
        ),
        str(entry.get("description") or ""),
    )


def _search_nix_services(query, excluded, fuzzy=False):
    """Return service-only entries matching a query (empty lists all)."""
    term = str(query or "").strip().casefold()
    prepared = fuzzy_search.FuzzyQuery(term) if fuzzy else None
    if prepared is not None and not prepared.eligible:
        return []
    results = []
    for entry in get_nix_service_entries():
        attr = str(entry.get("nix_name") or "").casefold()
        if not attr or attr in excluded:
            continue
        if not term:
            score = 100
        elif prepared is not None:
            score = _nix_entry_fuzzy_score(entry, prepared)
        else:
            score = _nix_service_search_score(entry, term)
        if score > 0:
            results.append((entry, score))
    results.sort(
        key=lambda item: (
            -item[1],
            str(item[0].get("name") or item[0].get("nix_name") or "").casefold(),
        )
    )
    return results


def _nix_hardware_search_score(entry, query):
    attr = str(entry.get("nix_name") or "").casefold()
    name = str(entry.get("name") or "").casefold()
    description = str(entry.get("description") or "").casefold()
    score = 0
    if attr == query:
        score += 100
    elif attr.startswith(query):
        score += 80
    elif query in attr:
        score += 60
    if name == query:
        score += 95
    elif name.startswith(query):
        score += 75
    elif query in name:
        score += 55
    if query in description:
        score += 30
    if score > 0 and len(attr) < 20:
        score += 5
    return score


def _search_nix_hardware(query, fuzzy=False):
    """Return hardware entries matching a query (empty lists all)."""
    term = str(query or "").strip().casefold()
    prepared = fuzzy_search.FuzzyQuery(term) if fuzzy else None
    if prepared is not None and not prepared.eligible:
        return []
    results = []
    for entry in get_nix_hardware_entries():
        if not term:
            score = 100
        elif prepared is not None:
            score = _nix_entry_fuzzy_score(entry, prepared)
        else:
            score = _nix_hardware_search_score(entry, term)
        if score > 0:
            results.append((entry, score))
    results.sort(
        key=lambda item: (
            -item[1],
            str(item[0].get("name") or item[0].get("nix_name") or "").casefold(),
        )
    )
    return results


def search_nix_entries(query, kind=None, fuzzy=False):
    """Search the Nix catalog, optionally restricted to one collection.

    Plugin packages are hidden from the catalog; a query matching an extension
    name resolves to its host application instead. Packages whose only service
    level is unavailable on this host are hidden too. A query starting with
    ``service.`` searches only service-backed entries and ``hardware.`` only
    NixOS hardware entries, regardless of ``kind``. ``fuzzy`` selects the
    typo-tolerant fallback and must only follow a direct search with no hits.
    """
    target = str(query or "").strip().casefold()
    if target.startswith("hardware.") or kind == "hardware":
        hardware_query = (
            target[len("hardware.") :]
            if target.startswith("hardware.")
            else target
        )
        return _search_nix_hardware(hardware_query, fuzzy=fuzzy)
    service_query = (
        target[len("service.") :] if target.startswith("service.") else target
    )
    if target.startswith("service.") or kind == "service":
        excluded = {
            name.casefold() for name in nix_extensions.catalog_wrappers()
        }
        return _search_nix_services(service_query, excluded, fuzzy=fuzzy)

    catalog = _nix_catalog_index()
    if catalog is None:
        return []
    excluded = _nix_package_excluded()
    results = []
    seen = set()
    seen_ids = set()
    package_results = catalog.search_fuzzy(target) if fuzzy else catalog.search(target)
    for info, score in package_results:
        attr = str(info.get("nix_name") or "").casefold()
        if attr and attr in excluded:
            continue
        results.append((nix_metadata.enrich_index(info), score))
        if attr:
            seen.add(attr)
        entry_id = str(info.get("appstream_id") or "")
        if entry_id:
            seen_ids.add(entry_id)
    for host, score in nix_extensions.search_extensions(target, fuzzy=fuzzy):
        key = host.casefold()
        if key in seen:
            continue
        entry = catalog.find_by_attr(host)
        if entry is None:
            entry = find_appstream_entry_by_nix_attr(host)
        if entry is None:
            continue
        entry_id = str(entry.get("appstream_id") or "")
        if entry_id and entry_id in seen_ids:
            continue
        if str(entry.get("appstream_source") or "") == "nix":
            entry = nix_metadata.enrich_index(entry)
        else:
            entry = nix_metadata.enrich(entry)
        results.append((entry, score))
        seen.add(key)
        if entry_id:
            seen_ids.add(entry_id)
    return results


def find_nix_entry(attr):
    """Resolve one Nix package attribute or service for URI/app-page callers."""
    value = str(attr or "").strip()
    catalog = _nix_catalog_index()
    if catalog is not None:
        entry = catalog.find_by_attr(value)
        if entry is not None:
            return nix_metadata.enrich(entry)
    from . import nix_hardware, nix_services

    if nix_services.service_for_name(value) is not None:
        for entry in get_nix_service_entries():
            if str(entry.get("nix_name") or "") == value:
                return nix_metadata.enrich(entry)
    if nix_hardware.hardware_for_name(value) is not None:
        for entry in get_nix_hardware_entries():
            if str(entry.get("nix_name") or "") == value:
                return nix_metadata.enrich(entry)
    return None


def find_appstream_entry_by_nix_attr(attr):
    """Return the shared catalog entry that owns one nixpkgs attribute.

    This is how a plugin-name search resolves to the host application card
    (merged AppStream entry when one exists) instead of the plugin package.
    """
    value = str(attr or "").strip()
    if not value:
        return None
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return None
    scripts_dir, curated_entries, category_paths = context
    try:
        entry = _runtime_catalog(
            scripts_dir, curated_entries, category_paths
        ).find_by_nix_package(value)
    except Exception:
        entry = None
    return nix_metadata.enrich_index(entry) if entry is not None else None


def get_appimage_entries(relative_category=""):
    """Source-specific AppImage entries under one relative category prefix."""
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    return list(_runtime_catalog(scripts_dir, curated_entries, category_paths)
                .appimage_entries_for_category(
                    str(relative_category or "").strip("/"),
                    os.path.realpath(scripts_dir),
                ))

def get_appimage_subcategories(relative_category=""):
    """Populated child AppImage category paths under one relative prefix.

    Computed Rust-side from the compact entries: no payload decoding, so the
    sidebar can rebuild the tree on every refresh.
    """
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    return list(_runtime_catalog(scripts_dir, curated_entries, category_paths)
                .appimage_subcategory_paths(
                    str(relative_category or "").strip("/"),
                    os.path.realpath(scripts_dir),
                ))

def get_native_entries(relative_category=""):
    """AppStream-backed native entries under one relative category prefix."""
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    entries = _runtime_catalog(scripts_dir, curated_entries, category_paths) \
        .native_entries_for_category(
            str(relative_category or "").strip("/"),
            os.path.realpath(scripts_dir),
        )
    return [native_entry_with_source_options(entry) for entry in entries]


def get_native_subcategories(relative_category=""):
    """Populated child native category paths under one relative prefix."""
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    return list(
        _runtime_catalog(scripts_dir, curated_entries, category_paths)
        .native_subcategory_paths(
            str(relative_category or "").strip("/"),
            os.path.realpath(scripts_dir),
        )
    )


def search_native_entries(query, fuzzy=False, max_per_category=0):
    """Search AppStream native offers, promoting each result's native option."""
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    catalog = _runtime_catalog(scripts_dir, curated_entries, category_paths)
    if fuzzy:
        results = catalog.search_fuzzy(
            str(query or ""),
            "new",
            "official",
            included_sources=["native"],
        )
    elif max_per_category > 0:
        results = catalog.search_ranked(
            str(query or ""),
            "new",
            "official",
            int(max_per_category),
            included_sources=["native"],
        )
    else:
        results = catalog.search(
            str(query or ""),
            "new",
            "official",
            included_sources=["native"],
        )
    return [
        (native_entry_with_source_options(info), int(score))
        for info, score in results
    ]


def search_appimage_entries(query, fuzzy=False):
    """Search only AppImage offers, preserving the Rust ranking."""
    with _CACHE_LOCK:
        context = _LAST_LOAD_CONTEXT
    if context is None:
        return []
    scripts_dir, curated_entries, category_paths = context
    catalog = _runtime_catalog(scripts_dir, curated_entries, category_paths)
    if fuzzy:
        return list(
            catalog.search_fuzzy(
                str(query or ""), "new", "official", "appimage"
            )
        )
    return list(catalog.search(str(query or ""), "new", "official", "appimage"))
