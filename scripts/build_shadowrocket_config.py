#!/usr/bin/env python3
"""Generate a native Shadowrocket config from META.yaml plus the bundled module.

META.yaml is the single source of truth for routing/policy/DNS/hosts. The
existing All-in-One.sgmodule is treated as an intermediate build artifact and
is flattened into the final config, with module arguments resolved to their
current default values.
"""
from __future__ import annotations

import ipaddress
import re
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / "META.yaml"
MODULE = ROOT / "Shadowrocket/Modules/All-in-One.sgmodule"
RULE_DIR = ROOT / "Shadowrocket/Rules"
OUTPUT = ROOT / "Shadowrocket/Shadowrocket.conf"

RAW_BASE = "https://raw.githubusercontent.com/styxiik/myrules/main"
UPDATE_URL = f"{RAW_BASE}/Shadowrocket/Shadowrocket.conf"
SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*$")
PLACEHOLDER_RE = re.compile(r"\{\{\{([^}]+)\}\}\}")
RULE_PREFIXES = {
    "DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "DOMAIN-WILDCARD",
    "USER-AGENT", "URL-REGEX", "IP-CIDR", "IP-CIDR6", "IP-ASN",
    "GEOIP", "DST-PORT", "SRC-PORT", "PROTOCOL", "AND", "OR", "NOT",
}


def fetch_text(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "styxiik-myrules-shadowrocket-config/1.0"},
    )
    with urllib.request.urlopen(req, timeout=45) as response:
        return response.read().decode("utf-8-sig")


def parse_module(text: str) -> tuple[dict[str, str], OrderedDict[str, list[str]]]:
    defaults: dict[str, str] = {}
    sections: OrderedDict[str, list[str]] = OrderedDict()
    current: str | None = None

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if line.startswith("#!arguments="):
            value = line.split("=", 1)[1].strip()
            for item in value.split(","):
                if ":" in item:
                    key, default = item.split(":", 1)
                    defaults[key.strip()] = default.strip()
            continue
        m = SECTION_RE.match(line.strip())
        if m:
            current = m.group(1).strip()
            sections.setdefault(current, [])
            continue
        if current is not None and line.strip():
            sections[current].append(line)

    return defaults, sections


def resolve_module_arguments(line: str, defaults: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in defaults:
            raise RuntimeError(f"Module placeholder has no default value: {key}")
        return defaults[key]
    line = PLACEHOLDER_RE.sub(repl, line)
    # %APPEND% / %INSERT% are module merge directives. Once the module is
    # flattened into the standalone main config there is nothing to merge
    # with, so emit the underlying value as ordinary config syntax.
    line = re.sub(r"(=\s*)%(?:APPEND|INSERT)%\s*", r"\1", line)
    return line


def provider_items(provider: dict[str, Any]) -> list[str]:
    if provider.get("type") == "inline":
        raw = provider.get("payload", [])
        return [str(x).strip() for x in raw if str(x).strip()]

    url = provider.get("url")
    if not url:
        raise RuntimeError(f"HTTP/file provider without usable url: {provider}")

    url_s = str(url)
    own_prefixes = (
        "https://raw.githubusercontent.com/styxiik/myrules/main/",
    )
    local_text: str | None = None
    for prefix in own_prefixes:
        if url_s.startswith(prefix):
            rel = url_s[len(prefix):]
            local_path = ROOT / rel
            if local_path.exists():
                local_text = local_path.read_text(encoding="utf-8")
            break
    text = local_text if local_text is not None else fetch_text(url_s)

    try:
        obj = yaml.safe_load(text)
    except yaml.YAMLError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("payload"), list):
        return [str(x).strip() for x in obj["payload"] if str(x).strip()]
    if isinstance(obj, list):
        return [str(x).strip() for x in obj if str(x).strip()]

    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line == "payload:":
            continue
        if line.startswith("-"):
            line = line[1:].strip().strip("'\"")
        if line:
            out.append(line)
    return out


