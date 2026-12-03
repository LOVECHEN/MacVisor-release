#!/usr/bin/env python3
"""Archive official builds to GitHub Releases. All source-specific values
(hosts, paths, asset naming, product label) are supplied at run time via the
``MACVISOR_MIRROR_CONFIG`` secret (JSON) — nothing source-specific is baked in."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

USER_AGENT = "release-mirror/1.0"
CONFIG_ENV = "MACVISOR_MIRROR_CONFIG"
MAX_ASSET_BYTES = 2_000_000_000
SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"

_PRERELEASE_RE = re.compile(r"-")
_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:-[0-9A-Za-z.]+)?")


@dataclass(frozen=True)
class Config:
    appcast_host: str
    appcast_path: str
    files_host: str
    files_prefix: str
    asset_template: str   # e.g. "<Name>-{version}.zip"
    product_label: str    # release-title label

    @property
    def appcast_url(self) -> str:
        return f"https://{self.appcast_host}{self.appcast_path}"

    def asset_name(self, version: str) -> str:
        return self.asset_template.format(version=version)


def load_config(source: dict) -> Config:
    try:
        config = Config(
            appcast_host=str(source["appcast_host"]),
            appcast_path=str(source["appcast_path"]),
            files_host=str(source["files_host"]),
            files_prefix=str(source["files_prefix"]),
            asset_template=str(source["asset_template"]),
            product_label=str(source["product_label"]),
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid mirror config: {exc}") from exc
    if not config.appcast_path.startswith("/"):
        raise ValueError("appcast_path must start with '/'")
    if not (config.files_prefix.startswith("/") and config.files_prefix.endswith("/")):
        raise ValueError("files_prefix must start and end with '/'")
    if "{version}" not in config.asset_template:
        raise ValueError("asset_template must contain '{version}'")
    return config


def load_config_from_env(config_path: str | None) -> Config:
    if config_path:
        text = Path(config_path).read_text(encoding="utf-8")
    else:
        text = os.environ.get(CONFIG_ENV, "").strip()
        if not text:
            raise ValueError(
                f"No mirror config: set the {CONFIG_ENV} environment variable "
                "(a GitHub Actions secret in CI) or pass --config <file.json>."
            )
    return load_config(json.loads(text))


def version_key(version: str) -> tuple[int, ...]:
    head = version.split("-", 1)[0]
    return tuple(int(part) for part in head.split("."))


@dataclass(frozen=True)
class Build:
    version: str
    build: int
    url: str
    asset_name: str
    title: str

    @property
    def prerelease(self) -> bool:
        return bool(_PRERELEASE_RE.search(self.version))

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def sort_key(self) -> int:
        return self.build


def _text(item: ET.Element, tag: str) -> str:
    node = item.find(tag)
    return (node.text or "").strip() if node is not None else ""


def parse_appcast(config: Config, xml_text: str) -> list[Build]:
    root = ET.fromstring(xml_text)
    builds: list[Build] = []
    for item in root.iter("item"):
        version = _text(item, f"{{{SPARKLE_NS}}}shortVersionString")
        build_str = _text(item, f"{{{SPARKLE_NS}}}version")
        enclosure = item.find("enclosure")
        url = enclosure.get("url", "").strip() if enclosure is not None else ""
        if not (version and build_str and url) or not _VERSION_RE.fullmatch(version):
            continue
        try:
            build = int(build_str)
        except ValueError:
            continue
        channel = "pre-release" if _PRERELEASE_RE.search(version) else "stable"
        builds.append(Build(
            version=version, build=build, url=url,
            asset_name=config.asset_name(version),
            title=f"{config.product_label} {version} (build {build}) · {channel}",
        ))
    return builds


def validate_file_url(config: Config, url: str, asset_name: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != config.files_host
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Unexpected download URL")
    if not parsed.path.startswith(config.files_prefix):
        raise ValueError("Download URL does not match the expected path prefix")
    if Path(parsed.path).name != asset_name:
        raise ValueError("Download URL file name does not match the expected asset")


def fetch_appcast(config: Config) -> list[Build]:
    request = urllib.request.Request(config.appcast_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        final = urllib.parse.urlparse(response.geturl())
        if final.hostname != config.appcast_host:
            raise ValueError("Appcast redirected off the configured host")
        xml_text = response.read().decode("utf-8", errors="replace")
    builds = parse_appcast(config, xml_text)
    if not builds:
        raise ValueError("Appcast contained no usable items")
    return builds


def download(config: Config, build: Build, destination: Path) -> str:
    validate_file_url(config, build.url, build.asset_name)
    request = urllib.request.Request(build.url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(request, timeout=300) as response:
        if response.geturl() != build.url:
            validate_file_url(config, response.geturl(), build.asset_name)
        with destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ASSET_BYTES:
                    raise ValueError(f"{build.asset_name} exceeds {MAX_ASSET_BYTES} bytes")
                output.write(chunk)
                digest.update(chunk)
    if size == 0:
        raise ValueError(f"{build.asset_name} is empty")
    return digest.hexdigest()


def list_release_tags(repo: str) -> set[str]:
    tags: set[str] = set()
    page = 1
    while True:
        result = subprocess.check_output(
            ["gh", "api", f"repos/{repo}/releases?per_page=100&page={page}"], text=True
        )
        batch = json.loads(result)
        tags.update(release["tag_name"] for release in batch)
        if len(batch) < 100:
            return tags
        page += 1


def release_is_incomplete(repo: str, build: Build) -> bool:
    expected = {build.asset_name, "SHA256SUMS.txt"}
    result = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/releases/tags/{urllib.parse.quote(build.tag, safe='')}",
         "--jq", '[.assets[] | select(.state == "uploaded") | .name]'],
        text=True,
    )
    return not expected.issubset(set(json.loads(result)))


def publish(repo: str, config: Config, build: Build, is_latest: bool, repair: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="release-") as temporary:
        directory = Path(temporary)
        asset = directory / build.asset_name
        checksum = download(config, build, asset)
        line = f"{checksum}  {build.asset_name}"
        checksums = directory / "SHA256SUMS.txt"
        checksums.write_text(line + "\n", encoding="utf-8")
        if repair:
            subprocess.run(["gh", "release", "upload", build.tag, str(asset), str(checksums),
                            "--repo", repo, "--clobber"], check=True)
            return
        notes = directory / "RELEASE_NOTES.md"
        notes.write_text(
            f"{build.title}\n\n"
            "Mirrored byte-for-byte for version archival / offline use.\n\n"
            f"**SHA-256**\n```\n{line}\n```\n",
            encoding="utf-8",
        )
        subprocess.run([
            "gh", "release", "create", build.tag,
            "--repo", repo,
            "--title", build.title,
            "--notes-file", str(notes),
            "--prerelease" if build.prerelease else "--latest" if is_latest else "--latest=false",
            str(asset), str(checksums),
        ], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--include-prereleases", action="store_true")
    parser.add_argument("--max-per-run", type=int, default=16)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.max_per_run <= 128:
        parser.error("--max-per-run must be between 1 and 128")

    try:
        config = load_config_from_env(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1

    # On GitHub Actions, mask the source strings so no accidental print can leak
    # the source layout into the public run log.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for secret in (config.appcast_url, config.appcast_host, config.files_host,
                       config.appcast_path, config.files_prefix, config.asset_template):
            if secret:
                print(f"::add-mask::{secret}", flush=True)

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        print("Config error: GITHUB_REPOSITORY is not set", file=sys.stderr)
        return 1

    try:
        builds = fetch_appcast(config)
    except Exception as exc:  # noqa: BLE001
        print(f"Appcast fetch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if not args.include_prereleases:
        builds = [b for b in builds if not b.prerelease]
    if not builds:
        print("No builds to mirror after filtering.")
        return 0

    stable = [b for b in builds if not b.prerelease]
    latest_build = max(stable, key=lambda b: b.sort_key).build if stable else None

    try:
        mirrored = set() if args.dry_run else list_release_tags(repo)
    except Exception as exc:  # noqa: BLE001
        print(f"Listing releases failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    pending = sorted(
        (b for b in builds if b.tag not in mirrored or release_is_incomplete(repo, b)),
        key=lambda b: b.sort_key,
    )
    print(f"Appcast has {len(builds)} builds; {len(pending)} not mirrored", flush=True)
    if args.dry_run:
        for b in pending[:args.max_per_run]:
            flag = " [Latest]" if b.build == latest_build else " [pre]" if b.prerelease else ""
            print(f"{b.tag}  ({b.title}){flag}")
        return 0

    failures = published = 0
    for build in pending:
        if published >= args.max_per_run:
            break
        try:
            publish(repo, config, build, is_latest=build.build == latest_build,
                    repair=build.tag in mirrored)
            published += 1
            print(f"Published {build.tag} ({published}/{args.max_per_run})", flush=True)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"Failed {build.tag}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    print(f"Published {published}; remaining {len(pending) - published}; failures {failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
