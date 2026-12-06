"""LAN entry point for selecting and downloading public media to this NAS."""
import gzip
from functools import lru_cache
import hashlib
import hmac
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
import traceback
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, request, send_file, url_for
from werkzeug.exceptions import BadRequest, HTTPException, RequestEntityTooLarge

import library
from extra_sources import ExtraError, ExtraReads, ExtraSources
from matches import Matcher, names, normalized, same_work
from transfers import DEFAULT_RANGE_CONNECTIONS, DownloadError, Queue


QUERY_FIELDS = {
    "catalog": {"board", "q", "kind", "genre", "sort", "page", "direct", "catalog_only"},
    "search": {"q", "attempt", "verified", "async"},
    "extra_search": {"q", "kind", "year", "work_id", "attempt", "progressive"},
    "find_sources": {"id"},
}


def argument(name, default="", *, choices=None, pattern=None, message=None):
    values = request.args.getlist(name)
    value = values[0] if values else default
    if (len(values) > 1 or choices is not None and value not in choices
            or pattern is not None and not re.fullmatch(pattern, value)):
        raise ExtraError(message or f"参数 {name} 无效，请只填写一次。", field=name)
    return value


def search_term(*, required=False):
    raw = argument("q")
    term = raw.strip()
    if (len(raw) > 150 or any(ord(char) < 32 or ord(char) == 127 for char in raw)
            or required and not any(char.isalnum() for char in term)):
        raise ExtraError("q 请填写 150 字以内的片名。", field="q")
    return term


@lru_cache(maxsize=4)
def _compressed_asset(path, modified):
    del modified  # Invalidate the cached gzip representation when the file changes.
    encoded = gzip.compress(path.read_bytes(), compresslevel=5, mtime=0)
    return encoded, hashlib.sha256(encoded).hexdigest()


def _source_search_hint(query, kind):
    term = normalized(query)
    if not term:
        return None
    matches = library.items("all", query, kind=kind, limit=12)["items"]
    exact = [work for work in matches if term in names(work)]
    preferred = next((work for work in exact if re.search(r"[a-zA-Z]", work.get("original_title", ""))), None)
    preferred = preferred or library.search_identity(query, kind)
    if not preferred:
        return None

    variants = [preferred["title"], *preferred["aliases"]]
    for work in matches:
        subtitle = re.split(r"[：:]", work["title"], maxsplit=1)
        if len(subtitle) == 2 and normalized(subtitle[0]) == term:
            variants.append(work["title"])
    return {"title": query, "original_title": preferred["original_title"], "free_text": True,
            "aliases": list(dict.fromkeys(value for value in variants if normalized(value) != term))[:6]}


