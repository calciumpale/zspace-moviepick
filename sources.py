"""Open-film discovery. Resolve stable provider IDs before requesting video bytes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html import unescape
import json
from pathlib import PurePosixPath
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import cinemata
import public_direct


class SourceError(ValueError):
    pass


_IA = "Internet Archive"
_WM = "Wikimedia Commons"
_BF = "Blender Studio"
_IA_COLLECTIONS = {"feature_films", "classic_tv", "prelinger"}
_ALLOWED_VIDEO = {".mp4", ".m4v", ".ogv", ".webm", ".mov", ".mkv"}
_OMIT = re.compile(r"\b(trailers?|teasers?|promo|excerpt|extract|sample|clips?|behind the scenes)\b|预告|片花|片段|花絮", re.I)
_USER_AGENT = "OpenFilmNAS/1.0 (personal media library; public film search)"
_TEXT_FILTER = "LicenseShortName|LicenseUrl|Artist|DateTimeOriginal|ImageDescription|Categories"
_IA_FIELDS = ("identifier", "title", "description", "creator", "year", "date", "licenseurl", "collection")

# Filenames and poster paths from the distributor's public project pages.
_BLENDER = {
    "sintel": ("Sintel", "辛特尔", 2010, 888, "一名年轻女子踏上寻找失踪幼龙的旅程。",
               "durian/movies/Sintel.2010.1080p.mkv", 1180090590, "03/f7/03f7b0d15c55b428680d4c6bb313f742"),
    "tears-of-steel": ("Tears of Steel", "钢铁之泪", 2012, 734, "在未来的阿姆斯特丹，一群人试图阻止一场机器人灾难。",
                       "demo/movies/ToS/tears_of_steel_720p.mov", 372178639, "3c/83/3c833d978e7de4b58eaa1a12be541664"),
    "elephants-dream": ("Elephants Dream", "大象之梦", 2006, 653, "两位同伴在一台仿佛拥有生命的庞大机器中穿行。",
                        "ED/elephantsdream-480-h264-st-aac.mov", 103636531, "04/77/0477dfea1d88a94ba1a75f99f433b8f6"),
}
@dataclass(frozen=True)
class _PeerFilm:
    title: str
    aliases: tuple
    year: int
    duration: int
    genres: tuple
    description: str
    page_id: str
    resolution: int
    size: int
    media_id: str = ""
    poster_id: str = ""
    kind: str = "movie"
    license: str = "CC BY"
    license_url: str = ""

    @property
    def media_path(self):
        return f"/object-storage/web_videos/{self.media_id or self.page_id}-{self.resolution}.mp4"


# The publisher supplies independent IDs for the watch page, encoding and artwork.
# Omit the latter two only when its API returned the same ID as the watch page.
_PEERTUBE = {
    "singularity": _PeerFilm("Singularity", ("奇点", "奇點"), 2026, 391, ("科幻", "冒险", "动画"),
        "一场宇宙异变吞没了冰封家园。一只太空小兽与一群发光生物结伴，寻找新的栖身之所。",
        "1ba07bbb-1456-4293-99a6-833fa450eda0", 1080, 236934618,
        media_id="f91fd74e-a81f-48ec-b92b-c9504ac46e31", poster_id="54d3fc9c-96ba-4108-bb2f-ba27f5c71ae9",
        license="CC BY-SA"),
    "wing-it": _PeerFilm("WING IT!", ("太空飞行", "太空飛行"), 2023, 238, ("喜剧", "科幻", "动画"),
        "一个一心想当飞行员的冒失鬼闯进飞船，把一名严谨的工程师卷入一场追逐。",
        "bd0084a5-1d26-4816-ab5e-1bad9e2fb990", 480, 23049214,
        media_id="1be4c93c-1fd2-498d-adc7-50126823033e", poster_id="87971309-dcb1-4583-b4f5-f4521dad2fc8",
        license="CC BY 4.0", license_url="https://creativecommons.org/licenses/by/4.0/"),
    "charge": _PeerFilm("CHARGE", ("充电", "充電"), 2022, 263, ("科幻", "动作", "动画"),
        "在能源匮乏的未来，一名老人闯进电池工厂，遭遇守卫厂房的机器人。",
        "04da454b-9893-4184-98f3-248d00625efe", 720, 54603117,
        media_id="70528f27-fd51-479f-8146-abb5a7a81fff", poster_id="ffd458f8-adaf-4d95-8e09-8cbef33fd9b4",
        license="CC BY 4.0", license_url="https://creativecommons.org/licenses/by/4.0/"),
    "sprite-fright": _PeerFilm("Sprite Fright", ("精灵惊魂", "精靈驚魂"), 2021, 630, ("惊悚", "喜剧", "动画"),
        "几名少年在森林中发现了蘑菇模样的小精灵。这些看似温和的生物很快让露营之旅变了味。",
        "a69d68a5-a0e0-4a80-9d66-49f093c97aaf", 720, 102392846, poster_id="ff105d09-ca07-4128-b5f7-6e25351bb899",
        license="CC BY 4.0", license_url="https://creativecommons.org/licenses/by/4.0/"),
    "coffee-run": _PeerFilm("Coffee Run", ("咖啡快跑", "咖啡"), 2020, 184, ("爱情", "动画"),
        "咖啡因唤醒往事。一名年轻女子跑过一段感情留给她的甜蜜和苦涩。",
        "ff8fe61b-026f-4f07-b66b-2a790d6f6ab1", 720, 38989727,
        license="CC BY 4.0", license_url="https://creativecommons.org/licenses/by/4.0/"),
    "spring": _PeerFilm("Spring", ("春", "春天"), 2019, 464, ("奇幻", "冒险", "动画"),
        "牧羊女孩和她的狗走入雪山，在古老精灵的注视下迎接季节更替。",
        "3d95fb3d-c866-42c8-9db1-fe82f48ccb95", 720, 97446257),
    "hero": _PeerFilm("HERO", ("英雄",), 2018, 237, ("冒险", "动画"),
        "由 Daniel Martínez Lara 执导的手绘动画短片，以 Grease Pencil 在三维场景中绘制二维角色。",
        "3eb93cab-79a2-4fd5-a636-d42e5c59ddea", 536, 19490682,
        media_id="6c79205c-bd3a-42b5-a8a2-ce7a2a166154", poster_id="f5029ea5-c867-46ff-bcc5-d2a3478689bf"),
    "daily-dweebs": _PeerFilm("The Daily Dweebs", ("日常小笨蛋",), 2017, 60, ("喜剧", "动画"),
        "小狗 Dixey 为了一个甜甜圈惹出一连串麻烦。这部一分钟短片是系列动画的试播集。",
        "7b2eff2a-35f2-4403-9d88-d0dd6e4b5ba1", 720, 6763799),
    "caminandes-2": _PeerFilm("Caminandes 2: Gran Dillama", ("羊驼历险记 第2集", "安第斯山的羊驼", "Caminandes S01E02"),
        2013, 146, ("喜剧", "冒险", "动画"), "系列动画第二集。羊驼 Koro 遇上了把它和美味食物隔开的围栏。",
        "fb70d459-48d2-4db5-adba-813c84f9200a", 480, 15344877, kind="tv", license="CC BY 3.0",
        license_url="https://creativecommons.org/licenses/by/3.0/"),
    "glass-half": _PeerFilm("Glass Half", ("半杯水",), 2015, 193, ("喜剧", "动画"),
        "两位艺术爱好者对同一件作品有截然不同的看法。",
        "64222c8a-c4c7-4b3b-9850-7fb2078edcf6", 720, 26959910, license="CC BY 3.0",
        license_url="https://studio.blender.org/projects/glass-half/pages/licensing/"),
    "caminandes-3": _PeerFilm("Caminandes 3: Llamigos", ("羊驼历险记 第3集", "安第斯山的羊驼", "Caminandes S01E03"),
        2016, 150, ("喜剧", "冒险", "动画"), "系列动画第三集。安第斯山入冬，羊驼 Koro 与小企鹅为一颗浆果展开争夺。",
        "23f3ef79-15dc-44c5-aa45-cf92e78a4509", 720, 29113055, kind="tv"),
    "cosmos-laundromat": _PeerFilm("Cosmos Laundromat – First Cycle", ("宇宙洗衣店", "宇宙洗衣房"),
        2015, 730, ("奇幻", "动画"), "孤岛上的绵羊弗兰克遇见一名神秘推销员，获得一次体验另一种生活的机会。",
        "f507dfdc-e73e-45a4-9778-d758cbe1ce96", 720, 201297066),
    "big-buck-bunny": _PeerFilm("Big Buck Bunny", ("大雄兔", "大兔子", "大块头兔子"), 2008, 596, ("喜剧", "动画"),
        "三只捣蛋的啮齿动物打破了林间的宁静，温和的大兔子决定还以颜色。",
        "bf1f3fb5-b119-4f9f-9930-8e20e892b898", 720, 110916740, license="CC BY 3.0",
        license_url="https://peach.blender.org/about/"),
}
# Stable Commons page IDs. Live license, byte size, filename and digest are
# always read again before downloading. These records keep browsing usable offline.
_FEATURED = {
    186683949: ("铁扇公主", "Princess Iron Fan", "movie", 1941, 4363, "万氏兄弟执导的中国动画长片。",
                "9/9d", "铁扇公主(1941)_中国第一部长篇有声动画片_1080P.webm"),
    141833842: ("神女", "The Goddess", "movie", 1934, 4528, "阮玲玉主演的上海黑白默片。",
                "f/f1", "The_Goddess_(1934).webm"),
    93009016: ("The Lucy Show – Lucy the Babysitter", "露西秀 The Lucy Show", "tv", 1967, 1513,
               "美国情景喜剧《露西秀》的一集。", "b/b4", "The_Lucy_Show_-_Lucy_The_Babysitter.ogv"),
    40108642: ("Big Buck Bunny", "大雄兔 大兔子", "movie", 2008, 635, "Blender Foundation 制作的开放动画短片。",
               "c/c0", "Big_Buck_Bunny_4K.webm"),
}
_ALIASES = {"铁扇公主": "Princess Iron Fan", "鐵扇公主": "Princess Iron Fan", "神女": "The Goddess",
            "露西秀": "The Lucy Show", "福尔摩斯": "Sherlock Holmes", "福爾摩斯": "Sherlock Holmes",
            "大兔子": "Big Buck Bunny", "大雄兔": "Big Buck Bunny", "辛特尔": "Sintel",
            "钢铁之泪": "Tears of Steel", "大象之梦": "Elephants Dream"}


def _plain(value, limit=400):
    if isinstance(value, list):
        value = " · ".join(item for item in value if isinstance(item, str))
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())[:limit]


def _year(value):
    hit = re.search(r"(?<!\d)((?:18|19|20)\d{2})(?!\d)", str(value or ""))
    return int(hit[1]) if hit else None


def _license(raw):
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"https?://creativecommons\.org/(licenses/(?:by(?:-nc)?(?:-nd|-sa)?|by-nd|by-sa)/[1-4]\.0|publicdomain/(?:zero|mark)/1\.0|licenses/publicdomain)/?", raw.strip(), re.I)
    if not match:
        return None
    path = match[1].lower()
    if "publicdomain" in path:
        label = "CC0" if "/zero/" in path else "Public domain"
    else:
        label = "CC " + path.split("/")[1].upper() + " " + path.split("/")[2]
    return label, "https://creativecommons.org/" + path + "/"


def _id(value):
    if not isinstance(value, str):
        return "", ""
    if value.startswith("blender:") and (value[8:] in _BLENDER or value[8:] in _PEERTUBE):
        return "blender", value[8:]
    if re.fullmatch(r"commons:[1-9][0-9]{0,11}", value):
        return "commons", value[8:]
    if re.fullmatch(r"ia:[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", value):
        return "ia", value[3:]
    return "", ""


def _url_parts(url):
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != parts.hostname or parts.fragment:
            return None
        decoded = unquote(parts.path, errors="strict")
        if (re.search(r"[\\\x00-\x1f\x7f]", decoded) or re.search(r"%(?:2f|5c|2e|25)", parts.path, re.I)
                or any(part in {".", ".."} for part in decoded.split("/"))):
            return None
        return parts, decoded
    except (ValueError, UnicodeError):
        return None


def allowed_url(url, id, kind=None):
    """Check the initial file URL and every redirect before opening it."""
    if isinstance(id, str) and id.startswith("public:"):
        return public_direct.allowed_url(url, id, kind)
    if isinstance(id, str) and id.startswith("cinemata:"):
        return cinemata.allowed_url(url, id, kind)
    provider, key = _id(id)
    parsed = _url_parts(url)
    if not parsed:
        return False
    parts, path = parsed
    host = parts.hostname
    if provider == "blender":
        if key in _PEERTUBE:
            return host == "video.blender.org" and not parts.query and path == _PEERTUBE[key].media_path
        return host == "download.blender.org" and path == "/" + _BLENDER[key][5] and not parts.query
    if provider == "commons":
        return bool(host == "upload.wikimedia.org" and not parts.query and re.fullmatch(
            r"/wikipedia/commons/[0-9a-f]/[0-9a-f]{2}/[^/]+", path) and PurePosixPath(path).suffix.lower() in _ALLOWED_VIDEO)
    if provider == "ia":
        if host == "archive.org":
            prefix = "/download/" + key + "/"
            name = path[len(prefix):] if path.startswith(prefix) else ""
        elif re.fullmatch(r"(?:ia|dn)\d{5,8}(?:\.[a-z]{2})?\.archive\.org", host or ""):
            match = re.fullmatch(r"/(?:[0-9]+/)?items/" + re.escape(key) + r"/([^/]+)", path)
            name = match[1] if match else ""
        else:
            return False
        return bool(name and "/" not in name and PurePosixPath(name).suffix.lower() in _ALLOWED_VIDEO
                    and parts.query in ("", "download=1"))
    return False


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json(url):
    request = Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=6) as response:
            body = response.read(4 * 1024 * 1024 + 1)
        if len(body) > 4 * 1024 * 1024:
            raise SourceError("来源返回的数据量过大，请缩小搜索范围。")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (HTTPError, URLError, OSError, ValueError) as exc:
        raise SourceError("公开片库暂时无法读取，请稍后重试。") from exc


def _blender_card(slug):
    if slug in _PEERTUBE:
        film = _PEERTUBE[slug]
        page = "https://video.blender.org/w/" + film.page_id
        image = f"https://video.blender.org/lazy-static/thumbnails/{film.poster_id or film.page_id}.jpg"
        return dict(id="blender:" + slug, title=film.title, aliases=list(film.aliases), year=film.year, duration=film.duration,
                    kind=film.kind, source=_BF, creator="Blender Foundation", description=film.description, page_url=page,
                    quality=f"{film.resolution}p", size=film.size, license=film.license, license_url=film.license_url or page,
                    genres=list(film.genres), thumb=image, poster=image)
    title, alias, year, duration, description, _, size, poster = _BLENDER[slug]
    version = "2.5" if slug == "elephants-dream" else "3.0"
    image = "https://studio.blender.org/files/public/thumbnail/" + poster + "_m.webp"
    genres, quality = {"sintel": (["奇幻", "冒险", "动画"], "1080p"), "tears-of-steel": (["科幻", "动作"], "720p"),
                       "elephants-dream": (["科幻", "动画"], "480p")}[slug]
    return dict(id="blender:" + slug, title=title, aliases=[alias], description=description, year=year,
                kind="movie", duration=duration, quality=quality, size=size, source=_BF, creator="Blender Foundation",
                thumb=image, poster=image, genres=genres,
                page_url="https://studio.blender.org/films/" + slug + "/", license="CC BY " + version,
                license_url="https://creativecommons.org/licenses/by/" + version + "/")


def _featured_card(page):
    title, alias, kind, year, duration, desc, dirs, file = _FEATURED[page]
    name = quote(file, safe="")
    author = {186683949: "万氏兄弟", 141833842: "吴永刚", 93009016: "Desilu Productions",
              40108642: "Blender Foundation"}[page]
    license_name, link = ("CC BY 3.0", "https://creativecommons.org/licenses/by/3.0/") if page == 40108642 else (
        "Public domain", "https://creativecommons.org/publicdomain/mark/1.0/")
    return dict(id=f"commons:{page}", title=title, aliases=[alias], description=desc, kind=kind, year=year,
                duration=duration, source=_WM, creator=author, license=license_name, license_url=link,
                page_url=f"https://commons.wikimedia.org/?curid={page}",
                thumb="https://thumb.wikimedia.org/wikipedia/commons/thumb/" + dirs + "/" + name + "/330px-" + name + ".jpg")


def _archive_card(doc):
    identifier = doc.get("identifier")
    if not isinstance(identifier, str) or not _id("ia:" + identifier)[0]:
        return None
    collections = doc.get("collection", [])
    if isinstance(collections, str):
        collections = [collections]
    if not _IA_COLLECTIONS.intersection(collections) or doc.get("access-restricted-item") in ("true", "1", True):
        return None
    license_info = _license(doc.get("licenseurl"))
    title = _plain(doc.get("title"), 220)
    if not title or _OMIT.search(title) or not license_info:
        return None
    return dict(id="ia:" + identifier, title=title, description=_plain(doc.get("description")), source=_IA,
                kind="tv" if "classic_tv" in collections else "movie", year=_year(doc.get("year") or doc.get("date")),
                creator=_plain(doc.get("creator"), 150), license=license_info[0], license_url=license_info[1],
                thumb="https://archive.org/services/img/" + identifier, page_url="https://archive.org/details/" + identifier)


def _archive_search(term):
    params = [("q", 'mediatype:movies AND (collection:feature_films OR collection:classic_tv OR collection:prelinger)'
               ' AND licenseurl:* AND NOT access-restricted-item:true AND title:"' + term + '"'),
              ("output", "json"), ("rows", 16), ("sort[]", "downloads desc")]
    params.extend(("fl[]", field) for field in _IA_FIELDS)
    data = _json("https://archive.org/advancedsearch.php?" + urlencode(params))
    hits = data.get("response", {}).get("docs")
    if not isinstance(hits, list):
        raise SourceError("Internet Archive 搜索暂时不可用。")
    return [card for item in hits if isinstance(item, dict) and (card := _archive_card(item))]


def _archive_file(identifier, data):
    doc = data.get("metadata") or {}
    if (not isinstance(doc, dict) or doc.get("identifier") != identifier or doc.get("mediatype") != "movies"
            or data.get("is_dark") or not _archive_card(doc)):
        raise SourceError("该条目没有可确认的公开影片许可。")
    choices = []
    for file in data.get("files") or []:
        if not isinstance(file, dict) or str(file.get("private", "")).lower() in ("true", "1"):
            continue
        name = file.get("name")
        if not isinstance(name, str) or "/" in name or _OMIT.search(name):
            continue
        url = "https://archive.org/download/" + identifier + "/" + quote(name, safe="")
        if not allowed_url(url, "ia:" + identifier):
            continue
        try:
            size = int(file.get("size") or 0)
            seconds = float(file.get("length") or 0)
        except (ValueError, TypeError):
            continue
        if size < 1 or not (seconds == 0 or 180 <= seconds < 86400):
            continue
        suffix = PurePosixPath(name).suffix.lower()
        choices.append((seconds, suffix in {".mp4", ".m4v"}, size, name, url, file))
    if not choices:
        raise SourceError("该条目目前没有可直接下载的完整视频格式。")
    # Prefer browser/TV-compatible renditions of the longest program. Refuse
    # multipacks where a single-result label cannot identify which episode to save.
    max_seconds = max(row[0] for row in choices)
    primary = [row for row in choices if row[0] >= max_seconds * .96]
    originals = {row[5].get("original") or row[3] for row in choices if row[0] > 0}
    anchored = {PurePosixPath(str(name)).stem.casefold() for name in originals}
    if len(anchored) > 1 and len({r[5].get("original") or r[3] for r in choices
                                if r[1] and r[0] >= 300}) > 1:
        raise SourceError("该条目包含多个独立节目，请搜索并选择具体一集。")
    _, _, size, name, url, file = max(primary, key=lambda row: (row[1], row[2]))
    return _resolved(_archive_card(doc), name, url, size, file)


def _commons_query(params):
    base = dict(action="query", format="json", formatversion=2, prop="imageinfo", iiprop="url|size|sha1|mime|extmetadata",
                iiurlwidth=320, iiextmetadatafilter=_TEXT_FILTER)
    data = _json("https://commons.wikimedia.org/w/api.php?" + urlencode({**base, **params}))
    if "error" in data:
        raise SourceError("Wikimedia Commons 搜索暂时不可用。")
    return data.get("query", {}).get("pages", [])


def _commons_card(page):
    page_id = page.get("pageid")
    if type(page_id) is not int or page.get("ns") != 6 or not page.get("imageinfo"):
        return None
    info = page["imageinfo"][0]
    name = page.get("title", "").removeprefix("File:")
    identifier = f"commons:{page_id}"
    if (not isinstance(info, dict) or _OMIT.search(name) or not allowed_url(str(info.get("url", "")).split("?", 1)[0], identifier)
            or not isinstance(info.get("duration"), (float, int)) or info["duration"] < 180
            or not isinstance(info.get("size"), int) or info["size"] <= 0):
        return None
    metadata = info.get("extmetadata") or {}
    def field(key):
        return _plain((metadata.get(key) or {}).get("value"), 800)
    license_info = _license(field("LicenseUrl"))
    if not license_info and field("LicenseShortName").casefold() == "public domain":
        license_info = "Public domain", "https://creativecommons.org/publicdomain/mark/1.0/"
    if not license_info:
        return None
    categories = field("Categories")
    kind = ""
    if re.search(r"television (?:broadcasts|episodes|series)|episodes of", categories, re.I):
        kind = "tv"
    elif re.search(r"\bfilms?\b|cinema", categories, re.I):
        kind = "movie"
    thumb = str(info.get("thumburl") or "").split("?", 1)[0]
    if not thumb.startswith(("https://thumb.wikimedia.org/wikipedia/commons/", "https://upload.wikimedia.org/wikipedia/commons/")):
        thumb = ""
    card = dict(id=identifier, title=PurePosixPath(name).stem, description=field("ImageDescription")[:400],
                year=_year(field("DateTimeOriginal")), kind=kind, duration=round(info["duration"]), thumb=thumb,
                source=_WM, creator=field("Artist")[:180], license=license_info[0], license_url=license_info[1],
                page_url=f"https://commons.wikimedia.org/?curid={page_id}")
    if page_id in _FEATURED:
        featured = _featured_card(page_id)
        for key in ("title", "description", "aliases", "kind"):
            card[key] = featured[key]
    return card


def _commons_search(term):
    pages = _commons_query(dict(generator="search", gsrsearch=f'intitle:"{term}" filetype:video', gsrnamespace=6,
                                gsrlimit=12))
    return [card for item in sorted(pages, key=lambda row: row.get("index", 100)) if (card := _commons_card(item))]


def search(query=""):
    """Search metadata only. The empty query returns a hand-picked opening shelf."""
    if not isinstance(query, str) or len(query) > 180:
        raise SourceError("请输入不超过 180 字的片名。")
    clean = " ".join(re.findall(r"[^\W_]+", query, flags=re.UNICODE))
    if query.strip() and not clean:
        return []
    blender = [_blender_card(slug) for slug in (*_PEERTUBE, *_BLENDER)]
    if not clean:
        return sorted(blender + public_direct.catalog(), key=lambda row: (-(row.get("year") or 0), row["title"]))
    term = _ALIASES.get(clean, clean)
    needles = {clean.casefold(), term.casefold()}
    results = public_direct.search(query)
    for row in blender:
        fields = [row["title"], row["source"], str(row["year"]), *row["aliases"], *row["genres"]]
        haystack = " ".join(fields).casefold()
        if any(key in haystack for key in needles):
            results.append(row)
    failures = 0
    lookups = ((cinemata.search, query), (_archive_search, term), (_commons_search, term))
    with ThreadPoolExecutor(max_workers=len(lookups)) as pool:
        futures = [pool.submit(source, title) for source, title in lookups]
        for future in futures:
            try:
                results.extend(future.result())
            except (SourceError, cinemata.SourceError):
                failures += 1
    if failures == len(lookups) and not results:
        raise SourceError("公开片源暂时无法连接，请稍后重试。")
    distinct = {}
    for row in results:
        distinct.setdefault(row["id"], row)
    return list(distinct.values())


lookup = search


def _resolved(card, name, url, size, hashes):
    file = {"name": name, "url": url, "size": size}
    for algorithm, length in (("md5", 32), ("sha1", 40)):
        value = hashes.get(algorithm)
        if isinstance(value, str) and re.fullmatch(f"[0-9a-fA-F]{{{length}}}", value):
            file[algorithm] = value.lower()
    return {**card, **file, "filename": name, "files": [file]}


def resolve(id, kind=None):
    """Reread the provider record and select its file. Kind is a NAS filing choice."""
    if isinstance(id, str) and id.startswith("public:"):
        return public_direct.resolve(id, kind)
    if isinstance(id, str) and id.startswith("cinemata:"):
        return cinemata.resolve(id, kind)
    provider, key = _id(id)
    if provider == "blender":
        card = _blender_card(key)
        if key in _PEERTUBE:
            film = _PEERTUBE[key]
            url = "https://video.blender.org" + film.media_path
            name = card["title"] + ".mp4"
            if key in ("caminandes-2", "caminandes-3"):
                episode = int(key.rsplit("-", 1)[1])
                name = f"Caminandes S01E{episode:02}.mp4"
                if kind in (None, "tv"):
                    card["folder"] = "Caminandes"
            return _resolved(card, name, url, film.size, {})
        path, size = _BLENDER[key][5:7]
        return _resolved(card, path.rsplit("/", 1)[1], "https://download.blender.org/" + path, size, {})
    if provider == "ia":
        return _archive_file(key, _json("https://archive.org/metadata/" + key))
    if provider == "commons":
        pages = _commons_query(dict(pageids=key))
        page = next((p for p in pages if p.get("pageid") == int(key)), {})
        card = _commons_card(page)
        if card:
            info = page["imageinfo"][0]
            name = unquote(urlsplit(info["url"]).path.rsplit("/", 1)[-1])
            return _resolved(card, name, info["url"].split("?", 1)[0], info["size"], info)
    raise SourceError("这个公开片源不存在，或目前没有可确认的授权视频。")
