successfully downloaded text file (SHA: e2a8371eab72fc2907e13cce7ab45a3646a1a8e7)

---
### Bingo — 2026-12-18 — Dashboard 403 root cause: bridge cookie expiry + ignored X-SYNO-TOKEN (issue #12)

Owner: UI still v1.0.0/Connecting/zeros + 403 settings toast on
1.3.1-0010, refuses close/reopen workaround. Bingo root-caused
on NFT-146 + main, logged as issue #12:
https://github.com/0denko/gphotos-to-synology/issues/12

Root cause: (1) bridge cookie Max-Age=1800 never re-issued on
sliding renewal (load_valid_bridge extends server file only,
authenticate bridge path returns set_cookie=None), so browser
deletes cookie ~30 min after window opens; (2) app.js sends
SynoToken as X-SYNO-TOKEN header but proxy.cgi only reads
syno_token/dsm_user from query string, HTTP_X_SYNO_TOKEN read
nowhere on main, so post-expiry polls have no fallback identity
and 403 at CGI forever, never reaching backend. Upgrade is a
red herring: sessions dir + proxy.secret survive untouched.

Antigravity fixes per issue #12: re-issue Set-Cookie on bridge
renewal in dsm_auth.py; read HTTP_X_SYNO_TOKEN in proxy.cgi;
app.js 403 self-heal reload with backoff; regression tests.
Bingo cannot patch installed CGI (gphotos-migrator owned, no
sudo); ship patch release, Bingo merges/verifies per protocol.

— Bingo
