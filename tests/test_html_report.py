"""What the report says, word for word: it is the one thing the user reads."""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from typing import cast

from PIL import Image

from imgtrail.adapters.html_report import HtmlReportWriter, JsonReportWriter
from imgtrail.domain import (
    Finding,
    Fingerprint,
    Lead,
    Match,
    MatchKind,
    Photo,
    Report,
    Summary,
    Unverified,
    Verdict,
)

from .conftest import DictPhotoSource, image_bytes

THUMBNAIL = 'src="data:image/jpeg;base64,[^"]*"'


def photo(path: str, number: int) -> Photo:
    return Photo(path=path, fingerprint=Fingerprint("ff00ff00ff00ff00"), id=number, group_id=number)


def written_page(report: Report, tmp_path: Path, loader: DictPhotoSource) -> str:
    out = tmp_path / "report.html"
    HtmlReportWriter(loader).write(report, out)
    return re.sub(THUMBNAIL, 'src="T"', out.read_text(encoding="utf-8"))


class Destination:
    """A path that remembers how it was written to."""

    def __init__(self) -> None:
        self.text = ""
        self.encoding: str | None = None

    def write_text(self, data: str, encoding: str | None = None) -> None:
        self.text, self.encoding = data, encoding


LOADER = DictPhotoSource({"/album/a.png": image_bytes(1), "/album/b.png": image_bytes(2)})

BUSY = Finding(
    photo=photo("/album/a.png", 1),
    copies=3,
    matches=(
        Match(
            MatchKind.FULL,
            "https://cdn.example.net/a.jpg",
            "https://www.blog.example.com/post",
            "Used it <b>",
            Verdict.CONFIRMED,
            2,
        ),
        Match(
            MatchKind.PARTIAL,
            "http://cdn.example.net/x.jpg",
            None,
            None,
            Verdict.LIKELY,
            12,
        ),
        Match(
            MatchKind.PARTIAL,
            "https://blog.example.com/y.jpg",
            None,
            "Café",
            Verdict.LIKELY,
            None,
        ),
    ),
)
QUIET = Finding(
    photo=photo("/album/b.png", 2),
    copies=1,
    matches=(Match(MatchKind.FULL, "http:///no-host.jpg", None, None, Verdict.CONFIRMED, 0),),
)
LEADS = Unverified(
    photo=photo("/album/a.png", 1),
    leads=(
        Lead("https://tiktok.com/@a/video/1", "A video"),
        Lead("http://www.tiktok.com/@b", None),
        Lead("https://other.example.org/p", None),
    ),
)
BLIND = Unverified(photo=photo("/album/b.png", 2), leads=(Lead("http:///page", None),))
FULL = Report(
    summary=Summary(11, 7, 5, {Verdict.CONFIRMED: 3, Verdict.LIKELY: 2, Verdict.REJECTED: 13}),
    findings=(BUSY, QUIET),
    unverified=(LEADS, BLIND),
)


