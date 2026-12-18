#!/usr/bin/env python3
"""Launch either desktop frontend into an offline, adapter-bound LAN room."""

import argparse
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parent
SIDECAR = ROOT / "peer_client.py" if (ROOT / "peer_client.py").exists() else ROOT.parent / "peer_client.py"
DEFAULT_PORT = 27878
MODES = {"trace-route": "SoftwareHack", "system-override": "PacketAttack", "hardware-crack": "HardwareCrack"}
SIMULATION_FILES = (
    "default.xex", "scripts/FrontEndScripts.sbn",
    "SoftwareHack/mp_1.hack", "SoftwareHack/mp_2.hack", "SoftwareHack/mp_3.hack",
    "SoftwareHack/Hack_3A_3B.hack", "SoftwareHack/Hack_3B_5.hack",
    "PacketAttack/mp_map1.tur", "PacketAttack/mp_map2.tur", "PacketAttack/mp_map3.tur",
    "PacketAttack/mp_map4.tur", "PacketAttack/mp_map5.tur",
    "HardwareCrack/mp_test1.crack", "HardwareCrack/mp_test2.crack", "HardwareCrack/mp_test3.crack",
    "HardwareCrack/mp_test4.crack", "HardwareCrack/mp_test5.crack",
)


def interfaces():
    if sys.platform == "darwin":
        records = subprocess.check_output(["/sbin/ifconfig", "-a"], text=True)
        adapters = []
        name = ""
        active = False
        for line in records.splitlines():
            if line and not line[0].isspace():
                name = line.partition(":")[0]
                flags = line.partition("<")[2].partition(">")[0].split(",")
                active = "UP" in flags and "LOOPBACK" not in flags
            elif active:
                fields = line.split()
                if len(fields) > 1 and fields[0] == "inet":
                    address = IPv4Address(fields[1])
                    if not address.is_loopback:
                        adapters.append((name, str(address)))
        return adapters
    records = json.loads(subprocess.check_output(["ip", "-j", "-4", "address", "show", "up"], text=True))
    return [(entry["ifname"], address["local"]) for entry in records if entry["ifname"] != "lo"
            for address in entry.get("addr_info", ()) if address["family"] == "inet"]


def choose(value):
    choices = interfaces()
    if value:
        matches = [address for name, address in choices if value in (name, address)]
        if len(matches) != 1:
            raise ValueError("Specify an active adapter or one of its individual IPv4 addresses.")
        return matches[0]
    if not choices:
        raise ValueError("No active IPv4 adapter is available.")
    for index, (name, address) in enumerate(choices, 1):
        print(f"{index}. {name}  {address}")
    selection = int(input("Select a local adapter: "))
    if not 1 <= selection <= len(choices):
        raise ValueError("Invalid adapter selection.")
    return choices[selection - 1][1]


def fingerprint(game):
    description = ["HLEIG-ROOM-8\n"]
    if not (game / SIMULATION_FILES[1]).is_file():
        game = game / "Resource"
    for relative in SIMULATION_FILES:
        digest = hashlib.sha256((game / relative).read_bytes()).hexdigest()
        description.append(f"{relative} {digest}\n")
    return hashlib.sha256("".join(description).encode("utf-8")).hexdigest()


