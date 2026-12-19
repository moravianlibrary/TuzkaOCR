from __future__ import annotations

import threading
from dataclasses import dataclass

import numpy as np
import onnxruntime as ort

_SHARED_ARENA_LOCK = threading.Lock()
_shared_arena_keep_mb: int | None = None


def _register_shared_arena(keep_mb: int) -> None:
    global _shared_arena_keep_mb
    with _SHARED_ARENA_LOCK:
        if _shared_arena_keep_mb is not None:
            if _shared_arena_keep_mb != keep_mb:
                print(f"[arena] shared CPU arena already keeps {_shared_arena_keep_mb} MB; "
                      f"ignoring {keep_mb} MB", flush=True)
            return
        memory = ort.OrtMemoryInfo("Cpu", ort.OrtAllocatorType.ORT_ARENA_ALLOCATOR, 0,
                                   ort.OrtMemType.DEFAULT)
        ort.create_and_register_allocator(memory, ort.OrtArenaCfg({
            "arena_extend_strategy": 0,
            "initial_chunk_size_bytes": keep_mb * 1024 * 1024,
        }))
        _shared_arena_keep_mb = keep_mb


@dataclass(frozen=True)
class ArenaPolicy:
    enabled: bool = True
    shrink: bool = False
    keep_mb: int = 0
    gpu_shrink: bool = False

    @classmethod
    def of(cls, value: "ArenaPolicy | bool") -> "ArenaPolicy":
        return value if isinstance(value, cls) else cls(enabled=bool(value))

    @classmethod
    def from_config(cls, config) -> "ArenaPolicy":
        return cls(
            enabled=bool(getattr(config, "cpu_mem_arena", True)),
            shrink=bool(getattr(config, "cpu_arena_shrink", False)),
            keep_mb=int(getattr(config, "cpu_arena_keep_mb", 0)),
            gpu_shrink=bool(getattr(config, "gpu_arena_shrink", False)),
        )

    @property
    def cpu_shrink(self) -> bool:
        return self.enabled and self.shrink

    def apply(self, options: ort.SessionOptions) -> ort.SessionOptions:
        options.enable_cpu_mem_arena = self.enabled
        if self.cpu_shrink and self.keep_mb > 0:
            _register_shared_arena(self.keep_mb)
            options.add_session_config_entry("session.use_env_allocators", "1")
        return options

    def run_options(self, device: str = "cpu") -> ort.RunOptions | None:
        targets = []
        if self.cpu_shrink:
            targets.append("cpu:0")
        if self.gpu_shrink and device == "cuda":
            targets.append("gpu:0")
        if not targets:
            return None
        options = ort.RunOptions()
        options.add_run_config_entry("memory.enable_memory_arena_shrinkage", ";".join(targets))
        return options


def session_options(threads: int, inter_op_threads: int | None = None,
                    cpu_mem_arena: "ArenaPolicy | bool" = True,
                    thread_spinning: bool = True) -> ort.SessionOptions:
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    if inter_op_threads is not None:
        options.inter_op_num_threads = inter_op_threads
    ArenaPolicy.of(cpu_mem_arena).apply(options)
    if not thread_spinning:
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return options


def run(session, output_names, feed, run_options: ort.RunOptions | None = None):
    if run_options is None:
        return session.run(output_names, feed)
    return session.run(output_names, feed, run_options)


def run_into_numpy(session, input_name: str, tensor: np.ndarray, output_name: str,
                   output_shape: tuple[int, ...], run_options: ort.RunOptions) -> np.ndarray:
    output = np.empty(output_shape, dtype=np.float32)
    binding = session.io_binding()
    binding.bind_cpu_input(input_name, tensor)
    binding.bind_output(output_name, "cpu", 0, np.float32, output.shape, output.ctypes.data)
    session.run_with_iobinding(binding, run_options)
    return output
