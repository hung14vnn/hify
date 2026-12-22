"""Check whether the configured Eclipse add-on can actually serve streams.

Manifest/search/resolve stay 200 even when the add-on's stream backend is down,
so the only reliable health signal is a successful /stream that returns a URL.
Run inside the api container (env is already injected):

    docker cp api/scripts/addon_status.py hify-api-1:/tmp/addon_status.py
    docker exec hify-api-1 python /tmp/addon_status.py
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

for root in ("/app", str(Path(__file__).resolve().parent.parent)):
    if (Path(root) / "providers" / "eclipse_auth.py").exists():
        sys.path.insert(0, root)
        break
try:
    from providers.eclipse_auth import expiry_stamp, jwt_expiry
except ImportError:  # script copied standalone into a container
    jwt_expiry = expiry_stamp = None

# Canonical tracks that exist on every service; if these cannot stream, the
# add-on's upstream is down, not a per-track gap.
PROBES = [
    ("Shape of You", "Ed Sheeran", 234000),
    ("Blinding Lights", "The Weeknd", 200000),
    ("bad guy", "Billie Eilish", 194000),
]


def main() -> int:
    addons = [u.strip() for u in os.environ.get("ECLIPSE_ADDON_URLS", "").split(",") if u.strip()]
    if not addons:
        print("no ECLIPSE_ADDON_URLS configured")
        return 2
    base = addons[0].rstrip("/")
    if base.lower().endswith("/manifest.json"):
        base = base[: -len("/manifest.json")]
    bearer = os.environ.get("ECLIPSE_BEARER_TOKEN", "")
    quality = os.environ.get("ECLIPSE_QUALITY", "LOSSLESS").upper()
    # Match the app: add-on calls go direct (no YouTube VPN proxy).
    client = httpx.Client(timeout=30)

    try:
        t0 = time.time()
        manifest = client.get(base + "/manifest.json").json()
        addon_id = manifest.get("id")
        print(f"addon: {manifest.get('name')} v{manifest.get('version')} ({addon_id}) @ {base}")
        print(f"manifest: ok ({(time.time()-t0)*1000:.0f} ms)")

        email = os.environ.get("ECLIPSE_EMAIL", "")
        password = os.environ.get("ECLIPSE_PASSWORD", "")
        exp = jwt_expiry(bearer) if (bearer and jwt_expiry) else None
        renewed = False
        login_error = ""
        if exp is not None and exp <= time.time() + 24 * 3600 and email and password:
            lr = client.post("https://api.eclipsemusic.app/api/auth/mobile/login",
                             json={"email": email, "password": password})
            ld = lr.json() if lr.headers.get("content-type", "").startswith("application/json") else {}
            if lr.status_code == 200 and ld.get("success") and ld.get("token"):
                bearer = ld["token"]
                renewed = True
                exp = jwt_expiry(bearer) if jwt_expiry else None
            else:
                login_error = f"login failed (http {lr.status_code}) {ld.get('error') or lr.text.strip()[:160]}"

        token = None
        token_status = login_error or "not configured"
        if bearer and addon_id and not login_error:
            r = client.post("https://api.eclipsemusic.app/api/addon-access/token",
                            params={"addon": addon_id},
                            headers={"Authorization": f"Bearer {bearer}"})
            token = r.json().get("token") if r.status_code == 200 else None
            token_status = ("ok (renewed via login)" if renewed else "ok") if token else \
                f"auth-failed (http {r.status_code}) {r.text.strip()[:160]}"
        elif not bearer and not login_error:
            token_status = "ECLIPSE_BEARER_TOKEN not set"
        headers = {"X-Eclipse-Access": token} if token else {}
        print(f"token: {token_status}" + (
            f" (valid until {expiry_stamp(exp)})" if exp and expiry_stamp else ""
        ))

        # Instance-level health the add-on itself reports (public, no admin key).
        # NOTE: healthy here can be true while streams still 404 (playback account
        # dead), so the /stream probes below are the real signal.
        try:
            parts = urlsplit(base)
            status_url = f"{parts.scheme}://{parts.netloc}/status"
            st = client.get(status_url).json()
            insts = ", ".join(
                f"{i.get('instance')}={'up' if i.get('healthy') else 'down'}"
                f"{'/circuit-open' if i.get('circuitOpen') else ''}"
                for i in st.get("instances", [])
            )
            print(f"/status: {st.get('healthy')}/{st.get('total')} hifi-api online [{insts}]")
        except Exception as exc:  # noqa: BLE001
            print(f"/status: unavailable ({type(exc).__name__})")

        ok = 0
        for title, artist, dur in PROBES:
            try:
                rr = client.get(base + "/resolve",
                                params={"title": title, "artist": artist, "durationMs": dur},
                                headers=headers)
                tid = ((rr.json().get("item") or {}).get("id")) if rr.status_code == 200 else None
            except Exception as exc:  # noqa: BLE001
                print(f"  {title!r}: resolve error {type(exc).__name__}")
                continue
            if not tid:
                print(f"  {title!r}: resolve FAILED (http {getattr(rr, 'status_code', '?')})")
                continue
            t = time.time()
            try:
                sr = client.get(f"{base}/stream/{tid}", params={"quality": quality}, headers=headers)
                dt = time.time() - t
                body = sr.json() if sr.headers.get("content-type", "").startswith("application/json") else {}
                url = body.get("url") or body.get("streamURL") or body.get("streamUrl")
                if sr.status_code == 200 and url:
                    ok += 1
                    print(f"  {title!r}: STREAM OK {dt*1000:.0f} ms ({quality})")
                else:
                    print(f"  {title!r}: STREAM FAIL {dt:.2f}s {sr.status_code} "
                          f"{body.get('error', '')!r} tried={body.get('tried', [])}")
            except Exception as exc:  # noqa: BLE001
                print(f"  {title!r}: stream error {type(exc).__name__} after {time.time()-t:.2f}s")

        verdict = "HEALTHY" if ok == len(PROBES) else ("DEGRADED" if ok else "DOWN")
        print(f"verdict: {verdict} ({ok}/{len(PROBES)} probes streamed)")
        return 0 if ok == len(PROBES) else 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
