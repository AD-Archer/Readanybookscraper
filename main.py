#!/usr/bin/env python3
"""Scrape chapter pages/assets and build an EPUB.

All generated files are always written under: output/<name>/
"""

import argparse
import os
import re
import sys
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape
from collections import deque
from pathlib import Path

import requests
from bs4 import BeautifulSoup


HTML_EXTENSIONS = (".xhtml", ".html", ".htm")
ASSET_EXTENSIONS = (
    ".css",
    ".js",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".ttf",
    ".otf",
    ".woff",
    ".woff2",
)

OPF_NS = {
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}

NCX_NS = {"ncx": "http://www.daisy.org/z3986/2005/ncx/"}


def natural_key(value: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]


def normalize_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme:
        parsed = urllib.parse.urlparse("https://" + url)
    return urllib.parse.urlunparse(parsed._replace(fragment=""))


def slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip())
    cleaned = cleaned.strip("-._")
    return cleaned or "book"


def ensure_dir(path: Path):
    path.mkdir(parents=True, exist_ok=True)


def xml_text(value: str | None) -> str:
    return escape(value or "")


def xml_attr(value: str | None) -> str:
    return escape(value or "", {'"': '&quot;'})


def is_landing_ebook_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    return host.endswith("readanybook.com") and "/ebook/" in parsed.path


def extract_file_urls_from_text(text: str) -> set[str]:
    normalized = text.replace("\\/", "/").replace("&amp;", "&")
    pattern = re.compile(r"https?://files\.readanybook\.com[^\s\"'<>]+", re.IGNORECASE)
    return {normalize_url(match.group(0).rstrip(",);]")) for match in pattern.finditer(normalized)}


def choose_start_file_url(file_urls: list[str]) -> str | None:
    html_urls = [u for u in file_urls if urllib.parse.urlparse(u).path.lower().endswith(HTML_EXTENSIONS)]
    if not html_urls:
        return None

    for preferred in ("index_split_1", "chapter1", "title", "cover"):
        for url in html_urls:
            name = Path(urllib.parse.urlparse(url).path).name.lower()
            if preferred in name:
                return url

    return sorted(html_urls, key=natural_key)[0]


def discover_uid_opf_from_toc(session: requests.Session, toc_url: str) -> str | None:
    try:
        response = session.get(toc_url, timeout=20)
        response.raise_for_status()
        root = ET.fromstring(response.content)
        uid_meta = root.find("ncx:head/ncx:meta[@name='dtb:uid']", NCX_NS)
        if uid_meta is None:
            return None
        uid = (uid_meta.attrib.get("content") or "").strip()
        if not uid:
            return None
        candidate = normalize_url(urllib.parse.urljoin(toc_url, f"{uid}.opf"))
        if url_exists(session, candidate):
            return candidate
    except Exception:
        return None
    return None


def discover_opf_from_root(session: requests.Session, root_url: str) -> str | None:
    if not root_url.endswith("/"):
        root_url = root_url + "/"

    candidates = [
        urllib.parse.urljoin(root_url, "content.opf"),
        urllib.parse.urljoin(root_url, "package.opf"),
    ]

    for candidate in candidates:
        if url_exists(session, candidate):
            return normalize_url(candidate)

    toc_url = urllib.parse.urljoin(root_url, "toc.ncx")
    if url_exists(session, toc_url):
        uid_opf = discover_uid_opf_from_toc(session, toc_url)
        if uid_opf:
            return uid_opf

    return None


