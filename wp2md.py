#!/usr/bin/env python3
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import html
import json
import mimetypes
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Iterable, Optional

import requests
from bs4 import BeautifulSoup
from markdownify import MarkdownConverter


@dataclasses.dataclass(frozen=True)
class PostData:
	url: str
	title: str
	date: dt.date
	tags: list[str]
	html_content: str


class WPMarkdownConverter(MarkdownConverter):
	def __init__(self, **options):
		# Keep defaults but make output predictable.
		options.setdefault("heading_style", "ATX")
		options.setdefault("bullets", "-")
		super().__init__(**options)

	def convert_pre(self, el, text, convert_as_inline=False, parent_tags=None, **kwargs):
		# Handle <pre><code class="language-...">...</code></pre>
		code = el.find("code") if hasattr(el, "find") else None
		language = ""
		if code is not None:
			class_attr = code.get("class") or []
			for c in class_attr:
				m = re.match(r"language-(.+)", c)
				if m:
					language = m.group(1)
					break
			code_text = code.get_text() if code is not None else el.get_text()
		else:
			code_text = el.get_text() if hasattr(el, "get_text") else text

		code_text = code_text.rstrip("\n")
		return f"\n```{language}\n{code_text}\n```\n"

	def convert_code(self, el, text, convert_as_inline=False, parent_tags=None, **kwargs):
		# Inline code (avoid turning block code into inline)
		if el.parent and getattr(el.parent, "name", None) == "pre":
			return text
		return f"`{text}`"


def _sanitize_filename(name: str) -> str:
	name = (name or "").strip()
	name = re.sub(r"\s+", " ", name)
	# Remove filesystem-problematic characters.
	name = name.replace("/", "-").replace("\\", "-")
	name = re.sub(r"[\0\n\r\t]", " ", name)
	# macOS generally allows ':', but keep it conservative across platforms.
	name = re.sub(r"[:*?\"<>|]", "-", name)
	name = name.strip(" .")
	return name or "post"


def _unique_path(path: Path) -> Path:
	if not path.exists():
		return path
	stem = path.stem
	suffix = path.suffix
	parent = path.parent
	for i in range(2, 1000):
		candidate = parent / f"{stem}_{i}{suffix}"
		if not candidate.exists():
			return candidate
	return parent / f"{stem}_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}{suffix}"


def _is_same_domain(post_url: str, asset_url: str) -> bool:
	post = urllib.parse.urlparse(post_url)
	asset = urllib.parse.urlparse(asset_url)
	return post.netloc.lower() == asset.netloc.lower() and bool(post.netloc)


def _guess_ext(url: str, content_type: Optional[str]) -> str:
	parsed = urllib.parse.urlparse(url)
	ext = Path(parsed.path).suffix
	if ext and len(ext) <= 6:
		return ext
	if content_type:
		ctype = content_type.split(";")[0].strip().lower()
		guessed = mimetypes.guess_extension(ctype)
		if guessed:
			# Normalize .jpe -> .jpg
			return ".jpg" if guessed == ".jpe" else guessed
	return ".bin"


def _download_image(
	session: requests.Session,
	post_url: str,
	image_url: str,
	assets_dir: Path,
	timeout_s: int,
) -> Optional[str]:
	absolute_url = urllib.parse.urljoin(post_url, image_url)
	if not _is_same_domain(post_url, absolute_url):
		return None

	resp = session.get(absolute_url, stream=True, timeout=timeout_s)
	if resp.status_code != 200:
		return None

	ext = _guess_ext(absolute_url, resp.headers.get("Content-Type"))
	assets_dir.mkdir(parents=True, exist_ok=True)

	# Spec: img_yyyyMMDD_HHmmssSSS (download time)
	base_time = dt.datetime.now()
	path: Optional[Path] = None
	for i in range(0, 1000):
		t = base_time + dt.timedelta(milliseconds=i)
		ms = int(t.microsecond / 1000)
		stamp = t.strftime("%Y%m%d_%H%M%S") + f"{ms:03d}"
		candidate = assets_dir / f"img_{stamp}{ext}"
		if not candidate.exists():
			path = candidate
			break
	if path is None:
		return None

	with path.open("wb") as f:
		for chunk in resp.iter_content(chunk_size=1024 * 64):
			if chunk:
				f.write(chunk)

	# Return markdown-friendly relative path from the markdown file (which lives in out_dir)
	return f"Assets/{path.name}"


