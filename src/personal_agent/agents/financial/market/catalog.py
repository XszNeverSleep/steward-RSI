"""Instrument catalog for F7: loading, validation, prompt rendering and group expansion."""

from __future__ import annotations

from functools import cache
from pathlib import Path

import yaml

from personal_agent.agents.financial.market.models import Instrument, Kind, Region

CATALOG_PATH = Path(__file__).with_name("catalog.yaml")

GROUPS = {
    "global": ("全球主要股指（每个国家或地区一个代表指数）", None),
    "asia_pacific": ("亚太主要股指", Region.ASIA_PACIFIC),
    "europe": ("欧洲各国股指", Region.EUROPE),
    "americas": ("美洲主要股指", Region.AMERICAS),
}


def load_catalog(path: Path = CATALOG_PATH) -> dict[str, Instrument]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("instruments"), list):
        raise TypeError(f"malformed catalog: {path}")
    catalog: dict[str, Instrument] = {}
    representatives: dict[str, str] = {}
    for item in data["instruments"]:
        if not isinstance(item, dict):
            raise TypeError(f"malformed catalog entry in {path}")
        inst = Instrument.model_validate(item)
        if inst.id in catalog:
            raise ValueError(f"duplicate instrument id: {inst.id}")
        if inst.representative:
            if inst.kind != Kind.INDEX:
                raise ValueError(f"representative must be an index: {inst.id}")
            if inst.country in representatives:
                raise ValueError(f"two representatives for {inst.country}")
            representatives[inst.country] = inst.id
        if inst.valuation and inst.country != "中国内地":
            raise ValueError(f"valuation is A-share only: {inst.id}")
        catalog[inst.id] = inst
    return catalog


@cache
def catalog() -> dict[str, Instrument]:
    return load_catalog()


def representative(country: str) -> Instrument | None:
    return next((i for i in catalog().values() if i.representative and i.country == country), None)


def expand_group(group: str) -> list[Instrument]:
    if group not in GROUPS:
        return []
    region = GROUPS[group][1]
    return [i for i in catalog().values() if i.representative and (region is None or i.region == region)]


def countries() -> list[str]:
    return list(dict.fromkeys(i.country for i in catalog().values() if i.representative))


def render_catalog() -> str:
    lines = ["标的（id：名称，国家 / 地区，类别；别名）："]
    kinds = {Kind.INDEX: "股指", Kind.FX: "汇率", Kind.GOLD: "黄金"}
    for inst in catalog().values():
        tags = [inst.country, kinds[inst.kind]]
        if inst.representative:
            tags.append(f"{inst.country}代表指数")
        if inst.valuation:
            tags.append("支持估值")
        alias = f"；别名：{'、'.join(inst.aliases)}" if inst.aliases else ""
        lines.append(f"- `{inst.id}`：{inst.name}（{'，'.join(tags)}）{alias}")
    lines.append("")
    lines.append("分组（groups）：")
    lines += [f"- `{gid}`：{label}" for gid, (label, _) in GROUPS.items()]
    lines.append("")
    lines.append("有代表指数的国家 / 地区（countries）：" + "、".join(countries()))
    return "\n".join(lines)
