import httpx
import respx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.music import MusicSearchService
from app.utils.music import (
    album_match_position,
    artist_matches,
    codec_from_files,
    display_name,
)

MB = 1024 * 1024


def settings(tmp_path, **overrides):
    values = {
        "testing": True,
        "data_dir": tmp_path,
        "airdcpp_url": "http://airdcpp",
        "search_poll_interval": 0.1,
        "search_timeout": 2,
        "search_stable_cycles": 1,
        "music_enabled": True,
        "download_categories": "radarr,sonarr,lidarr",
    }
    values.update(overrides)
    return Settings(**values)


def directory(item_id, name, path, size_mb=300, cid="CID1", files=10):
    return {
        "id": item_id,
        "name": name,
        "path": path,
        "size": size_mb * MB,
        "hits": 1,
        "time": 1_700_000_000,
        "type": {"id": "directory", "files": files, "directories": 0},
        "users": {"count": 1, "user": {"cid": cid, "hub_url": "adcs://hub:1"}},
    }


# --- utilidades de texto


def test_album_match_requires_word_boundaries_and_known_prefix():
    assert album_match_position("Ten", "Ten (1991) [FLAC]", "Pearl Jam") == 0
    assert album_match_position("Ten", "Pearl Jam - Ten", "Pearl Jam") == 0
    assert album_match_position("Ten", "1991 - Ten", "Pearl Jam") == 1
    assert album_match_position("Ten", "Ten Summoner's Tales", "Sting") is None
    assert album_match_position("Ten", "Greatest Hits Ten", "Pearl Jam") is None
    assert album_match_position("Master of Puppets", "Metallica - Master Of Puppets (Remastered)", "Metallica") == 0
    assert album_match_position("Back in Black", "AC-DC - Back In Black - 1980", "AC/DC") == 0
    # Álbum homónimo: en "Metallica - Load" el álbum es "Load".
    assert album_match_position("Metallica", "Metallica - Load", "Metallica") is None
    assert album_match_position("Metallica", "Metallica - Metallica (Remastered)", "Metallica") == 0
    assert album_match_position("Metallica", "1991 - Metallica", "Metallica") == 1
    assert album_match_position("Motomami", "MOTOMAMI Deluxe", "Rosalía") == 0
    assert album_match_position("Hybrid Theory", "Hybrid Theory Live Around The World", "Linkin Park") is None
    assert album_match_position("Hybrid Theory", "Hybrid Theory (Live at Download 2014)", "Linkin Park") == 0
    # Casos reales del hub: scene con guiones bajos, Artista (Año) - Otro Álbum, y prefijos CD/LP.
    assert (
        album_match_position(
            "Master of Puppets", "metallica-master_of_puppets-24-96-web-flac-remastered-2017-obzen", "Metallica"
        )
        == 0
    )
    assert album_match_position("Metallica", "Metallica (1984) - Ride The Lightning [FLAC]", "Metallica") is None
    assert album_match_position("Metallica", "1986 Metallica - Master of Puppets (Remastered)", "Metallica") is None
    assert (
        album_match_position(
            "Metallica",
            "Metallica. [2004] Say Your Prayers Little One - The String Quartet Tribute To Metallica",
            "Metallica",
        )
        is None
    )
    assert (
        album_match_position("Metallica", "metallica-2009-05-04_stockholm_swe-web-flac-2009-pmp", "Metallica") is None
    )
    assert album_match_position("A Night at the Opera", "CD 04 - A Night At The Opera", "Queen") == 2
    assert album_match_position("The Dark Side of the Moon", "LP 09 - The Dark Side Of The Moon", "Pink Floyd") == 2


def test_artist_matches_name_path_articles_and_compact_names():
    assert artist_matches("Metallica", "1991 - Metallica", "/Musica/Metallica/1991 - Metallica/") == (True, True)
    assert artist_matches("The Beatles", "Abbey Road", "/Music/Beatles, The/Abbey Road/") == (False, True)
    assert artist_matches("AC/DC", "Back in Black", "/Music/ACDC/Back in Black/") == (False, True)
    assert artist_matches("Rosalía", "Rosalia - Motomami", "/x/Rosalia - Motomami/") == (True, False)
    assert artist_matches("Sting", "Ten Summoner's Tales", "/Music/Pop/Ten Summoner's Tales/") == (False, False)


