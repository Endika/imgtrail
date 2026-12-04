"""Each adapter against the real thing it adapts: a real database, a real HTTP server."""

from __future__ import annotations

import base64
import functools
import http.server
import io
import json
import sqlite3
import threading
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image

from imgtrail.adapters import http_fetcher
from imgtrail.adapters.html_report import HtmlReportWriter, JsonReportWriter
from imgtrail.adapters.http_fetcher import USER_AGENT, HttpImageFetcher
from imgtrail.adapters.local_files import FileImageLoader, LocalPhotoSource
from imgtrail.adapters.serpapi import LensSearchEngine, parse_visual_matches
from imgtrail.adapters.serpapi import MissingApiKey as LensMissingApiKey
from imgtrail.adapters.serpapi import shrink as lens_shrink
from imgtrail.adapters.sqlite_repository import SqliteRepository
from imgtrail.adapters.vision import (
    MissingApiKey,
    VisionSearchEngine,
    explain,
    parse_web_detection,
    shrink,
)
from imgtrail.domain import (
    Fingerprint,
    Lead,
    Match,
    MatchKind,
    Photo,
    Report,
    Verdict,
    estimated_cost,
)
from imgtrail.ports import (
    ImageFetcher,
    ImageLoader,
    MatchRepository,
    PhotoRepository,
    PhotoSource,
    ReportWriter,
    SearchEngine,
)
from imgtrail.services import ReportService, ScanService

from .conftest import DictImageFetcher, DictPhotoSource, FakeSearchEngine, image_bytes


def rgba_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", (40, 40), (10, 200, 30, 128)).save(buffer, format="PNG")
    return buffer.getvalue()


class TestPortConformance:
    """Cheap insurance that an adapter cannot drift away from its port unnoticed."""

    def test_every_adapter_satisfies_the_port_it_claims(self, tmp_path: Path) -> None:
        repository = SqliteRepository(":memory:")
        source = LocalPhotoSource(tmp_path, tmp_path)
        assert isinstance(repository, PhotoRepository)
        assert isinstance(repository, MatchRepository)
        assert isinstance(source, PhotoSource)
        assert isinstance(FileImageLoader(), ImageLoader)
        assert isinstance(VisionSearchEngine(), SearchEngine)
        assert isinstance(HttpImageFetcher(), ImageFetcher)
        assert isinstance(HtmlReportWriter(FileImageLoader()), ReportWriter)
        assert isinstance(JsonReportWriter(), ReportWriter)
        repository.close()


class TestSqliteRepository:
    def test_the_same_photo_is_never_stored_twice(self, repository: SqliteRepository) -> None:
        from imgtrail.domain import Photo

        photo = Photo(path="/a.png", fingerprint=Fingerprint("ff00ff00ff00ff00"))
        repository.add(photo)
        repository.add(photo)

        assert len(repository.fingerprints()) == 1

    def test_a_stored_row_nobody_can_request_is_dropped_on_open(self, tmp_path: Path) -> None:
        """It was already written before the check existed, and it ends a verify run."""
        database = tmp_path / "old.db"
        old = sqlite3.connect(database)
        old.executescript(
            """CREATE TABLE matches (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL,
                   page_url TEXT, image_url TEXT, title TEXT, kind TEXT NOT NULL,
                   domain TEXT, verdict TEXT NOT NULL DEFAULT 'pending', distance INTEGER,
                   UNIQUE(group_id, page_url, image_url));
               INSERT INTO matches(group_id, image_url, kind)
                   VALUES (1, 'x-raw-image:///a', 'full'),
                          (1, 'https://ok.example.com/i.jpg', 'full');"""
        )
        old.commit()
        old.close()

        with SqliteRepository(database) as cleaned:
            assert [m.image_url for m in cleaned.matches_for(1)] == ["https://ok.example.com/i.jpg"]

    def test_a_second_engine_does_not_overwrite_the_first(
        self, repository: SqliteRepository
    ) -> None:
        """Both tables used to be keyed by photo alone, so Lens would erase Vision."""
        repository.mark_searched(1, "google-vision")
        repository.mark_searched(1, "google-lens")
        repository.save(1, "google-vision", '{"from": "vision"}')
        repository.save(1, "google-lens", '{"from": "lens"}')

        assert repository.counts().searched == 1, "one photo, searched by two engines"
        assert repository.searched_this_month("google-lens") == 1
        assert dict(repository.answers_for(1)) == {
            "google-lens": '{"from": "lens"}',
            "google-vision": '{"from": "vision"}',
        }

    def test_a_database_keyed_the_old_way_is_migrated(self, tmp_path: Path) -> None:
        database = tmp_path / "old.db"
        old = sqlite3.connect(database)
        old.executescript(
            """CREATE TABLE searches (group_id INTEGER PRIMARY KEY, engine TEXT NOT NULL,
                                     done_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
               CREATE TABLE responses (group_id INTEGER PRIMARY KEY, engine TEXT NOT NULL,
                                       payload TEXT NOT NULL);
               INSERT INTO searches(group_id, engine) VALUES (7, 'google-vision');
               INSERT INTO responses VALUES (7, 'google-vision', '{"kept": true}');"""
        )
        old.commit()
        old.close()

        with SqliteRepository(database) as migrated:
            migrated.save(7, "google-lens", '{"new": true}')

            assert migrated.answers_for(7) == [
                ("google-lens", '{"new": true}'),
                ("google-vision", '{"kept": true}'),
            ]

    def test_an_older_months_searches_are_not_charged_to_this_one(
        self, repository: SqliteRepository
    ) -> None:
        """The free tier resets with the calendar month; mispricing it is real money."""
        repository.mark_searched(1, "fake")
        repository.mark_searched(2, "fake")
        # Reaching for SQL because the age of a row is exactly what is under test.
        repository._conn.execute("UPDATE searches SET done_at = '2020-01-01' WHERE group_id = 2")

        assert repository.searched_this_month() == 1
        assert repository.counts().searched == 2, "the all-time count is untouched"

    def test_matches_are_deduplicated_per_group(self, repository: SqliteRepository) -> None:
        from imgtrail.domain import Photo

        repository.add(Photo(path="/a.png", fingerprint=Fingerprint("ff00ff00ff00ff00")))
        repository.assign_groups({1: 1})
        match = Match(MatchKind.FULL, page_url="https://ex.com/p", image_url="https://ex.com/i.jpg")

        assert repository.add_all(1, [match]) == 1
        assert repository.add_all(1, [match]) == 0

    def test_a_verdict_survives_a_round_trip(self, repository: SqliteRepository) -> None:
        from imgtrail.domain import Photo

        repository.add(Photo(path="/a.png", fingerprint=Fingerprint("ff00ff00ff00ff00")))
        repository.assign_groups({1: 1})
        repository.add_all(1, [Match(MatchKind.FULL, "https://ex.com/i.jpg", "https://ex.com/p")])
        pending, fingerprint = repository.awaiting_verdict()[0]

        repository.record(pending.judged(4))

        assert repository.tally() == {Verdict.CONFIRMED: 1}
        assert fingerprint == Fingerprint("ff00ff00ff00ff00")

    def test_legacy_page_only_rows_are_dropped_on_open(self, tmp_path: Path) -> None:
        """Databases written before page-only hits were rejected still hold them. They
        carry no image, so they can never become domain objects — opening must clear them."""

        database = tmp_path / "old.db"
        SqliteRepository(database).close()
        legacy = sqlite3.connect(database)
        legacy.execute("INSERT INTO photos(path, phash) VALUES ('/a.png', 'ff00ff00ff00ff00')")
        legacy.execute("UPDATE photos SET group_id = id")
        legacy.execute(
            "INSERT INTO matches(group_id, page_url, image_url, kind, domain, verdict) "
            "VALUES (1, 'https://noise.example/cumulus', NULL, 'partial', "
            "'noise.example', 'unreachable')"
        )
        legacy.commit()
        legacy.close()

        with SqliteRepository(database) as reopened:
            assert reopened.tally() == {}
            assert reopened.findings([Verdict.CONFIRMED, Verdict.LIKELY]) == []

    def test_state_survives_reopening_the_file(
        self, tmp_path: Path, album: DictPhotoSource
    ) -> None:
        from imgtrail.adapters.sqlite_repository import SqliteRepository as Store

        database = tmp_path / "state" / "imgtrail.db"
        with Store(database) as first:
            service = ScanService(
                first, first, FakeSearchEngine(), album, DictImageFetcher(), first
            )
            service.index(album)

        with Store(database) as second:
            assert second.counts().photos == 4


