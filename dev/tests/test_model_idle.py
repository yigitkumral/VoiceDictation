"""Modeller ilk kullanimda yuklenir, bosta birakilir; kayit, toplanti ve wake dinlemesi kullanim sayilir."""
import ast
import gc
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np


SOURCE = Path(__file__).resolve().parents[2] / "dev/dictation.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
NAMES = {"State", "StateMachine", "_whisper_loaded", "load_model", "_warm_models", "_unload_idle_models",
         "_release_mlx_cache"}


def load(**extra):
    from enum import Enum
    ns = dict(np=np, gc=gc, sys=sys, time=time, threading=threading, Enum=Enum, log=Mock(), sound_error=Mock(),
              transcribe_lock=threading.Lock(), IS_MAC=False, USE_MLX=False, SAMPLE_RATE=16000,
              MODEL_SIZE="turbo", DEVICE="cuda", COMPUTE_TYPE="float16", MODEL_IDLE_SECONDS=600,
              MLX_MODEL_REPO="repo", MLX_CACHE_LIMIT_BYTES=64 << 20, mx=Mock(), mlx_whisper=Mock(),
              model=None, _model_used_at=0.0, wake_word_enabled=False, lecture_active=False,
              _cleanup_server=None, _start_cleanup_server=Mock(), _stop_cleanup_server=Mock(),
              WhisperModel=Mock(side_effect=lambda *a, **k: Mock(transcribe=Mock(return_value=([], None)))))
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in NAMES:
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), ns)
    ns.update(extra)
    ns["sm"] = ns["StateMachine"]()
    return ns


def idle(ns):
    ns["_model_used_at"] = time.monotonic() - 601


class LoadTests(unittest.TestCase):
    def test_second_use_keeps_the_same_model(self):
        ns = load()
        ns["load_model"]()
        first = ns["model"]
        ns["load_model"]()
        self.assertIs(ns["model"], first)
        ns["WhisperModel"].assert_called_once()
        self.assertGreater(ns["_model_used_at"], 0)

    def test_full_gpu_falls_back_to_cpu_once(self):
        cpu = Mock()
        ns = load(WhisperModel=Mock(side_effect=[RuntimeError("CUDA out of memory"), cpu]))
        ns["load_model"]()
        self.assertIs(ns["model"], cpu)
        self.assertEqual(ns["WhisperModel"].call_args.kwargs, dict(device="cpu", compute_type="int8"))

    def test_cpu_failure_is_not_hidden(self):
        ns = load(DEVICE="cpu", COMPUTE_TYPE="int8", WhisperModel=Mock(side_effect=RuntimeError("missing")))
        with self.assertRaises(RuntimeError):
            ns["load_model"]()
        self.assertIsNone(ns["model"])

    def test_warm_loads_both_models_and_survives_failure(self):
        for problem in (None, RuntimeError("gpu")):
            ns = load(load_model=Mock(side_effect=problem))
            ns["_warm_models"]()
            for thread in threading.enumerate():
                if thread.name == "dictation-warm":
                    thread.join(2)
            ns["_start_cleanup_server"].assert_called_once()
            ns["load_model"].assert_called_once()
            self.assertFalse(ns["transcribe_lock"].locked())
            self.assertEqual(ns["log"].error.called, problem is not None)


class UnloadTests(unittest.TestCase):
    def setUp(self):
        self.ns = load(_cleanup_server={})
        self.ns["load_model"]()

    def kept(self):
        self.ns["_unload_idle_models"]()
        self.assertIsNotNone(self.ns["model"])
        self.ns["_stop_cleanup_server"].assert_not_called()
        self.assertFalse(self.ns["transcribe_lock"].locked())

    def test_recent_use_keeps_models(self):
        self.kept()

    def test_idle_releases_both_and_next_use_loads_again(self):
        idle(self.ns)
        self.ns["_unload_idle_models"]()
        self.assertIsNone(self.ns["model"])
        self.ns["_stop_cleanup_server"].assert_called_once()
        self.assertFalse(self.ns["transcribe_lock"].locked())
        self.ns["load_model"]()
        self.assertIsNotNone(self.ns["model"])

    def test_recording_meeting_and_wake_count_as_use(self):
        for name in ("recording", "lecture_active", "wake_word_enabled"):
            with self.subTest(name=name):
                idle(self.ns)
                if name == "recording":
                    self.ns["sm"].force(self.ns["State"].RECORDING)
                else:
                    self.ns[name] = True
                self.kept()
                self.ns["sm"].force(self.ns["State"].LISTENING)
                self.ns[name] = False
                self.kept()  # sure, kullanim bitince yeniden baslar

    def test_running_transcription_is_never_interrupted(self):
        idle(self.ns)
        with self.ns["transcribe_lock"]:
            self.ns["_unload_idle_models"]()
        self.assertIsNotNone(self.ns["model"])
        self.ns["_stop_cleanup_server"].assert_not_called()

    def test_nothing_loaded_stays_quiet(self):
        ns = load()
        ns["_unload_idle_models"]()
        ns["_stop_cleanup_server"].assert_not_called()
        ns["log"].info.assert_not_called()

    def test_mac_drops_library_model_and_metal_buffers(self):
        holder = SimpleNamespace(model=object(), model_path="repo")
        with patch.dict(sys.modules, {"mlx_whisper.transcribe": SimpleNamespace(ModelHolder=holder)}):
            ns = load(IS_MAC=True, USE_MLX=True, DEVICE="mlx")
            ns["_unload_idle_models"]()
        self.assertIsNone(holder.model)
        self.assertIsNone(holder.model_path)
        ns["mx"].clear_cache.assert_called_once()


if __name__ == "__main__":
    unittest.main()
