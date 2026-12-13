#!/usr/bin/env bash
set -euo pipefail

if [[ "$#" -lt 2 ]]; then
    echo "Usage: $0 <download_url> <asset_name> [--type <type>] [--label <label>] [--dry-run]"
    exit 1
fi

DOWNLOAD_URL="$1"
ASSET_NAME="$2"
shift 2

ENTRY_TYPE=""
ENTRY_LABEL=""
DRY_RUN=false
INDI_3RDPARTY_JSON_PATH="${INDI_3RDPARTY_JSON_PATH:-/home/pi/Documents/INDI/3rdparty.json}"
PINS_REPOSITORY_LOCK="${PINS_REPOSITORY_LOCK:-/run/lock/pins-repository.lock}"
export PINS_INDI_INSTALL_LOG_DIR="${PINS_INDI_INSTALL_LOG_DIR:-/var/log/pins-indi-install}"
INSTALL_HELPER="$(dirname "$0")/pins-indi-install.py"

while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --type)
            ENTRY_TYPE="${2:-}"
            if [[ -z "$ENTRY_TYPE" ]]; then
                echo "--type requires a value"
                exit 1
            fi
            shift 2
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --label)
            ENTRY_LABEL="${2:-}"
            if [[ -z "$ENTRY_LABEL" ]]; then
                echo "--label requires a value"
                exit 1
            fi
            shift 2
            ;;
        *)
            echo "Unknown argument: $1"
            exit 1
            ;;
    esac
done

if [[ "$ASSET_NAME" != *.deb ]]; then
    echo "Only .deb assets are supported"
    exit 1
fi

normalized_name=$(echo "$ASSET_NAME" | tr '[:upper:]' '[:lower:]')
if [[ "$normalized_name" == *dbgsym* || "$normalized_name" == *-dbg_* || "$normalized_name" == *_dbg_* || "$normalized_name" == *-dbg.deb || "$normalized_name" == *_dbg.deb ]]; then
    echo "Refusing debug package: $ASSET_NAME"
    exit 1
fi

PACKAGE_NAME="${ASSET_NAME%%_*}"
if [[ -z "$PACKAGE_NAME" ]]; then
    echo "Unable to determine package name from asset: $ASSET_NAME"
    exit 1
fi

# Same lock as the system upgrade, the repository channel switch and plugin
# installs: only one PINS package operation may change dpkg at a time.
exec 9>"$PINS_REPOSITORY_LOCK"
if ! flock -n 9; then
    echo "Another PINS package operation is running; try again when it has finished."
    echo "PINS_INDI_INSTALL_RESULT outcome=blocked code=INDI_INSTALL_BUSY"
    exit 36
fi
export DEBIAN_FRONTEND=noninteractive
# APT output is parsed by the helper; keep it in a fixed language.
export LC_ALL=C LANG=C

# Validates the URL (GitHub writes '+' as %2B), downloads the package and the
# release packages it depends on, simulates the APT transaction, refuses
# removals and protected changes, installs once and verifies dpkg's state.
HELPER_ARGS=(install --url "$DOWNLOAD_URL" --asset "$ASSET_NAME")
if [[ "$DRY_RUN" == "true" ]]; then
    HELPER_ARGS+=(--dry-run)
fi
HELPER_RC=0
python3 "$INSTALL_HELPER" "${HELPER_ARGS[@]}" || HELPER_RC=$?
if [[ "$HELPER_RC" -ne 0 ]]; then
    echo "Installation failed: $ASSET_NAME (exit code $HELPER_RC). Details: $PINS_INDI_INSTALL_LOG_DIR/report.json"
    exit "$HELPER_RC"
fi
if [[ "$DRY_RUN" == "true" ]]; then
    echo "Dry run completed: $ASSET_NAME"
    exit 0
fi

echo "Updating INDI 3rdparty registry at $INDI_3RDPARTY_JSON_PATH..."
if ! python3 - "$INDI_3RDPARTY_JSON_PATH" "$PACKAGE_NAME" "$ENTRY_TYPE" "$ENTRY_LABEL" <<'PY'
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from typing import Optional

json_path = sys.argv[1]
package_name = sys.argv[2]
entry_type = (sys.argv[3] or "").strip()
entry_label = (sys.argv[4] or "").strip()

allowed_types = {
    "camera",
    "filterwheel",
    "flatpanel",
    "focuser",
    "rotator",
    "switches",
    "telescope",
    "weather",
}