def _rewrite_images_in_html(
	session: requests.Session,
	post_url: str,
	html_content: str,
	assets_dir: Path,
	timeout_s: int,
) -> str:
	def pick_img_url(img) -> Optional[str]:
		# Prefer lazy-load attributes when src is a placeholder.
		for attr in [
			"data-src",
			"data-lazy-src",
			"data-original",
			"data-orig-file",
			"data-large-file",
			"data-medium-file",
			"src",
		]:
			val = img.get(attr)
			if isinstance(val, str) and val.strip():
				return val.strip()
		return None

	# Treat incoming HTML as a fragment.
	root = BeautifulSoup(f"<div id='__wp2md_root'>{html_content}</div>", "html.parser")
	container = root.find("div", {"id": "__wp2md_root"})
	if container is None:
		return html_content

	for img in container.find_all("img"):
		src = pick_img_url(img)
		if not src:
			continue

		# Drop base64 1x1 gif placeholders.
		if src.startswith("data:image/gif"):
			# If a better URL exists in lazy attributes, pick it.
			better = None
			for a in ["data-src", "data-lazy-src", "data-original", "data-orig-file"]:
				v = img.get(a)
				if isinstance(v, str) and v.strip() and not v.strip().startswith("data:"):
					better = v.strip()
					break
			if better:
				src = better
			else:
				img.decompose()
				continue

		# Don't attempt to download inline base64 images.
		if src.startswith("data:"):
			continue

		local_rel = _download_image(session, post_url, src, assets_dir, timeout_s)
		if not local_rel:
			continue
		img["src"] = local_rel
		for a in [
			"data-src",
			"data-lazy-src",
			"data-original",
			"data-orig-file",
			"data-srcset",
			"data-lazy-srcset",
			"data-sizes",
			"sizes",
		]:
			if img.has_attr(a):
				del img[a]
		# Drop srcset so markdown doesn't keep remote URLs.
		if img.has_attr("srcset"):
			del img["srcset"]
	return container.decode_contents()


def _requests_session() -> requests.Session:
	s = requests.Session()
	s.headers.update(
		{
			"User-Agent": "wp2md/0.1 (+https://example.invalid; local conversion)",
			"Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
		}
	)
	return s


def _parse_post_id(url: str) -> Optional[int]:
	parsed = urllib.parse.urlparse(url)
	q = urllib.parse.parse_qs(parsed.query)
	if "p" in q and q["p"]:
		try:
			return int(q["p"][0])
		except ValueError:
			return None
	return None


def _base_origin(url: str) -> str:
	parsed = urllib.parse.urlparse(url)
	return f"{parsed.scheme}://{parsed.netloc}"


def _wp_api_get_post(session: requests.Session, url: str, timeout_s: int) -> Optional[PostData]:
	post_id = _parse_post_id(url)
	if post_id is None:
		return None

	origin = _base_origin(url)
	post_url = f"{origin}/wp-json/wp/v2/posts/{post_id}"
	params = {"_fields": "title,date,tags,categories,content"}
	resp = session.get(post_url, params=params, timeout=timeout_s)
	if resp.status_code != 200:
		return None

	data = resp.json()
	try:
		title = (data.get("title") or {}).get("rendered") or ""
		date_str = data.get("date") or ""
		tag_ids = data.get("tags") or []
		category_ids = data.get("categories") or []
		html_content = (data.get("content") or {}).get("rendered") or ""
		d = dt.date.fromisoformat(date_str[:10])
	except Exception:
		return None

	title = BeautifulSoup(title, "html.parser").get_text(strip=True)
	tags = []
	tags.extend(_wp_api_get_terms(session, origin, "tags", tag_ids, timeout_s))
	tags.extend(_wp_api_get_terms(session, origin, "categories", category_ids, timeout_s))
	# de-dup while preserving order
	seen: set[str] = set()
	tags = [t for t in tags if not (t in seen or seen.add(t))]

	return PostData(url=url, title=title, date=d, tags=tags, html_content=html_content)



