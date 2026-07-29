"""gsc-mcp — an MCP server for Google Search Console (and IndexNow).

One FastMCP streamable-HTTP app on :8080 that lets agents manage search-engine
indexing programmatically — no browser automation:

  * Google Search Console via a service account (Search Console API v3/v1 +
    Site Verification API). The service account can verify site ownership
    itself (FILE or META token), becoming an owner without any UI clicks.
  * IndexNow (Bing / DuckDuckGo / Yandex / Seznam) — no credentials needed.

  * MCP endpoint (bearer-gated):  https://<MCP_HOST>/mcp
      Tools: gsc_status, list_sites, add_site, verification_token,
      verify_site, add_owner, submit_sitemap, list_sitemaps,
      search_analytics, inspect_url, submit_indexnow.
  * /healthz is open (liveness/readiness).

Auth (client -> this server): static bearer token MCP_TOKEN (unset = open, dev
only).

Auth (this server -> Google): a service-account key JSON in GSC_SA_JSON (the
raw JSON string). One-time human setup in Google Cloud Console:
  1. Create a project (or reuse one) and enable "Google Search Console API"
     and "Site Verification API".
  2. Create a service account; create a JSON key; put the JSON in GSC_SA_JSON.
Everything after that (verify site, submit sitemaps, query analytics) happens
through the tools. IndexNow tools work with no Google setup at all.
"""

import json
import os
import threading
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
PORT = int(os.environ.get("PORT", "8080"))
GSC_SA_JSON = os.environ.get("GSC_SA_JSON", "")
INDEXNOW_HOST = os.environ.get("INDEXNOW_HOST", "")
INDEXNOW_KEY = os.environ.get("INDEXNOW_KEY", "")
HTTP_TIMEOUT = float(os.environ.get("GSC_TIMEOUT", "30"))

SCOPES = [
    "https://www.googleapis.com/auth/webmasters",
    "https://www.googleapis.com/auth/siteverification",
]
WMX = "https://www.googleapis.com/webmasters/v3"
SV = "https://www.googleapis.com/siteVerification/v1"
INSPECT = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"

