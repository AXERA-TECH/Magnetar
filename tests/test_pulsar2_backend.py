"""Pulsar2 后端（独立包，无 Docker）解析与执行测试。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import magnetar.pulsar2_util as pulsar2_util  # noqa: E402

from magnetar.pulsar2_util import (  # noqa: E402
    _ensure_package_license,
    _discover_package,
    extract_pulsar2_proto,
    find_pulsar2_home,
    parse_backend,
    require_pulsar2_version,
    resolve_backend,
    run_pulsar2,
)


def _fake_package_home() -> Path:
    """构造一个最小独立包：main.py 存根 + install license + proto。"""
    home = Path(tempfile.mkdtemp(prefix="pulsar2_pkg_test_"))
    (home / "bin").mkdir()
    (home / "bin" / "pulsar2").write_text("#!/bin/bash\necho stub\n", encoding="utf-8")
    (home / "bin" / "pulsar2").chmod(0o755)
    main = home / "pulsar2" / "axnn" / "yamain"
    main.mkdir(parents=True)
    (main / "main.py").write_text(
        "import os, sys\n"
        "print('MAIN', sys.argv[1:])\n"
        "print('FLOAT=' + os.environ.get('FLOAT_MATMUL_USE_CONV_EU', ''))\n"
        "print('WS_IN_PYTHONPATH', 'pulsar2' in os.environ.get('PYTHONPATH', ''))\n",
        encoding="utf-8",
    )
    (home / "install").mkdir()
    (home / "install" / "Unlocked_20230901_perpetual.v2c").write_bytes(b"fake-license")
    cfg = home / "pulsar2" / "axnn" / "yamain" / "config"
    cfg.mkdir(parents=True)
    (cfg / "common.proto").write_text('enum DataType { U8 = 1; FP32 = 10; }\n', encoding="utf-8")
    (cfg / "build_config.proto").write_text(
        'enum ModelType { ONNX = 0; }\nmessage BuildConfig { string input = 1; }\n',
        encoding="utf-8",
    )
    return home


class Pulsar2BackendTest(unittest.TestCase):
    def setUp(self):
        self.home = _fake_package_home()
        self._old_home = os.environ.get("PULSAR2_HOME")
        os.environ["PULSAR2_HOME"] = str(self.home)
        self._hasp_tmp = tempfile.TemporaryDirectory(prefix="pulsar2_hasp_test_")
        self.hasp = Path(self._hasp_tmp.name)
        self._old_hasp = os.environ.get("HASP_HOME")
        os.environ["HASP_HOME"] = str(self.hasp)

    def tearDown(self):
        if self._old_hasp is None:
            os.environ.pop("HASP_HOME", None)
        else:
            os.environ["HASP_HOME"] = self._old_hasp
        self._hasp_tmp.cleanup()
        if self._old_home is None:
            os.environ.pop("PULSAR2_HOME", None)
        else:
            os.environ["PULSAR2_HOME"] = self._old_home

    def test_find_and_resolve_package(self):
        self.assertEqual(find_pulsar2_home(), self.home)
        handle = resolve_backend()
        self.assertTrue(handle.startswith("pkg:"))
        kind, name = parse_backend(handle)
        self.assertEqual((kind, Path(name)), ("package", self.home))

    def test_parse_backend_package(self):
        self.assertEqual(parse_backend("pkg:/x"), ("package", "/x"))
        self.assertEqual(parse_backend("/x"), ("package", "/x"))

    def test_docker_backend_rejected(self):
        """强制非 Docker：img: 句柄必须报错而不是回退。"""
        from magnetar.errors import MagnetarError
        with self.assertRaises(MagnetarError):
            parse_backend("img:pulsar2:7.0")

    def test_discovery_picks_latest_release(self):
        from unittest import mock
        paths = [
            "6.0/ax_pulsar2_6.0_lite_package.tar.gz",
            "7.0/ax_pulsar2_7.0_lite_package.tar.gz",
            "7.0-patch1/ax_pulsar2_7.0_patch1_lite_package.tar.gz",
            "6.0-temp-6e4f8eda/ax_pulsar2_20260612_temp_6e4f8eda_lite_package.tar.gz",
        ]
        with mock.patch.object(pulsar2_util, "_hf_files", return_value=paths), \
                mock.patch.object(pulsar2_util, "_modelscope_dirs",
                                  return_value=[]):
            pkg = _discover_package({"PULSAR2_SOURCE": "hf"}, None, "lite")
        self.assertEqual(pkg["dir"], "7.0-patch1")
        self.assertNotIn("temp", pkg["dir"])

    def test_local_lookup_defaults_to_8_0(self):
        from unittest import mock
        cache = Path(tempfile.mkdtemp(prefix="pulsar2_cache_test_"))
        for label in ("7.0-patch1", "8.0"):
            pkg = cache / label
            (pkg / "bin").mkdir(parents=True)
            (pkg / "bin" / "pulsar2").touch()
        with mock.patch.object(pulsar2_util, "PACKAGE_CACHE_ROOT", cache), \
                mock.patch.dict(os.environ, {"PULSAR2_HOME": ""}):
            self.assertEqual(find_pulsar2_home(), cache / "8.0")

    def test_require_version_blocks_old_recognized_package(self):
        from magnetar.errors import MagnetarError
        require_pulsar2_version("pkg:/tmp/8.0", "8.0", capability="AX8860")
        with self.assertRaises(MagnetarError) as ctx:
            require_pulsar2_version(
                "pkg:/tmp/7.0-patch1", "8.0", capability="AX8860"
            )
        self.assertEqual(ctx.exception.code, "blocked_pulsar2")
        # 用户自建目录无法识别版本时不误拦截。
        require_pulsar2_version("pkg:/opt/custom-pulsar2", "8.0", capability="AX8860")

    def test_run_pulsar2_package_mode(self):
        out = run_pulsar2(
            f"pkg:{self.home}",
            str(self.home),
            "FLOAT_MATMUL_USE_CONV_EU=1 pulsar2 build --config x.json",
            timeout=60,
        )
        self.assertIn("MAIN ['build', '--config', 'x.json']", out)
        self.assertIn("FLOAT=1", out)
        self.assertIn("WS_IN_PYTHONPATH True", out)
        # license 自动安装
        self.assertTrue(
            (self.hasp / "installed" / "32434" / "Unlocked_20230901_perpetual.v2c").is_file()
        )

    def test_license_overwrites_changed_v2c(self):
        dst = _ensure_package_license(self.home, force=True)
        target = dst / "Unlocked_20230901_perpetual.v2c"
        self.assertTrue(target.is_file())
        self.assertTrue((dst / ".magnetar-license.json").is_file())
        # 模拟旧包/残留：本地 v2c 内容变化后必须覆盖并清理损坏卷
        v2c = self.home / "install" / "Unlocked_20230901_perpetual.v2c"
        v2c.write_bytes(b"new-license")
        _ensure_package_license(self.home)
        self.assertEqual(target.read_bytes(), b"new-license")

    def test_run_pulsar2_package_missing_main(self):
        empty = Path(tempfile.mkdtemp())
        with self.assertRaises(RuntimeError):
            run_pulsar2(f"pkg:{empty}", str(empty), "pulsar2 version", timeout=60)

    def test_extract_proto_package(self):
        files = extract_pulsar2_proto(f"pkg:{self.home}", force=True)
        self.assertTrue(files["common.proto"].is_file())
        self.assertTrue(files["build_config.proto"].is_file())
        self.assertIn("DataType", files["common.proto"].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