def normalize_typed_rule(item: str, force_no_resolve: bool) -> str:
    item = item.strip().strip("'\"")
    parts = [p.strip() for p in item.split(",")]
    if not parts:
        return item
    typ = parts[0].upper()
    if typ == "NETWORK" and len(parts) >= 2:
        parts[0] = "PROTOCOL"
    if parts[0].upper() == "IP-CIDR" and len(parts) >= 2 and ":" in parts[1]:
        parts[0] = "IP-CIDR6"
    if force_no_resolve and parts[0].upper() in {"IP-CIDR", "IP-CIDR6", "GEOIP", "IP-ASN"}:
        if not any(p.lower() == "no-resolve" for p in parts[2:]):
            parts.append("no-resolve")
    return ",".join(parts)


def convert_provider_item(item: str, behavior: str, force_no_resolve: bool) -> str:
    item = item.strip().strip("'\"")
    if not item:
        return ""

    head = item.split(",", 1)[0].upper()
    if head == "PROCESS-NAME":
        return ""
    if head in RULE_PREFIXES or head == "NETWORK":
        return normalize_typed_rule(item, force_no_resolve)

    if behavior == "ipcidr":
        try:
            network = ipaddress.ip_network(item, strict=False)
            typ = "IP-CIDR6" if network.version == 6 else "IP-CIDR"
            suffix = ",no-resolve" if force_no_resolve else ""
            return f"{typ},{item}{suffix}"
        except ValueError:
            raise RuntimeError(f"Invalid ipcidr provider entry: {item}")

    if item.startswith("+."):
        return f"DOMAIN-SUFFIX,{item[2:]}"
    if item.startswith("."):
        return f"DOMAIN-WILDCARD,*{item}"
    if "*" in item or "?" in item:
        return f"DOMAIN-WILDCARD,{item}"
    return f"DOMAIN,{item}"


def referenced_rule_sets(meta: dict[str, Any]) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for rule in meta.get("rules", []) or []:
        if not isinstance(rule, str) or not rule.startswith("RULE-SET,"):
            continue
        parts = [p.strip() for p in rule.split(",")]
        if len(parts) < 3:
            continue
        name = parts[1]
        force_no_resolve = any(p.lower() == "no-resolve" for p in parts[3:])
        out[name] = out.get(name, False) or force_no_resolve
    return out


def build_native_rule_sets(meta: dict[str, Any]) -> dict[str, str]:
    RULE_DIR.mkdir(parents=True, exist_ok=True)
    providers = meta.get("rule-providers", {}) or {}
    required = referenced_rule_sets(meta)
    urls: dict[str, str] = {}

    expected_files: set[Path] = set()
    for name, force_no_resolve in required.items():
        provider = providers.get(name)
        if not isinstance(provider, dict):
            raise RuntimeError(f"Referenced rule-provider not found: {name}")
        behavior = str(provider.get("behavior", "classical")).lower()
        items = provider_items(provider)
        converted: list[str] = []
        seen: set[str] = set()
        for item in items:
            line = convert_provider_item(item, behavior, force_no_resolve)
            if line and line not in seen:
                converted.append(line)
                seen.add(line)
        if not converted:
            raise RuntimeError(f"Converted provider is empty: {name}")

        path = RULE_DIR / f"{name}.list"
        path.write_text("\n".join(converted) + "\n", encoding="utf-8")
        expected_files.add(path)
        urls[name] = f"{RAW_BASE}/Shadowrocket/Rules/{name}.list"

    for stale in RULE_DIR.glob("*.list"):
        if stale not in expected_files:
            stale.unlink()
    return urls



def build_qx_domain_rules(source_name: str, target_name: str) -> None:
    """Convert native Shadowrocket domain rules to Quantumult X syntax."""
    source = RULE_DIR / source_name
    if not source.is_file():
        raise RuntimeError(f"Shadowrocket rule source missing during QX generation: {source_name}")

    types = {
        "DOMAIN": "host",
        "DOMAIN-SUFFIX": "host-suffix",
        "DOMAIN-WILDCARD": "host-wildcard",
        "DOMAIN-KEYWORD": "host-keyword",
    }
    converted: list[str] = []
    seen: set[str] = set()
    for raw in source.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        kind, sep, value = raw.partition(",")
        if not sep or kind not in types or not value.strip():
            raise RuntimeError(f"Unsupported {source_name} rule for Quantumult X: {raw}")
        rule = f"{types[kind]}, {value.strip()}"
        if rule not in seen:
            converted.append(rule)
            seen.add(rule)
    if not converted:
        raise RuntimeError(f"Quantumult X domain rule set is empty: {source_name}")
    target = ROOT / "QX" / target_name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(converted) + "\n", encoding="utf-8")
    print(f"Generated {target.relative_to(ROOT)} ({len(converted)} rules)")


