"""Validate locally built artifacts without running the EXE or touching user data."""

import argparse
import hashlib
import marshal
from pathlib import Path
import re

from PyInstaller.archive.readers import CArchiveReader

if __package__:
    from .orbit_build import CONTENTS, OUTPUT, WEB_FILES
else:
    from orbit_build import CONTENTS, OUTPUT, WEB_FILES


ROOT = Path(__file__).resolve().parents[1]
MODULES = ("routewatch", "standalone.mode", "standalone.windows_tun", "standalone.takeover", "standalone.backend", "standalone.engine", "standalone.live", "standalone.desktop",
           "standalone.sources", "standalone.flcache", "standalone.proxy", "main", "monitor", "app_rules", "app_routes", "app_routes_ui", "app_connections", "app_traffic", "traffic_watch",
           "diagnostics", "egress_probe", "leakguard", "quality", "quality_feedback", "all_nodes", "catalog_probe", "exit_regions",
           "desk_preferences", "inventory_grid", "landing", "local_provider", "standalone.poolset",
           "subscription_strip", "classic_multisub", "system_proxy", "traffic_panel",
           "standalone.group_plan", "standalone.policy_scope", "standalone.offline_check", "standalone.preflight",
           "flclash_setup", "config_store", "update_guard", "ui_kit", "surface_art", "file_ops",
           "observations", "route_insights", "overview", "overview_state", "subscription_summary", "github_cli", "tun_policy", "network_care", "recovery")
MODULES += ("network_rescue", "network_watch", "probe_recheck", "service_evidence", "source_priority",
            "standalone.capture_center", "standalone.source_groups", "standalone.subscription_update",
            "standalone.startup_review", "standalone.probe_copies",
            "standalone.session_pairs", "standalone.pair_policy", "standalone.pair_tools",
            "standalone.startup_health", "standalone.capture_errors", "standalone.resident",
            "switching", "resident_sources", "resident_priority", "priority_feedback", "flclash_runtime",
            "flclash_tray", "windows_listeners",
            "classic_region_sources", "orbit_home", "orbit_art", "orbit_chart", "orbit_picker", "orbit_panels",
            "orbit_protocol", "orbit_view", "orbit_series", "motion_timing", "page_motion", "page_deck")
SCRIPT = "installer/FlClash双出站覆写脚本.js"


def verify_dashboard(archive, members):
    for name in WEB_FILES:
        key = 'assets/dashboard/' + name
        if key not in members or archive.extract(members[key]) != (ROOT / key).read_bytes():
            raise ValueError(f"Missing or stale dashboard file: {name}")
    expected = {Path(key).name: digest for key, digest in CONTENTS.items()}
    expected[OUTPUT] = sha256(ROOT / 'build' / 'orbit-host' / OUTPUT)
    for name, digest in expected.items():
        key = 'orbit-host/' + name
        if key not in members or hashlib.sha256(archive.extract(members[key])).hexdigest() != digest:
            raise ValueError(f"Missing or stale OrbitView file: {name}")