def discover_from_landing_page(session: requests.Session, landing_url: str) -> dict | None:
    response = session.get(landing_url, timeout=20)
    response.raise_for_status()

    urls = set(extract_file_urls_from_text(response.text))

    soup = BeautifulSoup(response.text, "html.parser")
    for tag, attr in (("a", "href"), ("iframe", "src"), ("script", "src"), ("link", "href")):
        for element in soup.find_all(tag):
            if not element.has_attr(attr):
                continue
            candidate = element[attr].strip()
            if "files.readanybook.com" in candidate:
                urls.add(normalize_url(urllib.parse.urljoin(landing_url, candidate)))

    data_link_bases: list[str] = []
    for element in soup.find_all(attrs={"data-link": True}):
        raw_link = (element.get("data-link") or "").strip()
        if not raw_link:
            continue
        candidate = normalize_url(urllib.parse.urljoin(landing_url, raw_link))
        if "files.readanybook.com" in candidate:
            if not candidate.endswith("/"):
                candidate = candidate + "/"
            data_link_bases.append(candidate)

    if data_link_bases:
        preferred_bases = []
        for base in sorted(set(data_link_bases), key=natural_key):
            # Some books are rooted directly under base/, others under base/ops/.
            root_candidates = [base, urllib.parse.urljoin(base, "ops/")]
            for root in root_candidates:
                opf_candidate = discover_opf_from_root(session, root)
                if not opf_candidate:
                    continue

                preferred_bases.append(root)
                urls.add(opf_candidate)

                toc_candidate = urllib.parse.urljoin(root, "toc.ncx")
                if url_exists(session, toc_candidate):
                    urls.add(toc_candidate)

                for page_name in (
                    "index_split_1.html",
                    "title.xhtml",
                    "title.html",
                    "chapter1.xhtml",
                    "chapter1.html",
                    "part1.xhtml",
                    "part1.html",
                    "xhtml/chapter1.html",
                    "xhtml/title.html",
                ):
                    page_url = urllib.parse.urljoin(root, page_name)
                    if url_exists(session, page_url):
                        urls.add(page_url)

        if preferred_bases:
            # keep strongest base first in case multiple mirrors are present
            strongest = preferred_bases[0]
            urls = {
                u
                for u in urls
                if ("files.readanybook.com" not in u)
                or u.startswith(strongest)
                or u.endswith("moby-dick.jpg")
                or u.endswith("the-big-splash.jpg")
            }

    if not urls:
        return None

    opf_url = None
    opf_candidates = sorted(
        [u for u in urls if urllib.parse.urlparse(u).path.lower().endswith(".opf")],
        key=natural_key,
    )
    if opf_candidates:
        opf_url = opf_candidates[0]

    start_url = choose_start_file_url(sorted(urls, key=natural_key))
    if not start_url and opf_url:
        try:
            parsed = parse_official_opf(session, opf_url)
            first_html = next(
                (item["url"] for item in parsed["manifest"] if item["href"].lower().endswith(HTML_EXTENSIONS)),
                None,
            )
            start_url = first_html
        except Exception:
            start_url = None

    if not start_url:
        return None

    return {
        "start_url": start_url,
        "opf_url": opf_url,
        "discovered_urls": sorted(urls, key=natural_key),
    }


def media_type_from_filename(name: str) -> str:
    ext = Path(name).suffix.lower()
    return {
        ".xhtml": "application/xhtml+xml",
        ".html": "application/xhtml+xml",
        ".htm": "application/xhtml+xml",
        ".css": "text/css",
        ".js": "text/javascript",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
        ".ttf": "application/x-font-ttf",
        ".otf": "font/otf",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
        ".ncx": "application/x-dtbncx+xml",
        ".xml": "application/xml",
    }.get(ext, "application/octet-stream")


def make_base_dir_url(start_url: str) -> str:
    parsed = urllib.parse.urlparse(start_url)
    folder = os.path.dirname(parsed.path)
    return f"{parsed.scheme}://{parsed.netloc}{folder}/"


def derive_ops_root_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    match = re.search(r"/ops(?:/|$)", parsed.path)
    if match:
        ops_path = parsed.path[: match.end()]
        if not ops_path.endswith("/"):
            ops_path += "/"
        return f"{parsed.scheme}://{parsed.netloc}{ops_path}"

    # Fallback for books that are not under /ops/, e.g. .../moby-dick.txt/content.opf
    folder = os.path.dirname(parsed.path)
    if not folder.endswith("/"):
        folder += "/"
    if folder == "/":
        return None
    return f"{parsed.scheme}://{parsed.netloc}{folder}"


