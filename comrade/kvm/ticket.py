"""
dsr.ticket — acquire an AVSP session ticket from the DSR1031 web UI.

Verified flow against the appliance (GoAhead webserver, firmware v3.7.1):
  1. POST credentials to /cgi-bin/kvm.cgi?&file=login
     -> redirect carries a session token as ?userid=<N> (also spelled userID
        in later links). No cookies are used; the token IS the session.
  2. GET /cgi-bin/kvm.cgi?&file=view-units-by-target-devices&userid=<N>
     -> the unit list; live KVM targets have an href to
        ?file=jnlp&userID=<N>&index=<K>  (disabled targets use 'nohref').
  3. GET /cgi-bin/kvm.cgi?&file=jnlp&userID=<N>&index=<K>
     -> a JNLP whose <application-desc> args give us everything the viewer
        needs:
          path=a:<ip>,p:<port>,c:<n>,e:<enc>,s:"<name>",l:<n>
          user=<name>
          password=1AVCT-<N>     <-- the one-time AVSP ticket

The 'password' is NOT the account password; it is an ephemeral ticket the
appliance mints for this web session. The AVSP client authenticates with
(user, ticket), so we never need the real password on the wire beyond the
initial HTTPS login.
"""
from __future__ import annotations

import re
import ssl
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

_RE_USERID = re.compile(r"user[iI][dD]=(\d+)")
_RE_JNLP_INDEX = re.compile(r'(?<!no)href="[^"]*file=jnlp[^"]*index=(\d+)"', re.I)
_RE_ARG = re.compile(r"<argument>([^<]*)</argument>", re.I)


@dataclass
class AvspTarget:
    """Everything needed to open an AVSP session, parsed from the JNLP."""
    appliance_ip: str
    user: str
    ticket: str                 # the 1AVCT-... password field
    port: int                   # 'p:' in the path string (target/eid index)
    channel: int                # 'c:'
    encrypt: bool               # 'e:' (1 => use TLS on 2068)
    label: str                  # 's:' session name
    extra: dict = field(default_factory=dict)
    raw_path: str = ""
    raw_args: list = field(default_factory=list)


def _opener(insecure: bool = True) -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    if insecure:  # appliance uses a self-signed cert
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))


def _parse_path(path: str) -> dict:
    """Parse 'a:192.168.86.11,p:2,c:0,e:1,s:"...",l:30' into a dict.
    Values may be quoted (the s: label can contain commas inside quotes)."""
    out: dict = {}
    # tokenise on commas that are not inside double quotes
    tokens, buf, inq = [], "", False
    for ch in path:
        if ch == '"':
            inq = not inq
            buf += ch
        elif ch == "," and not inq:
            tokens.append(buf)
            buf = ""
        else:
            buf += ch
    if buf:
        tokens.append(buf)
    for tok in tokens:
        if ":" in tok:
            k, v = tok.split(":", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


class TicketClient:
    def __init__(self, host: str, username: str, password: str,
                 scheme: str = "https"):
        self.host = host
        self.username = username
        self.password = password
        self.base = f"{scheme}://{host}/cgi-bin/kvm.cgi"
        self._opener = _opener()
        self.userid: str | None = None

    def _get(self, query: str) -> str:
        url = f"{self.base}?&{query}"
        with self._opener.open(url, timeout=20) as r:
            return r.read().decode("latin-1", "replace")

    def login(self) -> str:
        """Authenticate; return the session userid token."""
        form = {
            "action": "SAVE", "saveParms": "login", "filename": "login",
            "spcDevice": "(NULL)", "spcSocket": "(NULL)", "spcInlet": "(NULL)",
            "userindex": "(NULL)", "id": "(NULL)", "index": "(NULL)",
            "loginUsername": self.username, "loginPassword": self.password,
            "htmlLanguage": "en",
        }
        data = urllib.parse.urlencode(form).encode()
        with self._opener.open(f"{self.base}?&file=login", data=data, timeout=20) as r:
            body = r.read().decode("latin-1", "replace")
        m = _RE_USERID.search(body)
        if not m:
            raise RuntimeError("login failed: no session token in response "
                               "(check credentials)")
        self.userid = m.group(1)
        return self.userid

    def list_targets(self) -> list[int]:
        """Return indices of LIVE KVM targets (those with a real jnlp href)."""
        if not self.userid:
            self.login()
        body = self._get(f"file=view-units-by-target-devices&userid={self.userid}")
        return sorted({int(i) for i in _RE_JNLP_INDEX.findall(body)})

    def get_ticket(self, index: int) -> AvspTarget:
        """Fetch the JNLP for a target index and parse it into an AvspTarget."""
        if not self.userid:
            self.login()
        jnlp = self._get(f"file=jnlp&userID={self.userid}&index={index}")
        args = _RE_ARG.findall(jnlp)
        if not args:
            raise RuntimeError(f"no JNLP application args for index {index} "
                               "(target may be offline)")
        kv: dict = {}
        path = ""
        for a in args:
            a = a.strip()
            if a.startswith("path="):
                path = a[len("path="):]
            elif "=" in a:
                k, v = a.split("=", 1)
                kv[k.strip()] = v.strip()
        p = _parse_path(path)
        return AvspTarget(
            appliance_ip=p.get("a", self.host),
            user=kv.get("user", self.username),
            ticket=kv.get("password", ""),
            port=int(p.get("p", "0") or 0),
            channel=int(p.get("c", "0") or 0),
            encrypt=p.get("e", "1") == "1",
            label=p.get("s", ""),
            extra={k: v for k, v in p.items() if k not in ("a", "p", "c", "e", "s")},
            raw_path=path,
            raw_args=args,
        )


    def logout(self) -> None:
        """Release the web session so we don't exhaust the appliance's limited
        session slots. Safe to call multiple times."""
        if not self.userid:
            return
        try:
            self._get(f"file=logout&userID={self.userid}")
        except Exception:
            pass
        self.userid = None

    def __enter__(self):
        self.login()
        return self

    def __exit__(self, *exc):
        self.logout()


if __name__ == "__main__":
    import argparse, json
    ap = argparse.ArgumentParser(description="Acquire DSR AVSP session ticket")
    ap.add_argument("host")
    ap.add_argument("-u", "--user", required=True)
    ap.add_argument("-p", "--password", required=True)
    ap.add_argument("-i", "--index", type=int, help="target index (default: first live)")
    args = ap.parse_args()

    c = TicketClient(args.host, args.user, args.password)
    c.login()
    print(f"[+] session userid = {c.userid}")
    targets = c.list_targets()
    print(f"[+] live targets    = {targets}")
    idx = args.index if args.index is not None else (targets[0] if targets else None)
    if idx is None:
        raise SystemExit("no live targets")
    t = c.get_ticket(idx)
    print(f"[+] ticket for index {idx}:")
    print(json.dumps(t.__dict__, indent=2, default=str))
    c.logout()