def _wp_api_get_terms(
	session: requests.Session,
	origin: str,
	endpoint: str,
	term_ids: Iterable[int],
	timeout_s: int,
) -> list[str]:
	ids = [int(x) for x in term_ids if isinstance(x, (int, str)) and str(x).isdigit()]
	if not ids:
		return []

	# WordPress supports include=1,2,3
	url = f"{origin}/wp-json/wp/v2/{endpoint}"
	params = {"include": ",".join(map(str, ids)), "per_page": 100, "_fields": "name"}
	resp = session.get(url, params=params, timeout=timeout_s)
	if resp.status_code != 200:
		return []
	try:
		items = resp.json()
	except json.JSONDecodeError:
		return []

	names: list[str] = []
	for it in items if isinstance(items, list) else []:
		name = it.get("name") if isinstance(it, dict) else None
		if isinstance(name, str) and name.strip():
			names.append(name.strip())
	return names


def _scrape_html_fallback(session: requests.Session, url: str, timeout_s: int) -> PostData:
	resp = session.get(url, timeout=timeout_s)
	resp.raise_for_status()
	soup = BeautifulSoup(resp.text, "html.parser")

	title = ""
	# Prefer article title
	h1 = soup.select_one("article h1") or soup.select_one("h1")
	if h1:
		title = h1.get_text(" ", strip=True)
	if not title and soup.title:
		title = soup.title.get_text(strip=True)

	# Date: try common WP selectors
	date_text = ""
	time_el = soup.select_one("article time") or soup.select_one("time")
	if time_el and time_el.get("datetime"):
		date_text = str(time_el.get("datetime"))
	elif time_el:
		date_text = time_el.get_text(" ", strip=True)

	d = _parse_date_best_effort(date_text)

	# Tags: try common taxonomy markup
	tags: list[str] = []
	for a in soup.select('a[rel="tag"], a[rel="category tag"], .tagcloud a, .tags a, .cat-links a'):
		t = a.get_text(" ", strip=True)
		if t and t not in tags:
			tags.append(t)

	# Some themes render categories as plain text near the title.
	if not tags and h1 is not None:
		header = h1.find_parent(["header", "div", "section"]) or h1.parent
		header_text = header.get_text("\n", strip=True) if header else ""
		lines = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
		lines = [ln for ln in lines if ln != title]
		# Stop at the first line that looks like a date.
		date_re = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{4}年\s*\d{1,2}月\s*\d{1,2}日")
		candidates: list[str] = []
		for ln in lines:
			if date_re.search(ln):
				break
			# Heuristics: short, single-ish tokens are likely categories.
			if 1 <= len(ln) <= 30 and ln not in candidates:
				candidates.append(ln)
		# Keep up to a few category lines
		tags.extend(candidates[:5])

	# Content: prefer typical WP container
	content_el = (
		soup.select_one("article .entry-content")
		or soup.select_one("article .post-content")
		or soup.select_one(".entry-content")
		or soup.select_one("main")
	)
	if content_el is None:
		content_el = soup.body or soup

	# Remove obvious non-content regions if we fell back broadly.
	for sel in ["header", "nav", "footer", ".sidebar", ".widget", "form", "script", "style"]:
		for el in content_el.select(sel):
			el.decompose()

	html_content = str(content_el)
	return PostData(url=url, title=title, date=d, tags=tags, html_content=html_content)


