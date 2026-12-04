"""The composition root, driven the way a user drives it."""

from __future__ import annotations

import io
import json
import re
import sys
import threading
import time
import webbrowser
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from rich.console import Console

from imgtrail import cli
from imgtrail.adapters.serpapi import LensSearchEngine
from imgtrail.adapters.serpapi import MissingApiKey as LensMissingApiKey
from imgtrail.adapters.vision import MissingApiKey, VisionSearchEngine
from imgtrail.cli import build_parser, main

from .conftest import DictImageFetcher, flat_bytes, image_bytes, repost_bytes


class RecordingConsole(Console):
    """A real console that also remembers the markup it was handed and how."""

    def __init__(self) -> None:
        super().__init__(file=io.StringIO(), width=300)
        self.said: list[tuple[str, dict[str, Any]]] = []

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if objects and isinstance(objects[0], str):
            self.said.append((objects[0], kwargs))
        super().print(*objects, **kwargs)

    @property
    def lines(self) -> list[str]:
        return [text for text, _ in self.said]

    @property
    def rendered(self) -> str:
        assert isinstance(self.file, io.StringIO)
        return self.file.getvalue()


class CannedVision(VisionSearchEngine):
    """The real Vision adapter, except that the answers come from a list, not from Google."""

    def __init__(self, answers: list[dict[str, Any]] | None = None) -> None:
        super().__init__("a-key")
        self.answers = list(answers or [])
        self.closed = False
        self.failure: Exception | None = None

    def search(self, images: Any) -> Any:
        if self.failure:
            raise self.failure
        return [self.parse(json.dumps(self.answers.pop(0) if self.answers else {})) for _ in images]

    def close(self) -> None:
        self.closed = True


class CannedLens(LensSearchEngine):
    def __init__(self, answers: list[dict[str, Any]] | None = None) -> None:
        super().__init__("a-key")
        self.answers = list(answers or [])

    def search(self, images: Any) -> Any:
        return [self.parse(json.dumps(self.answers.pop(0) if self.answers else {})) for _ in images]


class Downloads(DictImageFetcher):
    """What `HttpImageFetcher` is to the CLI: a context manager that fetches."""

    def __enter__(self) -> Downloads:
        return self

    def __exit__(self, *exc: object) -> None:
        pass