def create_app(config=None, *, provider=None, extra=None):
    if provider is None:
        import sources as provider
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config.update(DATA_DIR=os.getenv("DIRECT_PICK_DATA", "/data"),
                      MOVIES_DIR=os.getenv("DIRECT_PICK_MOVIES", "/media/movies"),
                      TV_DIR=os.getenv("DIRECT_PICK_TV", "/media/tv"),
                      WORKERS=os.getenv("DIRECT_PICK_WORKERS", "2"), START_WORKERS=True, MAX_CONTENT_LENGTH=8192,
                      CATALOG_REFRESH=os.getenv("DIRECT_PICK_CATALOG_REFRESH", "1") != "0",
                      MAX_CONNECTIONS=os.getenv("DIRECT_PICK_MAX_CONNECTIONS", DEFAULT_RANGE_CONNECTIONS),
                      EXTRA_HOSTS=os.getenv("DIRECT_PICK_TRUSTED_HOSTS", ""),
                      PANSOU_URL=os.getenv("DIRECT_PICK_PANSOU_URL", ""),
                      PROWLARR_URL=os.getenv("DIRECT_PICK_PROWLARR_URL", ""),
                      PROWLARR_PROVIDER_FILE=os.getenv("DIRECT_PICK_PROWLARR_PROVIDER_FILE", ""),
                      NATIVE_DOWNLOAD_BIN=os.getenv("DIRECT_PICK_NATIVE_BIN", ""),
                      NATIVE_DOWNLOAD_PROFILE=os.getenv("DIRECT_PICK_NATIVE_PROFILE", "direct-pick-native"),
                      NATIVE_DOWNLOAD_HOME=os.getenv("DIRECT_PICK_NATIVE_HOME", ""),
                      NATIVE_ENROLLMENT_FILE=os.getenv("DIRECT_PICK_NATIVE_ENROLLMENT_FILE", ""),
                      NATIVE_MOVIES=os.getenv("DIRECT_PICK_NATIVE_MOVIES", ""),
                      NATIVE_TV=os.getenv("DIRECT_PICK_NATIVE_TV", ""),
                      NATIVE_OWNER_ID=os.getenv("DIRECT_PICK_NATIVE_OWNER_ID", ""),
                      QUARK_BRIDGE_SOCKET=os.getenv("DIRECT_PICK_QUARK_BRIDGE", ""))
    app.config.update(config or {})
    queue = Queue(app.config["DATA_DIR"], app.config["MOVIES_DIR"], app.config["TV_DIR"],
                  provider, workers=app.config["WORKERS"], max_connections=app.config["MAX_CONNECTIONS"])
    matcher = Matcher(queue, provider)
    extra = ExtraSources.configured(app.config) if extra is None else extra
    enrollment = None
    enrollment_file = app.config["NATIVE_ENROLLMENT_FILE"]
    if enrollment_file and Path(enrollment_file).is_file():
        from native_setup import NativeEnrollment, NativeSetupError

        try:
            with Path(enrollment_file).open(encoding="utf-8") as stream:
                challenge = json.load(stream)
            enrollment = NativeEnrollment(Path(app.config["DATA_DIR"]) / "native", challenge["sha256"],
                                          challenge["expires_at"], profile=app.config["NATIVE_DOWNLOAD_PROFILE"])
        except (OSError, TypeError, ValueError, KeyError):
            app.logger.warning("Native download enrollment is unavailable.")
    app.extensions["direct_queue"] = queue
    searches = threading.BoundedSemaphore(4)
    douban_images = threading.BoundedSemaphore(6)
    extra_reads = ExtraReads()
    extra_hosts = {h.lower().strip() for h in str(app.config["EXTRA_HOSTS"]).split(",") if h.strip()}
    allowed_hosts = {"127.0.0.1", "localhost", "::1"} | extra_hosts
    page_token = secrets.token_urlsafe(32)
    static = Path(app.static_folder)
    template = (static / "index.html").read_text(encoding="utf-8")
    page = template.replace('<meta name="direct-pick-page" content="">',
                            f'<meta name="direct-pick-page" content="{page_token}">', 1)
    # Render through the NAS relay without waiting for a separate stylesheet request.
    stylesheet = (static / "styles.css").read_text(encoding="utf-8")
    page = re.sub(r'<link rel="stylesheet" href="/static/styles\.css\?v=[a-zA-Z0-9_-]+">',
                  lambda _: f"<style>\n{stylesheet}\n</style>", page, count=1)
    asset_versions = dict(re.findall(r'"/static/(app\.js|styles\.css)\?v=([a-zA-Z0-9_-]+)"', template))
    page_mutations = {"add_job", "add_extra_job", "extra_link", "retry", "job_tracker"}
    if app.config["START_WORKERS"]:
        queue.start()
        extra.start()
    if app.config["START_WORKERS"] and app.config["CATALOG_REFRESH"]:
        from catalog_nightly import watch as refresh_catalogs
        threading.Thread(target=refresh_catalogs, args=(library.IMDB_UPDATED, library.BUNDLED, library.LIVE),
                         name="nightly-catalog-refresh", daemon=True).start()

    def same_origin(host):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        origin = request.headers.get("Origin")
        if not origin:
            return True
        try:
            source = urlsplit(origin)
            scheme = request.scheme
            if host.hostname in extra_hosts and request.headers.get("X-Forwarded-Proto") == "https":
                scheme = "https"
            port = 443 if scheme == "https" else 80
            return (source.scheme == scheme and source.hostname == host.hostname and source.port != 0 and
                    (source.port or port) == (host.port or port) and source.username is None and
                    source.password is None and not (source.path or source.query or source.fragment))
        except ValueError:
            return False

    @app.before_request
    def protect_mutations():
        g.request_id = secrets.token_hex(8)
        g.started = time.monotonic()
        try:
            raw_host = request.environ.get("HTTP_HOST", "")
            host = urlsplit("//" + raw_host)
            if (not host.hostname or host.hostname not in allowed_hosts or host.username is not None or
                    host.password is not None or host.path or host.query or host.fragment or not raw_host.isascii() or
                    any(c.isspace() or c in ",\\" for c in raw_host) or host.port == 0):
                raise ValueError
        except ValueError:
            return jsonify(error="访问地址未获此服务允许。", code="untrusted_host"), 400
        allowed = QUERY_FIELDS.get(request.endpoint)
        if allowed is not None and set(request.args) - allowed:
            raise ExtraError(f"包含未知查询参数。此接口接受 {'、'.join(sorted(allowed))}。")
        if request.method == "POST":
            if not same_origin(host):
                proof = request.headers.get("X-Direct-Pick-Page", "")
                # A native relay can rewrite Origin or Fetch Metadata. Only the same-origin page can read its proof.
                if request.endpoint not in page_mutations:
                    return jsonify(error="请在选片页面中提交。"), 403
                if len(proof) != len(page_token) or not proof.isascii() or not hmac.compare_digest(proof, page_token):
                    return jsonify(error="下载请求校验失败，请关闭并重新打开「直达影视」后再试。"), 403
            if not request.is_json:
                return jsonify(error="请使用选片页面提交 JSON。"), 415

    @app.after_request
    def web_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://archive.org https://*.archive.org https://commons.wikimedia.org "
            "https://upload.wikimedia.org https://thumb.wikimedia.org https://*.blender.org https://blender.org "
            "https://*.nflxso.net https://*.nflximg.net https://*.nflxext.com https://*.nflximg.com "
            "https://*.iqiyipic.com https://*.loc.gov https://*.netflix.com https://*.nasa.gov https://cinemata.org "
            "https://images.metahub.space https://live.metahub.space https://static.tvmaze.com https://*.mzstatic.com "
            "https://cms-bucket.ws.126.net https://cms-bucket.nosdn.127.net https://dingyue.nosdn.127.net "
            "https://*.img.cctvpic.com; "
            "connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'")
        if request.path.startswith("/api/") or request.endpoint == "health":
            response.headers["X-Request-ID"] = g.request_id
            if request.endpoint != "douban_poster" or response.status_code != 200:
                response.headers["Cache-Control"] = "no-store"
            if response.status_code >= 400 and response.is_json:
                payload = response.get_json()
                payload["request_id"] = g.request_id
                payload.setdefault("code", {400: "invalid_request", 403: "forbidden", 404: "not_found",
                                            405: "method_not_allowed", 415: "json_required", 429: "busy",
                                            502: "invalid_upstream", 503: "unavailable"}.get(response.status_code,
                                                                                            "request_failed"))
                response.set_data(app.json.dumps(payload))
        elapsed = round((time.monotonic() - g.started) * 1000)
        if response.status_code >= 500:
            response.headers["X-Request-ID"] = g.request_id
            error = g.get("failure")
            stack = traceback.extract_tb(error.__traceback__) if error else ()
            location = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in stack[-4:])
            app.logger.error("event=request_failed request_id=%s endpoint=%s status=%d elapsed_ms=%d cause=%s location=%s",
                             g.request_id, request.endpoint, response.status_code, elapsed,
                             type(error).__name__ if error else "-", location or "-")
        elif elapsed > 2000 and request.path.startswith("/api/"):
            app.logger.warning("event=request_slow request_id=%s endpoint=%s status=%d elapsed_ms=%d",
                               g.request_id, request.endpoint, response.status_code, elapsed)
        if request.endpoint == "catalog" and response.status_code == 200:
            response.vary.add("Accept-Encoding")
            if request.method == "GET" and request.accept_encodings["gzip"] > 0 and response.content_length >= 1024:
                response.set_data(gzip.compress(response.get_data(), compresslevel=3, mtime=0))
                response.headers["Content-Encoding"] = "gzip"
        return response

    @app.errorhandler(BadRequest)
    def malformed(_error):
        return jsonify(error="请求体格式无效，请发送合法的 JSON。", code="invalid_json"), 400

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_error):
        return jsonify(error="请求体不能超过 8 KiB。", code="body_too_large"), 413

    @app.errorhandler(ExtraError)
    def extra_error(error):
        payload = {"error": str(error)}
        if error.field:
            payload["field"] = error.field
        g.failure = error.__cause__ or error
        return jsonify(payload), error.status

    @app.errorhandler(HTTPException)
    def http_error(error):
        if not request.path.startswith("/api/"):
            return error
        response = error.get_response()
        message = {404: "没有这个 API，请检查请求路径。", 405: "此 API 不支持该请求方法。"}.get(
            error.code, "无法处理此请求，请检查参数。")
        response.set_data(app.json.dumps({"error": message}))
        response.mimetype = "application/json"
        return response

    @app.errorhandler(Exception)
    def server_error(error):
        if app.testing:
            raise error
        g.failure = error
        return jsonify(error="服务处理失败，请提供请求编号以便排查。", code="internal_error"), 500

    @app.get("/")
    def home():
        return Response(page, mimetype="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/static/app.js", defaults={"filename": "app.js"})
    @app.get("/static/styles.css", defaults={"filename": "styles.css"})
    def bundle(filename):
        if request.accept_encodings["gzip"] > 0 and "Range" not in request.headers:
            path = Path(app.static_folder) / filename
            info = path.stat()
            payload, tag = _compressed_asset(path, info.st_mtime_ns)
            response = send_file(BytesIO(payload), download_name=filename, etag=tag, last_modified=info.st_mtime)
            response.headers["Content-Encoding"] = "gzip"
        else:
            response = app.send_static_file(filename)
        response.vary.add("Accept-Encoding")
        version = asset_versions.get(filename)
        if version and request.args.get("v") == version:
            response.cache_control.no_cache = None
            response.cache_control.public = True
            response.cache_control.max_age = 86400
            response.cache_control.immutable = True
        return response

    @app.get("/native-authorization")
    def native_authorization_page():
        if enrollment is None or not Path(enrollment_file).is_file():
            return "授权入口已关闭。", 404
        response = app.send_static_file("native-authorization.html")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    def health():
        with queue.db() as db:
            db.execute("SELECT 1").fetchone()
        workers = sum(thread.is_alive() for thread in queue.worker_threads)
        state = "disabled" if not app.config["START_WORKERS"] else (
            "starting" if not queue.worker_threads else "ready" if workers == queue.workers else "degraded"
        )
        return jsonify(status="ok", queue=state, active_workers=workers)

    @app.post("/api/operator/native-authorization")
    def native_authorization():
        secret = request.headers.get("X-Direct-Pick-Setup", "")
        if (enrollment is None or not Path(enrollment_file).is_file()
                or not re.fullmatch(r"[A-Za-z0-9_-]{40,100}", secret)):
            return jsonify(error="没有待授权的设置。"), 404
        data = request.get_json()
        if not isinstance(data, dict):
            return jsonify(error="授权操作格式无效。"), 400
        action = data.get("action")
        try:
            if action == "start" and set(data) == {"action"}:
                return jsonify(enrollment.start(secret))
            if action == "status" and set(data) == {"action"}:
                return jsonify(enrollment.status(secret))
            if action == "submit" and set(data) == {"action", "code"}:
                result = enrollment.submit(secret, data["code"])
                if result.get("authorized"):
                    extra.start()
                return jsonify(result)
        except NativeSetupError as error:
            return jsonify(error=str(error)), getattr(error, "status_code", 400)
        return jsonify(error="授权操作格式无效。"), 400

    def read_public_sources(query, verified):
        if not searches.acquire(blocking=False):
            raise ExtraError("搜索服务正忙，请稍后再试。", 429)
        try:
            result = provider.search(query)
            if not isinstance(result, list):
                raise ExtraError("来源未返回有效片目。", 502)
            if query and verified:
                result = matcher.confirm(result, limit=12)
            queue.record_hits(result)
            return result
        except ExtraError:
            raise
        except (OSError, ValueError) as error:
            raise ExtraError("暂时无法读取公开片单，请稍后重试。", 503) from error
        finally:
            searches.release()

    @app.get("/api/search")
    def search():
        query = search_term()
        attempt = argument("attempt", pattern=r"[0-9]{0,16}")
        verified = argument("verified", "0", choices=("0", "1")) == "1"
        asynchronous = argument("async", "0", choices=("0", "1")) == "1"
        if query and asynchronous:
            result = extra_reads.poll(("public", query, verified, attempt), lambda: read_public_sources(query, verified))
            if result is None:
                return jsonify(pending=True, results=[]), 202
        else:
            result = read_public_sources(query, verified)
        return jsonify(results=result)

    @app.get("/api/catalog")
    def catalog():
        board = library.public_board(argument("board"))
        if board not in (*library.BOARDS, "all"):
            raise ExtraError("board 请选择现有片单。", field="board")
        query = search_term()
        kind = argument("kind", choices=("", "movie", "tv"), message="kind 应为 movie 或 tv。")
        genre = argument("genre", choices=("", *library.GENRES), message="genre 请选择现有题材。")
        sort = argument("sort", "default", choices=library.SORT_ORDERS, message="sort 应为 default、date 或 rating。")
        only_direct = argument("direct", "0", choices=("0", "1"), message="direct 应为 0 或 1。") == "1"
        catalog_only = argument("catalog_only", "0", choices=("0", "1")) == "1" and not only_direct
        page = int(argument("page", "1", pattern=r"[0-9]{1,4}", message="page 应为 1 至 5000 之间的整数。"))
        if not 1 <= page <= 5000:
            raise ExtraError("page 应为 1 至 5000 之间的整数。", field="page")
        try:
            term = normalized(query)
            picks, pick_pages = [], 0
            if (not genre and sort == "default" and board not in {"new-releases", *library.EXTRA_BOARDS}
                    and (page == 1 or board == "china") and (not catalog_only or board not in {"all", "china"})):
                picks = [card for card in matcher.public_cards() if board in card.get("boards", []) and
                         (not kind or kind == card.get("kind")) and
                         (not query or term and any(term in name for name in names(card)))]
                if board == "china":
                    per_page = 8
                    pick_pages = (len(picks) + per_page - 1) // per_page
                    start = (page - 1) * per_page
                    picks = matcher.confirm(picks[start:start + per_page], limit=per_page)
                elif catalog_only:
                    picks = matcher.cached_direct(picks)
                elif board != "imdb" or only_direct:
                    picks = matcher.confirm(picks)
            statuses = matcher.statuses()
            confirmed = {identifier for identifier, status in statuses.items() if status == "found"}
            if only_direct:
                confirmed |= matcher.verified_metadata(library.iter_items())
            result = library.items(board, query=query, page=page, kind=kind, limit=24,
                                   only_ids=confirmed if only_direct else None, genre=genre, sort=sort, include_info=True)
            if not only_direct:
                confirmed |= matcher.verified_metadata(result["items"])
            for work in result["items"]:
                work["availability"] = "found" if work["id"] in confirmed else statuses.get(work["id"], "unknown")
                if work["id"].startswith("douban:") and work["poster"]:
                    work["poster"] = url_for("douban_poster", subject=work["id"].split(":", 1)[1])
            # IMDb's rating order is preserved. Out-of-chart releases can supplement the direct-only view.
            if board == "imdb":
                picks = [card for card in picks if only_direct and
                         not any(same_work(work, card) for work in result["items"])]
            result["pages"] = max(result["pages"], pick_pages)
            result["picks"] = picks
            return jsonify(result)
        except (OSError, ValueError) as error:
            raise ExtraError("片单暂时无法读取。", 503) from error

    @app.get("/api/catalog/douban-poster/<subject>")
    def douban_poster(subject):
        from douban_refresh import poster

        if not re.fullmatch(r"[1-9][0-9]{0,17}", subject):
            return Response(status=404)
        try:
            work = library.find(f"douban:{subject}")
        except (OSError, ValueError):
            return Response(status=503)
        if not work or not work["poster"]:
            return Response(status=404)
        if not douban_images.acquire(timeout=2):
            return Response(status=503)
        try:
            content, content_type = poster(work["poster"])
        except (OSError, ValueError):
            return Response(status=502)
        finally:
            douban_images.release()
        image = Response(content, mimetype=content_type)
        image.cache_control.public = True
        image.cache_control.max_age = 3600
        return image

    @app.get("/api/matches")
    def find_sources():
        identifier = argument("id", pattern=r"[^\x00-\x20\x7f]{1,100}", message="id 应为片单中的影片编号。")
        if not searches.acquire(blocking=False):
            return jsonify(error="片源查询正忙，请稍后再试。"), 429
        try:
            work = library.find(identifier)
            if not work:
                return jsonify(error="这部影片已不在当前片单。"), 404
            status, cards = matcher.match(work)
            return jsonify(status=status, results=cards)
        except (OSError, ValueError) as error:
            raise ExtraError("片源暂时无法读取，请稍后重试。", 503) from error
        finally:
            searches.release()

    @app.get("/api/jobs")
    def jobs():
        external, pending, stale = extra.jobs()
        current = queue.jobs() + external
        current.sort(key=lambda job: str(job.get("created_at", "")), reverse=True)
        return jsonify(jobs=current[:150], jobs_pending=pending, jobs_stale=stale)

    @app.get("/api/extra-sources")
    def extra_search():
        query = search_term(required=True)
        kind = argument("kind", choices=("", "movie", "tv"), message="kind 应为 movie 或 tv。")
        year = argument("year", pattern=r"(?:(?:18|19|20)[0-9]{2})?", message="year 应为四位年份。")
        work_id = argument("work_id", pattern=r"[^\x00-\x20\x7f]{0,100}", message="work_id 应为片单中的影片编号。")
        attempt = argument("attempt", pattern=r"[0-9]{0,16}")
        work = library.find(work_id) if work_id else None
        if work_id and work is None:
            raise ExtraError("这部影片已不在当前片单。", 404)
        if work:
            query, kind = work["title"], work["kind"]
        elif year:
            work = {"title": query, "year": year}
        progressive = argument("progressive", "0", choices=("0", "1")) == "1"
        key = ("search", query, kind, year, work_id, attempt, progressive)
        if progressive:
            result = extra_reads.poll(key, lambda publish: extra.search(
                query, kind, work or _source_search_hint(query, kind), publish=publish), progressive=True)
        else:
            result = extra_reads.poll(key, lambda: extra.search(query, kind, work or _source_search_hint(query, kind)))
        if result is None:
            return jsonify(pending=True, results=[], warnings=[], available={}), 202
        return jsonify(result), 202 if result.get("pending") else 200

    @app.get("/api/extra-sources/<token>")
    def extra_files(token):
        result = extra_reads.poll(("files", token), lambda: extra.files(token))
        if result is None:
            return jsonify(pending=True, files=[]), 202
        return jsonify(files=result)

    @app.post("/api/extra-links")
    def extra_link():
        data = request.get_json()
        if (not isinstance(data, dict) or set(data) != {"url", "title"} or not isinstance(data["url"], str)
                or len(data["url"]) > 2200 or not isinstance(data["title"], str)
                or not 1 <= len(data["title"].strip()) <= 150):
            raise ExtraError("请填写影片名和要解析的夸克分享链接。")
        return jsonify(result=extra.register(data["url"].strip(), data["title"].strip()))

    @app.post("/api/extra-jobs")
    def add_extra_job():
        data = request.get_json()
        if (not isinstance(data, dict) or not {"id", "kind"} <= set(data) <= {"id", "kind", "files"}
                or data["kind"] not in ("movie", "tv")):
            raise ExtraError("请选择片目及保存分类。")
        submitted = extra.enqueue(data["id"], data["kind"], data.get("files", []))
        return jsonify(job=submitted[0], jobs=submitted), 202

    @app.post("/api/jobs")
    def add_job():
        data = request.get_json()
        if not isinstance(data, dict) or set(data) != {"id", "kind"}:
            return jsonify(error="请选择片目及保存分类。"), 400
        try:
            job = queue.enqueue(data["id"], data["kind"])
        except DownloadError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(job=job), 202

    @app.post("/api/jobs/<job_id>/retry")
    def retry(job_id):
        if request.get_data() and request.get_json() != {}:
            return jsonify(error="重试请求不需要附加参数。"), 400
        if job_id.startswith(("native-", "magnet:", "quark:")):
            return jsonify(job=extra.retry(job_id)), 202
        try:
            job = queue.retry(job_id)
        except KeyError:
            return jsonify(error="找不到这个任务。"), 404
        return jsonify(job=job), 202

    @app.route("/api/jobs/<job_id>/tracker", methods=["GET", "POST"])
    def job_tracker(job_id):
        enabled = None
        if request.method == "POST":
            data = request.get_json()
            if not isinstance(data, dict) or set(data) != {"enabled"} or type(data["enabled"]) is not bool:
                return jsonify(error="请选择启用或关闭 Tracker。"), 400
            enabled = data["enabled"]
        job = extra.tracker(job_id, enabled)
        if job is None:
            return jsonify(pending=True), 202
        return jsonify(job=job)

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), threaded=True, debug=False)
