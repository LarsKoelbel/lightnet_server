"""Thin wrapper around NetworkManager's command line tool `nmcli`.

All calls go through Nmcli.run, so tests can inject a fake runner.
"""
from __future__ import annotations

import shutil
import subprocess


class NmError(Exception):
    pass


def split_terse(line: str) -> list:
    """Split one line of `nmcli -t` output: ':' separates fields, '\\' escapes."""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def _state_word(value: str) -> str:
    # "100 (connected)" -> "connected"
    if "(" in value and value.endswith(")"):
        return value[value.index("(") + 1:-1]
    return value


class Nmcli:
    def __init__(self, runner=None):
        self._runner = runner

    def available(self) -> bool:
        return self._runner is not None or shutil.which("nmcli") is not None

    def run(self, *args, timeout: float = 20) -> str:
        if self._runner:
            return self._runner(list(args), timeout)
        try:
            p = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise NmError("nmcli not found (NetworkManager is not installed)")
        except subprocess.TimeoutExpired:
            raise NmError("nmcli timed out")
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip().replace("Error: ", "")
            raise NmError(msg or "nmcli failed with code %d" % p.returncode)
        return p.stdout

    def terse(self, fields: str, *args, timeout: float = 20) -> list:
        out = self.run("-t", "-f", fields, *args, timeout=timeout)
        return [split_terse(line) for line in out.splitlines() if line.strip()]

    # -- devices -------------------------------------------------------------
    def device_show(self, ifname: str) -> dict:
        out = self.run("-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION,GENERAL.HWADDR,"
                       "IP4.ADDRESS,IP4.GATEWAY,IP4.DNS", "device", "show", ifname)
        info = {"state": "unknown", "connection": "", "mac": "", "addresses": [],
                "gateway": "", "dns": []}
        for line in out.splitlines():
            if ":" not in line:
                continue
            parts = split_terse(line)
            key, value = parts[0], ":".join(parts[1:]).strip()
            base = key.split("[")[0]
            if base == "GENERAL.STATE":
                info["state"] = _state_word(value)
            elif base == "GENERAL.CONNECTION":
                info["connection"] = value if value != "--" else ""
            elif base == "GENERAL.HWADDR":
                info["mac"] = value.lower()
            elif base == "IP4.ADDRESS" and value:
                info["addresses"].append(value)
            elif base == "IP4.GATEWAY" and value not in ("", "--"):
                info["gateway"] = value
            elif base == "IP4.DNS" and value:
                info["dns"].append(value)
        return info

    # -- connections (profiles) ----------------------------------------------
    def connections(self) -> list:
        rows = self.terse("NAME,UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY,ACTIVE,DEVICE",
                          "connection", "show")
        out = []
        for r in rows:
            if len(r) < 7:
                continue
            out.append({"name": r[0], "uuid": r[1], "type": r[2], "autoconnect": r[3] == "yes",
                        "priority": int(r[4]) if r[4].lstrip("-").isdigit() else 0,
                        "active": r[5] == "yes", "device": r[6] if r[6] != "--" else ""})
        return out

    def connection_get(self, ident: str, fields: str) -> list:
        """Values of the given profile properties (in order)."""
        out = self.run("-g", fields, "connection", "show", ident)
        # -g prints one value per line, escaping ':' in multi-field mode
        lines = out.splitlines()
        if len(lines) == 1 and "," in fields:
            return split_terse(lines[0])
        return lines