def should_fetch_url(url: str, base_url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    base = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.netloc and parsed.netloc != base.netloc:
        return False
    return True


def parse_official_opf(session: requests.Session, opf_url: str) -> dict:
    response = session.get(opf_url, timeout=20)
    response.raise_for_status()

    root = ET.fromstring(response.content)

    metadata = {
        "title": "book",
        "language": "en",
        "identifier": "urn:uuid:00000000-0000-0000-0000-000000000000",
        "creator": None,
        "publisher": None,
        "date": None,
        "rights": None,
        "coverage": None,
        "type": None,
        "format": None,
        "description": None,
        "cover_id": None,
    }

    metadata_node = root.find("opf:metadata", OPF_NS)
    if metadata_node is not None:
        title = metadata_node.find("dc:title", OPF_NS)
        language = metadata_node.find("dc:language", OPF_NS)
        identifier = metadata_node.find("dc:identifier", OPF_NS)
        creator = metadata_node.find("dc:creator", OPF_NS)
        publisher = metadata_node.find("dc:publisher", OPF_NS)
        date = metadata_node.find("dc:date", OPF_NS)
        rights = metadata_node.find("dc:rights", OPF_NS)
        coverage = metadata_node.find("dc:coverage", OPF_NS)
        dc_type = metadata_node.find("dc:type", OPF_NS)
        dc_format = metadata_node.find("dc:format", OPF_NS)
        description = metadata_node.find("dc:description", OPF_NS)

        if title is not None and title.text:
            metadata["title"] = title.text.strip()
        if language is not None and language.text:
            metadata["language"] = language.text.strip()
        if identifier is not None and identifier.text:
            metadata["identifier"] = identifier.text.strip()
        if creator is not None and creator.text:
            metadata["creator"] = creator.text.strip()
        if publisher is not None and publisher.text:
            metadata["publisher"] = publisher.text.strip()
        if date is not None and date.text:
            metadata["date"] = date.text.strip()
        if rights is not None and rights.text:
            metadata["rights"] = rights.text.strip()
        if coverage is not None and coverage.text:
            metadata["coverage"] = coverage.text.strip()
        if dc_type is not None and dc_type.text:
            metadata["type"] = dc_type.text.strip()
        if dc_format is not None and dc_format.text:
            metadata["format"] = dc_format.text.strip()
        if description is not None and description.text:
            metadata["description"] = description.text.strip()

        for meta in metadata_node.findall("opf:meta", OPF_NS):
            if (meta.attrib.get("name") or "").lower() == "cover":
                metadata["cover_id"] = meta.attrib.get("content")
                break

    manifest = []
    manifest_node = root.find("opf:manifest", OPF_NS)
    if manifest_node is not None:
        for item in manifest_node.findall("opf:item", OPF_NS):
            item_id = item.attrib.get("id")
            href = item.attrib.get("href")
            media_type = item.attrib.get("media-type")
            if not item_id or not href:
                continue
            manifest.append(
                {
                    "id": item_id,
                    "href": href,
                    "media_type": media_type or media_type_from_filename(href),
                    "url": normalize_url(urllib.parse.urljoin(opf_url, href)),
                }
            )

    spine = []
    spine_node = root.find("opf:spine", OPF_NS)
    if spine_node is not None:
        for itemref in spine_node.findall("opf:itemref", OPF_NS):
            idref = itemref.attrib.get("idref")
            if idref:
                spine.append(
                    {
                        "idref": idref,
                        "linear": itemref.attrib.get("linear", "yes"),
                    }
                )

    guide = []
    guide_node = root.find("opf:guide", OPF_NS)
    if guide_node is not None:
        for ref in guide_node.findall("opf:reference", OPF_NS):
            href = ref.attrib.get("href")
            if not href:
                continue
            guide.append(
                {
                    "href": href,
                    "type": ref.attrib.get("type", ""),
                    "title": ref.attrib.get("title", ""),
                }
            )

    return {
        "opf_url": normalize_url(opf_url),
        "metadata": metadata,
        "manifest": manifest,
        "spine": spine,
        "guide": guide,
    }


def discover_official_opf_url(session: requests.Session, start_url: str) -> str | None:
    ops_root = derive_ops_root_url(start_url)
    if not ops_root:
        return None

    candidates = [
        urllib.parse.urljoin(ops_root, "content.opf"),
        urllib.parse.urljoin(ops_root, "package.opf"),
    ]

    toc_url = urllib.parse.urljoin(ops_root, "toc.ncx")
    try:
        toc_response = session.get(toc_url, timeout=20)
        toc_response.raise_for_status()
        toc_root = ET.fromstring(toc_response.content)
        uid_meta = toc_root.find("ncx:head/ncx:meta[@name='dtb:uid']", NCX_NS)
        if uid_meta is not None and uid_meta.attrib.get("content"):
            uid = uid_meta.attrib["content"].strip()
            candidates.insert(0, urllib.parse.urljoin(ops_root, f"{uid}.opf"))
    except Exception:
        pass

    for candidate in candidates:
        if url_exists(session, candidate):
            return normalize_url(candidate)

    return None


def url_exists(session: requests.Session, url: str, timeout: int = 10) -> bool:
    try:
        head = session.head(url, timeout=timeout, allow_redirects=True)
        if head.status_code == 200:
            return True
        if head.status_code in (403, 405):
            get = session.get(url, timeout=timeout, allow_redirects=True)
            return get.status_code == 200
        return False
    except Exception:
        return False


def extract_links_from_html(html_content: str, current_url: str, base_dir_url: str) -> set[str]:
    soup = BeautifulSoup(html_content, "html.parser")
    urls: set[str] = set()

    for tag, attr in [
        ("a", "href"),
        ("link", "href"),
        ("script", "src"),
        ("img", "src"),
        ("source", "src"),
        ("audio", "src"),
        ("video", "src"),
    ]:
        for elt in soup.find_all(tag):
            if not elt.has_attr(attr):
                continue
            value = elt[attr].strip()
            if value.startswith(("data:", "mailto:", "javascript:")):
                continue
            target = normalize_url(urllib.parse.urljoin(current_url, value))
            if should_fetch_url(target, base_dir_url):
                urls.add(target)

    for style in soup.find_all("style"):
        if not style.string:
            continue
        for match in re.finditer(r"@import\s+url\(['\"]?([^'\")]+)['\"]?\)", style.string, re.IGNORECASE):
            target = normalize_url(urllib.parse.urljoin(current_url, match.group(1)))
            if should_fetch_url(target, base_dir_url):
                urls.add(target)

    return urls


def discover_chapter_urls(
    session: requests.Session,
    start_url: str,
    base_dir_url: str,
    max_chapters: int = 400,
    max_consecutive_miss: int = 5,
) -> list[str]:
    response = session.get(start_url, timeout=20)
    response.raise_for_status()

    candidate_urls = {start_url}
    candidate_urls.update(extract_links_from_html(response.text, start_url, base_dir_url))

    if len([u for u in candidate_urls if u.lower().endswith(HTML_EXTENSIONS)]) < 2:
        basename = os.path.basename(urllib.parse.urlparse(start_url).path)
        match = re.match(r"([a-zA-Z_-]*?)(\d+)(\.[^.]+)$", basename)
        if match:
            prefix, _, suffix = match.groups()
            misses = 0
            for i in range(1, max_chapters + 1):
                candidate = urllib.parse.urljoin(start_url, f"{prefix}{i}{suffix}")
                if url_exists(session, candidate):
                    candidate_urls.add(normalize_url(candidate))
                    misses = 0
                else:
                    misses += 1
                    if misses >= max_consecutive_miss and len(candidate_urls) > 1:
                        break

    chapters = sorted(
        [u for u in candidate_urls if u.lower().endswith(HTML_EXTENSIONS)],
        key=natural_key,
    )
    return chapters or [start_url]


def local_path_for_url(url: str, download_dir: Path, base_dir_url: str, ops_root_url: str | None = None) -> Path:
    parsed = urllib.parse.urlparse(url)
    base = urllib.parse.urlparse(base_dir_url)

    if parsed.netloc != base.netloc:
        rel = Path(parsed.netloc) / parsed.path.lstrip("/")
    elif ops_root_url:
        ops_path = urllib.parse.urlparse(ops_root_url).path
        if parsed.path.startswith(ops_path):
            rel = Path(parsed.path[len(ops_path) :].lstrip("/"))
        else:
            rel = Path(parsed.path.lstrip("/"))
    else:
        rel = Path(parsed.path.lstrip("/"))

    if str(rel) in ("", ".") or str(rel).endswith("/"):
        rel = rel / "index.html"

    return download_dir / rel


def download_url(
    session: requests.Session,
    url: str,
    download_dir: Path,
    base_dir_url: str,
    ops_root_url: str | None = None,
) -> Path | None:
    local_path = local_path_for_url(url, download_dir, base_dir_url, ops_root_url)
    if local_path.exists():
        return local_path

    try:
        response = session.get(url, timeout=20)
        response.raise_for_status()
    except Exception as exc:
        print(f"WARN: failed to download {url}: {exc}")
        return None

    ensure_dir(local_path.parent)
    local_path.write_bytes(response.content)
    print(f"Saved: {url} -> {local_path}")
    return local_path


def crawl_and_download(
    start_url: str,
    download_dir: Path,
    max_pages: int,
    opf_url: str | None = None,
) -> dict:
    start_url = normalize_url(start_url)
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        }
    )

    discovered = None
    if is_landing_ebook_url(start_url):
        try:
            discovered = discover_from_landing_page(session, start_url)
        except Exception as exc:
            print(f"WARN: failed to resolve landing page routes ({start_url}): {exc}")

    if discovered:
        print(
            "Resolved landing URL to file routes: "
            f"start_url='{discovered['start_url']}', opf_url='{discovered['opf_url'] or 'none'}'"
        )
        start_url = discovered["start_url"]
        if not opf_url and discovered.get("opf_url"):
            opf_url = discovered["opf_url"]

    base_dir_url = make_base_dir_url(start_url)
    ops_root_url = derive_ops_root_url(opf_url or start_url)
    ensure_dir(download_dir)

    official_opf = None
    effective_opf_url = normalize_url(opf_url) if opf_url else discover_official_opf_url(session, start_url)
    if effective_opf_url:
        try:
            official_opf = parse_official_opf(session, effective_opf_url)
            print(
                "Loaded official OPF metadata: "
                f"title='{official_opf['metadata']['title']}', "
                f"manifest_items={len(official_opf['manifest'])}"
            )
        except Exception as exc:
            print(f"WARN: failed to load official OPF ({effective_opf_url}): {exc}")

    if official_opf and official_opf["manifest"]:
        seed_urls = [item["url"] for item in official_opf["manifest"]]
        if start_url not in seed_urls:
            seed_urls.insert(0, start_url)
        print(f"Discovered {len(seed_urls)} files from official manifest")
    else:
        chapters = discover_chapter_urls(session, start_url, base_dir_url)
        seed_urls = chapters
        print(f"Discovered {len(chapters)} chapter pages")

    queue: deque[str] = deque(seed_urls)
    seen: set[str] = set()
    downloaded_html: list[Path] = []
    downloaded_count = 0

    while queue and downloaded_count < max_pages:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)

        local_path = download_url(session, url, download_dir, base_dir_url, ops_root_url)
        if not local_path:
            continue

        downloaded_count += 1
        suffix = local_path.suffix.lower()
        if suffix in HTML_EXTENSIONS:
            downloaded_html.append(local_path)
            text = local_path.read_text(encoding="utf-8", errors="replace")
            for neighbor in extract_links_from_html(text, url, base_dir_url):
                if neighbor in seen or neighbor in queue:
                    continue
                lower_path = urllib.parse.urlparse(neighbor).path.lower()
                if lower_path.endswith(HTML_EXTENSIONS) or lower_path.endswith(ASSET_EXTENSIONS):
                    queue.append(neighbor)

    print(f"Downloaded {downloaded_count} files ({len(downloaded_html)} html/xhtml pages)")
    return {
        "html_pages": sorted(set(downloaded_html), key=lambda p: natural_key(p.name)),
        "official_opf": official_opf,
    }


