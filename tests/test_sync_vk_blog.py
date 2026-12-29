import sys
import tempfile
import unittest
from pathlib import Path
import json
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_vk_blog as sync

SITEMAP = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://fitospa-art.ru/</loc></url><url><loc>https://fitospa-art.ru/product-forest.html</loc></url></urlset>'
def post(id, text="Тестовый материал", **extra):
    return dict(owner_id=-41, from_id=-41, id=id, date=1700000000 + id, post_type="post", text=text, **extra)

class BlogTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "sitemap.xml").write_text(SITEMAP, encoding="utf-8")
    def tearDown(self):
        self.temp.cleanup()
    def test_import_and_update(self):
        p = post(1, 'Заголовок\n\n<script>alert(1)</script>\nhttps://example.com/source')
        sync.synchronize(self.root, [p, post(2), post(3, is_private=1)], fetch_photos=False)
        index = (self.root / "blog.html").read_text()
        article = (self.root / "blog/vk-41_1.html").read_text()
        self.assertIn('/blog/vk-41_1.html', index)
        self.assertNotIn('/blog/vk-41_3.html', index)
        self.assertIn('&lt;script&gt;', article)
        self.assertNotIn('<script>alert', article)
        self.assertIn('https://example.com/source', article)
        self.assertIn('https://vk.ru/wall-41_1', article)
        self.assertIn('https://fitospa-art.ru/product-forest.html', (self.root / "sitemap.xml").read_text())
        sync.synchronize(self.root, [post(1, "Изменённый текст")], fetch_photos=False)
        self.assertFalse((self.root / "blog/vk-41_2.html").exists())
        self.assertIn("Изменённый текст", (self.root / "blog/vk-41_1.html").read_text())
        self.assertNotIn("vk-41_2", (self.root / "sitemap.xml").read_text())
        old = (self.root / "blog.html").read_text()
        with self.assertRaises(RuntimeError):
            sync.synchronize(self.root, [], fetch_photos=False)
        self.assertEqual(old, (self.root / "blog.html").read_text())
    def test_wrong_owner(self):
        sync.synchronize(self.root, [post(1)], fetch_photos=False)
        with self.assertRaises(RuntimeError):
            sync.synchronize(self.root, [{**post(1), "owner_id": -42, "from_id": -42}], fetch_photos=False)
    def test_empty_noindex(self):
        self.assertIn("noindex,follow", sync.index_page([]))
    def test_photo_allowlist(self):
        self.assertTrue(sync.public_photo_url("https://sun9-10.userapi.com/image.jpg"))
        self.assertFalse(sync.public_photo_url("https://userapi.com.evil.example/img"))
        self.assertFalse(sync.public_photo_url("http://userapi.com/img"))
        self.assertFalse(sync.public_photo_url("https://userapi.com/img?access_token=secret"))
    def test_pagination_reject_inconsistent(self):
        with patch.object(sync,"api_page",side_effect=[{"count":101,"items":[post(i) for i in range(1,101)]},{"count":101,"items":[post(1)]}]), patch.object(sync.time,"sleep"):
            with self.assertRaises(RuntimeError):
                sync.fetch_all("test-token")
    def test_exclude_repost_payload_and_others(self):
        raw=[post(1, "Мой текст", copy_history=[{"text":"ЧУЖОЙ ТЕКСТ"}]),{**post(2), "from_id":123},post(3, is_donut=1)]
        sync.synchronize(self.root,raw,fetch_photos=False)
        self.assertNotIn("ЧУЖОЙ ТЕКСТ", (self.root / "blog/vk-41_1.html").read_text())
        self.assertFalse((self.root / "blog/vk-41_2.html").exists())
        self.assertFalse((self.root / "blog/vk-41_3.html").exists())
    def test_editorial_article_survives_and_deduplicates(self):
        blog = self.root / "blog"
        blog.mkdir()
        path = "/blog/editorial-birch-buds.html"
        (self.root / path.lstrip("/")).write_text("Reviewed article")
        entry = {"title":"Reviewed title", "match_title":"Всё о берёзе.", "text":"Reviewed text", "date":"2026-01-01T09:00:00+03:00", "images":[], "path":path}
        (blog / "editorial.json").write_text(json.dumps([entry], ensure_ascii=False), encoding="utf-8")
        sync.synchronize(self.root, [post(1,"Все о березе!"),post(2,"Another title")], fetch_photos=False)
        self.assertFalse((blog / "vk-41_1.html").exists())
        self.assertTrue((blog / "vk-41_2.html").exists())
        self.assertEqual("Reviewed article",(self.root / path.lstrip("/")).read_text())
        self.assertIn(path,(self.root / "blog.html").read_text())
        self.assertIn(path,(self.root / "sitemap.xml").read_text())
if __name__ == "__main__":
    unittest.main()