class SlowDownloads(Downloads):
    """Takes its time, so that downloads running side by side overlap and can be counted."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._running = 0
        self.most_at_once = 0

    def fetch(self, url: str) -> bytes | None:
        with self._lock:
            self._running += 1
            self.most_at_once = max(self.most_at_once, self._running)
        time.sleep(0.2)
        with self._lock:
            self._running -= 1
        return None


def cropped_bytes(seed: int) -> bytes:
    """A heavier crop than a repost: the same photo, but no longer a near-identical one."""
    with Image.open(io.BytesIO(image_bytes(seed))) as original:
        buffer = io.BytesIO()
        original.crop((20, 20, 380, 380)).save(buffer, format="JPEG", quality=60)
        return buffer.getvalue()


@pytest.fixture
def ui(monkeypatch: pytest.MonkeyPatch) -> RecordingConsole:
    console = RecordingConsole()
    monkeypatch.setattr(cli, "console", console)
    return console


@pytest.fixture
def vision() -> CannedVision:
    return CannedVision()


@pytest.fixture
def lens() -> CannedLens:
    return CannedLens()


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch) -> Downloads:
    fetcher = Downloads()
    monkeypatch.setattr(cli, "HttpImageFetcher", lambda: fetcher)
    return fetcher


@pytest.fixture(autouse=True)
def asked(
    monkeypatch: pytest.MonkeyPatch, vision: CannedVision, lens: CannedLens
) -> list[tuple[str, str]]:
    """No test of the CLI may reach a real search engine, so the factory is always replaced.

    It remembers which engine was requested and with which key."""
    chosen: dict[str, Any] = {"vision": vision, "lens": lens}
    requests: list[tuple[str, str]] = []

    def factory(name: str, key: str = "") -> Any:
        requests.append((name, key))
        return chosen[name]

    monkeypatch.setattr(cli, "_engine", factory)
    return requests


@pytest.fixture(autouse=True)
def no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("IMGTRAIL_API_KEY", "GOOGLE_API_KEY", "SERPAPI_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def album_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "album"
    folder.mkdir()
    (folder / "a.png").write_bytes(image_bytes(1))
    (folder / "a_repost.jpg").write_bytes(repost_bytes(1))
    (folder / "b.png").write_bytes(image_bytes(99))
    return folder


def run(tmp_path: Path, *argv: str) -> int:
    return main(["--data-dir", str(tmp_path / "data"), *argv])


def data(tmp_path: Path) -> Path:
    return tmp_path / "data"


MINE = "https://cdn.example.com/mine.jpg"
WEB = {
    "bestGuessLabels": [{"label": "castle"}],
    "pagesWithMatchingImages": [
        {
            "url": "https://blog.example.com/post",
            "pageTitle": "Used my photo",
            "fullMatchingImages": [{"url": MINE}],
        },
        {"url": "https://nolink.example.net/page"},
        {
            "url": "https://www.instagram.com/p/1",
            "fullMatchingImages": [{"url": "https://cdninstagram.com/1.jpg"}],
        },
    ],
    "visuallySimilarImages": [{"url": "https://other.example.com/similar.jpg"}],
}


class TestApiKey:
    @pytest.mark.parametrize("engine", ["vision", "lens"])
    def test_an_explicit_key_wins_over_the_environment(
        self, engine: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("IMGTRAIL_API_KEY", "GOOGLE_API_KEY", "SERPAPI_KEY"):
            monkeypatch.setenv(name, "from-env")

        assert cli._api_key("explicit", engine) == "explicit"

    @pytest.mark.parametrize(
        ("engine", "env", "expected"),
        [
            ("vision", {"IMGTRAIL_API_KEY": "i", "GOOGLE_API_KEY": "g"}, "i"),
            ("vision", {"GOOGLE_API_KEY": "g"}, "g"),
            ("vision", {"IMGTRAIL_API_KEY": "i"}, "i"),
            ("vision", {"SERPAPI_KEY": "s"}, ""),
            ("vision", {}, ""),
            ("lens", {"SERPAPI_KEY": "s", "IMGTRAIL_API_KEY": "i"}, "s"),
            ("lens", {"IMGTRAIL_API_KEY": "i", "GOOGLE_API_KEY": "g"}, ""),
            ("lens", {}, ""),
        ],
    )
    def test_each_engine_reads_its_own_variable(
        self, engine: str, env: dict[str, str], expected: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        assert cli._api_key(None, engine) == expected

    def test_an_empty_explicit_key_falls_back_to_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("IMGTRAIL_API_KEY", "i")

        assert cli._api_key("", "vision") == "i"


class TestEngineFactory:
    """The real factory: what `--engine` picks and what key it is handed."""

    @pytest.fixture(autouse=True)
    def real_factory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cli, "_engine", _REAL_ENGINE)

    def test_lens_is_picked_by_name(self) -> None:
        assert isinstance(cli._engine("lens", "k"), LensSearchEngine)

    def test_anything_else_is_vision(self) -> None:
        assert isinstance(cli._engine("vision", "k"), VisionSearchEngine)

    def test_the_key_reaches_the_engine(self) -> None:
        assert cli._engine("vision", "k").search([]) == []
        assert cli._engine("lens", "k").search([]) == []

    def test_no_key_means_an_engine_that_refuses_to_search(self) -> None:
        with pytest.raises(MissingApiKey):
            cli._engine("vision").search([])
        with pytest.raises(LensMissingApiKey):
            cli._engine("lens").search([])


_REAL_ENGINE = cli._engine


class TestScan:
    def test_a_full_run_reports_every_step_and_names_the_report_command(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}

        code = run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert code == 0
        assert ui.lines == [
            "[bold]3[/] images in the source",
            "[bold]3[/] photos ([green]+3[/] new) → [bold]2[/] unique after dedupe "
            "([dim]1 duplicate searches saved[/])",
            "[bold]2[/] of [bold]2[/] unique photos searched on google-vision",
            "[green]1[/] confirmed · [yellow]0[/] likely · [dim]0 rejected, 0 unreachable[/]",
            f"\nDone. Run [bold]imgtrail report --data-dir {data(tmp_path)}[/] for the report.",
        ]
        assert vision.closed
        assert downloads.requested == [MINE]

    def test_progress_bars_show_what_they_are_doing_and_how_far_along(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}

        run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert re.search(r"Searching ━+ 2/2 \d:\d\d:\d\d", ui.rendered)
        assert re.search(r"Verifying ━+ 1/1 \d:\d\d:\d\d", ui.rendered)

    def test_dry_run_prices_the_job_without_a_key_or_a_request(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole, vision: CannedVision
    ) -> None:
        code = run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert code == 0
        assert ui.lines[2:] == [
            "[yellow]dry-run[/]: would run [bold]2[/] searches on google-vision. "
            "Estimated cost [bold]$0.0[/] (1000 free per month, then $3.5/1000).",
            "[dim]that would leave 2 of 2 searched on google-vision; "
            "0 billed there this month so far.[/]",
        ]
        assert not vision.closed

    def test_dry_run_with_lens_prices_it_at_lens_rates(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run", "--engine", "lens")

        assert ui.lines[2:] == [
            "[yellow]dry-run[/]: would run [bold]2[/] searches on google-lens. "
            "Estimated cost [bold]$0.0[/] (250 free per month, then $15.0/1000).",
            "[dim]that would leave 2 of 2 searched on google-lens; "
            "0 billed there this month so far.[/]",
        ]

    def test_a_real_scan_without_a_key_stops_before_spending(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        code = run(tmp_path, "scan", str(album_dir))

        assert code == 2
        assert ui.lines[-1] == (
            "[red]No API key.[/] Pass --api-key or export IMGTRAIL_API_KEY.\n"
            "Create one at console.cloud.google.com → APIs & Services → Credentials, "
            "with the Cloud Vision API enabled."
        )

    def test_lens_without_a_key_says_where_to_get_one(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        code = run(tmp_path, "scan", str(album_dir), "--engine", "lens")

        assert code == 2
        assert ui.lines[-1] == (
            "[red]No API key.[/] Pass --api-key or export SERPAPI_KEY.\n"
            "Create one at serpapi.com/manage-api-key — the free plan is 250 searches a month."
        )

    @pytest.mark.parametrize(
        ("variable", "engine"),
        [("IMGTRAIL_API_KEY", "vision"), ("SERPAPI_KEY", "lens")],
    )
    def test_the_key_can_come_from_the_environment(
        self,
        variable: str,
        engine: str,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        monkeypatch: pytest.MonkeyPatch,
        downloads: Downloads,
    ) -> None:
        monkeypatch.setenv(variable, "from-env")

        assert run(tmp_path, "scan", str(album_dir), "--engine", engine) == 0

    def test_an_empty_folder_is_an_error(self, tmp_path: Path, ui: RecordingConsole) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()

        assert run(tmp_path, "scan", str(empty)) == 1
        assert ui.lines == [f"[red]No images found in {empty}."]

    def test_the_threshold_reaches_the_domain(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run", "--threshold", "0")

        assert "→ [bold]3[/] unique after dedupe" in ui.lines[1]

    def test_the_default_threshold_folds_a_repost_into_its_original(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert "→ [bold]2[/] unique after dedupe" in ui.lines[1]

    def test_a_limit_caps_what_would_be_searched(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run", "--limit", "1")

        assert "would run [bold]1[/] searches" in ui.lines[2]

    def test_a_limit_of_zero_searches_nothing(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole, vision: CannedVision
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--limit", "0", "--api-key", "k")

        assert "[dim]Nothing new to search.[/]" in ui.lines

    def test_the_run_says_what_it_never_looked_at(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        for folder in ("profile", "messages"):
            (album_dir / folder).mkdir()
            (album_dir / folder / "x.png").write_bytes(image_bytes(3))
        (album_dir / "messages" / "y.png").write_bytes(image_bytes(4))

        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert ui.lines[0] == (
            "[bold]6[/] images in the source · [yellow]3 skipped[/] (2 in messages, 1 in profile)"
        )

    def test_a_file_that_is_not_a_picture_is_counted_as_unreadable(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        (album_dir / "broken.png").write_bytes(b"not an image")

        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert ui.lines[0] == "[bold]4[/] images in the source · [yellow]1 unreadable[/]"

    def test_skipped_and_unreadable_are_told_together(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        (album_dir / "broken.png").write_bytes(b"not an image")
        (album_dir / "avatars").mkdir()
        (album_dir / "avatars" / "me.png").write_bytes(image_bytes(3))

        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert ui.lines[0] == (
            "[bold]5[/] images in the source · [yellow]1 skipped[/] (1 in avatars)"
            " · [yellow]1 unreadable[/]"
        )

    def test_a_flat_frame_is_left_out_and_counted(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        (album_dir / "black.png").write_bytes(flat_bytes())

        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert ui.lines[2] == (
            "[yellow]1 flat photo left out[/][dim]: nothing to fingerprint, "
            "and a flat frame matches every other flat frame online.[/]"
        )

    def test_several_flat_frames_are_left_out_in_the_plural(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        (album_dir / "black.png").write_bytes(flat_bytes())
        (album_dir / "white.png").write_bytes(flat_bytes(color=(255, 255, 255)))

        run(tmp_path, "scan", str(album_dir), "--dry-run", "--threshold", "0")

        assert ui.lines[2].startswith("[yellow]2 flat photos left out[/][dim]: ")

    def test_the_run_reconciles_searches_against_unique_photos(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert ui.lines[3] == (
            "[dim]that would leave 2 of 2 searched on google-vision; "
            "0 billed there this month so far.[/]"
        )

    def test_pointing_at_a_second_folder_does_not_replan_the_first(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        """The folder you name is the folder you pay for."""
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        just_one = tmp_path / "elsewhere"
        just_one.mkdir()
        (just_one / "only.png").write_bytes(image_bytes(42))
        ui.said.clear()

        run(tmp_path, "scan", str(just_one), "--dry-run")

        assert "would run [bold]1[/] searches" in ui.lines[2]

    def test_state_is_reused_across_invocations(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        ui.said.clear()

        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert "([green]+0[/] new)" in ui.lines[1]

    def test_a_second_scan_has_nothing_new_to_search(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()
        vision.answers = [WEB]

        code = run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert code == 0
        assert vision.answers == [WEB], "nothing was asked"
        assert ui.lines[2:] == [
            "[dim]Nothing new to search.[/]",
            "[bold]2[/] of [bold]2[/] unique photos searched on google-vision",
            f"\nDone. Run [bold]imgtrail report --data-dir {data(tmp_path)}[/] for the report.",
        ]

    def test_again_pays_for_the_searches_a_second_time(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()
        vision.answers = [{}, {}, WEB]

        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--again")

        assert vision.answers == [WEB]
        assert "would" not in ui.lines[2]
        assert ui.lines[2] == "[bold]2[/] of [bold]2[/] unique photos searched on google-vision"

    def test_only_blank_leaves_out_photos_something_was_found_on(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        lens: CannedLens,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()

        run(tmp_path, "scan", str(album_dir), "--engine", "lens", "--only-blank", "--dry-run")

        assert "would run [bold]1[/] searches on google-lens" in ui.lines[2]

    def test_without_only_blank_the_second_engine_searches_everything(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()

        run(tmp_path, "scan", str(album_dir), "--engine", "lens", "--dry-run")

        assert "would run [bold]2[/] searches on google-lens" in ui.lines[2]

    def test_every_ignored_domain_is_dropped_before_storing(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}

        run(
            tmp_path, "scan", str(album_dir), "--api-key", "k",
            "--ignore-domain", "other.example.org", "--ignore-domain", "blog.example.com",
        )  # fmt: skip

        assert downloads.requested == []

    def test_no_verify_searches_but_downloads_nothing(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]

        code = run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")

        assert code == 0
        assert downloads.requested == []
        assert ui.lines[-2:] == [
            "[bold]2[/] of [bold]2[/] unique photos searched on google-vision",
            f"\nDone. Run [bold]imgtrail report --data-dir {data(tmp_path)}[/] for the report.",
        ]

    def test_the_engine_is_closed_even_when_the_search_fails(
        self, album_dir: Path, tmp_path: Path, vision: CannedVision
    ) -> None:
        vision.failure = RuntimeError("quota")

        with pytest.raises(RuntimeError, match="quota"):
            run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert vision.closed

    def test_every_verdict_is_tallied_in_its_own_slot(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        web = {
            "fullMatchingImages": [
                {"url": "https://a.example/same.jpg"},
                {"url": "https://b.example/near.jpg"},
                {"url": "https://c.example/other.jpg"},
                {"url": "https://d.example/gone.jpg"},
            ]
        }
        vision.answers = [web, {}]
        downloads.downloads = {
            "https://a.example/same.jpg": image_bytes(1),
            "https://b.example/near.jpg": repost_bytes(1),
            "https://c.example/other.jpg": image_bytes(99),
        }

        run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert ui.lines[-2] == (
            "[green]2[/] confirmed · [yellow]0[/] likely · [dim]1 rejected, 1 unreachable[/]"
        )

    @pytest.mark.parametrize(
        ("argv", "env", "expected"),
        [
            (["--api-key", "typed"], {}, ("vision", "typed")),
            (["--api-key", "typed", "--engine", "lens"], {}, ("lens", "typed")),
            ([], {"IMGTRAIL_API_KEY": "env"}, ("vision", "env")),
            (["--engine", "lens"], {"SERPAPI_KEY": "env"}, ("lens", "env")),
            (["--engine", "lens"], {"IMGTRAIL_API_KEY": "other"}, ("lens", "")),
        ],
    )
    def test_the_engine_is_built_with_the_key_the_user_gave(
        self,
        argv: list[str],
        env: dict[str, str],
        expected: tuple[str, str],
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        asked: list[tuple[str, str]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        run(tmp_path, "scan", str(album_dir), "--dry-run", *argv)

        assert asked == [expected]

    def test_everything_is_kept_in_one_database_in_the_data_dir(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")

        assert [p.name for p in data(tmp_path).iterdir()] == ["imgtrail.db"]

    def test_a_zip_export_is_unpacked_into_the_data_dir(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        export = tmp_path / "export.zip"
        with zipfile.ZipFile(export, "w") as archive:
            archive.write(album_dir / "b.png", "media/posts/b.png")

        run(tmp_path, "scan", str(export), "--dry-run")

        assert (data(tmp_path) / "extracted" / "media" / "posts" / "b.png").exists()

    def test_the_workers_flag_caps_how_many_candidates_are_downloaded_at_once(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        crowd = {"fullMatchingImages": [{"url": f"https://h{n}.example/p.jpg"} for n in range(4)]}
        vision.answers = [crowd, {}]
        fetcher = SlowDownloads()
        monkeypatch.setattr(cli, "HttpImageFetcher", lambda: fetcher)

        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--workers", "1")

        assert fetcher.most_at_once == 1

    def test_by_default_candidates_are_downloaded_in_parallel(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        crowd = {"fullMatchingImages": [{"url": f"https://h{n}.example/p.jpg"} for n in range(4)]}
        vision.answers = [crowd, {}]
        fetcher = SlowDownloads()
        monkeypatch.setattr(cli, "HttpImageFetcher", lambda: fetcher)

        run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert fetcher.most_at_once == 4

    def test_a_missing_verdict_reads_as_zero_in_every_slot(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [{"fullMatchingImages": [{"url": MINE}]}, {}]
        downloads.downloads = {MINE: cropped_bytes(1)}

        run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert ui.lines[-2] == (
            "[green]0[/] confirmed · [yellow]1[/] likely · [dim]0 rejected, 0 unreachable[/]"
        )

    def test_a_scan_of_one_verdict_leaves_the_others_at_zero(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [{"fullMatchingImages": [{"url": MINE}]}, {}]

        run(tmp_path, "scan", str(album_dir), "--api-key", "k")

        assert ui.lines[-2] == (
            "[green]0[/] confirmed · [yellow]0[/] likely · [dim]0 rejected, 1 unreachable[/]"
        )


class TestReparse:
    @pytest.fixture
    def stored(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        lens: CannedLens,
        downloads: Downloads,
    ) -> None:
        """One Vision answer and one Lens answer on disk, with their own-platform hits filtered."""
        vision.answers = [WEB, {}]
        lens.answers = [
            {
                "visual_matches": [
                    {"link": "https://pin.example/1", "image": "https://pin.example/1.jpg"}
                ]
            },
            {},
        ]
        downloads.downloads = {MINE: image_bytes(1), "https://pin.example/1.jpg": image_bytes(1)}
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify", "--engine", "lens")
        ui.said.clear()

    def test_it_says_there_is_nothing_to_re_read_on_an_empty_archive(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        ui.said.clear()

        assert run(tmp_path, "reparse") == 0
        assert ui.lines == [
            "[dim]No archived answers yet — nothing to re-read.[/]",
            f"\nDone. Run [bold]imgtrail --data-dir {data(tmp_path)} report[/] for the report.",
        ]

    def test_each_engine_reports_what_it_recovered_for_free(
        self, tmp_path: Path, ui: RecordingConsole, stored: None, downloads: Downloads
    ) -> None:
        assert run(tmp_path, "reparse", "--no-verify") == 0
        assert ui.lines == [
            "[bold]0[/] candidates recovered from 2 google-vision answers "
            "[dim](no search, no cost)[/]",
            "[bold]0[/] candidates recovered from 2 google-lens answers "
            "[dim](no search, no cost)[/]",
            f"\nDone. Run [bold]imgtrail --data-dir {data(tmp_path)} report[/] for the report.",
        ]

    def test_a_filter_that_was_too_strict_is_corrected_without_searching(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {
            MINE: image_bytes(1),
            "https://cdninstagram.com/1.jpg": image_bytes(1),
        }
        run(
            tmp_path,
            "scan",
            str(album_dir),
            "--api-key",
            "k",
            "--ignore-domain",
            "blog.example.com",
        )
        ui.said.clear()

        run(tmp_path, "reparse", "--ignore-domain", "cdninstagram.com", "--workers", "2")

        assert ui.lines[0] == (
            "[bold]1[/] candidates recovered from 2 google-vision answers "
            "[dim](no search, no cost)[/]"
        )
        assert downloads.requested[-1] == MINE
        assert ui.lines[-2] == (
            "[green]1[/] confirmed · [yellow]0[/] likely · [dim]0 rejected, 0 unreachable[/]"
        )

    def test_no_verify_skips_the_downloads(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")
        downloads.requested.clear()

        run(tmp_path, "reparse", "--no-verify")

        assert downloads.requested == []

    def test_without_no_verify_the_pending_candidates_are_checked(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")

        run(tmp_path, "reparse")

        assert MINE in downloads.requested

    def test_an_engine_with_nothing_stored_does_not_hide_the_other_one(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        lens: CannedLens,
        downloads: Downloads,
    ) -> None:
        lens.answers = [{"visual_matches": [{"link": "https://p.example/1", "image": MINE}]}, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--engine", "lens", "--no-verify")
        ui.said.clear()

        run(tmp_path, "reparse", "--no-verify")

        assert ui.lines[0] == (
            "[bold]0[/] candidates recovered from 2 google-lens answers "
            "[dim](no search, no cost)[/]"
        )
        assert "[dim]No archived answers yet — nothing to re-read.[/]" not in ui.lines

    def test_the_answers_of_the_first_engine_alone_are_enough_to_re_read(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")
        ui.said.clear()

        run(tmp_path, "reparse", "--no-verify")

        assert "[dim]No archived answers yet — nothing to re-read.[/]" not in ui.lines

    def test_the_workers_flag_caps_the_downloads_of_a_reparse_too(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        crowd = {"fullMatchingImages": [{"url": f"https://h{n}.example/p.jpg"} for n in range(4)]}
        vision.answers = [crowd, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")
        fetcher = SlowDownloads()
        monkeypatch.setattr(cli, "HttpImageFetcher", lambda: fetcher)

        run(tmp_path, "reparse", "--workers", "1")

        assert fetcher.most_at_once == 1


class TestTrace:
    @pytest.fixture
    def scanned(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> Path:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()
        return album_dir

    def test_an_unknown_photo_is_an_error(self, tmp_path: Path, ui: RecordingConsole) -> None:
        assert run(tmp_path, "trace", "nothing-like-this") == 1
        assert ui.lines == ["[red]No photo matching[/] nothing-like-this"]

    def test_an_ambiguous_fragment_lists_the_candidates(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        ui.said.clear()

        assert run(tmp_path, "trace", ".png") == 1
        assert ui.lines == [
            "[yellow]2 photos match[/] .png:",
            f"   {album_dir / 'a.png'}",
            f"   {album_dir / 'b.png'}",
        ]

    def test_a_long_list_of_candidates_is_cut_and_says_how_many_it_left_out(
        self, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        crowd = tmp_path / "crowd"
        crowd.mkdir()
        for n in range(17):
            (crowd / f"shot{n:02}.png").write_bytes(image_bytes(n + 200))
        run(tmp_path, "scan", str(crowd), "--dry-run")
        ui.said.clear()

        assert run(tmp_path, "trace", "shot") == 1
        assert len(ui.lines) == 17
        assert ui.lines[0] == "[yellow]17 photos match[/] shot:"
        assert ui.lines[1] == f"   {crowd / 'shot00.png'}"
        assert ui.lines[15] == f"   {crowd / 'shot14.png'}"
        assert ui.lines[16] == "   [dim]…and 2 more[/]"

    def test_exactly_fifteen_candidates_leave_nothing_out(
        self, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        crowd = tmp_path / "crowd"
        crowd.mkdir()
        for n in range(15):
            (crowd / f"shot{n:02}.png").write_bytes(image_bytes(n + 200))
        run(tmp_path, "scan", str(crowd), "--dry-run")
        ui.said.clear()

        run(tmp_path, "trace", "shot")

        assert len(ui.lines) == 16
        assert "more" not in ui.lines[-1]

    def test_a_photo_never_searched_says_so_instead_of_pretending(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        ui.said.clear()

        assert run(tmp_path, "trace", "b.png") == 0
        assert ui.lines[0] == f"[bold]{album_dir / 'b.png'}[/]"
        assert re.fullmatch(r"  [0-9a-f]{16} · group 3", ui.lines[1])
        assert ui.lines[2:] == [
            "\n[yellow]No archived answer[/] — not searched, or searched before",
            "[dim]answers were kept. A scan --again would fetch one.[/]",
        ]

    def test_a_repost_is_traced_back_to_the_group_it_collapsed_into(
        self, scanned: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        assert run(tmp_path, "trace", "a_repost.jpg") == 0

        assert re.fullmatch(
            r"  [0-9a-f]{16} · group 1 \[dim\]\(collapsed into group 1\)\[/\]", ui.lines[1]
        )
        assert ui.lines[3] == '  [dim]best guess "castle"[/]'

    def test_a_flat_frame_is_marked_as_never_searched(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        (album_dir / "black.png").write_bytes(flat_bytes())
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        ui.said.clear()

        run(tmp_path, "trace", "black")

        assert ui.lines[1].endswith(" · [yellow]flat frame, never searched[/]")

    def test_everything_vision_said_and_what_became_of_it(
        self, scanned: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        assert run(tmp_path, "trace", "a.png") == 0

        assert ui.said[2:] == [
            ("\n[bold]google-vision answered[/]", {}),
            ('  [dim]best guess "castle"[/]', {}),
            ("  2 candidates with an image to check", {}),
            (
                "  [dim]1 pages named with no image — dropped, "
                "topical: 9.6% of those claims held[/]",
                {},
            ),
            ("  [dim]1 visually similar — dropped, likeness is not a copy[/]", {}),
            ("\n[bold]what became of them[/]", {}),
            (
                "  [green]confirmed  [/] d=0   blog.example.com/post",
                {"no_wrap": True, "overflow": "ellipsis"},
            ),
            ("\n[yellow]1 dropped before storing[/] (own platform)", {}),
            (
                f"  [dim]{'instagram.com':24} www.instagram.com/p/1[/]",
                {"no_wrap": True, "overflow": "ellipsis"},
            ),
        ]

    def test_an_answer_with_nothing_to_explain_says_only_its_candidates(
        self, scanned: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "trace", "b.png")

        assert ui.lines[2:] == [
            "\n[bold]google-vision answered[/]",
            "  0 candidates with an image to check",
        ]

    def test_a_candidate_that_would_not_come_down_shows_a_dash_for_its_distance(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()

        run(tmp_path, "trace", "a.png")

        assert ui.said[-3] == (
            "  [dim]unreachable[/] —     blog.example.com/post",
            {"no_wrap": True, "overflow": "ellipsis"},
        )

    def test_a_long_url_is_shortened_and_a_scheme_is_never_shown(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        page = "http://long.example.com/" + "x" * 80
        vision.answers = [
            {"pagesWithMatchingImages": [{"url": page, "fullMatchingImages": [{"url": MINE}]}]},
            {},
        ]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")
        ui.said.clear()

        run(tmp_path, "trace", "a.png")

        shown = ui.lines[-1].split()[-1]
        assert shown == "long.example.com/" + "x" * 44 + "…"
        assert len(shown) == 62

    def test_a_url_exactly_as_wide_as_the_window_is_not_cut(self) -> None:
        url = "https://" + "u" * 62

        assert cli._short(url) == "u" * 62
        assert cli._short("http://" + "u" * 63) == "u" * 61 + "…"

    def test_lens_answers_are_read_back_by_the_lens_parser(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        lens: CannedLens,
        downloads: Downloads,
    ) -> None:
        lens.answers = [
            {
                "visual_matches": [
                    {"link": "https://pin.example/1", "image": "https://pin.example/1.jpg"}
                ]
            },
            {},
        ]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--engine", "lens", "--no-verify")
        ui.said.clear()

        run(tmp_path, "trace", "a.png")

        assert ui.lines[2:] == [
            "\n[bold]google-lens answered[/]",
            "  1 candidates with an image to check",
            "\n[bold]what became of them[/]",
            "  [dim]pending    [/] —     pin.example/1",
        ]

    def test_only_ten_dropped_hits_are_listed(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        crowd = {
            "fullMatchingImages": [{"url": f"https://cdninstagram.com/{n}.jpg"} for n in range(12)]
        }
        vision.answers = [crowd, {}]
        run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--no-verify")
        ui.said.clear()

        run(tmp_path, "trace", "a.png")

        assert "[yellow]12 dropped before storing[/] (own platform)" in ui.lines[-11]
        assert len(ui.lines) - 1 - ui.lines.index(ui.lines[-11]) == 10

    def test_sixteen_candidates_leave_exactly_one_out(
        self, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        crowd = tmp_path / "crowd"
        crowd.mkdir()
        for n in range(16):
            (crowd / f"shot{n:02}.png").write_bytes(image_bytes(n + 200))
        run(tmp_path, "scan", str(crowd), "--dry-run")
        ui.said.clear()

        run(tmp_path, "trace", "shot")

        assert ui.lines[-1] == "   [dim]…and 1 more[/]"

    def test_what_every_engine_named_is_weighed_against_what_was_kept(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        lens: CannedLens,
        downloads: Downloads,
    ) -> None:
        vision.answers = [{"fullMatchingImages": [{"url": "https://cdninstagram.com/v.jpg"}]}, {}]
        lens.answers = [
            {
                "visual_matches": [
                    {"link": "https://threads.net/t", "image": "https://x.example/l.jpg"}
                ]
            },
            {},
        ]
        for engine in ("vision", "lens"):
            run(tmp_path, "scan", str(album_dir), "--api-key", "k", "--engine", engine)
        ui.said.clear()

        run(tmp_path, "trace", "a.png")

        assert [line for line in ui.lines if "dropped before storing" in line] == [
            "\n[yellow]2 dropped before storing[/] (own platform)"
        ]


class TestReportAndStatus:
    def test_report_writes_html_and_json_and_says_where(
        self, album_dir: Path, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        run(tmp_path, "scan", str(album_dir), "--dry-run")
        ui.said.clear()
        html_out, json_out = tmp_path / "r.html", tmp_path / "r.json"

        code = run(tmp_path, "report", "--out", str(html_out), "--json", str(json_out))

        assert code == 0
        assert "None of your photos turned up" in html_out.read_text(encoding="utf-8")
        assert json_out.read_text(encoding="utf-8").startswith("{")
        assert ui.lines == [
            f"Report → [bold]{html_out.resolve()}[/]",
            f"JSON   → [bold]{json_out.resolve()}[/]",
        ]

    def test_the_report_shows_the_photos_it_found_copies_of(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        vision.answers = [WEB, {}]
        downloads.downloads = {MINE: image_bytes(1)}
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        out = tmp_path / "r.html"

        run(tmp_path, "report", "--out", str(out))

        assert "data:image/" in out.read_text(encoding="utf-8")

    def test_report_without_json_writes_the_html_only(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)

        assert run(tmp_path, "report") == 0

        assert (tmp_path / "imgtrail.html").exists()
        assert ui.lines == [f"Report → [bold]{(tmp_path / 'imgtrail.html').resolve()}[/]"]
        assert sorted(p.name for p in tmp_path.glob("*.json")) == []

    def test_open_hands_the_report_to_the_browser(
        self, tmp_path: Path, ui: RecordingConsole, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(webbrowser, "open", opened.append)
        out = tmp_path / "r.html"

        run(tmp_path, "report", "--out", str(out), "--open")

        assert opened == [out.resolve().as_uri()]

    def test_the_browser_is_left_alone_unless_asked(
        self, tmp_path: Path, ui: RecordingConsole, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(webbrowser, "open", opened.append)

        run(tmp_path, "report", "--out", str(tmp_path / "r.html"))

        assert opened == []

    def test_status_summarises_an_empty_database(
        self, tmp_path: Path, ui: RecordingConsole
    ) -> None:
        assert run(tmp_path, "status") == 0
        assert ui.lines == ["0 photos · 0 unique · 0 searched\nmatches: —"]

    def test_status_counts_photos_and_breaks_matches_down_by_verdict(
        self,
        album_dir: Path,
        tmp_path: Path,
        ui: RecordingConsole,
        vision: CannedVision,
        downloads: Downloads,
    ) -> None:
        web = {
            "fullMatchingImages": [
                {"url": "https://a.example/same.jpg"},
                {"url": "https://c.example/other.jpg"},
            ]
        }
        vision.answers = [web, {}]
        downloads.downloads = {
            "https://a.example/same.jpg": image_bytes(1),
            "https://c.example/other.jpg": image_bytes(99),
        }
        run(tmp_path, "scan", str(album_dir), "--api-key", "k")
        ui.said.clear()

        run(tmp_path, "status")

        assert ui.lines == ["3 photos · 2 unique · 2 searched\nmatches: 1 confirmed, 1 rejected"]


class TestParser:
    def test_the_data_dir_is_accepted_on_either_side_of_the_command(self) -> None:
        """The README used to have to explain that it went on the left."""
        parse = build_parser().parse_args

        assert parse(["status"]).data_dir == "./imgtrail-data"
        assert parse(["--data-dir", "/a", "status"]).data_dir == "/a"
        assert parse(["status", "--data-dir", "/b"]).data_dir == "/b"
        assert parse(["--data-dir", "/a", "status", "--data-dir", "/b"]).data_dir == "/b"

    def test_a_command_is_required(self) -> None:
        with pytest.raises(SystemExit):
            main([])

    def test_an_unknown_command_is_rejected(self) -> None:
        with pytest.raises(SystemExit):
            main(["nope"])

    def test_scan_defaults(self) -> None:
        args = build_parser().parse_args(["scan", "photos"])

        assert vars(args) == {
            "data_dir": "./imgtrail-data",
            "command": "scan",
            "source": "photos",
            "engine": "vision",
            "api_key": None,
            "limit": None,
            "dry_run": False,
            "threshold": 6,
            "ignore_domain": None,
            "only_blank": False,
            "again": False,
            "no_verify": False,
            "workers": 8,
            "func": cli.cmd_scan,
        }

    def test_scan_takes_every_option(self) -> None:
        args = build_parser().parse_args(
            [
                "scan", "photos", "--engine", "lens", "--api-key", "k", "--limit", "5",
                "--dry-run", "--threshold", "3", "--ignore-domain", "a.com",
                "--ignore-domain", "b.com", "--only-blank", "--again", "--no-verify",
                "--workers", "2",
            ]
        )  # fmt: skip

        assert (args.engine, args.api_key, args.limit, args.threshold) == ("lens", "k", 5, 3)
        assert (args.dry_run, args.only_blank, args.again, args.no_verify) == (True,) * 4
        assert (args.ignore_domain, args.workers) == (["a.com", "b.com"], 2)

    def test_an_engine_that_does_not_exist_is_rejected(self) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["scan", "photos", "--engine", "bing"])

    def test_reparse_defaults(self) -> None:
        args = build_parser().parse_args(["reparse"])

        assert vars(args) == {
            "data_dir": "./imgtrail-data",
            "command": "reparse",
            "ignore_domain": None,
            "no_verify": False,
            "workers": 8,
            "func": cli.cmd_reparse,
        }

    def test_trace_report_and_status_defaults(self) -> None:
        parse = build_parser().parse_args

        assert vars(parse(["trace", "x"])) == {
            "data_dir": "./imgtrail-data",
            "command": "trace",
            "photo": "x",
            "func": cli.cmd_trace,
        }
        assert vars(parse(["report"])) == {
            "data_dir": "./imgtrail-data",
            "command": "report",
            "out": "imgtrail.html",
            "json": None,
            "open": False,
            "func": cli.cmd_report,
        }
        assert parse(["status"]).func is cli.cmd_status

    @pytest.mark.parametrize(
        ("command", "help_texts"),
        [
            (
                [],
                [
                    "where to keep the database and the extracted archive",
                    "index, dedupe, search and verify",
                    "re-read the stored answers under today's filters, without searching",
                    "everything the engine said about one photo, and what became of it",
                    "build the HTML report",
                    "summary of what is in the database",
                ],
            ),
            (
                ["scan"],
                [
                    "Instagram data export (.zip) or a folder of images",
                    "which index to search: vision is cheap and wide, lens sees what vision cannot",
                    "API key for the chosen engine",
                    "search at most N unique photos",
                    "report how many searches and what they'd cost, without calling",
                    "pHash distance below which two photos count as the same (default 6)",
                    "extra domain to exclude from results (repeatable)",
                    "search only photos nothing has been found on yet — where a second engine pays",
                    "search every photo again, including ones already searched — "
                    "you pay for them twice",
                    "skip downloading candidates to confirm them",
                    "parallel downloads during verification (default 8)",
                ],
            ),
            (
                ["reparse"],
                [
                    "extra domain to exclude from results (repeatable)",
                    "skip downloading candidates to confirm them",
                    "parallel downloads during verification (default 8)",
                ],
            ),
            (["trace"], ["part of the photo's filename or path"]),
            (["report"], ["also dump findings as JSON", "open it in the browser"]),
        ],
        ids=["top", "scan", "reparse", "trace", "report"],
    )
    def test_the_help_says_what_each_option_does(
        self,
        command: list[str],
        help_texts: list[str],
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("COLUMNS", "300")
        with pytest.raises(SystemExit):
            main([*command, "--help"])

        out = capsys.readouterr().out
        for text in help_texts:
            assert re.search(rf"  {re.escape(text)}$", out, re.MULTILINE), text

    def test_the_program_introduces_itself(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("COLUMNS", "300")
        with pytest.raises(SystemExit):
            main(["--help"])

        out = capsys.readouterr().out
        assert out.startswith("usage: imgtrail [-h] [--data-dir DATA_DIR]")
        assert "\nFind out where else on the web your Instagram photos show up.\n" in out

    @pytest.mark.parametrize("command", ["scan", "reparse", "report", "status", "trace"])
    def test_a_subcommand_is_introduced_under_the_program_name(
        self, command: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extra = ["x"] if command in ("scan", "trace") else []
        with pytest.raises(SystemExit):
            main([command, *extra, "--help"])

        assert capsys.readouterr().out.startswith(f"usage: imgtrail {command} ")

    @pytest.mark.parametrize("command", ["scan", "reparse", "report", "status"])
    def test_the_data_dir_is_not_advertised_twice(
        self, command: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        extra = ["x"] if command == "scan" else []
        with pytest.raises(SystemExit):
            main([command, *extra, "--help"])

        assert "--data-dir" not in capsys.readouterr().out

    def test_the_domain_to_ignore_is_named_in_the_usage(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["reparse", "--help"])

        assert "[--ignore-domain DOMAIN]" in capsys.readouterr().out

    def test_the_domain_to_ignore_is_named_in_the_scan_usage_too(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["scan", "x", "--help"])

        assert "[--ignore-domain DOMAIN]" in capsys.readouterr().out

    def test_reparse_takes_every_option(self) -> None:
        args = build_parser().parse_args(
            ["reparse", "--ignore-domain", "a.com", "--ignore-domain", "b.com",
             "--no-verify", "--workers", "3"]
        )  # fmt: skip

        assert (args.ignore_domain, args.no_verify, args.workers) == (["a.com", "b.com"], True, 3)

    def test_the_json_file_is_named_in_the_usage(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            main(["report", "--help"])

        assert "[--json FILE]" in capsys.readouterr().out

    @pytest.mark.parametrize("command", ["scan", "reparse", "report", "status"])
    def test_the_data_dir_is_accepted_after_every_command_that_takes_it(self, command: str) -> None:
        extra = ["x"] if command == "scan" else []

        args = build_parser().parse_args([command, *extra, "--data-dir", "/d"])

        assert args.data_dir == "/d"

    def test_the_command_line_is_read_from_argv_when_none_is_given(
        self, tmp_path: Path, ui: RecordingConsole, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["imgtrail", "--data-dir", str(tmp_path), "status"])

        assert main() == 0
        assert ui.lines == ["0 photos · 0 unique · 0 searched\nmatches: —"]
