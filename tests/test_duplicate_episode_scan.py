import os
from unittest.mock import patch

from services import media_manager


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
