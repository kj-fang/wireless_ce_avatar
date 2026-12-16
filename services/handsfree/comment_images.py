"""
Images embedded in IPS comments: find, download, describe (vision), inject.

The pipeline reads comments from Snowflake, which keeps the plain text only
— a screenshot pasted into a comment is just blank lines there. The IPS
rich-text body (REST) still holds the image links (Salesforce rtaImage
servlet), the app's Salesforce session can download them, and the Claude
model accepts images. So, per case:

  1. pull the rich-text comments via IpsClient.get_case_comments,
  2. download the embedded images (Intel's own Salesforce hosts over
     HTTPS only — the session credentials never go anywhere else; bounded),
  3. one vision call per comment with images -> one description per image,
  4. append a synthetic comment row "[Images embedded in the comment of
     <date> by <author>] 1) ... 2) ..." so the case reader, the checklist
     fill and the customer history see the content.

Descriptions are cached per comment id (<handsfree>/image_descriptions.json)
so a re-run of the case costs no extra vision tokens.

The setting "reader_sees_images" adds a second path: the pictures themselves
are also kept (`keep_images`) and the case reader gets them in its own call,
each at the row that describes it (case_reader.read_case_history). The
descriptions are still made: the checklist fill, the customer history and
the review page work on text. Kept pictures are not cached - they are
downloaded again on every run, at most MAX_DIRECT_IMAGES per case, the
newest comments first (the reader lets later comments supersede earlier ones).
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable, Optional

MAX_IMAGES_PER_CASE = 8
MAX_DIRECT_IMAGES = 8
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_ALLOWED_MEDIA = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_CACHE_LOCK = threading.Lock()

_IMG_RE = re.compile(r"""<img\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def extract_image_urls(rich_html: str) -> list[str]:
    """src of every <img> in a rich-text body, HTML entities decoded."""
    return [html.unescape(u) for u in _IMG_RE.findall(str(rich_html or ""))]


def _urls_fingerprint(urls: list[str]) -> str:
    """Identity of a list of embedded images: the path and query of each URL
    (the rtaImage servlet names the image in its refid), in order, hashed.
    The host is left out — the same image is linked through more than one of
    the org's Salesforce hosts."""
    import hashlib
    from urllib.parse import urlsplit
    parts = []
    for u in urls:
        s = urlsplit(str(u))
        parts.append(f"{s.path}?{s.query}")
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def sniff_media_type(data: bytes, declared: str = "") -> str:
    """Real image type from the magic bytes - the force.com image servlet
    declares image/png for JPEG uploads, and the vision API rejects a
    mismatch. Falls back to the declared type."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return declared


def _host_allowed(url: str) -> bool:
    """Only the org's own Salesforce hosts, HTTPS only (ips_client.is_tenant_url):
    fetch_binary attaches the Salesforce session to the request, so a URL on
    any other tenant — or plain HTTP — would hand the credentials away."""
    from .ips_client import is_tenant_url
    return is_tenant_url(url)


def image_blocks(images: list[tuple[str, bytes]], model: str) -> list[dict]:
    """Message content blocks for the images, in the format the configured
    client expects (Anthropic base64 blocks for claude-*, OpenAI image_url
    data URLs otherwise)."""
    blocks = []
    for n, (media_type, data) in enumerate(images, 1):
        b64 = base64.b64encode(data).decode("ascii")
        blocks.append({"type": "text", "text": f"Image {n}:"})
        if str(model or "").startswith("claude"):
            blocks.append({"type": "image",
                           "source": {"type": "base64", "media_type": media_type,
                                      "data": b64}})
        else:
            blocks.append({"type": "image_url",
                           "image_url": {"url": f"data:{media_type};base64,{b64}"}})
    return blocks


_DESCRIBE_PROMPT = """\
You are reading an Intel Wi-Fi support case. The comment below, written by
{author} on {date}, embeds {n} image(s) (screenshots). For EACH image, in
order, describe concisely what it shows and every fact useful for debugging:
the tool/app or dialog shown, settings and their values, error text or codes,
timestamps, log/file names, versions, test results, and any annotations or
instructions drawn on it. Transcribe text that matters exactly. At most 120
words per image. Do not guess at what is not visible.

Output ONLY valid JSON: {{"images": ["<description of image 1>", "..."]}}