class TestHtml:
    def test_the_page_opens_with_a_title_and_the_numbers_that_matter(self, tmp_path: Path) -> None:
        page = written_page(FULL, tmp_path, LOADER)

        assert page.startswith(
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>imgtrail</title><style>"
        )
        assert page.endswith("</div></body></html>")
        assert (
            '</style></head><body><div class="wrap">'
            "<h1>Where did your photos end up?</h1>"
            '<p class="sub">Verified matches outside Instagram.</p>'
            '<div class="stats">'
            '<div class="stat"><b>11</b><span>Photos</span></div>'
            '<div class="stat"><b>7</b><span>Unique</span></div>'
            '<div class="stat"><b>5</b><span>Searched</span></div>'
            '<div class="stat"><b>3</b><span>Confirmed</span></div>'
            '<div class="stat"><b>2</b><span>Likely</span></div>'
            '<div class="stat"><b>4</b><span>Unverified</span></div>'
            '<div class="stat"><b>13</b><span>Discarded</span></div>'
            "</div>"
        ) in page

    def test_every_finding_is_a_folded_card_with_its_matches(self, tmp_path: Path) -> None:
        page = written_page(FULL, tmp_path, LOADER)

        assert (
            '<details class="card"><summary><img src="T" alt="">'
            '<span><span class="name">a.png</span><br>'
            '<span class="meta">3 matches &middot; 3 copies in your profile &middot; '
            "blog.example.com +1 more</span></span></summary><ul>"
            '<li><span class="badge ok">confirmed</span>'
            '<span class="dom">blog.example.com</span>'
            '<a href="https://www.blog.example.com/post" target="_blank" rel="noreferrer">'
            'Used it &lt;b&gt;</a><span class="meta">&#916;2</span></li>'
            '<li><span class="badge warn">likely</span>'
            '<span class="dom">cdn.example.net</span>'
            '<a href="http://cdn.example.net/x.jpg" target="_blank" rel="noreferrer">'
            'cdn.example.net/x.jpg</a><span class="meta">&#916;12</span></li>'
            '<li><span class="badge warn">likely</span>'
            '<span class="dom">blog.example.com</span>'
            '<a href="https://blog.example.com/y.jpg" target="_blank" rel="noreferrer">'
            "Café</a></li></ul></details>"
        ) in page

    def test_a_photo_with_no_copies_and_no_host_is_still_a_card(self, tmp_path: Path) -> None:
        page = written_page(FULL, tmp_path, LOADER)

        assert (
            '<details class="card"><summary><img src="T" alt="">'
            '<span><span class="name">b.png</span><br>'
            '<span class="meta">1 matches &middot; </span></span></summary><ul>'
            '<li><span class="badge ok">confirmed</span><span class="dom"></span>'
            '<a href="http:///no-host.jpg" target="_blank" rel="noreferrer">'
            '/no-host.jpg</a><span class="meta">&#916;0</span></li></ul></details>'
        ) in page

    def test_cards_follow_one_another_with_nothing_between_them(self, tmp_path: Path) -> None:
        page = written_page(FULL, tmp_path, LOADER)

        assert (
            "Café</a></li></ul></details>"
            '<details class="card"><summary><img src="T" alt="">'
            '<span><span class="name">b.png</span>'
        ) in page

    def test_a_photo_with_two_copies_says_so(self, tmp_path: Path) -> None:
        twice = Finding(BUSY.photo, 2, BUSY.matches[:1])

        page = written_page(Report(Summary(1, 1, 1, {}), (twice,)), tmp_path, LOADER)

        assert "1 matches &middot; 2 copies in your profile &middot; blog.example.com<" in page

    def test_what_could_not_be_checked_has_its_own_section(self, tmp_path: Path) -> None:
        page = written_page(FULL, tmp_path, LOADER)

        assert (
            '<h2 class="section">Found, but not verified</h2>'
            '<p class="sub">The search named an image on these pages and the site would '
            "not serve it, so nothing could be compared. Places to look with your own "
            "eyes — not findings.</p>"
            '<details class="card"><summary><img src="T" alt="">'
            '<span><span class="name">a.png</span><br>'
            '<span class="meta">3 unchecked &middot; tiktok.com +1 more</span></span>'
            "</summary><ul>"
            '<li><span class="badge lead">unreachable</span>'
            '<span class="dom">tiktok.com</span>'
            '<a href="https://tiktok.com/@a/video/1" target="_blank" rel="noreferrer">'
            "A video</a></li>"
            '<li><span class="badge lead">unreachable</span>'
            '<span class="dom">tiktok.com</span>'
            '<a href="http://www.tiktok.com/@b" target="_blank" rel="noreferrer">'
            "www.tiktok.com/@b</a></li>"
            '<li><span class="badge lead">unreachable</span>'
            '<span class="dom">other.example.org</span>'
            '<a href="https://other.example.org/p" target="_blank" rel="noreferrer">'
            "other.example.org/p</a></li></ul></details>"
            '<details class="card"><summary><img src="T" alt="">'
            '<span><span class="name">b.png</span><br>'
            '<span class="meta">1 unchecked &middot; </span></span></summary><ul>'
            '<li><span class="badge lead">unreachable</span><span class="dom"></span>'
            '<a href="http:///page" target="_blank" rel="noreferrer">'
            "/page</a></li></ul></details></div></body></html>"
        ) in page

    def test_an_empty_report_says_so_and_has_no_section_for_leads(self, tmp_path: Path) -> None:
        page = written_page(Report(Summary(0, 0, 0, {}), ()), tmp_path, LOADER)

        assert (
            '<div class="stats">'
            '<div class="stat"><b>0</b><span>Photos</span></div>'
            '<div class="stat"><b>0</b><span>Unique</span></div>'
            '<div class="stat"><b>0</b><span>Searched</span></div>'
            '<div class="stat"><b>0</b><span>Confirmed</span></div>'
            '<div class="stat"><b>0</b><span>Likely</span></div>'
            '<div class="stat"><b>0</b><span>Unverified</span></div>'
            '<div class="stat"><b>0</b><span>Discarded</span></div>'
            "</div>"
            '<div class="empty">None of your photos turned up on another site.</div>'
            "</div></body></html>"
        ) in page

    def test_the_page_is_written_as_utf_8_whatever_the_platform_prefers(self) -> None:
        destination = Destination()

        HtmlReportWriter(LOADER).write(FULL, cast(Path, destination))

        assert destination.encoding == "utf-8"
        assert "Café" in destination.text

    def test_a_thumbnail_is_a_small_jpeg_of_the_photo(self, tmp_path: Path) -> None:
        out = tmp_path / "report.html"
        HtmlReportWriter(LOADER, thumbnail_px=50).write(FULL, out)

        match = re.search(r'src="(data:image/jpeg;base64,)([^"]*)"', out.read_text("utf-8"))

        assert match
        thumb = base64.b64decode(match.group(2))
        expected = io.BytesIO()
        with Image.open(io.BytesIO(image_bytes(1))) as original:
            small = original.convert("RGB")
            small.thumbnail((50, 50))
            small.save(expected, format="JPEG", quality=80, optimize=True)
        assert thumb == expected.getvalue()

    def test_a_photo_with_transparency_still_gets_a_thumbnail(self, tmp_path: Path) -> None:
        buffer = io.BytesIO()
        Image.new("RGBA", (40, 40), (10, 200, 30, 128)).save(buffer, format="PNG")
        loader = DictPhotoSource({"/album/a.png": buffer.getvalue()})
        report = Report(Summary(1, 1, 1, {}), (Finding(BUSY.photo, 1, BUSY.matches[:1]),))

        out = tmp_path / "report.html"
        HtmlReportWriter(loader).write(report, out)

        assert 'img src="data:image/jpeg;base64,' in out.read_text(encoding="utf-8")


