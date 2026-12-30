"""Build secret-redacted diagnostic ZIP archives in memory."""

import base64
import binascii
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from typing import Any, Optional

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(wpa_passphrase|passphrase|psk|password)\s*=\s*(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(Authorization:\s*Bearer\s+)[A-Za-z0-9._\-+/=]+"), r"\1[REDACTED]"),
)


def redact_secrets(text: str) -> str:
    """Scrub passphrases, PSKs, passwords, and Bearer tokens from text."""
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _redact_json_value(value: Any) -> Any:
    """Recursively redact secret patterns inside JSON-compatible structures before serialization."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact_json_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _redact_json_value(v) for k, v in value.items()}
    return value


def _safe_entry_name(raw: object, fallback: str = "source") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(raw or fallback))
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def build_export_filename(report: dict) -> str:
    """Build a UTC-timestamped diagnostic ZIP filename from the report boot_id."""
    boot_short = re.sub(r"[^a-zA-Z0-9_-]", "", str((report or {}).get("boot_id") or "unknown"))[:8] or "unknown"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"nemo-boot-diag-{boot_short}-{ts}.zip"


def _format_summary(report: dict) -> str:
    lines = [
        "NemoHeadUnit-Wireless — Boot & Crash Diagnostic Report",
        "=" * 56,
        f"Status       : {report.get('status', 'unknown')}",
        f"Should Alert : {report.get('should_alert', False)}",
        f"Incident ID  : {report.get('incident_id', '')}",
        f"Boot ID      : {report.get('boot_id', '')}",
        f"Collected At : {report.get('collected_at', '')}",
        f"Helper Used  : {report.get('privileged_helper_used', False)}",
        f"Summary      : {report.get('summary', '')}",
        "",
        "DMI / BIOS:",
    ]
    for k, v in (report.get("dmi_bios") or {}).items():
        lines.append(f"  {k}: {v}")
    lines.append("")
    lines.append("Power Snapshot:")
    for k, v in (report.get("power_snapshot") or {}).items():
        lines.append(f"  {k}: {v}")
    lines.append("")
    lines.append("Findings:")
    for f in report.get("findings") or []:
        lines.append(f"  [{str(f.get('severity', '')).upper()}] {f.get('title')} (confidence={f.get('confidence')})")
        lines.append(f"    {f.get('summary')}")
        lines.append(f"    Action: {f.get('suggested_action')}")
    lines.append("")
    lines.append("Source Collection Status:")
    for s in report.get("sources") or []:
        trunc = " [TRUNCATED]" if s.get("truncated") else ""
        note = f" — {s['note']}" if s.get("note") else ""
        lines.append(f"  {s.get('name')}: {s.get('status')} ({s.get('byte_size', 0)}B){trunc}{note}")
    return "\n".join(lines) + "\n"


def build_diagnostic_zip(report: dict, evidence: dict, state_snapshot: Optional[dict] = None) -> bytes:
    """Assemble a secret-redacted in-memory ZIP archive of the report, evidence, and session state."""
    safe_report = report or {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("summary.txt", redact_secrets(_format_summary(safe_report)))
        zf.writestr("report.json", json.dumps(_redact_json_value(safe_report), indent=2))

        if state_snapshot is not None:
            zf.writestr("sources/boot_session.json", json.dumps(_redact_json_value(state_snapshot), indent=2))

        sources = evidence.get("sources", []) if isinstance(evidence, dict) else []
        for src in sources:
            if not isinstance(src, dict):
                continue
            name = _safe_entry_name(src.get("name"), fallback="source")
            data = src.get("data")
            if data is None:
                continue
            if name == "pstore" and isinstance(data, dict):
                for fname, body in data.items():
                    safe_fname = _safe_entry_name(fname, fallback="pstore_entry")
                    zf.writestr(f"sources/pstore/{safe_fname}", redact_secrets(str(body)))
            elif name == "acpi_bert" and isinstance(data, dict):
                header = {k: v for k, v in data.items() if k != "raw_b64"}
                zf.writestr("sources/acpi_bert_header.json", json.dumps(_redact_json_value(header), indent=2))
                raw_b64 = data.get("raw_b64")
                if isinstance(raw_b64, str) and raw_b64:
                    try:
                        zf.writestr("sources/acpi_BERT.bin", base64.b64decode(raw_b64, validate=True))
                    except (binascii.Error, ValueError):
                        pass
            elif src.get("content_type") == "json" or isinstance(data, (dict, list)):
                zf.writestr(f"sources/{name}.json", json.dumps(_redact_json_value(data), indent=2))
            else:
                zf.writestr(f"sources/{name}.txt", redact_secrets(str(data)))
    return buf.getvalue()
