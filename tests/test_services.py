"""The use cases, driven through their ports with in-memory doubles."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence

import pytest

from imgtrail.adapters.sqlite_repository import SqliteRepository
from imgtrail.domain import Match, MatchKind, Photo, SearchAnswer, Verdict
from imgtrail.services import ReportService, ScanPlan, ScanService

from .conftest import (
    DictImageFetcher,
    DictPhotoSource,
    FakeSearchEngine,
    flat_bytes,
    image_bytes,
)


def build(
    repository: SqliteRepository,
    album: DictPhotoSource,
    engine: FakeSearchEngine | None = None,
    fetcher: DictImageFetcher | None = None,
) -> tuple[ScanService, FakeSearchEngine, DictImageFetcher]:
    engine = engine or FakeSearchEngine()
    fetcher = fetcher or DictImageFetcher()
    service = ScanService(repository, repository, engine, album, fetcher, repository)
    return service, engine, fetcher


class PricedEngine(FakeSearchEngine):
    """Charges ten per photo plus one per search already made, so both inputs show."""

    def estimated_cost(self, units: int, already_used: int = 0) -> float:
        return float(units * 10 + already_used)


class ShortChangingEngine(FakeSearchEngine):
    """Answers one photo fewer than it was asked about."""

    def search(self, images: Sequence[bytes]) -> list[SearchAnswer]:
        return super().search(images)[:-1]


class SlowFetcher(DictImageFetcher):
    """Keeps every download busy long enough for the ones running side by side to be counted."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._running = 0
        self.most_at_once = 0

    def fetch(self, url: str) -> bytes | None:
        with self._lock:
            self._running += 1
            self.most_at_once = max(self.most_at_once, self._running)
        time.sleep(0.1)
        with self._lock:
            self._running -= 1
        return None


class SizelessRepository(SqliteRepository):
    """A repository whose group sizes are unknown."""

    def group_sizes(self) -> dict[int, int]:
        return {}


class PhotolessRepository(SqliteRepository):
    """A repository that cannot find the photos its matches point at."""

    def by_ids(self, ids: Sequence[int]) -> dict[int, Photo]:
        return {}


def blog(
    url: str = "https://blog.example.com/post",
    image: str = "https://blog.example.com/i.jpg",
) -> Match:
    return Match(MatchKind.FULL, page_url=url, image_url=image, title="A post")


class TestIndexing:
    def test_reposts_collapse_so_they_are_never_searched_twice(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)

        result = service.index(album)

        assert (result.total, result.unique, result.duplicates_saved) == (4, 3, 1)

    def test_indexing_twice_adds_nothing(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)

        again = service.index(album)

        assert again.added == 0 and again.total == 4

    def test_an_unreadable_file_is_counted_and_skipped(self, repository: SqliteRepository) -> None:
        broken = DictPhotoSource(
            {"/album/ok.png": image_bytes(1), "/album/bad.png": b"not an image"}
        )
        service, _, _ = build(repository, broken)

        result = service.index(broken)

        assert result.unreadable == 1 and result.total == 1

    def test_a_known_photo_does_not_stop_the_new_ones_behind_it(
        self, repository: SqliteRepository
    ) -> None:
        first = DictPhotoSource({"/a.png": image_bytes(1), "/b.png": image_bytes(2)})
        later = DictPhotoSource({**first.images, "/c.png": image_bytes(3)})
        service, _, _ = build(repository, later)
        service.index(first)

        result = service.index(later)

        assert (result.added, result.total) == (1, 3)

    def test_every_new_photo_is_counted(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)

        assert service.index(album).added == 4

    def test_every_unreadable_file_is_counted(self, repository: SqliteRepository) -> None:
        broken = DictPhotoSource(
            {
                "/album/ok.png": image_bytes(1),
                "/album/bad1.png": b"not an image",
                "/album/bad2.png": b"nor this",
                "/album/bad3.png": b"",
            }
        )
        service, _, _ = build(repository, broken)

        assert service.index(broken).unreadable == 3

    def test_the_threshold_is_honoured(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)

        assert service.index(album, threshold=0).unique == 4