class TestVisionAdapter:
    RESPONSE = {
        "pagesWithMatchingImages": [
            {
                "url": "https://blog.example.com/post",
                "pageTitle": "Used my photo",
                "fullMatchingImages": [{"url": "https://cdn.example.com/mine.jpg"}],
            },
            {
                "url": "https://forum.example.org/thread",
                "partialMatchingImages": [{"url": "https://forum.example.org/crop.jpg"}],
            },
            {"url": "https://nolink.example.net/page", "pageTitle": "No image extracted"},
        ],
        "fullMatchingImages": [{"url": "https://cdn.example.com/mine.jpg"}],
        "partialMatchingImages": [{"url": "https://cdn.example.com/crop-of-mine.jpg"}],
        "visuallySimilarImages": [{"url": "https://unrelated.example.com/other.jpg"}],
    }

    def test_pages_images_and_kinds_are_parsed(self) -> None:
        matches = parse_web_detection(self.RESPONSE)

        assert (
            Match(
                MatchKind.FULL,
                "https://cdn.example.com/mine.jpg",
                "https://blog.example.com/post",
                "Used my photo",
            )
            in matches
        )
        assert any(m.kind is MatchKind.PARTIAL and m.domain == "forum.example.org" for m in matches)

    def test_a_hosted_crop_with_no_page_is_kept(self) -> None:
        """A repost is usually a crop, and Google often names the image but not the page."""
        urls = {m.image_url for m in parse_web_detection(self.RESPONSE)}

        assert "https://cdn.example.com/crop-of-mine.jpg" in urls

    def test_a_page_with_no_extracted_image_is_dropped(self) -> None:
        """Vision lists pages it merely associates with the subject — a cloud photo comes
        back with pages about cumulus. Unfetchable, unverifiable, and almost always noise."""
        pages = {m.page_url for m in parse_web_detection(self.RESPONSE)}

        assert "https://nolink.example.net/page" not in pages

    def test_visually_similar_images_are_dropped(self) -> None:
        urls = {m.image_url for m in parse_web_detection(self.RESPONSE)}
        assert "https://unrelated.example.com/other.jpg" not in urls

    def test_the_same_pair_is_not_reported_twice(self) -> None:
        matches = parse_web_detection(self.RESPONSE)
        assert len({(m.page_url, m.image_url) for m in matches}) == len(matches)

    def test_explain_accounts_for_what_the_parser_throws_away(self) -> None:
        """The record behind the report: every part of an answer, including the dropped ones."""
        told = explain(json.dumps({**self.RESPONSE, "bestGuessLabels": [{"label": "outcrop"}]}))

        assert len(told.matches) == 4
        assert told.unnamed_pages == ("https://nolink.example.net/page",)
        assert told.similar == ("https://unrelated.example.com/other.jpg",)
        assert told.guess == "outcrop"

    def test_an_empty_response_yields_nothing(self) -> None:
        assert parse_web_detection({}) == []

    def test_the_monthly_free_tier_is_taken_into_account(self) -> None:
        engine = VisionSearchEngine()
        assert engine.estimated_cost(500) == 0.0
        assert engine.estimated_cost(1500) == 1.75
        assert engine.estimated_cost(500, already_used=1000) == 1.75

    def test_searching_without_a_key_fails_before_any_request(self) -> None:
        with pytest.raises(MissingApiKey):
            VisionSearchEngine().search([image_bytes(1)])

    def test_large_uploads_are_shrunk(self) -> None:
        big = image_bytes(1, size=(3000, 2000))

        with Image.open(io.BytesIO(shrink(big))) as shrunk:
            assert max(shrunk.size) == 1280
        assert len(shrink(big)) < len(big)


