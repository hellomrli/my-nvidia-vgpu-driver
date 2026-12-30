#!/usr/bin/env python3
"""Resolve current Unraid channels plus ich777's latest preparation kernel."""

from html.parser import HTMLParser
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlparse
from urllib.request import Request


spec = importlib.util.spec_from_file_location("http_fetch", Path(__file__).with_name("http_fetch.py"))
http = importlib.util.module_from_spec(spec)
spec.loader.exec_module(http)


# This is the catalog used by the official download_list page's VersionsTable.
CATALOG_URL = "https://releases.unraid.net/json?includePublic=1"
ICH777_URL = "https://api.github.com/repos/ich777/unraid_kernel/releases/latest"
VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:-(beta|rc)\.?([0-9]+))?")
STATUSES = {"supported", "security-updates", "superseded", "eol"}
DOCS_NOTES_URL = re.compile(
    r"https://docs\.unraid\.net/unraid-os/release-notes/[0-9A-Za-z.-]+/?")
CHANGELOG_RELEASE_URL = re.compile(
    r"https://releases\.unraid\.net/dl/changelog/(?:stable|next)/[0-9A-Za-z.-]+/"
    r"[0-9a-f]{64}/[0-9A-Za-z._-]+\.(?:txt|md)")
CHANGELOG_DOCS_URL = re.compile(
    r"https://releases\.unraid\.net/dl/changelog/github/unraid/docs/main/"
    r"docs/unraid-os/release-notes/[0-9A-Za-z._-]+\.md")
# Full ich777 kernel source archives are ~280 MiB; reject small/corrupt uploads
# (e.g. ~1 MiB partial archives missing Module.symvers).
MIN_ICH777_ARCHIVE_BYTES = 50 * 1024 * 1024


def version_key(version):
    match = VERSION.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError(f"Unrecognized public Unraid version: {version!r}")
    major, minor, patch, stage, number = match.groups()
    return (int(major), int(minor), int(patch), {"beta": 0, "rc": 1, None: 2}[stage], int(number or 0))


def current_releases(catalog):
    if not isinstance(catalog, list) or not catalog:
        raise ValueError("Missing official Unraid release catalog")
    eligible = {}
    for release in catalog:
        if not isinstance(release, dict) or type(release.get("public")) is not bool:
            raise ValueError("Invalid Unraid catalog entry")
        if not release["public"]:
            continue
        key = version_key(release.get("version"))
        status = release.get("supportStatus")
        if status not in STATUSES:
            raise ValueError("Missing/unknown release support status; refusing stale fallback")
        if status not in ("supported", "security-updates"):
            continue
        if key in eligible:
            raise ValueError("Duplicate public release version")
        eligible[key] = release
    stable_keys = [key for key in eligible if key[3] == 2]
    if not stable_keys:
        raise ValueError("No current public stable release in official catalog")
    stable = max(stable_keys)
    # Old RCs must not survive promotion to stable or keep old kernels alive.
    next_keys = [key for key in eligible if key[3] < 2 and key > stable]
    return {"stable": eligible[stable], "next": eligible[max(next_keys)] if next_keys else None}


class ReleaseNotes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_main = False
        self.in_h1 = False
        self.titles = []
        self.title = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.in_main = True
        if self.in_main and tag == "h1":
            self.in_h1 = True
            self.title = []
        if self.in_main and tag in ("p", "li", "h1", "h2", "h3", "h4"):
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag == "h1" and self.in_h1:
            self.titles.append("".join(self.title).strip())
            self.in_h1 = False
        if tag == "main":
            self.in_main = False
        if self.in_main and tag in ("p", "li", "h1", "h2", "h3", "h4"):
            self.text.append("\n")

    def handle_data(self, data):
        if self.in_main:
            self.text.append(data)
        if self.in_h1:
            self.title.append(data)


def kernel_from_notes(html, version):
    page = ReleaseNotes()
    page.feed(html)
    if len(page.titles) != 1 or not re.match(r"^Version\s+" + re.escape(version) + r"(?:\s|$)", page.titles[0]):
        raise ValueError(f"Release notes do not describe catalog version {version}")
    text = "".join(page.text)
    kernels = set(re.findall(
        r"(?i)Linux kernel\s*:\s*(?:(?:update to|version)\s*:?\s*)?"
        r"([0-9]+\.[0-9]+\.[0-9]+)(?:-Unraid)?\b(?!\.[0-9])", text))
    if len(kernels) != 1:
        raise ValueError(f"Missing/ambiguous Linux kernel in {version} release notes")
    return kernels.pop() + "-Unraid"


