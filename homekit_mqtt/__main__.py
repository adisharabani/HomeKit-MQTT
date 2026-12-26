"""homekit-mqtt: bridge a HomeKit home to MQTT by talking to the accessories directly (HAP).

    python -m homekit_mqtt -c config.yaml [run]       the service
    python -m homekit_mqtt -c config.yaml check       the identity file: is it usable? (no network)
    python -m homekit_mqtt -c config.yaml discover    HomeKit accessories on the LAN, and which we hold a key for
    python -m homekit_mqtt -c config.yaml list        connect and show every accessory with its values
    python -m homekit_mqtt -c config.yaml adopt       take rooms, names, ids and topics from another
                                                      feed's $structure (HomePad's) into layout.json
    python -m homekit_mqtt -c config.yaml compare     compare our feed with another one's on the broker
                                                      (HomePad's homekit/): layout and current values
    python -m homekit_mqtt -c config.yaml provision --out FILE
                                                      add a controller of our own (a regular user, not an
                                                      admin) to every accessory, and write its identity file
    python -m homekit_mqtt import EXPORT --out FILE   turn a keychain export into an identity file
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import ssl
import sys
import uuid

from . import config as config_mod
from . import identity as identity_mod
from .bridge import Bridge, load_layout, save_layout
from .hap import Home, Link
from .layout import adopt, apply_layout, encode

log = logging.getLogger("homekit_mqtt")


def _fail(message: str) -> int:
    print(f"homekit-mqtt: {message}", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------- helpers
async def _connect_all(identity, cfg, wait: float) -> tuple[Home, asyncio.Task]:
    """Start the HAP side and wait until every accessory on the network was listed (or `wait` passed)."""
    listed: set[str] = set()
    home = Home(identity, cfg, on_listing=lambda link: listed.add(link.id), on_values=lambda *a: None,
                on_reachable=lambda *a: None)
    await home.start()
    task = asyncio.create_task(home.run())
    loop = asyncio.get_running_loop()
    end, quiet = loop.time() + wait, loop.time() + 8      # at least 8 s for the network to answer
    while loop.time() < end:
        await asyncio.sleep(0.5)
        if loop.time() > quiet and home.links and all(l.id in listed for l in home.links.values()):
            break
    return home, task


async def _stop(home: Home, task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await home.stop()


async def _retained(cfg, topic: str, wait: float = 10.0) -> str | None:
    """One retained message from the broker."""
    import aiomqtt
    m = cfg.mqtt
    async with aiomqtt.Client(hostname=m.host, port=m.port, username=m.username, password=m.password,
                              identifier=m.client_id + "-adopt",
                              tls_context=ssl.create_default_context() if m.tls else None) as client:
        await client.subscribe(topic)
        try:
            async with asyncio.timeout(wait):
                async for msg in client.messages:
                    return msg.payload.decode("utf-8", "replace")
        except TimeoutError:
            return None
    return None


# ---------------------------------------------------------------------------- commands
def cmd_check(cfg, identity, args) -> int:
    print(f"{cfg.identity}: {identity.summary()}")
    for c in identity.controllers:
        print(f"  controller {c.pairing_id}  (public key {c.public[:8]}…)")
    for aid in sorted(identity.accessories):
        print(f"  accessory  {identity.raw_id(aid)}")
    return 0


async def cmd_discover(cfg, identity, args) -> int:
    home = Home(identity, cfg, on_listing=lambda *a: None, on_values=lambda *a: None, on_reachable=lambda *a: None)
    await home.start()
    await asyncio.sleep(args.wait)
    seen = home.discovered()
    await home.stop()
    have = 0
    for aid, d in sorted(seen.items(), key=lambda kv: kv[1].name.lower()):
        key = aid in identity.accessories
        have += key
        print(f"{'key ' if key else '  - '} {d.name:<45} {d.model:<28} {aid}  {d.address}:{d.port}")
    missing = sorted(set(identity.accessories) - set(seen))
    print(f"\n{len(seen)} on the network, a key for {have} of them.")
    if missing:
        print(f"In the identity file but not on the network ({len(missing)}): " + ", ".join(missing))
    return 0


async def cmd_list(cfg, identity, args) -> int:
    home, task = await _connect_all(identity, cfg, args.wait)
    try:
        if not home.links:
            return _fail("none of the accessories in the identity file is on the network (try: discover)")
        for link in sorted(home.links.values(), key=lambda l: l.name.lower()):
            state = ("" if link.accessories else "   — connected; a bridge with nothing behind it" if link.listing
                     else "   — not connected (see the log lines above)")
            print(f"\n== {link.name}  [{link.model}]  {link.id}{state}")
            for a in link.accessories:
                print(f"  {a.name or '?'}   ({a.manufacturer} {a.model}, serial {a.serial or '-'}, aid {a.aid})")
                for s in a.services:
                    for c in s.chars:
                        flags = ("r" if c.readable else "-") + ("w" if c.writable else "-") + ("e" if c.events else "-")
                        value = encode(c.value, c)
                        print(f"      {s.type:<24} {c.type:<34} {flags}  {'' if value is None else value}"
                              f"{' ' + c.units if c.units and value is not None else ''}")
    finally:
        await _stop(home, task)
    return 0


def _print_report(report: dict) -> None:
    print(f"matched: {report['accessories']} accessories, {report['services']} services, "
          f"{report['characteristics']} values" + (f"; {report['skipped']} values the other feed lacks won't be published"
                                                   if report.get("skipped") else ""))
    for title, key in (("NEW here (not in the other feed); they get the default room until you edit layout.json", "new"),
                       ("MISSING here (in the other feed, but no accessory of ours matches)", "missing"),
                       ("services without a counterpart", "unmatched_services"),
                       ("values without a counterpart", "unmatched_characteristics")):
        if report[key]:
            print(f"\n{title}: {len(report[key])}")
            for line in report[key]:
                print(f"  {line}")


async def cmd_adopt(cfg, identity, args) -> int:
    if args.structure:
        with open(args.structure) as f:
            text = f.read()
    else:
        source = args.source.strip("/") + "/$structure"
        text = await _retained(cfg, source)
        if text is None:
            return _fail(f"no retained {source} on the broker")
    try:
        other = json.loads(text)
    except ValueError:
        return _fail("the other feed's $structure isn't JSON")
    home, task = await _connect_all(identity, cfg, args.wait)
    try:
        accessories = [a for l in home.links.values() for a in l.accessories]
        down = [l.name for l in home.links.values() if not l.accessories]
    finally:
        await _stop(home, task)
    if not accessories:
        return _fail("couldn't list any accessory (try: list)")
    layout, report = adopt(accessories, other, load_layout(cfg.layout_path), extras=not args.mirror)
    apply_layout(accessories, layout, cfg.default_room)
    _print_report(report)
    if down:
        print(f"\nnot connected, so not matched ({len(down)}): {', '.join(down)}")
    if args.dry_run:
        print("\n(dry run: layout.json not written)")
        return 0
    os.makedirs(cfg.state, exist_ok=True)
    save_layout(cfg.layout_path, layout)
    print(f"\nwrote {cfg.layout_path}")
    return 0


async def cmd_compare(cfg, identity, args) -> int:
    """Listen to both feeds on the broker for a while (their retained values come at once) and compare."""
    import aiomqtt
    from .compare import compare, render
    m, ours, theirs = cfg.mqtt, cfg.mqtt.prefix, args.other.strip("/") + "/"
    if ours == theirs:
        return _fail(f"our own prefix is {ours}: nothing to compare it with")
    heard: dict[str, dict[str, str]] = {ours: {}, theirs: {}}
    async with aiomqtt.Client(hostname=m.host, port=m.port, username=m.username, password=m.password,
                              identifier=m.client_id + "-compare",
                              tls_context=ssl.create_default_context() if m.tls else None) as client:
        await client.subscribe(ours + "#")
        await client.subscribe(theirs + "#")
        try:
            async with asyncio.timeout(args.wait):
                async for msg in client.messages:
                    topic = str(msg.topic)
                    for prefix, store in heard.items():
                        if topic.startswith(prefix) and not topic.endswith("/set"):
                            store[topic[len(prefix):]] = msg.payload.decode("utf-8", "replace")
        except TimeoutError:
            pass
    report = compare(heard[ours], heard[theirs], ours, theirs)
    print(render(report, ours.rstrip("/"), theirs.rstrip("/"), args.limit))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(report, f, indent=1, ensure_ascii=False)
    return 0


async def cmd_provision(cfg, identity, args) -> int:
    """Put a controller of our own on every accessory's pairing list, as a regular user."""
    if os.path.exists(args.out) and not args.force:
        return _fail(f"{args.out} exists (use --force to add to the controller in it)")
    if os.path.exists(args.out):
        mine = identity_mod.load(args.out)
        new = mine.controllers[0]
    else:
        mine = identity_mod.Identity([], {}, {})
        new = identity_mod.new_controller(str(uuid.uuid4()).upper())
        mine.controllers.append(new)
    home, task = await _connect_all(identity, cfg, args.wait)
    done = failed = 0
    try:
        for link in sorted(home.links.values(), key=lambda l: l.name.lower()):
            if link.pairing is None or not link.accessories:
                print(f"SKIPPED  {link.name}: not connected")
                failed += 1
                continue
            try:
                result = await _provision_one(link, new, args.dry_run)
            except Exception as e:                       # one accessory's trouble isn't the others'
                print(f"FAILED   {link.name}: {str(e) or type(e).__name__}")
                failed += 1
                continue
            print(f"{result:<8} {link.name}")
            if not args.dry_run:
                mine.accessories[link.id] = identity.accessories[link.id]
                mine.raw_ids[link.id] = identity.raw_id(link.id)
                identity_mod.save(mine, args.out)        # after each one: nothing done is ever lost
                done += 1
    finally:
        await _stop(home, task)
    if args.dry_run:
        print("\n(dry run: nothing was changed)")
        return 0
    if not done:
        return _fail("no accessory took the new controller (is the identity in use an admin of the home?)")
    print(f"\n{done} accessor{'y' if done == 1 else 'ies'} in {args.out}; {failed} not done.")
    print(f"Point the config's `identity:` at {args.out}, restart, and keep the admin export somewhere offline.")
    return 0 if not failed else 2


