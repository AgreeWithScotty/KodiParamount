#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rebuild the KodiParamount Pages feeds from add-on folders.

testing branch add-on folders are published to docs/testing.
release branch add-on folders are published to the public feed (docs/).
A branch with no add-on folders is left unpublished, so an empty release
does not wipe the files already on main.
"""

import argparse
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
PAGES = "https://agreewithscotty.github.io/KodiParamount"
REPO_ID = "repository.kodiparamount"
TESTING_REPO_ID = "repository.kodiparamount.testing"
ZIP_DATE = (1980, 1, 1, 0, 0, 0)
SKIP_TOP = {".git", ".github", "docs", "tools", ".sources"}
SKIP_DIRS = {"__pycache__", ".git"}
SKIP_SUFFIXES = (".zip", ".pyc", ".pyo", ".tmp")
# Same expression Kodi compiles in CHTTPDirectory::GetDirectory.
# Kodi's CRegExp sets PCRE_DOTALL, so "." crosses newlines.
KODI_LINK = re.compile(
    r'<a href="([^"]*)"[^>]*>\s*(.*?)\s*</a>(.+?)(?=<a|</tr|$)',
    re.IGNORECASE | re.DOTALL,
)


def fail(message):
    print("error: %s" % message, file=sys.stderr)
    raise SystemExit(1)


def write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() == data:
        return
    path.write_bytes(data)


def addon_fragment(text):
    """Return the <addon> element, without the XML declaration."""
    text = text.strip().lstrip("\ufeff")
    if text.startswith("<?xml"):
        text = text.split("?>", 1)[1].strip()
    if not text.startswith("<addon ") and not text.startswith("<addon>"):
        fail("addon.xml does not start with an addon element")
    return text


def addon_id_version(text):
    root = ET.fromstring(addon_fragment(text).encode("utf-8"))
    return root.attrib["id"], root.attrib["version"]


def read_zip_addon_xml(data, addon_id):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        name = "%s/addon.xml" % addon_id
        try:
            raw = archive.read(name)
        except KeyError:
            fail("%s is missing from the zip" % name)
    return raw.decode("utf-8")


def zip_directory(addon_dir, dest):
    """Write a Kodi add-on zip. The archive root is the add-on id."""
    addon_id = addon_dir.name
    files = []
    for folder, dirs, names in os.walk(addon_dir):
        dirs[:] = sorted(name for name in dirs if name not in SKIP_DIRS)
        for name in names:
            if name.endswith(SKIP_SUFFIXES):
                continue
            full = Path(folder) / name
            if not full.is_file():
                continue
            rel = full.relative_to(addon_dir.parent).as_posix()
            files.append((rel, full))
    files.sort()
    if "%s/addon.xml" % addon_id not in [rel for rel, _full in files]:
        fail("%s has no addon.xml" % addon_dir)

    dest.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for rel, full in files:
            info = zipfile.ZipInfo(filename=rel, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            info.flag_bits = 0
            archive.writestr(info, full.read_bytes(), compresslevel=9)
    data = buffer.getvalue()
    packed = read_zip_addon_xml(data, addon_id)
    if addon_fragment(packed) != addon_fragment((addon_dir / "addon.xml").read_text(encoding="utf-8")):
        fail("%s zip addon.xml does not match the source" % addon_id)
    write_bytes(dest, data)
    return data


def find_addons(source):
    """Top-level add-on folders. A directory without addon.xml is not published."""
    found = []
    if not source.is_dir():
        fail("missing source %s" % source)
    for child in sorted(source.iterdir()):
        if not child.is_dir() or child.name in SKIP_TOP or child.name.startswith("."):
            continue
        addon_xml = child / "addon.xml"
        if not addon_xml.is_file():
            if child.name.startswith(("plugin.", "script.", "repository.", "resource.", "service.")):
                print("leaving %s unpublished (no addon.xml)" % child.name)
            continue
        text = addon_xml.read_text(encoding="utf-8")
        addon_id, version = addon_id_version(text)
        if addon_id != child.name:
            fail("%s has id %s" % (addon_xml, addon_id))
        found.append((addon_id, version, child, addon_fragment(text)))
    return found


def kodi_link_targets(html):
    """Return hrefs Kodi's HTTP directory parser would keep."""
    found = []
    for match in KODI_LINK.finditer(html):
        href = match.group(1)
        name = match.group(2).strip()
        if href.startswith("/"):
            href = href[1:]
        link = href.split("?", 1)[0].split("#", 1)[0]
        if link.endswith("/"):
            link = link[:-1]
        if link in ("", ".."):
            continue
        if name != link and not (":" in name and "./" + name == link):
            continue
        found.append(href)
    return found