@pytest.fixture
def web_server(tmp_path: Path) -> Iterator[tuple[Path, str]]:
    root = tmp_path / "web"
    root.mkdir()
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture
def crawler_server(tmp_path: Path) -> Iterator[tuple[Path, str]]:
    """Facebook's lookaside in miniature: the picture for a crawler, HTML for everyone else."""
    root = tmp_path / "crawled"
    root.mkdir()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a: object, **kw: object) -> None:
            super().__init__(*a, directory=str(root), **kw)  # type: ignore[arg-type]

        def do_GET(self) -> None:
            if "facebookexternalhit" in self.headers.get("User-Agent", ""):
                super().do_GET()
                return
            body = b"<html>log in to continue</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: object) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


class TestHttpFetcher:
    def test_an_image_comes_back_intact(self, web_server: tuple[Path, str]) -> None:
        root, base = web_server
        (root / "photo.png").write_bytes(image_bytes(1))

        with HttpImageFetcher() as fetcher:
            assert fetcher.fetch(f"{base}/photo.png") == image_bytes(1)

    def test_a_missing_url_is_not_an_image(self, web_server: tuple[Path, str]) -> None:
        _, base = web_server
        with HttpImageFetcher() as fetcher:
            assert fetcher.fetch(f"{base}/nope.png") is None

    def test_an_html_page_is_not_an_image(self, web_server: tuple[Path, str]) -> None:
        root, base = web_server
        (root / "page.html").write_text("<html>not an image</html>")

        with HttpImageFetcher() as fetcher:
            assert fetcher.fetch(f"{base}/page.html") is None

    def test_a_url_it_cannot_even_request_is_unreachable_not_a_crash(self) -> None:
        """One `x-raw-image://` row from a search engine killed a run of 1123 verifications.

        The cookie jar is what makes it fatal: httpx hands the URL to urllib to build the
        cookie header, and urllib refuses a scheme it does not know. A jar fills up halfway
        through any real run, so this is the state that matters."""
        client = httpx.Client(cookies={"session": "whatever"})

        with HttpImageFetcher(client=client) as fetcher:
            assert fetcher.fetch("x-raw-image:///b7a2d7e75d25d8868796667039b8984") is None

    def test_a_host_that_only_answers_crawlers_is_asked_as_one(
        self, crawler_server: tuple[Path, str]
    ) -> None:
        root, base = crawler_server
        (root / "photo.png").write_bytes(image_bytes(1))

        with HttpImageFetcher() as honest:
            assert honest.fetch(f"{base}/photo.png") is None, "no crawler agent, no picture"
        with HttpImageFetcher(crawler_hosts={"127.0.0.1": "facebookexternalhit/1.1"}) as knocking:
            assert knocking.fetch(f"{base}/photo.png") == image_bytes(1)


class TestSerpApiAdapter:
    RESPONSE = {
        "visual_matches": [
            {
                "title": "Medieval castle in Puebla de Almenara, Spain",
                "link": "https://www.facebook.com/groups/703828331595169/posts/1262367775741219/",
                "source": "Facebook",
                "thumbnail": "https://encrypted-tbn3.gstatic.com/images?q=tbn:ANd9GcQLLnuP",
                "image": "https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=1193912",
            },
            {"title": "No image on this one", "link": "https://example.com/p", "thumbnail": "x"},
        ]
    }

    def test_the_source_image_is_kept_not_googles_thumbnail(self) -> None:
        """Reading `thumbnail` instead of `image` once "found" five copies on gstatic.com."""
        [match] = parse_visual_matches(self.RESPONSE)

        assert match.image_url.startswith("https://lookaside.fbsbx.com/")
        assert (
            match.page_url
            == "https://www.facebook.com/groups/703828331595169/posts/1262367775741219/"
        )
        assert match.kind is MatchKind.PARTIAL, "Lens never says it matched the whole frame"

    def test_an_image_url_nobody_can_request_is_skipped(self) -> None:
        odd = {"visual_matches": [{"link": "https://p", "image": "x-raw-image:///abc"}]}

        assert parse_visual_matches(odd) == []

    def test_an_entry_with_no_image_is_not_a_match(self) -> None:
        assert len(parse_visual_matches(self.RESPONSE)) == 1

    def test_an_answer_reads_back_from_its_own_payload(self) -> None:
        engine = LensSearchEngine()
        answer = engine.parse(json.dumps(self.RESPONSE))

        assert engine.parse(answer.payload) == answer

    def test_an_upload_that_is_too_big_is_shrunk(self) -> None:
        assert len(lens_shrink(image_bytes(1, size=(4000, 4000)), limit=40_000)) <= 40_000

    def test_the_free_tier_is_taken_into_account(self) -> None:
        assert LensSearchEngine().estimated_cost(100) == 0.0
        assert LensSearchEngine().estimated_cost(1000, already_used=250) == round(
            1000 * 15 / 1000, 2
        )


class TestLensOverHttp:
    """The upload-then-search path against a real server. Nothing here had ever run."""

    @staticmethod
    def _serve(found: dict[str, Any], seen: dict[str, Any]) -> Iterator[str]:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                seen["uploaded"] = self.rfile.read(int(self.headers["Content-Length"]))
                seen["upload_type"] = self.headers["Content-Type"]
                seen["upload_query"] = parse_qs(urlsplit(self.path).query)
                self._answer({"image_id": "an-image-id"})

            def do_GET(self) -> None:
                seen["query"] = parse_qs(urlsplit(self.path).query)
                self._answer(found)

            def _answer(self, body: dict[str, Any]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args: object) -> None:
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        yield base
        httpd.shutdown()

    def _engine(self, base: str, key: str = "key") -> LensSearchEngine:
        return LensSearchEngine(
            key, upload_endpoint=f"{base}/image", search_endpoint=f"{base}/search"
        )

    def test_the_photo_is_uploaded_and_its_id_drives_the_search(self) -> None:
        """Uploaded, never linked: this tool has no business publishing your photos."""
        seen: dict[str, Any] = {}
        base = next(self._serve(TestSerpApiAdapter.RESPONSE, seen))

        engine = self._engine(base)
        [answer] = engine.search([image_bytes(1)])
        engine.close()

        assert seen["upload_type"].startswith("multipart/form-data")
        assert b"\xff\xd8\xff" in seen["uploaded"], "the JPEG itself went up"
        assert seen["upload_query"] == {"api_key": ["key"]}
        assert b'name="image"; filename="photo.jpg"' in seen["uploaded"]
        assert b"Content-Type: image/jpeg" in seen["uploaded"]
        assert seen["query"]["api_key"] == ["key"]
        assert seen["query"]["image_id"] == ["an-image-id"]
        assert seen["query"]["engine"] == ["google_lens"]
        assert [m.image_url for m in answer.matches] == [
            "https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=1193912"
        ]

    def test_an_error_in_the_body_is_raised_not_swallowed(self) -> None:
        seen: dict[str, Any] = {}
        base = next(self._serve({"error": "Google Lens hasn't returned any results"}, seen))

        engine = self._engine(base)
        with pytest.raises(RuntimeError, match="any results"):
            engine.search([image_bytes(1)])
        engine.close()

    def test_no_key_means_no_request(self) -> None:
        seen: dict[str, Any] = {}
        base = next(self._serve({}, seen))

        with pytest.raises(LensMissingApiKey):
            self._engine(base, key="").search([image_bytes(1)])

        assert seen == {}, "nothing was uploaded"


