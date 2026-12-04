"""Default school cartography topology and deterministic demo data."""

from __future__ import annotations

from dataclasses import dataclass

from .model import (
    FORMAT_JSONL,
    FORMAT_LENGTH_TSV,
    Cell,
    Corner,
    LearningUnit,
    PagerConfig,
    Topology,
)


@dataclass(frozen=True)
class SeedRecord:
    corner: Corner
    cell_id: str


def default_topology() -> Topology:
    pagers = {
        "pager-a": PagerConfig(
            pager_id="pager-a",
            format=FORMAT_JSONL,
            name="A 盘：JSON Lines 分页器",
        ),
        "pager-b": PagerConfig(
            pager_id="pager-b",
            format=FORMAT_LENGTH_TSV,
            name="B 盘：长度前缀 TSV 二进制分页器",
        ),
    }
    cells = {
        "A1": Cell("A1", "pager-a", "老城东北格", (0.0, 0.0, 50.0, 50.0)),
        "A2": Cell("A2", "pager-a", "老城西北格", (0.0, 50.0, 50.0, 100.0)),
        "B1": Cell("B1", "pager-b", "新区东南格", (50.0, 0.0, 100.0, 50.0)),
        "B2": Cell("B2", "pager-b", "新区西南格", (50.0, 50.0, 100.0, 100.0)),
    }
    units = {
        "U-GEO-1": LearningUnit("U-GEO-1", "制图课一班·老城拼版", ("A1", "A2")),
        "U-GEO-2": LearningUnit("U-GEO-2", "制图课二班·新区拼版", ("B1", "B2")),
        "U-PUZZLE": LearningUnit("U-PUZZLE", "制图课综合拼图试卷", ("A1", "A2", "B1", "B2")),
    }
    return Topology(pagers=pagers, cells=cells, units=units)


def default_seed() -> list[SeedRecord]:
    return [
        SeedRecord(Corner("C-ALPHA", "甲街口", 12.0, 18.0), "A1"),
        SeedRecord(Corner("C-BETA", "乙街口·待删标记", 28.0, 22.0, "survey_marker"), "A1"),
        SeedRecord(Corner("C-GAMMA", "丙街口", 18.0, 72.0), "A2"),
        SeedRecord(Corner("C-DELTA", "丁街口", 62.0, 18.0), "B1"),
        SeedRecord(Corner("C-EPSILON", "戊街口", 78.0, 28.0), "B1"),
        SeedRecord(Corner("C-ZETA", "己街口", 68.0, 76.0), "B2"),
    ]
