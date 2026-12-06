"""Build a personal IMDb ratings shelf from the official non-commercial exports.

Run with python3 imdb_refresh.py --cache-dir /path/to/imdb-cache
The compressed IMDb exports stay in the cache, outside the served catalog.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
import gzip
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


IMDB_DOC = "https://developer.imdb.com/non-commercial-datasets/"
DATASETS = ("title.ratings", "title.basics", "title.akas")
MIN_VOTES = {"movie": 100000, "tv": 25000}
USER_AGENT = "DirectPick/1.0 (personal media catalog)"
CAP = 250
ZH_CHAR = re.compile(r"[\u3400-\u9fff]")
TCONST = re.compile(r"tt\d{7,12}")


def download(cache, name):
    path = cache / (name + ".tsv.gz")
    headers = {"User-Agent": USER_AGENT}
    if path.is_file():
        headers["If-Modified-Since"] = formatdate(path.stat().st_mtime, usegmt=True)
    try:
        response = urlopen(Request("https://datasets.imdbws.com/" + path.name, headers=headers), timeout=60)
    except HTTPError as exc:
        if exc.code == 304 and path.is_file():
            return path
        raise
    with response, NamedTemporaryFile(dir=cache, delete=False) as output:
        temporary = Path(output.name)
        try:
            copyfileobj(response, output, 1024 * 1024)
            if int(response.headers["Content-Length"]) != output.tell():
                raise ValueError(f"{name} 未完整下载")
            modified = parsedate_to_datetime(response.headers["Last-Modified"]).timestamp()
            output.flush()
            os.utime(temporary, (modified, modified))
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def read_rows(path, wanted):
    """Only split and decode the handful of selected rows from the large TSV."""
    with gzip.open(path, "rb") as stream:
        header = next(stream).decode("utf-8").rstrip("\n").split("\t")
        for line in stream:
            key = line[:line.index(b"\t")]
            if key in wanted:
                yield key, dict(zip(header, line.decode("utf-8").rstrip("\n").split("\t")))


def ranking(cache):
    scores = {}
    with gzip.open(cache / "title.ratings.tsv.gz", "rb") as stream:
        next(stream)
        for line in stream:
            key, rating, votes = line.split(b"\t")
            if int(votes) >= min(MIN_VOTES.values()):
                scores[key] = float(rating), int(votes)
    groups = {"movie": [], "tv": []}
    for key, data in read_rows(cache / "title.basics.tsv.gz", scores):
        kind = {"movie": "movie", "tvSeries": "tv", "tvMiniSeries": "tv"}.get(data["titleType"])
        if not kind or data["isAdult"] != "0" or not re.fullmatch(r"[12]\d{3}", data["startYear"]):
            continue
        rating, votes = scores[key]
        if votes < MIN_VOTES[kind]:
            continue
        identifier = key.decode("ascii")
        if not TCONST.fullmatch(identifier):
            continue
        title = data["primaryTitle"]
        original = data["originalTitle"] if data["originalTitle"] != "\\N" else title
        groups[kind].append(dict(id=identifier, type=kind, year=data["startYear"], title=title,
                                 original_title=original, aliases=list(dict.fromkeys([title, original])),
                                 url=f"https://www.imdb.com/title/{identifier}/", rating=rating, votes=votes,
                                 genres=[] if data["genres"] == "\\N" else data["genres"].split(",")))
    for kind in groups:
        groups[kind].sort(key=lambda row: (-row["rating"], -row["votes"], row["id"]))
        groups[kind] = groups[kind][:CAP]
        if len(groups[kind]) != CAP:
            raise ValueError(f"IMDb 的 {kind} 条目不足，保留旧快照")
        for rank, row in enumerate(groups[kind], 1):
            row["rank"] = rank
    return groups


def localize(cache, rows):
    candidates = {row["id"].encode(): [] for row in rows}
    for key, data in read_rows(cache / "title.akas.tsv.gz", candidates):
        region = data["region"]
        title = data["title"].strip()
        if region not in ("CN", "HK", "TW") or not ZH_CHAR.search(title):
            continue
        order = (("CN", "TW", "HK").index(region), "imdbDisplay" not in data["types"].split(","),
                 int(data["ordering"]))
        candidates[key].append((order, title))
    for row in rows:
        choices = [name for _, name in sorted(candidates[row["id"].encode()])]
        if choices:
            row["title"] = choices[0]
        row["aliases"] = [a for a in dict.fromkeys([*row["aliases"], *choices]) if a != row["title"]][:16]


class ArtworkRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlsplit(newurl)
        if (parts.scheme != "https" or parts.netloc not in ("images.metahub.space", "live.metahub.space")
                or parts.path != urlsplit(req.full_url).path or parts.query or parts.fragment):
            raise ValueError("海报重定向与 IMDb 编号不符")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_image(url):
    request = Request(url, headers={"Range": "bytes=0-255", "User-Agent": USER_AGENT})
    for _ in range(2):
        try:
            with build_opener(ArtworkRedirect).open(request, timeout=8) as response:
                header = response.read(256)
                media = response.headers.get_content_type()
                recognized = ((media == "image/jpeg" and header.startswith(b"\xff\xd8\xff"))
                              or (media == "image/png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
                              or (media == "image/webp" and header[:4] == b"RIFF" and header[8:12] == b"WEBP"))
                if recognized:
                    return url
        except (OSError, ValueError, HTTPException, URLError):
            continue
    return ""


def tvmaze(row):
    identifier = row["id"]
    # IMDb lists Blackadder's third series as its own work. TVmaze puts it
    # under the original show, and gives this season its own title and artwork.
    season = identifier == "tt0092324"
    endpoint = ("https://api.tvmaze.com/seasons/4674" if season else
                "https://api.tvmaze.com/lookup/shows?imdb=" + identifier)
    with urlopen(Request(endpoint, headers={"User-Agent": USER_AGENT}), timeout=7) as response:
        data = json.loads(response.read(1024 * 1024))
    if season:
        if data.get("name") != row["original_title"] or (data.get("premiereDate") or "")[:4] != row["year"]:
            return {}
    elif (data.get("externals") or {}).get("imdb") != identifier:
        return {}
    page = data.get("url", "")
    image = (data.get("image") or {}).get("medium", "")
    if (not re.fullmatch(r"https://www\.tvmaze\.com/(?:shows|seasons)/[0-9]+/[a-z0-9-]+", page)
            or not re.fullmatch(r"https://static\.tvmaze\.com/uploads/images/medium_portrait/[0-9]+/[0-9]+\.jpg", image)):
        return {}
    return {"poster": image, "poster_source": "TVmaze", "poster_page": page} if check_image(image) else {}


def poster(row):
    # Cinemeta's public artwork endpoint is keyed by the same IMDb title ID.
    url = f"https://images.metahub.space/poster/small/{row['id']}/img"
    if check_image(url):
        return {"poster": url}
    if row["type"] == "tv":
        try:
            return tvmaze(row)
        except (OSError, ValueError, HTTPException):
            pass
    return {}


def write_snapshot(cache, output, as_of):
    groups = ranking(cache)
    rows = groups["movie"] + groups["tv"]
    with ThreadPoolExecutor(max_workers=8) as executor:
        checks = [executor.submit(poster, row) for row in rows]
        localize(cache, rows)
        for row, result in zip(rows, checks):
            row.update(result.result())
    save(groups, output, as_of)


def save(groups, output, as_of):
    missing = [row["id"] for rows in groups.values() for row in rows if not row.get("poster")]
    if missing:
        raise ValueError("海报未通过图片检查，保留旧快照：" + ", ".join(missing))
    payload = dict(source="IMDb 公开评分 · 电影至少 10 万票，剧集至少 2.5 万票",
                   source_url=IMDB_DOC, as_of=as_of.isoformat(),
                   methodology="各取 250 部，按 IMDb 评分降序，同分按票数降序。剧集含迷你剧。",
                   poster_source="Cinemeta、TVmaze", movies=groups["movie"], series=groups["tv"])
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.chmod(temporary, 0o644)
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("catalog") / "imdb.json")
    args = parser.parse_args()
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=3) as executor:
        paths = list(executor.map(lambda name: download(args.cache_dir, name), DATASETS))
    # Identify the ratings release, not the day a cached dataset is processed.
    data_day = datetime.fromtimestamp(paths[0].stat().st_mtime, timezone.utc).date()
    write_snapshot(args.cache_dir, args.output, data_day)


if __name__ == "__main__":
    main()