@contextmanager
def sidecar(role, interface, port, address=None):
    with subprocess.Popen([sys.executable, "-B", str(SIDECAR)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        try:
            ticket = dict(transport="lan", role=role, interface=interface, port=port, address=address)
            process.stdin.write(json.dumps(ticket) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
            if not line:
                raise OSError("Could not bind the selected address or start the LAN process.")
            reply = json.loads(line)
            if reply["transport"] != "lan":
                raise ValueError("Unexpected LAN process response.")
            yield reply
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


class RoomClient:
    def __init__(self, reply, role, build):
        self.port = reply["port"]
        self.token = reply["token"]
        self.role = role
        self.key = self.token if role == "host" else secrets.token_hex(32)
        self.build = build
        self.state = None

    def call(self, action, **fields):
        if self.role == "guest":
            fields["guest_key"] = self.key
        if self.state is not None:
            fields.update(room_id=self.state["room_id"], revision=self.state["revision"], round=self.state["round"])
        request = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            request.request("POST", "/v1/rooms/" + action, json.dumps(fields), {
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json",
            })
            with request.getresponse() as response:
                result = json.load(response)
                if response.status != 200:
                    raise OSError(result.get("error", {}).get("code", "room_request_failed"))
        finally:
            request.close()
        self.state = result
        return result

    def wait_for(self, condition):
        while True:
            state = self.call("state")
            if state["phase"] in {"closed", "ended"}:
                raise OSError("Room closed while waiting for play.")
            if condition(state):
                return state
            time.sleep(0.5)

    def ticket(self):
        room = self.state
        return {"origin": f"http://127.0.0.1:{self.port}", "token": self.token, "key": self.key,
                "room": room["room_id"], "round": room["round"], "seat": room["slot"],
                "mode": room["mode"], "level": room["level"], "device_platform": "windows"}


def seed_profile(install, profile):
    content = profile / "B13EBABEBABEBABE" / "58410A7B"
    for name, target in (("vt3_save.bin", content / "00000001" / "SaveGame" / "vt3_save.bin"),
                         ("SaveGame.header", content / "Headers" / "00000001" / "SaveGame.header")):
        if target.exists():
            continue
        source = install / "story-seed" / name
        if not source.is_file():
            raise FileNotFoundError("The LAN starter profile is missing: " + str(source))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def launch(install, frontend, game, profile, ticket):
    profile.mkdir(parents=True, exist_ok=True)
    seed_profile(install, profile)
    cache = profile / "cache"
    cache.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HLEIG_ROOM_", "HLEIG_LB_")) or key == "HLEIG_ROOM_FRAME_AUDIT"}
    if frontend == "xbox":
        for field, key in (("ID", "room"), ("ORIGIN", "origin"), ("TOKEN", "token"), ("KEY", "key"),
                           ("ROUND", "round"), ("SEAT", "seat"), ("MODE", "mode"),
                           ("LEVEL", "level"), ("DEVICE_PLATFORM", "device_platform")):
            env["HLEIG_ROOM_" + field] = str(ticket[key])
        executable = (install / "HLEIG Xbox.app/Contents/MacOS/HLEIG Xbox"
                      if sys.platform == "darwin" else install / "bin/ds_ignition")
        if sys.platform == "darwin":
            driver = executable.parent / "vulkan/share/vulkan/icd.d/MoltenVK_icd.json"
            if driver.is_file() and not any(key in env for key in ("VK_DRIVER_FILES", "VK_ICD_FILENAMES")):
                env["VK_DRIVER_FILES"] = str(driver)
        command = [str(executable), f"--title.game_root={game}", f"--app.user_root={profile}",
                   f"--app.cache_root={cache}", f"--app.log_root={profile}", "--ui.driver=sdl3",
                   "--gpu.driver=vulkan", "--apu.driver=sdl3", "--hid.drivers=sdl3", "--kernel.license_mask=1"]
        return subprocess.call(command, cwd=executable.parent, env=env)

    project = install / "godot-host"
    ticket_file = profile / "mp1-room-ticket.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=profile, prefix=".lan-ticket-", delete=False) as temporary:
        json.dump(ticket, temporary)
        staged = Path(temporary.name)
    try:
        os.replace(staged, ticket_file)
        executable = (install / "Godot.app/Contents/MacOS/Godot"
                      if sys.platform == "darwin" else install / "engine/godot")
        library = "libds_ignition.dylib" if sys.platform == "darwin" else "libds_ignition.so"
        command = [str(executable), "--path", str(project),
                   "--rendering-method", "gl_compatibility", "--", "--portable-campaign",
                   str(project / "bin" / library), str(game), str(profile), str(cache), "--mp1-room"]
        return subprocess.call(command, cwd=project, env=env)
    finally:
        staged.unlink(missing_ok=True)
        ticket_file.unlink(missing_ok=True)


def play(args):
    frontend = args.frontend or ("godot" if (args.install / "godot-host").is_dir() else "xbox")
    if frontend == "godot" and args.role == "host" and (args.mode != "hardware-crack" or args.level != 1):
        raise ValueError("This Godot frontend supports Hardware Crack MP1, level 1.")
    interface = choose(args.adapter)
    host = args.role == "host"
    address = None
    port = args.port
    if not host:
        raw = args.address or input("Host IPv4[:port]: ").strip()
        target, _, custom_port = raw.partition(":")
        address = str(IPv4Address(target))
        if custom_port:
            port = int(custom_port)
    default_profile_root = (Path.home() / "Library/Application Support" if sys.platform == "darwin"
                            else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")))
    profile = args.profile or default_profile_root / ("hleig-" + frontend) / "LAN"
    with sidecar(args.role, interface, port, address) as endpoint:
        client = RoomClient(endpoint, args.role, fingerprint(args.game))
        try:
            if host:
                state = client.call("create", mode=args.mode, level=args.level, compatibility=client.build,
                                    lan_frontend=frontend)
                print(f"Listening on {interface}:{port}  Room code: {state['invite']}", flush=True)
                client.wait_for(lambda room: room["players"][1]["connected"])
                print("Guest connected. Press Enter to accept, or Ctrl+C to cancel.", flush=True)
                while not select.select([sys.stdin], [], [], 0.5)[0]:
                    client.call("state")
                if not sys.stdin.readline():
                    raise EOFError
                client.call("state")
                client.call("approve")
            else:
                code = args.code or input("Room code: ")
                state = client.call("join", invite=code.strip().upper(), compatibility=client.build,
                                    lan_frontend=frontend)
                if frontend == "godot" and (state["mode"] != "hardware-crack" or state["level"] != 1):
                    raise ValueError("This Godot frontend supports Hardware Crack MP1, level 1.")
                print("Waiting for host approval.", flush=True)
                client.wait_for(lambda room: room["lan_admitted"])
            client.call("state")
            client.call("ready", ready=True)
            if host:
                client.wait_for(lambda room: all(player["ready"] and player["connected"] for player in room["players"]))
                client.call("start")
            else:
                client.wait_for(lambda room: room["phase"] == "loading")
            peer_index = 1 if host else 0
            if frontend == "godot" and client.state["players"][peer_index].get("lan_frontend") == "xbox":
                print("Waiting for the Xbox frontend to finish loading.", flush=True)
                client.wait_for(lambda room: room["players"][peer_index]["loaded"])
            return launch(args.install.resolve(), frontend, args.game.resolve(), profile.resolve(), client.ticket())
        finally:
            if client.state is not None:
                try:
                    client.call("leave")
                except OSError:
                    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="role", required=True)
    sub.add_parser("interfaces", help="list available wired, wireless and virtual IPv4 adapters")
    for role in ("host", "join"):
        command = sub.add_parser(role)
        command.add_argument("--adapter", help="local interface name or its IPv4 address")
        command.add_argument("--game", type=Path, required=True, help="unpacked game directory containing default.xex")
        command.add_argument("--install", type=Path, default=ROOT.parent)
        command.add_argument("--frontend", choices=("xbox", "godot"))
        command.add_argument("--profile", type=Path)
        command.add_argument("--port", type=int, default=DEFAULT_PORT)
        if role == "host":
            command.add_argument("--mode", choices=MODES, default="hardware-crack")
            command.add_argument("--level", type=int, choices=range(1, 6), default=1)
        else:
            command.add_argument("--address", help="host IPv4 or IPv4:port")
            command.add_argument("--code")
    args = parser.parse_args()
    if args.role == "interfaces":
        for name, address in interfaces():
            print(f"{name}\t{address}")
        return 0
    if args.role == "join":
        args.role = "guest"
    try:
        return play(args)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 130


if __name__ == "__main__":
    sys.exit(main())
