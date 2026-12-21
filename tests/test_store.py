import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from soundbot.migration import migrate_v1_to_v2
from soundbot.store import SoundStore, parse_tags


class TestAddAndRetrieve:
    def test_add_sound_and_get_by_name(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        sound_file = sounds_dir / "airhorn.mp3"
        sound_file.write_bytes(b"fake audio data")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", sound_file, category="memes", uploaded_by="stuart#1234")

        result = store.get("airhorn")
        assert result is not None
        assert result["file"] == str(sound_file)
        assert result["category"] == "memes"
        assert result["uploaded_by"] == "stuart#1234"
        assert result["play_count"] == 0
        assert "uploaded_at" in result


class TestNameValidation:
    def _make_store(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        return SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )

    def _make_file(self, tmp_path):
        f = tmp_path / "sounds" / "test.mp3"
        f.write_bytes(b"fake audio")
        return f

    def test_rejects_name_with_spaces(self, tmp_path):
        store = self._make_store(tmp_path)
        with pytest.raises(ValueError, match="invalid"):
            store.add("air horn", self._make_file(tmp_path))

    def test_rejects_name_with_special_chars(self, tmp_path):
        store = self._make_store(tmp_path)
        with pytest.raises(ValueError, match="invalid"):
            store.add("air!horn", self._make_file(tmp_path))

    def test_rejects_name_too_long(self, tmp_path):
        store = self._make_store(tmp_path)
        with pytest.raises(ValueError, match="invalid"):
            store.add("a" * 33, self._make_file(tmp_path))

    def test_allows_hyphens_and_underscores(self, tmp_path):
        store = self._make_store(tmp_path)
        store.add("air-horn_2", self._make_file(tmp_path))
        assert store.get("air-horn_2") is not None

    def test_rejects_duplicate_name_case_insensitive(self, tmp_path):
        store = self._make_store(tmp_path)
        f = self._make_file(tmp_path)
        store.add("airhorn", f)
        with pytest.raises(ValueError, match="already exists"):
            store.add("AirHorn", f)


class TestRemove:
    def test_remove_deletes_metadata_and_file(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        sound_file = sounds_dir / "airhorn.mp3"
        sound_file.write_bytes(b"fake audio data")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", sound_file)
        store.remove("airhorn")

        assert store.get("airhorn") is None
        assert not sound_file.exists()

    def test_remove_nonexistent_raises(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        with pytest.raises(KeyError):
            store.remove("nope")


class TestRename:
    def test_rename_moves_metadata_keeps_file(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        sound_file = sounds_dir / "airhorn.mp3"
        sound_file.write_bytes(b"fake audio data")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", sound_file, category="memes")
        store.rename("airhorn", "klaxon")

        assert store.get("airhorn") is None
        assert store.get("klaxon") is not None
        assert store.get("klaxon")["file"] == str(sound_file)
        assert store.get("klaxon")["category"] == "memes"
        assert sound_file.exists()

    def test_rename_validates_new_name(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        sound_file = sounds_dir / "airhorn.mp3"
        sound_file.write_bytes(b"fake audio data")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", sound_file)
        with pytest.raises(ValueError, match="invalid"):
            store.rename("airhorn", "bad name!")


class TestListSounds:
    def test_list_all_sounds(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f1 = sounds_dir / "airhorn.mp3"
        f1.write_bytes(b"fake")
        f2 = sounds_dir / "rimshot.mp3"
        f2.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f1, category="memes")
        store.add("rimshot", f2, category="comedy")

        result = store.list_sounds()
        names = [s[0] for s in result]
        assert "airhorn" in names
        assert "rimshot" in names
        assert len(result) == 2

    def test_list_filtered_by_category(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f1 = sounds_dir / "airhorn.mp3"
        f1.write_bytes(b"fake")
        f2 = sounds_dir / "rimshot.mp3"
        f2.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f1, category="memes")
        store.add("rimshot", f2, category="comedy")

        result = store.list_sounds(category="memes")
        assert len(result) == 1
        assert result[0][0] == "airhorn"

    def test_categories_returns_distinct(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f1 = sounds_dir / "a.mp3"
        f1.write_bytes(b"fake")
        f2 = sounds_dir / "b.mp3"
        f2.write_bytes(b"fake")
        f3 = sounds_dir / "c.mp3"
        f3.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("a", f1, category="memes")
        store.add("b", f2, category="memes")
        store.add("c", f3, category="comedy")

        cats = store.categories()
        assert set(cats) == {"memes", "comedy"}


class TestSearch:
    def test_search_exact_prefix_ranked_first(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        for name in ["airhorn", "air-raid", "foghorn", "airbag"]:
            f = sounds_dir / f"{name}.mp3"
            f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        for name in ["airhorn", "air-raid", "foghorn", "airbag"]:
            store.add(name, sounds_dir / f"{name}.mp3")

        results = store.search("air")
        names = [r[0] for r in results]
        # All "air*" names should come back; "foghorn" should not
        assert "airhorn" in names
        assert "air-raid" in names
        assert "airbag" in names
        assert "foghorn" not in names

    def test_search_substring_match(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        for name in ["airhorn", "foghorn", "rimshot"]:
            f = sounds_dir / f"{name}.mp3"
            f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        for name in ["airhorn", "foghorn", "rimshot"]:
            store.add(name, sounds_dir / f"{name}.mp3")

        results = store.search("horn")
        names = [r[0] for r in results]
        assert "airhorn" in names
        assert "foghorn" in names
        assert "rimshot" not in names

    def test_search_case_insensitive(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f)

        results = store.search("AIR")
        assert len(results) >= 1
        assert results[0][0] == "airhorn"

    def test_search_empty_query_returns_all(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f)

        results = store.search("")
        assert len(results) == 1


class TestPlayCount:
    def test_increment_play_count(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f)
        assert store.get("airhorn")["play_count"] == 0

        store.increment_play_count("airhorn")
        assert store.get("airhorn")["play_count"] == 1

        store.increment_play_count("airhorn")
        store.increment_play_count("airhorn")
        assert store.get("airhorn")["play_count"] == 3

    def test_increment_nonexistent_raises(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        with pytest.raises(KeyError):
            store.increment_play_count("nope")


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake audio data")
        metadata_path = tmp_path / "sounds.json"

        store = SoundStore(metadata_path=metadata_path, sounds_dir=sounds_dir)
        store.add("airhorn", f, category="memes", uploaded_by="stuart#1234")
        store.increment_play_count("airhorn")
        store.save()

        # Load into a new store instance
        store2 = SoundStore(metadata_path=metadata_path, sounds_dir=sounds_dir)
        result = store2.get("airhorn")
        assert result is not None
        assert result["file"] == str(f)
        assert result["category"] == "memes"
        assert result["uploaded_by"] == "stuart#1234"
        assert result["play_count"] == 1

    def test_load_nonexistent_file_starts_empty(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        assert store.list_sounds() == []

    def test_save_creates_valid_json_with_version(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")
        metadata_path = tmp_path / "sounds.json"

        store = SoundStore(metadata_path=metadata_path, sounds_dir=sounds_dir)
        store.add("airhorn", f)
        store.save()

        data = json.loads(metadata_path.read_text())
        assert "sounds" in data
        assert "version" in data
        assert data["version"] == 2
        assert "airhorn" in data["sounds"]

    def test_replace_sounds_swaps_in_memory_state(self, tmp_path):
        """replace_sounds is the public hook used by the migration runner
        to swap the store's in-memory dict without poking _sounds directly.
        """
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "old.mp3"
        f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("old", f)
        assert store.get("old") is not None

        new_sounds = {
            "new": {
                "file": "/tmp/new.mp3",
                "category": None,
                "uploaded_by": "u#1",
                "uploaded_at": "2025-01-01T00:00:00+00:00",
                "play_count": 0,
                "tags": ["alpha"],
            }
        }
        store.replace_sounds(new_sounds)

        assert store.get("old") is None
        assert store.get("new") is not None
        assert store.get("new")["tags"] == ["alpha"]

    def test_raw_sounds_returns_underlying_dict(self, tmp_path):
        """raw_sounds is the read-side companion to replace_sounds."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f)
        raw = store.raw_sounds()
        assert "airhorn" in raw
        assert raw["airhorn"]["file"] == str(f)

    def test_replace_sounds_persists_after_save(self, tmp_path):
        """Round-trip: replace then save then load — replacement survives."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        metadata_path = tmp_path / "sounds.json"
        store = SoundStore(metadata_path=metadata_path, sounds_dir=sounds_dir)
        store.replace_sounds(
            {
                "new": {
                    "file": "/tmp/new.mp3",
                    "category": None,
                    "uploaded_by": "u#1",
                    "uploaded_at": "2025-01-01T00:00:00+00:00",
                    "play_count": 0,
                    "tags": ["alpha"],
                }
            }
        )
        store.save()

        store2 = SoundStore(metadata_path=metadata_path, sounds_dir=sounds_dir)
        assert store2.get("new") is not None
        assert store2.get("new")["tags"] == ["alpha"]


class TestFolderScan:
    def test_scan_imports_untracked_files(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        (sounds_dir / "airhorn.mp3").write_bytes(b"fake")
        (sounds_dir / "rimshot.wav").write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.scan_folder()

        assert store.get("airhorn") is not None
        assert store.get("rimshot") is not None
        assert store.get("airhorn")["category"] is None

    def test_scan_infers_category_from_subfolder(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        memes_dir = sounds_dir / "memes"
        memes_dir.mkdir()
        (memes_dir / "airhorn.mp3").write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.scan_folder()

        result = store.get("airhorn")
        assert result is not None
        assert result["category"] == "memes"

    def test_scan_skips_already_tracked(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add("airhorn", f, category="custom")
        store.scan_folder()

        # Category should remain "custom", not be overwritten
        assert store.get("airhorn")["category"] == "custom"

    def test_scan_handles_duplicate_filenames_in_subfolders(self, tmp_path):
        """If memes/airhorn.mp3 and sfx/airhorn.mp3 both exist, only first is imported."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        memes = sounds_dir / "memes"
        memes.mkdir()
        sfx = sounds_dir / "sfx"
        sfx.mkdir()
        (memes / "airhorn.mp3").write_bytes(b"fake")
        (sfx / "airhorn.mp3").write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.scan_folder()

        # Should have imported one, not crashed
        assert store.get("airhorn") is not None

    def test_scan_skips_file_tracked_under_different_path_form(self, tmp_path):
        """scan_folder should not re-import a file stored with a different path string form.

        If the file is tracked under a relative path like 'sounds/airhorn.mp3'
        but scan_folder sees the absolute path, it should recognize they're the same file.
        """
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        sound_file = sounds_dir / "airhorn.mp3"
        sound_file.write_bytes(b"fake")

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        # Add the sound with a custom name (different from stem) so name check doesn't shortcut
        store.add("my-horn", sound_file, category="custom")
        # Overwrite the stored file path to use the un-resolved form
        # (e.g., includes ../ or different casing on Windows)
        alt_path = sounds_dir / ".." / "sounds" / "airhorn.mp3"
        store._sounds["my-horn"]["file"] = str(alt_path)

        # scan_folder should recognize this file is already tracked
        store.scan_folder()

        # The file should NOT be re-imported under its stem name "airhorn"
        # because it's already tracked (just under a different path form)
        assert store.get("airhorn") is None
        assert len(store.list_sounds()) == 1


class TestTags:
    def _store_with_sound(self, tmp_path, name="airhorn"):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / f"{name}.mp3"
        f.write_bytes(b"fake")
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        store.add(name, f)
        return store

    def test_new_sound_starts_with_empty_tags(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        assert store.get("airhorn")["tags"] == []

    def test_add_tag_appends_to_list(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        assert store.get("airhorn")["tags"] == ["meme"]

    def test_add_tag_dedupes_on_double_add(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        store.add_tag("airhorn", "meme")
        assert store.get("airhorn")["tags"] == ["meme"]

    def test_add_tag_stores_sorted(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        store.add_tag("airhorn", "alpha")
        store.add_tag("airhorn", "zulu")
        assert store.get("airhorn")["tags"] == ["alpha", "meme", "zulu"]

    def test_add_tag_rejects_invalid_chars(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        with pytest.raises(ValueError, match="invalid"):
            store.add_tag("airhorn", "Bad Tag!")

    def test_add_tag_lowercases_input(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "MEME")
        assert store.get("airhorn")["tags"] == ["meme"]

    def test_add_tag_lowercases_mixed_case(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "Meme")
        assert store.get("airhorn")["tags"] == ["meme"]

    def test_add_tag_strips_whitespace(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "  meme  ")
        assert store.get("airhorn")["tags"] == ["meme"]

    def test_add_tag_rejects_too_long(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        with pytest.raises(ValueError, match="invalid"):
            store.add_tag("airhorn", "a" * 33)

    def test_add_tag_rejects_empty(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        with pytest.raises(ValueError, match="invalid"):
            store.add_tag("airhorn", "")

    def test_add_tag_accepts_alphanumeric_and_hyphen(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "my-server-2")
        assert "my-server-2" in store.get("airhorn")["tags"]

    def test_add_tag_unknown_sound_raises(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        with pytest.raises(KeyError):
            store.add_tag("nope", "meme")

    def test_remove_tag_removes_existing(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        store.add_tag("airhorn", "funny")
        store.remove_tag("airhorn", "meme")
        assert store.get("airhorn")["tags"] == ["funny"]

    def test_remove_tag_unknown_tag_raises_value_error(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        with pytest.raises(ValueError, match="not present"):
            store.remove_tag("airhorn", "nope")

    def test_remove_tag_unknown_sound_raises_key_error(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        with pytest.raises(KeyError, match="not found"):
            store.remove_tag("nope", "meme")

    def test_remove_tag_lowercases_input(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        # User passes uppercase; should still match the canonical lowercase tag
        store.remove_tag("airhorn", "MEME")
        assert store.get("airhorn")["tags"] == []

    def test_list_tags_for_sound(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        store.add_tag("airhorn", "funny")
        assert store.list_tags("airhorn") == ["funny", "meme"]

    def test_list_tags_unknown_sound_raises(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        with pytest.raises(KeyError):
            store.list_tags("nope")

    def test_global_tags_returns_counts_sorted_desc(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        for n in ["a", "b", "c"]:
            f = sounds_dir / f"{n}.mp3"
            f.write_bytes(b"fake")
        store = SoundStore(metadata_path=tmp_path / "sounds.json", sounds_dir=sounds_dir)
        for n in ["a", "b", "c"]:
            store.add(n, sounds_dir / f"{n}.mp3")
        store.add_tag("a", "meme")
        store.add_tag("a", "funny")
        store.add_tag("b", "meme")
        store.add_tag("b", "funny")
        store.add_tag("c", "meme")

        result = store.global_tags()
        # meme: 3, funny: 2 — sorted by count desc
        assert result == [("meme", 3), ("funny", 2)]

    def test_global_tags_returns_empty_when_no_tags(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        assert store.global_tags() == []

    def test_list_sounds_filtered_by_tag(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        for n in ["a", "b", "c"]:
            f = sounds_dir / f"{n}.mp3"
            f.write_bytes(b"fake")
        store = SoundStore(metadata_path=tmp_path / "sounds.json", sounds_dir=sounds_dir)
        for n in ["a", "b", "c"]:
            store.add(n, sounds_dir / f"{n}.mp3")
        store.add_tag("a", "meme")
        store.add_tag("c", "meme")

        result = store.list_sounds(tag="meme")
        names = [s[0] for s in result]
        assert names == ["a", "c"]

    def test_list_sounds_with_no_tag_filter_returns_all(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        for n in ["a", "b"]:
            f = sounds_dir / f"{n}.mp3"
            f.write_bytes(b"fake")
        store = SoundStore(metadata_path=tmp_path / "sounds.json", sounds_dir=sounds_dir)
        for n in ["a", "b"]:
            store.add(n, sounds_dir / f"{n}.mp3")
        store.add_tag("a", "meme")
        # No filter → both
        result = store.list_sounds()
        assert len(result) == 2

    def test_save_writes_version_2(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.save()
        data = json.loads((tmp_path / "sounds.json").read_text())
        assert data["version"] == 2

    def test_save_persists_tags(self, tmp_path):
        store = self._store_with_sound(tmp_path)
        store.add_tag("airhorn", "meme")
        store.add_tag("airhorn", "funny")
        store.save()

        # Reload
        store2 = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=tmp_path / "sounds",
        )
        assert store2.get("airhorn")["tags"] == ["funny", "meme"]


class TestV1BackCompat:
    def test_loads_v1_file_without_tags(self, tmp_path):
        """A v1 sounds.json file (no tags) must load and every entry gets tags: []."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        f = sounds_dir / "airhorn.mp3"
        f.write_bytes(b"fake")

        v1_data = {
            "version": 1,
            "sounds": {
                "airhorn": {
                    "file": str(f),
                    "category": "memes",
                    "uploaded_by": "stuart#1234",
                    "uploaded_at": "2025-01-01T00:00:00+00:00",
                    "play_count": 5,
                },
                "rimshot": {
                    "file": str(sounds_dir / "rimshot.mp3"),
                    "category": None,
                    "uploaded_by": "user#0001",
                    "uploaded_at": "2025-01-02T00:00:00+00:00",
                    "play_count": 0,
                },
            },
        }
        (tmp_path / "sounds.json").write_text(json.dumps(v1_data))

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )

        # Both entries should be loaded with empty tags
        assert store.get("airhorn")["tags"] == []
        assert store.get("rimshot")["tags"] == []
        # Existing fields preserved
        assert store.get("airhorn")["category"] == "memes"
        assert store.get("airhorn")["play_count"] == 5
        assert store.get("airhorn")["uploaded_by"] == "stuart#1234"

    def test_v1_store_reports_version_for_migration(self, tmp_path):
        """The store must expose the startup version so the migration code can decide to run."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        v1_data = {"version": 1, "sounds": {}}
        (tmp_path / "sounds.json").write_text(json.dumps(v1_data))

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        assert store.startup_version == 1

    def test_new_store_reports_current_version(self, tmp_path):
        """A fresh store (no file) reports the current schema version (2)."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        assert store.startup_version == 2

    def test_startup_version_not_mutated_by_save(self, tmp_path):
        """save() must not touch startup_version — it is a load-time snapshot.

        The migration gate depends on this invariant: if save() flipped the
        in-memory startup version, a setup_hook save between load() and
        on_ready would silently close the migration gate and strand every
        v1 user with empty tags.
        """
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        v1_data = {"version": 1, "sounds": {}}
        (tmp_path / "sounds.json").write_text(json.dumps(v1_data))

        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        assert store.startup_version == 1

        store.save()

        # startup_version must NOT have moved to 2.
        assert store.startup_version == 1


class TestMigrationPureFunction:
    """Pure-function migration: v1 store dict + guild→sounds mapping → v2 store dict.

    The mapping is supplied by the caller; no Discord API is involved here.
    """

    def _v1(self, sounds: dict) -> dict:
        return {"version": 1, "sounds": sounds}

    def _entry(self, **overrides) -> dict:
        base = {
            "file": "/tmp/x.mp3",
            "category": None,
            "uploaded_by": "u#1",
            "uploaded_at": "2025-01-01T00:00:00+00:00",
            "play_count": 0,
        }
        base.update(overrides)
        return base

    def test_zero_guild_match_leaves_tags_empty(self):
        v1 = self._v1({"airhorn": self._entry()})
        guild_map: dict[str, set[str]] = {
            "alpha": {"rimshot"},
            "beta": {"klaxon"},
        }
        v2 = migrate_v1_to_v2(v1, guild_map)

        assert v2["version"] == 2
        assert v2["sounds"]["airhorn"]["tags"] == []

    def test_one_guild_match_applies_one_tag(self):
        v1 = self._v1({"airhorn": self._entry()})
        guild_map = {
            "alpha": {"airhorn"},
            "beta": {"klaxon"},
        }
        v2 = migrate_v1_to_v2(v1, guild_map)

        assert v2["sounds"]["airhorn"]["tags"] == ["alpha"]

    def test_multi_guild_match_applies_multiple_tags(self):
        v1 = self._v1({"airhorn": self._entry()})
        guild_map = {
            "alpha": {"airhorn"},
            "beta": {"airhorn"},
            "gamma": {"airhorn"},
        }
        v2 = migrate_v1_to_v2(v1, guild_map)

        assert v2["sounds"]["airhorn"]["tags"] == ["alpha", "beta", "gamma"]

    def test_migration_preserves_existing_fields(self):
        v1 = self._v1({
            "airhorn": self._entry(
                file="/data/airhorn.mp3",
                category="memes",
                uploaded_by="stuart#1234",
                play_count=42,
            )
        })
        guild_map = {"alpha": {"airhorn"}}
        v2 = migrate_v1_to_v2(v1, guild_map)

        e = v2["sounds"]["airhorn"]
        assert e["file"] == "/data/airhorn.mp3"
        assert e["category"] == "memes"
        assert e["uploaded_by"] == "stuart#1234"
        assert e["play_count"] == 42
        assert e["tags"] == ["alpha"]

    def test_migration_does_not_mutate_input(self):
        v1 = self._v1({"airhorn": self._entry()})
        guild_map = {"alpha": {"airhorn"}}
        original_v1 = json.loads(json.dumps(v1))  # deep copy snapshot

        migrate_v1_to_v2(v1, guild_map)

        assert v1 == original_v1, "migration must not mutate input v1 dict"

    def test_migration_handles_pre_existing_tags_field(self):
        """If a v1 entry somehow already has tags, the migration appends to them."""
        v1 = self._v1({
            "airhorn": self._entry(tags=["pre-existing"])
        })
        guild_map = {"alpha": {"airhorn"}}
        v2 = migrate_v1_to_v2(v1, guild_map)

        assert v2["sounds"]["airhorn"]["tags"] == ["alpha", "pre-existing"]

    def test_migration_returns_v2_marker(self):
        v1 = self._v1({})
        v2 = migrate_v1_to_v2(v1, {})
        assert v2["version"] == 2

    def test_migration_dedupes_overlap_with_existing_tags(self):
        v1 = self._v1({"airhorn": self._entry(tags=["alpha"])})
        guild_map = {"alpha": {"airhorn"}}
        v2 = migrate_v1_to_v2(v1, guild_map)
        assert v2["sounds"]["airhorn"]["tags"] == ["alpha"]


class TestFindByPath:
    """Path-ownership lookup, hoisted from the Soundboard cog so the web
    panel's upload route can use the same no-clobber guard as /addsound."""

    def _make_store(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        return SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        ), sounds_dir

    def test_returns_owner_name_for_tracked_path(self, tmp_path):
        store, sounds_dir = self._make_store(tmp_path)
        path = sounds_dir / "alpha.mp3"
        path.write_bytes(b"x")
        store.add("alpha", path)

        assert store.find_by_path(path) == "alpha"

    def test_returns_none_for_untracked_path(self, tmp_path):
        store, sounds_dir = self._make_store(tmp_path)
        path = sounds_dir / "alpha.mp3"
        path.write_bytes(b"x")
        store.add("alpha", path)

        assert store.find_by_path(sounds_dir / "other.mp3") is None

    def test_resolves_relative_vs_absolute_mismatch(self, tmp_path, monkeypatch):
        store, sounds_dir = self._make_store(tmp_path)
        path = sounds_dir / "alpha.mp3"
        path.write_bytes(b"x")
        store.add("alpha", path.resolve())

        monkeypatch.chdir(sounds_dir)
        assert store.find_by_path(Path("alpha.mp3")) == "alpha"

    def test_finds_match_among_multiple_entries(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(metadata_path=tmp_path / "sounds.json", sounds_dir=sounds_dir)
        for name in ("one", "two", "three"):
            path = sounds_dir / f"{name}.mp3"
            path.write_bytes(b"x")
            store.add(name, path)

        assert store.find_by_path(sounds_dir / "two.mp3") == "two"

    def test_does_not_raise_on_unusual_paths(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(metadata_path=tmp_path / "sounds.json", sounds_dir=sounds_dir)

        assert store.find_by_path(Path("")) is None
        assert store.find_by_path(Path("does/not/exist.mp3")) is None

    def test_missing_file_still_matches_entry(self, tmp_path):
        """A dangling store entry (file manually deleted) still owns its
        path — an upload landing there would corrupt the entry."""
        store, sounds_dir = self._make_store(tmp_path)
        path = sounds_dir / "ghost.mp3"
        path.write_bytes(b"x")
        store.add("ghost", path)
        path.unlink()

        assert store.find_by_path(path) == "ghost"


class TestConcurrentSave:
    def test_parallel_saves_do_not_collide_or_corrupt(self, tmp_path):
        """The web panel (issue #1) runs its handlers in a threadpool
        while the bot's 60s save-loop writes from the event-loop thread.
        Every save() writes the same .tmp path, so unserialized writers
        can collide on the os.replace (PermissionError on Windows) or
        interleave partial JSON. save() must be safe to call from any
        thread."""
        import threading

        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        f = sounds_dir / "a.mp3"
        f.write_bytes(b"x")
        store.add("a", f)

        errors: list[Exception] = []

        def hammer():
            try:
                for _ in range(200):
                    store.save()
            except Exception as exc:  # noqa: BLE001 - recorded for assert
                errors.append(exc)

        threads = [threading.Thread(target=hammer) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        # The final file must be complete, valid JSON.
        data = json.loads((tmp_path / "sounds.json").read_text())
        assert "a" in data["sounds"]

    def test_mutation_during_save_and_iteration_is_safe(self, tmp_path):
        """The web panel mutates the store from FastAPI's threadpool
        while the bot's event-loop thread iterates it (60s save loop,
        autocomplete via search/list_sounds). An unserialized dict
        insert/delete during iteration raises 'dictionary changed size
        during iteration' — and an unhandled exception in a
        discord.ext.tasks loop stops that loop permanently."""
        import sys
        import threading

        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        # Enough entries that iteration spans a real window, plus an
        # aggressive GIL switch interval so the interleaving that takes
        # days to hit in production happens within this test.
        for i in range(1000):
            store.add(f"s{i}", sounds_dir / f"s{i}.mp3")
        switch_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        self._run_hammer(store, sounds_dir)
        sys.setswitchinterval(switch_interval)

    def _run_hammer(self, store, sounds_dir):
        import threading

        errors: list[Exception] = []
        stop = threading.Event()

        def mutator():
            try:
                i = 1000
                while not stop.is_set():
                    # No file on disk needed: add() records the path
                    # without touching it, and remove() skips a missing
                    # file — keeps the mutation loop hot enough to hit
                    # the iteration window.
                    store.add(f"m{i}", sounds_dir / f"m{i}.mp3")
                    store.add_tag(f"m{i}", "hammer")
                    store.rename(f"m{i}", f"r{i}")
                    store.remove(f"r{i}")
                    i += 1
            except Exception as exc:  # noqa: BLE001 - recorded for assert
                errors.append(exc)

        def iterator():
            try:
                for _ in range(150):
                    store.save()
                    store.list_sounds(tag="hammer")
                    store.search("s")
                    store.global_tags()
                    store.find_by_path(sounds_dir / "s0.mp3")
            except Exception as exc:  # noqa: BLE001 - recorded for assert
                errors.append(exc)
            finally:
                stop.set()

        threads = [
            threading.Thread(target=mutator),
            threading.Thread(target=iterator),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []


class TestParseTags:
    def test_parses_comma_separated(self):
        assert set(parse_tags("meme,funny,dave")) == {"dave", "funny", "meme"}

    def test_strips_whitespace(self):
        assert set(parse_tags("meme , funny , dave")) == {"dave", "funny", "meme"}

    def test_dedupes(self):
        assert set(parse_tags("meme,meme,funny")) == {"funny", "meme"}

    def test_empty_string_returns_empty_list(self):
        assert parse_tags("") == []

    def test_none_returns_empty_list(self):
        assert parse_tags(None) == []

    def test_skips_empty_elements(self):
        # Trailing comma, double commas
        assert set(parse_tags("meme,,funny,")) == {"funny", "meme"}

    def test_lowercases(self):
        assert set(parse_tags("MEME,Funny")) == {"funny", "meme"}

    def test_rejects_invalid_element(self):
        with pytest.raises(ValueError, match="invalid"):
            parse_tags("meme,bad tag!")

    def test_rejects_too_long_element(self):
        with pytest.raises(ValueError, match="invalid"):
            parse_tags("meme," + "a" * 33)


class TestEmojiBindings:
    def _make_store(self, tmp_path):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir(exist_ok=True)
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        for name in ("airhorn", "bruh"):
            f = sounds_dir / f"{name}.mp3"
            f.write_bytes(b"fake audio")
            store.add(name, f)
        return store

    GUILD = 1234

    def test_bind_and_get(self, tmp_path):
        store = self._make_store(tmp_path)
        previous = store.bind_emoji(self.GUILD, "🎺", "airhorn")
        assert previous is None
        assert store.get_emoji_binding(self.GUILD, "🎺") == "airhorn"

    def test_bind_normalizes_sound_name_case(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "🎺", "AirHorn")
        assert store.get_emoji_binding(self.GUILD, "🎺") == "airhorn"

    def test_bind_unknown_sound_raises(self, tmp_path):
        store = self._make_store(tmp_path)
        with pytest.raises(KeyError, match="not found"):
            store.bind_emoji(self.GUILD, "🎺", "ghost")

    def test_rebind_overwrites_and_returns_previous(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "🎺", "airhorn")
        previous = store.bind_emoji(self.GUILD, "🎺", "bruh")
        assert previous == "airhorn"
        assert store.get_emoji_binding(self.GUILD, "🎺") == "bruh"

    def test_bindings_are_guild_scoped(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(1111, "🎺", "airhorn")
        store.bind_emoji(2222, "🎺", "bruh")
        assert store.get_emoji_binding(1111, "🎺") == "airhorn"
        assert store.get_emoji_binding(2222, "🎺") == "bruh"
        assert store.get_emoji_binding(3333, "🎺") is None

    def test_unbind_returns_sound_and_clears(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "🎺", "airhorn")
        assert store.unbind_emoji(self.GUILD, "🎺") == "airhorn"
        assert store.get_emoji_binding(self.GUILD, "🎺") is None

    def test_unbind_unknown_emoji_raises(self, tmp_path):
        store = self._make_store(tmp_path)
        with pytest.raises(KeyError, match="not bound"):
            store.unbind_emoji(self.GUILD, "🎺")

    def test_list_bindings_sorted_by_sound(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "💀", "bruh")
        store.bind_emoji(self.GUILD, "🎺", "airhorn")
        assert store.list_emoji_bindings(self.GUILD) == [
            ("🎺", "airhorn"),
            ("💀", "bruh"),
        ]

    def test_list_bindings_empty_guild(self, tmp_path):
        store = self._make_store(tmp_path)
        assert store.list_emoji_bindings(self.GUILD) == []

    def test_remove_sound_cascades_to_bindings_across_guilds(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(1111, "🎺", "airhorn")
        store.bind_emoji(2222, "📯", "airhorn")
        store.bind_emoji(2222, "💀", "bruh")
        store.remove("airhorn")
        assert store.get_emoji_binding(1111, "🎺") is None
        assert store.get_emoji_binding(2222, "📯") is None
        # Unrelated binding untouched
        assert store.get_emoji_binding(2222, "💀") == "bruh"

    def test_rename_sound_follows_binding(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "🎺", "airhorn")
        store.rename("airhorn", "trumpet")
        assert store.get_emoji_binding(self.GUILD, "🎺") == "trumpet"

    def test_custom_emoji_key_round_trips(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "<:pog:112233>", "airhorn")
        assert store.get_emoji_binding(self.GUILD, "<:pog:112233>") == "airhorn"

    def test_bindings_persist_across_save_and_load(self, tmp_path):
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "🎺", "airhorn")
        store.save()

        reloaded = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=tmp_path / "sounds",
        )
        assert reloaded.get_emoji_binding(self.GUILD, "🎺") == "airhorn"

    def test_load_file_without_bindings_key(self, tmp_path):
        """Metadata written before this feature has no emoji_bindings key."""
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        (tmp_path / "sounds.json").write_text(
            json.dumps({"sounds": {}, "version": 2})
        )
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        assert store.list_emoji_bindings(self.GUILD) == []

    def test_empty_guild_dict_pruned_after_remove(self, tmp_path):
        """remove() drops a guild's dict entirely once its last binding dies,
        keeping the persisted JSON free of empty husks."""
        store = self._make_store(tmp_path)
        store.bind_emoji(self.GUILD, "🎺", "airhorn")
        store.remove("airhorn")
        store.save()
        data = json.loads((tmp_path / "sounds.json").read_text())
        assert data["emoji_bindings"] == {}


class TestPlayStats:
    def _make_store_with_plays(self, tmp_path, plays: dict[str, int]):
        sounds_dir = tmp_path / "sounds"
        sounds_dir.mkdir()
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=sounds_dir,
        )
        for name, count in plays.items():
            f = sounds_dir / f"{name}.mp3"
            f.write_bytes(b"x")
            store.add(name, f)
            for _ in range(count):
                store.increment_play_count(name)
        return store

    def test_empty_library(self, tmp_path):
        store = self._make_store_with_plays(tmp_path, {})
        assert store.play_stats() == (0, [])

    def test_totals_and_ordering_with_name_tiebreak(self, tmp_path):
        store = self._make_store_with_plays(
            tmp_path, {"bravo": 3, "alpha": 3, "charlie": 7}
        )
        total, top = store.play_stats()
        assert total == 13
        assert top == [("charlie", 7), ("alpha", 3), ("bravo", 3)]

    def test_never_played_excluded_from_top(self, tmp_path):
        store = self._make_store_with_plays(tmp_path, {"silent": 0, "hit": 2})
        total, top = store.play_stats()
        assert total == 2
        assert top == [("hit", 2)]

    def test_top_n_cap(self, tmp_path):
        store = self._make_store_with_plays(
            tmp_path, {f"s{i:02d}": i + 1 for i in range(12)}
        )
        _, top = store.play_stats(top_n=10)
        assert len(top) == 10
        assert top[0] == ("s11", 12)


class TestRecentSounds:
    def _make_store(self, tmp_path, dates: dict):
        store = SoundStore(
            metadata_path=tmp_path / "sounds.json",
            sounds_dir=tmp_path / "sounds",
        )
        for name, uploaded_at in dates.items():
            store.add(name, tmp_path / "sounds" / f"{name}.mp3")
            store.get(name)["uploaded_at"] = uploaded_at
        return store

    def test_empty_library(self, tmp_path):
        assert self._make_store(tmp_path, {}).recent_sounds() == []

    def test_newest_first_with_name_tiebreak(self, tmp_path):
        store = self._make_store(tmp_path, {
            "old": "2026-01-01T00:00:00+00:00",
            "bravo": "2026-03-01T00:00:00+00:00",
            "alpha": "2026-03-01T00:00:00+00:00",
        })
        recent = store.recent_sounds()
        assert [name for name, _ in recent] == ["alpha", "bravo", "old"]
        assert recent[2][1] == datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_top_n_cap(self, tmp_path):
        store = self._make_store(tmp_path, {
            f"s{i:02d}": f"2026-01-{i + 1:02d}T00:00:00+00:00" for i in range(12)
        })
        recent = store.recent_sounds()
        assert len(recent) == 10
        assert recent[0][0] == "s11"

    def test_unusable_dates_are_skipped(self, tmp_path):
        store = self._make_store(tmp_path, {
            "good": "2026-01-01T00:00:00+00:00",
            "null": None,
            "garbage": "yesterday-ish",
            "absent": "",
        })
        del store.get("absent")["uploaded_at"]
        assert [name for name, _ in store.recent_sounds()] == ["good"]

    def test_date_without_timezone_is_read_as_utc(self, tmp_path):
        """A hand-edited naive date must not break sorting against aware ones."""
        store = self._make_store(tmp_path, {
            "naive": "2026-02-01T00:00:00",
            "aware": "2026-01-01T00:00:00+00:00",
        })
        assert store.recent_sounds()[0] == (
            "naive", datetime(2026, 2, 1, tzinfo=timezone.utc)
        )

    def test_rename_keeps_the_added_date(self, tmp_path):
        store = self._make_store(tmp_path, {
            "old": "2026-01-01T00:00:00+00:00",
            "new": "2026-02-01T00:00:00+00:00",
        })
        store.rename("old", "renamed")
        assert [name for name, _ in store.recent_sounds()] == ["new", "renamed"]
