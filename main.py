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


def should_fetch_url(url: str, base_url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    base = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.netloc and parsed.netloc != base.netloc:
        return False
    return True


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


def local_path_for_url(url: str, download_dir: Path, base_dir_url: str) -> Path:
    parsed = urllib.parse.urlparse(url)
    base = urllib.parse.urlparse(base_dir_url)

    if parsed.netloc != base.netloc:
        rel = Path(parsed.netloc) / parsed.path.lstrip("/")
    else:
        rel = Path(parsed.path.lstrip("/"))

    if str(rel) in ("", ".") or str(rel).endswith("/"):
        rel = rel / "index.html"

    return download_dir / rel


def download_url(session: requests.Session, url: str, download_dir: Path, base_dir_url: str) -> Path | None:
    local_path = local_path_for_url(url, download_dir, base_dir_url)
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


def crawl_and_download(start_url: str, download_dir: Path, max_pages: int) -> list[Path]:
    start_url = normalize_url(start_url)
    base_dir_url = make_base_dir_url(start_url)
    ensure_dir(download_dir)

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        }
    )

    chapters = discover_chapter_urls(session, start_url, base_dir_url)
    print(f"Discovered {len(chapters)} chapter pages")

    queue: deque[str] = deque(chapters)
    seen: set[str] = set()
    downloaded_html: list[Path] = []
    downloaded_count = 0

    while queue and downloaded_count < max_pages:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)

        local_path = download_url(session, url, download_dir, base_dir_url)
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
    return sorted(set(downloaded_html), key=lambda p: natural_key(p.name))


def write_opf(download_dir: Path, title: str) -> Path:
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

    opf_path = download_dir / "content.opf"
    with opf_path.open("w", encoding="utf-8") as f:
        f.write("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n")
        f.write('<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">\n')
        f.write('  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n')
        f.write(f"    <dc:title>{title}</dc:title>\n")
        f.write("    <dc:language>en</dc:language>\n")
        f.write("    <dc:identifier id=\"BookId\">urn:uuid:00000000-0000-0000-0000-000000000000</dc:identifier>\n")
        f.write("  </metadata>\n")
        f.write("  <manifest>\n")
        f.write('    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n')

        for rel in file_records:
            rel_str = str(rel).replace(os.sep, "/")
            item_id = re.sub(r"[^a-zA-Z0-9_-]", "_", rel_str)
            media_type = media_type_from_filename(rel_str)
            f.write(f'    <item id="{item_id}" href="{rel_str}" media-type="{media_type}"/>\n')

        f.write("  </manifest>\n")
        f.write('  <spine toc="ncx">\n')
        for rel in xhtml_files:
            item_id = re.sub(r"[^a-zA-Z0-9_-]", "_", str(rel).replace(os.sep, "/"))
            f.write(f'    <itemref idref="{item_id}"/>\n')
        f.write("  </spine>\n")
        f.write("</package>\n")

    return opf_path


def write_ncx(download_dir: Path, title: str) -> Path:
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


def build_epub(download_dir: Path, epub_path: Path, title: str):
    write_opf(download_dir, title)
    write_ncx(download_dir, title)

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
    parser.add_argument("start_url", help="Chapter URL to start from (chapter1 recommended)")
    parser.add_argument("--name", default="book", help="Output folder/epub base name")
    parser.add_argument("--max-pages", type=int, default=1000, help="Maximum files to download")
    return parser.parse_args()


def main():
    args = parse_args()
    start_url = normalize_url(args.start_url.strip("\"'"))
    if not start_url:
        raise SystemExit("start_url is required")

    name = slugify(args.name)
    output_root = Path("output") / name
    download_dir = output_root / "downloaded"
    epub_path = output_root / f"{name}.epub"

    print(f"Output root: {output_root}")
    html_pages = crawl_and_download(start_url, download_dir, max_pages=args.max_pages)
    if not html_pages:
        raise SystemExit("No chapter pages were downloaded; nothing to package.")

    build_epub(download_dir, epub_path, title=name)
    print(f"Built EPUB: {epub_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