def build_qx_ai_not_cn_rules() -> None:
    build_qx_domain_rules("AI-NotCN.list", "category-ai-!cn.list")


def proxy_groups(meta: dict[str, Any]) -> list[str]:
    providers = set((meta.get("proxy-providers", {}) or {}).keys())
    out: list[str] = []
    for group in meta.get("proxy-groups", []) or []:
        if not isinstance(group, dict) or not group.get("name"):
            continue
        name = str(group["name"])
        # TAILSCALE is reserved for Shadowrocket's native transport.
        # Keep the Mihomo group independent under a distinct name.
        if name == "Tailscale":
            name = "Tailnet-Select"
        typ = str(group.get("type", "select"))
        if typ not in {"select", "url-test", "fallback", "load-balance", "random"}:
            raise RuntimeError(f"Unsupported Shadowrocket proxy group type {typ!r} in {name}")
        fields: list[str] = [typ]
        fields.extend(str(x) for x in (group.get("proxies") or []))

        use = [str(x) for x in (group.get("use") or [])]
        if use:
            missing = [x for x in use if x not in providers]
            if missing:
                raise RuntimeError(f"Group {name} references missing proxy provider(s): {missing}")
            fields.extend(use)
            fields.append("use=true")

        if group.get("filter"):
            fields.append(f"policy-regex-filter={group['filter']}")
        if group.get("url") and typ in {"url-test", "fallback", "load-balance"}:
            fields.append(f"url={group['url']}")
        if group.get("interval") and typ in {"url-test", "fallback", "load-balance"}:
            fields.append(f"interval={group['interval']}")

        out.append(f"{name} = " + ",".join(fields))
    return out


def translate_meta_rule(rule: str, rule_urls: dict[str, str]) -> str | None:
    rule = rule.strip()
    if not rule:
        return None
    if rule.startswith(("SUB-RULE,", "PROCESS-NAME,")):
        return None
    if rule.startswith("RULE-SET,"):
        chunks = [p.strip() for p in rule.split(",")]
        if len(chunks) < 3:
            raise RuntimeError(f"Invalid RULE-SET line: {rule}")
        name, policy = chunks[1], chunks[2]
        if name not in rule_urls:
            raise RuntimeError(f"No generated Shadowrocket ruleset for {name}")
        return f"RULE-SET,{rule_urls[name]},{policy}"
    if rule.startswith("MATCH,"):
        return "FINAL," + rule.split(",", 1)[1]
    return re.sub(r"\(NETWORK,([^)]+)\)", r"(PROTOCOL,\1)", rule)


def shadowrocket_real_ip_filters(filters: list[Any]) -> list[str]:
    """Translate Mihomo fake-ip-filter syntax to Shadowrocket always-real-ip."""
    translated: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        value = value.strip()
        if value and value not in seen:
            translated.append(value)
            seen.add(value)

    for raw in filters:
        value = str(raw).strip()
        if value.startswith("+.") and len(value) > 2:
            # Mihomo "+.example.com" covers both the apex and subdomains.
            # Shadowrocket always-real-ip uses ordinary/wildcard host patterns.
            domain = value[2:].lstrip(".")
            add(domain)
            add("*." + domain)
        else:
            add(value)

    return translated


def shadowrocket_direct_nameservers(dns: dict[str, Any]) -> list[str]:
    """DIRECT domains use only the current network's system DNS."""
    return ["system"]


def shadowrocket_tun_route_exclusions(meta: dict[str, Any]) -> list[str]:
    """Mirror selected Mihomo TUN exclusions without bypassing Tailnet rules.

    Cloudflare Tunnel edges must bypass TUN: prior TUN routing caused
    connection failures. Do not exclude the larger fc00::/7 or 100.64/10
    here: the custom Tailnet-Select group must still receive that traffic.
    """
    lan_ipv4 = ["192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12"]
    cf_tunnel_edges = ["198.41.192.0/24", "198.41.200.0/24",
                       "2606:4700:a0::/123", "2606:4700:a8::/123"]
    meta_excludes = {
        str(item).strip()
        for item in ((meta.get("tun") or {}).get("route-exclude-address") or [])
    }
    expected = [*lan_ipv4, *cf_tunnel_edges]
    missing = set(expected) - meta_excludes
    if missing:
        raise RuntimeError(f"Mihomo required TUN exclusions missing: {sorted(missing)}")
    return expected


