#!/usr/bin/env python3
# fmt: off
"""Mechanical gate for the fleet front-end PWA, iOS Safari, and favicon standard.

No-op (exit 0) for repositories without ``frontend-standard.toml``.
When ``frontend-standard.toml`` is present, validates:
1. Required manifest metadata fields.
2. Mandatory 6-file icon set with exact PNG dimensions and valid ICO/SVG headers.
3. Mandatory iOS Safari <head> meta tags and icon/manifest links in entry HTML.
4. Built PWA manifest, service worker, and emitted icons in dist_dir (vite-pwa mode).
5. Optional legacy CSS line-count ratchet (frontend-css-baseline.json).
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import tomllib
from pathlib import Path

REQUIRED_CONFIG_KEYS = (
    "schema",
    "app_name",
    "short_name",
    "entry_html",
    "dist_dir",
    "icons_dir",
    "theme_color",
    "background_color",
    "mode",
)
VALID_MODES = ("vite-pwa", "legacy-ssr-migrating")
REQUIRED_PNG_SIZES = {
    "apple-touch-icon.png": (180, 180),
    "pwa-192x192.png": (192, 192),
    "pwa-512x512.png": (512, 512),
    "maskable-icon-512x512.png": (512, 512),
}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ICO_SIGNATURE = b"\x00\x00\x01\x00"


def _png_dimensions(path: Path) -> tuple[int, int] | None:
    data = path.read_bytes()
    if len(data) < 24 or data[:8] != PNG_SIGNATURE:
        return None
    return struct.unpack(">II", data[16:24])


def _check_icons(icons_dir: Path, label: str, errors: list[str]) -> None:
    svg_path = icons_dir / "favicon.svg"
    if not svg_path.is_file() or svg_path.stat().st_size == 0:
        errors.append(f"{label}: missing or empty favicon.svg ({svg_path})")
    elif "<svg" not in svg_path.read_text(encoding="utf-8", errors="ignore").lower():
        errors.append(f"{label}: favicon.svg does not contain an <svg> element")

    ico_path = icons_dir / "favicon.ico"
    if not ico_path.is_file() or ico_path.stat().st_size < 6:
        errors.append(f"{label}: missing or empty favicon.ico ({ico_path})")
    elif ico_path.read_bytes()[:4] != ICO_SIGNATURE:
        errors.append(f"{label}: favicon.ico does not start with a valid ICO header")

    for filename, expected_size in REQUIRED_PNG_SIZES.items():
        png_path = icons_dir / filename
        if not png_path.is_file() or png_path.stat().st_size == 0:
            errors.append(f"{label}: missing or empty {filename} ({png_path})")
            continue
        dims = _png_dimensions(png_path)
        if dims != expected_size:
            errors.append(
                f"{label}: {filename} dimensions {dims} != required {expected_size}"
            )


def _check_entry_html(entry_html: Path, errors: list[str]) -> None:
    if not entry_html.is_file():
        errors.append(f"entry_html: file not found ({entry_html})")
        return
    html = entry_html.read_text(encoding="utf-8")
    checks = (
        (
            r'<meta[^>]+name=["\']viewport["\'][^>]+viewport-fit=cover',
            "viewport meta tag with viewport-fit=cover",
        ),
        (
            r'<meta[^>]+name=["\']apple-mobile-web-app-capable["\'][^>]+content=["\']yes["\']',
            "apple-mobile-web-app-capable=yes meta tag",
        ),
        (
            r'<meta[^>]+name=["\']apple-mobile-web-app-status-bar-style["\']',
            "apple-mobile-web-app-status-bar-style meta tag",
        ),
        (
            r'<meta[^>]+name=["\']apple-mobile-web-app-title["\']',
            "apple-mobile-web-app-title meta tag",
        ),
        (
            r'<meta[^>]+name=["\']theme-color["\']',
            "theme-color meta tag",
        ),
        (
            r'<link[^>]+rel=["\']manifest["\']',
            'rel="manifest" link',
        ),
        (
            r'<link[^>]+rel=["\']icon["\'][^>]+favicon\.svg',
            "favicon.svg link",
        ),
        (
            r'<link[^>]+rel=["\']icon["\'][^>]+favicon\.ico',
            "favicon.ico link",
        ),
        (
            r'<link[^>]+rel=["\']apple-touch-icon["\'][^>]+apple-touch-icon\.png',
            "apple-touch-icon.png link",
        ),
    )
    for pattern, description in checks:
        if not re.search(pattern, html, re.IGNORECASE):
            errors.append(f"entry_html ({entry_html.name}): missing {description}")


def _check_dist(dist_dir: Path, mode: str, errors: list[str]) -> None:
    if not dist_dir.is_dir():
        errors.append(f"dist_dir: build directory not found ({dist_dir})")
        return

    manifest_path = dist_dir / "manifest.webmanifest"
    if not manifest_path.is_file():
        errors.append(f"dist: missing manifest.webmanifest ({manifest_path})")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"dist: invalid JSON in manifest.webmanifest: {exc}")
        else:
            for field in (
                "name",
                "short_name",
                "start_url",
                "scope",
                "theme_color",
                "background_color",
            ):
                if not manifest.get(field):
                    errors.append(f"dist: manifest.webmanifest missing {field!r}")
            if manifest.get("display") != "standalone":
                errors.append(
                    f"dist: manifest.webmanifest display must be 'standalone', got {manifest.get('display')!r}"
                )
            icons = manifest.get("icons")
            if not isinstance(icons, list) or not icons:
                errors.append("dist: manifest.webmanifest missing icons list")

    if mode == "vite-pwa":
        sw_candidates = (dist_dir / "sw.js", dist_dir / "registerSW.js")
        if not any(p.is_file() and p.stat().st_size > 0 for p in sw_candidates):
            errors.append(
                f"dist: missing service worker (expected sw.js or registerSW.js in {dist_dir})"
            )

    _check_icons(dist_dir, "dist", errors)


def _check_css_ratchet(repo_root: Path, errors: list[str]) -> None:
    baseline_path = repo_root / "frontend-css-baseline.json"
    if not baseline_path.is_file():
        return
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    for rel_path, max_lines in baseline.items():
        css_path = repo_root / rel_path
        if not css_path.is_file():
            continue
        actual_lines = len(css_path.read_text(encoding="utf-8").splitlines())
        if actual_lines > int(max_lines):
            errors.append(
                f"css-ratchet: {rel_path} has {actual_lines} lines, exceeding baseline {max_lines}"
            )


def check_repo(repo_root: Path, *, check_dist: bool = False) -> list[str]:
    config_path = repo_root / "frontend-standard.toml"
    if not config_path.is_file():
        return []

    errors: list[str] = []
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    for key in REQUIRED_CONFIG_KEYS:
        if key not in config or config[key] in ("", None):
            errors.append(f"frontend-standard.toml: missing required key {key!r}")
    if errors:
        return errors

    mode = str(config["mode"])
    if mode not in VALID_MODES:
        errors.append(
            f"frontend-standard.toml: mode {mode!r} must be one of {VALID_MODES}"
        )
        return errors

    icons_dir = repo_root / str(config["icons_dir"])
    entry_html = repo_root / str(config["entry_html"])
    dist_dir = repo_root / str(config["dist_dir"])

    _check_icons(icons_dir, "icons_dir", errors)
    _check_entry_html(entry_html, errors)
    if check_dist or dist_dir.is_dir():
        _check_dist(dist_dir, mode, errors)
    _check_css_ratchet(repo_root, errors)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate fleet front-end PWA, iOS Safari, and favicon contracts."
    )
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--check-dist", action="store_true")
    args = parser.parse_args(argv)

    errors = check_repo(args.repo.resolve(), check_dist=args.check_dist)
    if errors:
        for err in errors:
            print(f"frontend-standard-gate: FAIL: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