def _parse_date_best_effort(date_text: str) -> dt.date:
	# Try ISO first
	date_text = (date_text or "").strip()
	if not date_text:
		return dt.date.today()

	m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", date_text)
	if m:
		y, mo, da = map(int, m.groups())
		return dt.date(y, mo, da)

	# Japanese: 2020年8月31日
	m = re.search(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日", date_text)
	if m:
		y, mo, da = map(int, m.groups())
		return dt.date(y, mo, da)

	return dt.date.today()


def _html_to_markdown(html_content: str) -> str:
	converter = WPMarkdownConverter(strip=["span"], escape_asterisks=False, escape_underscores=False)
	md = converter.convert(html_content)
	md = html.unescape(md)
	# Normalize excessive blank lines
	md = re.sub(r"\n{3,}", "\n\n", md).strip() + "\n"
	return md


def _yaml_escape(s: str) -> str:
	s = (s or "").replace("\r", "").replace("\n", " ").strip()
	# Quote always to be safe with ':' and other YAML specials.
	s = s.replace('"', '\\"')
	return f'"{s}"'


def build_markdown(post: PostData) -> str:
	tag_str = ", ".join([t.strip() for t in post.tags if t.strip()])
	yaml = (
		"---\n"
		f"title: {_yaml_escape(post.title)}\n"
		f"date: {post.date.isoformat()}\n"
		f"tag: {_yaml_escape(tag_str)}\n"
		"---\n\n"
	)
	body = _html_to_markdown(post.html_content)
	return yaml + body


def main(argv: list[str]) -> int:
	ap = argparse.ArgumentParser(description="Convert a WordPress post URL to Markdown.")
	ap.add_argument("url", help="WordPress post URL (e.g. https://example.com/?p=123)")
	ap.add_argument("--out-dir", default="_out", help="Output directory (default: _out)")
	ap.add_argument("--timeout", type=int, default=20, help="HTTP timeout seconds")
	ap.add_argument("--write", action="store_true", help="Write Markdown file to out-dir")
	ap.add_argument("--print", dest="print_md", action="store_true", help="Print Markdown to stdout")
	ap.add_argument(
		"--fence",
		action="store_true",
		help="When printing, wrap Markdown in a fenced code block",
	)
	ap.add_argument(
		"--meta-only",
		action="store_true",
		help="Do not output body; print only extracted metadata and content length",
	)
	args = ap.parse_args(argv)

	# Default behavior: metadata only (safe / quick check)
	if not args.write and not args.print_md and not args.meta_only:
		args.meta_only = True

	session = _requests_session()
	post = _wp_api_get_post(session, args.url, args.timeout)
	if post is None:
		post = _scrape_html_fallback(session, args.url, args.timeout)
	elif not post.tags:
		# Some sites return empty tags/categories via the API; scrape as a fallback.
		scraped = _scrape_html_fallback(session, args.url, args.timeout)
		if scraped.tags:
			post = dataclasses.replace(post, tags=scraped.tags)

	out_dir = Path(args.out_dir)
	assets_dir = out_dir / "Assets"

	post_for_md = post
	# Image downloading is only needed when we actually emit Markdown.
	if (args.write or args.print_md) and post.html_content:
		rewritten = _rewrite_images_in_html(session, post.url, post.html_content, assets_dir, args.timeout)
		post_for_md = dataclasses.replace(post, html_content=rewritten)

	md = build_markdown(post_for_md)
	out_path: Optional[Path] = None
	if args.write:
		out_dir.mkdir(parents=True, exist_ok=True)
		filename = _sanitize_filename(post.title) + ".md"
		out_path = _unique_path(out_dir / filename)
		out_path.write_text(md, encoding="utf-8")

	if args.meta_only:
		print(f"title: {post.title}")
		print(f"date: {post.date.isoformat()}")
		print(f"tag: {', '.join(post.tags)}")
		print(f"saved: {out_path}" if out_path is not None else "saved: (not written)")
		print(f"markdown_chars: {len(md)}")
		return 0

	if args.print_md:
		if args.fence:
			print("```markdown")
			print(md, end="")
			print("```")
		else:
			print(md, end="")

	return 0


if __name__ == "__main__":
	raise SystemExit(main(sys.argv[1:]))
