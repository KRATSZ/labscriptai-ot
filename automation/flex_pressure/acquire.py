"""Short idle-only pressure diagnostic on the same trusted LAN as the instrument."""

import argparse
import ipaddress
import json
import math
import os
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

import requests
from report import render
from timing import camera_session
from websockets.sync.client import connect

DURATIONS = (12, 60)


def check(response):
    # A redirect to a login page is not a successful API response.
    if response.status_code // 100 != 2:
        raise RuntimeError(f"Unexpected service status {response.status_code}")
    return response


def local_address(host):
    address = ipaddress.IPv4Address(host)
    if (
        not address.is_private
        or address.is_loopback
        or address.is_unspecified
        or address.is_reserved
    ):
        raise ValueError("Set FLEX_IP to the instrument's private LAN IPv4 address")
    return str(address)


class Flex:
    def __init__(self, session, host, serial):
        if not serial.strip():
            raise ValueError("Set FLEX_SERIAL")
        self.serial = serial.strip()
        self.http = session
        self.http.trust_env = False
        self.api = f"http://{local_address(host)}:31950"
        self.notebook = f"http://{host}:48888"

    def get(self, path, **kw):
        return self.http.get(
            self.api + path,
            headers={"Opentrons-Version": "3"},
            timeout=5,
            allow_redirects=False,
            **kw,
        )

    def require_idle(self):
        health = check(self.get("/health")).json()
        if health.get("robot_serial") != self.serial:
            raise RuntimeError("Unexpected Flex identity")
        if (
            health.get("api_version") != "9.0.0"
            or str(health.get("fw_version")) != "68"
        ):
            raise RuntimeError("Unsupported API or firmware version")
        runs = check(self.get("/runs")).json()
        if runs["meta"].get("current") or any(
            r["status"] not in ("succeeded", "failed", "stopped") for r in runs["data"]
        ):
            raise RuntimeError("Instrument is not idle")
        if self.get("/maintenance_runs/current_run").status_code != 404:
            raise RuntimeError("Cannot confirm absence of maintenance")
        instruments = check(self.get("/instruments")).json()["data"]
        left = [i for i in instruments if i.get("mount") == "left"]
        if (
            len(left) != 1
            or left[0]["ok"] is not True
            or left[0]["instrumentName"] != "p1000_single_flex"
            or left[0]["state"]["tipDetected"] is not False
        ):
            raise RuntimeError(
                "Expected a ready left Flex single-channel 1000 with no tip"
            )

    @contextmanager
    def kernel(self):
        def call(method, path, **kw):
            return check(
                self.http.request(
                    method,
                    self.notebook + path,
                    headers=headers,
                    timeout=12,
                    allow_redirects=False,
                    **kw,
                )
            )

        headers = {}
        if call("GET", "/api/status").json()["kernels"] != 0:
            raise RuntimeError("Notebook busy")
        call("GET", "/tree")
        token = self.http.cookies.get("_xsrf")
        if not token:
            raise RuntimeError("Notebook session unavailable")
        headers = {"X-XSRFToken": token, "Referer": self.notebook + "/tree"}
        kernel = call("POST", "/api/kernels", json={"name": "python3"}).json()
        path = "/api/kernels/" + str(uuid.UUID(kernel["id"]))
        try:
            sid = uuid.uuid4().hex
            url = (
                self.notebook.replace("http:", "ws:")
                + path
                + "/channels?session_id="
                + sid
            )
            cookies = "; ".join(k + "=" + v for k, v in self.http.cookies.items())
            with connect(
                url,
                origin=self.notebook,
                additional_headers={"Cookie": cookies},
                open_timeout=12,
                close_timeout=2,
                proxy=None,
            ) as ws:
                yield ws, sid
        finally:
            call("DELETE", path)

    def readings(self, seconds=12):
        if seconds not in DURATIONS:
            raise ValueError("Expected 12 or 60 seconds")
        self.require_idle()
        with self.kernel() as (ws, sid):
            self.require_idle()
            code = Path(__file__).with_name("sensor.py").read_text(encoding="utf8") + (
                "\nawait observe_still(60)"
                if seconds == 60
                else "\nawait observe_still()"
            )
            mid = uuid.uuid4().hex
            header = {
                "msg_id": mid,
                "session": sid,
                "username": "local",
                "msg_type": "execute_request",
                "version": "5.3",
                "date": datetime.now(UTC).isoformat(),
            }
            content = {
                "code": code,
                "silent": False,
                "store_history": False,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            }
            ws.send(
                json.dumps(
                    {
                        "header": header,
                        "channel": "shell",
                        "metadata": {},
                        "parent_header": {},
                        "content": content,
                    }
                )
            )
            yield from self.receive(ws, mid, seconds)

    def receive(self, ws, mid, seconds=12):
        deadline = time.monotonic() + seconds + 18
        poll = time.monotonic() + 2
        pending = ""
        end = 0
        count = 0
        success = idle = False
        while time.monotonic() < deadline:
            if time.monotonic() >= poll:
                self.require_idle()
                poll = time.monotonic() + 2
            try:
                message = json.loads(ws.recv(timeout=1))
            except TimeoutError:
                continue
            if message.get("parent_header", {}).get("msg_id") != mid:
                continue
            kind = message["header"]["msg_type"]
            data = message["content"]
            if kind == "stream" and data.get("name") == "stdout":
                pending += data["text"]
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    if not line.startswith("PRESSURE_ONLY "):
                        continue
                    for before, after, value in json.loads(line.split(" ", 1)[1]):
                        if not (
                            type(before) is int
                            and type(after) is int
                            and end < before <= after
                            and math.isfinite(value)
                            and count < 30 * seconds
                        ):
                            raise ValueError("Invalid pressure packet")
                        end = after
                        count += 1
                        yield before, after, value
            if kind == "error" or (kind == "execute_reply" and data["status"] != "ok"):
                raise RuntimeError("Diagnostic cell failed")
            if kind == "execute_reply":
                success = True
            if kind == "status" and data["execution_state"] == "idle":
                idle = True
            if idle and success:
                if count < 2 or pending.strip():
                    raise RuntimeError("Incomplete pressure stream")
                return
        raise TimeoutError("Pressure diagnostic timed out")


