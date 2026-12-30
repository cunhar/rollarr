import os
from unittest.mock import patch

from services import media_manager, usenet_downloader


def test_scan_prefers_highest_resolution_duplicate(tmp_path):
    season = tmp_path / "Show" / "Season 1"
    season.mkdir(parents=True)
    hi = season / "Show - S01E05.2160p.mkv"
    lo = season / "Show.S01E05.1080p.x265-PSA.mkv"
    for f in (hi, lo):
        f.write_bytes(b"x")

    for order in (["a", "b"], ["b", "a"]):
        walk = [(str(season), [], [lo.name, hi.name] if order[0] == "a" else [hi.name, lo.name])]
        with patch.object(media_manager, "_find_show_dir", return_value=str(tmp_path / "Show")), \
             patch.object(media_manager.os, "walk", return_value=walk):
            found = media_manager._scan_show_episode_files_on_disk("Show")
        assert os.path.basename(found[(1, 5)]) == hi.name


def test_move_to_library_removes_lower_res_episode_duplicate(tmp_path):
    tv_root = tmp_path / "tv"
    season_dir = tv_root / "American Horror Story" / "Season 13"
    season_dir.mkdir(parents=True)
    old_lo = season_dir / "American.Horror.Story.S13E05.1080p.x265-PSA.mkv"
    old_sub = season_dir / "American.Horror.Story.S13E05.1080p.x265-PSA.en.srt"
    other_ep = season_dir / "American Horror Story - S13E06.mkv"
    old_lo.write_bytes(b"old")
    old_sub.write_bytes(b"sub")
    other_ep.write_bytes(b"other")

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    new_vid = dl_dir / "American.Horror.Story.S13E05.2160p.WEB-DL.mkv"
    new_vid.write_bytes(b"new4k")

    def fake_cfg(key, default=None):
        if key == "PATH_TV":
            return str(tv_root)
        return default

    job = {"media_type": "episode", "title": "American Horror Story", "season": 13, "episode": 5}
    with patch.object(usenet_downloader, "get_config", side_effect=fake_cfg), \
         patch.object(media_manager, "get_config", side_effect=fake_cfg):
        dest = usenet_downloader._move_to_library(job, str(new_vid))

    assert os.path.isfile(dest)
    assert not old_lo.exists()
    assert not old_sub.exists()
    assert other_ep.exists()


def test_cleanup_lower_res_episode_keeps_equal_or_higher_res(tmp_path):
    tv_root = tmp_path / "tv"
    season_dir = tv_root / "Show" / "Season 01"
    season_dir.mkdir(parents=True)
    existing_2160 = season_dir / "Show.S01E05.2160p.WEB-DL.mkv"
    existing_2160.write_bytes(b"4k")

    incoming_1080 = tmp_path / "Show.S01E05.1080p.WEB-DL.mkv"
    incoming_1080.write_bytes(b"1080")

    with patch.object(media_manager, "get_config", return_value=str(tv_root)):
        removed = media_manager.cleanup_lower_res_episode_duplicates(
            "Show", 1, 5, 5, str(incoming_1080), dest_dir=str(season_dir)
        )

    assert removed == []
    assert existing_2160.exists()


def test_move_to_library_removes_lower_res_movie_duplicate(tmp_path):
    movies_root = tmp_path / "movies"
    movie_dir = movies_root / "Test Movie (2024)"
    movie_dir.mkdir(parents=True)
    old_lo = movie_dir / "Test.Movie.2024.1080p.BluRay.mkv"
    old_lo.write_bytes(b"old")

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    new_vid = dl_dir / "Test.Movie.2024.2160p.WEB-DL.mkv"
    new_vid.write_bytes(b"4k")

    def fake_cfg(key, default=None):
        if key == "PATH_MOVIES":
            return str(movies_root)
        return default

    job = {"media_type": "movie", "title": "Test Movie", "year": 2024}
    with patch.object(usenet_downloader, "get_config", side_effect=fake_cfg), \
         patch.object(media_manager, "get_config", side_effect=fake_cfg):
        dest = usenet_downloader._move_to_library(job, str(new_vid))

    assert os.path.isfile(dest)
    assert not old_lo.exists()