def test_display_name_adds_artist_year_and_codec_safely():
    assert display_name("1991 - Metallica", "Metallica", "FLAC") == "Metallica - Metallica (1991) [FLAC]"
    expected = "Metallica - Master of Puppets (1986) [FLAC]"
    assert display_name("1986 - Master of Puppets", "Metallica", "FLAC") == expected
    assert display_name("Back in Black", "AC/DC", "MP3") == "AC DC - Back in Black [MP3]"
    assert display_name("Pearl Jam - Ten [FLAC]", "Pearl Jam", "MP3") == "Pearl Jam - Ten [FLAC]"
    assert display_name("Ten (2009 Remaster)", "Pearl Jam", None) == "Pearl Jam - Ten (2009 Remaster)"
    # Casos vistos en hubs reales (prueba del 2026-12-20)
    assert display_name("0242 - Deep Purple - 1972 - Machine Head", "Deep Purple", None) == (
        "Deep Purple - Machine Head (1972)"
    )
    assert display_name("1986 - Metallica - Master of Puppets (Remastered)", "Metallica", "FLAC") == (
        "Metallica - Master of Puppets (Remastered) (1986) [FLAC]"
    )
    assert display_name("01. Linkin Park - Hybrid Theory (2000)", "Linkin Park", "FLAC") == (
        "Linkin Park - Hybrid Theory (2000) [FLAC]"
    )
    assert display_name("1. Master Of Puppets (Remastered)", "Metallica", None) == (
        "Metallica - Master Of Puppets (Remastered)"
    )
    assert display_name("1984", "Van Halen", "FLAC") == "Van Halen - 1984 [FLAC]"
    assert display_name("1986 Metallica - Master of Puppets (Remastered)", "Metallica", None) == (
        "Metallica - Master of Puppets (Remastered) (1986)"
    )
    assert display_name("(1986) Master Of Puppets (Remastered Deluxe Edition)", "Metallica", None) == (
        "Metallica - Master Of Puppets (Remastered Deluxe Edition) (1986)"
    )
    assert display_name("1986.Master of Puppets", "Metallica", None) == "Metallica - Master of Puppets (1986)"
    assert display_name("1989 (Taylor's Version)", "Taylor Swift", None) == "Taylor Swift - 1989 (Taylor's Version)"
    assert display_name("Metallica - 1986 - Master Of Puppets [Japan Edition]", "Metallica", "FLAC") == (
        "Metallica - Master Of Puppets (1986) [Japan Edition] [FLAC]"
    )
    assert display_name("2008-La ley innata (Album)", "Extremoduro", "FLAC") == (
        "Extremoduro - La ley innata (Album) (2008) [FLAC]"
    )
    assert display_name("1991. Nevermind", "Nirvana", None) == "Nirvana - Nevermind (1991)"
    assert display_name("2008 La Ley Innata", "Extremoduro", None) == "Extremoduro - La Ley Innata (2008)"
    assert display_name("04 -Back In Black", "AC/DC", None) == "AC DC - Back In Black"
    assert display_name("08 The Dark Side Of The Moon", "Pink Floyd", None) == "Pink Floyd - The Dark Side Of The Moon"


def test_codec_from_files_counts_tracks_and_videos():
    names = ["01 - Intro.flac", "02 - Song.flac", "cover.jpg", "03 - Bonus.mp3", "album.cue"]
    assert codec_from_files(names) == ("FLAC", 3, 0)
    assert codec_from_files(["live.mkv", "live.vob"]) == (None, 0, 2)
    assert codec_from_files(["a.opus"]) == ("Opus", 1, 0)


# --- filtro


def test_music_filter_rejects_wrong_album_artist_video_discography_and_size():
    raw = [
        directory(1, "Ten [FLAC]", "/Music/Pearl Jam/Ten [FLAC]/"),
        directory(2, "Ten Summoner's Tales", "/Music/Sting/Ten Summoner's Tales/"),
        directory(3, "Ten", "/Music/Other Band/Ten/"),
        directory(4, "Pearl Jam - Ten Live 1080p", "/Video/Pearl Jam - Ten Live 1080p/", size_mb=4000),
        directory(5, "Pearl Jam - Discography", "/Music/Pearl Jam - Discography/", size_mb=9000),
        directory(6, "Pearl Jam - Ten", "/Music/Pearl Jam - Ten/", size_mb=1),
        {**directory(7, "Ten.flac", "/Music/Pearl Jam/Ten.flac"), "type": {"id": "file"}},
        directory(8, "Pearl Jam - Ten (Deluxe)", "/Music/Pearl Jam - Ten (Deluxe)/"),
    ]
    accepted = MusicSearchService.filter_and_score(raw, None, "Pearl Jam", "Ten")
    assert [item["id"] for _, item in sorted(accepted, key=lambda entry: -entry[0])] == [8, 1]


