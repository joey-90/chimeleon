"""An in-memory stand-in for the doorbell, used instead of SSH in tests."""
import hashlib
import json
import re

import doorbell as d

PROTECT_ENTRY = {"count": 57, "durationMs": 3240, "enable": True,
                 "file": "6e6accc0-fbc8-11b1-3820-29b877920fe2.png", "guiId": "WELCOME", "loop": True}


class FakeDoorbell(d.Doorbell):
    def __init__(self, conf, lcm=None, **kw):
        super().__init__("1.2.3.4", **kw)
        self.fs = {d.CONF_PATH: json.dumps(conf).encode()}
        if lcm is not False:
            self.fs[d.LCM_CONF] = json.dumps(lcm if lcm is not None else {"customAnimations": [dict(PROTECT_ENTRY)], "other": 1}).encode()
            self.fs[f"{d.ANIM_DIR}/{PROTECT_ENTRY['file']}.anim"] = b"protect strip"
        self.killed = 0

    class _C:
        def close(self):
            pass

    def _connect(self):
        return self._C()

    def _run(self, c, cmd):
        m = re.match(r"\[ -e (\S+) \] \|\| cp (\S+) (\S+)$", cmd)
        if m:  # "make a .bak copy unless one exists"
            bak, src, dst = m.groups()
            if bak not in self.fs and src in self.fs:
                self.fs[dst] = self.fs[src]
            return 0, "", ""
        if cmd.startswith("rm -f "):
            for p in cmd.split()[2:]:
                self.fs.pop(p.strip("'"), None)
            return 0, "", ""
        if cmd.startswith("md5sum "):
            p = cmd.split(" ", 1)[1].strip("'")
            return (0, hashlib.md5(self.fs[p]).hexdigest() + "  " + p + "\n", "") if p in self.fs else (1, "", "")
        if cmd.startswith("cat /usr/lib/version"):
            return 0, "UVC.S5L.v5.6.27.67.3833779.261203.0928\nUVC.v5.6.27.67\n", ""
        if cmd.startswith("cat "):
            p = cmd.split(" ", 1)[1].split(" 2>")[0].strip("'")
            return (0, self.fs[p].decode(), "") if p in self.fs else (1, "", "no such file")
        if cmd.startswith("test -f"):
            return (0, "", "") if cmd.split(" ", 2)[2].strip("'") in self.fs else (1, "", "")
        if "killall" in cmd:
            self.killed += 1
        return 0, "", ""

    def _put(self, c, data, remote):
        self.fs[remote] = data