def kernel_from_changelog(text, version):
    lines = [line.strip() for line in text.splitlines()]
    if lines:
        lines[0] = lines[0].lstrip("\ufeff")
    titles = [line for line in lines if line.startswith("# ")]
    if len(titles) != 1 or not re.match(
            r"^#\s+Version\s+" + re.escape(version) + r"(?:\s|$)", titles[0]):
        raise ValueError(f"Release notes do not describe catalog version {version}")
    kernels = set()
    section_level = 0
    for line in lines:
        heading = re.match(r"^(#{2,6})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip().lower()
            if title == "linux kernel":
                section_level = level
            elif section_level and level <= section_level:
                section_level = 0
            continue
        if section_level:
            for match in re.finditer(
                    r"(?i)(?:Linux kernel\s*:\s*(?:(?:update to|version)\s*:?\s*)?|\bversion\s*:?\s*)"
                    r"`?([0-9]+\.[0-9]+\.[0-9]+)(?:-Unraid)?\b(?!\.[0-9])", line):
                kernels.add(match.group(1))
    if len(kernels) != 1:
        raise ValueError(f"Missing/ambiguous Linux kernel in {version} release notes")
    return kernels.pop() + "-Unraid"


def is_official_changelog_url(url):
    return (isinstance(url, str) and ".." not in url
            and bool(CHANGELOG_RELEASE_URL.fullmatch(url) or CHANGELOG_DOCS_URL.fullmatch(url)))


def release_notes_sources(release):
    sources = []
    pretty = release.get("changelog_pretty")
    if pretty not in ("", None):
        if not isinstance(pretty, str) or ".." in pretty or not DOCS_NOTES_URL.fullmatch(pretty):
            raise ValueError("Release catalog lacks an official release-notes URL")
        sources.append((pretty.rstrip("/") + "/", "html"))
    changelog = release.get("changelog")
    if changelog not in ("", None):
        if is_official_changelog_url(changelog):
            sources.append((changelog, "text"))
        elif not sources:
            raise ValueError("Release catalog lacks an official release-notes URL")
    if not sources:
        raise ValueError("Release catalog lacks an official release-notes URL")
    return sources


def resolve_channel(release, fetch_text):
    sources = release_notes_sources(release)
    last_error = None
    for index, (url, kind) in enumerate(sources):
        parser = kernel_from_notes if kind == "html" else kernel_from_changelog
        try:
            kernel = parser(fetch_text(url), release["version"])
            return {"version": release["version"], "release_notes": url,
                    "kernel_release": kernel}
        except (OSError, ValueError) as error:
            if "TLS certificate verification failed" in str(error) or index + 1 == len(sources):
                raise
            last_error = error
            print(f"::warning::Failed to read Unraid {release['version']} metadata from {url} "
                  f"({error}); falling back to official changelog.", file=sys.stderr)
    raise last_error


def resolve_ich777(archive):
    if not isinstance(archive, dict):
        raise ValueError("Invalid ich777 latest kernel release")
    kernel = archive.get("tag_name")
    if not isinstance(kernel, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-Unraid", kernel):
        raise ValueError("Invalid ich777 latest kernel release")
    draft = archive.get("draft")
    assets = archive.get("assets")
    if type(draft) is not bool or not isinstance(assets, list):
        raise ValueError("Invalid ich777 latest kernel release")
    if draft:
        return None, f"ich777 latest release {kernel} is still a draft; skipping preparation target"
    asset_name = f"linux-{kernel}.tar.xz"
    matched = [asset for asset in assets
               if isinstance(asset, dict) and asset.get("name") == asset_name]
    if not matched:
        return None, f"ich777 latest release {kernel} has no {asset_name} asset yet; skipping preparation target"
    uploaded = [asset for asset in matched
                if asset.get("state") == "uploaded" and type(asset.get("size")) is int]
    if not uploaded:
        return None, f"ich777 latest release {kernel} asset {asset_name} is not fully uploaded; skipping preparation target"
    size = max(asset["size"] for asset in uploaded)
    if size < MIN_ICH777_ARCHIVE_BYTES:
        size_mb = size / (1024 * 1024)
        min_mb = MIN_ICH777_ARCHIVE_BYTES // (1024 * 1024)
        return None, (f"ich777 latest release {kernel} archive {asset_name} is only {size_mb:.1f} MiB "
                      f"(< {min_mb} MiB minimum); skipping likely incomplete upstream archive")
    return {"kernel_release": kernel,
            "release_url": f"https://github.com/ich777/unraid_kernel/releases/tag/{kernel}"}, None


def fetch(url):
    headers = {"User-Agent": "my-nvidia-vgpu-driver/kernel-resolver",
               "Accept": "application/json, text/html;q=0.9"}
    if urlparse(url).hostname == "api.github.com" and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    request = Request(url, headers=headers)
    return http.get_bytes(request, limit=4 * 1024 * 1024, same_host=True,
                          retry_forbidden=urlparse(url).hostname != "api.github.com").decode("utf-8")


def resolve(fetch_text=fetch):
    releases = current_releases(json.loads(fetch_text(CATALOG_URL)))
    result = {}
    for channel, release in releases.items():
        if release is None:
            result[channel] = None
            continue
        result[channel] = resolve_channel(release, fetch_text)
    ich777, ich777_warning = resolve_ich777(json.loads(fetch_text(ICH777_URL)))
    result["ich777"] = ich777
    if ich777_warning:
        result["ich777_warning"] = ich777_warning
        print(f"::warning::{ich777_warning}", file=sys.stderr)
    result["kernel_releases"] = sorted({
        result[channel]["kernel_release"]
        for channel in ("stable", "next", "ich777")
        if result[channel]
    })
    return result


def main():
    result = resolve()
    print(json.dumps(result, indent=2))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write("kernel_releases=" + json.dumps(result["kernel_releases"]) + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
            output.write("### Current Unraid build targets\n\n")
            for channel in ("stable", "next"):
                release = result[channel]
                output.write(f"- {channel}: " + (f"[{release['version']}]({release['release_notes']})"
                             f" / `{release['kernel_release']}`" if release else "no current public prerelease") + "\n")
            archive = result["ich777"]
            if archive:
                output.write(f"- ich777 preparation: [{archive['kernel_release']}]({archive['release_url']})\n")
            else:
                reason = result.get("ich777_warning") or "unavailable"
                output.write(f"- ich777 preparation: skipped ({reason})\n")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"ERROR: {error}")
