from app.utils.text import (
    clean_search_pattern,
    detect_languages,
    diacritic_agnostic_pattern,
    episode_markers,
    is_multi_season_name,
    normalize_text,
    search_variants,
    season_pattern,
    strip_diacritics,
    title_roots,
)


def test_normalization_and_variants():
    assert normalize_text("La Casa de Papel") == "la casa de papel"
    assert clean_search_pattern("Show.Name (2024) [WEB] S01") == "Show Name"
    assert strip_diacritics("Qué vida más triste") == "Que vida mas triste"
    assert search_variants(["Qué vida más triste"]) == ["vida triste", "Qué vida más triste"]
    assert search_variants(["Película Larga"], "2024") == [
        "cula Larga 2024",
        "Película Larga 2024",
        "cula Larga",
        "Película Larga",
    ]
    # Reglas de seguridad de diacritic_agnostic_pattern (casos válidos y fallbacks cortos)
    assert diacritic_agnostic_pattern("Tiburón 1975") == "Tibur 1975"
    assert diacritic_agnostic_pattern("Misión imposible 2023") == "Misi imposible 2023"
    assert diacritic_agnostic_pattern("Ángeles y demonios 2009") == "ngeles y demonios 2009"
    assert diacritic_agnostic_pattern("El último samurái 2003") == "El ltimo samur 2003"
    assert diacritic_agnostic_pattern("Cómo entrenar a tu dragón 2010") == "entrenar a tu drag 2010"
    assert diacritic_agnostic_pattern("Amélie 2001") is None
    assert diacritic_agnostic_pattern("Río 2011") is None
    assert diacritic_agnostic_pattern("La misión 1986") is None
    assert diacritic_agnostic_pattern("Días felices") is None
    assert diacritic_agnostic_pattern("El señor de los anillos 2001") is None
    assert search_variants(["Amélie"], "2001") == ["Amélie 2001", "Amelie 2001", "Amélie", "Amelie"]
    assert search_variants(["Río"], "2011") == ["Río 2011", "Rio 2011", "Río", "Rio"]
    assert title_roots(["Atlantis: El imperio perdido", "Atlantis: The Lost Empire"]) == ["Atlantis"]
    assert title_roots(["Atlantis The Lost Empire 2001"]) == ["Atlantis"]
    assert search_variants(["Atlantis: El imperio perdido", "Atlantis: The Lost Empire"], "2001")[:3] == [
        "Atlantis 2001",
        "Atlantis El imperio perdido 2001",
        "Atlantis The Lost Empire 2001",
    ]
    flattened = search_variants(["Atlantis The Lost Empire 2001"], "2001")
    assert flattened[:2] == ["Atlantis 2001", "Atlantis The Lost Empire 2001"]
    assert all("2001 2001" not in variant for variant in flattened)
    assert season_pattern(1).search("Serie Temporada 01 1080p")
    assert season_pattern(1).search("Serie 1ª Temporada")
    assert season_pattern(2).search("Serie 2a Temp")
    assert detect_languages("Es por tu bien (2024)") == []
    assert detect_languages("Érase una vez en América (1984)") == []
    assert detect_languages("Movie [es Opus 5.1, en Opus 5.1]") == ["Spanish", "English"]
    assert detect_languages("Movie [es, es, en]") == ["Spanish", "English"]
    assert detect_languages("Movie [Cast DDP 5.1 Ing DD 5.1]") == ["Spanish", "English"]
    assert detect_languages("Movie [CastellanoInglés EAC3 5.1]") == ["Spanish", "English"]
    assert detect_languages("The Cast (2024) 1080p") == []
    assert detect_languages("Ingmar Bergman Collection") == []
    assert normalize_text("metallica-master_of_puppets_1986") == "metallica master of puppets 1986"
    assert title_roots(["Ataque a los Titanes"]) == ["Ataque a los Titanes"]
    assert title_roots(["1917"]) == ["1917"]
    assert title_roots(["Blade Runner 2049"], "2017") == ["Blade Runner 2049"]
    assert detect_languages("Oppenheimer (2023) [Castellano DTS;AC3 5.1Ingles AC3 5.1]") == ["Spanish", "English"]
    assert detect_languages("Jungla de cristal (1988)[BluRayRip.1080p.Dual DTS(es-ES)DTS(en-Us)]") == [
        "Spanish",
        "English",
    ]
    assert detect_languages("Oppenheimer.(2023).BDRemux.1080p.ESP.DTS.5.1.EN.DTS-HD.5.1.Subs.mkv") == [
        "Spanish",
        "English",
    ]
    assert detect_languages("T.1 [1080p-es]") == ["Spanish"]
    assert detect_languages("La sociedad de la nieve (2023).1080p.NF.WEBDL.LAT-ING DDP 5.1.mkv") == [
        "Spanish",
        "English",
    ]
    assert is_multi_season_name("Breaking Bad [Las 5 Temp.] [Serie Completa]")
    assert is_multi_season_name("Stranger Things [Temp. 1 a 3] [Temp. Completas]")
    assert is_multi_season_name("Los.Simpson.S09-12.DSN+.WEBDL.1080p")
    assert is_multi_season_name("Dragon Ball Z (1989) S01-S09 BluRay 1080p")
    assert is_multi_season_name("Game of Thrones (Season 1-3)")
    assert not is_multi_season_name("Friends 6ª Temporada Completa [HDTV 720p]")
    assert not is_multi_season_name("Stranger Things T3 Completa 4k")
    assert episode_markers("Friends 10X17x18 El Último.mkv") == [(10, 17), (10, 18)]
    assert episode_markers("Show.S01E01E02.1080p.mkv") == [(1, 1), (1, 2)]
    assert episode_markers("Show.S01E01-E03.1080p.mkv") == [(1, 1), (1, 2), (1, 3)]
    assert episode_markers("Breaking Bad S00EP01 Especial.mp4") == [(0, 1)]
    assert search_variants(["Shogun 2024"], None)[0] == "Shogun"
    # Issue #18: nunca truncar frases españolas/inglesas a raíces genéricas ("Si", "Como", "Cuando", "When")
    assert title_roots(["Si la vida te da mandarinas"]) == ["Si la vida te da mandarinas"]
    assert title_roots(["Como el perro y el gato"]) == ["Como el perro y el gato"]
    assert title_roots(["Cuando el destino nos alcance"]) == ["Cuando el destino nos alcance"]
    assert title_roots(["When the Camellia Blooms"]) == ["When the Camellia Blooms"]
    assert search_variants(["Si la vida te da mandarinas", "폭싹 속았수다", "When Life Gives You Tangerines"]) == [
        "Si la vida te da mandarinas",
        "When Life Gives You Tangerines",
    ]
