# Read Any Book Scraper (Single Script)

This repository contains one Python script that:

1. Scrapes chapter pages and linked assets from a hosted EPUB URL.
2. Rebuilds the downloaded content into a local `.epub` file.

All generated files are always written under `output/`.

## Requirements

- Python 3.10+
- `uv` (optional, recommended)

Dependencies are managed in `pyproject.toml`.

## Run

```bash
cd /Users/arch/Projects/book
uv run main.py \
	"https://files.readanybook.com/918216/epub/the-big-splash.epub/ops/xhtml/chapter1.html" \
	--name the-big-splash \
	--max-pages 1000
```

Interactive mode (prompts for URL and output name):

```bash
cd /Users/arch/Projects/book
# Multiple URLs at once (comma-separated)
uv run main.py "https://www.readanybook.com/ebook/the-hallmarked-man-765638,https://www.readanybook.com/ebook/the-big-splash-693318"

uv run main.py
```

Landing-page mode (single highest URL):

```bash
cd /Users/arch/Projects/book
uv run main.py \
	"https://www.readanybook.com/ebook/moby-dick-565572" \
# In interactive mode, you can paste multiple URLs separated by commas.
# Name auto-detection for readanybook uses the path segment after /ebook,
# e.g. /ebook/the-hallmarked-man-765638 -> the-hallmarked-man
	--name moby-dick \
	--max-pages 2000
```

## Output Layout

Running with `--name the-big-splash` produces:

```text
output/
	the-big-splash/
		downloaded/        # scraped html/css/images/fonts/etc
		the-big-splash.epub
```

The script will not write generated files outside of `output/`.

## Script Arguments

- `start_url` (required): either a direct content URL (chapter/title page) or a top-level readanybook ebook URL
- `--name` (optional): output folder/EPUB base name, default `book`
- `--max-pages` (optional): max files to download, default `1000`
- `--opf-url` (optional): explicit OPF URL override if auto-discovery misses it

## Notes

- If the source page does not have next/previous links, the script still tries numbered discovery (`chapter1`, `chapter2`, ...).
- For readanybook landing pages, the script attempts to extract file routes and OPF automatically.
- Some hosts may throttle/block scraping; rerun or reduce frequency if needed.