class TestLocalFiles:
    def test_profile_pictures_and_messages_are_skipped(self, tmp_path: Path) -> None:
        export = tmp_path / "export" / "media"
        for folder in ("posts", "profile", "messages"):
            (export / folder).mkdir(parents=True)
            (export / folder / "x.png").write_bytes(image_bytes(1))

        found = list(LocalPhotoSource(tmp_path / "export", tmp_path / "work").photos())

        assert [Path(p).parent.name for p in found] == ["posts"]

    def test_a_source_folder_named_like_a_skipped_one_is_still_read(self, tmp_path: Path) -> None:
        # Only folders *inside* the export are skipped; the path you point at is your choice.
        source = tmp_path / "profile"
        source.mkdir()
        (source / "x.png").write_bytes(image_bytes(1))

        assert len(list(LocalPhotoSource(source, tmp_path / "work").photos())) == 1

    def test_the_other_folder_is_your_own_photography(self, tmp_path: Path) -> None:
        # A real export puts the bulk of your pictures under media/other, not media/posts.
        export = tmp_path / "export" / "media"
        for folder in ("posts", "other"):
            (export / folder).mkdir(parents=True)
            (export / folder / "x.png").write_bytes(image_bytes(1))

        found = list(LocalPhotoSource(tmp_path / "export", tmp_path / "work").photos())

        assert sorted(Path(p).parent.name for p in found) == ["other", "posts"]

    def test_every_picture_it_passes_over_is_counted(self, tmp_path: Path) -> None:
        export = tmp_path / "export" / "media"
        for folder, count in (("posts", 2), ("profile", 3), ("messages", 1)):
            (export / folder).mkdir(parents=True)
            for n in range(count):
                (export / folder / f"{n}.png").write_bytes(image_bytes(n))
        (export / "posts" / "caption.txt").write_text("not a picture")
        source = LocalPhotoSource(tmp_path / "export", tmp_path / "work")

        handed_over = list(source.photos())

        assert len(handed_over) == source.taken == 2
        assert source.skipped == {"profile": 3, "messages": 1}

    def test_a_zip_export_is_unpacked_once(self, tmp_path: Path) -> None:
        archive = tmp_path / "export.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for name in ("a.png", "b.png"):
                zf.writestr(f"media/posts/{name}", image_bytes(1))
        source = LocalPhotoSource(archive, tmp_path / "work")

        assert len(list(source.photos())) == 2
        assert len(list(source.photos())) == 2, "a second pass must reuse the extraction"

    def test_references_are_absolute_and_loadable(self, tmp_path: Path) -> None:
        (tmp_path / "a.png").write_bytes(image_bytes(1))
        source = LocalPhotoSource(tmp_path, tmp_path)

        reference = next(iter(source.photos()))

        assert Path(reference).is_absolute()
        assert source.load(reference) == image_bytes(1)

    def test_files_that_are_not_images_are_ignored(self, tmp_path: Path) -> None:
        (tmp_path / "notes.txt").write_text("hello")
        (tmp_path / "a.png").write_bytes(image_bytes(1))

        assert len(list(LocalPhotoSource(tmp_path, tmp_path).photos())) == 1


class TestReportWriters:
    def _report(self, repository: SqliteRepository, album: DictPhotoSource) -> Report:
        engine = FakeSearchEngine(
            [
                [
                    Match(
                        MatchKind.FULL,
                        "https://good.example.com/i.jpg",
                        "https://good.example.com/p",
                        "Real",
                    )
                ]
            ]
        )
        fetcher = DictImageFetcher({"https://good.example.com/i.jpg": album.images["/album/a.png"]})
        service = ScanService(repository, repository, engine, album, fetcher, repository)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=2)
        return ReportService(repository, repository).build()

    def test_html_inlines_thumbnails_and_links_the_finding(
        self, repository: SqliteRepository, album: DictPhotoSource, tmp_path: Path
    ) -> None:
        out = tmp_path / "report.html"

        HtmlReportWriter(album).write(self._report(repository, album), out)

        page = out.read_text(encoding="utf-8")
        assert "https://good.example.com/p" in page
        assert "data:image/jpeg;base64," in page

    def test_html_folds_every_card_so_the_page_opens_as_an_index(
        self, repository: SqliteRepository, album: DictPhotoSource, tmp_path: Path
    ) -> None:
        """Ninety cards unfolded is the scroll this replaces."""
        out = tmp_path / "report.html"

        HtmlReportWriter(album).write(self._report(repository, album), out)

        page = out.read_text(encoding="utf-8")
        assert '<details class="card">' in page
        assert "open>" not in page, "nothing is unfolded for you"
        assert "<summary>" in page

    def test_html_survives_a_thumbnail_it_cannot_read(
        self, repository: SqliteRepository, album: DictPhotoSource, tmp_path: Path
    ) -> None:
        out = tmp_path / "report.html"

        HtmlReportWriter(FileImageLoader()).write(self._report(repository, album), out)

        assert 'img src=""' in out.read_text(encoding="utf-8")

    def test_html_keeps_what_could_not_be_checked_in_its_own_section(
        self, repository: SqliteRepository, album: DictPhotoSource, tmp_path: Path
    ) -> None:
        engine = FakeSearchEngine(
            [[Match(MatchKind.FULL, "https://tiktok.com/i.jpg", "https://tiktok.com/@a/video/1")]]
        )
        service = ScanService(repository, repository, engine, album, DictImageFetcher(), repository)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=1)
        out = tmp_path / "report.html"

        HtmlReportWriter(album).write(ReportService(repository, repository).build(), out)

        page = out.read_text(encoding="utf-8")
        assert "Found, but not verified" in page
        assert "tiktok.com/@a/video/1" in page
        assert "None of your photos turned up" in page, "a lead is not counted as a finding"

    def test_html_escapes_a_hostile_page_title(
        self, album: DictPhotoSource, tmp_path: Path
    ) -> None:
        from imgtrail.domain import Finding, Photo, Report, Summary

        photo = Photo(
            id=1, path="/album/a.png", fingerprint=Fingerprint("ff00ff00ff00ff00"), group_id=1
        )
        nasty = Match(
            MatchKind.FULL,
            "https://x.example.com/i.jpg",
            "https://x.example.com/p",
            "<script>alert(1)</script>",
            Verdict.CONFIRMED,
            1,
        )
        report = Report(Summary(1, 1, 1, {Verdict.CONFIRMED: 1}), (Finding(photo, 1, (nasty,)),))
        out = tmp_path / "report.html"

        HtmlReportWriter(album).write(report, out)

        assert "<script>alert(1)</script>" not in out.read_text(encoding="utf-8")
        assert "&lt;script&gt;" in out.read_text(encoding="utf-8")

    def test_an_empty_report_says_so(
        self, repository: SqliteRepository, album: DictPhotoSource, tmp_path: Path
    ) -> None:
        service = ScanService(
            repository, repository, FakeSearchEngine(), album, DictImageFetcher(), repository
        )
        service.index(album)
        out = tmp_path / "report.html"

        HtmlReportWriter(album).write(ReportService(repository, repository).build(), out)

        assert "None of your photos turned up" in out.read_text(encoding="utf-8")

    def test_json_is_machine_readable(
        self, repository: SqliteRepository, album: DictPhotoSource, tmp_path: Path
    ) -> None:

        out = tmp_path / "findings.json"
        JsonReportWriter().write(self._report(repository, album), out)

        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["summary"]["unique"] == 3
        assert payload["findings"][0]["matches"][0]["domain"] == "good.example.com"


