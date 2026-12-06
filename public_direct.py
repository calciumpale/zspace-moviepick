"""Complete publisher-authorized releases with stable, work-bound file identities."""
from copy import deepcopy
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit


def _entry(slug, *, title, original_title, aliases, kind, year, source, creator,
           description, genres, duration, thumb, page_url, license, license_url,
           quality, filename, url, size, md5=None, sha1=None, sha256=None, folder=None,
           boards=(), netflix_id=None, imdb_id=None):
    card = dict(id="public:" + slug, title=title, original_title=original_title,
                aliases=list(aliases), kind=kind, year=year, source=source, creator=creator,
                description=description, genres=list(genres), duration=duration,
                thumb=thumb, poster=thumb, page_url=page_url, license=license,
                license_url=license_url, quality=quality, size=size, boards=list(boards))
    if imdb_id:
        card["imdb_id"] = imdb_id
    if netflix_id:
        card["netflix_id"] = netflix_id
    file = dict(name=filename, url=url, size=size)
    if md5:
        file["md5"] = md5
    if sha1:
        file["sha1"] = sha1
    if sha256:
        file["sha256"] = sha256
    return card, file, folder


# Sources publish these finished works for standalone download. A streaming
# title page alone, a trailer or a silent encoding sample is insufficient.
_NETFLIX_COVER = (
    "https://occ-0-395-325.1.nflxso.net/dnm/api/v6/E8vDc_W8CLv7-yMQu8KMEC7Rrr8/"
    "AAAABdVaaCPP9CicyGY_PrpfwVCNDO7R1Exml2GJbvCogZXzJGjYrFyOVtiMAuaypgkle4XbQDGIBZdF-3EivEkUPOLrW-fD99KSODna.jpg?r=e69"
)
_SOL = _entry(
    "sol-levante", title="旭日东升", original_title="Sol Levante",
    aliases=("Sol Levante", "旭日東升"), kind="movie", year=2020,
    source="Netflix Open Content", creator="Netflix / Production I.G",
    description="一名战士与伙伴寻找能实现愿望的圣地。这部日本动画短片由 Netflix 与 Production I.G 制作，公开版本为带音轨的 4K HDR 制作母版。",
    genres=("动画", "奇幻", "短片"), duration=263, thumb=_NETFLIX_COVER,
    page_url="https://opencontent.netflix.com/", license="CC BY 4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    quality="4K HDR10 · 原始母版 · 34.8 GiB", boards=("netflix",), netflix_id="81017017",
    filename="Sol Levante (2020) HDR10 UHD.mov", size=37392798951,
    url=("https://s3.amazonaws.com/download.opencontent.netflix.com/SolLevante/hdr10/"
         "SolLevante_HDR10_r2020_ST2084_UHD_24fps_1000nit.mov"),
)
_SITA = _entry(
    "sita-sings-the-blues", title="蓝调女神", original_title="Sita Sings the Blues",
    aliases=("Sita Sings the Blues", "藍調女神", "西塔唱蓝调", "西塔唱藍調"),
    kind="movie", year=2008, source="Nina Paley", creator="Nina Paley",
    description="妮娜·佩利执导的独立动画长片，用爵士歌曲和多种画风重述《罗摩衍那》中悉多的故事。",
    genres=("动画", "音乐", "长片"), duration=4891,
    thumb="https://upload.wikimedia.org/wikipedia/commons/f/fe/Sita_STB_Poster.jpg",
    page_url="https://www.sitasingstheblues.com/watch.html",
    license="CC0（部分歌曲限随原片使用）", license_url="https://www.sitasingstheblues.com/license.html",
    quality="360p · XviD", filename="Sita Sings the Blues (2008).avi", size=733817766,
    url="https://ossguy.com/sita/Sita_Sings_the_Blues_640x360_XviD.avi",
    sha256="74b99f5cf3424e904c28f47f89874b2ed9c09644a41f6f933054d0fdd3ecfcb0",
)