async def _provision_one(link: Link, new, dry_run: bool) -> str:
    pairing = link.pairing
    before = await asyncio.wait_for(pairing.list_pairings(), 30)
    admin = [r for r in before if r["pairingId"] == link.controller.pairing_id]
    if len(admin) != 1 or admin[0].get("controllerType") != "admin":
        raise RuntimeError("the identity in use isn't an admin on this accessory")
    existing = [r for r in before if r["pairingId"] == new.pairing_id]
    if existing:
        if existing[0]["publicKey"].lower() != new.public:
            raise RuntimeError("our controller id is already on its list with another key")
        return "ALREADY"
    if dry_run:
        return "WOULD ADD"
    await asyncio.wait_for(pairing.add_pairing(new.pairing_id, new.public, "User"), 30)
    after = await asyncio.wait_for(pairing.list_pairings(), 30)

    def rows(listing):
        return sorted((r["pairingId"], r["publicKey"].lower(), r.get("permissions")) for r in listing)

    added = [r for r in rows(after) if r not in rows(before)]
    if len(after) != len(before) + 1 or len(added) != 1 or added[0][:2] != (new.pairing_id, new.public) or added[0][2] != 0:
        raise RuntimeError("the accessory's pairing list isn't what it should be after the change; check it")
    return "ADDED"


