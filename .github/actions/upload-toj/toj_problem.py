#!/usr/bin/env python3
"""Add / update NTOJ problems from the command line (made for GitHub Actions).

It talks to the same backend endpoints that the management web UI uses
(manage/pro/add.html and manage/pro/updategeneral.html), so the account needs
to be a *kernel* (admin) account.

Dependencies:  pip install requests websocket-client

Credentials are read from the environment, so they can come from GitHub secrets:

    TOJ_URL        site base url, e.g. https://example.com/oj  (same as BASE_URL, without /be)
    TOJ_MAIL       kernel account mail
    TOJ_PASSWORD   kernel account password

Examples:

    # create a problem from a package (.tar.xz) or from a problem directory
    # (a directory must contain conf.json at its root; it is packed for you)
    toj_problem.py add --name "A+B" --status online --tags "math,easy" --package ./pro/aplusb

    # create an empty problem and configure it later by hand
    toj_problem.py add --name "Interactive" --type communication

    # change metadata only (unspecified fields keep their current value)
    toj_problem.py update --pro-id 12 --status contest --no-allow-submit

    # overwrite testdata / config with a new package
    toj_problem.py update --pro-id 12 --package ./pro/aplusb.tar.xz

    # replace only the statement PDF (http/cont.pdf)
    toj_problem.py update --pro-id 12 --pdf ./pro/aplusb/statement/index.pdf

Exit status is non-zero on failure. On success the problem id is printed and,
when running inside GitHub Actions, written to $GITHUB_OUTPUT as ``pro_id``.
"""

from __future__ import annotations

import argparse
import hashlib
import http.cookies
import json
import os
import sys
import tarfile
import tempfile
from html.parser import HTMLParser

try:
    import requests
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    sys.exit("Missing dependencies, run: pip install requests websocket-client")

STATUS_ONLINE, STATUS_CONTEST, STATUS_HIDDEN = 0, 1, 2
STATUSES = {"online": STATUS_ONLINE, "contest": STATUS_CONTEST, "hidden": STATUS_HIDDEN}
PROBLEM_TYPES = {"batch": 1, "communication": 2}  # services.pro.ProType
CHUNK_SIZE = 65536  # PackHandler.CHUNK_MAX


class TojError(Exception):
    pass


def info(msg: str) -> None:
    print(msg, flush=True)