def write_opf(download_dir: Path, title: str, official_opf: dict | None = None) -> Path:
    file_records: list[Path] = []
    xhtml_files: list[Path] = []

    for root, _, files in os.walk(download_dir):
        for file in files:
            path = Path(root) / file
            rel = path.relative_to(download_dir)
            file_records.append(rel)
            if rel.suffix.lower() in HTML_EXTENSIONS:
                xhtml_files.append(rel)

    file_records = sorted(set(file_records), key=lambda p: natural_key(str(p)))
    xhtml_files = sorted(set(xhtml_files), key=lambda p: natural_key(str(p)))

    metadata = {
        "title": title,
        "language": "en",
        "identifier": "urn:uuid:00000000-0000-0000-0000-000000000000",
        "creator": None,
        "publisher": None,
        "date": None,
        "rights": None,
        "coverage": None,
        "type": None,
        "format": None,
        "description": None,
        "cover_id": None,
    }
    if official_opf and official_opf.get("metadata"):
        metadata.update(official_opf["metadata"])

    opf_path = download_dir / "content.opf"
    with opf_path.open("w", encoding="utf-8") as f:
        f.write("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n")
        f.write('<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">\n')
        f.write('  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n')
        f.write(f"    <dc:title>{xml_text(metadata['title'])}</dc:title>\n")
        f.write(f"    <dc:language>{xml_text(metadata['language'])}</dc:language>\n")
        f.write(f"    <dc:identifier id=\"BookId\">{xml_text(metadata['identifier'])}</dc:identifier>\n")
        if metadata["creator"]:
            f.write(f"    <dc:creator>{xml_text(metadata['creator'])}</dc:creator>\n")
        if metadata["publisher"]:
            f.write(f"    <dc:publisher>{xml_text(metadata['publisher'])}</dc:publisher>\n")
        if metadata["date"]:
            f.write(f"    <dc:date>{xml_text(metadata['date'])}</dc:date>\n")
        if metadata["rights"]:
            f.write(f"    <dc:rights>{xml_text(metadata['rights'])}</dc:rights>\n")
        if metadata["coverage"]:
            f.write(f"    <dc:coverage>{xml_text(metadata['coverage'])}</dc:coverage>\n")
        if metadata["type"]:
            f.write(f"    <dc:type>{xml_text(metadata['type'])}</dc:type>\n")
        if metadata["format"]:
            f.write(f"    <dc:format>{xml_text(metadata['format'])}</dc:format>\n")
        if metadata["description"]:
            f.write(f"    <dc:description>{xml_text(metadata['description'])}</dc:description>\n")
        if metadata["cover_id"]:
            f.write(f"    <meta name=\"cover\" content=\"{xml_attr(metadata['cover_id'])}\"/>\n")
        f.write("  </metadata>\n")
        f.write("  <manifest>\n")
        if official_opf and official_opf.get("manifest"):
            written_ids = set()
            for item in official_opf["manifest"]:
                href = item["href"].replace("\\", "/")
                if not (download_dir / href).exists():
                    continue
                media_type = item.get("media_type") or media_type_from_filename(href)
                f.write(
                    f'    <item id="{xml_attr(item["id"])}" href="{xml_attr(href)}" media-type="{xml_attr(media_type)}"/>\n'
                )
                written_ids.add(item["id"])

            if "ncx" not in written_ids and (download_dir / "toc.ncx").exists():
                f.write('    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n')
        else:
            f.write('    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n')
            for rel in file_records:
                rel_str = str(rel).replace(os.sep, "/")
                if rel_str == "toc.ncx":
                    continue
                item_id = re.sub(r"[^a-zA-Z0-9_-]", "_", rel_str)
                media_type = media_type_from_filename(rel_str)
                f.write(
                    f'    <item id="{xml_attr(item_id)}" href="{xml_attr(rel_str)}" media-type="{xml_attr(media_type)}"/>\n'
                )

        f.write("  </manifest>\n")
        f.write('  <spine toc="ncx">\n')
        if official_opf and official_opf.get("spine"):
            manifest_ids = {item["id"] for item in official_opf.get("manifest", [])}
            for itemref in official_opf["spine"]:
                idref = itemref.get("idref")
                if idref in manifest_ids:
                    linear = itemref.get("linear", "yes")
                    f.write(f'    <itemref idref="{xml_attr(idref)}" linear="{xml_attr(linear)}"/>\n')
        else:
            for rel in xhtml_files:
                item_id = re.sub(r"[^a-zA-Z0-9_-]", "_", str(rel).replace(os.sep, "/"))
                f.write(f'    <itemref idref="{xml_attr(item_id)}"/>\n')
        f.write("  </spine>\n")

        if official_opf and official_opf.get("guide"):
            f.write("  <guide>\n")
            for ref in official_opf["guide"]:
                href = ref.get("href", "")
                if href and (download_dir / href).exists():
                    f.write(
                        f'    <reference type="{xml_attr(ref.get("type", ""))}" '
                        f'title="{xml_attr(ref.get("title", ""))}" href="{xml_attr(href)}"/>\n'
                    )
            f.write("  </guide>\n")

        f.write("</package>\n")

    return opf_path


