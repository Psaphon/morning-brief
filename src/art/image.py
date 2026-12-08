"""Download one museum image and re-encode it as a small, metadata-free JPEG for the page.

The image is served from the page's own branch, which keeps every image in its history
for good, so it must be small: the long edge is at most ``ART_MAX_EDGE`` px and the file
at most ``ART_MAX_KB`` KB. Quality is lowered first, then the size, until it fits.

Only https URLs on the two museums' image hosts are fetched, and every redirect is
checked against the same list. At most ``MAX_DOWNLOAD_BYTES`` are read. Anything Pillow
does not identify as JPEG, PNG or WebP, or over ``MAX_PIXELS``, is refused.

The file is ``art-<first 12 hex of its sha256>.jpg`` in the output directory; older
``art-*.jpg`` files there are removed once the new one is written.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import warnings
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

ALLOWED_HOSTS = frozenset({"images.metmuseum.org", "www.artic.edu"})
MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_REDIRECTS = 3
ALLOWED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
QUALITIES = (85, 75, 65, 55, 45)
SHRINK = 0.8  # each size step after the qualities run out
MIN_EDGE = 200
DOWNLOAD_TIMEOUT_S = 30.0
FILE_RE = re.compile(r"^art-[0-9a-f]{12}\.jpg$")


class ArtImageError(Exception):
    """The image could not be used; the message is safe to log."""


@dataclass(frozen=True)
class HostedImage:
    file: str  # file name in the output directory, e.g. art-0123456789ab.jpg
    width: int
    height: int
    size: int  # bytes


def allowed_url(url: str) -> bool:
    """True for an https URL on a museum image host (no credentials, default port)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in ALLOWED_HOSTS
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
    )


async def download(client: httpx.AsyncClient, url: str) -> bytes:
    """The body at *url*, following at most ``MAX_REDIRECTS`` checked redirects."""
    for _ in range(MAX_REDIRECTS + 1):
        if not allowed_url(url):
            raise ArtImageError(f"image host not allowed: {urlsplit(url).hostname or url[:60]}")
        try:
            async with client.stream(
                "GET", url, follow_redirects=False, timeout=DOWNLOAD_TIMEOUT_S
            ) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location", "")
                    if not location:
                        raise ArtImageError("redirect without a location")
                    url = urljoin(url, location)
                    continue
                if resp.status_code != 200:
                    raise ArtImageError(f"image request answered HTTP {resp.status_code}")
                length = resp.headers.get("content-length", "")
                if length.isdigit() and int(length) > MAX_DOWNLOAD_BYTES:
                    raise ArtImageError("image is larger than the download cap")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_DOWNLOAD_BYTES:
                        raise ArtImageError("image is larger than the download cap")
                return bytes(body)
        except httpx.HTTPError as e:
            raise ArtImageError(f"image download failed ({type(e).__name__})") from None
    raise ArtImageError("too many redirects")


def _open(data: bytes) -> Image.Image:
    """The decoded image, or ArtImageError for a non-image, another format or too many px."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data))
            if img.format not in ALLOWED_FORMATS:
                raise ArtImageError(f"not a JPEG, PNG or WebP image ({img.format})")
            if img.width * img.height > MAX_PIXELS:
                raise ArtImageError(f"image has more than {MAX_PIXELS} pixels")
            img.load()
    except ArtImageError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Warning) as e:
        raise ArtImageError(f"not a usable image ({type(e).__name__})") from None
    return img


def _flatten(img: Image.Image) -> Image.Image:
    """An RGB copy upright and with no metadata (alpha goes onto white)."""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        clean = Image.new("RGB", rgba.size, (255, 255, 255))
        clean.paste(rgba, mask=rgba.getchannel("A"))
        return clean
    rgb = img.convert("RGB")
    clean = Image.new("RGB", rgb.size)  # a fresh image carries no info/EXIF/ICC
    clean.paste(rgb)
    return clean


def encode(data: bytes, max_edge: int, max_kb: int) -> tuple[bytes, int, int]:
    """JPEG bytes within *max_edge* px and *max_kb* KB, and their width and height."""
    img = _flatten(_open(data))
    limit = max_kb * 1024
    edge = min(max_edge, max(img.size))
    while edge >= MIN_EDGE:
        scaled = img.copy()
        scaled.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        for quality in QUALITIES:
            buf = io.BytesIO()
            scaled.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
            if buf.tell() <= limit:
                return buf.getvalue(), scaled.width, scaled.height
        edge = int(edge * SHRINK)
    raise ArtImageError(f"image does not fit {max_kb} KB")


def store(jpeg: bytes, width: int, height: int, output_dir: Path) -> HostedImage:
    """Write *jpeg* as ``art-<sha>.jpg`` in *output_dir*; remove the older art files."""
    name = f"art-{hashlib.sha256(jpeg).hexdigest()[:12]}.jpg"
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / name
    tmp = output_dir / f".{name}.tmp"
    tmp.write_bytes(jpeg)
    tmp.replace(target)
    for old in output_dir.glob("art-*.jpg"):
        if old.name != name:
            try:
                old.unlink()
            except OSError as e:
                logger.warning("Art: could not remove %s (%s)", old.name, type(e).__name__)
    return HostedImage(name, width, height, len(jpeg))


async def host_image(
    client: httpx.AsyncClient, url: str, output_dir: Path, max_edge: int, max_kb: int
) -> HostedImage:
    """Download, re-encode and store the image at *url*. Raises ArtImageError."""
    data = await download(client, url)
    jpeg, width, height = encode(data, max_edge, max_kb)
    hosted = store(jpeg, width, height, output_dir)
    logger.info("Art: image %s, %dx%d, %d KB", hosted.file, width, height, hosted.size // 1024)
    return hosted