=== COMMENT TEXT ===
{text}
"""


def describe_images(llm, images: list[tuple[str, bytes]], *, author: str,
                    date: str, comment_text: str) -> list[str]:
    """One vision call; a description per image (empty strings on failure)."""
    if not images or llm is None:
        return ["" for _ in images]
    prompt = _DESCRIBE_PROMPT.format(author=author or "unknown", date=date or "?",
                                     n=len(images), text=(comment_text or "")[:2000])
    content = [{"type": "text", "text": prompt}] + image_blocks(
        images, getattr(llm, "model", ""))
    try:
        raw = llm.chat(messages=[{"role": "user", "content": content}],
                       system_content="Output strict JSON only.")
        try:
            from services.ace.roles import _extract_json
            res = _extract_json(raw)
        except Exception:
            res = json.loads(re.search(r"\{.*\}", raw, re.DOTALL).group(0))
        descs = [re.sub(r"\s+", " ", str(d or "")).strip()[:900]
                 for d in (res.get("images") or [])]
    except Exception as e:
        print(f"[handsfree.images] vision call failed: {e}")
        descs = []
    descs = descs[:len(images)] + [""] * max(0, len(images) - len(descs))
    return descs


class _Cache:
    def __init__(self, path: Optional[Path]):
        self.path = path

    def load(self) -> dict:
        try:
            if self.path and self.path.exists():
                return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[handsfree.images] cache read failed: {e}")
        return {}

    def save(self, data: dict) -> None:
        if not self.path:
            return
        try:
            with _CACHE_LOCK:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False),
                               encoding="utf-8")
                os.replace(tmp, self.path)
        except Exception as e:
            print(f"[handsfree.images] cache write failed: {e}")


def newest_first_quota(sizes: list[tuple[str, int]], limit: int) -> dict:
    """How many pictures of each row the reader is given: `sizes` is
    [(key, number of images)] oldest first, the answer {key: n} hands out
    `limit` from the newest row backwards."""
    quota: dict = {}
    left = max(0, int(limit))
    for key, n in reversed(sizes):
        take = min(int(n), left)
        if take > 0:
            quota[key] = take
            left -= take
    return quota


def no_text_note(n: int) -> str:
    """The row text when the pictures are kept for the reader but no
    description of them could be made."""
    return f"{n} image{'' if n == 1 else 's'}; no text description is available."


def _download(ips, urls: list[str]) -> list[tuple[str, bytes]]:
    images: list[tuple[str, bytes]] = []
    for u in urls:
        got = ips.fetch_binary(u, max_bytes=MAX_IMAGE_BYTES)
        if got:
            media = sniff_media_type(got[1], got[0])
            if media in _ALLOWED_MEDIA:
                images.append((media, got[1]))
    return images


def _text_of(rich_html: str) -> str:
    t = re.sub(r"<br\s*/?>|</p>", "\n", str(rich_html or ""), flags=re.IGNORECASE)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"[ \t]+", " ", t).strip()


def annotate_case_comments(ips, llm, case_id: str, comments: Any, *,
                           cache_path: Optional[Path] = None,
                           progress: Optional[Callable[[str], None]] = None,
                           skip_marker: str = "",
                           keep_images: Optional[list] = None) -> tuple[list, list[dict]]:
    """-> (comment rows + synthetic image rows, details). Rows keep the
    [ts, author_type, text] shape the reader expects. `skip_marker`: comments
    containing it (our own AI posts) are not read.

    `keep_images`: a list to fill with the pictures themselves, for the case
    reader - {"row_text", "date", "author", "images": [(media type, bytes)]}
    per synthetic row, `row_text` being that row's text. None (default):
    nothing is kept and a comment whose descriptions are cached is not
    downloaded at all."""
    say = progress or (lambda m: None)
    rows = list(comments or [])
    details: list[dict] = []
    if not case_id or ips is None:
        return rows, details
    rest = ips.get_case_comments(case_id)          # newest first, <= 50
    cache = _Cache(cache_path)
    cached = cache.load()
    budget = MAX_IMAGES_PER_CASE
    changed = False
    keep = keep_images is not None
    with_images: list[tuple[dict, str, list[str]]] = []
    for c in sorted(rest, key=lambda r: r.get("CreatedDate") or ""):
        rich = str(c.get(getattr(ips, "FIELD_RICH_BODY", "Core_IPS_Rich_Comment__c")) or "")
        urls = [u for u in extract_image_urls(rich) if _host_allowed(u)]
        if urls and not (skip_marker and skip_marker in rich):
            with_images.append((c, rich, urls))
    direct: dict = {}                              # row key -> pictures kept for the reader

    # The case DESCRIPTION can embed images too (01034043: the failing
    # measurement screenshot was only in the description). Its rich text is
    # a Case field, not a comment: read it first, cache it under desc:<id>,
    # and put the synthetic row ahead of the comments (case creation date).
    get_desc = getattr(ips, "get_case_rich_description", None)
    if callable(get_desc):
        try:
            desc = get_desc(case_id) or {}
        except Exception as e:
            say(f"case description not readable for images: {e}")
            desc = {}
        d_urls = [u for u in extract_image_urls(desc.get("html") or "") if _host_allowed(u)]
        if keep:
            direct = newest_first_quota(
                ([(f"desc:{case_id}", len(d_urls))] if d_urls else [])
                + [(str(c.get("Id") or ""), len(u)) for c, _r, u in with_images],
                MAX_DIRECT_IMAGES)
        if d_urls:
            d_key, d_date = f"desc:{case_id}", str(desc.get("created") or "")
            d_want = direct.get(d_key, 0)
            d_kept: list[tuple[str, bytes]] = []
            # Unlike a posted comment, the description can be edited: the same
            # NUMBER of images may be different images. The cache entry is
            # valid only for the images it was made from (their URLs).
            d_fp = _urls_fingerprint(d_urls)
            entry = cached.get(d_key)
            if (entry and entry.get("url_count") == len(d_urls)
                    and entry.get("urls_fp", d_fp) == d_fp):
                d_descs = entry["descriptions"]
                if "urls_fp" not in entry:       # written before fingerprints: adopt it
                    entry["urls_fp"] = d_fp
                    changed = True
                say(f"{len(d_urls)} image(s) in the case description: cached")
                if d_want:
                    d_kept = _download(ips, d_urls[:d_want])
            else:
                if entry:
                    say("the images in the case description changed — reading them again")
                got_all = _download(ips, d_urls[:max(budget, d_want)])
                images = got_all[:max(0, budget)]
                d_kept = got_all[:d_want]
                budget -= len(images)
                d_descs = []
                if images:
                    say(f"describing {len(images)} image(s) in the case description")
                    d_descs = describe_images(llm, images, author="Customer (case description)",
                                              date=d_date[:16], comment_text=_text_of(desc.get("html")))
                    if any(d_descs):
                        cached[d_key] = {"descriptions": d_descs, "url_count": len(d_urls),
                                         "urls_fp": d_fp,
                                         "date": d_date, "author": "Customer (case description)"}
                        changed = True
                else:
                    say("could not download the image(s) in the case description")
            d_descs = [d for d in d_descs if d]
            if d_descs or d_kept:
                text = (f"[Images embedded in the case description ({d_date[:10] or 'creation'})] "
                        + (" ".join(f"{i}) {d}" for i, d in enumerate(d_descs, 1))
                           if d_descs else no_text_note(len(d_kept))))
                rows.insert(0, [d_date, "Customer (case description)", text])
                if d_kept:
                    keep_images.append({"row_text": text, "date": d_date,
                                        "author": "Customer (case description)",
                                        "images": d_kept})
            if d_descs:
                details.append({"comment_id": "description", "date": d_date,
                                "author": "Customer (case description)",
                                "count": len(d_urls), "descriptions": d_descs})
    elif keep:
        direct = newest_first_quota(
            [(str(c.get("Id") or ""), len(u)) for c, _r, u in with_images],
            MAX_DIRECT_IMAGES)
    for c, rich, urls in with_images:
        cid = str(c.get("Id") or "")
        author = str(c.get("Core_IPS_Comment_Author_Type__c") or "")
        date = str(c.get("CreatedDate") or "")
        want = direct.get(cid, 0)
        kept: list[tuple[str, bytes]] = []
        entry = cached.get(cid)
        if entry and entry.get("url_count") == len(urls):
            descs = entry["descriptions"]
            say(f"{len(urls)} image(s) in the {date[:10]} comment by {author}: cached")
            if want:
                kept = _download(ips, urls[:want])
        else:
            if budget <= 0 and not want:
                say(f"image budget ({MAX_IMAGES_PER_CASE}) exhausted — skipping "
                    f"{len(urls)} image(s) in the {date[:10]} comment")
                continue
            got_all = _download(ips, urls[:max(budget, want)])
            images = got_all[:max(0, budget)]
            kept = got_all[:want]
            budget -= len(images)
            descs = []
            if not got_all:
                say(f"could not download the image(s) in the {date[:10]} comment")
                continue
            if images:
                say(f"describing {len(images)} image(s) in the {date[:10]} comment by {author}")
                descs = describe_images(llm, images, author=author, date=date[:16],
                                        comment_text=_text_of(rich))
                if any(descs):
                    cached[cid] = {"descriptions": descs, "url_count": len(urls),
                                   "date": date, "author": author}
                    changed = True
            else:
                say(f"image budget ({MAX_IMAGES_PER_CASE}) exhausted — the {len(kept)} image(s) "
                    f"in the {date[:10]} comment go to the reader without a description")
        descs = [d for d in descs if d]
        if not descs and not kept:
            continue
        text = (f"[Images embedded in the comment of {date[:16]} by {author or 'unknown'}] "
                + (" ".join(f"{i}) {d}" for i, d in enumerate(descs, 1))
                   if descs else no_text_note(len(kept))))
        rows.append([date, author, text])
        if kept:
            keep_images.append({"row_text": text, "date": date, "author": author,
                                "images": kept})
        if descs:
            details.append({"comment_id": cid, "date": date, "author": author,
                            "count": len(urls), "descriptions": descs})
    if changed:
        cache.save(cached)
    return rows, details