def write_ncx(download_dir: Path, title: str, official_opf: dict | None = None) -> Path:
    if official_opf and official_opf.get("manifest"):
        for item in official_opf["manifest"]:
            if (item.get("media_type") or "") == "application/x-dtbncx+xml":
                candidate = download_dir / item["href"]
                if candidate.exists():
                    return candidate

    xhtml_files: list[Path] = []
    for root, _, files in os.walk(download_dir):
        for file in files:
            rel = (Path(root) / file).relative_to(download_dir)
            if rel.suffix.lower() in HTML_EXTENSIONS:
                xhtml_files.append(rel)
    xhtml_files = sorted(set(xhtml_files), key=lambda p: natural_key(str(p)))

    ncx_path = download_dir / "toc.ncx"
    with ncx_path.open("w", encoding="utf-8") as f:
        f.write("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n")
        f.write('<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n')
        f.write("  <head>\n")
        f.write('    <meta name="dtb:uid" content="urn:uuid:00000000-0000-0000-0000-000000000000"/>\n')
        f.write('    <meta name="dtb:depth" content="1"/>\n')
        f.write("  </head>\n")
        f.write(f"  <docTitle><text>{title}</text></docTitle>\n")
        f.write("  <navMap>\n")
        for index, rel in enumerate(xhtml_files, start=1):
            rel_str = str(rel).replace(os.sep, "/")
            f.write(f'    <navPoint id="navPoint-{index}" playOrder="{index}">\n')
            f.write(f"      <navLabel><text>{Path(rel_str).name}</text></navLabel>\n")
            f.write(f'      <content src="{rel_str}"/>\n')
            f.write("    </navPoint>\n")
        f.write("  </navMap>\n")
        f.write("</ncx>\n")

    return ncx_path