_HONG_KONG = _entry(
    "hong-kong-snapshots", title="香港抓拍", original_title="Hong Kong Snapshots",
    aliases=("Hong Kong Snapshots", "Hong Kong Snapshot", "香港抓拍（2021年中至2022年中）"),
    kind="movie", year=2022, source="Cinemata", creator="terry narcissan",
    description="香港创作者 terry narcissan 将 2021 至 2022 年走街拍摄的城市照片编成这部粤语实验纪录短片。作品于 2023 年由作者发布到 Cinemata。",
    genres=("纪录片", "实验", "短片", "华语"), duration=527,
    thumb="https://cinemata.org/media/original/thumbnails/user/narcissan/01r_edited_Hm5CTiG.jpg?v=1697174600866",
    page_url="https://cinemata.org/view?m=X7lNugWXq", license="CC BY-NC-ND 4.0",
    license_url="https://creativecommons.org/licenses/by-nc-nd/4.0/",
    quality="720p", filename="香港抓拍 (2022).mp4", size=62118375,
    url=("https://cinemata.org/media/encoded/10/narcissan/"
         "f2680635392c4a66ae0fbb23d7d5a80b.f2680635392c4a66ae0fbb23d7d5a80b."
         "202308_PT_exhibition_web.mp4.mp4?v=1697174600866"),
)

def _arcoiris(slug, imdb_id, title, original, aliases, year, director, summary, genres,
              item, path, seconds, size):
    # The archive's own public-domain record offers downloadable copies.
    # Each selected MP4 has its own measured duration, H.264 video and AAC audio.
    page = f"https://www.arcoiris.tv/scheda/en/{item}/"
    return _entry(
        slug, title=title, original_title=original, aliases=(original, *aliases),
        kind="movie", year=year, source="ArcoirisTV", creator=director,
        description=summary, genres=genres, duration=seconds,
        thumb=f"https://images.metahub.space/poster/small/{imdb_id}/img",
        page_url=page, license="Public Domain（馆藏标注）", license_url=page,
        quality="360p · H.264 / AAC", filename=f"{original} ({year}).mp4",
        url="https://streaming.arcoiris.tv/" + path, size=size, imdb_id=imdb_id, boards=("imdb",),
    )


_ARCOIRIS = (
    _arcoiris(
        "the-kid-1921", "tt0012349", "寻子遇仙记", "The Kid", ("尋子遇仙記", "孤儿流浪记"),
        1921, "Charles Chaplin", "流浪汉收养了一名弃婴。五年后，一次生病险些让两人失散。",
        ("喜剧", "剧情", "经典"), 870,
        "store_07/lowres/en/publicdomaintorrents_com/crime/The_Kid.mp4", 4123, 603381651,
    ),
    _arcoiris(
        "the-general-1926", "tt0017925", "将军号", "The General", ("將軍號", "将军号火车"),
        1926, "Buster Keaton / Clyde Bruckman", "内战期间，一名铁路司机追赶被夺走的将军号机车。",
        ("喜剧", "动作", "经典"), 525,
        "store_05/lowres/en/publicdomaintorrents_com/comedy/The_General.mp4", 6457, 939102087,
    ),
)


# NASA's archive titles E6 and E7 both "On Station". The episode number and
# the archive's distinct source descriptions disambiguate them.
_NASA_EPISODES = (
    ("在轨实验室", "Orbiting Laboratory", "微重力为何能让国际空间站成为实验室？", 376, 109219484),
    ("科学家", "The Scientists", "两位研究人员准备将自己的实验送往国际空间站。", 353, 104864974),
    ("训练宇航员", "Training the Astronauts", "宇航员在地面的模拟环境中学习如何在微重力下做实验。", 376, 111258577),
    ("火箭升空前", "Before the Rocket", "研究团队在实验装上火箭前完成发射准备工作。", 407, 120490773),
    ("飞向太空", "Journey to Space", "科学家来到肯尼迪航天中心，等待实验搭乘火箭飞往空间站。", 332, 97444442),
    ("空间站实验", "On Station", "地面研究团队跟随航天员，观察样本在空间站内的变化。", 348, 101258446),
    ("实验归来", "On Station", "研究人员回顾实验从筹备到在轨完成的全过程。", 444, 129126176),
)


