import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_DIR = REPO_ROOT / "easytier-magisk"
COMMON_SH = MODULE_DIR / "common.sh"
CUSTOMIZE_SH = MODULE_DIR / "customize.sh"


def run_sh(
    script: str,
    env: dict[str, str],
    cwd: Path,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess:
    merged = os.environ.copy()
    merged.update(env)
    command = ["sh", "-c", script]
    if args:
        command += ["sh", *args]
    return subprocess.run(
        command,
        cwd=str(cwd),
        env=merged,
        capture_output=True,
        text=True,
    )


class CommandArgsTokenizerTest(unittest.TestCase):
    def tokenize(self, content: str) -> list[str]:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            data_dir = base / "data"
            data_dir.mkdir()
            args_file = data_dir / "command_args"
            args_file.write_text(content, encoding="utf-8")
            result = run_sh(
                '. "$COMMON_SH"; command_args_tokens',
                {"ET_DATA_DIR": str(data_dir), "COMMON_SH": str(COMMON_SH)},
                base,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

    def test_splits_whitespace_and_ignores_comments(self):
        tokens = self.tokenize(
            "# comment --ignored\n"
            "--config-server udp://1.2.3.4:22020/admin\n"
            "\n"
            "  --machine-id android-phone  \n"
        )
        self.assertEqual(
            tokens,
            ["--config-server", "udp://1.2.3.4:22020/admin", "--machine-id", "android-phone"],
        )

    def test_keeps_quoted_values_with_spaces(self):
        tokens = self.tokenize(
            '-c "/data/adb/a b.toml"\n'
            "-c '/data/adb/c d.toml'\n"
            "--esc=a\\ b\n"
        )
        self.assertEqual(
            tokens,
            ["-c", "/data/adb/a b.toml", "-c", "/data/adb/c d.toml", "--esc=a b"],
        )

    def test_handles_crlf(self):
        tokens = self.tokenize("--no-tun\r\n-c /data/adb/a.toml\r\n")
        self.assertEqual(tokens, ["--no-tun", "-c", "/data/adb/a.toml"])


class OptionMatcherTest(unittest.TestCase):
    def check(self, *args: str) -> bool:
        with tempfile.TemporaryDirectory() as temp_dir:
            result = run_sh(
                '. "$COMMON_SH"; args_contain_any "$@"',
                {"COMMON_SH": str(COMMON_SH), "ET_DATA_DIR": temp_dir},
                Path(temp_dir),
                args=list(args),
            )
            self.assertIn(result.returncode, (0, 1), result.stderr)
            return result.returncode == 0

    def test_matches_plain_and_equals_form(self):
        self.assertTrue(self.check("--file-log-dir", "--file-log-dir", "/tmp"))
        self.assertTrue(self.check("--file-log-dir", "--file-log-dir=/tmp"))

    def test_does_not_match_option_text_inside_value(self):
        self.assertFalse(self.check("--file-log-dir", "-c", "/tmp/a --file-log-dir b"))

    def test_short_flag_match(self):
        self.assertTrue(self.check("-r", "-r", "127.0.0.1:15888"))
        self.assertFalse(self.check("-r", "--relay-network-whitelist", "*"))


class IpRuleTest(unittest.TestCase):
    def run_with_stub(self, script: str, rule_output: str) -> tuple[str, subprocess.CompletedProcess]:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            bin_dir = base / "bin"
            bin_dir.mkdir()
            calls = base / "ip.calls"
            stub = bin_dir / "ip"
            stub.write_text(
                "#!/bin/sh\n"
                'echo "$@" >> "$IP_CALLS"\n'
                'case "$*" in\n'
                '  *"rule show"*) printf "%b" "$IP_RULE_OUTPUT" ;;\n'
                "esac\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            result = run_sh(
                script,
                {
                    "COMMON_SH": str(COMMON_SH),
                    "IP_CALLS": str(calls),
                    "IP_RULE_OUTPUT": rule_output,
                    "ET_DATA_DIR": str(base / "data"),
                    "PATH": bin_dir.as_posix() + ":" + os.environ.get("PATH", ""),
                },
                base,
            )
            recorded = calls.read_text(encoding="utf-8") if calls.exists() else ""
            return recorded, result

    def test_adds_pref_30000_rule_before_android_unreachable(self):
        calls, result = self.run_with_stub(
            '. "$COMMON_SH"; ensure_ip_rule', "32000:\tfrom all unreachable\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rule add pref 30000 from all lookup main", calls)
        self.assertIn("-6 rule add pref 30000 from all lookup main", calls)

    def test_skips_existing_rules(self):
        calls, result = self.run_with_stub(
            '. "$COMMON_SH"; ensure_ip_rule',
            "30000:\tfrom all lookup main\n32000:\tfrom all unreachable\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("rule add", calls)

    def test_does_not_treat_legacy_32766_rule_as_present(self):
        calls, result = self.run_with_stub(
            '. "$COMMON_SH"; ensure_ip_rule',
            "32766:\tfrom all lookup main\n32000:\tfrom all unreachable\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rule add pref 30000 from all lookup main", calls)

    def test_remove_ip_rule(self):
        calls, result = self.run_with_stub('. "$COMMON_SH"; remove_ip_rule', "")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rule del pref 30000 from all lookup main", calls)
        self.assertIn("-6 rule del pref 30000 from all lookup main", calls)


class CustomizeInstallerTest(unittest.TestCase):
    def prepare_modpath(self, modpath: Path, arches=("arm", "arm64", "x64"), core_bytes: bytes = b"\x7fELFdummy"):
        config_dir = modpath / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('instance_name = "default"\n', encoding="utf-8")
        (config_dir / "module.conf").write_text("WEB_ENABLE=0\n", encoding="utf-8")
        (config_dir / "command_args.sample").write_text("# sample\n", encoding="utf-8")

        for script in ("run.sh", "common.sh", "service.sh", "action.sh", "hotspot_nat.sh", "uninstall.sh"):
            script_path = modpath / script
            script_path.write_text("#!/system/bin/sh\n", encoding="utf-8")
            script_path.chmod(0o644)

        for arch in arches:
            arch_dir = modpath / "easytier" / arch
            arch_dir.mkdir(parents=True)
            for name in ("easytier-core", "easytier-cli", "easytier-web-embed"):
                binary = arch_dir / name
                binary.write_bytes(core_bytes if name == "easytier-core" else b"\x7fELFaux")
                # 模拟 Magisk / KernelSU 解压后默认 0644（无执行权限）的状态。
                binary.chmod(0o644)

    def run_customize(
        self,
        modpath: Path,
        data_dir: Path,
        arch: str = "arm64",
        api: str = "34",
    ) -> tuple[subprocess.CompletedProcess, str]:
        perm_log = modpath.parent / "perm.log"
        wrapper = (
            'ui_print() { printf "%s\\n" "$*"; }\n'
            'abort() { printf "ABORT: %s\\n" "$*" >&2; exit 1; }\n'
            'set_perm() {\n'
            '  printf "set_perm %s %s %s %s\\n" "$1" "$2" "$3" "$4" >> "$PERM_LOG"\n'
            '  chmod "$4" "$1"\n'
            '}\n'
            'set_perm_recursive() {\n'
            '  printf "set_perm_recursive %s %s %s %s %s\\n" "$1" "$2" "$3" "$4" "$5" >> "$PERM_LOG"\n'
            '  find "$1" -type d -exec chmod "$4" {} +\n'
            '  find "$1" -type f -exec chmod "$5" {} +\n'
            '}\n'
            '. "$CUSTOMIZE_SH"\n'
        )
        result = run_sh(
            wrapper,
            {
                "CUSTOMIZE_SH": CUSTOMIZE_SH.as_posix(),
                "MODPATH": modpath.as_posix(),
                "ET_DATA_DIR": data_dir.as_posix(),
                "PERM_LOG": perm_log.as_posix(),
                "ARCH": arch,
                "API": api,
            },
            modpath.parent,
        )
        recorded = perm_log.read_text(encoding="utf-8") if perm_log.exists() else ""
        return result, recorded

    def test_installs_when_extracted_binaries_are_mode_0644(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            modpath = base / "mod"
            data_dir = base / "data"
            self.prepare_modpath(modpath)

            result, perm_log = self.run_customize(modpath, data_dir, arch="arm64")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((modpath / "easytier" / "arm64" / "easytier-core").is_file())
            self.assertFalse((modpath / "easytier" / "arm").exists())
            self.assertFalse((modpath / "easytier" / "x64").exists())
            self.assertIn(f"set_perm_recursive {(modpath / 'easytier').as_posix()} 0 0 0755 0755", perm_log)
            self.assertTrue((data_dir / "config.toml").is_file())
            self.assertTrue((data_dir / "module.conf").is_file())
            self.assertTrue((data_dir / "command_args.sample").is_file())

    def test_normalizes_x86_64_to_x64(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            modpath = base / "mod"
            data_dir = base / "data"
            self.prepare_modpath(modpath)

            result, _ = self.run_customize(modpath, data_dir, arch="x86_64")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((modpath / "easytier" / "x64" / "easytier-core").is_file())
            self.assertFalse((modpath / "easytier" / "arm64").exists())

    def test_aborts_when_core_binary_is_missing_or_empty(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            modpath = base / "mod_missing"
            self.prepare_modpath(modpath, arches=("arm", "x64"))
            result, _ = self.run_customize(modpath, base / "data_missing", arch="arm64")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("模块包缺少 arm64 二进制", result.stderr)

            modpath_empty = base / "mod_empty"
            self.prepare_modpath(modpath_empty, core_bytes=b"")
            result_empty, _ = self.run_customize(modpath_empty, base / "data_empty", arch="arm64")
            self.assertNotEqual(result_empty.returncode, 0)
            self.assertIn("模块包缺少 arm64 二进制", result_empty.stderr)

    def test_aborts_on_unsupported_arch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            modpath = base / "mod"
            self.prepare_modpath(modpath)
            result, _ = self.run_customize(modpath, base / "data", arch="x86")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("不支持的架构: x86", result.stderr)

    def test_migrates_legacy_yaml_and_preserves_existing_module_conf(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            modpath = base / "mod"
            data_dir = base / "data"
            data_dir.mkdir()
            (data_dir / "config.yaml").write_text("legacy = true\n", encoding="utf-8")
            (data_dir / "module.conf").write_text("WEB_ENABLE=1\n", encoding="utf-8")
            self.prepare_modpath(modpath)

            result, _ = self.run_customize(modpath, data_dir, arch="arm64")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((data_dir / "config.yaml").exists())
            self.assertEqual((data_dir / "config.toml").read_text(encoding="utf-8"), "legacy = true\n")
            self.assertEqual((data_dir / "module.conf").read_text(encoding="utf-8"), "WEB_ENABLE=1\n")


class BusyboxHelperTest(unittest.TestCase):
    def make_stub(self, path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_prefers_kernelsu_and_apatch_busybox_over_magisk(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            adb = Path(temp_dir) / "adb"
            magisk_bb = self.make_stub(adb / "magisk" / "busybox")
            ksu_bb = self.make_stub(adb / "ksu" / "bin" / "busybox")
            ap_bb = self.make_stub(adb / "ap" / "bin" / "busybox")

            res_ksu = run_sh(
                '. "$COMMON_SH"; find_busybox',
                {"COMMON_SH": COMMON_SH.as_posix(), "ET_ADB_DIR": adb.as_posix(), "KSU": "true"},
                adb,
            )
            self.assertEqual(res_ksu.returncode, 0, res_ksu.stderr)
            self.assertEqual(res_ksu.stdout.strip(), ksu_bb.as_posix())

            res_ap = run_sh(
                '. "$COMMON_SH"; find_busybox',
                {"COMMON_SH": COMMON_SH.as_posix(), "ET_ADB_DIR": adb.as_posix(), "APATCH": "true"},
                adb,
            )
            self.assertEqual(res_ap.returncode, 0, res_ap.stderr)
            self.assertEqual(res_ap.stdout.strip(), ap_bb.as_posix())

            res_default = run_sh(
                '. "$COMMON_SH"; find_busybox',
                {"COMMON_SH": COMMON_SH.as_posix(), "ET_ADB_DIR": adb.as_posix()},
                adb,
            )
            self.assertEqual(res_default.returncode, 0, res_default.stderr)
            self.assertEqual(res_default.stdout.strip(), magisk_bb.as_posix())

    def test_falls_back_to_ksu_busybox_when_magisk_absent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            adb = Path(temp_dir) / "adb"
            ksu_bb = self.make_stub(adb / "ksu" / "bin" / "busybox")

            res = run_sh(
                '. "$COMMON_SH"; find_busybox',
                {"COMMON_SH": COMMON_SH.as_posix(), "ET_ADB_DIR": adb.as_posix()},
                adb,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), ksu_bb.as_posix())

    def test_run_module_script_sets_ash_standalone(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            out_file = base / "bb.out"
            fake_bb = self.make_stub(
                base / "busybox",
                '#!/bin/sh\nprintf "ASH=%s ARGS=%s\\n" "$ASH_STANDALONE" "$*" > "$BB_OUT"\n',
            )
            res = run_sh(
                '. "$COMMON_SH"; run_module_script /tmp/demo.sh arg1',
                {
                    "COMMON_SH": COMMON_SH.as_posix(),
                    "ET_BUSYBOX": fake_bb.as_posix(),
                    "BB_OUT": out_file.as_posix(),
                },
                base,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "ASH=1 ARGS=sh /tmp/demo.sh arg1")

    def test_start_module_daemon_creates_log_dir_and_runs_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            log_file = base / "nested" / "log" / "module.log"
            marker = base / "started.txt"
            target = self.make_stub(
                base / "worker.sh",
                '#!/bin/sh\necho "daemon-ok"\necho "started" > "$MARKER"\n',
            )
            res = run_sh(
                '. "$COMMON_SH"; start_module_daemon "$LOG_FILE" "$TARGET"',
                {
                    "COMMON_SH": COMMON_SH.as_posix(),
                    "ET_BUSYBOX": (base / "no-such-busybox").as_posix(),
                    "LOG_FILE": log_file.as_posix(),
                    "TARGET": target.as_posix(),
                    "MARKER": marker.as_posix(),
                },
                base,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            deadline = time.time() + 5
            while time.time() < deadline and not marker.exists():
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "daemon script did not execute")
            self.assertIn("daemon-ok", log_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