def test_music_variants_skip_short_generic_album_alone():
    assert MusicSearchService.variants(None, "Pearl Jam", "Ten") == ["Pearl Jam Ten"]
    assert MusicSearchService.variants(None, "Rosalía", "Motomami") == [
        "Rosalía Motomami",
        "Rosalia Motomami",
        "Motomami",
    ]
    assert MusicSearchService.variants("metallica 1991", None, None) == ["metallica 1991"]
    assert MusicSearchService.variants(None, "AC/DC", "Back in Black") == [
        "ACDC Back in Black",
        "AC DC Back in Black",
        "Back in Black",
    ]


def test_music_filter_rejects_self_titled_artist_root_and_covers_dirs():
    raw = [
        {
            **directory(1, "Metallica", "/Musica/Discografias/Metallica/", size_mb=11000),
            "type": {"id": "directory", "files": 120, "directories": 12},
        },
        directory(2, "Metallica (1991)", "/Share/Musica/Metallica/Metallica (1991)/", size_mb=444),
        directory(
            3,
            "The Dark Side of the Moon [SMAS-11163]",
            "/Musica/PINK FLOYD/[Covers]/The Dark Side of the Moon [SMAS-11163]/",
            size_mb=193,
        ),
    ]
    accepted = MusicSearchService.filter_and_score(raw, None, "Metallica", "Metallica")
    assert [item["id"] for _, item in accepted] == [2]
    assert MusicSearchService.filter_and_score([raw[2]], None, "Pink Floyd", "The Dark Side of the Moon") == []


# --- API


def test_caps_advertise_music_only_when_enabled(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        caps = client.get("/torznab/api", params={"t": "caps"}).text
        assert '<music-search available="yes" supportedParams="q,artist,album"' in caps
        assert 'id="3000"' in caps
    with TestClient(create_app(settings(tmp_path, music_enabled=False))) as client:
        caps = client.get("/torznab/api", params={"t": "caps"}).text
        assert '<music-search available="no"' in caps
        assert 'id="3000"' not in caps
        bad = client.get("/torznab/api", params={"t": "music", "artist": "Metallica"})
        assert bad.status_code == 400
        assert 'code="200"' in bad.text


def test_music_validation_result_uses_audio_category(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        response = client.get("/torznab/api", params={"t": "music", "cat": "3000,3010,3040"})
        assert response.status_code == 200
        assert 'name="category" value="3000"' in response.text
        assert "Resultado de validación" in response.text


def test_music_search_inspects_folder_names_result_and_downloads_folder(tmp_path):
    app = create_app(settings(tmp_path, search_min_accepted_results=1))
    calls = []
    with respx.mock:
        respx.post("http://airdcpp/api/v1/search").mock(return_value=httpx.Response(200, json={"id": 9}))

        def hub_search(request):
            calls.append(("hub_search", request.content.decode()))
            return httpx.Response(204)

        respx.post("http://airdcpp/api/v1/search/9/hub_search").mock(side_effect=hub_search)
        respx.get("http://airdcpp/api/v1/search/9/results/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[
                    directory(1, "1991 - Metallica", "/Musica/Metallica/1991 - Metallica/", size_mb=450),
                    directory(2, "Metallica - Load", "/Musica/Metallica - Load/", cid="CID2"),
                ],
            )
        )
        respx.delete("http://airdcpp/api/v1/search/9").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/filelists").mock(return_value=httpx.Response(200, json=[]))
        respx.post("http://airdcpp/api/v1/filelists").mock(return_value=httpx.Response(200, json={"id": "CID1"}))
        respx.get("http://airdcpp/api/v1/filelists/CID1").mock(
            return_value=httpx.Response(
                200,
                json={"state": {"id": "loaded"}, "location": {"path": "/Musica/Metallica/1991 - Metallica/"}},
            )
        )
        respx.get("http://airdcpp/api/v1/filelists/CID1/items/0/1000").mock(
            return_value=httpx.Response(
                200,
                json={
                    "list_path": "/Musica/Metallica/1991 - Metallica/",
                    "items": [
                        {"name": f"{n:02d} - Track.flac", "size": 30 * MB, "type": {"id": "file"}}
                        for n in range(1, 13)
                    ]
                    + [{"name": "folder.jpg", "size": 1, "type": {"id": "file"}}],
                },
            )
        )
        respx.delete("http://airdcpp/api/v1/filelists/CID1").mock(return_value=httpx.Response(204))
        download = respx.post("http://airdcpp/api/v1/filelists/directory_downloads").mock(
            return_value=httpx.Response(200, json={"id": 77})
        )
        respx.get("http://airdcpp/api/v1/filelists/directory_downloads/77").mock(
            return_value=httpx.Response(200, json={"queue_info": {"bundle": {"id": 555}}})
        )

        with TestClient(app) as client:
            response = client.get(
                "/torznab/api",
                params={"t": "music", "artist": "Metallica", "album": "Metallica", "cat": "3000,3040"},
            )
            assert response.status_code == 200
            text = response.text
            assert "Metallica - Metallica (1991) [FLAC]" in text
            assert "Metallica - Load" not in text
            assert 'name="category" value="3000"' in text
            assert '"file_type": "directory"' in calls[0][1] or '"file_type":"directory"' in calls[0][1]

            release_id = text.split("urn:btih:", 1)[1][:40]
            added = client.post(
                "/api/v2/torrents/add", data={"urls": f"magnet:?xt=urn:btih:{release_id}", "category": "lidarr"}
            )
            assert added.text == "Ok."
            body = download.calls.last.request.content.decode()
            assert "/Musica/Metallica/1991 - Metallica/" in body
            assert "Metallica - Metallica (1991) [FLAC]" in body
            respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(
                return_value=httpx.Response(
                    200, json=[{"id": 555, "size": 360 * MB, "downloaded_bytes": 0, "status": {"id": "queued"}}]
                )
            )
            info = client.get("/api/v2/torrents/info", params={"category": "lidarr"})
            assert info.status_code == 200
            (torrent,) = info.json()
            assert torrent["category"] == "lidarr"
            assert torrent["content_path"].endswith("/Metallica - Metallica (1991) [FLAC]")


