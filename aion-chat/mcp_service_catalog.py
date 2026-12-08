"""Service names are stable, actor accounts are private connection choices.
No credential inspection beyond an exact known hostname; no config migration.
"""
from urllib.parse import urlsplit

KNOWN_SERVICES = {"toy.cedarstar.org":"4399", "aisay.top":"AISay", "galatea.abysslumina.com":"花园论坛"}


def normalize(name):
    return " ".join(str(name or "").split()).casefold()


def known_service(url):
    try:
        parts = urlsplit(str(url or ""))
        return KNOWN_SERVICES.get(parts.hostname, "") if parts.scheme in ("http", "https") else ""
    except ValueError:
        return ""


def service_name(server):
    label = str(server.get("service_name") or known_service(server.get("url")) or server["name"]).strip()
    # Do not merge an unrelated legacy connection just because its old name
    # collides with a known service. Owner can still manage its exact connection.
    if normalize(label) in {normalize(v) for v in KNOWN_SERVICES.values()} and normalize(label) != normalize(known_service(server.get("url"))):
        return label + "-独立连接"
    return label


def groups(servers):
    result = {}
    for server in servers:
        if server.get("visible", True) is False or server.get("type", "http") not in ("http", "sse"):
            continue
        label = service_name(server)
        key = normalize(label)
        if key:
            result.setdefault(key, (label, []))[1].append(server)
    return result


def allowed(server, actor):
    owners = server.get("actors") or []
    return not owners or actor in owners


def select(rows, actor, *, autonomy_only=False):
    """Never borrow another actor's account or silently replace a disabled/ambiguous dedicated one."""
    dedicated = [r for r in rows if set(r.get("actors") or []) == {actor}]
    shared = [r for r in rows if allowed(r, actor) and r not in dedicated]
    candidates = dedicated or shared
    if not candidates:
        return None, "missing"
    enabled = [r for r in candidates if r.get("enabled", True)]
    if not enabled:
        return None, "disabled"
    if len(enabled) != 1:
        return None, "ambiguous"
    chosen = enabled[0]
    if autonomy_only and not chosen.get("autonomy", False):
        return None, "disabled"
    return chosen, "ready"


def resolve(servers, actor, wanted, *, legacy=True):
    """Canonical service names take priority over old concrete aliases."""
    key = normalize(wanted)
    catalog = groups(servers)
    if key in catalog:
        return select(catalog[key][1], actor)
    if legacy:
        matches = [r for r in servers if normalize(r.get("name")) == key
                   and allowed(r, actor) and r.get("type", "http") in ("http", "sse")]
        if len(matches) > 1:
            return None, "ambiguous"
        if matches:
            return (matches[0], "ready") if matches[0].get("enabled", True) else (None, "disabled")
    return None, "missing"


def directory(servers, actor, *, autonomy_only=False):
    out = []
    for label, rows in groups(servers).values():
        chosen, state = select(rows, actor, autonomy_only=autonomy_only)
        if state == "ready":
            out.append((label, chosen))
    return out