class TestVisionOverHttp:
    """The request/response path against a real server speaking Vision's JSON."""

    @staticmethod
    def _serve(
        payloads: list[dict[str, Any]],
        recorder: list[dict[str, Any]],
        queries: list[dict[str, list[str]]] | None = None,
    ) -> Iterator[str]:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                recorder.append(json.loads(body))
                if queries is not None:
                    queries.append(parse_qs(urlsplit(self.path).query))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payloads.pop(0)).encode())

            def log_message(self, *args: object) -> None:
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{httpd.server_address[1]}/annotate"
        httpd.shutdown()

    def test_a_batch_becomes_one_request_per_sixteen_images(self) -> None:
        sent: list[dict[str, Any]] = []
        empty: dict[str, Any] = {"responses": [{"webDetection": {}} for _ in range(16)]}
        payloads = [empty, {"responses": [{"webDetection": {}}]}]
        endpoint = next(self._serve(payloads, sent))

        engine = VisionSearchEngine("key", endpoint=endpoint)
        results = engine.search([image_bytes(i % 5) for i in range(17)])
        engine.close()

        assert len(results) == 17
        assert len(sent) == 2, "17 images at a cap of 16 is two requests"
        assert len(sent[0]["requests"]) == 16

    def test_matches_come_back_in_the_order_asked(self) -> None:
        sent: list[dict[str, Any]] = []
        payload = {
            "responses": [
                {"webDetection": {"fullMatchingImages": [{"url": "https://one.example/a.jpg"}]}},
                {"webDetection": {"fullMatchingImages": [{"url": "https://two.example/b.jpg"}]}},
            ]
        }
        endpoint = next(self._serve([payload], sent))

        engine = VisionSearchEngine("key", endpoint=endpoint)
        results = engine.search([image_bytes(1), image_bytes(2)])
        engine.close()

        assert [a.matches[0].domain for a in results] == ["one.example", "two.example"]

    def test_the_answer_is_kept_verbatim_so_it_can_be_read_again(self) -> None:
        sent: list[dict[str, Any]] = []
        payload = {
            "responses": [
                {"webDetection": {"fullMatchingImages": [{"url": "https://one.example/a.jpg"}]}}
            ]
        }
        endpoint = next(self._serve([payload], sent))

        engine = VisionSearchEngine("key", endpoint=endpoint)
        [answer] = engine.search([image_bytes(1)])
        engine.close()

        assert engine.parse(answer.payload) == answer

    def test_an_api_error_is_raised_not_swallowed(self) -> None:
        sent: list[dict[str, Any]] = []
        payload = {"responses": [{"error": {"message": "API key not valid"}}]}
        endpoint = next(self._serve([payload], sent))

        engine = VisionSearchEngine("bad", endpoint=endpoint)
        with pytest.raises(RuntimeError, match="API key not valid"):
            engine.search([image_bytes(1)])
        engine.close()

    def test_the_request_carries_the_key_and_asks_for_web_detection(self) -> None:
        sent: list[dict[str, Any]] = []
        queries: list[dict[str, list[str]]] = []
        endpoint = next(self._serve([{"responses": [{"webDetection": {}}]}], sent, queries))

        engine = VisionSearchEngine("secret", endpoint=endpoint)
        engine.search([image_bytes(1)])
        engine.close()

        assert queries == [{"key": ["secret"]}]
        assert sent == [
            {
                "requests": [
                    {
                        "image": {"content": base64.b64encode(shrink(image_bytes(1))).decode()},
                        "features": [{"type": "WEB_DETECTION", "maxResults": 50}],
                    }
                ]
            }
        ]

    def test_a_response_with_nothing_in_it_yields_no_answers(self) -> None:
        endpoint = next(self._serve([{}], []))

        engine = VisionSearchEngine("key", endpoint=endpoint)

        assert engine.search([image_bytes(1)]) == []
        engine.close()

    def test_a_photo_the_engine_found_nothing_for_gets_an_empty_answer(self) -> None:
        endpoint = next(self._serve([{"responses": [{}]}], []))

        engine = VisionSearchEngine("key", endpoint=endpoint)
        [answer] = engine.search([image_bytes(1)])
        engine.close()

        assert (answer.matches, answer.payload) == ((), "{}")

    def test_an_error_with_no_message_still_says_it_is_the_api_that_failed(self) -> None:
        endpoint = next(self._serve([{"responses": [{"error": {}}]}], []))

        engine = VisionSearchEngine("key", endpoint=endpoint)
        with pytest.raises(RuntimeError, match=r"^Vision API error$"):
            engine.search([image_bytes(1)])
        engine.close()


