# homekit-mqtt

Bridges a HomeKit home to MQTT, both ways, by talking to the accessories directly over the LAN with
the HomeKit Accessory Protocol (HAP) — not through Apple's HomeKit app framework.

Why: an app on an iPad or a Mac only sees what Apple's framework shows it, and that leaves out the
HomePods' temperature and humidity sensors. On the wire there is no such filter: every accessory
answers any controller whose key is on its pairing list. This service is such a controller. It runs
on an always-on machine (a Raspberry Pi), so the feed doesn't depend on an iPad staying awake.

```
 HomePods, bridges,     HAP (encrypted, LAN)     homekit-mqtt       MQTT       broker ── anything
 cameras, sensors …  ◄──────────────────────►   (this service)  ◄─────────►
```

It needs the home's controller keys, exported once from Apple's keychain — see
[Getting the keys](#getting-the-keys). **Read [Security](#security) first.**

An accessory that lost its IPv4 address (DHCP failed after a Wi-Fi drop) is reached on its IPv6 link-local address
instead, if it announces one (`linklocal.py`); its ordinary address is always tried first.

## The feed

Everything is retained unless noted; values are plain text (`1`, `0`, `21.5`).

| Topic | |
|---|---|
| `pikit/<Room>/<Accessory>/<Characteristic>` | the value |
| `pikit/<Room>/<Accessory>/<Characteristic>/set` | write it |
| `pikit/<Room>/<Accessory>/$reachable` | `1` / `0` |
| `pikit/$structure` | JSON: rooms, accessories (id, room, name, manufacturer, model, serial number), services, characteristics (id, topic, type, format, units, min/max/step, writable), scenes |
| `pikit/$status` | `online` / `offline` (also the MQTT last will) |
| `pikit/$error` | `{"topic", "value", "error"}` for a `/set` that couldn't be applied (not retained) |
| `pikit/$scenes/<name>/set` | run a scene defined in the config |

- A value is published when it changes. Accessories push changes (HAP events); what doesn't send
  events is read every `poll` seconds (300), and HomePod sensors are always read, because their
  events can't be relied on. Everything is read again every `refresh` seconds (3600) as a safety net.
- A button (`Programmable Switch Event`: doorbells, stateless switches) is published on every press,
  the same value again, and never from a read.
- A `/set` is checked against the characteristic (writable, format, min/max) before it is sent. The
  new value is published once the accessory accepted it.
- The prefix (`pikit`) is configurable.

This is the layout of the HomePad app's "HomeKit over MQTT" feed (`homekit/…`), so a consumer can
read either. `homekit-mqtt compare` listens to both on the broker and prints how they differ: the
layout (accessories and values by id, their topics) and the current values.

## Rooms, names and ids: the layout

An accessory knows its services and values, but not which room it is in, what it was renamed to in
the Home app, or the ids a HomeKit app sees — Apple keeps those elsewhere. The service keeps them in
`layout.json` (in the `state` folder), keyed by where the thing is on the wire.

- `homekit-mqtt adopt` fills it from another feed's `$structure` (HomePad's `homekit/$structure`,
  read from the broker while it is still there). Accessories are matched by serial number, then by
  name; rooms, names, ids and topics carry over unchanged, so consumers see the same feed. It prints
  what matched, what is new here (the HomePods) and what is missing here. `--dry-run` only prints.
- Anything not in the layout gets the accessory's own name, the `default_room`, and ids derived from
  its place on the wire (stable across restarts). The service adds it to `layout.json`; edit `name`
  and `room` there and restart to rename or move it.
- A rename or room change made later in the Home app does not reach this service. Edit
  `layout.json`, or run `adopt` again while the other feed is still running.

## Getting the keys

Your accessories are already paired with Apple Home, so there is no setup code to type. What the
service needs is the home's existing **controller identity** (an Ed25519 key pair and its id, which
every accessory already trusts) and each accessory's public key. Apple keeps both in the keychain
group `com.apple.hap.pairing`, synced through iCloud Keychain to your Macs and iOS devices:

- `HomeKit Pairing Identity` — the controller id, and a 64-byte value: public key + private key
- `Paired HomeKit Accessory` — one per accessory: its id and 32-byte public key

There are two ways to get them out. Both are documented, with a guided and safety-checked script, by
[ha-homepod-sensor-link](https://github.com/barneyonline/ha-homepod-sensor-link) (GPL-3.0; used here
as a tool, none of its code is in this repository). Follow its "Credential Extraction" guide:

**A. From a Mac signed in to the same iCloud account** (its `scripts/macos_homekit_wizard.sh`).
The keychain group is Apple-private, so the export tool can only read it while **System Integrity
Protection and AMFI are switched off**. The wizard walks you through switching them off in Recovery,
exporting, and switching them back on.

> ⚠️ While SIP and AMFI are off, the Mac's defences against tampered software are down. This is not
> risk-free. Do nothing else on the Mac in between, and do not skip the restore step:
> `csrutil enable` in Recovery, remove the `amfi_get_out_of_my_way` boot argument, reboot — then
> check with `csrutil status` and `nvram boot-args`.

**B. From an encrypted iOS backup**, with `irestore` (the keychain dump, reduced to the
`com.apple.hap.pairing` records with that project's `scripts/reduce_irestore_export.py`). No change
to any device's security settings, but it needs a full encrypted backup of an iPhone or iPad.

Either way you end up with a small export file. Bring it to this machine over a private channel
(`scp`), turn it into the identity file, and delete the export:

```sh
sudo /opt/homekit-mqtt/venv/bin/python -m homekit_mqtt import homekit.export --out /etc/homekit-mqtt/identity.json
sudo chown root:homekit-mqtt /etc/homekit-mqtt/identity.json && sudo chmod 640 /etc/homekit-mqtt/identity.json
shred -u homekit.export
```

`import` accepts: that project's text export (`Account:` / `Key:` blocks), a keychain CSV (columns
`Account`, `Password`, `App / Group`), aiohomekit pairing JSON, or this JSON:

```json
{ "controllers": [ { "iOSPairingId": "…", "iOSDeviceLTSK": "<private, 64 hex>", "iOSDeviceLTPK": "<public, 64 hex>" } ],
  "accessories": { "AA:BB:CC:DD:EE:01": "<public, 64 hex>" } }
```

It checks that every key pair belongs together, and the service refuses an identity file that every
user on the machine can read. The private key is never printed or logged.

### Homebridge bridges, automatically

When Homebridge runs on the same machine, set `homebridge: /run/homekit-mqtt-keys.sock` and the service
takes the keys from the bridges' own pairing files (`AccessoryInfo.<id>.json`): every bridge or child bridge whose
pairing list holds one of your controllers *with the same public key* is added, with its public key
(never its private one). It reads them at start, and again whenever an accessory that is paired with a
home shows up on the network without a key (retrying for 5 minutes, then a warning in the log), so a
new child bridge, once added to Home, connects within seconds and without a restart. The identity file wins if the two disagree about a key (logged).

Homebridge (since hap-nodejs 2.4) keeps those files private to its own user, because they also hold the
bridges' private keys. So `infra/install.sh` sets up a small helper: a local socket only this service may
open, where systemd runs `homekit_mqtt/hbkeys.py` as Homebridge's user for each connection. It passes on the
ids, public keys and pairing lists, never the private keys, and needs nothing opened up. `homebridge:` may
also be the `persist` folder itself, when the service can read it. Whatever couldn't be read is named in the log.

## Install

```sh
./infra/install.sh                 # user, venv in /opt/homekit-mqtt, /etc/homekit-mqtt.yaml, systemd unit
sudo nano /etc/homekit-mqtt.yaml   # the broker (see config.example.yaml)
# put the identity file in place (above), then:
./infra/install.sh                 # starts the service once the identity file is there
```

The machine must be on the same network segment as the accessories (they are found with mDNS). In
Docker, use `--network host`.

Then, as a user who may read the config and identity (`sudo -u homekit-mqtt`, or `sudo`):

```sh
P="/opt/homekit-mqtt/venv/bin/python -m homekit_mqtt -c /etc/homekit-mqtt.yaml"
$P check       # the identity file: how many controllers and accessory keys (no network)
$P discover    # every HomeKit accessory on the LAN, and which ones we hold a key for
$P list        # connect and print every accessory with its values — the HomePod temperature is here
$P adopt --dry-run     # compare with HomePad's feed; without --dry-run, write layout.json
```

Run `list` and `adopt` while the service is stopped, or expect it to be slower: some accessories
accept only a few connections at once.

### Beside HomePad

The two feeds live side by side: HomePad's under `homekit/`, this one under `pikit/`.

1. `adopt` (from `homekit`), and read the report: nothing you rely on should be under MISSING.
2. Start the service, then `compare`: the same ids and topics, and the same values, are what you want.
3. Define the scenes you use in the config (below).
4. Point the consumer at `pikit/`.

## Scenes

Apple keeps a home's scenes on its hubs; an accessory doesn't know them, so neither does this
service. Scenes you want to run from MQTT are listed in the config as the writes they make; `adopt`
keeps the ids of scenes with the same name.

## Security

- **The exported controller identity is the home's master key.** Whoever holds it can control every
  accessory — locks and garage doors included — and add or remove controllers. Keep it out of the
  repository (`.gitignore` covers the usual names), out of logs and out of backups you share;
  on the machine it is readable only by root and the service.
- **Prefer a key of the service's own.** `homekit-mqtt provision --out /etc/homekit-mqtt/service.json`
  uses the admin identity once to add a new controller to every accessory as a *regular user* — it
  can read and control, but cannot change pairings — and writes that controller's identity file. It
  checks before and after that exactly one entry was added to each accessory's pairing list, and
  never removes one. Point `identity:` at the new file, restart, and move the admin export offline
  (you need it again only for accessories added later). `--dry-run` shows what it would do.
- **MQTT is the other door.** Anything that can publish to `…/set` on the broker controls the home.
  Give the service its own broker login, restrict who may write under its prefix, or set
  `read_only: true`.
- Extracting the keys on a Mac means switching SIP and AMFI off for a while (above). Switch them
  back on.

## Limits

- IP accessories only (Wi-Fi, Ethernet, and everything behind a bridge or hub). Accessories that
  speak only Bluetooth or Thread to their hub aren't reachable directly; behind a bridge they are.
- No cameras' video, no scenes or automations from the Home app, no rooms or renames from the Home
  app after `adopt` (see above).
- An accessory removed from the home and added again gets new keys: export again.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

`tests/e2e/` has a pretend HomeKit bridge (a light, a HomePod-like sensor that changes without
sending events, a button) and a pairing script, to run the whole service against a local broker
without a real home:

```sh
.venv/bin/python tests/e2e/fake_accessory.py /tmp/hk 51999 &      # setup code 031-45-154
.venv/bin/python tests/e2e/pair.py /tmp/hk/identity.json
# config: identity: /tmp/hk/identity.json, state: /tmp/hk, mqtt: {port: …, prefix: test}
.venv/bin/python -m homekit_mqtt -c /tmp/hk/config.yaml list
```

Code: `identity.py` (the key file), `hap.py` (sessions, events, polling, reconnecting — on
[aiohomekit](https://github.com/Jc2k/aiohomekit)), `layout.py` (accessories → rooms, names, ids,
topics; `adopt`), `bridge.py` (the feed and the MQTT side), `names.py` (HAP types → HomeKit's names).