def build_epub(download_dir: Path, epub_path: Path, title: str, official_opf: dict | None = None):
    write_ncx(download_dir, title, official_opf=official_opf)
    write_opf(download_dir, title, official_opf=official_opf)

    ensure_dir(epub_path.parent)
    with zipfile.ZipFile(epub_path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/container.xml",
            "<?xml version=\"1.0\"?>\n"
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            "  <rootfiles>\n"
            '    <rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>\n'
            "  </rootfiles>\n"
            "</container>\n",
        )

        for root, _, files in os.walk(download_dir):
            for file in files:
                path = Path(root) / file
                rel = path.relative_to(download_dir)
                archive.write(path, str(rel).replace(os.sep, "/"), compress_type=zipfile.ZIP_DEFLATED)


def parse_args():
    parser = argparse.ArgumentParser(description="Scrape a hosted EPUB and rebuild it locally.")
    parser.add_argument("start_url", nargs="?", help="Chapter URL to start from (chapter1 recommended)")
    parser.add_argument("--name", default=None, help="Output folder/epub base name")
    parser.add_argument("--max-pages", type=int, default=1000, help="Maximum files to download")
    parser.add_argument(
        "--opf-url",
        default=None,
        help="Official OPF URL (recommended for accurate title, cover, and spine order)",
    )
    return parser.parse_args()