aliases = {
    "cameras": "camera",
    "ccd": "camera",
    "ccds": "camera",
    "filterwheels": "filterwheel",
    "flatpanels": "flatpanel",
    "focusers": "focuser",
    "rotators": "rotator",
    "switch": "switches",
    "telescopes": "telescope",
}

driver_type_suffixes = {
    "camera": ("ccd", "camera"),
    "filterwheel": ("wheel", "filterwheel"),
    "flatpanel": ("flat", "flatpanel", "lightbox", "light", "dustcap"),
    "focuser": ("focus", "focuser"),
    "rotator": ("rotator",),
    "switches": ("switch", "aux"),
    "telescope": ("mount", "telescope"),
    "weather": ("weather", "meteo", "gps"),
}


def normalize_type(value: str) -> str:
    candidate = aliases.get(value.strip().lower(), value.strip().lower())
    if candidate not in allowed_types:
        raise ValueError(
            f"Invalid type '{value}'. Allowed: {', '.join(sorted(allowed_types))}"
        )
    return candidate


def type_from_group(group_raw: str) -> str:
    g = (group_raw or "").strip().lower()
    g = g.replace("-", " ").replace("_", " ")

    if "camera" in g or "ccd" in g:
        return "camera"
    if "filter" in g:
        return "filterwheel"
    if "flat" in g or "light" in g or "dust" in g:
        return "flatpanel"
    if "focuser" in g:
        return "focuser"
    if "rotator" in g:
        return "rotator"
    if "weather" in g:
        return "weather"
    if "telescope" in g or "mount" in g:
        return "telescope"
    return "switches"


def type_from_driver_name(driver_name: str) -> str:
    n = driver_name.strip().lower()

    if any(token in n for token in ("ccd", "camera", "asi", "qhy", "svbony", "gphoto")):
        return "camera"
    if any(token in n for token in ("filter", "wheel")):
        return "filterwheel"
    if any(token in n for token in ("flat", "dust", "lightbox", "light")):
        return "flatpanel"
    if "focuser" in n or "focus" in n:
        return "focuser"
    if "rotator" in n:
        return "rotator"
    if "weather" in n or "meteo" in n:
        return "weather"
    if any(
        token in n
        for token in (
            "lx200",
            "mount",
            "telescope",
            "synscan",
            "nexstar",
            "temma",
            "gemini",
            "ioptron",
            "onstep",
            "starbook",
            "eq",
            "pmc8",
            "teenastro",
        )
    ):
        return "telescope"
    return "switches"


def label_from_driver_name(driver_name: str) -> str:
    base = driver_name.strip()
    if base.startswith("indi_"):
        base = base[5:]
    base = base.strip("_")
    if not base:
        return driver_name
    if "_" in base:
        return " ".join(part.upper() for part in base.split("_") if part)
    return base.upper()


def is_supported_driver_name(driver_name: str) -> bool:
    n = driver_name.strip().lower()
    return bool(n)


def package_hint_tokens(package_name_raw: str) -> list[str]:
    n = package_name_raw.strip().lower()
    if n.startswith("indi-"):
        n = n[5:]

    n = n.replace("3rdparty", "")
    for suffix in ("base", "driver", "drivers", "plugin", "plugins"):
        if n.endswith(suffix):
            n = n[: -len(suffix)]

    tokens: list[str] = []
    for token in re.split(r"[^a-z0-9]+", n):
        t = token.strip()
        if len(t) >= 3:
            tokens.append(t)
    return sorted(set(tokens))


