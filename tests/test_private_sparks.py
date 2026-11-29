"""Publication boundaries, encryption and synchronization of private sparks."""

from contextlib import redirect_stdout
from datetime import date
import io
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from scripts import spark_images, sparks
from hooks import private_sparks
from mkdocs.exceptions import PluginError
from types import SimpleNamespace


class PrivateSparksTests(unittest.TestCase):
    def setUp(self):
        self.root = (sparks.ROOT / ".uv-cache" / ("spark-test-" + uuid.uuid4().hex)).resolve()
        self.root.relative_to((sparks.ROOT / ".uv-cache").resolve())
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)
        with redirect_stdout(io.StringIO()):
            sparks.init(self.root)
        self.set_password("用于测试的密码-one")
        (self.root / "mkdocs.yml").write_text("markdown_extensions:\n  - fenced_code\n  - attr_list\n", encoding="utf-8")
        self.identifier = uuid.uuid4().hex
        self.meta = {"id": self.identifier, "date": date(2026, 11, 15), "encrypted": True, "public_title": "公开标题"}
        self.source = self.root / "local/sparks/不能公开的文件名.md"
        self.target = self.root / sparks.POSTS / f"private-{self.identifier}.md"
        self.write_source("非常私密的测试正文，含 **强调** 和 < & 符号。")

    def set_password(self, password):
        path = self.root / "local/sparks.toml"
        settings = sparks.tomllib.loads(sparks.read_text(path))
        self.salt = settings["salt"]
        path.write_text(f"password = '{password}'\nsalt = '{self.salt}'\n", encoding="utf-8")
        self.password = password

    def write_source(self, body):
        self.source.write_text(sparks.document(self.meta, body), encoding="utf-8")

    def prepare(self, **kwargs):
        with redirect_stdout(io.StringIO()):
            sparks.prepare(self.root, **kwargs)

    def decrypt(self):
        payload = sparks.validate_published(self.target)["private_spark"]
        key = sparks.derive_key(self.password, self.salt)
        return AESGCM(key).decrypt(sparks.decode(payload["nonce"]), sparks.decode(payload["ciphertext"]), sparks.aad(self.identifier))

    def write_image(self, name, data):
        path = self.source.parent / "images" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        return f"images/{name}"

    def images(self):
        return spark_images.published_images(self.root / "docs" / spark_images.IMAGE_DIR)

    def decrypt_image(self, path):
        data = path.read_bytes()
        key = sparks.derive_key(self.password, self.salt)
        return AESGCM(key).decrypt(data[4:16], data[16:], spark_images.image_aad(self.identifier, path.stem))

    def test_publication_has_no_original_or_password_and_roundtrips(self):
        self.prepare()
        published = sparks.read_text(self.target)
        for secret in ["非常私密", "不能公开的文件名", self.password, "public_title"]:
            self.assertNotIn(secret, published)
        self.assertIn("公开标题", published)
        self.assertIn("<strong>强调</strong>", self.decrypt().decode("utf-8"))
        self.assertEqual(sparks.validate_published(self.target)["search"], {"exclude": True})

    def test_rename_and_unchanged_content_keep_ciphertext(self):
        self.prepare()
        first = self.target.read_bytes()
        self.source = self.source.rename(self.source.with_name("重命名.md"))
        self.prepare()
        self.assertEqual(first, self.target.read_bytes())
        self.meta["public_title"] = "新的公开标题"
        payload = sparks.validate_published(self.target)["private_spark"]
        self.write_source("非常私密的测试正文，含 **强调** 和 < & 符号。")
        self.prepare()
        self.assertEqual(payload, sparks.validate_published(self.target)["private_spark"])

    def test_edit_password_rotation_and_authenticated_id(self):
        self.prepare()
        old_key = sparks.derive_key(self.password, self.salt)
        self.set_password("另一个测试密码-two")
        self.write_source("更新后的私密正文")
        self.prepare()
        payload = sparks.validate_published(self.target)["private_spark"]
        self.assertIn("更新后的私密正文", self.decrypt().decode("utf-8"))
        with self.assertRaises(InvalidTag):
            AESGCM(old_key).decrypt(sparks.decode(payload["nonce"]), sparks.decode(payload["ciphertext"]), sparks.aad(self.identifier))
        with self.assertRaises(InvalidTag):
            AESGCM(sparks.derive_key(self.password, self.salt)).decrypt(
                sparks.decode(payload["nonce"]), sparks.decode(payload["ciphertext"]), sparks.aad(uuid.uuid4().hex))

    def test_missing_password_bad_encoding_and_missing_images_stop_publication(self):
        self.set_password("")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.target.exists())
        self.set_password("测试密码")
        self.source.write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            self.prepare()
        self.write_source("![私密图片](secret.png)")
        with self.assertRaisesRegex(ValueError, "找不到图片"):
            self.prepare()
        self.assertFalse(self.target.exists())

    def test_multiple_images_are_separate_and_edits_only_update_the_changed_image(self):
        first = self.write_image("未公开的图片.png", b"first image fixture")
        second = self.write_image("another.webp", b"second image fixture")
        self.write_source(f'![截图]({first}){{ width="75%" }}\n\n![另一张]({second})\n\n![重复]({first})')
        self.prepare()

        images = {self.decrypt_image(path): path for path in self.images()}
        self.assertEqual(set(images), {b"first image fixture", b"second image fixture"})
        html = self.decrypt().decode("utf-8")
        self.assertIn('width="75%"', html)
        self.assertIn('alt="截图"', html)
        self.assertNotIn("src=", html)
        for data, path in images.items():
            self.assertIn(path.stem, html)
            self.assertEqual(path.stat().st_size, len(data) + 32)
        self.assertNotIn("未公开的图片", html)

        before = {path: path.read_bytes() for path in self.images()}
        article = self.target.read_bytes()
        self.prepare()
        self.assertEqual(before, {path: path.read_bytes() for path in self.images()})
        self.write_image("未公开的图片.png", b"updated image")
        self.prepare()
        self.assertEqual(self.target.read_bytes(), article)
        self.assertEqual(images[b"second image fixture"].read_bytes(), before[images[b"second image fixture"]])
        self.assertEqual(self.decrypt_image(images[b"first image fixture"]), b"updated image")

        images[b"second image fixture"].write_bytes(b"truncated")
        self.prepare()
        self.assertEqual(self.decrypt_image(images[b"second image fixture"]), b"second image fixture")

        self.write_source(f"![保留]({second})")
        self.prepare()
        self.assertEqual(self.images(), {images[b"second image fixture"]})

    def test_image_password_rotation_and_article_pruning(self):
        image = self.write_image("example.png", b"private image fixture")
        self.write_source(f"![图片]({image})")
        self.prepare()
        original, = self.images()
        old_cipher = original.read_bytes()
        self.set_password("另一个用于图片测试的密码")
        self.prepare()
        rotated, = self.images()
        self.assertFalse(original.exists())
        self.assertEqual(self.decrypt_image(rotated), b"private image fixture")
        with self.assertRaises(InvalidTag):
            AESGCM(sparks.derive_key(self.password, self.salt)).decrypt(
                old_cipher[4:16], old_cipher[16:], spark_images.image_aad(self.identifier, original.stem))
        self.source.unlink()
        with self.assertRaisesRegex(ValueError, "--prune"):
            self.prepare()
        self.assertTrue(rotated.exists())
        self.prepare(prune=True)
        self.assertFalse(self.images())

    def test_external_and_outside_images_are_rejected(self):
        for body in [
            "![图片](https://example.test/photo.png)",
            "![图片](data:image/png;base64,AAAA)",
            "![图片](../secret.png)",
            '<img src="https://example.test/photo.png">',
        ]:
            with self.subTest(body=body):
                self.write_source(body)
                with self.assertRaisesRegex(ValueError, "相对路径|Markdown"):
                    self.prepare()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.images())

    def test_plain_image_in_reserved_publish_path_is_rejected(self):
        directory = self.root / "docs" / spark_images.IMAGE_DIR / self.identifier
        directory.mkdir(parents=True)
        path = directory / (uuid.uuid4().hex + ".bin")
        path.write_bytes(b"plain file" * 10)
        with self.assertRaisesRegex(ValueError, "加密图片文件无效"):
            self.images()

    def test_plaintext_in_published_stub_is_rejected(self):
        self.prepare()
        self.target.write_text(sparks.read_text(self.target) + "泄露的明文", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不能直接发布明文"):
            sparks.validate_published(self.target)

    def test_stale_publications_require_explicit_prune(self):
        self.prepare()
        public = self.target.with_name("ordinary.md")
        public.write_text("普通文章", encoding="utf-8")
        self.source.unlink()
        with self.assertRaisesRegex(ValueError, "--prune"):
            self.prepare()
        self.assertTrue(self.target.exists())
        self.prepare(prune=True)
        self.assertFalse(self.target.exists())
        self.assertTrue(public.exists())

    def test_invalid_source_does_not_partially_update_other_articles(self):
        self.prepare()
        first = self.target.read_bytes()
        self.write_source("修改后的正文")
        bad = self.root / "local/sparks/第二篇.md"
        meta = dict(self.meta, id=uuid.uuid4().hex)
        bad.write_text(sparks.document(meta, "![图片](secret.png)"), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.target.read_bytes(), first)

    def test_preview_cannot_be_used_for_production_or_remote_binding(self):
        config = SimpleNamespace(dev_addr=SimpleNamespace(host="127.0.0.1"))
        with patch.dict(sparks.os.environ, {sparks.PREVIEW_ENV: "1"}):
            with patch.object(private_sparks, "_command", "build"):
                with self.assertRaises(PluginError):
                    private_sparks.on_config(config)
            config.dev_addr.host = "0.0.0.0"
            with patch.object(private_sparks, "_command", "serve"):
                with self.assertRaises(PluginError):
                    private_sparks.on_config(config)


if __name__ == "__main__":
    unittest.main()
