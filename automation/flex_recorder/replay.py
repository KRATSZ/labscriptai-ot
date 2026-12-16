"""Serve selected recordings on loopback. No instrument connection or directory browsing."""

import argparse
import json
import mimetypes
import secrets
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from timeline import load

HERE = Path(__file__).resolve().parent
STATIC = {"index.html", "player.mjs", "state.mjs", "style.css", "scene.mjs"}
TYPES = {
    ".mjs": "text/javascript",
    ".js": "text/javascript",
    ".json": "application/json",
    ".jpg": "image/jpeg",
    ".css": "text/css",
    ".html": "text/html; charset=utf-8",
}


def encode(obj):
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def library(paths, model, inferred=None):
    prefix = "/" + secrets.token_hex(16)
    files = {"/" + name: HERE / name for name in STATIC}
    files["/"] = HERE / "index.html"
    sessions = []
    for source in paths:
        source = source.resolve()
        try:
            data = load(source, (inferred or {}).get(source))
            staged = {}
            key = len(sessions)
            root = source if source.is_dir() else source.parent
            for frame in data["frames"]:
                for link in frame["images"].values():
                    image = (root / link).resolve()
                    if not image.is_relative_to(root) or image.suffix.lower() != ".jpg":
                        raise ValueError("Invalid camera file")
                    staged[f"{prefix}/media/{key}/{link}"] = image
            staged[f"{prefix}/session/{key}.json"] = encode(data)
            files.update(staged)
            sessions.append(
                {
                    "name": source.name,
                    "kind": data["kind"],
                    "duration": data["duration"],
                }
            )
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            print(f"Skipped {source.name} ({type(exc).__name__}): {exc}", flush=True)
    if not sessions:
        raise ValueError(
            "No usable sessions. Check input paths and capture completeness."
        )
    if model:
        for path in model.rglob("*"):
            if path.is_file() and path.resolve().is_relative_to(model.resolve()):
                files[prefix + "/model/" + path.relative_to(model).as_posix()] = path
    files["/library.json"] = encode(
        {"sessions": sessions, "model": bool(model), "prefix": prefix}
    )
    return files


class Replay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if (
            self.headers.get("Host") != host
            or self.headers.get("Sec-Fetch-Site") == "cross-site"
        ):
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        try:
            item = self.server.files[path]
            data = item.read_bytes() if isinstance(item, Path) else item
        except (KeyError, OSError):
            self.send_error(404)
            return
        mime = TYPES.get(
            Path(path).suffix,
            mimetypes.guess_type(path)[0] or "application/octet-stream",
        )
        self.send_response(200)
        self.send_header("Content-Type", mime if path != "/" else TYPES[".html"])
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Cache-Control",
            "private, max-age=1800" if path.startswith("/model/") else "no-store",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sources",
        nargs="+",
        type=Path,
        help="Each recording directory or action file is a separate session",
    )
    parser.add_argument("--model", type=Path, help="Optional PR14 export directory")
    parser.add_argument(
        "--inferred",
        nargs=2,
        action="append",
        metavar=("SESSION", "INFERRED_JSONL"),
        type=Path,
        default=[],
    )
    parser.add_argument("--port", type=int, default=8937)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="flex-replay-") as tmp:
        model = None
        if args.model:
            from scene_assets import prepare

            model = Path(tmp) / "model"
            prepare(args.model.resolve(), model)
        files = library(
            args.sources, model, {sess.resolve(): obs for sess, obs in args.inferred}
        )
        with ThreadingHTTPServer(("127.0.0.1", args.port), Replay) as server:
            server.files = files
            print(f"Flex replay at http://127.0.0.1:{server.server_port}/", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