def general_lines(meta: dict[str, Any], module_general: list[str]) -> list[str]:
    tun_excludes = shadowrocket_tun_route_exclusions(meta)
    lan_ipv4 = tun_excludes[:3]
    dns = meta.get("dns", {}) or {}
    nameservers = [str(x) for x in (dns.get("nameserver") or dns.get("default-nameserver") or ["system"])]
    # Resolve proxy node hostnames using local DNS before connecting the tunnel.
    proxy_ns = ["system"]
    direct_ns = shadowrocket_direct_nameservers(dns)
    mode = str(dns.get("enhanced-mode", "redir-host")).strip().lower()
    # Shadowrocket cannot directly import Mihomo nameserver-policy.
    # Under global Real-IP, target proxy domains must use a non-polluted
    # overseas resolver through the selected proxy, not mainland DoH.
    if mode == "redir-host":
        nameservers = [
            "https://1.1.1.1/dns-query#proxy",
            "https://8.8.8.8/dns-query#proxy",
        ]
    fake_filters = shadowrocket_real_ip_filters(list(dns.get("fake-ip-filter") or []))

    # META owns DNS policy. Legacy module DNS defaults must not override it.
    filtered_module_general: list[str] = []
    for line in module_general:
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in {"dns-direct-system", "direct-dns-server", "ipv6", "always-real-ip"}:
                continue
        filtered_module_general.append(line)

    base = [
        "yaml = true",
        "udp-policy-not-supported-behaviour = REJECT",
        "skip-proxy = " + ", ".join([*lan_ipv4, "localhost", "*.local", "captive.apple.com"]),
        "tun-excluded-routes = " + ", ".join([
            *tun_excludes, "239.255.255.250/32", "224.0.0.251/32", "ff02::fb/128"
        ]),
        "dns-server = " + ", ".join(nameservers),
        "direct-dns-server = " + ", ".join(direct_ns),
    ]
    if proxy_ns:
        base.append("proxy-dns-server = " + ", ".join(proxy_ns))
    if mode == "redir-host":
        # Do not fall back to potentially poisoned system DNS for global Real-IP.
        # Use Alibaba DNS only as fallback; do not add it to the parallel primary resolver list.
        base.append("fallback-dns-server = 223.6.6.6")
        base.append("dns-fallback-system = false")
    if mode == "redir-host":
        # Shadowrocket real-IP TUN DNS test; unlike Mihomo, it has no redir-host keyword.
        base.append("always-real-ip = *")
    elif fake_filters:
        base.append("always-real-ip = " + ",".join(fake_filters))
    base.extend([
        "ipv6 = true",  # Dual stack enabled, prefer-ipv6 remains false
        f"update-url = {UPDATE_URL}",
    ])

    merged: OrderedDict[str, str] = OrderedDict()
    raw_lines: list[str] = []
    for line in base + filtered_module_general:
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            merged[key] = line
        elif line not in raw_lines:
            raw_lines.append(line)
    return list(merged.values()) + raw_lines


def host_lines(meta: dict[str, Any]) -> list[str]:
    hosts = meta.get("hosts", {}) or {}
    return [f"{k} = {v}" for k, v in hosts.items()]


def emit_section(lines: list[str], name: str, content: list[str]) -> None:
    if not content:
        return
    lines.extend([f"[{name}]", *content, ""])