def test_audio_category_without_music_returns_no_video_results(tmp_path):
    with TestClient(create_app(settings(tmp_path, music_enabled=False))) as client:
        response = client.get("/torznab/api", params={"t": "search", "q": "Metallica", "cat": "3000"})
        assert response.status_code == 200
        assert "<item>" not in response.text


def test_music_build_results_skips_unnavigable_dedups_cid_and_generic_parent(tmp_path):
    app = create_app(settings(tmp_path, search_min_accepted_results=1))
    filelist_opens = []
    with respx.mock:
        respx.post("http://airdcpp/api/v1/search").mock(return_value=httpx.Response(200, json={"id": 11}))
        respx.post("http://airdcpp/api/v1/search/11/hub_search").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/search/11/results/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[
                    directory(1, "Master of Puppets", "/Musica/FLAC/Master of Puppets/", cid="CID1"),
                    directory(2, "Master of Puppets Deluxe", "/Musica/FLAC/Master of Puppets Deluxe/", cid="CID1"),
                    {
                        "id": 3,
                        "name": "Master of Puppets Missing Source",
                        "path": "",
                        "size": 300 * MB,
                        "type": {"id": "directory"},
                    },
                ],
            )
        )
        respx.delete("http://airdcpp/api/v1/search/11").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/filelists").mock(return_value=httpx.Response(200, json=[]))

        def open_filelist(request):
            filelist_opens.append(request.content.decode())
            return httpx.Response(200, json={"id": "CID1"})

        respx.post("http://airdcpp/api/v1/filelists").mock(side_effect=open_filelist)
        respx.get("http://airdcpp/api/v1/filelists/CID1").mock(
            return_value=httpx.Response(
                200,
                json={"state": {"id": "loaded"}, "location": {"path": "/Musica/FLAC/Master of Puppets/"}},
            )
        )
        respx.get("http://airdcpp/api/v1/filelists/CID1/items/0/1000").mock(
            return_value=httpx.Response(
                200,
                json={
                    "list_path": "/Musica/FLAC/Master of Puppets/",
                    "items": [{"name": "01 - Battery.flac", "size": 30 * MB, "type": {"id": "file"}}],
                },
            )
        )
        respx.delete("http://airdcpp/api/v1/filelists/CID1").mock(return_value=httpx.Response(204))

        with TestClient(app) as client:
            response = client.get("/torznab/api", params={"t": "music", "q": "Master of Puppets", "cat": "3000"})
            assert response.status_code == 200
            text = response.text
            assert "FLAC - Master of Puppets" not in text
            assert "<title>Master of Puppets [FLAC]</title>" in text
            assert "Missing Source" not in text
            # Solo se inspecciona una carpeta por CID.
            assert len(filelist_opens) == 1
