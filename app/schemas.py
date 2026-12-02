"""请求/响应 Pydantic 模型与开单校验。"""

from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .db import MAX_DYES, MAX_PIECES, MAX_QUOTA
from .planner import PieceSpec, normalize_tank


class PieceIn(BaseModel):
    piece_id: Optional[str] = Field(
        default=None, description="布编号；留空则按开单顺序生成 p1..pN")
    compatible_dyes: List[str] = Field(
        ..., description="该布可接触的染料（无染料的空槽任何布都可洗）")
    outcome_groups: List[List[str]] = Field(
        ..., min_length=1,
        description="出槽可能新增的各组染料；空数组 [] 表示该组不新增染料")

    @field_validator("piece_id")
    @classmethod
    def _non_empty_id(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not v.strip():
            raise ValueError("piece_id 不能为空串")
        return v.strip() if v is not None else v

    @field_validator("compatible_dyes", "outcome_groups")
    @classmethod
    def _strip(cls, v):
        if v is None:
            return v
        if v and isinstance(v[0], str):
            return [s.strip() for s in v]
        return [[s.strip() for s in group] for group in v]


class OrderIn(BaseModel):
    initial_tank: Dict[str, int] = Field(
        default_factory=dict, description="槽内已有的染料及数量，如 {\"A\": 1}")
    water_changes: int = Field(..., ge=0, le=MAX_QUOTA, description="可换水次数")
    pieces: List[PieceIn] = Field(..., min_length=1, max_length=MAX_PIECES)

    @model_validator(mode="after")
    def _validate(self) -> "OrderIn":
        ids = [p.piece_id for p in self.pieces if p.piece_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("piece_id 不能重复")

        all_dyes: set[str] = set()
        for name, count in self.initial_tank.items():
            name = name.strip()
            if not name:
                raise ValueError("染料名不能为空")
            if count < 0:
                raise ValueError(f"染料 {name} 初始数量不能为负")
            all_dyes.add(name)
        for p in self.pieces:
            for name in p.compatible_dyes:
                if not name:
                    raise ValueError(
                        f"布 {p.piece_id or ''} 的 compatible_dyes 不能包含空染料名")
                all_dyes.add(name)
            for group in p.outcome_groups:
                for name in group:
                    if not name:
                        raise ValueError(
                            f"布 {p.piece_id or ''} 的 outcome_groups 不能包含空染料名")
                    all_dyes.add(name)
        if len(all_dyes) > MAX_DYES:
            raise ValueError(
                f"全单最多 {MAX_DYES} 种染料，当前出现 {len(all_dyes)} 种：{sorted(all_dyes)}")
        return self

    def to_specs(self) -> list[PieceSpec]:
        specs: list[PieceSpec] = []
        for idx, p in enumerate(self.pieces, start=1):
            pid = p.piece_id or f"p{idx}"
            # 去重预填组（多重集相同视为同一组），保留首次出现顺序
            seen: set[tuple[str, ...]] = set()
            groups: list[tuple[str, ...]] = []
            for group in p.outcome_groups:
                norm = normalize_tank(group)
                if norm not in seen:
                    seen.add(norm)
                    groups.append(norm)
            specs.append(PieceSpec(
                piece_id=pid,
                compatible=frozenset(p.compatible_dyes),
                groups=tuple(groups),
            ))
        return specs


class WashIn(BaseModel):
    piece_id: str = Field(..., min_length=1)


class ReportIn(BaseModel):
    piece_id: str = Field(..., min_length=1)
    added_dyes: List[str] = Field(
        ..., description="该布出槽实际新增的染料；空列表表示无新增。"
                         "重复染料名表示数量，必须与开单时预填的某一组"
                         "逐种数量完全相同（多重集相等）")

    @field_validator("added_dyes")
    @classmethod
    def _strip_and_check(cls, v: List[str]) -> List[str]:
        cleaned = [s.strip() for s in v]
        if any(not name for name in cleaned):
            raise ValueError("回报的染料名不能为空")
        return cleaned


class ChangeIn(BaseModel):
    pass