def main() -> None:
    meta = yaml.safe_load(META.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise SystemExit("META.yaml did not parse as a mapping")
    if not MODULE.exists():
        raise SystemExit("All-in-One.sgmodule is missing; run build_shadowrocket_bundle.py first")

    defaults, module_sections = parse_module(MODULE.read_text(encoding="utf-8"))
    for section, rows in list(module_sections.items()):
        module_sections[section] = [resolve_module_arguments(x, defaults) for x in rows]

    rule_urls = build_native_rule_sets(meta)
    # MetaCubeX full geosite:cn must survive conversion to Shadowrocket.
    cn_source = str((meta.get("rule-providers", {}).get("direct") or {}).get("url", ""))
    expected_cn = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/cn.list"
    if cn_source != expected_cn:
        raise RuntimeError(f"ChinaDomain provider is not the canonical MetaCubeX source: {cn_source}")
    cn_rules = RULE_DIR / "direct.list"
    if not cn_rules.is_file():
        raise RuntimeError("Missing converted Shadowrocket ChinaDomain rules")
    cn_count = sum(1 for line in cn_rules.open(encoding="utf-8") if line.strip())
    if cn_count < 100_000:
        raise RuntimeError(f"Truncated Shadowrocket ChinaDomain: {cn_count} rules")
    if "AI-NotCN" in rule_urls:
        build_qx_ai_not_cn_rules()
    if "geolocation-!cn" in rule_urls:
        build_qx_domain_rules("geolocation-!cn.list", "geolocation-!cn.list")
    meta_rules = [
        translated
        for raw in (meta.get("rules", []) or [])
        if isinstance(raw, str)
        for translated in [translate_meta_rule(raw, rule_urls)]
        if translated
    ]
    # Translate Mihomo's Tailscale group into a non-reserved policy name.
    meta_rules = [line.replace(",Tailscale", ",Tailnet-Select") for line in meta_rules]

    # Keep the module's Tailscale domain/IP rules, but route them through
    # the manual provider-backed Tailnet-Select group instead.
    # Correct upstream modules that label IPv6 addresses as IP-CIDR.
    module_rules = [
        normalize_typed_rule(line.replace(",TAILSCALE", ",Tailnet-Select"), False)
        if line.startswith("IP-CIDR,") and ":" in line.split(",", 2)[1]
        else line.replace(",TAILSCALE", ",Tailnet-Select")
        for line in module_sections.get("Rule", [])
    ]
    rules: list[str] = []
    seen: set[str] = set()
    for line in module_rules + meta_rules:
        if line not in seen:
            rules.append(line)
            seen.add(line)

    lines = [
        "# AUTO-GENERATED. DO NOT EDIT.",
        "# Source of truth: /META.yaml",
        "# Shadowrocket-only module content is flattened from /Shadowrocket/Modules/All-in-One.sgmodule.",
        "# Generated rules under /Shadowrocket/Rules are build artifacts.",
        "",
    ]
    emit_section(lines, "General", general_lines(meta, module_sections.get("General", [])))
    emit_section(lines, "Proxy Group", proxy_groups(meta))
    emit_section(lines, "Rule", rules)

    hosts = host_lines(meta)
    module_hosts = module_sections.get("Host", [])
    emit_section(lines, "Host", hosts + [x for x in module_hosts if x not in hosts])

    for section in ("URL Rewrite", "Header Rewrite", "Script", "MITM"):
        emit_section(lines, section, module_sections.get(section, []))

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    output = "\n".join(lines).rstrip() + "\n"

    required = [
        "[Proxy Group]",
        "[Rule]",
        "FINAL,最终选择",
        "DOMAIN-SUFFIX,ts.net,Tailnet-Select",
        "Tailnet-Select = select,DIRECT,MYOWN,use=true",
        "prefer-ipv6 = false",
        "direct-dns-server = system",
        "proxy-dns-server = system",
        "ipv6 = true",
        "[Script]",
        "[MITM]",
    ]
    required.append(f"RULE-SET,{RAW_BASE}/Shadowrocket/Rules/direct.list,DIRECT")
    for marker in required:
        if marker not in output:
            raise SystemExit(f"Generated Shadowrocket config missing required marker: {marker}")
    if ",TAILSCALE" in output or ",Tailscale" in output:
        raise SystemExit("Generated config contains a reserved or ambiguous Tailscale policy")
    if PLACEHOLDER_RE.search(output):
        raise SystemExit("Generated config still contains unresolved module placeholders")
    if "dns-direct-system =" in output:
        raise SystemExit("Generated config must not contain dns-direct-system")
    always_real_ip = next(
        (line for line in output.splitlines() if line.startswith("always-real-ip = ")),
        "",
    )
    if "+." in always_real_ip:
        raise SystemExit(
            "Generated always-real-ip still contains Mihomo +. syntax; "
            "translate it before emitting Shadowrocket config"
        )

    OUTPUT.write_text(output, encoding="utf-8")
    print(f"Generated {OUTPUT.relative_to(ROOT)} ({len(output)} bytes)")
    print(f"Generated {len(rule_urls)} native Shadowrocket rule sets")


if __name__ == "__main__":
    main()
