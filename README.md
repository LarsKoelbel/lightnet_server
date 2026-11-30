# lightnet

Management server for the lighting network: DHCP, DNS for custom hostnames, an internet gateway
over the venue wifi, and a web UI on `http://10.0.0.2`.

| Feature | State |
|---|---|
| Web UI + PIN login | done |
| Config save/load, backups, export/import | done |
| Config-only mode | done |
| DHCP server | done |
| DNS server | UI preview only (settings are saved) |
| Gateway / metering | UI preview only (settings and per-device "internet" flag are saved) |
| WiFi setup | UI preview only |

## Running

Requirements: Python 3.9+ and Flask (`pip install -r requirements.txt`, or `apt install python3-flask`).

```sh
sudo python3 run.py                 # live mode: web UI on port 80, DHCP on eth0
python3 run.py --config-only        # configure only, no DHCP/DNS/gateway
```

**Config-only mode** lets you set up the server on a machine that isn't on the lighting network.
Every setting and device is real and gets saved, but no DHCP, DNS or gateway is started and no
ports are opened apart from the web UI (default `http://127.0.0.1:8080`). It turns on automatically
when the system isn't Linux. To use the result, copy the `config/` folder to the Pi, or use
Export/Import under Settings.

Options: `--config-dir DIR` (default `./config`), `--host`, `--port`, `-v`.

The default PIN is `1234`. Change it under Settings → Web interface.

## Files

```
config/config.json   settings + devices (the file to back up / copy)
config/leases.json   runtime lease state (live mode only)
config/backups/      automatic rolling backups (newest 30)
config/secret_key    session signing key
```

## Install on the Raspberry Pi

```sh
sudo apt install python3-flask
sudo cp -r . /opt/lightnet
sudo cp /opt/lightnet/deploy/lightnet.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lightnet
journalctl -u lightnet -f
```

Check these on the Pi:

* eth0 needs its static address 10.0.0.2/8 configured in the OS (dhcpcd.conf or NetworkManager).
  lightnet only uses this address, it does not set it.
* No other DHCP server can run on the Pi (dnsmasq, isc-dhcp-server), or port 67 is busy.
* DHCP only answers on the configured lighting interface (`SO_BINDTODEVICE`), never on wlan0.
* The web UI refuses requests that arrive on the wlan0 address, unless
  "Access from venue wifi" is turned on.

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
