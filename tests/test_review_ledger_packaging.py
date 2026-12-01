"""test_review_ledger_packaging.py 核对累计台账随同版引擎打包，不启动审核或接触现有安装。"""

import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE / "runner"))
import install as installer


class ReviewLedgerPackagingTests(unittest.TestCase):
    def test_ledger_source_is_required_and_changes_the_engine_identity(self):
        """test_ledger_source_is_required_and_changes_the_engine_identity() 使新台账代码不能游离于固定任务的引擎身份之外。"""
        sources = installer.engine_sources(ENGINE)
        self.assertIn("runner/review_ledger.py", sources)
        original = {name: path.read_bytes() for name, path in sources.items()}
        changed = dict(original)
        changed["runner/review_ledger.py"] += b"\n# synthetic packaging change\n"
        self.assertNotEqual(installer.engine_digest(original), installer.engine_digest(changed))

    def test_temporary_install_copies_an_importable_ledger_with_matching_digest(self):
        """test_temporary_install_copies_an_importable_ledger_with_matching_digest() 从真实安装复制得到可独立导入的台账并核对摘要。

        宿主和控制目录都在一次性目录；占位 Agent 只供配置核验，若被意外启动会立即失败。
        """
        with tempfile.TemporaryDirectory(prefix="clarity-ledger-package-") as temporary:
            host = Path(temporary).resolve()
            state = host / ".clarity/.local"
            (host / "rules.md").write_text("Synthetic adopted rules for packaging only.\n")
            command = [sys.executable, "-c", "raise SystemExit('Unexpected model invocation')"]
            args = argparse.Namespace(repo=str(host), basis=["rules.md"], codex_bin=None,
                agent="custom", agent_command=command, agent_bin=None, model=None, reviewers=2, timeout=1)
            # 只固定这次夹具的控制目录，不模拟复制或摘要流程；外部 Agent 环境偏好不能改变本测试的占位程序。
            with patch.object(installer, "review_location", return_value=(host, state, False)), redirect_stdout(io.StringIO()):
                installer.install(args, with_hook=False, preserved_config={"agent": "custom", "agent_command": command})
            installed = state / "engine"
            sources = installer.engine_sources(installed)
            self.assertEqual(sources["runner/review_ledger.py"].read_bytes(), (ENGINE / "runner/review_ledger.py").read_bytes())
            config = json.loads((state / "config.json").read_text())
            self.assertEqual(config["engine_digest"], installer.engine_digest({name: path.read_bytes() for name, path in sources.items()}))
            # 隔离导入只使用安装副本，防止工作树搜索路径恰好补上安装包缺失的新模块。
            probe = "import sys; sys.path.insert(0, sys.argv[1]); import review_ledger; assert callable(review_ledger.create_ledger)"
            imported = subprocess.run([sys.executable, "-I", "-c", probe, str(installed / "runner")],
                                      cwd=host, capture_output=True, text=True, timeout=10)
            self.assertEqual(imported.returncode, 0, imported.stdout + imported.stderr)
            self.assertFalse((host / ".git").exists())


if __name__ == "__main__":
    unittest.main()