class _GeneralFormParser(HTMLParser):
    """Extract the current values from the manage/pro/updategeneral page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.name: str | None = None
        self.tags: str | None = None
        self.status: int | None = None
        self.allow_submit: bool | None = None
        self._in_status = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input":
            if a.get("id") == "problemName":
                self.name = a.get("value") or ""
            elif a.get("id") == "problemTags":
                self.tags = a.get("value") or ""
            elif a.get("id") == "allow-submit":
                self.allow_submit = "checked" in a
        elif tag == "select":
            self._in_status = a.get("id") == "status"
        elif tag == "option" and self._in_status and "selected" in a:
            self.status = int(a["value"])

    def handle_endtag(self, tag):
        if tag == "select":
            self._in_status = False


class TojClient:
    def __init__(self, base_url: str, verify: bool = True, timeout: int = 300) -> None:
        self.base = base_url.rstrip("/")
        self.verify = verify
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = verify
        # Cookies are tracked by hand: the session cookie is scoped to BASE_URL, which the
        # requests cookie jar does not always send back (and the websocket needs it too).
        self.cookies: dict[str, str] = {}

    # ---- low level -------------------------------------------------------
    def _cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def _store_cookies(self, resp: requests.Response) -> None:
        for raw in resp.raw.headers.getlist("Set-Cookie"):
            jar = http.cookies.SimpleCookie()
            jar.load(raw)
            for name, morsel in jar.items():
                if morsel.value:
                    self.cookies[name] = morsel.value
                else:  # cleared by the server
                    self.cookies.pop(name, None)

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """Send a request to /be<path> with our cookies and, for unsafe methods, the XSRF token."""
        headers = {}
        if method not in ("GET", "HEAD", "OPTIONS"):
            if "_xsrf" not in self.cookies:
                # Any GET page makes the server issue the _xsrf cookie (double submit token)
                self._request("GET", "/sign")
            if "_xsrf" in self.cookies:  # absent on servers without XSRF protection
                headers["X-XSRFToken"] = self.cookies["_xsrf"]
        if self.cookies:
            headers["Cookie"] = self._cookie_header()

        resp = self.session.request(
            method, f"{self.base}/be{path}", headers=headers, timeout=self.timeout, **kwargs
        )
        self.session.cookies.clear()  # we send the Cookie header ourselves
        self._store_cookies(resp)
        return resp

    @staticmethod
    def _parse(resp: requests.Response):
        try:
            body = json.loads(resp.text)
            status, data = body["status"], body["data"]
        except (ValueError, KeyError, TypeError):
            if resp.status_code == 403:
                raise TojError("HTTP 403: XSRF check failed or access denied") from None
            raise TojError(
                f"Unexpected response (HTTP {resp.status_code}); "
                "wrong URL, not signed in, or not a kernel account?"
            ) from None
        if status != "S":
            raise TojError(f"{status}: {data}")
        return data

    def _post(self, path: str, data: dict):
        return self._parse(self._request("POST", path, data=data))

    # ---- auth ------------------------------------------------------------
    def sign_in(self, mail: str, password: str) -> None:
        self._post("/sign", {"reqtype": "signin", "mail": mail, "pw": password})
        if "id" not in self.cookies:
            raise TojError("Sign in succeeded but no session cookie was returned")

    # ---- package upload (manage/pack + /be/pack websocket) ---------------
    def upload_package(self, path: str) -> str:
        size = os.path.getsize(path)
        if size == 0:
            raise TojError(f"{path} is empty")

        md5 = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                md5.update(chunk)

        token = self._post("/manage/pack", {"reqtype": "gettoken"})

        ws_url = ("wss" if self.base.startswith("https") else "ws") + self.base[self.base.index(":") :] + "/be/pack"
        sslopt = {} if self.verify else {"cert_reqs": 0}  # ssl.CERT_NONE
        try:
            ws = websocket.create_connection(ws_url, cookie=self._cookie_header(), timeout=self.timeout, sslopt=sslopt)
        except websocket.WebSocketException as exc:
            raise TojError(f"Cannot open package websocket: {exc}") from exc

        def expect_ok():
            msg = ws.recv()
            if msg != "S":
                raise TojError(f"Package upload failed: {msg or 'connection closed'}")

        try:
            ws.send(json.dumps({"pack_token": token, "pack_size": size, "md5": md5.hexdigest()}))
            expect_ok()
            sent, last_pct = 0, -1
            with open(path, "rb") as f:
                while chunk := f.read(CHUNK_SIZE):
                    ws.send_binary(chunk)
                    expect_ok()
                    sent += len(chunk)
                    pct = sent * 10 // size * 10
                    if pct != last_pct:
                        last_pct = pct
                        info(f"  uploading {pct}% ({sent}/{size} bytes)")
        except websocket.WebSocketException as exc:
            raise TojError(f"Package upload failed: {exc}") from exc
        finally:
            ws.close()
        return token

    # ---- problem operations ---------------------------------------------
    def add_problem(self, name: str, status: int, problem_type: int) -> int:
        data = self._post(
            "/manage/pro/add",
            {
                "reqtype": "addpro",
                "name": name,
                "status": status,
                "mode": "manual",  # a package (if any) is applied afterwards, see apply_package
                "problem_type": problem_type,
            },
        )
        return int(data)

    def apply_package(self, pro_id: int, path: str) -> None:
        info(f"Uploading package {path} ...")
        token = self.upload_package(path)
        info("Decompressing and applying package ...")
        self._post("/manage/pro/update", {"reqtype": "uploadpackage", "pro_id": pro_id, "pack_token": token})

    def replace_file(self, pro_id: int, basepath: str, filename: str, path: str) -> None:
        """Replace (or create when missing) one problem file through the file manager."""
        for reqtype in ("updatesinglefile", "addsinglefile"):
            token = self.upload_package(path)  # the server consumes the token, upload again for the retry
            try:
                self._post(
                    "/manage/pro/filemanager",
                    {
                        "reqtype": reqtype,
                        "pro_id": pro_id,
                        "path": basepath,
                        "filename": filename,
                        "pack_token": token,
                    },
                )
                return
            except TojError as exc:
                if reqtype == "updatesinglefile" and "File not found" in str(exc):
                    continue  # no statement yet, create it
                raise

    def apply_pdf(self, pro_id: int, path: str) -> None:
        """Replace the statement PDF (http/cont.pdf) of a problem."""
        with open(path, "rb") as f:
            if f.read(5) != b"%PDF-":
                raise TojError(f"{path} is not a PDF file")
        info(f"Uploading statement {path} ...")
        self.replace_file(pro_id, "http", "cont.pdf", path)

    def get_general(self, pro_id: int) -> dict:
        resp = self._request("GET", "/manage/pro/update", params={"pro_id": pro_id})
        if resp.text.lstrip().startswith("{"):
            self._parse(resp)  # raises with the server error
        parser = _GeneralFormParser()
        parser.feed(resp.text)
        cur = {"name": parser.name, "tags": parser.tags, "status": parser.status, "allow_submit": parser.allow_submit}
        if any(v is None for v in cur.values()):
            raise TojError(f"Cannot read current settings of problem #{pro_id} (page layout changed?)")
        return cur

    def update_general(self, pro_id: int, *, name=None, tags=None, status=None, allow_submit=None) -> None:
        cur = self.get_general(pro_id)
        new = {
            "name": cur["name"] if name is None else name,
            "tags": cur["tags"] if tags is None else tags,
            "status": cur["status"] if status is None else status,
            "allow_submit": cur["allow_submit"] if allow_submit is None else allow_submit,
        }
        if new == cur:
            info("General settings already up to date")
            return
        self._post(
            "/manage/pro/update",
            {
                "reqtype": "updategeneral",
                "pro_id": pro_id,
                **new,
                "allow_submit": "true" if new["allow_submit"] else "false",
            },
        )
        info("General settings updated: " + ", ".join(f"{k}={new[k]!r}" for k in new if new[k] != cur[k]))


# ---- helpers -------------------------------------------------------------
def pack_directory(directory: str) -> str:
    """Pack a problem directory into a temporary .tar.xz (contents at archive root)."""
    if not os.path.isfile(os.path.join(directory, "conf.json")):
        raise TojError(f"{directory} has no conf.json at its root")

    def reset_owner(ti: tarfile.TarInfo) -> tarfile.TarInfo:
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        return ti

    fd, tmp = tempfile.mkstemp(suffix=".tar.xz")
    os.close(fd)
    with tarfile.open(tmp, "w:xz") as tar:
        for entry in sorted(os.listdir(directory)):
            tar.add(os.path.join(directory, entry), arcname=entry, filter=reset_owner)
    return tmp


def write_output(key: str, value) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")


def status_arg(value: str) -> int:
    if value.lower() in STATUSES:
        return STATUSES[value.lower()]
    if value in ("0", "1", "2"):
        return int(value)
    raise argparse.ArgumentTypeError("must be online, contest or hidden")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Add / update NTOJ problems (needs TOJ_PASSWORD in the environment)")
    p.add_argument("--url", default=os.environ.get("TOJ_URL"), help="site base url (default: $TOJ_URL)")
    p.add_argument("--mail", default=os.environ.get("TOJ_MAIL"), help="kernel account mail (default: $TOJ_MAIL)")
    p.add_argument("--insecure", action="store_true", help="do not verify TLS certificates")
    p.add_argument("--timeout", type=int, default=300, help="network timeout in seconds (default: 300)")
    sub = p.add_subparsers(dest="cmd", required=True)

    add = sub.add_parser("add", help="create a new problem")
    add.add_argument("--name", required=True)
    add.add_argument("--status", type=status_arg, default=STATUS_HIDDEN, help="online|contest|hidden (default: hidden)")
    add.add_argument("--tags", help="comma separated tags")
    add.add_argument("--allow-submit", action=argparse.BooleanOptionalAction, default=None)
    add.add_argument("--package", help="problem package (.tar.xz) or problem directory containing conf.json")
    add.add_argument("--type", choices=PROBLEM_TYPES, help="problem type when no package is given (default: batch)")

    upd = sub.add_parser("update", help="update an existing problem")
    upd.add_argument("--pro-id", type=int, required=True)
    upd.add_argument("--name")
    upd.add_argument("--status", type=status_arg, help="online|contest|hidden")
    upd.add_argument("--tags", help="comma separated tags (empty string clears them)")
    upd.add_argument("--allow-submit", action=argparse.BooleanOptionalAction, default=None)
    upd.add_argument("--package", help="OVERWRITES testdata/config: .tar.xz package or problem directory")
    upd.add_argument("--pdf", help="replace only the statement PDF (http/cont.pdf)")
    return p


def run(args, parser) -> int:
    password = os.environ.get("TOJ_PASSWORD")
    if not (args.url and args.mail and password):
        parser.error("TOJ_URL/--url, TOJ_MAIL/--mail and TOJ_PASSWORD are required")
    if args.cmd == "add" and args.package and args.type:
        parser.error("--type only applies when no --package is given (the package decides the type)")
    if args.cmd == "update" and all(
        v is None for v in (args.name, args.status, args.tags, args.allow_submit, args.package, args.pdf)
    ):
        parser.error("nothing to update")
    if args.package and not os.path.exists(args.package):
        raise TojError(f"{args.package} does not exist")
    if args.cmd == "update" and args.pdf and not os.path.isfile(args.pdf):
        raise TojError(f"{args.pdf} does not exist")

    package, tmp_package = args.package, None
    if package and os.path.isdir(package):
        package = tmp_package = pack_directory(package)

    try:
        client = TojClient(args.url, verify=not args.insecure, timeout=args.timeout)
        client.sign_in(args.mail, password)
        info("Signed in")

        if args.cmd == "add":
            # Create hidden first so a half configured problem is never visible;
            # the requested status is applied once the package went through.
            pro_id = client.add_problem(args.name, STATUS_HIDDEN, PROBLEM_TYPES[args.type or "batch"])
            info(f"Created problem #{pro_id}")
            write_output("pro_id", pro_id)
            if package:
                try:
                    client.apply_package(pro_id, package)
                except TojError as exc:
                    raise TojError(
                        f"{exc}\nProblem #{pro_id} was created (hidden) but the package was not applied; "
                        f"retry with: update --pro-id {pro_id} --package ..."
                    ) from exc
            client.update_general(pro_id, tags=args.tags, status=args.status, allow_submit=args.allow_submit)
        else:
            pro_id = args.pro_id
            write_output("pro_id", pro_id)
            if package:
                client.apply_package(pro_id, package)
            if args.pdf:  # after the package, which may ship its own cont.pdf
                client.apply_pdf(pro_id, args.pdf)
            if any(v is not None for v in (args.name, args.status, args.tags, args.allow_submit)):
                client.update_general(
                    pro_id, name=args.name, tags=args.tags, status=args.status, allow_submit=args.allow_submit
                )
        info(f"Done: problem #{pro_id}")
        return 0
    finally:
        if tmp_package:
            os.remove(tmp_package)


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return run(args, parser)
    except (TojError, requests.RequestException) as exc:
        msg = str(exc)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print("::error::" + msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"))
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
