import io
import json
import zipfile

import pytest

from backend.modules.diagnostic.boot.exporter import (
    build_diagnostic_zip,
    build_export_filename,
    redact_secrets,
)

pytestmark = pytest.mark.unit


def test_redact_secrets_scrubs_psk_passwords_and_bearer_tokens():
    sample = (
        "wpa_passphrase=supersecret\n"
        "psk=123456\n"
        "password=\"hunter2\"\n"
        "Authorization: Bearer abc.def.ghi\n"
        "Authorization: Bearer ab+cd/ef=="
    )
    cleaned = redact_secrets(sample)
    assert "supersecret" not in cleaned
    assert "123456" not in cleaned
    assert "hunter2" not in cleaned
    assert "abc.def.ghi" not in cleaned
    assert "ab+cd/ef==" not in cleaned
    assert "[REDACTED]" in cleaned


def test_build_diagnostic_zip_contains_expected_entries_and_redacts():
    report = {
        "status": "unclean_os",
        "boot_id": "abcdef1234567890",
        "summary": "Sudden power loss",
        "findings": [
            {
                "rule_id": "sudden_power_loss",
                "severity": "critical",
                "confidence": 0.85,
                "title": "Sudden Power Loss",
                "summary": "Lost power",
                "suggested_action": "Check PSU",
            }
        ],
        "sources": [{"name": "journal_prev_errors", "status": "ok", "byte_size": 30, "truncated": False, "note": ""}],
        "dmi_bios": {"product_name": "HP Omni 10"},
        "power_snapshot": {"capacity": 5},
    }
    evidence = {
        "sources": [
            {"name": "journal_prev_errors", "status": "ok", "content_type": "text", "data": "psk=mysecretkey\nKernel panic"},
            {"name": "pstore", "status": "ok", "content_type": "json", "data": {"dmesg-ramoops-0": "oops trace"}},
            {
                "name": "acpi_bert",
                "status": "ok",
                "content_type": "json",
                "data": {"signature": "BERT", "raw_data_length": 0, "raw_b64": "QkVSVA=="},
            },
        ]
    }
    blob = build_diagnostic_zip(report, evidence, {"active_session": {"session_id": "s1"}})
    assert build_export_filename(report).startswith("nemo-boot-diag-abcdef12-")
    with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
        names = set(zf.namelist())
        assert "summary.txt" in names
        assert "report.json" in names
        assert "sources/journal_prev_errors.txt" in names
        assert "sources/pstore/dmesg-ramoops-0" in names
        assert "sources/acpi_BERT.bin" in names
        assert "sources/acpi_bert_header.json" in names
        assert "sources/boot_session.json" in names
        assert "mysecretkey" not in zf.read("sources/journal_prev_errors.txt").decode("utf-8")
        assert json.loads(zf.read("report.json"))["status"] == "unclean_os"


def test_build_diagnostic_zip_preserves_valid_json_when_redacting_secrets():
    report = {
        "status": "unclean_app",
        "boot_id": "abc/../../123",
        "summary": 'Failed login with password="hunter2" and psk=topsecret',
        "findings": [],
        "sources": [],
    }
    evidence = {
        "sources": [
            {"name": "..", "status": "ok", "content_type": "text", "data": "Authorization: Bearer tok.123"},
            {"name": "win_system_events", "status": "ok", "content_type": "json", "data": [{"msg": "psk=abc"}]},
            {"name": "unavailable_src", "status": "unavailable", "content_type": "text", "data": None},
            {"name": "pstore", "status": "ok", "content_type": "json", "data": {"..": "passphrase='xyz'"}},
            {
                "name": "acpi_bert",
                "status": "ok",
                "content_type": "json",
                "data": {"signature": "BERT", "raw_data_length": 4, "region_address": 4096, "raw_b64": "!!!not-base64!!!"},
            },
        ]
    }
    blob = build_diagnostic_zip(report, evidence, state_snapshot=None)
    assert build_export_filename({}).startswith("nemo-boot-diag-unknown-")
    assert build_export_filename(report).startswith("nemo-boot-diag-abc123-")
    with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
        names = set(zf.namelist())
        assert "sources/boot_session.json" not in names
        assert "sources/unavailable_src.txt" not in names
        assert "sources/source.txt" in names
        assert "sources/pstore/pstore_entry" in names
        assert "sources/acpi_bert_header.json" in names
        assert "sources/acpi_BERT.bin" not in names

        parsed_report = json.loads(zf.read("report.json"))
        assert "hunter2" not in parsed_report["summary"]
        assert "topsecret" not in parsed_report["summary"]
        assert "[REDACTED]" in parsed_report["summary"]

        parsed_events = json.loads(zf.read("sources/win_system_events.json"))
        assert parsed_events == [{"msg": "psk=[REDACTED]"}]
        assert "tok.123" not in zf.read("sources/source.txt").decode("utf-8")
        assert "xyz" not in zf.read("sources/pstore/pstore_entry").decode("utf-8")


def test_build_diagnostic_zip_base64_validate_rejects_corrupt_chars():
    evidence = {
        "sources": [
            {
                "name": "acpi_bert",
                "status": "ok",
                "content_type": "json",
                "data": {"signature": "BERT", "raw_data_length": 4, "raw_b64": "QkVS!A=="},
            },
        ]
    }
    blob = build_diagnostic_zip({"status": "clean"}, evidence)
    with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
        assert "sources/acpi_BERT.bin" not in zf.namelist()

