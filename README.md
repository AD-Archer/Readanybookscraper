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

- `start_url` (required): starting chapter URL (chapter1 is best)
- `--name` (optional): output folder/EPUB base name, default `book`
- `--max-pages` (optional): max files to download, default `1000`

## Notes

- If the source page does not have next/previous links, the script still tries numbered discovery (`chapter1`, `chapter2`, ...).
- Some hosts may throttle/block scraping; rerun or reduce frequency if needed.