mcp = FastMCP(
    "gsc",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_client = httpx.Client(timeout=HTTP_TIMEOUT)


class GSCError(RuntimeError):
    """Raised when Google answers with an error or credentials are missing."""


_creds = None
_creds_lock = threading.Lock()


def _credentials():
    """Load (once) and refresh the service-account credentials."""
    global _creds
    if not GSC_SA_JSON.strip():
        raise GSCError(
            "Google credentials not configured. Set GSC_SA_JSON to a service "
            "account key JSON with the Search Console + Site Verification APIs "
            "enabled. IndexNow tools work without it."
        )
    from google.auth.transport.requests import Request as GoogleRequest
    from google.oauth2 import service_account

    with _creds_lock:
        if _creds is None:
            try:
                info = json.loads(GSC_SA_JSON)
            except json.JSONDecodeError as exc:
                raise GSCError(f"GSC_SA_JSON is not valid JSON: {exc}") from exc
            _creds = service_account.Credentials.from_service_account_info(
                info, scopes=SCOPES
            )
        if not _creds.valid:
            _creds.refresh(GoogleRequest())
        return _creds


def _g(method: str, url: str, *, json_body=None, params=None) -> dict:
    creds = _credentials()
    r = _client.request(
        method, url, json=json_body, params=params,
        headers={"Authorization": f"Bearer {creds.token}"},
    )
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message", r.text[:300])
        except Exception:  # noqa: BLE001
            msg = r.text[:300]
        raise GSCError(f"Google API {method} {url} -> HTTP {r.status_code}: {msg}")
    return r.json() if r.text.strip() else {}


def _site(site_url: str) -> str:
    """URL-encode a Search Console property id (URL-prefix or sc-domain:)."""
    s = (site_url or "").strip()
    if not s:
        raise ValueError("site_url is required, e.g. 'https://example.com/' or 'sc-domain:example.com'")
    return quote(s, safe="")


# --- MCP tools: status ------------------------------------------------------

@mcp.tool()
def gsc_status() -> dict:
    """Report whether Google credentials are configured and working.

    Returns {configured, service_account, sites_visible} — the service-account
    email is what you add as an owner if you verify a property manually, and
    sites_visible counts properties the account can currently see.
    """
    if not GSC_SA_JSON.strip():
        return {
            "configured": False,
            "hint": "Set GSC_SA_JSON to a service-account key JSON "
                    "(enable 'Google Search Console API' and 'Site Verification API'). "
                    "IndexNow tools work without it.",
        }
    creds = _credentials()
    sites = _g("GET", f"{WMX}/sites").get("siteEntry", [])
    return {
        "configured": True,
        "service_account": creds.service_account_email,
        "sites_visible": len(sites),
    }


# --- MCP tools: properties & verification -----------------------------------

@mcp.tool()
def list_sites() -> list[dict]:
    """List Search Console properties visible to the service account.

    Returns [{site_url, permission}]. An unverified property shows
    permission 'siteUnverifiedUser'.
    """
    entries = _g("GET", f"{WMX}/sites").get("siteEntry", [])
    return [
        {"site_url": e.get("siteUrl"), "permission": e.get("permissionLevel")}
        for e in entries
    ]


@mcp.tool()
def add_site(site_url: str) -> dict:
    """Add a property to Search Console (unverified until verify_site).

    site_url: 'https://example.com/' (URL-prefix) or 'sc-domain:example.com'
    (domain property — requires DNS verification, not automatable here).
    """
    _g("PUT", f"{WMX}/sites/{_site(site_url)}")
    return {"added": site_url, "next": "call verification_token, place it, then verify_site"}


@mcp.tool()
def verification_token(site_url: str, method: str = "FILE") -> dict:
    """Get the ownership-verification token for a URL-prefix property.

    method: FILE (host a google<token>.html file at the site root — the file
    body must be 'google-site-verification: <filename>') or META (add a
    <meta name="google-site-verification" content="<token>"> tag to the
    homepage <head>).

    Returns {method, token, instructions}. Place the token, then call
    verify_site with the same method.
    """
    m = (method or "FILE").strip().upper()
    if m not in ("FILE", "META"):
        raise ValueError("method must be FILE or META")
    body = {
        "verificationMethod": m,
        "site": {"type": "SITE", "identifier": site_url.strip()},
    }
    tok = _g("POST", f"{SV}/token", json_body=body).get("token", "")
    if m == "FILE":
        instructions = (
            f"Create {site_url.rstrip('/')}/{tok} containing exactly: "
            f"'google-site-verification: {tok}'"
        )
    else:
        instructions = (
            f'Add <meta name="google-site-verification" content="{tok}"> '
            f"to the homepage <head>."
        )
    return {"method": m, "token": tok, "instructions": instructions}


@mcp.tool()
def verify_site(site_url: str, method: str = "FILE") -> dict:
    """Complete ownership verification after the token is in place.

    On success the service account becomes a verified owner of the property
    and every other tool works for it. Returns the verified web resource.
    """
    m = (method or "FILE").strip().upper()
    body = {"site": {"type": "SITE", "identifier": site_url.strip()}}
    res = _g("POST", f"{SV}/webResource", params={"verificationMethod": m}, json_body=body)
    return {"verified": site_url, "resource_id": res.get("id"), "owners": res.get("owners")}


@mcp.tool()
def add_owner(site_url: str, email: str) -> dict:
    """Add a (Google-account) co-owner to a property this account verified.

    Use this to give a human account access to the Search Console UI/data
    for the property without touching the UI. `email` must be a Google
    account.
    """
    if not email or "@" not in email:
        raise ValueError("email must be a Google account address")
    # Find the web resource id for this site.
    items = _g("GET", f"{SV}/webResource").get("items", [])
    target = None
    for it in items:
        ident = (it.get("site") or {}).get("identifier", "")
        if ident.rstrip("/") == site_url.strip().rstrip("/"):
            target = it
            break
    if not target:
        raise GSCError(f"no verified web resource found for {site_url!r}; run verify_site first")
    owners = list({*(target.get("owners") or []), email})
    # webResource.id already arrives percent-encoded from Google (e.g.
    # "https%3A%2F%2Fexample.com%2F"). Encoding it again turns %3A into %253A
    # and the PUT 400s with "site ... of type SITE is invalid".
    rid = target["id"]
    res = _g("PUT", f"{SV}/webResource/{rid}", json_body={"id": target["id"], "site": target["site"], "owners": owners})
    return {"site": site_url, "owners": res.get("owners", owners)}


# --- MCP tools: sitemaps & analytics ----------------------------------------

@mcp.tool()
def submit_sitemap(site_url: str, sitemap_url: str) -> dict:
    """Submit (or resubmit) a sitemap for a verified property.

    sitemap_url: full URL, e.g. 'https://example.com/sitemap.xml'.
    """
    _g("PUT", f"{WMX}/sites/{_site(site_url)}/sitemaps/{quote(sitemap_url.strip(), safe='')}")
    return {"submitted": sitemap_url, "site": site_url}


@mcp.tool()
def list_sitemaps(site_url: str) -> list[dict]:
    """List sitemaps Google knows for a property, with status and counts."""
    maps = _g("GET", f"{WMX}/sites/{_site(site_url)}/sitemaps").get("sitemap", [])
    out = []
    for m in maps:
        contents = m.get("contents") or []
        out.append({
            "path": m.get("path"),
            "last_submitted": m.get("lastSubmitted"),
            "last_downloaded": m.get("lastDownloaded"),
            "errors": m.get("errors"),
            "warnings": m.get("warnings"),
            "urls_submitted": sum(int(c.get("submitted", 0)) for c in contents),
            "urls_indexed": sum(int(c.get("indexed", 0)) for c in contents),
        })
    return out


@mcp.tool()
def search_analytics(
    site_url: str,
    days: int = 28,
    dimensions: list[str] = ["query"],
    row_limit: int = 25,
) -> dict:
    """Query Search Console performance data (clicks, impressions, CTR, position).

    days: lookback window ending ~2 days ago (Search Console data lags ~2 days).
    dimensions: any of query, page, country, device, date (max 2 recommended).
    row_limit: 1-1000.

    Returns {rows: [{keys, clicks, impressions, ctr, position}], period}.
    """
    import datetime

    end = datetime.date.today() - datetime.timedelta(days=2)
    start = end - datetime.timedelta(days=max(1, int(days)))
    body = {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "dimensions": dimensions or ["query"],
        "rowLimit": max(1, min(int(row_limit), 1000)),
    }
    data = _g("POST", f"{WMX}/sites/{_site(site_url)}/searchAnalytics/query", json_body=body)
    rows = [
        {
            "keys": r.get("keys"),
            "clicks": r.get("clicks"),
            "impressions": r.get("impressions"),
            "ctr": round(r.get("ctr", 0) * 100, 2),
            "position": round(r.get("position", 0), 1),
        }
        for r in data.get("rows", [])
    ]
    return {"rows": rows, "period": f"{start} to {end}"}


@mcp.tool()
def inspect_url(site_url: str, url: str) -> dict:
    """Inspect one URL's Google index status (coverage, last crawl, canonical).

    site_url must be a verified property containing `url`.
    """
    body = {"inspectionUrl": url.strip(), "siteUrl": site_url.strip()}
    data = _g("POST", INSPECT, json_body=body)
    idx = (data.get("inspectionResult") or {}).get("indexStatusResult", {})
    return {
        "url": url,
        "verdict": idx.get("verdict"),
        "coverage_state": idx.get("coverageState"),
        "last_crawl": idx.get("lastCrawlTime"),
        "google_canonical": idx.get("googleCanonical"),
        "referring_urls": (idx.get("referringUrls") or [])[:5],
    }


# --- MCP tools: IndexNow (no Google credentials needed) ---------------------

@mcp.tool()
def submit_indexnow(urls: list[str], host: str = "", key: str = "") -> dict:
    """Submit URLs to IndexNow (Bing, DuckDuckGo, Yandex, Seznam). No Google
    credentials required.

    urls: up to 10,000 full URLs on one host.
    host/key: override the INDEXNOW_HOST / INDEXNOW_KEY defaults. The key file
    https://<host>/<key>.txt containing the key must already be live.
    """
    h = (host or INDEXNOW_HOST).strip()
    k = (key or INDEXNOW_KEY).strip()
    if not urls:
        raise ValueError("provide at least one url")
    if not h or not k:
        raise ValueError("host and key are required (or set INDEXNOW_HOST / INDEXNOW_KEY)")
    body = {
        "host": h,
        "key": k,
        "keyLocation": f"https://{h}/{k}.txt",
        "urlList": [u.strip() for u in urls][:10000],
    }
    r = _client.post(
        "https://api.indexnow.org/indexnow",
        json=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    ok = r.status_code in (200, 202)
    return {"status": r.status_code, "accepted": ok, "count": len(body["urlList"]),
            **({} if ok else {"error": r.text[:200]})}


# --- HTTP plumbing ----------------------------------------------------------

async def _healthz(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


class Gate(BaseHTTPMiddleware):
    """Bearer auth for the MCP endpoint only; everything else 404s.

    Non-/mcp paths (including OAuth discovery probes) return 404, not 401, so
    headless MCP clients don't attempt an interactive OAuth flow. /healthz
    stays open.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path == "/healthz":
            return await call_next(request)
        if path == "/mcp" or path.startswith("/mcp/"):
            if MCP_TOKEN and request.headers.get("authorization", "") != f"Bearer {MCP_TOKEN}":
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)
        return PlainTextResponse("not found", status_code=404)


app = mcp.streamable_http_app()
app.add_middleware(Gate)
app.router.routes.append(Route("/healthz", _healthz, methods=["GET"]))


if __name__ == "__main__":
    import logging

    import uvicorn

    logging.basicConfig(level=logging.INFO)
    if not MCP_TOKEN:
        logging.getLogger("gsc-mcp").warning("MCP_TOKEN unset; endpoint UNAUTHENTICATED")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