def parse_url_list(raw_value: str) -> list[str]:
    return [part.strip().strip("\"'") for part in raw_value.split(",") if part.strip().strip("\"'")]


def derive_name_from_url(url: str, fallback_index: int | None = None) -> str:
    parsed = urllib.parse.urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]

    if "ebook" in parts:
        ebook_index = parts.index("ebook")
        if ebook_index + 1 < len(parts):
            slug = parts[ebook_index + 1]
            slug = re.sub(r"-\d+$", "", slug)
            if slug:
                return slug

    basename = Path(parsed.path).name
    if basename:
        stem = Path(basename).stem
        if stem:
            return stem

    if fallback_index is not None:
        return f"book-{fallback_index}"

    return "book"


def prompt_for_missing_inputs(args) -> tuple[list[str], str | None]:
    start_url = (args.start_url or "").strip()
    name = (args.name or "").strip() or None

    if not start_url:
        if not sys.stdin.isatty():
            raise SystemExit("start_url is required (pass as argument or run interactively).")
        start_url = input("Enter book URL(s), comma-separated: ").strip()

    urls = parse_url_list(start_url)
    if not urls:
        raise SystemExit("At least one URL is required")

    if len(urls) == 1 and not name and sys.stdin.isatty():
        default_name = derive_name_from_url(urls[0])
        entered_name = input(f"Enter output name [{default_name}]: ").strip()
        name = entered_name or default_name

    if len(urls) > 1 and name:
        print("INFO: --name is ignored when multiple URLs are provided; each URL gets its own output folder.")
        name = None

    return urls, name