def index_paths(directory):
    """Apache index title and the folder URL Kodi concatenates the href onto."""
    if directory == DOCS:
        return "/KodiParamount", PAGES + "/"
    rel = directory.relative_to(DOCS).as_posix().strip("/")
    return "/KodiParamount/" + rel, "%s/%s/" % (PAGES, rel)


def write_index(directory, zips):
    """Write an Apache HTML listing Kodi parses. Each href is a zip filename."""
    index_of, folder_url = index_paths(directory)
    rows = []
    names = []
    for zip_name, size_bytes in zips:
        if zip_name.startswith(("/", ".")) or "/" in zip_name or "\\" in zip_name:
            fail("index href must be a plain filename, not %s" % zip_name)
        kilobytes = max(1, size_bytes // 1024)
        rows.append(
            '<tr><td valign="top">&nbsp;</td><td><a href="%s">%s</a></td>'
            '<td align="right">1980-01-01 00:00  </td>'
            '<td align="right"> %dK</td><td>&nbsp;</td></tr>\n'
            % (zip_name, zip_name, kilobytes)
        )
        names.append(zip_name)
    for extra in ("addons.xml", "addons.xml.md5"):
        extra_path = directory / extra
        if not extra_path.is_file():
            continue
        kilobytes = max(1, extra_path.stat().st_size // 1024)
        rows.append(
            '<tr><td valign="top">&nbsp;</td><td><a href="%s">%s</a></td>'
            '<td align="right">1980-01-01 00:00  </td>'
            '<td align="right"> %dK</td><td>&nbsp;</td></tr>\n'
            % (extra, extra, kilobytes)
        )
    expected = names + ["addons.xml", "addons.xml.md5"]
    html = (
        '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 3.2 Final//EN">\n'
        "<html>\n"
        " <head>\n"
        "  <title>Index of %s</title>\n"
        " </head>\n"
        " <body>\n"
        "<h1>Index of %s</h1>\n"
        "  <table>\n"
        '   <tr><th valign="top">&nbsp;</th><th><a href="?C=N;O=D">Name</a></th>'
        '<th><a href="?C=M;O=A">Last modified</a></th>'
        '<th><a href="?C=S;O=A">Size</a></th>'
        '<th><a href="?C=D;O=A">Description</a></th></tr>\n'
        '   <tr><th colspan="5"><hr></th></tr>\n'
        "%s"
        '   <tr><th colspan="5"><hr></th></tr>\n'
        "</table>\n"
        "</body></html>\n"
    ) % (index_of, index_of, "".join(rows))
    targets = kodi_link_targets(html)
    if targets != expected:
        fail("index.html is not readable by Kodi's HTTP directory parser: %r" % (targets,))
    directory_path = folder_url.split("://", 1)[1].split("/", 1)[1]
    for zip_name in expected:
        resolved = urllib.parse.urljoin(folder_url, zip_name)
        if resolved != folder_url + zip_name:
            fail("index.html href does not resolve under %s: %s" % (folder_url, resolved))
        kodi_url = "https://agreewithscotty.github.io/" + directory_path + zip_name
        if kodi_url != resolved:
            fail("Kodi would request %s instead of %s" % (kodi_url, resolved))
    write_bytes(directory / "index.html", html.encode("utf-8"))


def write_addons_xml(directory, fragments):
    ordered = [fragments[addon_id] for addon_id in sorted(fragments)]
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        "<addons>\n" + "\n".join(ordered) + "\n</addons>\n"
    )
    data = document.encode("utf-8")
    root = ET.fromstring(data)
    ids = [element.attrib["id"] for element in root.findall("addon")]
    if ids != sorted(fragments):
        fail("addons.xml lists %s" % ids)
    write_bytes(directory / "addons.xml", data)
    digest = hashlib.md5(data).hexdigest()
    write_bytes(directory / "addons.xml.md5", (digest + "\n").encode("utf-8"))
    return digest


def publish_tree(source, output, public):
    """Publish add-on folders from source into one feed directory."""
    label = "public" if public else output.relative_to(DOCS).as_posix()
    addons = find_addons(source)
    if not addons:
        print("%s: no add-on folders; leaving %s unchanged" % (label, output))
        return
    output.mkdir(parents=True, exist_ok=True)
    fragments = {}
    root_zips = []
    published_ids = set()
    for addon_id, version, addon_dir, fragment in addons:
        if public and addon_id == TESTING_REPO_ID:
            print("%s: leaving %s off the public feed" % (label, addon_id))
            continue
        filename = "%s-%s.zip" % (addon_id, version)
        dest_dir = output / addon_id
        dest = dest_dir / filename
        data = zip_directory(addon_dir, dest)
        for art in ("icon.png", "fanart.jpg"):
            source_art = addon_dir / art
            target = dest_dir / art
            if source_art.is_file():
                write_bytes(target, source_art.read_bytes())
            elif target.is_file():
                target.unlink()
        for stale in dest_dir.glob("%s-*.zip" % addon_id):
            if stale.name != filename:
                stale.unlink()
        fragments[addon_id] = fragment
        published_ids.add(addon_id)
        print("%s: %s %s (%s bytes)" % (label, addon_id, version, len(data)))
        # The testing folder lists its own repository zip. The public folder
        # lists repository.kodiparamount. Both stay at the feed root for Kodi's
        # file manager, next to the datadir copy.
        root_ids = (REPO_ID,) if public else (TESTING_REPO_ID, REPO_ID)
        if addon_id in root_ids:
            write_bytes(output / filename, data)
            root_zips.append((filename, len(data)))

    keep = {".nojekyll"}
    if public:
        keep.add("testing")
    for child in list(output.iterdir()):
        if child.name in keep or child.name in published_ids:
            continue
        if child.is_dir():
            shutil.rmtree(child)
        elif child.is_file() and child.suffix == ".zip" and child.name not in {name for name, _size in root_zips}:
            child.unlink()

    digest = write_addons_xml(output, fragments)
    if not public:
        root_zips.sort(key=lambda item: (0 if item[0].startswith(TESTING_REPO_ID) else 1, item[0]))
    if root_zips:
        write_index(output, root_zips)
        print("%s install zip %s" % (label, ", ".join(name for name, _size in root_zips)))
    else:
        print("%s: no repository zip was written for the file manager" % label)
    if public:
        nojekyll = output / ".nojekyll"
        if not nojekyll.exists():
            write_bytes(nojekyll, b"")
    print("%s addons.xml md5 %s" % (label, digest))


def ref_exists(ref):
    result = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", "%s^{commit}" % ref],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def extract_ref(ref, dest):
    proc = subprocess.run(
        ["git", "-C", str(ROOT), "archive", "--format=tar", ref],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        fail("git archive %s failed: %s" % (ref, proc.stderr.decode("utf-8", "replace").strip()))
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        archive.extractall(dest, filter="data")


def publish_ref(ref, output, public):
    if not ref_exists(ref):
        fail("%s does not exist" % ref)
    with tempfile.TemporaryDirectory() as tmp:
        extract_ref(ref, Path(tmp))
        publish_tree(Path(tmp), output, public)


def main():
    parser = argparse.ArgumentParser(description="Rebuild the KodiParamount Pages feeds.")
    parser.add_argument("--testing-ref", help="Git ref whose add-on folders fill docs/testing.")
    parser.add_argument("--release-ref", help="Git ref whose add-on folders fill the public docs feed.")
    parser.add_argument(
        "--source",
        type=Path,
        help="Publish this working tree to both the public feed and docs/testing.",
    )
    parser.add_argument(
        "--testing-source",
        type=Path,
        help="Publish this working tree to docs/testing only. The public feed is not changed.",
    )
    args = parser.parse_args()
    if args.testing_source:
        publish_tree(args.testing_source.resolve(), DOCS / "testing", public=False)
        return
    if args.source:
        source = args.source.resolve()
        publish_tree(source, DOCS, public=True)
        publish_tree(source, DOCS / "testing", public=False)
        return
    if not args.testing_ref and not args.release_ref:
        fail("pass --source, --testing-source, or --testing-ref and --release-ref")
    if args.release_ref:
        publish_ref(args.release_ref, DOCS, public=True)
    if args.testing_ref:
        publish_ref(args.testing_ref, DOCS / "testing", public=False)


if __name__ == "__main__":
    main()
