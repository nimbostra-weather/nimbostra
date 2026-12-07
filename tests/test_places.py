import json
import zipfile

from ingest.places import (
    load_places,
    main,
    normalise,
    shard_of,
    write_index,
)


def _geoname(gid, name, lat, lon, fclass, fcode, cc, a1, a2, pop, elev="", dem="-9999"):
    cols = [
        str(gid),
        name,
        name,
        "",
        str(lat),
        str(lon),
        fclass,
        fcode,
        cc,
        "",
        a1,
        a2,
        "",
        "",
        str(pop),
        elev,
        dem,
        "Europe/Paris",
        "2026-01-01",
    ]
    return "\t".join(cols)


def _zip(path, member, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, "\n".join(lines) + "\n")


def _cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "admin1CodesASCII.txt").write_text(
        "FR.84\tAuvergne-Rhône-Alpes\tAuvergne-Rhone-Alpes\t11071625\n"
        "CH.GE\tGeneva\tGeneva\t2660645\n",
        "utf-8",
    )
    (cache / "admin2Codes.txt").write_text(
        "FR.84.74\tHaute-Savoie\tHaute-Savoie\t3013736\n", "utf-8"
    )
    _zip(
        cache / "FR.zip",
        "FR.txt",
        [
            _geoname(1, "Annecy", 45.899, 6.129, "P", "PPLA2", "FR", "84", "74", 130000),
            _geoname(2, "Saint-Jorioz", 45.83, 6.17, "P", "PPL", "FR", "84", "74", 6000, dem="450"),
            _geoname(3, "La Tournette", 45.83, 6.28, "T", "PK", "FR", "84", "74", 0, elev="2351"),
            _geoname(4, "Ancienne ville", 45.9, 6.1, "P", "PPLH", "FR", "84", "74", 0),
            _geoname(5, "Lac d'Annecy", 45.85, 6.18, "H", "LK", "FR", "84", "74", 0),
            _geoname(6, "Nouméa", -22.27, 166.44, "P", "PPLC", "FR", "", "", 90000),
            _geoname(7, "Œuilly", 49.5, 3.6, "P", "PPL", "FR", "32", "02", 50),
        ],
    )
    _zip(
        cache / "CH.zip",
        "CH.txt",
        [
            _geoname(10, "Geneva", 46.20, 6.14, "P", "PPLA", "CH", "GE", "", 180000),
            _geoname(11, "Tiny", 46.21, 6.15, "P", "PPL", "CH", "GE", "", 200),
        ],
    )
    _zip(
        cache / "alternatenames" / "CH.zip",
        "CH.txt",
        [
            "100\t10\tfr\tGenève\t1\t\t\t\t\t",
            "101\t10\tde\tGenf\t\t\t\t\t\t",
            "102\t10\tfr\tGenevra\t\t\t\t1\t\t",
        ],
    )
    return cache


def test_normalise_matches_documented_rule():
    assert normalise("Saint-Étienne-de-Tinée") == "saint etienne de tinee"
    assert normalise("L'Haÿ-les-Roses") == "l hay les roses"
    assert normalise("Œuilly") == "oeuilly"
    assert normalise("  Großer  Arber ") == "grosser arber"
    assert shard_of("y") == "y"
    assert shard_of("y les") == "y_"


def test_load_places_filters_and_names(tmp_path):
    places = {p.id: p for p in load_places(_cache(tmp_path), ["FR", "CH"])}
    # Historical place, lake, overseas town and small foreign town are dropped.
    assert set(places) == {1, 2, 3, 7, 10}
    assert places[1].admin == "Haute-Savoie"
    assert places[2].elevation == 450  # dem when elevation is missing
    assert places[3].kind == "peak" and places[3].elevation == 2351
    geneva = places[10]
    assert geneva.name == "Genève"  # French name shown
    assert geneva.names == ["Geneva"]  # local name still searchable, no historic name
    assert geneva.admin == "Geneva, Suisse"


def test_write_index(tmp_path):
    places = load_places(_cache(tmp_path), ["FR", "CH"])
    out = tmp_path / "out" / "places"
    meta = write_index(out, places)
    assert meta["places"] == 5
    assert meta["by_country"] == {"CH": 1, "FR": 4}
    assert set(meta["search"]) == {"an", "sa", "la", "oe", "ge"}
    an = json.loads((out / "search" / "an.json").read_text("utf-8"))
    assert an["columns"][0] == "key"
    assert [r[2] for r in an["rows"]] == ["Annecy"]
    ge = json.loads((out / "search" / "ge.json").read_text("utf-8"))
    assert [(r[0], r[2]) for r in ge["rows"]] == [("geneve", "Genève"), ("geneva", "Genève")]
    near = json.loads((out / "near" / "45_6.json").read_text("utf-8"))
    # Towns by population first, then peaks.
    assert [r[1] for r in near["rows"]] == ["Annecy", "Saint-Jorioz", "La Tournette"]
    # A second build replaces the tree without leftovers.
    write_index(out, places[:1])
    assert sorted(p.name for p in (out / "search").iterdir()) == ["an.json"]
    assert not out.with_name("places.tmp").exists()


def test_main_offline(tmp_path):
    cache = _cache(tmp_path)
    out = tmp_path / "web" / "places"
    main(["build", "--offline", "--cache", str(cache), "--out", str(out), "--countries", "fr,ch"])
    meta = json.loads((out / "index.json").read_text("utf-8"))
    assert "GeoNames" in meta["attribution"]
    assert meta["places"] == 5