def can_rows(lines, start, end):
    """Bound diagnostic log extraction to pressure payloads in the recording window."""
    year = datetime.fromtimestamp(start / 1e6, UTC).year
    t = None
    for line in lines:
        if "opentrons-api-serial-can" in line:
            try:
                dt = datetime.strptime(
                    str(year) + " " + line[:22], "%Y %b %d %H:%M:%S.%f"
                ).replace(tzinfo=UTC)
                t = round(dt.timestamp() * 1e6)
            except ValueError:
                t = None
        if (
            t is not None
            and start - 100000 <= t <= end + 1500000
            and line.startswith("payload: ")
            and "pressure" in line.lower()
        ):
            yield t, line[9:430]


def record(flex, dest, profile, *, save_frames=False, seconds=12):
    if save_frames and not profile:
        raise ValueError("--save-frames requires --cameras")
    if seconds not in DURATIONS:
        raise ValueError("Expected 12 or 60 seconds")
    flex.require_idle()
    dest.mkdir(parents=True, exist_ok=False)
    rows = []
    timing = (
        camera_session(
            flex.api, profile, dest, save_frames=save_frames, seconds=seconds
        )
        if profile
        else nullcontext()
    )
    with (
        timing as check_cameras,
        (dest / "pressure.partial").open("x", encoding="utf8") as out,
        closing(flex.readings(seconds)) as stream,
    ):
        for row in stream:
            if check_cameras:
                check_cameras()
            rows.append(row)
            print(json.dumps(row), file=out, flush=True)
            if len(rows) % 6 == 0:
                print(f"{len(rows)} readings | last {row[2]:.4f}", flush=True)
    flex.require_idle()
    (dest / "pressure.partial").rename(dest / "pressure.jsonl")
    try:
        records = 2500 * (seconds // 12)
        with check(
            flex.get(f"/logs/can_bus.log?records={records}&format=text", stream=True)
        ) as resp:
            lines = (b.decode(errors="replace").strip() for b in resp.iter_lines())
            events = list(can_rows(lines, rows[0][0] // 1000, rows[-1][1] // 1000))
            (dest / "can.json").write_text(
                json.dumps({"pressure": events}), encoding="utf8"
            )
    except (requests.RequestException, RuntimeError) as exc:
        print("Optional log check unavailable:", type(exc).__name__)
    render(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--capture",
        action="store_true",
        required=True,
        help="run the idle diagnostic on the reserved Flex",
    )
    parser.add_argument(
        "--cameras",
        type=Path,
        help="Windows only, calibrated three-camera profile JSON",
    )
    parser.add_argument(
        "--save-frames",
        action="store_true",
        help="save paired JPEGs at up to 480 pixels wide (requires --cameras)",
    )
    parser.add_argument(
        "--seconds",
        type=int,
        choices=DURATIONS,
        default=12,
        help="idle sensor observation window (default 12 seconds)",
    )
    args = parser.parse_args()
    if args.save_frames and not args.cameras:
        parser.error("--save-frames requires --cameras")
    dest = Path(".agent-runs/flex-pressure") / datetime.now().strftime(
        "%Y%m%d-%H%M%S-%f"
    )
    with requests.Session() as session:
        print("Session directory", dest.resolve())
        record(
            Flex(session, os.getenv("FLEX_IP", ""), os.getenv("FLEX_SERIAL", "")),
            dest,
            args.cameras,
            save_frames=args.save_frames,
            seconds=args.seconds,
        )
