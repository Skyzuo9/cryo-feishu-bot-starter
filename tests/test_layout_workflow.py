"""Hermetic offline unit tests for stateless layout proposal & CAS approval workflow."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LAYOUT_DIR = ROOT / "scripts" / "layout"
if str(LAYOUT_DIR) not in sys.path:
    sys.path.insert(0, str(LAYOUT_DIR))

import proposal_cli  # noqa: E402

_CONFIRM_SPEC = importlib.util.spec_from_file_location("confirm_proposal", LAYOUT_DIR / "confirm-proposal.py")
confirm_proposal = importlib.util.module_from_spec(_CONFIRM_SPEC)
assert _CONFIRM_SPEC is not None and _CONFIRM_SPEC.loader is not None
_CONFIRM_SPEC.loader.exec_module(confirm_proposal)


def _make_valid_png() -> bytes:
    """Synthesize a minimal valid 1x1 RGB PNG purely with stdlib zlib/struct."""
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x20\x80\xff")
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


VALID_PNG = _make_valid_png()


class _FakeLayoutEngine:
    """In-process stdlib HTTP mock of the stateless Layout Engine contract."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.preview_bytes: bytes = VALID_PNG
        self.preview_content_type: str = "image/png"
        self.next_response_overrides: dict[str, Any] = {}
        self._counter = 0
        self._lock = threading.Lock()

        engine = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                if self.path != "/v1/proposals":
                    self._send_json(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with engine._lock:
                    engine._counter += 1
                    job_id = f"job-{engine._counter:04d}"
                    canonical = json.dumps(payload, sort_keys=True).encode("utf-8")
                    full_sha = hashlib.sha256(canonical).hexdigest()
                    base_sha = hashlib.sha256(
                        json.dumps(payload.get("layout_ir") or {}, sort_keys=True).encode("utf-8")
                    ).hexdigest()
                    station_id = str(payload.get("station_id") or "station-alpha")
                    proposal = {
                        "state": "SUCCEEDED",
                        "job_id": job_id,
                        "proposal_id": full_sha[:8],
                        "proposal_sha256": full_sha,
                        "base_snapshot_sha256": base_sha,
                        "station_id": station_id,
                        "mode": payload.get("mode", "validate"),
                        "solver_status": "OPTIMAL",
                        "status": "READY",
                        "publishable": True,
                        "created_at": "2026-01-01T00:00:00Z",
                        "metrics": {
                            "before": {
                                "active_overlaps": 1,
                                "overhangs": 0,
                                "occlusions": 0,
                                "ergonomics_violations": 0,
                                "rail_travel_m": 2.4,
                                "makespan_h": 1.5,
                            },
                            "after": {
                                "active_overlaps": 0,
                                "overhangs": 0,
                                "occlusions": 0,
                                "ergonomics_violations": 0,
                                "rail_travel_m": 1.1,
                                "makespan_h": 1.2,
                            },
                            "delta": {
                                "active_overlaps": -1,
                                "overhangs": 0,
                                "occlusions": 0,
                                "ergonomics_violations": 0,
                                "rail_travel_m": -1.3,
                                "makespan_h": -0.3,
                            },
                        },
                        "violations": [],
                        "relaxations": [],
                        "artifacts": {
                            "preview_image_url": f"/v1/proposals/{job_id}/artifacts/before_after.png",
                            "viewer_url": f"http://127.0.0.1:9999/?design={station_id}&readonly=1",
                        },
                    }
                    if engine.next_response_overrides:
                        proposal.update(engine.next_response_overrides)
                    engine.jobs[job_id] = proposal
                self._send_json(202, {"job_id": job_id, "state": "PENDING"})

            def do_GET(self) -> None:
                if self.path == "/v1/version":
                    self._send_json(200, {"service": "fake-layout-engine", "version": "0.1.0"})
                    return
                if self.path.startswith("/v1/proposals/") and self.path.endswith("/artifacts/before_after.png"):
                    data = engine.preview_bytes
                    self.send_response(200)
                    self.send_header("Content-Type", engine.preview_content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path.startswith("/v1/proposals/"):
                    jid = self.path.split("/v1/proposals/", 1)[1]
                    job = engine.jobs.get(jid)
                    if not job:
                        self._send_json(404, {"error": "job_not_found"})
                        return
                    self._send_json(200, job)
                    return
                self._send_json(404, {"error": "not_found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class LayoutWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.engine = _FakeLayoutEngine()
        self.addCleanup(self.engine.close)

        self.config_yaml = self.base / "station-groups.yaml"
        self.config_yaml.write_text(
            "\n".join(
                [
                    "defaults:",
                    "  write_enabled: false",
                    "  dry_run: true",
                    "  allow_raw_asset_export: false",
                    "  max_cards_per_hour: 2",
                    "  approval_ttl_sec: 86400",
                    "  allowed_modes:",
                    "    - validate",
                    "    - derive",
                    "  forbidden_modes:",
                    "    - from_scratch",
                    "  writable_fields_whitelist:",
                    "    - layout_proposal_id",
                    "    - layout_status",
                    "groups:",
                    "  oc_Canary1:",
                    "    station_id: station-alpha",
                    "    approver_open_ids:",
                    "      - ou_Owner1",
                    "    write_enabled: false",
                    "    dry_run: true",
                    "    allowed_workcell_ids:",
                    "      - station-alpha",
                    "  oc_Live1:",
                    "    station_id: station-alpha",
                    "    approver_open_ids:",
                    "      - ou_Owner1",
                    "    write_enabled: true",
                    "    dry_run: false",
                    "    allowed_workcell_ids:",
                    "      - station-alpha",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        self.payload_file = self.base / "request.json"
        self.payload_file.write_text(
            json.dumps(
                {
                    "station_id": "station-alpha",
                    "mode": "validate",
                    "layout_ir": {"workcell_meta": {"workcell_id": "station-alpha"}, "devices": []},
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def _make_fake_bot_root(self, *, fail_send: bool = False, sent_mid: str = "om_SentCard1") -> tuple[Path, Path]:
        bot_root = self.base / f"bot-{time.time_ns()}"
        scripts_dir = bot_root / "scripts"
        (scripts_dir / "layout").mkdir(parents=True)
        (scripts_dir / "lib").mkdir(parents=True)
        for rel in [
            "scripts/lib/env-loader.sh",
            "scripts/layout/proposal_cli.py",
            "scripts/layout/run-proposal.sh",
            "scripts/layout/confirm-proposal.py",
            "scripts/layout/confirm-proposal.sh",
        ]:
            shutil.copy2(ROOT / rel, bot_root / rel)

        send_log = bot_root / "send.log"
        fake_img = scripts_dir / "feishu-send-image.sh"
        if fail_send:
            fake_img.write_text("#!/usr/bin/env bash\necho 'simulated send failure' >&2\nexit 1\n", encoding="utf-8")
        else:
            fake_img.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> {json.dumps(str(send_log))}\n"
                f"printf '{{\"preview_image_message_id\":\"om_ImgPrev1\",\"review_card_message_id\":\"{sent_mid}\",\"message_id\":\"{sent_mid}\"}}\\n'\n",
                encoding="utf-8",
            )
        fake_img.chmod(0o755)
        return bot_root, send_log

    def test_env_loader_separates_app_and_data_roots_and_preserves_overrides(self) -> None:
        fake_app = self.base / "app-root"
        (fake_app / "scripts" / "lib").mkdir(parents=True)
        loader = fake_app / "scripts" / "lib" / "env-loader.sh"
        shutil.copy2(ROOT / "scripts/lib/env-loader.sh", loader)
        (fake_app / ".env").write_text(
            "BOT_DATA_ROOT=/should/be/overridden\nLAYOUT_ENGINE_URL=http://127.0.0.1:9001\n",
            encoding="utf-8",
        )

        # Caller override takes precedence over .env while unset vars still read from .env.
        cmd = (
            f'. "{loader}" && '
            'printf "%s|%s|%s|%s|%s\\n" "$BOT_ROOT" "$BOT_DATA_ROOT" "$BOT_WORK_DIR" "$BOT_STATE_DIR" "$LAYOUT_ENGINE_URL"'
        )
        env = dict(os.environ, BOT_DATA_ROOT=str(self.base / "shared-vol"))
        for k in ("BOT_ROOT", "BOT_WORK_DIR", "BOT_STATE_DIR", "LAYOUT_ENGINE_URL", "BOT_SKIP_DOTENV"):
            env.pop(k, None)
        out = subprocess.check_output(["bash", "-c", cmd], env=env, text=True).strip()
        parts = out.split("|")
        self.assertEqual(Path(parts[0]).resolve(), fake_app.resolve())
        self.assertEqual(parts[1], str(self.base / "shared-vol"))
        self.assertEqual(parts[2], str(self.base / "shared-vol" / "work"))
        self.assertEqual(parts[3], str(self.base / "shared-vol" / "state"))
        self.assertEqual(parts[4], "http://127.0.0.1:9001")

    def test_simple_yaml_fallback_and_strict_bool_rejection(self) -> None:
        template_text = (ROOT / "templates/config/station-groups.example.yaml").read_text(encoding="utf-8")
        parsed_stdlib = proposal_cli._parse_simple_yaml(template_text)
        self.assertIsInstance(parsed_stdlib, dict)
        self.assertIs(parsed_stdlib["defaults"]["write_enabled"], False)
        self.assertIs(parsed_stdlib["defaults"]["dry_run"], True)
        self.assertIn("validate", parsed_stdlib["defaults"]["allowed_modes"])
        self.assertIn("oc_REPLACE_WITH_CANARY_CHAT_ID", parsed_stdlib["groups"])

        bad_yaml_text = (
            "defaults:\n"
            "  write_enabled: false\n"
            "groups:\n"
            "  oc_Canary1:\n"
            "    station_id: station-alpha\n"
            '    write_enabled: "false"\n'
        )
        # Verify BOTH stdlib parser AND load_station_groups keep quoted "false" as str and fail closed.
        parsed_bad = proposal_cli._parse_simple_yaml(bad_yaml_text)
        self.assertIsInstance(parsed_bad["groups"]["oc_Canary1"]["write_enabled"], str)
        with self.assertRaises(ValueError):
            proposal_cli.resolve_group_policy(parsed_bad, "oc_Canary1")

        bad_file = self.base / "bad-bool.yaml"
        bad_file.write_text(bad_yaml_text, encoding="utf-8")
        loaded_bad = proposal_cli.load_station_groups(bad_file)
        with self.assertRaises(ValueError):
            proposal_cli.resolve_group_policy(loaded_bad, "oc_Canary1")

        # JSON config is also natively supported without PyYAML.
        json_cfg = self.base / "station-groups.json"
        json_cfg.write_text(
            json.dumps({"defaults": {"write_enabled": False}, "groups": {"oc_Canary1": {"station_id": "station-alpha"}}}),
            encoding="utf-8",
        )
        policy = proposal_cli.resolve_group_policy(proposal_cli.load_station_groups(json_cfg), "oc_Canary1")
        self.assertFalse(policy["write_enabled"])
        self.assertTrue(policy["dry_run"])

    def test_fail_closed_unregistered_group_and_forbidden_mode(self) -> None:
        cfg = proposal_cli.load_station_groups(self.config_yaml)
        with self.assertRaises(PermissionError):
            proposal_cli.resolve_group_policy(cfg, "oc_Unregistered1")

        bot_root, _ = self._make_fake_bot_root()
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_DATA_ROOT=str(self.base / "data"),
            LAYOUT_ENGINE_URL=self.engine.url,
            STATION_GROUPS_CONFIG=str(self.config_yaml),
        )
        res = subprocess.run(
            [
                str(bot_root / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Canary1",
                "--input",
                str(self.payload_file),
                "--mode",
                "from_scratch",
                "--dry-run",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("from_scratch", res.stderr)

    def test_station_and_ir_workcell_binding_enforcement(self) -> None:
        bot_root, _ = self._make_fake_bot_root()
        bad_ir = self.base / "wrong-ir.json"
        bad_ir.write_text(
            json.dumps(
                {
                    "station_id": "station-alpha",
                    "mode": "validate",
                    "layout_ir": {"workcell_meta": {"workcell_id": "station-other"}},
                }
            ),
            encoding="utf-8",
        )
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_DATA_ROOT=str(self.base / "data"),
            LAYOUT_ENGINE_URL=self.engine.url,
            STATION_GROUPS_CONFIG=str(self.config_yaml),
        )
        res = subprocess.run(
            [
                str(bot_root / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Canary1",
                "--input",
                str(bad_ir),
                "--dry-run",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("IR workcell_id mismatch", res.stderr)

    def test_raw_asset_filter_blocks_urls_queries_multi_suffixes_and_bad_png(self) -> None:
        cfg = proposal_cli.load_station_groups(self.config_yaml)
        policy = proposal_cli.resolve_group_policy(cfg, "oc_Canary1")
        for blocked in [
            "assembly.step",
            "https://example.org/files/workcell.STEP?download=1&v=2",
            "/tmp/archive/model.glb.zip",
            "https://example.org/assets/cell.sldasm.bak#frag",
            "scene.usdz",
        ]:
            with self.subTest(blocked=blocked), self.assertRaises(PermissionError):
                proposal_cli.check_no_raw_asset_leak([blocked], policy)
        # Read-only PNG preview is allowed.
        proposal_cli.check_no_raw_asset_leak(["/v1/proposals/job-0001/artifacts/before_after.png"], policy)

        # Invalid PNG magic bytes from engine must fail closed.
        self.engine.preview_bytes = b"NOT_A_PNG_PAYLOAD"
        bot_root, _ = self._make_fake_bot_root()
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_DATA_ROOT=str(self.base / "data-png"),
            LAYOUT_ENGINE_URL=self.engine.url,
            STATION_GROUPS_CONFIG=str(self.config_yaml),
        )
        res = subprocess.run(
            [
                str(bot_root / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Canary1",
                "--input",
                str(self.payload_file),
                "--dry-run",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Expected valid PNG preview", res.stderr)

    def test_dry_run_end_to_end_and_blocks_live_write_promotion(self) -> None:
        bot_root, send_log = self._make_fake_bot_root()
        data_root = self.base / "data-dry"
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_DATA_ROOT=str(data_root),
            LAYOUT_ENGINE_URL=self.engine.url,
            STATION_GROUPS_CONFIG=str(self.config_yaml),
        )
        res = subprocess.run(
            [
                str(bot_root / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--message",
                "om_Src1",
                "--input",
                str(self.payload_file),
                "--dry-run",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)
        self.assertTrue(summary["ok"])
        self.assertFalse(summary["sent_to_feishu"])
        self.assertTrue(summary["dry_run"])
        self.assertFalse(send_log.exists())
        self.assertTrue(Path(summary["image_path"]).read_bytes().startswith(proposal_cli.PNG_MAGIC))

        # Dry-run record must NOT be promoted into live APPROVED_PENDING_WRITER when write_enabled=true.
        job = self.engine.jobs[summary["job_id"]]
        rc, conf = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {summary['proposal_id']}",
            quoted_proposal_id=summary["proposal_id"],
            current_base_snapshot_sha256=job["base_snapshot_sha256"],
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc, 4)
        self.assertEqual(conf["code"], "UNSENT_OR_DRYRUN_PROPOSAL")

    def test_send_flow_rate_limit_rollback_and_confirm_8_gates(self) -> None:
        data_root = self.base / "data-live"
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_DATA_ROOT=str(data_root),
            LAYOUT_ENGINE_URL=self.engine.url,
            STATION_GROUPS_CONFIG=str(self.config_yaml),
        )

        # 1. Failed Feishu send rolls back rate-limit slot and writes NO proposal index.
        fail_bot, _ = self._make_fake_bot_root(fail_send=True)
        res_fail = subprocess.run(
            [
                str(fail_bot / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--message",
                "om_SrcFail",
                "--input",
                str(self.payload_file),
                "--send",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_fail.returncode, 0)
        rate_file = data_root / "state" / "layout-rate" / "oc_Live1.json"
        self.assertEqual(json.loads(rate_file.read_text(encoding="utf-8")), [])
        self.assertFalse((data_root / "state" / "layout-proposals").exists())

        # 2. Successful live send writes full-SHA index with sent_message_id.
        ok_bot, send_log = self._make_fake_bot_root(fail_send=False, sent_mid="om_SentCard1")
        res_ok = subprocess.run(
            [
                str(ok_bot / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--message",
                "om_Src1",
                "--input",
                str(self.payload_file),
                "--send",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        summary = json.loads(res_ok.stdout)
        self.assertTrue(summary["sent_to_feishu"])
        self.assertEqual(summary["sent_message_id"], "om_SentCard1")
        self.assertTrue(send_log.is_file())
        pid = summary["proposal_id"]
        idx_path = Path(summary["index_path"])
        first_created = json.loads(idx_path.read_text(encoding="utf-8"))["created_epoch"]
        job = self.engine.jobs[summary["job_id"]]
        base_sha = job["base_snapshot_sha256"]

        # 3. Re-running same proposal preserves original created_epoch (TTL cannot be refreshed).
        time.sleep(0.02)
        res_replay = subprocess.run(
            [
                str(ok_bot / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--message",
                "om_Src2",
                "--input",
                str(self.payload_file),
                "--send",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_replay.returncode, 0, res_replay.stderr)
        second_created = json.loads(idx_path.read_text(encoding="utf-8"))["created_epoch"]
        self.assertEqual(first_created, second_created)

        # 4. 3rd send within hour hits max_cards_per_hour=2.
        res_rl = subprocess.run(
            [
                str(ok_bot / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--message",
                "om_Src3",
                "--input",
                str(self.payload_file),
                "--send",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_rl.returncode, 0)
        self.assertIn("Rate limit reached", res_rl.stderr)

        # 5. Confirmation gate checks:
        # 5a. Newline / trailing text rejected.
        rc, out = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {pid}\nextra",
            quoted_proposal_id=pid,
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["code"], "INVALID_CONFIRM_SYNTAX")

        # 5b. Unauthorized approver rejected.
        rc, out = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Guest1",
            text=f"confirm {pid}",
            quoted_proposal_id=pid,
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc, 3)
        self.assertEqual(out["code"], "APPROVER_UNAUTHORIZED")

        # 5c. Expired TTL rejected.
        rc, out = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {pid}",
            quoted_proposal_id=pid,
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
            now_epoch=first_created + 90000,
        )
        self.assertEqual(rc, 4)
        self.assertEqual(out["code"], "PROPOSAL_EXPIRED")

        # 5d. Station rebind invalidates stale proposal.
        rebound_cfg = self.base / "rebound.yaml"
        rebound_cfg.write_text(
            self.config_yaml.read_text(encoding="utf-8").replace("station_id: station-alpha", "station_id: station-beta"),
            encoding="utf-8",
        )
        rc, out = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {pid}",
            quoted_proposal_id=pid,
            current_base_snapshot_sha256=base_sha,
            config_path=rebound_cfg,
            work_root=data_root,
        )
        self.assertEqual(rc, 4)
        self.assertEqual(out["code"], "STATION_REBOUND")

        # 5e. CAS base snapshot mismatch returns exit 5 CONFLICT.
        rc, out = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {pid}",
            quoted_proposal_id=pid,
            current_base_snapshot_sha256="0" * 64,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc, 5)
        self.assertEqual(out["code"], "CAS_BASE_MISMATCH")

        # 5f. Valid Chinese `确认 <8hex>` succeeds via shell wrapper -> APPROVED_PENDING_WRITER.
        res_conf = subprocess.run(
            [
                str(ok_bot / "scripts/layout/confirm-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--sender",
                "ou_Owner1",
                "--text",
                f"确认 {pid}",
                "--quoted-proposal-id",
                pid,
                "--quoted-message-id",
                "om_SentCard1",
                "--current-base-sha",
                base_sha,
                "--config",
                str(self.config_yaml),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_conf.returncode, 0, res_conf.stderr)
        conf_obj = json.loads(res_conf.stdout)
        self.assertTrue(conf_obj["ok"])
        self.assertEqual(conf_obj["state"], "APPROVED_PENDING_WRITER")
        self.assertFalse(conf_obj["idempotent_replay"])

        # 5g. Repeating with English `confirm <8hex>` produces clean idempotent replay.
        rc, out2 = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {pid}",
            quoted_proposal_id=pid,
            quoted_message_id="om_SentCard1",
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(out2["idempotent_replay"])

    def test_prefix_collision_disambiguation_and_concurrent_approval_atomicity(self) -> None:
        data_root = self.base / "data-race"
        prop_dir = data_root / "state" / "layout-proposals"
        prop_dir.mkdir(parents=True)
        now = time.time()
        prefix = "a1b2c3d4"
        sha_a = prefix + "1" * 56
        sha_b = prefix + "2" * 56
        base_sha = "b" * 64

        for sha, sent_mid in [(sha_a, "om_CardA"), (sha_b, "om_CardB")]:
            (prop_dir / f"oc_Live1_{sha}.json").write_text(
                json.dumps(
                    {
                        "chat_id": "oc_Live1",
                        "source_message_id": "om_Src",
                        "sent_message_id": sent_mid,
                        "sent_to_feishu": True,
                        "delivery_mode": "sent",
                        "job_id": f"job-{sent_mid}",
                        "proposal_id": prefix,
                        "proposal_sha256": sha,
                        "base_snapshot_sha256": base_sha,
                        "station_id": "station-alpha",
                        "status": "READY",
                        "publishable": True,
                        "created_at": "2026-01-01T00:00:00Z",
                        "created_epoch": now,
                    }
                ),
                encoding="utf-8",
            )

        # Without --quoted-message-id, collision fails closed.
        rc, out = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text=f"confirm {prefix}",
            quoted_proposal_id=prefix,
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc, 4)
        self.assertEqual(out["code"], "AMBIGUOUS_PROPOSAL_PREFIX")

        # Concurrent multi-process confirmations targeting om_CardB produce exactly 1 fresh + N-1 replays.
        procs = []
        env = dict(os.environ, BOT_DATA_ROOT=str(data_root))
        cmd = [
            sys.executable,
            str(LAYOUT_DIR / "confirm-proposal.py"),
            "--chat",
            "oc_Live1",
            "--sender",
            "ou_Owner1",
            "--text",
            f"confirm {prefix}",
            "--quoted-proposal-id",
            prefix,
            "--quoted-message-id",
            "om_CardB",
            "--current-base-sha",
            base_sha,
            "--config",
            str(self.config_yaml),
            "--work-root",
            str(data_root),
        ]
        for _ in range(4):
            procs.append(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env))
        results = []
        for p in procs:
            stdout, stderr = p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0, stderr)
            results.append(json.loads(stdout))
        fresh = [r for r in results if not r["idempotent_replay"]]
        replays = [r for r in results if r["idempotent_replay"]]
        self.assertEqual(len(fresh), 1)
        self.assertEqual(len(replays), 3)
        self.assertEqual(fresh[0]["record"]["proposal_sha256"], sha_b)

    def test_https_only_proxy_in_codex_wrapper(self) -> None:
        scripts = self.base / "codex-test" / "scripts"
        scripts.mkdir(parents=True)
        wrapper = shutil.copy2(ROOT / "templates/scripts/codex-cryo-wrapper.sh", scripts)
        fake = self.base / "codex-test" / "fake-codex"
        fake.write_text('#!/bin/sh\necho "HTTP=$HTTP_PROXY HTTPS=$HTTPS_PROXY"\n', encoding="utf-8")
        fake.chmod(0o700)
        env = {
            "PATH": "/usr/bin:/bin",
            "CODEX_BIN": str(fake),
            "LLM_HTTPS_PROXY": "http://127.0.0.1:8080",
        }
        out = subprocess.check_output([str(wrapper), "ping"], env=env, text=True)
        self.assertIn("HTTP= HTTPS=http://127.0.0.1:8080", out)

    def test_human_version_label_chinese_card_and_violation_translation(self) -> None:
        proposal = {
            "proposal_id": "a1b2c3d4",
            "proposal_sha256": "a1b2c3d4" + "0" * 56,
            "base_snapshot_sha256": "f" * 64,
            "station_id": "station-alpha",
            "mode": "derive",
            "solver_status": "FEASIBLE",
            "candidate_state": "CANDIDATE_AVAILABLE",
            "status": "BLOCKED",
            "publishable": False,
            "changes": [
                {"kind": "moved", "instance_id": "mixer_1", "delta_xy_m": [0.2, 0.0], "distance_m": 0.2, "rotated": True, "delta_yaw_deg": 90.0},
                {"kind": "added", "instance_id": "sealer_1"},
            ],
            "metrics": {
                "before": {"active_overlaps": 0, "overhangs": 0, "occlusions": 0, "ergonomics_violations": 0, "rail_travel_m": 2.4, "makespan_h": 1.5},
                "after": {"active_overlaps": 0, "overhangs": 0, "occlusions": 1, "ergonomics_violations": 1, "rail_travel_m": 1.8, "makespan_h": 1.5},
                "delta": {"active_overlaps": 0, "overhangs": 0, "occlusions": 1, "ergonomics_violations": 1, "rail_travel_m": -0.6, "makespan_h": 0.0},
            },
            "review_coverage": {"makespan_layout_coupled": False},
            "violations": [
                {
                    "code": "SERVICE_CLEARANCE_FAIL",
                    "severity": "HARD",
                    "target": "sealer_1",
                    "message": "gap too small",
                    "details": {"instance_id": "sealer_1", "required_m": 0.6, "actual_min_gap_m": 0.42, "blockers": ["mixer_1"]},
                },
                {
                    "code": "RAIL_LINE_OF_SIGHT_OCCLUDED",
                    "severity": "HARD",
                    "target": "rail_1:stacker_1",
                    "message": "occluded",
                    "details": {"instance_id": "stacker_1", "blockers": ["mixer_1"]},
                },
            ],
            "artifacts": {"viewer_url": "http://127.0.0.1:9999/?design=station-alpha&readonly=1"},
        }
        v1 = proposal_cli.assign_or_lookup_version_label(self.base / "st", "station-alpha", proposal["proposal_sha256"])
        v1_again = proposal_cli.assign_or_lookup_version_label(self.base / "st", "station-alpha", proposal["proposal_sha256"])
        v2 = proposal_cli.assign_or_lookup_version_label(self.base / "st", "station-alpha", "b" * 64)
        self.assertEqual(v1, "V1")
        self.assertEqual(v1_again, "V1")
        self.assertEqual(v2, "V2")

        card = proposal_cli.format_feishu_card(
            proposal,
            station_label="station-alpha",
            version_label=v1,
            write_enabled=False,
            dry_run=True,
        )
        self.assertIn("方案 V1", card)
        self.assertIn("右移 20 cm", card)
        self.assertIn("旋转 +90°", card)
        self.assertIn("新增 `sealer_1`", card)
        self.assertIn("维护空间不足：`sealer_1` 维护侧仅剩 42 cm（要求 60 cm，差 18 cm，被 `mixer_1` 挡住）", card)
        self.assertIn("导轨被挡：`stacker_1`", card)
        self.assertIn("未按新布局行程重算", card)
        self.assertIn("主表尚未修改", card)
        self.assertIn("device=sealer_1", card)

    def test_confirm_by_version_label_and_reject_quoting_image_or_source(self) -> None:
        data_root = self.base / "data-vlabel"
        ok_bot, _ = self._make_fake_bot_root(fail_send=False, sent_mid="om_CardReal1")
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_DATA_ROOT=str(data_root),
            LAYOUT_ENGINE_URL=self.engine.url,
            STATION_GROUPS_CONFIG=str(self.config_yaml),
        )
        res = subprocess.run(
            [
                str(ok_bot / "scripts/layout/run-proposal.sh"),
                "--chat",
                "oc_Live1",
                "--message",
                "om_OrigReq1",
                "--input",
                str(self.payload_file),
                "--send",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)
        self.assertEqual(summary["version_label"], "V1")
        self.assertEqual(summary["review_card_message_id"], "om_CardReal1")
        self.assertEqual(summary["preview_image_message_id"], "om_ImgPrev1")
        self.assertEqual(summary["delivery_state"], "DELIVERED")
        base_sha = self.engine.jobs[summary["job_id"]]["base_snapshot_sha256"]

        # Quoting preview image MUST fail with clear Chinese guidance.
        rc_img, out_img = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text="确认 V1",
            quoted_proposal_id="V1",
            quoted_message_id="om_ImgPrev1",
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc_img, 4)
        self.assertEqual(out_img["code"], "QUOTED_IMAGE_NOT_CARD")
        self.assertIn("预览图片", out_img["user_message"])

        # Quoting user's original question MUST fail with QUOTED_SOURCE_NOT_CARD.
        rc_src, out_src = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text="确认 V1",
            quoted_proposal_id="V1",
            quoted_message_id="om_OrigReq1",
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc_src, 4)
        self.assertEqual(out_src["code"], "QUOTED_SOURCE_NOT_CARD")
        self.assertIn("原始提问", out_src["user_message"])

        # Quoting the actual review card with `确认 V1。` succeeds!
        rc_ok, out_ok = confirm_proposal.process_confirmation(
            chat_id="oc_Live1",
            sender_open_id="ou_Owner1",
            text="确认 V1。",
            quoted_proposal_id=summary["proposal_id"],
            quoted_message_id="om_CardReal1",
            current_base_snapshot_sha256=base_sha,
            config_path=self.config_yaml,
            work_root=data_root,
        )
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertEqual(out_ok["state"], "APPROVED_PENDING_WRITER")
        self.assertIn("方案 V1", out_ok["user_message"])

    def test_worker_complete_immediate_notification_and_freshness_gates(self) -> None:
        work_dir = self.base / "worker-work"
        outbox_dir = self.base / "worker-outbox"
        env = dict(
            os.environ,
            BOT_SKIP_DOTENV="1",
            BOT_ROOT=str(ROOT),
            BOT_WORK_DIR=str(work_dir),
            FEISHU_OUTBOX_DIR=str(outbox_dir),
        )

        # 1. Fresh successful worker immediately queues an exact-ID reply mentioning sender.
        res_path = work_dir / "t-fast-1" / "RESULT.md"
        ok_cmd = [
            str(ROOT / "scripts/run-worker.sh"),
            "--task-id",
            "t-fast-1",
            "--chat",
            "oc_Canary1",
            "--message",
            "om_SrcFast1",
            "--sender",
            "ou_Owner1",
            "--sender-name",
            "Alice",
            "--title",
            "工站校核",
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(res_path)!r}).write_text('全部 3 项指标通过', encoding='utf-8')",
        ]
        r_ok = subprocess.run(ok_cmd, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        st_ok = json.loads(r_ok.stdout)
        self.assertEqual(st_ok["status"], "COMPLETED")
        self.assertTrue(st_ok["notified"])
        replies = list(outbox_dir.glob("*_reply.md"))
        self.assertEqual(len(replies), 1)
        reply_text = replies[0].read_text(encoding="utf-8")
        self.assertIn("feishu_chat_id: oc_Canary1", reply_text)
        self.assertIn("feishu_message_id: om_SrcFast1", reply_text)
        self.assertIn('<at user_id="ou_Owner1">Alice</at>', reply_text)
        self.assertIn("全部 3 项指标通过", reply_text)

        # 2. Stale RESULT.md (older than task start) fails verification and reports clear 3-part failure.
        stale_dir = work_dir / "t-stale-1"
        stale_dir.mkdir(parents=True)
        stale_res = stale_dir / "RESULT.md"
        stale_res.write_text("old stale output", encoding="utf-8")
        old_ts = time.time() - 120
        os.utime(stale_res, (old_ts, old_ts))
        r_stale = subprocess.run(
            [
                str(ROOT / "scripts/run-worker.sh"),
                "--task-id",
                "t-stale-1",
                "--chat",
                "oc_Canary1",
                "--message",
                "om_SrcStale1",
                "--dry-run",
                "--",
                sys.executable,
                "-c",
                "print('did not write fresh result')",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_stale.returncode, 1)
        st_stale = json.loads(r_stale.stdout)
        self.assertEqual(st_stale["verification_code"], "RESULT_STALE")
        self.assertFalse(st_stale["notified"])


if __name__ == "__main__":
    unittest.main()