class TestPlanning:
    def test_a_plan_covers_every_unique_photo(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)

        assert len(service.plan()) == 3

    def test_a_limit_caps_the_plan(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)

        assert len(service.plan(limit=2)) == 2

    def test_a_flat_frame_is_never_worth_searching(self, repository: SqliteRepository) -> None:
        """It matches every other flat frame online, so the money buys 118 false positives."""
        album = DictPhotoSource({"/album/black.png": flat_bytes(), "/album/b.png": image_bytes(9)})
        service, _, _ = build(repository, album)
        service.index(album)

        plan = service.plan()

        assert [p.path for p in plan.pending] == ["/album/b.png"]
        assert plan.flat == 1

    def test_a_plan_stays_inside_the_source_it_was_pointed_at(
        self, repository: SqliteRepository
    ) -> None:
        """Pointing at seven photos must not plan a search over the whole database."""
        both = DictPhotoSource({"/album/a.png": image_bytes(1), "/other/x.png": image_bytes(42)})
        service, _, _ = build(repository, both)
        service.index(both)

        assert [p.path for p in service.plan(under="/other/").pending] == ["/other/x.png"]
        assert len(service.plan()) == 2, "unscoped, it still covers everything"

    def test_only_blank_leaves_out_the_photos_already_found_somewhere(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        """A second engine costs four times the first; blanks are where it can pay."""
        engine = FakeSearchEngine([[blog()]])
        fetcher = DictImageFetcher({"https://blog.example.com/i.jpg": album.images["/album/a.png"]})
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=1)
        assert repository.tally().get(Verdict.CONFIRMED) == 1

        blank = service.plan(again=True, only_blank=True)

        assert len(blank) == 2, "the two nothing was found on"
        assert all("/album/a.png" not in p.path for p in blank.pending)

    def test_again_plans_the_photos_already_paid_for(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)
        service.search(service.plan())
        assert len(service.plan()) == 0, "without it, a second scan finds nothing to do"

        again = service.plan(again=True)

        assert len(again) == 3
        assert again.already_searched == 0, "it repeats them all, so none is left out"

    def _found_on_the_first_engine(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> PricedEngine:
        engine = FakeSearchEngine([[blog()]])
        fetcher = DictImageFetcher({"https://blog.example.com/i.jpg": album.images["/album/a.png"]})
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=1)
        second = PricedEngine()
        second.name = "second"
        return second

    def test_a_second_engine_plans_every_photo_unless_asked_for_the_blank_ones(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        second = self._found_on_the_first_engine(repository, album)
        service, _, _ = build(repository, album, second)

        assert len(service.plan()) == 3
        assert len(service.plan(only_blank=True)) == 2

    def test_a_plan_that_repeats_searches_also_stays_inside_its_source(
        self, repository: SqliteRepository
    ) -> None:
        both = DictPhotoSource({"/album/a.png": image_bytes(1), "/other/x.png": image_bytes(42)})
        service, _, _ = build(repository, both)
        service.index(both)

        assert [p.path for p in service.plan(again=True, under="/other/").pending] == [
            "/other/x.png"
        ]

    def test_a_plan_says_how_many_searches_it_will_not_repeat(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)
        service.search(service.plan())

        plan = service.plan()

        assert (len(plan), plan.already_searched) == (0, 3)

    def test_the_price_counts_what_this_engine_was_already_charged_this_month(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = PricedEngine()
        service, _, _ = build(repository, album, engine)
        service.index(album)
        assert service.plan().cost == 30.0
        service.search(service.plan())

        again = service.plan(again=True, limit=2)

        assert again.spent_this_month == 3
        assert again.cost == 2 * 10 + 3

    def test_another_engines_searches_are_not_charged_to_this_one(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        second = self._found_on_the_first_engine(repository, album)
        service, _, _ = build(repository, album, second)

        plan = service.plan()

        assert plan.spent_this_month == 0
        assert plan.cost == 30.0
        assert plan.already_searched == 0

    def test_planning_calls_no_engine(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, engine, _ = build(repository, album)
        service.index(album)

        service.plan()

        assert engine.calls == 0


class TestSearching:
    def test_only_matches_outside_your_own_platforms_are_kept(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = FakeSearchEngine(
            [
                [
                    blog(),
                    Match(
                        MatchKind.FULL,
                        "https://i.instagram.com/x.jpg",
                        page_url="https://www.instagram.com/p/abc",
                    ),
                    Match(MatchKind.PARTIAL, "https://scontent.cdninstagram.com/i.jpg"),
                ]
            ]
        )
        service, _, _ = build(repository, album, engine)
        service.index(album)

        stored = service.search(service.plan())

        assert stored == 1
        assert [m.domain for _, m in repository.findings([Verdict.PENDING])] == ["blog.example.com"]

    def test_extra_ignored_domains_are_honoured(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = FakeSearchEngine(
            [
                [
                    blog(),
                    Match(
                        MatchKind.FULL,
                        "https://i.pinimg.com/1.jpg",
                        page_url="https://pinterest.com/pin/1",
                    ),
                ]
            ]
        )
        service, _, _ = build(repository, album, engine)
        service.index(album)

        service.search(service.plan(), own_platforms={"pinterest.com"})

        found = {m.domain for _, m in repository.findings([Verdict.PENDING])}
        assert found == {"blog.example.com"}

    def test_every_unique_photo_is_sent_exactly_once(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, engine, _ = build(repository, album)
        service.index(album)

        service.search(service.plan())

        assert len(engine.images_seen) == 3

    def test_the_engine_batch_size_is_respected(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, engine, _ = build(repository, album)
        service.index(album)

        service.search(service.plan())

        assert engine.calls == 2, "three photos at batch_size 2 means two calls"

    def test_rerunning_costs_nothing(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, engine, _ = build(repository, album)
        service.index(album)
        service.search(service.plan())
        before = engine.calls

        service.search(service.plan())

        assert engine.calls == before and len(service.plan()) == 0

    def test_progress_is_reported_per_batch(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)
        seen: list[int] = []

        service.search(service.plan(), on_batch=seen.append)

        assert sum(seen) == 3

    def test_an_engine_that_answers_for_fewer_photos_than_it_was_given_is_an_error(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        """Pairing the wrong answer with a photo would put someone else's copies in the report."""
        service, _, _ = build(repository, album, ShortChangingEngine())
        service.index(album)

        with pytest.raises(ValueError, match="zip"):
            service.search(service.plan())


class TestReparsing:
    def test_correcting_a_filter_costs_no_search(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        """The point of keeping the payload: the money was spent, the judgement was wrong."""
        engine = FakeSearchEngine([[blog()]])
        service, _, _ = build(repository, album, engine)
        service.index(album)
        service.search(service.plan(), own_platforms={"blog.example.com"})
        assert repository.tally() == {}, "the filter of the day threw it away"
        paid_for = engine.calls

        recovered = service.reparse(own_platforms=set())

        assert recovered == 1
        assert engine.calls == paid_for, "a reparse must never reach the engine"
        assert {m.domain for m, _ in repository.awaiting_verdict()} == {"blog.example.com"}

    def test_a_reparse_applies_the_platforms_it_is_given(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = FakeSearchEngine([[blog()]])
        service, _, _ = build(repository, album, engine)
        service.index(album)
        service.search(service.plan(), own_platforms={"blog.example.com"})

        assert service.reparse(own_platforms={"blog.example.com"}) == 0
        assert repository.awaiting_verdict() == []

    def test_an_existing_verdict_is_not_thrown_away(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = FakeSearchEngine([[blog()]])
        fetcher = DictImageFetcher({"https://blog.example.com/i.jpg": album.images["/album/a.png"]})
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=1)

        assert service.reparse() == 0
        assert repository.tally() == {Verdict.CONFIRMED: 1}


class TestVerifying:
    def _scanned(
        self,
        repository: SqliteRepository,
        album: DictPhotoSource,
        matches: list[Match],
        downloads: dict[str, bytes | None],
    ) -> tuple[ScanService, DictImageFetcher]:
        service, _, fetcher = build(
            repository, album, FakeSearchEngine([matches]), DictImageFetcher(downloads)
        )
        service.index(album)
        service.search(service.plan())
        return service, fetcher

    def test_the_same_image_is_confirmed(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        original = album.images["/album/a.png"]
        service, _ = self._scanned(
            repository, album, [blog()], {"https://blog.example.com/i.jpg": original}
        )

        tally = service.verify(workers=2)

        assert tally == {Verdict.CONFIRMED: 1}

    def test_an_unrelated_image_is_rejected(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _ = self._scanned(
            repository, album, [blog()], {"https://blog.example.com/i.jpg": image_bytes(1234)}
        )

        assert service.verify(workers=2) == {Verdict.REJECTED: 1}

    def test_an_undownloadable_candidate_is_unreachable(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _ = self._scanned(repository, album, [blog()], {})

        assert service.verify(workers=2) == {Verdict.UNREACHABLE: 1}

    def test_an_unfetchable_url_is_unreachable_not_rejected(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, fetcher = self._scanned(repository, album, [blog()], {})

        assert service.verify(workers=2) == {Verdict.UNREACHABLE: 1}
        assert fetcher.requested == ["https://blog.example.com/i.jpg"]

    def test_garbage_bytes_do_not_crash_the_run(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _ = self._scanned(
            repository, album, [blog()], {"https://blog.example.com/i.jpg": b"<html>"}
        )

        assert service.verify(workers=2) == {Verdict.UNREACHABLE: 1}

    def test_verifying_twice_downloads_nothing_the_second_time(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        original = album.images["/album/a.png"]
        service, fetcher = self._scanned(
            repository, album, [blog()], {"https://blog.example.com/i.jpg": original}
        )
        service.verify(workers=2)
        before = len(fetcher.requested)

        assert service.verify(workers=2) == {}
        assert len(fetcher.requested) == before

    def _crowded(
        self, repository: SqliteRepository, album: DictPhotoSource, fetcher: DictImageFetcher
    ) -> ScanService:
        crowd = [blog(f"https://h{n}.example/p", f"https://h{n}.example/i.jpg") for n in range(10)]
        service, _, _ = build(repository, album, FakeSearchEngine([crowd]), fetcher)
        service.index(album)
        service.search(service.plan())
        return service

    def test_by_default_eight_candidates_are_downloaded_at_once(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        fetcher = SlowFetcher()
        service = self._crowded(repository, album, fetcher)

        service.verify()

        assert fetcher.most_at_once == 8

    def test_the_number_of_workers_caps_the_downloads_at_once(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        fetcher = SlowFetcher()
        service = self._crowded(repository, album, fetcher)

        service.verify(workers=2)

        assert fetcher.most_at_once == 2

    def test_every_candidate_of_a_verdict_is_counted(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        original = album.images["/album/a.png"]
        engine = FakeSearchEngine(
            [[blog(), blog("https://two.example.com/p", "https://two.example.com/i.jpg")]]
        )
        fetcher = DictImageFetcher(
            {"https://blog.example.com/i.jpg": original, "https://two.example.com/i.jpg": original}
        )
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(service.plan())

        assert service.verify(workers=2) == {Verdict.CONFIRMED: 2}


class TestReporting:
    def test_rejected_matches_never_reach_the_report(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = FakeSearchEngine(
            [
                [
                    blog("https://good.example.com/p", "https://good.example.com/i.jpg"),
                    blog("https://bad.example.com/p", "https://bad.example.com/i.jpg"),
                ]
            ]
        )
        fetcher = DictImageFetcher(
            {
                "https://good.example.com/i.jpg": album.images["/album/a.png"],
                "https://bad.example.com/i.jpg": image_bytes(1234),
            }
        )
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=2)

        report = ReportService(repository, repository).build()

        domains = {m.domain for f in report.findings for m in f.matches}
        assert domains == {"good.example.com"}

    def test_a_flat_frame_reports_nothing_however_it_was_matched(
        self, repository: SqliteRepository
    ) -> None:
        """Rows searched before the fix are still in the database, and stay out anyway."""
        album = DictPhotoSource({"/album/black.png": flat_bytes()})
        engine = FakeSearchEngine([[blog()]])
        fetcher = DictImageFetcher({"https://blog.example.com/i.jpg": flat_bytes()})
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(
            ScanPlan(
                pending=tuple(repository.representatives_awaiting_search()),
                already_searched=0,
                engine_name="fake",
                cost=0.0,
            )
        )
        service.verify(workers=1)

        assert ReportService(repository, repository).build().findings == ()

    def test_a_candidate_that_would_not_download_is_a_lead_not_a_silence(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        """353 of these vanished from a real report without a word."""
        service, _, _ = build(repository, album, FakeSearchEngine([[blog()]]), DictImageFetcher())
        service.index(album)
        service.search(service.plan())
        service.verify(workers=1)

        report = ReportService(repository, repository).build()

        assert report.findings == ()
        assert [lead.page_url for e in report.unverified for lead in e.leads] == [
            "https://blog.example.com/post"
        ]

    def test_a_finding_knows_how_many_copies_you_posted(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        engine = FakeSearchEngine([[blog()]])
        fetcher = DictImageFetcher({"https://blog.example.com/i.jpg": album.images["/album/a.png"]})
        service, _, _ = build(repository, album, engine, fetcher)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=2)

        report = ReportService(repository, repository).build()

        assert report.findings[0].copies == 2, "a.png and its repost"

    def test_an_empty_report_still_summarises(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        service, _, _ = build(repository, album)
        service.index(album)

        report = ReportService(repository, repository).build()

        assert report.findings == ()
        assert (report.summary.photos, report.summary.unique) == (4, 3)

    def _three_photos_found_on(
        self, repository: SqliteRepository, album: DictPhotoSource, fetcher: DictImageFetcher
    ) -> ReportService:
        """a.png has one candidate, b.png and c.png two each."""
        answers = [
            [blog("https://one.example/p", "https://one.example/i.jpg")],
            [
                blog("https://two.example/p", "https://two.example/i.jpg"),
                blog("https://three.example/p", "https://three.example/i.jpg"),
            ],
            [
                blog("https://four.example/p", "https://four.example/i.jpg"),
                blog("https://five.example/p", "https://five.example/i.jpg"),
            ],
        ]
        service, _, _ = build(repository, album, FakeSearchEngine(answers), fetcher)
        service.index(album)
        service.search(service.plan())
        service.verify(workers=1)
        return ReportService(repository, repository)

    def test_the_photo_with_most_copies_online_comes_first(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        originals: dict[str, bytes | None] = {
            f"https://{n}.example/i.jpg": album.images[path]
            for n, path in (
                ("one", "/album/a.png"),
                ("two", "/album/b.png"),
                ("three", "/album/b.png"),
                ("four", "/album/c.png"),
                ("five", "/album/c.png"),
            )
        }
        reports = self._three_photos_found_on(repository, album, DictImageFetcher(originals))

        report = reports.build()

        assert [f.photo.path for f in report.findings] == [
            "/album/b.png",
            "/album/c.png",
            "/album/a.png",
        ]

    def test_the_trace_with_most_places_to_look_comes_first(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        reports = self._three_photos_found_on(repository, album, DictImageFetcher())

        report = reports.build()

        assert [(t.photo.path, len(t.leads)) for t in report.unverified] == [
            ("/album/b.png", 2),
            ("/album/c.png", 2),
            ("/album/a.png", 1),
        ]

    def test_the_summary_counts_what_was_searched(
        self, repository: SqliteRepository, album: DictPhotoSource
    ) -> None:
        reports = self._three_photos_found_on(repository, album, DictImageFetcher())

        assert reports.build().summary.searched == 3

    def test_a_group_whose_size_is_unknown_counts_as_one_copy(self, album: DictPhotoSource) -> None:
        with SizelessRepository(":memory:") as store:
            engine = FakeSearchEngine([[blog()]])
            fetcher = DictImageFetcher(
                {"https://blog.example.com/i.jpg": album.images["/album/a.png"]}
            )
            service, _, _ = build(store, album, engine, fetcher)
            service.index(album)
            service.search(service.plan())
            service.verify(workers=1)

            assert ReportService(store, store).build().findings[0].copies == 1

    def test_matches_whose_photo_cannot_be_found_are_left_out_not_a_crash(
        self, album: DictPhotoSource
    ) -> None:
        with PhotolessRepository(":memory:") as store:
            service, _, _ = build(store, album, FakeSearchEngine([[blog()]]))
            service.index(album)
            service.search(service.plan())
            service.verify(workers=1)

            report = ReportService(store, store).build()

            assert (report.findings, report.unverified) == ((), ())
