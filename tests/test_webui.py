# Copyright (C) 2026 Jenna Nelson
# SPDX-License-Identifier: GPL-2.0-or-later
"""Web UI の状態管理、設定検証、HTTP API を確認する。"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from panelbeater.config import Config, DEFAULTS
from panelbeater.webui import ScanBusyError, WebState, WebUI


def config_for(tmp_path: Path) -> Config:
    values = dict(DEFAULTS)
    values.update(
        {
            "output_dir": str(tmp_path / "scans"),
            "staging_dir": str(tmp_path / "scans" / ".staging"),
            "webui_host": "127.0.0.1",
            "webui_port": "0",
        }
    )
    return Config(values, tmp_path / "config")


def test_web_scan_job_moves_through_queued_scanning_and_processing(tmp_path):
    state = WebState(config_for(tmp_path), "network")
    queued = state.request_scan()

    with pytest.raises(ScanBusyError):
        state.request_scan()

    requested_id = state.take_scan_request()
    assert requested_id == queued["id"]
    assert state.start_scan("Web UI", requested_id) == queued["id"]
    assert state.status_payload()["scanning"] is True

    state.processing(queued["id"])
    assert state.status_payload()["scanning"] is False
    assert state.jobs_payload()[0]["status"] == "processing"

    result = state.cfg.output_dir / "scan.pdf"
    result.parent.mkdir(parents=True)
    result.write_bytes(b"%PDF test")
    state.complete(queued["id"], result)
    assert state.jobs_payload()[0]["file"] == "scan.pdf"
    assert state.jobs_payload()[0]["file_url"] == "/api/scans/scan.pdf"
    assert state.jobs_payload()[0]["status"] == "completed"

    jpeg_job = state.request_scan()
    assert state.take_scan_request() == jpeg_job["id"]
    assert state.start_scan("Web UI", jpeg_job["id"]) == jpeg_job["id"]
    jpeg = state.cfg.output_dir / "page-01.jpg"
    jpeg.write_bytes(b"jpeg")
    state.complete(jpeg_job["id"], jpeg)
    assert state.jobs_payload()[0]["file"] == "page-01.jpg"
    assert state.jobs_payload()[0]["file_url"] is None

    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF test")
    outside_job = state.request_scan()
    assert state.take_scan_request() == outside_job["id"]
    assert state.start_scan("Web UI", outside_job["id"]) == outside_job["id"]
    state.complete(outside_job["id"], outside)
    assert state.jobs_payload()[0]["file_url"] is None


def test_settings_are_validated_and_saved_atomically(tmp_path):
    cfg = config_for(tmp_path)
    state = WebState(cfg, "network")

    result = state.update_settings({"resolution": 600, "pdf": False})

    assert result["changed_fields"] == ["pdf", "resolution"]
    assert result["restart_required"] is False
    loaded = Config.load(tmp_path / "config")
    assert loaded.get("resolution") == "600"
    assert loaded.flag("pdf") is False
    assert (tmp_path / "config").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "changes",
    [
        {"resolution": 301},
        {"mode": "sepia"},
        {"max_sheets": 0},
        {"blank_threshold": 2},
        {"hook": "./unexpected-command"},
    ],
)
def test_invalid_or_unsafe_settings_are_rejected_without_mutation(tmp_path, changes):
    cfg = config_for(tmp_path)
    before = dict(cfg.values)
    state = WebState(cfg, "network")

    with pytest.raises(ValueError):
        state.update_settings(changes)

    assert cfg.values == before
    assert not (tmp_path / "config").exists()


def test_environment_overrides_cannot_be_changed_in_the_ui(tmp_path, monkeypatch):
    cfg = config_for(tmp_path)
    state = WebState(cfg, "network")
    monkeypatch.setenv("PANELBEATER_RESOLUTION", "300")

    with pytest.raises(ValueError, match="環境変数"):
        state.update_settings({"resolution": 600})


def test_scan_list_and_download_reject_paths_outside_output_dir(tmp_path):
    cfg = config_for(tmp_path)
    root = cfg.output_dir
    root.mkdir(parents=True)
    (root / "one.pdf").write_bytes(b"pdf")
    outside = tmp_path / "private.pdf"
    outside.write_bytes(b"secret")
    try:
        os.symlink(outside, root / "linked.pdf")
    except OSError:
        pass

    state = WebState(cfg, "network")
    assert [item["name"] for item in state.scans_payload()] == ["one.pdf"]
    assert state.scan_path("one.pdf") == (root / "one.pdf").resolve()
    assert state.scan_path("../private.pdf") is None
    assert state.scan_path("linked.pdf") is None


def test_http_ui_status_settings_scan_and_pdf_download(tmp_path):
    cfg = config_for(tmp_path)
    cfg.output_dir.mkdir(parents=True)
    (cfg.output_dir / "sample.pdf").write_bytes(b"%PDF test")
    ui = WebUI(
        cfg,
        "network",
        lambda: {"reachable": True, "registered": True, "scanner": "192.0.2.10"},
        log=lambda message: None,
    )
    ui.start()
    base = f"http://127.0.0.1:{ui.server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/status") as response:
            status = json.load(response)
        assert status["reachable"] is True
        assert status["transport"] == "network"

        request = urllib.request.Request(
            base + "/api/settings",
            data=json.dumps({"resolution": 200}).encode(),
            headers={"Content-Type": "application/json", "Origin": base},
            method="PUT",
        )
        with urllib.request.urlopen(request) as response:
            assert json.load(response)["resolution"] == 200

        request = urllib.request.Request(
            base + "/api/scan",
            data=b"",
            headers={"Origin": base},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            assert response.status == 202

        cross_origin = urllib.request.Request(
            base + "/api/scan",
            data=b"",
            headers={"Origin": "http://attacker.example"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(cross_origin)
        assert error.value.code == 403

        with urllib.request.urlopen(base + "/api/scans/sample.pdf") as response:
            assert response.read() == b"%PDF test"
    finally:
        ui.stop()


def test_docker_entrypoint_persists_a_host_id_across_restarts(tmp_path):
    root = Path(__file__).resolve().parents[1]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_cli = fake_bin / "panelbeater"
    fake_cli.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = config ] && [ \"$2\" = --write ]; then\n"
        "  printf '[panelbeater]\\nhost_id =\\n' > \"$3\"\n"
        "fi\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    config_path = tmp_path / "config" / "config"
    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]
    env["PANELBEATER_CONFIG"] = str(config_path)

    for _ in range(2):
        subprocess.run(
            ["/bin/sh", str(root / "docker-entrypoint.sh"), "serve"],
            check=True,
            env=env,
            capture_output=True,
            text=True,
        )
        host_id = Config.load(config_path).get("host_id")
        assert len(host_id) == 16
        assert int(host_id, 16) >= 0
        if _ == 0:
            first_host_id = host_id
        else:
            assert host_id == first_host_id