class TestVisionDetails:
    def test_an_upload_is_a_jpeg_at_quality_88(self) -> None:
        source = image_bytes(1, size=(600, 600))
        expected = io.BytesIO()
        with Image.open(io.BytesIO(source)) as opened:
            opened.convert("RGB").save(expected, format="JPEG", quality=88)

        assert shrink(source) == expected.getvalue()

    def test_a_picture_with_transparency_can_still_be_uploaded(self) -> None:
        assert shrink(rgba_png()).startswith(b"\xff\xd8")

    def test_a_picture_as_wide_as_the_limit_keeps_its_size(self) -> None:
        with Image.open(io.BytesIO(shrink(image_bytes(1, size=(1280, 900))))) as shrunk:
            assert shrunk.size == (1280, 900)

    def test_an_image_nobody_can_request_is_not_a_match(self) -> None:
        web = {
            "pagesWithMatchingImages": [
                {"url": "https://p.example/x", "fullMatchingImages": [{"url": "x-raw-image:///a"}]}
            ],
            "fullMatchingImages": [{"url": "x-raw-image:///b"}],
            "partialMatchingImages": [{"url": "x-raw-image:///c"}],
        }

        assert parse_web_detection(web) == []

    def test_the_same_image_named_twice_under_one_page_is_one_match(self) -> None:
        twice = {"url": "https://cdn.example/a.jpg"}
        web = {
            "pagesWithMatchingImages": [
                {"url": "https://p.example/x", "fullMatchingImages": [twice, twice]}
            ],
            "fullMatchingImages": [twice, twice],
        }

        assert [(m.page_url, m.image_url) for m in parse_web_detection(web)] == [
            ("https://p.example/x", "https://cdn.example/a.jpg"),
            (None, "https://cdn.example/a.jpg"),
        ]

    def test_hosted_copies_with_no_page_keep_the_kind_they_were_listed_under(self) -> None:
        web = {
            "fullMatchingImages": [{"url": "https://cdn.example/full.jpg"}],
            "partialMatchingImages": [{"url": "https://cdn.example/part.jpg"}],
        }

        assert [(m.kind, m.page_url) for m in parse_web_detection(web)] == [
            (MatchKind.FULL, None),
            (MatchKind.PARTIAL, None),
        ]

    def test_an_answer_that_says_nothing_explains_nothing(self) -> None:
        told = explain("{}")

        assert (told.matches, told.unnamed_pages, told.similar, told.guess) == ((), (), (), None)

    def test_the_first_best_guess_is_the_one_reported(self) -> None:
        labels = {"bestGuessLabels": [{"label": "castle"}, {"label": "ruin"}]}

        assert explain(json.dumps(labels)).guess == "castle"

    def test_the_default_timeout_is_a_minute(self) -> None:
        assert VisionSearchEngine()._client.timeout == httpx.Timeout(60.0)
        assert VisionSearchEngine(timeout=5)._client.timeout == httpx.Timeout(5)

    def test_prices_are_those_of_the_google_tier(self) -> None:
        engine = VisionSearchEngine()

        assert engine.estimated_cost(2000) == 3.5
        assert engine.estimated_cost(1001) == 0.0
        assert engine.estimated_cost(500, already_used=1002) == 1.76


class TestSerpApiDetails:
    @staticmethod
    def _encoded(source: bytes, side: int) -> bytes:
        buffer = io.BytesIO()
        with Image.open(io.BytesIO(source)) as opened:
            small = opened.convert("RGB")
            small.thumbnail((side, side))
            small.save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()

    def test_the_first_size_that_fits_is_used_at_quality_85(self) -> None:
        source = image_bytes(1, size=(2000, 2000))

        assert lens_shrink(source, limit=10**9) == self._encoded(source, 1024)

    @pytest.mark.parametrize("side", [1024, 800, 640, 480])
    def test_a_photo_is_shrunk_just_enough_to_fit(self, side: int) -> None:
        source = image_bytes(1, size=(2000, 2000))
        limit = len(self._encoded(source, side))

        with Image.open(io.BytesIO(lens_shrink(source, limit=limit))) as shrunk:
            assert max(shrunk.size) == side

    def test_a_photo_that_never_fits_ends_up_at_the_smallest_size(self) -> None:
        source = image_bytes(1, size=(2000, 2000))

        with Image.open(io.BytesIO(lens_shrink(source, limit=1))) as shrunk:
            assert max(shrunk.size) == 480

    def test_a_picture_with_transparency_can_still_be_uploaded(self) -> None:
        assert lens_shrink(rgba_png()).startswith(b"\xff\xd8")

    def test_an_answer_with_no_visual_matches_has_none(self) -> None:
        assert parse_visual_matches({}) == []

    def test_a_match_nobody_can_request_does_not_hide_the_ones_after_it(self) -> None:
        body = {
            "visual_matches": [
                {"link": "https://p/1", "image": "x-raw-image:///a"},
                {"link": "https://p/2", "image": "https://cdn.example/2.jpg", "title": "Two"},
            ]
        }

        assert parse_visual_matches(body) == [
            Match(MatchKind.PARTIAL, "https://cdn.example/2.jpg", "https://p/2", "Two")
        ]

    def test_the_same_page_and_image_named_twice_is_one_match(self) -> None:
        entry = {"link": "https://p/1", "image": "https://cdn.example/1.jpg", "title": "One"}
        body = {"visual_matches": [entry, entry, {**entry, "link": "https://p/other"}, entry]}

        assert [m.page_url for m in parse_visual_matches(body)] == [
            "https://p/1",
            "https://p/other",
        ]

    def test_a_match_keeps_its_title(self) -> None:
        body = {"visual_matches": [{"link": "https://p/1", "image": "https://c/1.jpg"}]}

        assert parse_visual_matches(body)[0].title is None
        body["visual_matches"][0]["title"] = "One"
        assert parse_visual_matches(body)[0].title == "One"

    def test_an_engine_built_with_no_key_refuses_to_search(self) -> None:
        with pytest.raises(LensMissingApiKey):
            LensSearchEngine().search([image_bytes(1)])

    def test_the_default_timeout_is_ninety_seconds(self) -> None:
        assert LensSearchEngine()._client.timeout == httpx.Timeout(90.0)
        assert LensSearchEngine(timeout=5)._client.timeout == httpx.Timeout(5)

    def test_prices_are_those_of_the_serpapi_plan(self) -> None:
        engine = LensSearchEngine()

        assert engine.estimated_cost(1250) == 15.0
        assert engine.estimated_cost(251) == 0.01
        assert engine.estimated_cost(1, already_used=250) == 0.01


