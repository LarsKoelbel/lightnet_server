# lightnet

Management server for the lighting network: DHCP, DNS for custom hostnames, an internet gateway
over the venue wifi, and a web UI on `http://10.0.0.2`.

| Feature | State |
|---|---|
| Web UI + PIN login | done |
| Config save/load, backups, export/import | done |
| Config-only mode | done |
| DHCP server | done |
| DNS server (local hostnames, forwarding, cache, query log) | done |
| Internet gateway with per-device access control and metering (nftables) | done |
| Ethernet (eth0 address via NetworkManager, with rollback) | done |
| WiFi (scan, connect, saved networks via NetworkManager) | done |
| Software update from git (check, install, restart) | done |

## Running

Requirements: Python 3.9+ and Flask (`pip install -r requirements.txt`, or `apt install python3-flask`).

```sh
sudo python3 run.py                 # live mode: web UI on port 80, DHCP on eth0
python3 run.py --config-only        # configure only, no DHCP/DNS/gateway
```

**Config-only mode** lets you set up the server on a machine that isn't on the lighting network.
Every setting and device is real and gets saved, but no DHCP, DNS or gateway is started, the OS
network configuration is not touched, and no ports are opened apart from the web UI (default `http://127.0.0.1:8080`). It turns on automatically
when the system isn't Linux. To use the result, copy the `config/` folder to the Pi, or use
Export/Import under Settings.

Options: `--config-dir DIR` (default `./config`), `--host`, `--port`, `-v`.

The default PIN is `1234`. Change it under Settings → Web interface.

## Files

```
config/config.json   settings + devices (the file to back up / copy)
config/leases.json   runtime lease state (live mode only)
config/traffic.json  gateway traffic statistics
config/dns_names.json  names looked up per device
config/backups/      automatic rolling backups (newest 30)
config/secret_key    session signing key
```

## Install on the Raspberry Pi

Requires a current Raspberry Pi OS (Lite is enough), which uses NetworkManager.

```sh
sudo apt update && sudo apt install -y git python3-flask nftables
sudo git clone https://github.com/<you>/<repo>.git /opt/lightnet
sudo cp /opt/lightnet/deploy/lightnet.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lightnet
journalctl -u lightnet -f
```

