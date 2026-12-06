"""Small synthetic shelves used by tests. No external requests or catalog downloads."""

import hashlib
import json

import library
import public_direct


def imdb_card(identifier, title, kind="movie", **values):
    return {"id": identifier, "type": kind, "title": title,
            "url": f"https://www.imdb.com/title/{identifier}/",
            "poster": f"https://images.metahub.space/poster/small/{identifier}/img",
            "year": "2001", "rank": 1, "rating": 8.0, **values}


def iqiyi_card(album, title, kind="movie"):
    identifier = str(int(hashlib.sha256(album.encode("ascii")).hexdigest()[:13], 16))
    return {"id": identifier, "type": kind, "title": title, "year": "2020",
            "url": f"https://www.iq.com/wiki/zh_cn/album/{album}"}


def douban_card(identifier, title, kind="movie", **values):
    return {"id": identifier, "type": kind, "title": title, "year": "2001",
            "url": f"https://movie.douban.com/subject/{identifier}/",
            "poster": f"https://img1.doubanio.com/view/photo/s_ratio_poster/public/p{identifier}.jpg",
            "rating": 8.1, **values}


def snapshot(path, source, url, movies, series, day="2025-01-01"):
    path.write_text(json.dumps({"source": source, "source_url": url, "as_of": day,
                                "movies": movies, "series": series}, ensure_ascii=False))


def write_catalog(path):
    path.mkdir(parents=True, exist_ok=True)
    netflix = "https://www.netflix.com/hk/"
    snapshot(path / "catalog.json", "Netflix", netflix + "browse/genre/839338",
             [{"id": "980001", "type": "movie", "title": "在电影里的样片", "url": netflix + "title/980001"}],
             [{"id": "980002", "type": "tv", "title": "夜间片名样片", "aliases": ["Nighttime Series Fixture"],
               "url": netflix + "title/980002"}])
    snapshot(path / "iqiyi.json", "iQIYI",
             "https://www.iq.com/wiki/zh_cn/ranking?channel=2&sort=4&area=6511681539546833",
             [iqiyi_card(f"samplemovie{i}", f"华语影片材料{i}") for i in range(1, 56)],
             [iqiyi_card(f"sampletv{i}", f"华语剧材料{i}", "tv") for i in range(1, 106)])
    imdb_source = "https://developer.imdb.com/non-commercial-datasets/"
    movie = imdb_card("tt97000123", "星空长路测试片", original_title="Sky Road Fixture")
    series = imdb_card("tt97000124", "长篇剧集材料", "tv", original_title="Long Series Fixture")
    snapshot(path / "imdb.json", "IMDb", imdb_source, [movie], [series])
    snapshot(path / "imdb_search.json", "IMDb search", imdb_source, [movie], [series])
    snapshot(path / "douban.json", "Douban", library.DOUBAN_SOURCE,
             [douban_card(str(989100 + i), f"评论样片{i}", rank=i) for i in range(1, 54)], [])
    snapshot(path / "tvmaze.json", "TVmaze", "https://www.tvmaze.com/api", [],
             [{"id": "98001", "type": "tv", "title": "Science Fixture", "genres": ["Science-Fiction", "Mystery"],
               "release_date": "2020-07-01", "url": "https://www.tvmaze.com/shows/98001/science-fixture"}])
    snapshot(path / "apple_movies.json", "Apple", library.APPLE_SOURCE,
             [{"id": "98001", "type": "movie", "title": "Store Fixture", "genres": ["Action & Adventure"],
               "release_date": "2020-04-23", "url": "https://itunes.apple.com/us/movie/store-fixture/id98001"}], [])


def owned_entry(slug, title, *, kind="movie", filename=None, folder=None):
    filename = filename or f"{slug}.mp4"
    return public_direct._entry(
        slug, title=title, original_title=title, aliases=(), year=2000, kind=kind,
        source="Synthetic Publisher", creator="Fixture", description="Synthetic test material",
        genres=(), duration=300, thumb="", page_url="https://fixture.invalid/",
        license="Test fixture", license_url="https://fixture.invalid/", quality="720p",
        filename=filename, url=f"https://archive.org/download/{slug}/{filename}",
        size=1000, boards=("china",), folder=folder,
    )