def verify_binary(binary):
    """Compare source and code objects in this build's interpreter, including nested functions."""
    archive = CArchiveReader(str(binary))
    members = {name.replace("\\", "/"): name for name in archive.toc}
    unexpected = [name for name in members if name != "standalone/assets/routes.json" and Path(name).suffix.lower() in
                  {".sqlite", ".db", ".log", ".json", ".yaml", ".yml", ".env"}]
    if unexpected:
        raise ValueError(f"Unexpected data files in executable: {len(unexpected)}")
    verify_dashboard(archive, members)
    if archive.extract(members[SCRIPT]) != (ROOT / SCRIPT).read_bytes():
        raise ValueError("Bundled override differs from installer source")
    rescue = "installer/RouteWatchRescue.ps1"
    if archive.extract(members[rescue]) != (ROOT / rescue).read_bytes():
        raise ValueError("Bundled rescue tool differs from installer source")
    for filename in ("google.png", "openai.png", "muse.png", "LICENSE-lobe-icons.txt"):
        asset = "assets/brands/" + filename
        if asset not in members or archive.extract(members[asset]) != (ROOT / asset).read_bytes():
            raise ValueError(f"Missing or stale service artwork: {filename}")
    for filename in ("pacific.webp", "asia.webp", "NOTICE.txt"):
        asset = "assets/orbit/" + filename
        if asset not in members or archive.extract(members[asset]) != (ROOT / asset).read_bytes():
            raise ValueError(f"Missing or stale Orbit artwork: {filename}")
    for filename in ("routes.json", "Mihomo-LICENSE.txt", "NOTICE.txt"):
        asset = "standalone/assets/" + filename
        if archive.extract(members[asset]) != (ROOT / asset).read_bytes():
            raise ValueError(f"Stale independent asset: {filename}")
    if hashlib.sha256(archive.extract(members["standalone/bin/mihomo.exe"])).hexdigest() != sha256(
            ROOT / "work/standalone/upstream/mihomo.exe"):
        raise ValueError("Bundled engine differs from the verified Windows core")
    pyz = archive.open_embedded_archive("PYZ.pyz")
    for name in MODULES:
        # Only local, just-built PyInstaller archives from our build pipeline are trusted here.
        actual = marshal.loads(archive.extract("routewatch")) if name == "routewatch" else pyz.extract(name)
        if actual is None:
            raise ValueError(f"Missing product module: {name}")
        expected = compile((ROOT / (name.replace(".", "/") + ".py")).read_bytes(), actual.co_filename, "exec",
                           dont_inherit=True, optimize=0)
        if expected != actual:
            raise ValueError(f"Stale product module: {name}")
    print(f"OK: {len(MODULES)} compiled modules, exact override, icons and dashboard payload, no user data files")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def application_version():
    source = (ROOT / "monitor.py").read_text(encoding="utf-8-sig")
    versions = re.findall(r"""^APP_VERSION\s*=\s*["']([\d.]+)["']""", source, re.M)
    if len(versions) != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", versions[0]):
        raise ValueError("Expected one numeric monitor.APP_VERSION")
    if any(int(part) > 65535 for part in versions[0].split(".")):
        raise ValueError("monitor.APP_VERSION exceeds the Windows version field size")
    return versions[0]


def application_resource():
    """Give the installed EXE and the portable copy the same Explorer details."""
    from PyInstaller.utils.win32 import versioninfo as vi
    version = application_version()
    fixed = (*map(int, version.split(".")), 0)
    fields = {
        "FileDescription": "FlClash 节点监控",
        "ProductName": "FlClash 节点监控",
        "InternalName": "FlClashMonitor",
        "OriginalFilename": "FlClashMonitor.exe",
        "FileVersion": version,
        "ProductVersion": version,
    }
    return vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(filevers=fixed, prodvers=fixed),
        kids=[
            vi.StringFileInfo([vi.StringTable("080404B0", [
                vi.StringStruct(key, value) for key, value in fields.items()
            ])]),
            vi.VarFileInfo([vi.VarStruct("Translation", [0x0804, 1200])]),
        ],
    )


def setup_version(path):
    # Read the fixed version of either EXE without launching it.
    import pefile
    with pefile.PE(str(path), fast_load=True) as image:
        image.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']])
        info = getattr(image, 'VS_FIXEDFILEINFO', [])
        if len(info) != 1:
            raise ValueError(f"Missing or ambiguous EXE version in {Path(path).name}")
        fixed = info[0]
        ms, ls = fixed.ProductVersionMS, fixed.ProductVersionLS
        if (ms, ls) != (fixed.FileVersionMS, fixed.FileVersionLS):
            raise ValueError(f"Inconsistent file and product versions in {Path(path).name}")
        return ms >> 16, ms & 65535, ls >> 16, ls & 65535


def check_versions(version, setup):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid release version")
    # verify_binary already compared the packaged monitor module to this source.
    if application_version() != version:
        raise ValueError("Release version differs from monitor.APP_VERSION")
    if setup_version(setup) != (*map(int, version.split(".")), 0):
        raise ValueError("Setup EXE version differs from release")


def verify_release(binary, version):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid release version")
    release = ROOT / "release"
    artifacts = [release / f"FlClashMonitor-{kind}-v{version}.exe" for kind in ("Setup", "Portable")]
    check_versions(version, artifacts[0])
    if setup_version(artifacts[1]) != (*map(int, version.split(".")), 0):
        raise ValueError("Portable EXE version differs from release")
    digests = [sha256(path) for path in artifacts]
    if digests[1] != sha256(binary) or digests[0] == digests[1]:
        raise ValueError("Incorrect release artifact pairing")
    manifest = release / f"FlClashMonitor-v{version}-SHA256SUMS.txt"
    lines = [f"{digest}  {path.name}\n" for digest, path in zip(digests, artifacts, strict=True)]
    manifest.write_text("".join(lines), encoding="ascii", newline="\n")
    print("".join(lines), end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--release-version")
    args = parser.parse_args()
    verify_binary(args.binary)
    if args.release_version:
        verify_release(args.binary, args.release_version)