def cmd_import(args) -> int:
    try:
        with open(args.export, "rb") as f:
            ident = identity_mod.parse(f.read(identity_mod.MAX_BYTES + 1))
    except OSError as e:
        return _fail(f"{args.export}: {e.strerror}")
    except identity_mod.IdentityError as e:
        return _fail(str(e))
    identity_mod.save(ident, args.out)
    print(f"{args.out}: {ident.summary()} (private, mode 600)")
    return 0


async def cmd_run(cfg, identity, args) -> int:
    bridge = Bridge(cfg, identity)
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(bridge.run())
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="homekit-mqtt", description="Bridge a HomeKit home to MQTT over HAP.")
    p.add_argument("-c", "--config", default=os.environ.get("HOMEKIT_MQTT_CONFIG", "/etc/homekit-mqtt.yaml"))
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("run")
    sub.add_parser("check")
    d = sub.add_parser("discover")
    d.add_argument("--wait", type=float, default=6)
    li = sub.add_parser("list")
    li.add_argument("--wait", type=float, default=45)
    a = sub.add_parser("adopt")
    a.add_argument("--from", dest="source", default="homekit", help="the other feed's topic prefix on the broker")
    a.add_argument("--structure", help="a file with the other feed's $structure, instead of the broker")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--mirror", action="store_true",
                   help="within matched accessories, publish only the values the other feed has too")
    a.add_argument("--wait", type=float, default=60)
    co = sub.add_parser("compare")
    co.add_argument("--with", dest="other", default="homekit", help="the other feed's topic prefix")
    co.add_argument("--wait", type=float, default=15)
    co.add_argument("--limit", type=int, default=40, help="lines shown per section")
    co.add_argument("--json", help="also write the full report to this file")
    pr = sub.add_parser("provision")
    pr.add_argument("--out", required=True)
    pr.add_argument("--force", action="store_true")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--wait", type=float, default=60)
    im = sub.add_parser("import")
    im.add_argument("export")
    im.add_argument("--out", required=True)
    args = p.parse_args(argv)

    if args.cmd == "import":
        return cmd_import(args)
    try:
        cfg = config_mod.load(args.config)
    except config_mod.ConfigError as e:
        return _fail(str(e))
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohomekit").setLevel(logging.CRITICAL)   # its connect failures are ours to report
    try:
        identity = identity_mod.load(cfg.identity)
    except identity_mod.IdentityError as e:
        return _fail(str(e))
    if cfg.homebridge:
        problems: list[str] = []
        added, differ = identity_mod.add_homebridge(identity, cfg.homebridge, problems)
        if problems:
            log.warning("Homebridge: couldn't read all its pairing files: %s", identity_mod.problems_text(problems))
        if added:
            log.info("Homebridge: %d bridge key%s taken from its pairing files: %s", len(added),
                     "" if len(added) == 1 else "s", ", ".join(added))
        for raw in differ:
            log.warning("Homebridge: %s has a different key from the identity file's; using the identity file's", raw)
    if args.cmd == "check":
        return cmd_check(cfg, identity, args)
    handler = {None: cmd_run, "run": cmd_run, "discover": cmd_discover, "list": cmd_list, "adopt": cmd_adopt,
               "compare": cmd_compare, "provision": cmd_provision}[args.cmd]
    try:
        return asyncio.run(handler(cfg, identity, args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
