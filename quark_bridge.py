"""Client for the local Quark worker socket. No Quark credentials enter this app."""

import json
import socket


class BridgeError(RuntimeError):
    def __init__(self, message, status_code=503):
        super().__init__(message)
        self.status_code = status_code


class QuarkBridge:
    def __init__(self, socket_path=None):
        self.socket_path = socket_path

    @property
    def configured(self):
        return bool(self.socket_path)

    @staticmethod
    def _job(job):
        phase = job["status"]
        status = {"running": "resolving", "saved_to_quark": "resolving", "downloaded": "completed"}.get(phase, phase)
        return {
            "job_id": "quark:" + job["job_id"], "id": "quark:" + job["job_id"], "title": job["taskname"],
            "status": status, "phase": phase, "cloud_saved": job["cloud_saved"], "source_type": "quark",
            "message": job["message"], "downloaded_bytes": job["downloaded_bytes"],
            "total_bytes": job["total_bytes"], "files_done": job["files_done"], "files_total": job["files_total"],
            "kind": "tv" if job["library_kind"] == "电视剧" else "movie",
            "created_at": job.get("created_at", ""),
        }

    def _call(self, op, **args):
        if not self.configured:
            raise BridgeError("夸克片源服务尚未连接。")
        request = json.dumps({"op": op, **args}, ensure_ascii=True).encode("ascii") + b"\n"
        if len(request) > 8192:
            raise BridgeError("提交的信息太长，请缩小选择范围。", 400)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(24 if op in {"search", "files"} else 8)
                connection.connect(self.socket_path)
                connection.sendall(request)
                with connection.makefile("rb") as received:
                    line = received.readline(256 * 1024 + 1)
            if not line.endswith(b"\n") or len(line) > 256 * 1024:
                raise ValueError()
            payload = json.loads(line)
            if not isinstance(payload, dict):
                raise ValueError()
            if "error" in payload:
                status = payload.get("status")
                if status not in (400, 404, 409, 429, 502, 503) or not isinstance(payload["error"], str):
                    raise ValueError()
                raise BridgeError(payload["error"], status)
            return payload["data"]
        except (OSError, KeyError, ValueError) as exc:
            raise BridgeError("夸克片源暂时无法连接，请稍后重试。") from exc

    def search(self, query):
        return self._call("search", query=query)

    def register(self, url, title):
        return self._call("register", url=url, title=title)

    def files(self, remote_id):
        return self._call("files", id=remote_id)

    def enqueue(self, remote_id, files, kind, request_id):
        return [self._job(job) for job in self._call("enqueue", id=remote_id, files=files, kind=kind,
                                                    request_id=request_id)]

    def jobs(self):
        return [self._job(job) for job in self._call("jobs")]

    def retry(self, job_id):
        if not isinstance(job_id, str) or not job_id.startswith("quark:"):
            raise BridgeError("找不到这个夸克任务。", 404)
        return self._job(self._call("retry", id=job_id.removeprefix("quark:")))