class TestPricing:
    @pytest.mark.parametrize(
        ("units", "used", "free", "price", "expected"),
        [
            (100, 0, 250, 15.0, 0.0),
            (250, 0, 250, 15.0, 0.0),
            (251, 0, 250, 15.0, 0.01),
            (250, 1, 250, 15.0, 0.01),
            (252, 0, 250, 15.0, 0.03),
            (10, 250, 250, 15.0, 0.15),
            (1000, 250, 250, 15.0, 15.0),
            (1, 0, 0, 3.5, 0.0),
            (3, 0, 0, 3.5, 0.01),
            (1000, 0, 0, 3.5, 3.5),
        ],
    )
    def test_only_what_exceeds_the_free_tier_is_billed(
        self, units: int, used: int, free: int, price: float, expected: float
    ) -> None:
        assert estimated_cost(units, used, free, price) == expected

    def test_the_price_is_rounded_to_cents(self) -> None:
        assert estimated_cost(7, 0, 0, 3.5) == 0.02
        assert str(estimated_cost(7, 0, 0, 3.5)) == "0.02"


@pytest.fixture
def echo_server(tmp_path: Path) -> Iterator[tuple[Path, str, dict[str, str]]]:
    """Serves a folder, redirects `/redirect` to `/photo.png`, and remembers who asked."""
    root = tmp_path / "echo"
    root.mkdir()
    asked: dict[str, str] = {}

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a: object, **kw: object) -> None:
            super().__init__(*a, directory=str(root), **kw)  # type: ignore[arg-type]

        def do_GET(self) -> None:
            asked["agent"] = self.headers.get("User-Agent", "")
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/photo.png")
                self.end_headers()
            elif self.path == "/untyped":
                body = (root / "photo.png").read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                super().do_GET()

        def log_message(self, *a: object) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}", asked
    httpd.shutdown()