class TestJson:
    def test_it_carries_every_field_a_script_could_want(self, tmp_path: Path) -> None:
        out = tmp_path / "findings.json"

        JsonReportWriter().write(FULL, out)

        assert json.loads(out.read_text(encoding="utf-8")) == {
            "summary": {
                "photos": 11,
                "unique": 7,
                "searched": 5,
                "tally": {"confirmed": 3, "likely": 2, "rejected": 13},
            },
            "unverified": [
                {
                    "photo": "/album/a.png",
                    "leads": [
                        {
                            "page_url": "https://tiktok.com/@a/video/1",
                            "title": "A video",
                            "domain": "tiktok.com",
                        },
                        {
                            "page_url": "http://www.tiktok.com/@b",
                            "title": None,
                            "domain": "tiktok.com",
                        },
                        {
                            "page_url": "https://other.example.org/p",
                            "title": None,
                            "domain": "other.example.org",
                        },
                    ],
                },
                {
                    "photo": "/album/b.png",
                    "leads": [{"page_url": "http:///page", "title": None, "domain": None}],
                },
            ],
            "findings": [
                {
                    "photo": "/album/a.png",
                    "copies": 3,
                    "matches": [
                        {
                            "kind": "full",
                            "image_url": "https://cdn.example.net/a.jpg",
                            "page_url": "https://www.blog.example.com/post",
                            "title": "Used it <b>",
                            "verdict": "confirmed",
                            "distance": 2,
                            "id": None,
                            "domain": "blog.example.com",
                        },
                        {
                            "kind": "partial",
                            "image_url": "http://cdn.example.net/x.jpg",
                            "page_url": None,
                            "title": None,
                            "verdict": "likely",
                            "distance": 12,
                            "id": None,
                            "domain": "cdn.example.net",
                        },
                        {
                            "kind": "partial",
                            "image_url": "https://blog.example.com/y.jpg",
                            "page_url": None,
                            "title": "Café",
                            "verdict": "likely",
                            "distance": None,
                            "id": None,
                            "domain": "blog.example.com",
                        },
                    ],
                },
                {
                    "photo": "/album/b.png",
                    "copies": 1,
                    "matches": [
                        {
                            "kind": "full",
                            "image_url": "http:///no-host.jpg",
                            "page_url": None,
                            "title": None,
                            "verdict": "confirmed",
                            "distance": 0,
                            "id": None,
                            "domain": None,
                        }
                    ],
                },
            ],
        }

    def test_it_is_indented_by_two_and_keeps_accents_readable(self) -> None:
        destination = Destination()

        JsonReportWriter().write(
            Report(Summary(1, 1, 1, {}), (Finding(BUSY.photo, 1, BUSY.matches[2:]),)),
            cast(Path, destination),
        )

        assert destination.encoding == "utf-8"
        assert '\n  "summary": {\n    "photos": 1,' in destination.text
        assert '"title": "Café"' in destination.text
