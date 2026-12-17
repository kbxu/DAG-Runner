from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dagrunner.satellite.agent import SatelliteAgent, SatelliteAgentConfig, _AgentJob
from dagrunner.satellite.protocol import JobSpec
from dagrunner.scripting import _posix_default_env, default_env


class DefaultEnvTest(unittest.TestCase):
    def test_posix_default_env_strips_conda_and_pythonpath(self) -> None:
        raw = {
            "HOME": "/home/ops",
            "USER": "ops",
            "PATH": (
                "/opt/software/miniconda3/envs/dagrunner/bin:"
                "/opt/software/miniconda3/bin:"
                "/opt/software/miniconda3/condabin:"
                "/usr/local/bin:/usr/bin:/bin"
            ),
            "CONDA_PREFIX": "/opt/software/miniconda3/envs/dagrunner",
            "CONDA_PREFIX_1": "/opt/software/miniconda3/",
            "CONDA_DEFAULT_ENV": "dagrunner",
            "CONDA_SHLVL": "2",
            "CONDA_EXE": "/opt/software/miniconda3/bin/conda",
            "CONDA_PYTHON_EXE": "/opt/software/miniconda3/bin/python",
            "CONDA_PROMPT_MODIFIER": "(dagrunner) ",
            "_CE_CONDA": "",
            "_CE_M": "",
            "PYTHONPATH": "/opt/software/dag-runner",
            "LANG": "en_US.UTF-8",
        }

        cleaned = _posix_default_env(raw)

        self.assertEqual(cleaned["HOME"], "/home/ops")
        self.assertEqual(cleaned["USER"], "ops")
        self.assertEqual(cleaned["LANG"], "en_US.UTF-8")
        self.assertEqual(
            cleaned["PATH"],
            "/opt/software/miniconda3/condabin:/usr/local/bin:/usr/bin:/bin",
        )
        for key in (
            "CONDA_PREFIX",
            "CONDA_PREFIX_1",
            "CONDA_DEFAULT_ENV",
            "CONDA_SHLVL",
            "CONDA_EXE",
            "CONDA_PYTHON_EXE",
            "CONDA_PROMPT_MODIFIER",
            "_CE_CONDA",
            "_CE_M",
            "PYTHONPATH",
        ):
            self.assertNotIn(key, cleaned)

    def test_posix_default_env_never_strips_system_bin_dirs(self) -> None:
        raw = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "CONDA_PREFIX": "/usr",
            "CONDA_PREFIX_1": "/",
        }

        cleaned = _posix_default_env(raw)

        self.assertEqual(cleaned["PATH"], "/usr/local/bin:/usr/bin:/bin")
        self.assertNotIn("CONDA_PREFIX", cleaned)
        self.assertNotIn("CONDA_PREFIX_1", cleaned)

    @unittest.skipUnless(os.name == "nt", "Windows-specific default_env check")
    def test_windows_default_env_strips_runtime_conda_and_pythonpath(self) -> None:
        fake_env = {
            "CONDA_DEFAULT_ENV": "dagrunner",
            "CONDA_PREFIX": r"C:\miniconda3\envs\dagrunner",
            "CONDA_SHLVL": "1",
            "_CE_CONDA": "1",
            "_CE_M": "1",
            "PYTHONPATH": r"D:\PyProjects\dag-runner",
        }
        with mock.patch.dict(os.environ, fake_env, clear=False):
            cleaned = default_env()
        upper_keys = {k.upper() for k in cleaned}
        self.assertNotIn("CONDA_DEFAULT_ENV", upper_keys)
        self.assertNotIn("CONDA_PREFIX", upper_keys)
        self.assertNotIn("CONDA_SHLVL", upper_keys)
        self.assertNotIn("_CE_CONDA", upper_keys)
        self.assertNotIn("_CE_M", upper_keys)
        # Runtime-only PYTHONPATH is stripped unless persisted in registry.
        if "PYTHONPATH" in upper_keys:
            actual = next(v for k, v in cleaned.items() if k.upper() == "PYTHONPATH")
            self.assertNotEqual(actual, r"D:\PyProjects\dag-runner")

    def test_satellite_execute_job_passes_default_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = SatelliteAgentConfig(
                alias="sat-test",
                master_url="https://127.0.0.1:7119",
                token="secret",
                cert=str(root / "cert.pem"),
                key=str(root / "key.pem"),
                log_dir=str(root / "logs"),
            )
            agent = SatelliteAgent(config)
            spec = JobSpec(
                job_id="job_env_test",
                workflow_name="wf_test",
                run_id="run_test",
                task_name="task_a",
                command="echo ok",
            )
            job = _AgentJob(
                job_id=spec.job_id,
                spec=spec,
                transport="forward",
                log_file=root / "logs" / "job_env_test.log",
            )

            sentinel_env = {"PATH": "/usr/bin", "CLEAN": "1"}
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = 0
            fake_proc.returncode = 0

            with (
                mock.patch("dagrunner.satellite.agent.default_env", return_value=sentinel_env) as mock_env,
                mock.patch("dagrunner.satellite.agent.subprocess.Popen", return_value=fake_proc) as mock_popen,
            ):
                agent._execute_job(job)

            mock_env.assert_called_once()
            mock_popen.assert_called_once()
            self.assertIs(mock_popen.call_args.kwargs["env"], sentinel_env)


if __name__ == "__main__":
    unittest.main()