class TestHttpFetcherDetails:
    def test_it_introduces_itself_and_follows_a_redirect(
        self, echo_server: tuple[Path, str, dict[str, str]]
    ) -> None:
        root, base, asked = echo_server
        (root / "photo.png").write_bytes(image_bytes(1))

        with HttpImageFetcher() as fetcher:
            assert fetcher.fetch(f"{base}/redirect") == image_bytes(1)

        assert asked["agent"] == USER_AGENT

    def test_an_answer_that_does_not_say_what_it_is_is_not_an_image(
        self, echo_server: tuple[Path, str, dict[str, str]]
    ) -> None:
        root, base, _ = echo_server
        (root / "photo.png").write_bytes(image_bytes(1))

        with HttpImageFetcher() as fetcher:
            assert fetcher.fetch(f"{base}/untyped") is None

    def test_a_picture_exactly_at_the_size_limit_is_still_taken(
        self, echo_server: tuple[Path, str, dict[str, str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, base, _ = echo_server
        monkeypatch.setattr(http_fetcher, "MAX_BYTES", 64)
        (root / "exact.png").write_bytes(b"x" * 64)
        (root / "over.png").write_bytes(b"x" * 65)

        with HttpImageFetcher() as fetcher:
            assert fetcher.fetch(f"{base}/exact.png") == b"x" * 64
            assert fetcher.fetch(f"{base}/over.png") is None

    def test_a_host_with_no_crawler_entry_is_asked_as_everyone_is(
        self, echo_server: tuple[Path, str, dict[str, str]]
    ) -> None:
        root, base, asked = echo_server
        (root / "photo.png").write_bytes(image_bytes(1))

        with HttpImageFetcher(crawler_hosts={"elsewhere.example": "crawler/1"}) as fetcher:
            fetcher.fetch(f"{base}/photo.png")

        assert asked["agent"] == USER_AGENT

    def test_the_timeout_is_twenty_seconds_unless_told_otherwise(self) -> None:
        assert HttpImageFetcher()._client.timeout == httpx.Timeout(20.0)
        assert HttpImageFetcher(timeout=3)._client.timeout == httpx.Timeout(3)


class TestLocalFilesDetails:
    def test_nothing_has_been_taken_before_the_first_pass(self, tmp_path: Path) -> None:
        assert LocalPhotoSource(tmp_path, tmp_path).taken == 0

    def test_a_zip_is_unpacked_into_the_workspace(self, tmp_path: Path) -> None:
        archive = tmp_path / "export.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("media/posts/a.png", image_bytes(1))

        list(LocalPhotoSource(archive, tmp_path / "work").photos())

        assert (tmp_path / "work" / "extracted" / "media" / "posts" / "a.png").exists()

    def test_a_folder_that_happens_to_be_named_like_a_zip_is_read_as_a_folder(
        self, tmp_path: Path
    ) -> None:
        folder = tmp_path / "photos.zip"
        folder.mkdir()
        (folder / "a.png").write_bytes(image_bytes(1))

        assert len(list(LocalPhotoSource(folder, tmp_path / "work").photos())) == 1

    def test_a_single_file_that_is_not_a_zip_is_not_unpacked(self, tmp_path: Path) -> None:
        single = tmp_path / "a.png"
        single.write_bytes(image_bytes(1))

        assert list(LocalPhotoSource(single, tmp_path / "work").photos()) == []
        assert not (tmp_path / "work").exists()


class TestSqliteDetails:
    @staticmethod
    def _store(repository: SqliteRepository, *paths: str) -> None:
        for path in paths:
            repository.add(Photo(path=path, fingerprint=Fingerprint("ff00ff00ff00ff00")))
        repository.assign_groups({i: i for i, _ in repository.fingerprints()})

    @staticmethod
    def _found_on_the_first(repository: SqliteRepository) -> None:
        repository.add_all(1, [Match(MatchKind.FULL, "https://ex.com/i.jpg", "https://ex.com/p")])
        [(pending, _)] = repository.awaiting_verdict()
        repository.record(pending.judged(0))

    def test_a_match_reads_back_exactly_as_it_was_judged(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png")
        found = Match(MatchKind.PARTIAL, "https://ex.com/i.jpg", "https://ex.com/p", "A title")
        repository.add_all(1, [found])
        [(pending, _)] = repository.awaiting_verdict()
        repository.record(pending.judged(11))

        assert repository.matches_for(1) == [
            Match(
                MatchKind.PARTIAL,
                "https://ex.com/i.jpg",
                "https://ex.com/p",
                "A title",
                Verdict.LIKELY,
                11,
                id=1,
            )
        ]

    def test_a_candidate_that_would_not_come_down_is_a_lead_with_its_title(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png")
        repository.add_all(1, [Match(MatchKind.FULL, "https://ex.com/i.jpg", None, "Titled")])
        [(pending, _)] = repository.awaiting_verdict()
        repository.record(pending.unreachable())

        assert repository.leads() == [(1, Lead("https://ex.com/i.jpg", "Titled"))]

    def test_the_folder_of_a_new_database_is_created_with_its_parents(self, tmp_path: Path) -> None:
        with SqliteRepository(tmp_path / "one" / "two" / "imgtrail.db") as created:
            assert created.counts().photos == 0

        assert (tmp_path / "one" / "two" / "imgtrail.db").exists()

    def test_the_connection_can_be_used_from_another_thread(
        self, repository: SqliteRepository
    ) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(repository.counts).result().photos == 0

    def test_a_table_already_keyed_by_photo_and_engine_is_left_alone(self, tmp_path: Path) -> None:
        database = tmp_path / "current.db"
        SqliteRepository(database).close()
        current = sqlite3.connect(database)
        current.execute("ALTER TABLE searches ADD COLUMN note TEXT")
        current.execute("ALTER TABLE responses ADD COLUMN note TEXT")
        current.commit()
        current.close()

        SqliteRepository(database).close()

        check = sqlite3.connect(database)
        for table in ("searches", "responses"):
            assert "note" in [row[1] for row in check.execute(f"PRAGMA table_info({table})")]
        check.close()

    def test_both_tables_are_migrated_even_when_the_first_is_already_current(
        self, tmp_path: Path
    ) -> None:
        database = tmp_path / "half.db"
        SqliteRepository(database).close()
        half = sqlite3.connect(database)
        half.executescript(
            """DROP TABLE responses;
               CREATE TABLE responses (group_id INTEGER PRIMARY KEY, engine TEXT NOT NULL,
                                       payload TEXT NOT NULL);"""
        )
        half.commit()
        half.close()

        with SqliteRepository(database) as migrated:
            migrated.save(1, "google-vision", "a")
            migrated.save(1, "google-lens", "b")

            assert len(migrated.answers_for(1)) == 2

    def test_representatives_cover_every_group_unless_asked_for_the_blank_ones(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png", "/b.png")
        self._found_on_the_first(repository)

        assert [p.id for p in repository.representatives()] == [1, 2]
        assert [p.id for p in repository.representatives(only_blank=True)] == [2]

    def test_representatives_can_be_kept_to_one_folder(self, repository: SqliteRepository) -> None:
        self._store(repository, "/a.png", "/b.png")

        assert [p.path for p in repository.representatives(under="/b")] == ["/b.png"]

    def test_a_representative_is_its_own_group(self, repository: SqliteRepository) -> None:
        self._store(repository, "/a.png", "/b.png")

        assert [(p.id, p.group_id) for p in repository.representatives()] == [(1, 1), (2, 2)]

    def test_awaiting_search_defaults_to_every_group_nobody_searched(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png", "/b.png")
        self._found_on_the_first(repository)

        assert [p.id for p in repository.representatives_awaiting_search()] == [1, 2]

    def test_awaiting_search_without_an_engine_leaves_out_what_any_engine_searched(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png", "/b.png")
        repository.mark_searched(1, "google-vision")

        assert [p.id for p in repository.representatives_awaiting_search()] == [2]
        assert [p.id for p in repository.representatives_awaiting_search(engine="other")] == [1, 2]

    def test_awaiting_search_honours_the_blank_filter_with_and_without_an_engine(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png", "/b.png")
        self._found_on_the_first(repository)

        assert [p.id for p in repository.representatives_awaiting_search(only_blank=True)] == [2]
        found = repository.representatives_awaiting_search(engine="other", only_blank=True)
        assert [p.id for p in found] == [2]

    def test_awaiting_search_can_be_kept_to_one_folder(self, repository: SqliteRepository) -> None:
        self._store(repository, "/a.png", "/b.png")

        assert [p.id for p in repository.representatives_awaiting_search(under="/b")] == [2]

    def test_a_fragment_finds_photos_with_their_group(self, repository: SqliteRepository) -> None:
        self._store(repository, "/a.png")
        repository.add(Photo(path="/b.png", fingerprint=Fingerprint("ff00ff00ff00ff00")))
        repository.assign_groups({1: 1, 2: 1})

        assert [(p.id, p.path, p.group_id) for p in repository.matching("b.png")] == [
            (2, "/b.png", 1)
        ]

    def test_the_summary_of_counts_carries_no_tally_of_its_own(
        self, repository: SqliteRepository
    ) -> None:
        assert repository.counts().tally == {}

    def test_several_photos_are_fetched_by_id_with_their_group(
        self, repository: SqliteRepository
    ) -> None:
        self._store(repository, "/a.png")
        repository.add(Photo(path="/b.png", fingerprint=Fingerprint("ff00ff00ff00ff00")))
        repository.assign_groups({1: 1, 2: 1})

        found = repository.by_ids([1, 2])

        assert {i: (p.id, p.path, p.group_id) for i, p in found.items()} == {
            1: (1, "/a.png", 1),
            2: (2, "/b.png", 1),
        }
        assert repository.by_ids([]) == {}