def main():
    args = parse_args()
    raw_urls, raw_name = prompt_for_missing_inputs(args)

    failures: list[str] = []
    for index, raw_url in enumerate(raw_urls, start=1):
        start_url = normalize_url(raw_url)
        chosen_name = raw_name if (len(raw_urls) == 1 and raw_name) else derive_name_from_url(start_url, index)
        name = slugify(chosen_name)

        output_root = Path("output") / name
        download_dir = output_root / "downloaded"
        epub_path = output_root / f"{name}.epub"

        print("=" * 72)
        print(f"[{index}/{len(raw_urls)}] Processing: {start_url}")
        print(f"Output root: {output_root}")

        crawl_result = crawl_and_download(start_url, download_dir, max_pages=args.max_pages, opf_url=args.opf_url)
        html_pages = crawl_result["html_pages"]
        official_opf = crawl_result["official_opf"]
        if not html_pages:
            print("WARN: No chapter pages were downloaded; skipping EPUB build for this URL.")
            failures.append(start_url)
            continue

        book_title = name
        if official_opf and official_opf.get("metadata", {}).get("title"):
            book_title = official_opf["metadata"]["title"]

        build_epub(download_dir, epub_path, title=book_title, official_opf=official_opf)
        print(f"Built EPUB: {epub_path}")

    if failures:
        print("=" * 72)
        print("Completed with failures for these URLs:")
        for failed in failures:
            print(f"- {failed}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
