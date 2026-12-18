#!/usr/bin/env python3
"""Zero-key primary-source OSINT probe and URL source-lineage deduplicator.

Pure Python standard library — zero external dependencies.
Strictly queries public, lawful authoritative endpoints (IANA RDAP, DNS-over-HTTPS,
crt.sh Certificate Transparency, RIPEstat, Wayback Machine CDX, GLEIF LEI, Wikidata).
Blocks private/loopback/internal targets (SSRF guard) and never touches breach dumps,
credentials, private accounts, or biometric services.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

USER_AGENT = "RZK-The-Hunter/2.0 (+https://github.com/shoyann/RZK-The-Hunter; public-source OSINT)"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
PRIVATE_TLDS = {"local", "localhost", "internal", "lan", "home", "corp", "intranet", "arpa"}
TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid",
    "igshid", "igsh", "si", "s", "t", "ref", "ref_src", "ref_url", "spm",
    "feature", "share", "ved", "usg", "ei", "source", "amp",
}
ARCHIVE_HOSTS = {"web.archive.org", "archive.is", "archive.today", "archive.ph", "archive.md", "archive.li"}


def validate_public_domain(raw: str) -> str:
    domain = raw.strip().lower().rstrip(".")
    if "://" in domain:
        domain = urlparse(domain).hostname or ""
    domain = domain.strip().lower().rstrip(".")
    if not DOMAIN_RE.fullmatch(domain):
        raise ValueError(f"Invalid public domain name: {raw!r}")
    tld = domain.rsplit(".", 1)[-1]
    if tld in PRIVATE_TLDS:
        raise ValueError(f"Refusing non-public/internal domain: {domain!r}")
    return domain


def validate_public_ip(raw: str) -> str:
    addr = ipaddress.ip_address(raw.strip())
    if not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast:
        raise ValueError(f"Refusing non-global/private IP address: {raw!r}")
    return str(addr)


def _cache_read(cache_dir: Path | None, key: str, ttl: int) -> tuple[Any, str, int] | None:
    if cache_dir is None or ttl <= 0:
        return None
    target = cache_dir / f"{key}.json"
    try:
        st = target.stat()
        if time.time() - st.st_mtime > ttl:
            return None
        blob = json.loads(target.read_text(encoding="utf-8"))
        return blob["payload"], blob["sha256"], int(blob.get("status", 200))
    except (OSError, KeyError, ValueError, TypeError):
        return None


def _cache_write(cache_dir: Path | None, key: str, payload: Any, sha: str, status: int) -> None:
    if cache_dir is None:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"{key}.json"
        fd, tmp_name = tempfile.mkstemp(prefix=".probe-cache-", dir=cache_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_text(
                json.dumps({"sha256": sha, "status": status, "payload": payload}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_path, target)
        finally:
            tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


def fetch_json(
    url: str,
    timeout: int = 15,
    extra_headers: dict[str, str] | None = None,
    cache_dir: Path | None = None,
    cache_ttl: int = 3600,
) -> tuple[Any, str, int]:
    cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    cached = _cache_read(cache_dir, cache_key, cache_ttl)
    if cached is not None:
        return cached
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = Request(url, headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        raw = resp.read(MAX_RESPONSE_BYTES)
    digest = hashlib.sha256(raw).hexdigest()
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    _cache_write(cache_dir, cache_key, payload, digest, status)
    return payload, digest, status


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _format_cdx_ts(ts: str) -> str:
    if len(ts) == 14 and ts.isdigit():
        return f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}T{ts[8:10]}:{ts[10:12]}:{ts[12:14]}Z"
    return ts


def query_wayback_cdx(
    target: str,
    from_date: str | None = None,
    to_date: str | None = None,
    match_type: str = "exact",
    status_filter: str | None = "200",
    collapse: str = "digest",
    limit: int = 25,
    timeout: int = 20,
    cache_dir: Path | None = None,
    cache_ttl: int = 3600,
) -> dict[str, Any]:
    if match_type not in {"exact", "prefix", "host", "domain"}:
        raise ValueError("match_type must be exact, prefix, host, or domain")
    if not (1 <= limit <= 200):
        raise ValueError("--limit must be between 1 and 200")
    for label, val in (("from_date", from_date), ("to_date", to_date)):
        if val is not None and not re.fullmatch(r"\d{4,14}", val):
            raise ValueError(f"{label} must be digits YYYY[MM[DD[hhmmss]]], got {val!r}")

    params: list[tuple[str, str]] = [
        ("url", target.strip()),
        ("output", "json"),
        ("matchType", match_type),
        ("fl", "timestamp,original,mimetype,statuscode,digest,length"),
        ("limit", str(limit)),
    ]
    if from_date:
        params.append(("from", from_date))
    if to_date:
        params.append(("to", to_date))
    if status_filter and status_filter.lower() != "any":
        params.append(("filter", f"statuscode:{status_filter}"))
    if collapse and collapse.lower() != "none":
        params.append(("collapse", collapse))

    url = "https://web.archive.org/cdx/search/cdx?" + urlencode(params)
    if cache_dir is not None:
        data, sha, status = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
    else:
        data, sha, status = fetch_json(url, timeout=timeout)
    if not isinstance(data, list) or len(data) <= 1:
        captures = []
    else:
        header = data[0]
        captures = []
        for row in data[1:]:
            rec = dict(zip(header, row))
            ts = rec.get("timestamp", "")
            orig = rec.get("original", "")
            captures.append({
                "timestamp": ts,
                "iso_utc": _format_cdx_ts(ts),
                "original": orig,
                "mimetype": rec.get("mimetype", ""),
                "statuscode": rec.get("statuscode", ""),
                "digest": rec.get("digest", ""),
                "length": rec.get("length", ""),
                "archive_url": f"https://web.archive.org/web/{ts}/{orig}",
                "raw_archive_url": f"https://web.archive.org/web/{ts}id_/{orig}",
            })
    return {
        "schema_version": 1,
        "operation": "wayback_cdx",
        "accessed_utc": _now_iso(),
        "query_url": url,
        "http_status": status,
        "response_sha256": sha,
        "target": target.strip(),
        "match_type": match_type,
        "capture_count": len(captures),
        "earliest_utc": captures[0]["iso_utc"] if captures else None,
        "latest_utc": captures[-1]["iso_utc"] if captures else None,
        "captures": captures,
        "note": "Archive capture time is not event/creation time; inspect the archived page directly.",
    }


def _probe_rdap_domain(domain: str, timeout: int, cache_dir: Path | None = None, cache_ttl: int = 3600) -> dict[str, Any]:
    url = f"https://rdap.org/domain/{quote(domain)}"
    data, sha, status = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
    events = {e.get("eventAction"): e.get("eventDate") for e in data.get("events", []) if isinstance(e, dict)}
    nameservers = sorted({
        ns.get("ldhName", "").lower() for ns in data.get("nameservers", []) if isinstance(ns, dict) and ns.get("ldhName")
    })
    registrar = None
    for ent in data.get("entities", []):
        if isinstance(ent, dict) and "registrar" in (ent.get("roles") or []):
            vcard = ent.get("vcardArray")
            if isinstance(vcard, list) and len(vcard) == 2:
                for field in vcard[1]:
                    if isinstance(field, list) and field and field[0] == "fn" and len(field) >= 4:
                        registrar = str(field[3])
                        break
    return {
        "ok": True,
        "source_url": url,
        "http_status": status,
        "response_sha256": sha,
        "handle": data.get("handle"),
        "ldh_name": data.get("ldhName"),
        "status": data.get("status", []),
        "registrar": registrar,
        "events": events,
        "nameservers": nameservers,
    }


def _probe_doh(domain: str, timeout: int, cache_dir: Path | None = None, cache_ttl: int = 3600) -> dict[str, Any]:
    """Query all 8 authoritative DNS record types concurrently (8x faster than serial)."""
    queries = [
        (rtype, f"https://dns.google/resolve?name={quote(domain)}&type={rtype}")
        for rtype in ("A", "AAAA", "NS", "MX", "TXT", "CAA", "SOA")
    ] + [
        ("_dmarc.TXT", f"https://dns.google/resolve?name={quote('_dmarc.' + domain)}&type=TXT"),
    ]
    records: dict[str, list[str]] = {}
    errors: dict[str, str] = {}

    def _one(label: str, url: str) -> tuple[str, list[str] | None, str | None]:
        try:
            data, _, _ = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
            answers = [str(ans.get("data", "")) for ans in data.get("Answer", []) if isinstance(ans, dict)]
            return label, answers, None
        except Exception as exc:
            return label, None, str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(queries)) as pool:
        futs = [pool.submit(_one, label, url) for label, url in queries]
        for fut in concurrent.futures.as_completed(futs):
            label, answers, err = fut.result()
            if err is not None:
                if label != "_dmarc.TXT":
                    errors[label] = err
            elif answers:
                records[label] = answers

    return {
        "ok": bool(records) or not errors,
        "source_url": f"https://dns.google/resolve?name={quote(domain)}",
        "records": records,
        "errors": errors or None,
    }


def _probe_crtsh(domain: str, timeout: int, cache_dir: Path | None = None, cache_ttl: int = 3600) -> dict[str, Any]:
    url = f"https://crt.sh/?q={quote('%.' + domain)}&output=json"
    data, sha, status = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
    if not isinstance(data, list):
        return {"ok": False, "source_url": url, "error": "Unexpected non-list crt.sh response"}
    subdomains: set[str] = set()
    issuers: set[str] = set()
    not_befores: list[str] = []
    not_afters: list[str] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        nv = str(row.get("name_value", ""))
        for line in nv.splitlines():
            host = line.strip().lower().lstrip("*.")
            if host and (host == domain or host.endswith("." + domain)):
                subdomains.add(host)
        if row.get("issuer_name"):
            issuers.add(str(row["issuer_name"]))
        if row.get("not_before"):
            not_befores.append(str(row["not_before"]))
        if row.get("not_after"):
            not_afters.append(str(row["not_after"]))
    return {
        "ok": True,
        "source_url": url,
        "http_status": status,
        "response_sha256": sha,
        "cert_entries": len(data),
        "earliest_not_before": min(not_befores) if not_befores else None,
        "latest_not_after": max(not_afters) if not_afters else None,
        "distinct_subdomains_count": len(subdomains),
        "subdomains_sample": sorted(subdomains)[:100],
        "issuers_sample": sorted(issuers)[:15],
    }


def _probe_tls_leaf(domain: str, timeout: int) -> dict[str, Any]:
    # Verify resolved IP is strictly public before connecting (SSRF protection)
    infos = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
    for _fam, _type, _proto, _canon, sockaddr in infos:
        validate_public_ip(sockaddr[0])
    ctx = ssl.create_default_context()
    with socket.create_connection((domain, 443), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
            cert = ssock.getpeercert() or {}
            der = ssock.getpeercert(binary_form=True) or b""
    sans = sorted({val for typ, val in cert.get("subjectAltName", ()) if typ == "DNS"})
    subject = {k: v for rdn in cert.get("subject", ()) for k, v in rdn}
    issuer = {k: v for rdn in cert.get("issuer", ()) for k, v in rdn}
    return {
        "ok": True,
        "subject": subject,
        "issuer": issuer,
        "not_before": cert.get("notBefore"),
        "not_after": cert.get("notAfter"),
        "san_count": len(sans),
        "san_sample": sans[:50],
        "cert_sha256": hashlib.sha256(der).hexdigest() if der else None,
    }


def probe_domain(
    domain: str,
    include_crt: bool = True,
    include_tls: bool = True,
    timeout: int = 12,
    crt_timeout: int = 10,
    cache_dir: Path | None = None,
    cache_ttl: int = 3600,
) -> dict[str, Any]:
    clean = validate_public_domain(domain)
    t0 = time.perf_counter()
    tasks: dict[str, Any] = {
        "rdap": lambda: _probe_rdap_domain(clean, timeout, cache_dir, cache_ttl),
        "dns": lambda: _probe_doh(clean, timeout, cache_dir, cache_ttl),
    }
    if include_crt:
        tasks["crtsh"] = lambda: _probe_crtsh(clean, crt_timeout, cache_dir, cache_ttl)
    if include_tls:
        tasks["tls"] = lambda: _probe_tls_leaf(clean, min(timeout, 8))

    results: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:
                results[name] = {"ok": False, "error": str(exc)}

    return {
        "schema_version": 1,
        "operation": "domain_probe",
        "domain": clean,
        "accessed_utc": _now_iso(),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "sources": results,
    }


def probe_ip(raw_ip: str, timeout: int = 15, cache_dir: Path | None = None, cache_ttl: int = 3600) -> dict[str, Any]:
    ip = validate_public_ip(raw_ip)

    def _get(url: str) -> dict[str, Any]:
        try:
            data, sha, status = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
            return {"ok": True, "source_url": url, "http_status": status, "response_sha256": sha, "data": data}
        except Exception as exc:
            return {"ok": False, "source_url": url, "error": str(exc)}

    urls = {
        "ripestat_network_info": f"https://stat.ripe.net/data/network-info/data.json?resource={quote(ip)}",
        "ripestat_reverse_dns": f"https://stat.ripe.net/data/reverse-dns-ip/data.json?resource={quote(ip)}",
        "rdap_ip": f"https://rdap.org/ip/{quote(ip)}",
    }
    raw: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = {pool.submit(_get, u): k for k, u in urls.items()}
        for fut in concurrent.futures.as_completed(futs):
            raw[futs[fut]] = fut.result()

    net_data = (raw.get("ripestat_network_info", {}).get("data") or {}).get("data") or {}
    rdns_data = (raw.get("ripestat_reverse_dns", {}).get("data") or {}).get("data") or {}
    rdap_data = raw.get("rdap_ip", {}).get("data") or {}
    return {
        "schema_version": 1,
        "operation": "ip_probe",
        "ip": ip,
        "accessed_utc": _now_iso(),
        "summary": {
            "asns": net_data.get("asns", []),
            "prefix": net_data.get("prefix"),
            "reverse_dns": rdns_data.get("result", []),
            "rdap_name": rdap_data.get("name"),
            "rdap_country": rdap_data.get("country"),
            "rdap_handle": rdap_data.get("handle"),
        },
        "provenance": {
            k: {kk: vv for kk, vv in v.items() if kk != "data"} for k, v in raw.items()
        },
    }


def probe_entity(
    query: str,
    source: str = "all",
    limit: int = 10,
    timeout: int = 15,
    cache_dir: Path | None = None,
    cache_ttl: int = 3600,
) -> dict[str, Any]:
    q = query.strip()
    if not q:
        raise ValueError("Entity query cannot be empty")
    if source not in {"all", "gleif", "wikidata"}:
        raise ValueError("--source must be all, gleif, or wikidata")
    if not (1 <= limit <= 30):
        raise ValueError("--limit must be between 1 and 30")

    def _gleif() -> dict[str, Any]:
        url = f"https://api.gleif.org/api/v1/lei-records?filter%5Bfulltext%5D={quote(q)}&page%5Bsize%5D={limit}"
        data, sha, status = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
        rows = []
        for item in data.get("data", []):
            attrs = item.get("attributes") or {}
            ent = attrs.get("entity") or {}
            reg = attrs.get("registration") or {}
            addr = ent.get("legalAddress") or {}
            rows.append({
                "lei": item.get("id"),
                "legal_name": (ent.get("legalName") or {}).get("name"),
                "other_names": [n.get("name") for n in ent.get("otherNames", []) if isinstance(n, dict) and n.get("name")],
                "jurisdiction": ent.get("jurisdiction"),
                "status": ent.get("status"),
                "registration_id": (ent.get("registeredAs")),
                "legal_city": addr.get("city"),
                "legal_country": addr.get("country"),
                "initial_registration": reg.get("initialRegistrationDate"),
                "source_url": f"https://search.gleif.org/#/record/{item.get('id')}",
            })
        return {"ok": True, "source_url": url, "http_status": status, "response_sha256": sha, "records": rows}

    def _wikidata() -> dict[str, Any]:
        url = (
            "https://www.wikidata.org/w/api.php?"
            + urlencode({"action": "wbsearchentities", "search": q, "language": "en", "format": "json", "limit": str(limit)})
        )
        data, sha, status = fetch_json(url, timeout=timeout, cache_dir=cache_dir, cache_ttl=cache_ttl)
        rows = [
            {
                "qid": item.get("id"),
                "label": item.get("label"),
                "description": item.get("description"),
                "aliases": item.get("aliases", []),
                "concept_uri": item.get("concepturi"),
            }
            for item in data.get("search", [])
        ]
        return {"ok": True, "source_url": url, "http_status": status, "response_sha256": sha, "records": rows}

    tasks = {}
    if source in {"all", "gleif"}:
        tasks["gleif"] = _gleif
    if source in {"all", "wikidata"}:
        tasks["wikidata"] = _wikidata

    out_sources: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks.items()}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                out_sources[name] = fut.result()
            except Exception as exc:
                out_sources[name] = {"ok": False, "error": str(exc)}

    return {
        "schema_version": 1,
        "operation": "entity_probe",
        "query": q,
        "accessed_utc": _now_iso(),
        "sources": out_sources,
    }


def canonicalize_url(raw_url: str) -> dict[str, str]:
    """Strip tracking params, AMP/mobile wrappers, and archive wrappers to reveal source lineage."""
    url = raw_url.strip()
    if not url:
        raise ValueError("URL cannot be empty")
    if "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    wrapper = None

    # Unwrap Wayback Machine wrapper URLs: /web/20090601000000id_/https://...
    if host == "web.archive.org":
        m = re.match(r"^/web/\d+(?:[a-z_]+)?/(https?://.+)$", path + (f"?{parsed.query}" if parsed.query else ""))
        if m:
            wrapper = "wayback_archive"
            inner = canonicalize_url(m.group(1))
            inner["wrapper"] = wrapper
            inner["original_input"] = raw_url
            return inner
    elif host in ARCHIVE_HOSTS:
        wrapper = host

    # Normalize host (strip www., m., mobile., amp.)
    norm_host = re.sub(r"^(?:www|m|mobile|amp)\.", "", host)
    # Strip trailing /amp or /amp/
    norm_path = re.sub(r"/amp/?$", "", path) or "/"
    if norm_path != "/" and norm_path.endswith("/"):
        norm_path = norm_path.rstrip("/")

    # Strip tracking query parameters
    kept_q = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    kept_q.sort()
    canon = urlunparse(("https", norm_host, norm_path, "", urlencode(kept_q), ""))

    # Approximate registered root domain (last 2 labels, or 3 for common ccSLDs like .co.uk/.gov.uk/.com.cn)
    labels = norm_host.split(".")
    if len(labels) >= 3 and labels[-2] in {"co", "gov", "org", "ac", "edu", "com", "net"} and len(labels[-1]) == 2:
        root_domain = ".".join(labels[-3:])
    elif len(labels) >= 2:
        root_domain = ".".join(labels[-2:])
    else:
        root_domain = norm_host

    return {
        "original_input": raw_url,
        "canonical_url": canon,
        "normalized_host": norm_host,
        "root_domain": root_domain,
        "wrapper": wrapper or "direct",
    }


def analyze_url_lineage(urls: list[str]) -> dict[str, Any]:
    if not urls:
        raise ValueError("Provide at least one URL")
    items = [canonicalize_url(u) for u in urls]
    by_canon: dict[str, list[str]] = {}
    by_root: dict[str, list[str]] = {}
    for item in items:
        by_canon.setdefault(item["canonical_url"], []).append(item["original_input"])
        by_root.setdefault(item["root_domain"], []).append(item["original_input"])

    collapsed = [
        {"canonical_url": k, "count": len(v), "inputs": v}
        for k, v in by_canon.items() if len(v) > 1
    ]
    return {
        "schema_version": 1,
        "operation": "url_lineage_audit",
        "total_urls": len(urls),
        "unique_canonical_urls": len(by_canon),
        "unique_root_domains": len(by_root),
        "duplicate_canonical_clusters": collapsed,
        "host_clusters": {k: len(v) for k, v in sorted(by_root.items())},
        "items": items,
        "warning": (
            f"{len(urls)} URLs collapse to {len(by_canon)} canonical URL(s) across {len(by_root)} root domain(s); "
            "remember that separate domains can still share one syndicated source lineage."
            if len(by_canon) < len(urls) or len(by_root) < len(urls)
            else None
        ),
    }


def export_ledger_jsonl(result: dict[str, Any], out_path: Path) -> int:
    """Convert probe results into JSONL rows compatible with scripts/evidence_ledger.py add-batch."""
    rows: list[dict[str, str]] = []
    op = result.get("operation")
    accessed = result.get("accessed_utc", _now_iso())

    if op == "wayback_cdx":
        rows.append({
            "claim": f"Wayback CDX returned {result['capture_count']} capture(s) for {result['target']} (earliest={result['earliest_utc']}, latest={result['latest_utc']})",
            "label": "verified fact" if result["capture_count"] > 0 else "unknown",
            "confidence": "high" if result["capture_count"] > 0 else "low",
            "source_url": result["query_url"],
            "source_title": f"Wayback CDX index for {result['target']}",
            "publisher": "Internet Archive Wayback Machine",
            "source_type": "primary-authoritative",
            "accessed_at": accessed,
            "supporting_note": f"response_sha256={result['response_sha256']}",
        })
    elif op == "domain_probe":
        domain = result["domain"]
        sources = result.get("sources", {})
        if sources.get("rdap", {}).get("ok"):
            r = sources["rdap"]
            rows.append({
                "claim": f"RDAP for {domain}: registrar={r.get('registrar')}, events={r.get('events')}, ns={r.get('nameservers')}",
                "label": "verified fact",
                "confidence": "high",
                "source_url": r["source_url"],
                "source_title": f"IANA RDAP record for {domain}",
                "publisher": "IANA / Authoritative RDAP",
                "source_type": "primary-authoritative",
                "accessed_at": accessed,
                "supporting_note": f"response_sha256={r.get('response_sha256', '')}",
            })
        if sources.get("dns", {}).get("ok"):
            d = sources["dns"]
            rows.append({
                "claim": f"DoH DNS for {domain}: types={sorted(d.get('records', {}).keys())}",
                "label": "verified fact",
                "confidence": "high",
                "source_url": d["source_url"],
                "source_title": f"DNS-over-HTTPS resolution for {domain}",
                "publisher": "Google Public DNS (DoH)",
                "source_type": "primary-authoritative",
                "accessed_at": accessed,
                "supporting_note": json.dumps(d.get("records", {}), ensure_ascii=False)[:500],
            })
        if sources.get("crtsh", {}).get("ok"):
            c = sources["crtsh"]
            rows.append({
                "claim": f"CT logs for {domain}: {c['cert_entries']} entries, {c['distinct_subdomains_count']} subdomains, earliest={c['earliest_not_before']}",
                "label": "verified fact",
                "confidence": "high",
                "source_url": c["source_url"],
                "source_title": f"Certificate Transparency log search for {domain}",
                "publisher": "crt.sh / Certificate Transparency",
                "source_type": "primary-authoritative",
                "accessed_at": accessed,
                "supporting_note": f"response_sha256={c.get('response_sha256', '')}",
            })
    if rows:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return len(rows)


def _add_cache_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--cache-dir", type=Path, help="optional local disk TTL cache directory")
    subparser.add_argument("--cache-ttl", type=int, default=3600, help="cache TTL in seconds (default: 3600)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_wb = sub.add_parser("wayback-cdx", help="query Wayback Machine CDX API for historical captures")
    p_wb.add_argument("target", help="URL or domain e.g. example.org/prices")
    p_wb.add_argument("--from", dest="from_date", help="start YYYY[MM[DD]]")
    p_wb.add_argument("--to", dest="to_date", help="end YYYY[MM[DD]]")
    p_wb.add_argument("--match", default="exact", choices=("exact", "prefix", "host", "domain"))
    p_wb.add_argument("--status", default="200", help="HTTP status filter or 'any' (default: 200)")
    p_wb.add_argument("--collapse", default="digest", help="CDX collapse field e.g. digest, timestamp:6, none")
    p_wb.add_argument("--limit", type=int, default=25)
    p_wb.add_argument("--timeout", type=int, default=20)
    p_wb.add_argument("--ledger-jsonl", type=Path, help="export evidence_ledger add-batch JSONL")
    _add_cache_args(p_wb)

    p_dom = sub.add_parser("domain", help="concurrent authoritative RDAP + DoH DNS + crt.sh CT + TLS leaf cert probe")
    p_dom.add_argument("domain")
    p_dom.add_argument("--no-crt", action="store_true")
    p_dom.add_argument("--no-tls", action="store_true")
    p_dom.add_argument("--timeout", type=int, default=12)
    p_dom.add_argument("--crt-timeout", type=int, default=10, help="independent crt.sh timeout so CT lag cannot stall RDAP/DNS")
    p_dom.add_argument("--ledger-jsonl", type=Path, help="export evidence_ledger add-batch JSONL")
    _add_cache_args(p_dom)

    p_ip = sub.add_parser("ip", help="query RIPEstat ASN/prefix/rDNS and IANA RDAP for a public IP")
    p_ip.add_argument("ip")
    p_ip.add_argument("--timeout", type=int, default=15)
    _add_cache_args(p_ip)

    p_ent = sub.add_parser("entity", help="query GLEIF LEI and Wikidata public entity registries")
    p_ent.add_argument("query")
    p_ent.add_argument("--source", default="all", choices=("all", "gleif", "wikidata"))
    p_ent.add_argument("--limit", type=int, default=10)
    p_ent.add_argument("--timeout", type=int, default=15)
    _add_cache_args(p_ent)

    p_lin = sub.add_parser("url-lineage", help="offline URL canonicalization and archive/tracking lineage deduplication")
    p_lin.add_argument("urls", nargs="+")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "wayback-cdx":
            res = query_wayback_cdx(
                args.target, args.from_date, args.to_date, args.match,
                args.status, args.collapse, args.limit, args.timeout,
                args.cache_dir, args.cache_ttl,
            )
            if args.ledger_jsonl:
                res["ledger_rows_exported"] = export_ledger_jsonl(res, args.ledger_jsonl)
        elif args.command == "domain":
            res = probe_domain(
                args.domain, not args.no_crt, not args.no_tls,
                args.timeout, args.crt_timeout, args.cache_dir, args.cache_ttl,
            )
            if args.ledger_jsonl:
                res["ledger_rows_exported"] = export_ledger_jsonl(res, args.ledger_jsonl)
        elif args.command == "ip":
            res = probe_ip(args.ip, args.timeout, args.cache_dir, args.cache_ttl)
        elif args.command == "entity":
            res = probe_entity(args.query, args.source, args.limit, args.timeout, args.cache_dir, args.cache_ttl)
        elif args.command == "url-lineage":
            res = analyze_url_lineage(args.urls)
        else:
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, RuntimeError, OSError, HTTPError, URLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
