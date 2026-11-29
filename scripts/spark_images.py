"""Resolve local article images and store their authenticated ciphertext."""

import hmac
from pathlib import Path, PurePosixPath
import posixpath
import re
import secrets
from urllib.parse import unquote, urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


IMAGE_DIR = Path("sparks/assets/private")
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
MAGIC = b"SPI1"
NONCE_END = len(MAGIC) + 12
MIN_BYTES = NONCE_END + 16
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
}


def local_image(root: Path, source: Path, reference: str) -> tuple[str, Path, str]:
    local = root / "local/sparks"
    try:
        url = urlsplit(reference)
        path = unquote(url.path, errors="strict")
        if (
            url.scheme or url.netloc or url.query or url.fragment or not path
            or path.startswith("/") or re.search(r'[<>:"\\|?*\x00-\x1f]', path)
        ):
            raise ValueError
        parent = source.parent.relative_to(local).as_posix()
        relative = posixpath.normpath(posixpath.join(parent, path))
        if relative == ".." or relative.startswith("../"):
            raise ValueError
        image = (local / relative).resolve()
        image.relative_to(local.resolve())
    except (ValueError, RuntimeError) as error:
        raise ValueError(f"{source}: 图片请使用指向 local/sparks/ 内文件的相对路径：{reference}") from error

    mime = IMAGE_TYPES.get(PurePosixPath(relative).suffix.lower())
    if mime is None:
        raise ValueError(f"{source}: 图片须为 PNG、JPEG、GIF、WebP 或 AVIF：{reference}")
    if not image.is_file():
        raise ValueError(f"{source}: 找不到图片：{reference}")
    return relative, image, mime


def image_identifier(name_key: bytes, post_id: str, relative: str) -> str:
    # Keep the reference stable when the image is edited without publishing its filename.
    return hmac.digest(name_key, f"{post_id}/{relative}".encode("utf-8"), "sha256").hex()[:32]


def image_aad(post_id: str, image_id: str) -> bytes:
    return f"private-spark-image:v1:{post_id}:{image_id}".encode("ascii")


def changed_image(cipher: AESGCM, post_id: str, image_id: str, plain: bytes, previous: bytes | None) -> bytes | None:
    associated = image_aad(post_id, image_id)
    if previous is not None and len(previous) >= MIN_BYTES and previous.startswith(MAGIC):
        try:
            if cipher.decrypt(previous[len(MAGIC):NONCE_END], previous[NONCE_END:], associated) == plain:
                return None
        except InvalidTag:
            pass
    nonce = secrets.token_bytes(12)
    return MAGIC + nonce + cipher.encrypt(nonce, plain, associated)


def published_images(directory: Path, *, check_header: bool = True) -> set[Path]:
    images = set()
    if not directory.exists() and not directory.is_symlink():
        return images
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"{directory}: 加密图片目录无效。")
    for article in directory.iterdir():
        if article.is_symlink() or not article.is_dir() or not ID_PATTERN.fullmatch(article.name):
            raise ValueError(f"{article}: 加密图片目录只能存放 prepare 生成的文件。")
        for image in article.iterdir():
            if image.is_symlink() or not image.is_file() or image.suffix != ".bin" or not ID_PATTERN.fullmatch(image.stem):
                raise ValueError(f"{image}: 请将原图放在 local/sparks/，并运行 prepare 生成密文。")
            if check_header:
                with image.open("rb") as data:
                    if data.read(len(MAGIC)) != MAGIC or image.stat().st_size < MIN_BYTES:
                        raise ValueError(f"{image}: 加密图片文件无效，请重新运行 prepare。")
            images.add(image)
    return images