When it starts, lightnet creates the NetworkManager profile `lightnet-lan` for eth0 with
10.0.0.2/8, so eth0 needs no manual setup. Connect a laptop to the lighting network (it gets an
address from lightnet's DHCP), open `http://10.0.0.2`, and configure everything else, including
the venue WiFi, from there.

Check these on the Pi:

* No other DHCP server can run on the Pi (dnsmasq, isc-dhcp-server), or port 67 is busy.
* DHCP only answers on the configured lighting interface (`SO_BINDTODEVICE`), never on wlan0.
* The web UI refuses requests that arrive on the wlan0 address, unless
  "Access from venue wifi" is turned on.

## Ethernet and WiFi

* Ethernet: when "Configure interface" is on, lightnet keeps the `lightnet-lan` profile matched to
  the settings: static server IP plus optional extra addresses (e.g. `2.0.0.10/8`), never the default
  route, no IPv6. If you change an address from the web UI, it applies right away and reverts after
  2 minutes unless you click "Keep new settings" (from the new address if the server IP changed).
  Global DHCP gateway/DNS entries that pointed to the old server IP move to the new one.
* WiFi: scanning, connecting (WPA personal or open networks, hidden networks too), and saved
  networks with auto-connect and priority all go through NetworkManager. Passwords go straight to
  NetworkManager and lightnet never stores or logs them. Captive-portal and enterprise (username)
  networks can't be used. The country setting is applied with `raspi-config` (or `iw`).
* lightnet checks internet reachability every 20 s and shows it on the dashboard and the WiFi page.

## Internet gateway

When the gateway is enabled, devices on the lighting network reach the internet through the Pi
(NAT out of the WiFi interface). lightnet owns the nftables table `ip lightnet` and replaces it in
one step whenever devices or settings change. Nothing else in the firewall is touched.

* Per device: "internet allowed" lets its traffic out and counts upload and download. "Blocked"
  drops its traffic and counts the attempts.
* Hosts that are not in the device list (e.g. gear with a static IP) are blocked unless
  "allow unlisted hosts" is on. Either way they're counted per IP, and the Gateway page offers
  "Add as device" (with the MAC from the ARP table).
* The venue network can never open connections into the lighting network. Only replies to
  connections started from the lighting side come back.
* Optional bandwidth limit per device (kbit/s) keeps the connection thin.
* Statistics (totals, per-day history, current rate) are saved in `config/traffic.json`.
* When lightnet stops, the rules stay active. They're replaced on the next start, so an update
  restart doesn't interrupt the internet connection.

## DNS

lightnet answers DNS on the lighting interface (UDP and TCP port 53). DHCP hands out this server
as DNS by default.

* Local names: each device's custom hostname as `<hostname>.<domain>` (default `internal`), plus
  the bare name if "bare names" is on. This server itself is `lightnet.internal`, so
  `http://lightnet.internal` opens the UI. Extra records add aliases or names for gear that isn't
  in the device list. Reverse lookups (IP to name) work for local names too.
* Everything else is forwarded to the resolvers the WiFi connection got (or custom servers) and
  cached according to the TTLs.
* Nothing private is sent to the venue's DNS: unknown names under the local domain, single-label
  names and reverse lookups for private addresses are answered locally.
* No internet: devices get an immediate failure instead of a slow timeout.
* Devices without internet access get "refused" for internet names (configurable). The attempt
  is logged as blocked.
* Query log: the DNS page shows recent queries. The device editor and the Gateway page show which
  internet names each device looked up, which tells you *where* a device tried to go. The
  per-device name statistics are saved in `config/dns_names.json`.

Port 53 must be free on the Pi. Raspberry Pi OS doesn't run another DNS server by default; if
the DNS page shows "cannot open port 53", check for dnsmasq or systemd-resolved.

## Software update

The install folder is a `git clone`. Settings → Software update can check the repository for new
commits on the branch (default `master`) and install them:

1. fetch the branch from the configured URL (empty = the clone's `origin`)
2. `git reset --hard` to the new commit (local edits to tracked files are overwritten; `config/` is
   gitignored and kept)
3. test-import the new code in a separate Python process; if that fails, go back to the previous
   commit and keep running
4. restart lightnet (the process re-executes itself, so systemd keeps the same service)

The automatic check (every 6 h) only reports updates and never installs them. For private
repositories, enter a GitHub token with read access. It's sent as an HTTP header and never written
into the git config. New system packages (apt) still have to be installed by hand.

## Restart and shutdown

**Restart / shut down…** at the bottom of the sidebar offers three choices:

- **Restart lightnet** restarts only the lightnet program, the same way an update does (a few seconds).
  Use it if something seems stuck. Everything is saved, and the browser stays logged in. This also
  works in config-only mode.
- **Restart Pi** saves leases, traffic statistics and the DNS name log, then runs `systemctl reboot`.
- **Shut down Pi** saves the same data, then runs `systemctl poweroff`. The dialog tells you when it's
  safe to unplug: when the green LED has stopped flashing. To switch the Pi on again, reconnect the
  power.

If `systemctl` fails, lightnet falls back to `shutdown -r now` / `shutdown -h now`. In config-only
mode the computer you configure from is never restarted or shut down.

## Device groups

Devices can be organised in groups (e.g. FOH, lights, video). Each device is in at most one group;
tags stay available for labels that cut across groups. The devices page shows each group as a
collapsible section with counts. To move devices, use the group field in the device editor,
select devices and use "Move to group", or drag rows onto a group header. "Manage groups" creates,
renames, recolours, reorders and deletes groups. Deleting a group keeps its devices; they become
ungrouped. "show groups" switches to a flat list, where each device shows its group as a chip.

### Ethernet or WiFi

The access point bridges WiFi clients onto the cable, so the server can't see whether a device is
wired or wireless. Each device has a "Connection" setting: Automatic, Ethernet or WiFi.
Automatic marks a device as WiFi when there is a clear sign: a randomized ("private") MAC address
as used by phones, tablets and laptops, an Android DHCP signature, or a phone/tablet name. Otherwise
it counts as ethernet. Groups that contain WiFi devices are split into Ethernet and WiFi
sub-sections. Detected devices show "WiFi ?"; set the connection manually (also as a bulk action)
for anything automatic gets wrong.

## DHCP behaviour

* An unknown device gets the next free pool address and is saved as a device, so the same MAC
  always gets the same IP. If "serve unknown devices" is off, only listed devices get an address.
* Before an address is handed out the first time, it's ARP-probed. Addresses that are in use or
  that a device declined are skipped for an hour.
* You can change a device's IP to any address, including one outside the pool. The device picks
  it up at its next renewal: in authoritative mode the server NAKs the old address and the device
  restarts DHCP. Reconnecting the device or using a short per-device lease time makes this faster.
* Gateway, DNS servers and lease time come from the global defaults unless the device overrides
  them. Leave the field empty to use the default, or enter `none` to send nothing.

## Tests

```sh
python -m unittest discover tests
```