def _nasa(episode, label, english, summary, seconds, size):
    asset = f"NASAExplorers-S4E{episode}"
    prefix = f"https://images-assets.nasa.gov/video/{asset}/{asset}"
    code = f"S04E{episode:02}"
    original = f"NASA Explorers S4 E{episode}: {english}"
    return _entry(
        f"nasa-explorers-{code.lower()}", title=f"NASA 探索者 {code} · {label}",
        original_title=original, aliases=(original, f"NASA Explorers {code}", f"NASA探索者 第四季第{episode}集"),
        kind="tv", year=2020, source="NASA", creator="NASA",
        description=summary, genres=("纪录片", "航天", "科学"), duration=seconds,
        thumb=prefix + "~large.jpg", page_url=f"https://images.nasa.gov/details/{asset}",
        license="NASA 媒体使用指南", license_url="https://www.nasa.gov/nasa-brand-center/images-and-media/",
        quality="720p", filename=f"NASA Explorers {code}.mp4",
        url=prefix + "~medium.mp4", size=size, folder="NASA Explorers",
    )


def _domestic_entries(path=None):
    manifest = path or Path(__file__).with_name("catalog") / "domestic_downloads.json"
    try:
        with manifest.open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            return []
        rows = json.loads(raw)
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    entries = []
    for row in rows:
        try:
            entries.append(_entry(**row))
        except (TypeError, ValueError):
            continue
    return entries


_ENTRIES = {entry[0]["id"]: entry for entry in
            [_SOL, _HONG_KONG, _SITA, *_ARCOIRIS, *(_nasa(i, *row) for i, row in enumerate(_NASA_EPISODES, 1)),
             *_domestic_entries()]}


def catalog():
    """Return independent metadata objects. Media locations stay server-side."""
    return [deepcopy(card) for card, _, _ in _ENTRIES.values()]


def _normalize(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _lookup(query, year, kind, exact):
    if not isinstance(query, str) or len(query) > 180:
        return []
    text = unicodedata.normalize("NFKC", query).strip()
    suffix = re.search(r"\s*\(((?:18|19|20)\d\d)\)\s*$", text)
    if suffix:
        if year is not None and str(year) != suffix[1]:
            return []
        year = suffix[1]
        text = text[:suffix.start()].strip()
    term = _normalize(text)
    if not term and (text or exact):
        return []
    rows = []
    for card, _, _ in _ENTRIES.values():
        if (year is not None and str(card["year"]) != str(year)) or (kind and kind != card["kind"]):
            continue
        names = (card["title"], card["original_title"], *card["aliases"])
        if exact:
            hit = any(_normalize(name) == term for name in names)
        else:
            fields = (*names, card["source"], *card["genres"])
            hit = any(term in _normalize(field) for field in fields)
        if hit:
            rows.append(deepcopy(card))
    return rows


def match(title, year=None, kind=None):
    """Only accept an exact title/alias, with optional required year and type."""
    return _lookup(title, year, kind, exact=True)


def search(query="", year=None):
    return _lookup(query, year, None, exact=False)


def allowed_url(url, id, kind=None):
    entry = _ENTRIES.get(id) if isinstance(id, str) else None
    if not entry or not isinstance(url, str):
        return False
    original = entry[1]["url"]
    if url == original:
        return True
    prefix = "https://archive.org/download/"
    if not original.startswith(prefix):
        return False
    # Archive.org assigns replicas at request time. The item and encoded
    # filename must stay exactly the same through every redirect.
    try:
        destination = urlsplit(url)
    except ValueError:
        return False
    return bool(destination.scheme == "https" and destination.netloc == destination.hostname and
                re.fullmatch(r"(?:ia|dn)\d{5,8}(?:\.[a-z]{2})?\.archive\.org", destination.hostname or "") and
                not destination.query and not destination.fragment and
                re.fullmatch(r"/(?:\d+/)?items/" + re.escape(original[len(prefix):]), destination.path))


def resolve(id, kind=None):
    """An explicit filing category may differ from the work's original kind."""
    entry = _ENTRIES.get(id) if isinstance(id, str) else None
    if not entry:
        raise ValueError("没有找到这部作品的公开下载文件。")
    card, file, folder = entry
    result = {**deepcopy(card), **file, "filename": file["name"], "files": [file.copy()]}
    if folder and kind in (None, "tv"):
        result["folder"] = folder
    return result
