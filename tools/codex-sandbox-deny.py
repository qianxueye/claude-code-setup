#!/usr/bin/python3
"""Render codex-sandbox-deny.txt as a Codex filesystem-map fragment (toml) or a seatbelt profile (sbpl).

sbpl denies all writes except /dev and the given dirs (never under home), then denies reads of the list."""
import os
import re
import sys

LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex-sandbox-deny.txt")
HOME = os.path.expanduser("~")


def entries(path=LIST):
    out = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            p = HOME + line[1:] if line.startswith("~/") else line
            prefix = p.endswith("*")
            base = p[:-1] if prefix else p
            if (not base.startswith("/") or "*" in base or re.search(r'["\\\n]', base)
                    or os.path.normpath(base) in ("/", HOME) or ".." in base.split("/")):
                sys.exit("error: bad deny entry %r in %s" % (line, path))
            out.append((base, prefix))
    if not out:
        sys.exit("error: %s lists no paths" % path)
    return out


def toml(ents):
    return ",".join('"%s%s"="deny"' % (b, "*" if pre else "") for b, pre in ents)


def sbpl(ents, writable):
    rules = ["(version 1)", "(allow default)", "(deny file-write*)"]
    rules += ['(allow file-write* (subpath "%s"))' % w for w in ["/dev"] + writable]
    rules.append('(deny file-write* (subpath "%s"))' % HOME)
    for b, pre in ents:
        if pre:
            rules.append('(deny file-read* (regex #"^%s"))' % re.sub(r'([.^$|?*+()\[\]{}\\])', r"\\\1", b))
        else:
            rules.append('(deny file-read* (subpath "%s"))' % b)
    return "\n".join(rules)


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("toml", "sbpl") or (sys.argv[1] == "toml" and len(sys.argv) > 2):
        sys.exit("usage: codex-sandbox-deny.py toml | sbpl <writable-dir>...")
    if sys.argv[1] == "toml":
        print(toml(entries()))
    else:
        dirs = [os.path.realpath(d) for d in sys.argv[2:]]
        bad = [d for d in dirs if not os.path.isdir(d) or re.search(r'["\\\n]', d) or d == "/"
               or d == HOME or d.startswith(HOME + "/")]
        if not dirs or bad:
            sys.exit("error: sbpl needs existing writable dirs outside home; got %r" % (bad or dirs))
        print(sbpl(entries(), dirs))
