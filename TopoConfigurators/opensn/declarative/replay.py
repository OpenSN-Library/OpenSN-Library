"""离线产物、流式轨迹读取与回放调度。"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from ..errors import ContractError, Unsupported
from .contract import (
    Binding,
    FrameUpdate,
    Scenario,
    load_inputs,
    load_json,
    load_trace,
    parse_binding,
    parse_scenario,
    plan_trace,
)
from .workspace import CommitResult

COMPILER_VERSION = "opensn-contract/1"


def frames_digest(frames: Sequence[Mapping[str, Any]]) -> str:
    h = hashlib.sha256()
    for frame in frames:
        h.update(json.dumps(frame, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


@dataclass
class OfflineArtifact:
    scenario_raw: Dict[str, Any]
    binding_raw: Dict[str, Any]
    frames: List[Dict[str, Any]]
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def initial(self) -> Dict[str, Any]:
        return self.scenario_raw

    @property
    def scenario_id(self) -> str:
        return self.scenario_raw.get("scenario_id", "")

    def timeline(self) -> Iterator[Dict[str, Any]]:
        for frame in self.frames:
            yield frame

    def validate(self) -> List[Dict[str, Any]]:
        return plan_trace(self.scenario_raw, self.binding_raw, self.frames)

    def scenario(self) -> Scenario:
        return parse_scenario(self.scenario_raw)

    def binding(self) -> Binding:
        scenario = self.scenario()
        return parse_binding(self.binding_raw, scenario)

    @classmethod
    def from_inputs(
        cls,
        scenario_raw: Dict[str, Any],
        binding_raw: Dict[str, Any],
        frames: Sequence[Dict[str, Any]],
        **metadata,
    ) -> "OfflineArtifact":
        artifact = cls(dict(scenario_raw), dict(binding_raw), [dict(f) for f in frames], dict(metadata))
        artifact.validate()
        artifact.metadata.setdefault("frames_digest", frames_digest(artifact.frames))
        return artifact

    @classmethod
    def from_case_dir(cls, case_dir, **metadata) -> "OfflineArtifact":
        root = Path(case_dir)
        scenario = load_json(root / "scenario.json")
        binding = load_json(root / "binding.json")
        frames = load_trace(root / "trace.jsonl")
        meta = {
            "compiler_version": COMPILER_VERSION,
            "scenario_version": scenario.get("scenario_id"),
            "source": str(root),
        }
        meta.update(metadata)
        return cls.from_inputs(scenario, binding, frames, **meta)


def compile_scenario(
    spec: Dict[str, Any],
    *,
    orbit_source=None,
    failure_source=None,
    seed: int = 42,
    scenario_version: Optional[str] = None,
    compiler_version: str = COMPILER_VERSION,
) -> OfflineArtifact:
    """离线生成器入口。核心 SDK 不导入 ephem。"""
    if not isinstance(spec, dict):
        raise ContractError("InvalidField", "spec must be a dict")
    data = dict(spec)
    if callable(orbit_source):
        produced = orbit_source(data)
        if isinstance(produced, dict):
            data.update(produced)
    if callable(failure_source):
        produced = failure_source(data)
        if isinstance(produced, dict):
            data.update(produced)
    if not all(k in data for k in ("scenario", "binding", "frames")):
        raise ContractError("InvalidField", "spec must contain scenario, binding and frames after generation")
    meta = {
        "scenario_version": scenario_version or data["scenario"].get("scenario_id"),
        "compiler_version": compiler_version,
        "seed": seed,
        "time_origin": "monotonic-zero",
        "units": {
            "position": "nrad/mm",
            "delay": "us",
            "loss": "1e-4",
            "rate": "bytes/s",
        },
    }
    return OfflineArtifact.from_inputs(data["scenario"], data["binding"], data["frames"], **meta)


def iter_trace_file(path, batch_size: int = 64) -> Iterator[List[Dict[str, Any]]]:
    """按批次读取轨迹 JSONL，避免一次性把未来轨迹全部装入内存或 etcd。"""
    batch: List[Dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                batch.append(json.loads(line))
            except Exception as exc:
                raise ContractError("InvalidField", f"bad trace json line {line_no}: {exc}") from exc
            if len(batch) >= int(batch_size):
                yield batch
                batch = []
    if batch:
        yield batch


@dataclass
class FrameReplayRecord:
    seq: int
    offset_ns: int
    target_monotonic: float
    submit_monotonic: float
    commit_monotonic: float
    late_ns: int
    event_id: Optional[str]
    result: CommitResult
    writes: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "offset_ns": self.offset_ns,
            "target_monotonic": self.target_monotonic,
            "submit_monotonic": self.submit_monotonic,
            "commit_monotonic": self.commit_monotonic,
            "late_ns": self.late_ns,
            "event_id": self.event_id,
            "status": self.result.status,
            "revision": self.result.revision,
            "writes": self.writes,
        }


@dataclass
class ReplayResult:
    frames: List[FrameReplayRecord] = field(default_factory=list)
    checkpoint: Optional[CommitResult] = None
    handed_off: bool = False
    skipped_frames: List[int] = field(default_factory=list)
    late_before_ms: Optional[float] = None
    late_after_ms: Optional[float] = None

    @property
    def late_frames(self) -> List[FrameReplayRecord]:
        return [f for f in self.frames if f.late_ns > 0]

    def to_list(self) -> List[Dict[str, Any]]:
        return [f.to_dict() for f in self.frames]


class ReplayRunner:
    """按逻辑时间 0 与绝对单调截止时刻调度轨迹帧。"""

    def __init__(
        self,
        controller,
        artifact: OfflineArtifact,
        *,
        speed: float = 1.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if speed <= 0:
            raise ValueError("speed must be positive")
        self.controller = controller
        self.artifact = artifact
        self.speed = float(speed)
        self.monotonic = monotonic
        self.sleep = sleep

    def run(
        self,
        *,
        frames: Optional[Sequence[Dict[str, Any]]] = None,
        wait_acks: bool = False,
        ack_deadline_monotonic: Optional[float] = None,
        checkpoint: bool = False,
        handoff: bool = False,
        start_monotonic: Optional[float] = None,
    ) -> ReplayResult:
        ctl = self.controller
        artifact = self.artifact
        input_frames = list(frames) if frames is not None else list(artifact.frames)
        # 声明逻辑场景/绑定：已有持久进度时只恢复校验器状态，不重写初始拓扑。
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        if getattr(ctl, "_needs_recovery", False):
            ctl.recover_frames(artifact.frames)
        committed_seq = int(getattr(ctl, "committed_seq", 0) or 0)
        skipped: List[int] = []
        remaining: List[Dict[str, Any]] = []
        for frame in input_frames:
            seq = frame.get("seq") if isinstance(frame, dict) else None
            if isinstance(seq, int) and seq <= committed_seq:
                skipped.append(seq)
                continue
            remaining.append(frame)
        # 仅在输入帧与离线产物摘要不一致时重新校验（避免对已验证产物重复规划）；
        # 被篡改/自建且未验证的帧仍在提交前做克隆状态全量校验。
        digest_matches = artifact.metadata.get("frames_digest") == frames_digest(input_frames)
        if not digest_matches:
            validator = getattr(ctl, "_validator", None)
            if validator is not None:
                tester = validator.clone()
                for frame in remaining:
                    tester.apply(frame)
            else:
                plan_trace(artifact.scenario_raw, artifact.binding_raw, remaining)
        if wait_acks and not getattr(ctl, "supports_acks", False):
            for frame in remaining:
                event = frame.get("event") if isinstance(frame, dict) else None
                if event or (isinstance(frame, dict) and frame.get("requires_ack")):
                    raise Unsupported("strict replay requires daemon execution acknowledgements")
        start = float(start_monotonic if start_monotonic is not None else self.monotonic())
        out = ReplayResult(skipped_frames=skipped)
        for frame in remaining:
            update = ctl.stage(frame)
            plan = ctl.plan()
            offset_ns = int(frame["offset_ns"])
            target = start + (offset_ns / 1_000_000_000.0) / self.speed
            now = self.monotonic()
            late_ns = 0
            if target > now:
                self.sleep(target - self.monotonic())
            else:
                late_ns = int((now - target) * 1_000_000_000.0)
            submit_t = self.monotonic()
            result = ctl.commit(plan, op_id=plan.id)
            if result.unknown:
                result = ctl.resolve(plan.id)
            result.require_complete_or_no_changes()
            commit_t = self.monotonic()
            event = frame.get("event")
            requires_ack = bool((event and isinstance(event, dict)) or frame.get("requires_ack"))
            if wait_acks and requires_ack:
                ctl.wait_applied(plan.id, deadline=ack_deadline_monotonic)
            out.frames.append(
                FrameReplayRecord(
                    seq=int(frame["seq"]),
                    offset_ns=offset_ns,
                    target_monotonic=target,
                    submit_monotonic=submit_t,
                    commit_monotonic=commit_t,
                    late_ns=late_ns,
                    event_id=update.event_id,
                    result=result,
                    writes=len(plan.writes),
                )
            )
        if checkpoint:
            out.checkpoint = ctl.checkpoint()
        if handoff:
            ctl.handoff()
            out.handed_off = True
        return out
