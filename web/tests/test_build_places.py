"""Place index build (web.build_places) on small synthetic GeoNames and La Poste files."""

import gzip
import json
import zipfile

from web.build_places import POSTCODES_FILE, load_places, main, normalise, slugify, write_index


def _geoname(gid, name, lat, lon, fclass, fcode, cc, a1, a2, pop, elev="", dem="-9999", a4=""):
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
        a4,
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


def make_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "admin1CodesASCII.txt").write_text(
        "FR.84\tAuvergne-Rhône-Alpes\tAuvergne-Rhone-Alpes\t11071625\n"
        "CH.GE\tGeneva\tGeneva\t2660645\n",
        "utf-8",
    )
    (cache / "admin2Codes.txt").write_text(
        "FR.84.73\tSavoie\tSavoie\t2975517\nFR.84.74\tHaute-Savoie\tHaute-Savoie\t3013736\n",
        "utf-8",
    )
    fr = [
        _geoname(1, "Chambéry", 45.566, 5.921, "P", "PPLA2", "FR", "84", "73", 60000, a4="73065"),
        # No INSEE code: postal code found by (département, name).
        _geoname(2, "Saint-Jorioz", 45.83, 6.17, "P", "PPL", "FR", "84", "74", 6000, dem="450"),
        _geoname(3, "La Tournette", 45.83, 6.28, "T", "PK", "FR", "84", "74", 0, elev="2351"),
        _geoname(4, "Ancienne ville", 45.9, 6.1, "P", "PPLH", "FR", "84", "74", 0),
        _geoname(5, "Lac d'Annecy", 45.85, 6.18, "H", "LK", "FR", "84", "74", 0),
        _geoname(6, "Nouméa", -22.27, 166.44, "P", "PPLC", "FR", "", "", 90000),
        # Hamlet named like a town of the same commune: slug gets -2.
        _geoname(7, "Chambéry", 45.57, 5.93, "P", "PPL", "FR", "84", "73", 10, a4="73065"),
        # Commune with two postal codes, and a town missing from La Poste.
        _geoname(8, "Annecy", 45.899, 6.129, "P", "PPLA", "FR", "84", "74", 130000, a4="74010"),
        _geoname(9, "Ailleurs", 45.7, 6.0, "P", "PPL", "FR", "84", "74", 100),
    ]
    _zip(cache / "FR.zip", "FR.txt", fr)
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
    (cache / POSTCODES_FILE).write_text(
        "﻿code_commune_insee;nom_de_la_commune;code_postal;libelle_d_acheminement;ligne_5\n"
        "73065;CHAMBERY;73000;CHAMBERY;\n"
        "74256;ST JORIOZ;74410;ST JORIOZ;\n"
        "74256;SAINT JORIOZ;74410;SAINT JORIOZ;\n"
        "74010;ANNECY;74960;ANNECY;MEYTHET\n"
        "74010;ANNECY;74000;ANNECY;\n",
        "utf-8",
    )
    return cache


def test_normalise_and_slug():
    assert normalise("Saint-Étienne-de-Tinée") == "saint etienne de tinee"
    assert normalise("L'Haÿ-les-Roses") == "l hay les roses"
    assert normalise("Œuilly") == "oeuilly"
    assert normalise("  Großer  Arber ") == "grosser arber"
    assert slugify("Chambéry-le-Vieux") == "chambery-le-vieux"


def test_load_places_filters_names_and_urls(tmp_path):
    places = {p.id: p for p in load_places(make_cache(tmp_path), ["FR", "CH"])}
    # Historical place, lake, overseas town and small foreign town are dropped.
    assert set(places) == {1, 2, 3, 7, 8, 9, 10}
    assert places[1].admin == "Savoie"
    assert (places[1].slug, places[1].code) == ("chambery", "73000")
    assert (places[7].slug, places[7].code) == ("chambery-2", "73000")
    assert (places[2].slug, places[2].code) == ("saint-jorioz", "74410")
    assert places[2].elevation == 450  # dem when elevation is missing
    assert (places[8].code, places[8].aliases) == ("74000", ["74960"])
    assert places[9].code == "74"  # no postal code: département
    assert places[3].kind == "peak" and places[3].elevation == 2351
    assert (places[3].slug, places[3].code) == ("la-tournette", "fr")
    geneva = places[10]
    assert geneva.name == "Genève"  # French name shown
    assert geneva.names == ["Geneva"]  # local name still searchable, no historic name
    assert geneva.admin == "Geneva, Suisse"
    assert (geneva.slug, geneva.code) == ("geneve", "ch")


def test_write_index_and_main(tmp_path):
    cache = make_cache(tmp_path)
    out = tmp_path / "places" / "places.json.gz"
    main(["build", "--offline", "--cache", str(cache), "--out", str(out), "--countries", "fr,ch"])
    with gzip.open(out, "rt", encoding="utf-8") as fh:
        body = json.load(fh)
    assert "GeoNames" in body["attribution"] and "La Poste" in body["attribution"]
    assert body["places"] == 7
    assert body["with_postcode"] == 4
    names = [r[body["columns"].index("name")] for r in body["rows"]]
    assert names[:2] == ["Genève", "Annecy"]  # ranked by population
    assert names[-1] == "La Tournette"  # reliefs last
    # Rewriting goes through a temporary file.
    write_index(out, load_places(cache, ["FR"]))
    assert not out.with_name(out.name + ".tmp").exists()