def filter_entries_by_package_hint(
    package_name_raw: str,
    entries: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    tokens = package_hint_tokens(package_name_raw)
    if not tokens:
        return entries

    filtered: list[tuple[str, str, str]] = []
    for name, label, dtype in entries:
        normalized = name.lower().replace("indi_", "")
        if any(token in normalized for token in tokens):
            filtered.append((name, label, dtype))

    if filtered:
        return filtered
    return entries


def list_package_files(pkg: str) -> list[str]:
    proc = subprocess.run(
        ["dpkg-query", "-L", pkg],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []

    result: list[str] = []
    for line in proc.stdout.splitlines():
        path = line.strip()
        if path and os.path.exists(path):
            result.append(path)
    return sorted(set(result))


def list_package_xml_files(pkg_files: list[str]) -> list[str]:
    result: list[str] = []
    for path in pkg_files:
        if path.endswith(".xml") and "/usr/share/indi/" in path:
            result.append(path)
    return sorted(set(result))


def list_package_driver_binaries(pkg_files: list[str]) -> list[str]:
    known_non_driver_bins = {
        "indi_eval",
        "indi_getprop",
        "indi_setprop",
    }

    result: list[str] = []
    for path in pkg_files:
        basename = os.path.basename(path)
        if not basename.startswith("indi_"):
            continue
        if basename in known_non_driver_bins:
            continue
        if "." in basename:
            continue
        if not os.path.isfile(path):
            continue
        if not os.access(path, os.X_OK):
            continue
        result.append(path)
    return sorted(set(result))


def resolve_xml_driver_name(
    xml_name: str,
    dtype: str,
    binary_names: set[str],
) -> tuple[str, Optional[str]]:
    if xml_name in binary_names:
        return xml_name, None

    prefix = f"{xml_name.lower()}_"
    candidates = sorted(name for name in binary_names if name.lower().startswith(prefix))
    if not candidates:
        return xml_name, None

    suffixes = driver_type_suffixes.get(dtype, ())
    preferred: list[str] = []
    for candidate in candidates:
        tail = candidate.lower()[len(prefix):]
        if any(tail == suffix or tail.startswith(f"{suffix}_") for suffix in suffixes):
            preferred.append(candidate)

    if len(preferred) == 1:
        return preferred[0], xml_name
    if len(candidates) == 1:
        return candidates[0], xml_name
    return xml_name, None


def discover_drivers(pkg: str) -> tuple[list[tuple[str, str, str]], list[str], list[str], list[str], list[tuple[str, str]]]:
    pkg_files = list_package_files(pkg)
    discovered_from_xml: list[tuple[str, str, str]] = []
    discovered_from_bins: list[tuple[str, str, str]] = []
    ignored_unsupported_names: list[str] = []
    xml_aliases: list[tuple[str, str]] = []
    xml_files = list_package_xml_files(pkg_files)
    bin_files = list_package_driver_binaries(pkg_files)
    bin_names = {os.path.basename(path).strip() for path in bin_files}

    for xml_path in xml_files:
        try:
            root = ET.parse(xml_path).getroot()
        except Exception:
            continue

        found_in_group = False
        for group_node in root.findall(".//devGroup"):
            group = type_from_group(group_node.get("group", ""))
            for device in group_node.findall(".//device"):
                name = (device.get("driver") or device.get("name") or "").strip()
                label = (device.get("label") or name).strip()
                if name:
                    if not is_supported_driver_name(name):
                        ignored_unsupported_names.append(name)
                        continue
                    resolved_name, alias_name = resolve_xml_driver_name(name, group, bin_names)
                    if alias_name:
                        xml_aliases.append((alias_name, resolved_name))
                    discovered_from_xml.append((resolved_name, label if label else resolved_name, group))
                    found_in_group = True

        if found_in_group:
            continue

        for device in root.findall(".//device"):
            name = (device.get("driver") or device.get("name") or "").strip()
            label = (device.get("label") or name).strip()
            if name:
                if not is_supported_driver_name(name):
                    ignored_unsupported_names.append(name)
                    continue
                resolved_name, alias_name = resolve_xml_driver_name(name, "switches", bin_names)
                if alias_name:
                    xml_aliases.append((alias_name, resolved_name))
                discovered_from_xml.append((resolved_name, label if label else resolved_name, "switches"))

    for bin_path in bin_files:
        name = os.path.basename(bin_path).strip()
        if not name:
            continue
        if not is_supported_driver_name(name):
            ignored_unsupported_names.append(name)
            continue
        discovered_from_bins.append((name, label_from_driver_name(name), type_from_driver_name(name)))

    merged_by_name: dict[str, tuple[str, str, str]] = {}
    for name, label, dtype in discovered_from_bins:
        merged_by_name[name] = (name, label, dtype)

    # Prefer XML metadata (label/type) whenever present.
    for name, label, dtype in discovered_from_xml:
        merged_by_name[name] = (name, label, dtype)

    xml_names = sorted({name for name, _, _ in discovered_from_xml})
    bin_names = sorted({name for name, _, _ in discovered_from_bins})
    bin_only_names = [name for name in bin_names if name not in set(xml_names)]
    ignored_names = sorted(set(ignored_unsupported_names))
    aliases = sorted(set(xml_aliases))

    merged_entries = [merged_by_name[name] for name in sorted(merged_by_name.keys())]
    return merged_entries, xml_names, bin_only_names, ignored_names, aliases


def summarize_names(names: list[str], max_items: int = 20) -> str:
    if not names:
        return "-"
    if len(names) <= max_items:
        return ", ".join(names)
    return ", ".join(names[:max_items]) + f", ... (+{len(names) - max_items} more)"


if entry_type:
    entry_type = normalize_type(entry_type)

(
    all_discovered_entries,
    xml_driver_names,
    bin_only_driver_names,
    ignored_unsupported_driver_names,
    xml_driver_aliases,
) = discover_drivers(package_name)
entries = filter_entries_by_package_hint(package_name, all_discovered_entries)
if not entries:
    print(
        "Warning: no INDI drivers discovered from installed package; "
        "registry file was not modified.",
        file=sys.stderr,
    )
    raise SystemExit(0)

print(
    "Driver discovery summary: "
    f"xml={len(xml_driver_names)}, "
    f"binary_fallback_only={len(bin_only_driver_names)}"
)
print(f"  XML drivers: {summarize_names(xml_driver_names)}")
print(f"  Binary fallback drivers: {summarize_names(bin_only_driver_names)}")
if xml_driver_aliases:
    alias_summary = summarize_names([f"{source} -> {target}" for source, target in xml_driver_aliases])
    print(f"  Resolved XML driver aliases: {alias_summary}")
if ignored_unsupported_driver_names:
    print(
        f"  Ignored unsupported drivers ({len(ignored_unsupported_driver_names)}): "
        f"{summarize_names(ignored_unsupported_driver_names)}"
    )

if entry_type:
    if len(entries) == 1:
        name, label, _ = entries[0]
        entries = [(name, label, entry_type)]
    else:
        matching_count = sum(1 for _, _, dtype in entries if dtype == entry_type)
        print(
            f"Info: keeping discovered types for {len(entries)} drivers "
            f"(requested type='{entry_type}', matches={matching_count}).",
            file=sys.stderr,
        )

if entry_label and len(entries) == 1:
    name, _, dtype = entries[0]
    entries = [(name, entry_label, dtype)]
elif entry_label and len(entries) > 1:
    print(
        "Warning: label override ignored because multiple drivers were discovered.",
        file=sys.stderr,
    )

all_discovered_names = {name for name, _, _ in all_discovered_entries}
selected_names = {name for name, _, _ in entries}
ignored_unsupported_names = set(ignored_unsupported_driver_names)
xml_alias_names = {source for source, _ in xml_driver_aliases}
non_selected_discovered_names = (all_discovered_names - selected_names) | ignored_unsupported_names | xml_alias_names

default_data = {
    "camera": [],
    "filterwheel": [],
    "flatpanel": [],
    "focuser": [],
    "rotator": [],
    "switches": [],
    "telescope": [],
    "weather": [],
}

data = dict(default_data)
loaded_data = None
if os.path.exists(json_path):
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            loaded_data = loaded
            for k in default_data.keys():
                v = loaded.get(k, [])
                data[k] = v if isinstance(v, list) else []
    except Exception:
        pass

# Backward compatibility: older files may not have the camera section.
if "camera" not in data or not isinstance(data.get("camera"), list):
    data["camera"] = []
if isinstance(loaded_data, dict) and (
    "camera" not in loaded_data or not isinstance(loaded_data.get("camera"), list)
):
    print("Added missing 'camera' section to existing INDI 3rdparty registry")

if non_selected_discovered_names:
    pruned_count = 0
    for bucket_name, bucket_entries in list(data.items()):
        if not isinstance(bucket_entries, list):
            continue
        kept = []
        for existing in bucket_entries:
            if isinstance(existing, dict) and existing.get("Name") in non_selected_discovered_names:
                pruned_count += 1
                continue
            kept.append(existing)
        data[bucket_name] = kept
    if pruned_count > 0:
        print(f"Pruned {pruned_count} non-selected discovered driver entr(y/ies) from registry")

for name, label, dtype in entries:
    # Remove stale duplicates across other buckets when the same driver name is reassigned.
    for bucket_name, bucket_entries in data.items():
        if bucket_name == dtype:
            continue
        if not isinstance(bucket_entries, list):
            continue
        data[bucket_name] = [
            existing
            for existing in bucket_entries
            if not (isinstance(existing, dict) and existing.get("Name") == name)
        ]

    entry = {"Name": name, "Label": label, "Type": dtype}
    bucket = data.setdefault(dtype, [])
    updated = False
    for idx, existing in enumerate(bucket):
        if isinstance(existing, dict) and existing.get("Name") == name:
            bucket[idx] = entry
            updated = True
            break
    if not updated:
        bucket.append(entry)

os.makedirs(os.path.dirname(json_path), exist_ok=True)
with open(json_path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")

print(f"Updated INDI 3rdparty registry with {len(entries)} entr(y/ies)")
PY
then
    echo "Warning: failed to update INDI 3rdparty registry metadata."
fi

echo "Installation completed: $ASSET_NAME"
