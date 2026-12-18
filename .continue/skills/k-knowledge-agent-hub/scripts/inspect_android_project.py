#!/usr/bin/env python3
"""
Inspect an Android project directory or archive and emit a concise review baseline.

Usage:
  python scripts/inspect_android_project.py /path/to/project-or-archive --out /private/path/audit

Supported inputs: a project directory, .zip, .tar, .tar.gz, .tgz, .tar.bz2, .tbz2,
.tar.xz, or .txz. RAR archives are rejected because the script cannot enforce a
write budget with external extractors.

Outputs (written under the required --out directory, outside any Git checkout):
  android_project_audit.json
  android_project_audit.md

The script uses only Python standard libraries. It extracts archives into a fresh
subdirectory under --out, writes the two audit reports, and never builds the project
or modifies the original input files. It does not print detected secret values and
redacts secret-like values before writing reports.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ANDROID_NS = "http://schemas.android.com/apk/res/android"
SKIP_DIRS = {
    ".git", ".gradle", ".idea", ".kotlin", "build", "captures", "node_modules",
    ".externalNativeBuild", ".cxx", "out", "dist", "tmp", "temp"
}
TEXT_EXTS = {
    ".kt", ".kts", ".java", ".xml", ".gradle", ".properties", ".toml", ".pro",
    ".txt", ".md", ".json", ".yaml", ".yml", ".aidl", ".c", ".cpp", ".h", ".hpp"
}
MAX_TEXT_BYTES = 1_500_000
MAX_TOTAL_TEXT_BYTES = 64 * 1024 * 1024
MAX_SCAN_FILES = 12000
MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024
MAX_EXTRACT_ENTRIES = 200_000
MAX_LIST_EXAMPLES = 100
SECRET_PATTERNS = [
    re.compile(r"(?i)\b(api[_-]?key|secret|signkey|private[_-]?key|password|passwd|token)\b\s*[:=]"),
    re.compile(r"(?i)\b(merchant[_-]?id|terminal[_-]?id|tid|mid)\b\s*[:=]"),
    re.compile(r"(?i)-----BEGIN (RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
]
PAN_LIKE_PATTERN = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def is_text_path(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTS or path.name.endswith((".gradle", ".kts"))


def is_safe_member(name: str) -> bool:
    # Prevent archive traversal: empty, absolute, drive-letter, UNC and parent paths.
    if not name or "\x00" in name:
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return False
    if len(normalized) > 1 and normalized[0].isalpha() and normalized[1] == ":":
        return False
    return ".." not in normalized.split("/")


def _check_extract_budget(entries: int, total_bytes: int) -> None:
    if entries > MAX_EXTRACT_ENTRIES:
        raise RuntimeError(f"archive has too many entries: {entries}")
    if total_bytes > MAX_EXTRACT_BYTES:
        raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")


def _safe_target(extract_dir: Path, name: str) -> Path:
    base = extract_dir.resolve()
    target = (extract_dir / name).resolve()
    if target != base and base not in target.parents:
        raise RuntimeError(f"archive member escapes extraction directory: {name}")
    return target


def _is_inside_git_worktree(path: Path) -> bool:
    resolved = path.resolve()
    for current in [resolved, *resolved.parents]:
        if (current / ".git").exists():
            return True
    return False


def redact_text(value: str) -> str:
    text = re.sub(
        r"(?i)\b(api[_-]?key|secret|signkey|private[_-]?key|password|passwd|token)\b(\s*[:=]\s*)([^\s,;\"']+)",
        r"\1\2<redacted>",
        value,
    )
    text = re.sub(
        r"(?i)\b(merchant[_-]?id|terminal[_-]?id|tid|mid)\b(\s*[:=]\s*)([^\s,;\"']+)",
        r"\1\2<redacted>",
        text,
    )
    text = re.sub(r"://[^/@\s]+@", "://<redacted>@", text)
    text = re.sub(
        r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----.*?-----END (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----",
        "<redacted-private-key>",
        text,
        flags=re.S,
    )
    return text


def sanitize_for_report(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [sanitize_for_report(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_for_report(item) for key, item in value.items()}
    return value


def extract_archive(input_path: Path, out_dir: Path) -> Tuple[Path, Dict[str, Any]]:
    archive_info: Dict[str, Any] = {"input_type": "archive", "archive": input_path.name, "extracted": False}
    lower = input_path.name.lower()
    is_zip = lower.endswith(".zip")
    is_tar = lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"))
    if lower.endswith(".rar"):
        raise RuntimeError("RAR archives are not supported; supply a .zip or .tar archive instead")
    if not is_zip and not is_tar:
        raise RuntimeError(f"unsupported archive type: {input_path.name}")

    # A fresh directory owned by this invocation. Never delete a pre-existing directory.
    extract_dir = Path(tempfile.mkdtemp(prefix="extracted_project_", dir=out_dir))
    try:
        if is_zip:
            with zipfile.ZipFile(input_path) as zf:
                infos = zf.infolist()
                names = [zi.filename for zi in infos]
                archive_info["entries"] = len(infos)
                _check_extract_budget(len(infos), sum(zi.file_size for zi in infos))
                unsafe = [n for n in names if not is_safe_member(n)]
                if unsafe:
                    raise RuntimeError(f"unsafe archive paths detected, example: {unsafe[0]}")
                # 0o170000 masks the file type and 0o120000 is the unix mode for a symbolic link.
                links = [zi.filename for zi in infos if ((zi.external_attr >> 16) & 0o170000) == 0o120000]
                if links:
                    raise RuntimeError(f"unsafe archive member type detected, example: {links[0]}")
                written = 0
                for zi in infos:
                    target = _safe_target(extract_dir, zi.filename)
                    zf.extract(zi, extract_dir)
                    if not zi.is_dir():
                        written += target.stat().st_size
                        if written > MAX_EXTRACT_BYTES:
                            raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")
                archive_info["extracted"] = True
            return extract_dir, archive_info

        with tarfile.open(input_path) as tf:
            members = tf.getmembers()
            archive_info["entries"] = len(members)
            _check_extract_budget(len(members), sum(m.size for m in members))
            unsafe = [m.name for m in members if not is_safe_member(m.name)]
            if unsafe:
                raise RuntimeError(f"unsafe archive paths detected, example: {unsafe[0]}")
            special = [
                m.name for m in members
                if m.issym() or m.islnk() or m.isdev() or not (m.isfile() or m.isdir())
            ]
            if special:
                raise RuntimeError(f"unsafe archive member type detected, example: {special[0]}")
            # Extract member by member so the real written size stays inside the budget.
            use_data_filter = hasattr(tarfile, "data_filter")
            written = 0
            for member in members:
                target = _safe_target(extract_dir, member.name)
                if use_data_filter:
                    try:
                        tf.extract(member, extract_dir, filter="data")
                    except TypeError:
                        use_data_filter = False
                        tf.extract(member, extract_dir)
                else:
                    tf.extract(member, extract_dir)
                if member.isfile():
                    written += target.stat().st_size
                    if written > MAX_EXTRACT_BYTES:
                        raise RuntimeError(f"archive expands to more than {MAX_EXTRACT_BYTES} bytes")
            archive_info["extracted"] = True
        return extract_dir, archive_info
    except Exception:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise


def select_project_root(base: Path) -> Path:
    if (base / "settings.gradle").exists() or (base / "settings.gradle.kts").exists():
        return base

    candidates: List[Tuple[int, Path]] = []
    for path in base.rglob("settings.gradle*"):
        if any(part in SKIP_DIRS for part in path.relative_to(base).parts):
            continue
        depth = len(path.relative_to(base).parts)
        candidates.append((depth, path.parent))
    if candidates:
        return sorted(candidates, key=lambda x: (x[0], len(str(x[1]))))[0][1]

    for path in base.rglob("build.gradle*"):
        if any(part in SKIP_DIRS for part in path.relative_to(base).parts):
            continue
        parent = path.parent
        if (parent / "app" / "src" / "main" / "AndroidManifest.xml").exists() or (parent / "src" / "main" / "AndroidManifest.xml").exists():
            return parent

    # Common archive shape: one top-level directory containing the project.
    children = [p for p in base.iterdir() if p.is_dir()]
    if len(children) == 1:
        return select_project_root(children[0])
    return base


def iter_project_files(root: Path, state: Optional[Dict[str, Any]] = None) -> Iterable[Path]:
    count = 0
    for current, dirs, files in os.walk(root):
        if state is not None:
            state.setdefault("skipped_directories", set()).update(d for d in dirs if d in SKIP_DIRS)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        current_path = Path(current)
        for name in files:
            if count >= MAX_SCAN_FILES:
                if state is not None:
                    state["truncated"] = True
                return
            path = current_path / name
            count += 1
            yield path


def read_text(path: Path, limit: int = MAX_TEXT_BYTES, skipped: Optional[List[Dict[str, str]]] = None) -> Optional[str]:
    if not is_text_path(path):
        return None
    try:
        with path.open("rb") as handle:
            # Read one byte past the cap so the whole file never sits in memory.
            data = handle.read(limit + 1)
    except OSError:
        if skipped is not None:
            skipped.append({"path": path.as_posix(), "reason": "unreadable"})
        return None
    if len(data) > limit:
        if skipped is not None:
            skipped.append({"path": path.as_posix(), "reason": "over_max_text_bytes"})
        return None
    if b"\x00" in data[:4096]:
        if skipped is not None:
            skipped.append({"path": path.as_posix(), "reason": "binary_content"})
        return None
    return data.decode("utf-8", errors="replace")


def first_match(patterns: List[str], text: str) -> Optional[str]:
    for pat in patterns:
        match = re.search(pat, text, re.MULTILINE)
        if match:
            return match.group(1).strip().strip('"\'')
    return None


def all_matches(patterns: List[str], text: str) -> List[str]:
    values: List[str] = []
    for pat in patterns:
        values.extend([m.strip().strip('"\'') for m in re.findall(pat, text, re.MULTILINE)])
    return sorted(set(v for v in values if v))


def sanitize_jvm_args(value: str) -> str:
    tokens: List[str] = []
    for token in value.split():
        if "=" in token and token.startswith("-D"):
            name = token.split("=", 1)[0]
            if re.search(r"(?i)(password|passwd|secret|token|key|credential|auth)", name):
                tokens.append(f"{name}=<redacted>")
                continue
        tokens.append(token)
    return redact_text(" ".join(tokens))


def parse_gradle(root: Path, text_by_file: Dict[str, str]) -> Dict[str, Any]:
    gradle: Dict[str, Any] = {
        "files": [],
        "modules": [],
        "plugins": [],
        "dependencies": [],
        "local_aars": [],
        "versions": {},
        "android": {},
        "compose": {},
        "properties_of_interest": {},
    }
    for rel_path, text in text_by_file.items():
        if not (rel_path.endswith(("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "libs.versions.toml", "gradle.properties"))):
            continue
        gradle["files"].append(rel_path)
        if rel_path.endswith(("settings.gradle", "settings.gradle.kts")):
            for match in re.finditer(r"\binclude\s*\(?([^\n\)]*)", text):
                gradle["modules"].extend(re.findall(r"['\"](:[^'\"]+)['\"]", match.group(1)))
        if rel_path.endswith(("build.gradle", "build.gradle.kts")):
            gradle["plugins"].extend(all_matches([
                r"id\s*\(?\s*['\"]([^'\"]+)['\"]",
                r"kotlin\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
            ], text))
            gradle["dependencies"].extend(all_matches([
                r"(?:implementation|api|compileOnly|runtimeOnly|kapt|ksp|androidTestImplementation|testImplementation)\s*\(?\s*['\"]([^'\"]+)['\"]",
                r"(?:implementation|api|compileOnly|runtimeOnly)\s+files\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
                r"(?:implementation|api|compileOnly|runtimeOnly)\s*\(?\s*fileTree\s*\([^\)]*include\s*=\s*\[[^\]]*['\"]([^'\"]+\.aar)['\"]",
            ], text))
            gradle["local_aars"].extend(all_matches([r"['\"]([^'\"]+\.aar)['\"]"], text))
            for key, patterns in {
                "compileSdk": [r"compileSdk(?:Version)?\s*=?\s*(\d+)"],
                "minSdk": [r"minSdk(?:Version)?\s*=?\s*(\d+)"],
                "targetSdk": [r"targetSdk(?:Version)?\s*=?\s*(\d+)"],
                "applicationId": [r"applicationId\s*=?\s*['\"]([^'\"]+)['\"]"],
                "namespace": [r"namespace\s*=?\s*['\"]([^'\"]+)['\"]"],
                "versionCode": [r"versionCode\s*=?\s*(\d+)"],
                "versionName": [r"versionName\s*=?\s*['\"]([^'\"]+)['\"]"],
            }.items():
                value = first_match(patterns, text)
                if value and key not in gradle["android"]:
                    gradle["android"][key] = value

            agp = first_match([r"id\s*\(?\s*['\"]com\.android\.(?:application|library)['\"]\s*\)?\s*version\s*['\"]([^'\"]+)['\"]"], text)
            if agp:
                gradle["versions"].setdefault("android_gradle_plugin", agp)
            kotlin = first_match([
                r"id\s*\(?\s*['\"]org\.jetbrains\.kotlin\.android['\"]\s*\)?\s*version\s*['\"]([^'\"]+)['\"]",
                r"kotlin\s*\(\s*['\"]android['\"]\s*\)\s*version\s*['\"]([^'\"]+)['\"]",
            ], text)
            if kotlin:
                gradle["versions"].setdefault("kotlin", kotlin)
            compose_compiler = first_match([r"kotlinCompilerExtensionVersion\s*=?\s*['\"]([^'\"]+)['\"]"], text)
            if compose_compiler:
                gradle["compose"]["kotlinCompilerExtensionVersion"] = compose_compiler
            if re.search(r"buildFeatures\s*\{[^}]*compose\s*(?:=\s*)?true", text, re.DOTALL) or "org.jetbrains.kotlin.plugin.compose" in text:
                gradle["compose"]["enabled"] = True
        if rel_path.endswith("gradle.properties"):
            for line in text.splitlines():
                if not line.strip() or line.strip().startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key in {"android.useAndroidX", "android.enableJetifier", "org.gradle.jvmargs", "kotlin.code.style", "android.nonTransitiveRClass"}:
                    value = value.strip()
                    if key == "org.gradle.jvmargs":
                        value = sanitize_jvm_args(value)
                    gradle["properties_of_interest"][key] = value

    for key in ("modules", "plugins", "dependencies", "local_aars", "files"):
        gradle[key] = sorted(set(gradle[key]))
    return gradle


def parse_manifest(root: Path, text_by_file: Dict[str, str]) -> Dict[str, Any]:
    # Check path parts relative to the search root: an absolute parent such as /tmp must not hide manifests.
    manifests = [p for p in root.rglob("AndroidManifest.xml") if not any(part in SKIP_DIRS for part in p.relative_to(root).parts)]
    result: Dict[str, Any] = {"files": [rel(p, root) for p in manifests], "main": None}
    if not manifests:
        return result
    main_candidates = [
        p for p in manifests
        if p.relative_to(root).parts[-3:] == ("src", "main", "AndroidManifest.xml")
    ]
    app_manifest = root / "app" / "src" / "main" / "AndroidManifest.xml"
    if len(main_candidates) == 1:
        manifest = main_candidates[0]
    elif main_candidates:
        manifest = app_manifest if app_manifest in main_candidates else sorted(main_candidates)[0]
        result["main_manifests"] = [rel(p, root) for p in sorted(main_candidates)]
    else:
        manifest = app_manifest if app_manifest.exists() else manifests[0]
    text = read_text(manifest) or ""
    details: Dict[str, Any] = {"path": rel(manifest, root)}
    try:
        if len(text) > MAX_TEXT_BYTES:
            raise ValueError("manifest exceeds the XML size cap")
        if re.search(r"(?i)<!\s*(DOCTYPE|ENTITY)\b", text):
            # Refuse DTD and entity declarations: entity expansion can exhaust memory or CPU.
            raise ValueError("manifest declares a DTD or entities")
        import xml.etree.ElementTree as ET
        xml_root = ET.fromstring(text)
        details["package"] = xml_root.attrib.get("package")
        permissions = []
        for child in xml_root.findall("uses-permission"):
            name = child.attrib.get(f"{{{ANDROID_NS}}}name") or child.attrib.get("android:name") or child.attrib.get("name")
            if name:
                permissions.append(name)
        details["uses_permissions"] = sorted(set(permissions))
        app = xml_root.find("application")
        if app is not None:
            details["application_name"] = app.attrib.get(f"{{{ANDROID_NS}}}name") or app.attrib.get("android:name")
            details["allow_backup"] = app.attrib.get(f"{{{ANDROID_NS}}}allowBackup") or app.attrib.get("android:allowBackup")
            activities = []
            for act in app.findall("activity"):
                name = act.attrib.get(f"{{{ANDROID_NS}}}name") or act.attrib.get("android:name")
                exported = act.attrib.get(f"{{{ANDROID_NS}}}exported") or act.attrib.get("android:exported")
                activities.append({"name": name, "exported": exported})
            details["activities"] = activities[:50]
    except Exception:
        details["package"] = first_match([r"<manifest[^>]*\bpackage=['\"]([^'\"]+)['\"]"], text)
        details["uses_permissions"] = all_matches([r"<uses-permission[^>]*android:name=['\"]([^'\"]+)['\"]"], text)
        details["allow_backup"] = first_match([r"<application[^>]*android:allowBackup=['\"]([^'\"]+)['\"]"], text)
    result["main"] = details
    return result


def inspect_sources(root: Path, text_by_file: Dict[str, str], file_sizes: Dict[str, int]) -> Dict[str, Any]:
    source: Dict[str, Any] = {
        "compose_files": [],
        "sunmi_files": [],
        "serial_transport_files": [],
        "payment_domain_files": [],
        "database_files": [],
        "config_files": [],
        "risk_files": [],
        "pan_like_test_data_files": [],
        "large_files": [],
        "top_packages": [],
    }
    package_counter: Counter[str] = Counter()
    for rel_path, text in text_by_file.items():
        lower = rel_path.lower()
        if lower.endswith((".kt", ".java")):
            for pkg in re.findall(r"^\s*package\s+([\w.]+)", text, re.MULTILINE):
                package_counter[pkg] += 1
        if lower.endswith(".kt") and any(token in text for token in ("@Composable", "setContent", "collectAsState", "remember {", "mutableStateOf")):
            source["compose_files"].append(rel_path)
        if re.search(r"(?i)com\.sunmi|sunmipaykernel|mEMVOptV2|mReadCardOptV2|mSecurityOptV2|PayLib|SUNMI|printerOptV2|bindPaySDK", text):
            source["sunmi_files"].append(rel_path)
        if re.search(r"(?i)SerialPort|/dev/tty|baudrate|baudRate|jniLibs|libserial_port|cradle|dock", text):
            source["serial_transport_files"].append(rel_path)
        if re.search(r"(?i)purchase|settlement|reversal|refund|void|flexi|forever|proud|alipay|n2n|iso8583|edc|ecr|pinblock|dukpt|emv", text):
            source["payment_domain_files"].append(rel_path)
        if any(token in text for token in ("@Entity", "RoomDatabase", "@Dao", "SQLiteOpenHelper", "DataStore")):
            source["database_files"].append(rel_path)
        if lower.endswith(("config.toml", "libs.versions.toml", ".properties", ".json", ".yaml", ".yml")) or "config.toml" in lower:
            source["config_files"].append(rel_path)
        if any(p.search(text) for p in SECRET_PATTERNS):
            source["risk_files"].append(rel_path)
        if PAN_LIKE_PATTERN.search(text) and not lower.endswith((".md", ".txt")):
            source["pan_like_test_data_files"].append(rel_path)

    for rel_path, size in file_sizes.items():
        if size > 5 * 1024 * 1024:
            source["large_files"].append({"path": rel_path, "size_bytes": size})

    counts: Dict[str, int] = {}
    for key, value in list(source.items()):
        if isinstance(value, list) and key not in {"large_files", "top_packages"}:
            unique = sorted(set(value))
            counts[key] = len(unique)
            source[key] = unique[:MAX_LIST_EXAMPLES]
    counts["large_files"] = len(source["large_files"])
    source["large_files"] = sorted(source["large_files"], key=lambda item: item["path"])[:MAX_LIST_EXAMPLES]
    source["detected_counts"] = counts
    source["retained_limit"] = MAX_LIST_EXAMPLES
    source["top_packages"] = [{"package": p, "files": c} for p, c in package_counter.most_common(20)]
    return source


def make_recommendations(audit: Dict[str, Any]) -> List[Dict[str, str]]:
    recs: List[Dict[str, str]] = []
    gradle = audit.get("gradle", {})
    android = gradle.get("android", {})
    manifest = ((audit.get("manifest") or {}).get("main") or {})
    source = audit.get("source", {})
    counts = source.get("detected_counts") or {}

    def add(area: str, severity: str, message: str) -> None:
        recs.append({"area": area, "severity": severity, "message": message})

    if not gradle.get("files"):
        add("build", "high", "no gradle build files were detected; verify the uploaded archive contains the Android project root.")
    if "compileSdk" not in android:
        add("build", "medium", "compileSdk was not detected; inspect module build.gradle before attempting an APK build.")
    if "targetSdk" not in android:
        add("build", "medium", "targetSdk was not detected; confirm target API and Android compatibility requirements.")
    if source.get("compose_files") and not gradle.get("compose", {}).get("enabled"):
        add("compose", "high", "compose source files were found but compose build features/plugin were not detected in Gradle.")
    if source.get("sunmi_files") and not any("sunmi" in d.lower() or "paylib" in d.lower() for d in gradle.get("dependencies", []) + gradle.get("local_aars", [])):
        add("sunmi", "medium", "sunmi references were found but no obvious sunmi/paylib dependency was detected; verify local aar or maven dependency.")
    if manifest.get("allow_backup") in {None, "true", "True"}:
        add("security", "medium", "android:allowBackup is missing or true; payment apps usually require explicit backup policy review.")
    risk_count = counts.get("risk_files", len(source.get("risk_files") or []))
    if risk_count:
        add("security", "high", f"possible hardcoded secrets or payment identifiers detected in {risk_count} file(s); inspect and move values to secure configuration.")
    pan_count = counts.get("pan_like_test_data_files", len(source.get("pan_like_test_data_files") or []))
    if pan_count:
        add("pci", "high", f"pan-like numeric data detected in {pan_count} source/config file(s); confirm values are masked test data and never log/store real PAN.")
    if source.get("serial_transport_files"):
        add("architecture", "medium", "serial transport code detected; keep byte transport, protocol framing, and payment business logic separated.")
    if not any(str(p).endswith("gradlew") or str(p).endswith("gradlew.bat") for p in audit.get("key_files", [])):
        add("build", "medium", "gradle wrapper was not detected; reproducible builds should include gradlew and wrapper metadata.")
    scan = audit.get("scan") or {}
    if scan.get("partial"):
        add("scan", "high", f"the scan was partial: {scan.get('files_scanned', 0)} file(s) scanned, {len(scan.get('skipped_files') or [])} file(s) skipped, file limit reached: {scan.get('truncated_at_scan_limit')}; missing findings are not evidence of a clean project.")
    return recs


def write_markdown(audit: Dict[str, Any], out_path: Path) -> None:
    lines: List[str] = []
    lines.append("# Android Project Audit")
    lines.append("")
    lines.append(f"Generated: {audit['generated_at']}")
    lines.append(f"Project root: `{audit.get('project_root', '')}`")
    lines.append("")
    summary = audit.get("summary", {})
    lines.append("## Summary")
    lines.append("")
    for key in ["files_scanned", "total_size_bytes", "kotlin_files", "kotlin_script_files", "java_files", "xml_files", "gradle_files"]:
        lines.append(f"- {key}: {summary.get(key, 0)}")
    lines.append("")

    scan = audit.get("scan") or {}
    if scan:
        lines.append("## Scan Coverage")
        lines.append("")
        lines.append(f"- files scanned: {scan.get('files_scanned', 0)} (file limit {scan.get('max_scan_files')})")
        lines.append(f"- scan status: {'PARTIAL' if scan.get('partial') else 'COMPLETE'}")
        lines.append(f"- text bytes retained: {scan.get('total_text_bytes', 0)} (limit {scan.get('max_total_text_bytes')})")
        if scan.get("truncated_at_scan_limit"):
            lines.append(f"- file limit reached: files after {scan.get('max_scan_files')} were not scanned")
        skipped_files = scan.get("skipped_files") or []
        if skipped_files:
            lines.append(f"- files skipped: {len(skipped_files)}")
            for item in skipped_files[:10]:
                lines.append(f"  - `{item.get('path')}` ({item.get('reason')})")
        skipped_dirs = scan.get("skipped_directories") or []
        if skipped_dirs:
            lines.append("- directories skipped by rule: " + ", ".join(f"`{d}`" for d in skipped_dirs))
        lines.append("")

    gradle = audit.get("gradle", {})
    lines.append("## Build Configuration")
    lines.append("")
    android = gradle.get("android", {})
    if android:
        for key, value in android.items():
            lines.append(f"- {key}: `{value}`")
    if gradle.get("versions"):
        for key, value in gradle["versions"].items():
            lines.append(f"- {key}: `{value}`")
    if gradle.get("compose"):
        lines.append(f"- compose: `{gradle['compose']}`")
    if gradle.get("modules"):
        lines.append(f"- modules: {', '.join('`' + m + '`' for m in gradle['modules'])}")
    lines.append("")

    manifest = ((audit.get("manifest") or {}).get("main") or {})
    lines.append("## Manifest")
    lines.append("")
    if manifest:
        for key in ["path", "package", "application_name", "allow_backup"]:
            if key in manifest:
                lines.append(f"- {key}: `{manifest.get(key)}`")
        perms = manifest.get("uses_permissions") or []
        if perms:
            lines.append("- permissions: " + ", ".join(f"`{p}`" for p in perms[:30]))
    else:
        lines.append("- no manifest details detected")
    lines.append("")

    source = audit.get("source", {})
    counts = source.get("detected_counts") or {}
    lines.append("## Source Signals")
    lines.append("")
    signals = [
        ("compose_files", "Compose files"),
        ("sunmi_files", "Sunmi/PaySDK files"),
        ("serial_transport_files", "Serial/cradle transport files"),
        ("payment_domain_files", "Payment-domain files"),
        ("database_files", "Database files"),
        ("config_files", "Configuration files"),
        ("risk_files", "Possible secret/config risk files"),
        ("pan_like_test_data_files", "PAN-like data files"),
    ]
    for key, label in signals:
        values = source.get(key) or []
        total = counts.get(key, len(values))
        lines.append(f"### {label} ({total})")
        if values:
            for item in values[:20]:
                lines.append(f"- `{item}`")
            if total > min(len(values), 20):
                lines.append(f"- ... showing {min(len(values), 20)} of {total} detected; lists are capped at {source.get('retained_limit', MAX_LIST_EXAMPLES)}")
        else:
            lines.append("- none detected")
        lines.append("")

    lines.append("## Recommendations")
    lines.append("")
    recs = audit.get("recommendations") or []
    if recs:
        for rec in recs:
            lines.append(f"- **{rec['severity'].upper()} / {rec['area']}**: {rec['message']}")
    else:
        lines.append("- no automatic recommendations generated; perform manual code and build review next.")
    lines.append("")

    lines.append("## Next Review Steps")
    lines.append("")
    lines.append("1. inspect the files named in high-risk recommendations before editing code.")
    lines.append("2. run a clean gradle build with stacktrace and capture the first real compiler/runtime error.")
    lines.append("3. apply minimal patches, then rebuild and repeat until the APK assembles.")
    lines.append("4. perform device validation on the target Sunmi/EDC hardware before calling the APK production-ready.")
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect an Android project directory or .zip/.tar archive.")
    parser.add_argument("input", help="Android project directory or .zip/.tar archive")
    parser.add_argument("--out", required=True, help="private output directory outside any Git checkout")
    args = parser.parse_args(argv)

    input_path = Path(args.input).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()

    if not input_path.exists():
        print(f"input not found: {input_path}", file=sys.stderr)
        return 2

    if _is_inside_git_worktree(out_dir):
        print("refusing to write audit output inside a Git checkout; choose a private path outside the repository", file=sys.stderr)
        return 2

    json_path = out_dir / "android_project_audit.json"
    md_path = out_dir / "android_project_audit.md"
    if json_path.exists() or md_path.exists():
        print("refusing to overwrite existing audit report; choose a fresh --out directory", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)

    archive_info: Dict[str, Any] = {"input_type": "directory"}
    try:
        if input_path.is_file():
            base, archive_info = extract_archive(input_path, out_dir)
        else:
            base = input_path
        root = select_project_root(base)
    except Exception as exc:
        print(f"failed to prepare project: {exc}", file=sys.stderr)
        return 3

    file_exts: Counter[str] = Counter()
    file_sizes: Dict[str, int] = {}
    text_by_file: Dict[str, str] = {}
    key_files: List[str] = []
    total_size = 0
    total_text_bytes = 0
    scan_state: Dict[str, Any] = {}
    skipped_files: List[Dict[str, str]] = []

    for path in iter_project_files(root, scan_state):
        relative = rel(path, root)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        total_size += size
        file_sizes[relative] = size
        suffix = path.suffix.lower() or "[no_ext]"
        file_exts[suffix] += 1
        if path.name in {"settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts", "gradlew", "gradlew.bat", "gradle.properties", "libs.versions.toml", "AndroidManifest.xml", "proguard-rules.pro", "config.toml"}:
            key_files.append(relative)
        if is_text_path(path) and size <= MAX_TEXT_BYTES:
            remaining = MAX_TOTAL_TEXT_BYTES - total_text_bytes
            if remaining <= 0 or size > remaining:
                skipped_files.append({"path": str(path), "reason": "aggregate_text_budget"})
                continue
        text = read_text(path, skipped=skipped_files)
        if text is not None:
            text_by_file[relative] = text
            total_text_bytes += size

    for item in skipped_files:
        item["path"] = rel(Path(item["path"]), root)

    gradle = parse_gradle(root, text_by_file)
    manifest = parse_manifest(root, text_by_file)
    source = inspect_sources(root, text_by_file, file_sizes)
    scan = {
        "max_scan_files": MAX_SCAN_FILES,
        "max_text_bytes": MAX_TEXT_BYTES,
        "max_total_text_bytes": MAX_TOTAL_TEXT_BYTES,
        "total_text_bytes": total_text_bytes,
        "files_scanned": len(file_sizes),
        "truncated_at_scan_limit": bool(scan_state.get("truncated")),
        "skipped_files": skipped_files,
        "skipped_directories": sorted(scan_state.get("skipped_directories") or []),
    }
    scan["partial"] = bool(scan["truncated_at_scan_limit"] or skipped_files)
    summary = {
        "files_scanned": len(file_sizes),
        "total_size_bytes": total_size,
        "kotlin_files": file_exts.get(".kt", 0),
        "kotlin_script_files": file_exts.get(".kts", 0),
        "java_files": file_exts.get(".java", 0),
        "xml_files": file_exts.get(".xml", 0),
        "gradle_files": sum(1 for p in file_sizes if p.endswith((".gradle", ".gradle.kts"))),
        "extensions": dict(file_exts.most_common(25)),
    }
    audit: Dict[str, Any] = {
        "audit_version": "1.1.0",
        "generated_at": now_iso(),
        "input": str(input_path),
        "project_root": str(root),
        "archive_info": archive_info,
        "summary": summary,
        "scan": scan,
        "key_files": sorted(set(key_files)),
        "gradle": gradle,
        "manifest": manifest,
        "source": source,
    }
    audit["recommendations"] = make_recommendations(audit)
    audit = sanitize_for_report(audit)

    json_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")
    write_markdown(audit, md_path)
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
