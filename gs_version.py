"""Single version string for CLI, GUI, and GitHub auto-update."""

__version__ = "1.5.40"
GITHUB_OWNER = "trevlars"
GITHUB_REPO = "GabeSphere-Companion-Tool"
GITHUB_RELEASES_API = (
    f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases"
)
GITHUB_LATEST_API = GITHUB_RELEASES_API + "/latest"
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"

# Download names from 1.5.40 on. The earlier names stay recognised: a copy saved
# under one keeps that file name on disk, and older releases still carry them.
WINDOWS_EXE_NAME = "GabeSphereCompanionTool.exe"
WINDOWS_EXE_LEGACY_NAMES = ("GamesphereImportTool.exe",)
APPIMAGE_RELEASE_NAME = "GabeSphere-Companion-Tool-x86_64.AppImage"
APPIMAGE_LEGACY_NAMES = (
    "GameSphere-Import-Tool-x86_64.AppImage",
    "GameSphere-Import-Tool.AppImage",
)
FLATPAK_BUNDLE_NAME = "GabeSphere-Companion-Tool.flatpak"
FLATPAK_BUNDLE_LEGACY_NAME = "io.github.trevlars.GamesphereImportTool.flatpak"
