"""Build the dashboard payload and encrypt it for the static site.

Envelope: JSON {v, kdf, iter, salt, iv, ct} with base64 fields. Key = PBKDF2-HMAC-SHA256(passphrase,
salt, iter) 32 bytes; ciphertext = AES-256-GCM(iv, payload JSON). docs/ccotrota/index.html and docs/ccotrota/admin/index.html decrypt the
same envelope with WebCrypto.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import calendar as cal
from . import costing
from . import roster as R
from . import years as Y
from .store import Store

PBKDF2_ITER = 600000


def year_metrics(store: Store, label: str) -> Dict[str, Any]:
    y = store.year(label)
    ys, ye = cal.year_bounds(label)
    settings = store.settings()
    shifts = y.get("shifts", {})
    unfilled = set(y.get("unfilled", []))
    per_type: Dict[str, Dict[str, int]] = {}
    for t in (cal.WEEKDAY, cal.WEEKEND, cal.BH):
        per_type[t] = {"total": 0, "decided": 0, "filled": 0, "jp": 0, "locum": 0}
    for d in cal.daterange(ys, ye):
        t = cal.day_type(d)
        k = d.isoformat()
        per_type[t]["total"] += 1
        s = shifts.get(k)
        if s:
            per_type[t]["decided"] += 1
            per_type[t]["filled"] += 1
            if s["kind"] == Y.JP:
                per_type[t]["jp"] += 1
            else:
                per_type[t]["locum"] += 1
        elif k in unfilled:
            per_type[t]["decided"] += 1
    qw = qe = 0
    for c in R.consultants(store):
        a, b = R.quota(c, label)
        qw += a
        qe += b

    def rate(t: str) -> Optional[float]:
        p = per_type[t]
        return round(p["filled"] / p["decided"], 3) if p["decided"] else None

    def above(t: str) -> Optional[float]:
        p = per_type[t]
        denom = p["decided"] - p["jp"]
        return round(p["locum"] / denom, 3) if denom > 0 else None

    w = costing.wli(store, label)
    return {
        "jp_weekday_quota": qw, "jp_weekend_quota": qe, "jp_bank_holiday": per_type[cal.BH]["jp"],
        "budget": w["budget"],
        "weekday_fill_rate": rate(cal.WEEKDAY), "weekend_fill_rate": rate(cal.WEEKEND), "bank_holiday_fill_rate": rate(cal.BH),
        "weekday_fill_rate_above_jp": above(cal.WEEKDAY), "weekend_fill_rate_above_jp": above(cal.WEEKEND),
        "total_wli_bill": w["committed"], "wli": w, "per_type": per_type,
        "decided_through": max((k for k in list(shifts) + list(unfilled)), default=None),
    }


def provisional_dates(y: Dict[str, Any]) -> set:
    out = set()
    for p in y.get("provisional", []):
        for d in cal.daterange(dt.date.fromisoformat(p["start"]), dt.date.fromisoformat(p["end"])):
            out.add(d.isoformat())
    return out


def public_year(y: Dict[str, Any]) -> Dict[str, Any]:
    """The year as consultants may see it: dates in a draft window are left out entirely."""
    hide = provisional_dates(y)
    if not hide and not any(e.get("draft_edit") for e in y.get("log", [])):
        return y
    out = dict(y)
    out["shifts"] = {k: v for k, v in y.get("shifts", {}).items() if k not in hide}
    out["unfilled"] = [k for k in y.get("unfilled", []) if k not in hide]
    out["log"] = [e for e in y.get("log", []) if e.get("date") not in hide and not e.get("draft_edit")]
    out["jp_credits"] = [c for c in y.get("jp_credits", []) if c.get("date") not in hide]
    out["notes"] = {k: v for k, v in (y.get("notes") or {}).items() if k not in hide}
    return out


def build_payload(store: Store, label: str, y: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    y = y if y is not None else store.year(label)
    counts = Y.counts(y)
    consultants = []
    for c in R.consultants(store):
        ini = c["initials"]
        qw, qe = R.quota(c, label)
        k = counts.get(ini, {"jp_weekday": 0, "jp_weekend": 0, "locum_weekday": 0, "locum_weekend": 0, "bh": 0, "total": 0})
        consultants.append({
            "initials": ini, "name": c["name"], "active": c.get("active", True),
            "quota": {"weekday": qw, "weekend": qe},
            "jp": {"weekday": k["jp_weekday"], "weekend": k["jp_weekend"]},
            "locum": {"weekday": k["locum_weekday"], "weekend": k["locum_weekend"], "bh": k["bh"], "total": k["locum_weekday"] + k["locum_weekend"] + k["bh"]},
            "complete": {"weekday": k["jp_weekday"] >= qw, "weekend": k["jp_weekend"] >= qe},
            "shifts": k["total"],
        })
    windows = []
    for wid in store.window_ids():
        w = store.window(wid)
        if w.get("year") == label:
            windows.append({"id": wid, "start": w["start"], "end": w["end"], "deadline": w.get("deadline"), "status": w.get("status")})
    changes = [e for e in y.get("log", []) if e.get("event") in ("swap", "override", "reclassify", "credit")]
    history = store.history().get("years", {})
    return {
        "version": 1, "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "year": label, "year_long": cal.year_label_long(label),
        "admin": store.settings().get("admin", {}),
        "consultants": consultants,
        "rota": {k: {"c": s["c"], "kind": s["kind"]} for k, s in sorted(y.get("shifts", {}).items())},
        "unfilled": sorted(y.get("unfilled", [])),
        "notes": y.get("notes", {}),
        "bank_holidays": {d.isoformat(): n for d, n in cal.BANK_HOLIDAYS.items() if cal.year_bounds(label)[0] <= d <= cal.year_bounds(label)[1]},
        "windows": windows,
        "changes": changes,
        "summary": {"current": year_metrics(store, label), "history": history},
    }


def build_consultant_payload(store: Store, label: str) -> Dict[str, Any]:
    """What every consultant sees: the rota (with job plan / extra colouring), job plan progress,
    week notes and the change log. No locum totals, money, budget or availability requests."""
    y = public_year(store.year(label))
    full = build_payload(store, label, y)
    consultants = [{"initials": c["initials"], "name": c["name"], "active": c["active"], "quota": c["quota"],
                    "jp": c["jp"], "complete": c["complete"], "shifts": c["shifts"]} for c in full["consultants"]]
    return {
        "version": 1, "view": "consultant", "generated": full["generated"], "year": label, "year_long": full["year_long"],
        "admin": {"name": full["admin"].get("name")},
        "consultants": consultants, "rota": full["rota"], "unfilled": full["unfilled"], "notes": full["notes"],
        "bank_holidays": full["bank_holidays"], "changes": full["changes"],
        "decided_through": max(list(y.get("shifts", {})) + list(y.get("unfilled", [])), default=None),
    }


def build_admin_payload(store: Store, label: str) -> Dict[str, Any]:
    """Everything, plus every availability request each consultant sent for each window this year."""
    full = build_payload(store, label)
    requests: Dict[str, List[Dict[str, Any]]] = {}
    for wid in store.window_ids():
        w = store.window(wid)
        if w.get("year") != label:
            continue
        hist = dict(w.get("history") or {})
        for ini, sub in (w.get("submissions") or {}).items():  # windows from before history was kept
            hist.setdefault(ini, [sub])
        used = {ini: s.get("code") for ini, s in (w.get("submissions") or {}).items()}
        for ini, versions in hist.items():
            for v in versions:
                requests.setdefault(ini, []).append({
                    "window": wid, "start": w["start"], "end": w["end"], "deadline": w.get("deadline"),
                    "received": v.get("received"), "days": v.get("days"), "pairs": v.get("pairs", []),
                    "max": v.get("max"), "available": v.get("available"), "current": v.get("code") == used.get(ini),
                })
    for ini in requests:
        requests[ini].sort(key=lambda r: (r["start"], r["received"] or ""))
    full["view"] = "admin"
    full["requests"] = requests
    full["provisional"] = store.year(label).get("provisional", [])
    return full


def derive_key(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITER) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, iterations, dklen=32)


def encrypt(plaintext: bytes, passphrase: str) -> Dict[str, str]:
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = derive_key(passphrase, salt)
    ct = AESGCM(key).encrypt(iv, plaintext, None)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": PBKDF2_ITER, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


def decrypt(envelope: Dict[str, Any], passphrase: str) -> bytes:
    key = derive_key(passphrase, base64.b64decode(envelope["salt"]), int(envelope.get("iter", PBKDF2_ITER)))
    return AESGCM(key).decrypt(base64.b64decode(envelope["iv"]), base64.b64decode(envelope["ct"]), None)


BUILDERS = {"consultant": build_consultant_payload, "admin": build_admin_payload, "full": build_payload}


def opens(envelope_path: Path, passphrase: str) -> Optional[bool]:
    """True if passphrase decrypts the file already there, False if not, None if there is no file."""
    if not envelope_path.exists():
        return None
    try:
        decrypt(json.loads(envelope_path.read_text(encoding="utf-8")), passphrase)
        return True
    except Exception:
        return False


def publish(store: Store, label: str, passphrase: str, out: Path, sw_path: Optional[Path] = None, view: str = "consultant") -> Dict[str, Any]:
    payload = BUILDERS[view](store, label)
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    env = encrypt(data, passphrase)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(env), encoding="utf-8")
    if sw_path and sw_path.exists():
        bump_service_worker(sw_path)
    return payload


def bump_service_worker(sw_path: Path) -> str:
    """Give the service worker a new version string so installed copies refresh."""
    text = sw_path.read_text(encoding="utf-8")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    new = re.sub(r"const VERSION = PREFIX \+ '[^']*';", "const VERSION = PREFIX + '%s';" % stamp, text, count=1)
    sw_path.write_text(new, encoding="utf-8")
    return stamp
