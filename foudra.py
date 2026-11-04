#
# Copyright (c) 2026, Kalopa Robotics Limited
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# foudra: a small client for the Foudra API, standard library only.
#
# Copy this one file beside your script, or import it from here; the other
# tools do. It does the parts every script needs and is easy to get wrong:
# the key on every request, paging, multipart uploads, streamed downloads,
# Foudra's error messages, and retrying only what is safe to retry.
#
#    from foudra import Foudra, FoudraError
#
#    api = Foudra.from_env()            # FOUDRA_URL and FOUDRA_API_KEY
#    for p in api.every("/api/parts", category="504"):
#        print(p["part_number"], p["name"])
#    part = api.post("/api/parts", {"category_code": "504", "name": "Bracket",
#                                   "part_type": "sub_assembly"})["data"]
#    api.upload(f"/api/parts/{part['id']}/documents", "bracket.bgcode", type="gcode")
#
# The developer manual, https://foudra.com/developers, explains the API;
# https://foudra.com/help/api/index lists every endpoint.
#
import hashlib
import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

__all__ = ["Foudra", "FoudraError", "Response"]


class FoudraError(Exception):
    """Foudra refused a request, or couldn't be reached. str() is a line
    fit to show a person: the method, the path, the status and Foudra's
    own message."""

    def __init__(self, method, path, status, message):
        super().__init__(f"{method} {path}: {status or 'unreachable'}: {message}")
        self.method, self.path, self.status, self.message = method, path, status, message


class Response:
    """What request() returns: the status, the headers and the decoded
    JSON (None for an empty answer)."""

    def __init__(self, status, headers, data):
        self.status, self.headers, self.data = status, headers, data


# Worth trying again: the request may not have reached Foudra, or Foudra
# was being restarted. A 4xx is an answer, and would be the same again.
_RETRY_STATUS = {502, 503, 504}


class Foudra:
    def __init__(self, url, key, timeout=60, retries=4):
        self.base = url.rstrip("/")
        self.key = key
        self.timeout = timeout
        self.retries = retries

    @classmethod
    def from_env(cls, **kw):
        """A client from FOUDRA_URL and FOUDRA_API_KEY, or SystemExit
        saying they're missing."""
        url, key = os.environ.get("FOUDRA_URL"), os.environ.get("FOUDRA_API_KEY")
        if not url or not key:
            raise SystemExit("set FOUDRA_URL (https://<company>.foudra.com) and FOUDRA_API_KEY (fdr_…)")
        return cls(url, key, **kw)

    # --- the one request ---------------------------------------------------

    def request(self, method, path, body=None, params=None, headers=None, raw=None, content_type=None):
        """Send one request and return a Response. body is sent as JSON;
        raw, with its content_type, as it is. Retries a failure that may
        not have reached Foudra, or a 502/503/504, when the request is
        safe to repeat: GET, PUT and DELETE always, a POST only when it
        carries an Idempotency-Key."""
        url = self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        hdrs = {"Authorization": "Bearer " + self.key, "Accept": "application/json", **(headers or {})}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            content_type = "application/json"
        if content_type:
            hdrs["Content-Type"] = content_type
        safe = method != "POST" or "Idempotency-Key" in hdrs

        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    text = r.read()
                    return Response(r.status, r.headers, json.loads(text) if text else None)
            except urllib.error.HTTPError as e:
                if e.code in _RETRY_STATUS and safe and attempt < self.retries:
                    self._pause(attempt, e.headers.get("Retry-After"))
                    continue
                raise FoudraError(method, path, e.code, _message(e)) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if safe and attempt < self.retries:
                    self._pause(attempt, None)
                    continue
                raise FoudraError(method, path, None, getattr(e, "reason", e)) from None

    @staticmethod
    def _pause(attempt, retry_after):
        """1, 2, 4, 8 seconds, or what the server asked for."""
        try:
            wait = float(retry_after)
        except (TypeError, ValueError):
            wait = 2 ** attempt
        time.sleep(min(wait, 60))

    # --- JSON ----------------------------------------------------------------

    def get(self, path, **params):
        return self.request("GET", path, params=params).data

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body=body, **kw).data

    def put(self, path, body, **kw):
        return self.request("PUT", path, body=body, **kw).data

    def delete(self, path):
        return self.request("DELETE", path).data

    def every(self, path, per=100, **params):
        """Every row of a paged list, fetching a page at a time."""
        page = 1
        while True:
            out = self.get(path, page=page, per=per, **params)
            yield from out["data"]
            if page >= out.get("pages", 1):
                return
            page += 1

    def find_part(self, part_number):
        """The part with exactly this part number, or None. (A search for
        a number can match others that contain it.)"""
        for p in self.get("/api/parts", q=part_number, per=10)["data"]:
            if p["part_number"] == part_number:
                return p
        return None

    # --- files -------------------------------------------------------------

    def upload(self, path, filename, **fields):
        """POST a file as multipart form data, the file in the field "file"
        and any fields beside it (a document's type, title, revision)."""
        boundary = uuid.uuid4().hex
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        parts = []
        for name, value in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        with open(filename, "rb") as f:
            content = f.read()
        base = os.path.basename(filename).replace('"', "")
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{base}"\r\n'
                     f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        return self.request("POST", path, raw=b"".join(parts),
                            content_type=f"multipart/form-data; boundary={boundary}").data

    def download(self, path, dest):
        """Stream a file (a document's or image's url) to dest; returns its
        SHA-256, to compare with the one in the list."""
        req = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer " + self.key})
        h = hashlib.sha256()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r, open(dest, "wb") as f:
                while chunk := r.read(1 << 16):
                    f.write(chunk)
                    h.update(chunk)
        except urllib.error.HTTPError as e:
            raise FoudraError("GET", path, e.code, _message(e)) from None
        except urllib.error.URLError as e:
            raise FoudraError("GET", path, None, e.reason) from None
        return h.hexdigest()


def _message(e):
    """Foudra's {"error": "…"}, or what the server said instead."""
    text = e.read().decode(errors="replace")
    try:
        return json.loads(text).get("error", text[:300])
    except (ValueError, AttributeError):
        return text[:300] or e.reason
