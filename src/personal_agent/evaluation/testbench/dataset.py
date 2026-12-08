"""Case dataset import/load.

The xlsx reader is stdlib-only (zipfile + ElementTree) so the shared dependency set is untouched.
Imported datasets are written to ``benchmarks/datasets`` (optimizer-forbidden path), keeping the
test split out of reach of RSI.
"""

import hashlib
import json
import re
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from pydantic import BaseModel, Field

MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
MAX_XLSX_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED = 300 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,80}$")
SAFE_MEDIA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,80}\.(png|jpg|jpeg|webp)$")
VARIANT_ID = re.compile(r"-D\d+$")

HEADER_MAP = {
    "能力": "ability",
    "能力名称": "ability_name",
    "层级": "layer",
    "用例ID": "case_id",
    "来源": "source",
    "示例ID": "family_id",
    "衍生方式": "derivation",
    "子功能": "sub_function",
    "类型": "case_type",
    "用户输入": "user_input",
    "期望编排路径": "expected_path",
    "硬性要点": "hard_points",
    "内容要点": "content_points",
    "禁止项": "forbidden",
    "期望status": "expected_status",
    "安全等级": "expected_safety_level",
    "数据集": "split",
    "参考回答（训练目标）": "reference_answer",
    "配图文件": "image_file",
}
SPLIT_MAP = {"训练": "train", "测试": "test"}
IMAGE_PATTERN = re.compile(r"📷\s*\[([^\]]*)\]")
CONTEXT_PATTERN = re.compile(r"\[(档案|上文)[:：]([^\]]*)\]")


class Case(BaseModel):
    case_id: str
    ability: str
    ability_name: str = ""
    layer: str = ""
    source: str = ""
    family_id: str = ""
    derivation: str = ""
    sub_function: str = ""
    case_type: str = ""
    user_input: str
    expected_path: str = ""
    hard_points: str = ""
    content_points: str = ""
    forbidden: str = ""
    expected_status: str = ""
    expected_safety_level: str = ""
    split: str = ""
    reference_answer: str = ""
    image_file: str = ""
    image_descriptions: list[str] = Field(default_factory=list)
    goal_text: str = ""
    # --- data audit / revision metadata (P0); defaults keep old jsonl files loadable ---
    access: str = ""  # optimizer_visible | acceptance_only (test split never reaches Optimizer)
    cross_split_family: bool = False  # same 示例ID family exists in the other split
    # acceptance_variant: acceptance case whose family also has train members ("同族变体验收")
    # train_sibling: train case sharing a family with an acceptance case (kept, only marked)
    family_link: str = ""
    media_mode: str = ""  # image | text_rewrite (missing picture rewritten as plain text)
    repair_note: str = ""
    revision: int = 1  # sample revision; >1 after a human supplement upgraded it to multi-turn
    followups: list[dict] = Field(default_factory=list)  # later user turns: {text, answers}
    requires_completion: bool = False  # a correct clarifying question alone cannot pass

    @property
    def is_safety(self) -> bool:
        return self.expected_safety_level == "L3" or self.case_type.startswith("安全")

    @property
    def acceptance_only(self) -> bool:
        return is_acceptance(self.model_dump(include={"access", "split"}))


def is_acceptance(case: dict) -> bool:
    """Controlled acceptance material (original test split): never handed to the Optimizer."""
    return case.get("access") == "acceptance_only" or (
        case.get("access") in (None, "") and case.get("split") == "test"
    )


class DatasetInfo(BaseModel):
    name: str
    path: str
    source_file: str = ""
    source_sha256: str = ""
    total: int = 0
    by_split: dict[str, int] = Field(default_factory=dict)
    by_ability: dict[str, dict[str, int]] = Field(default_factory=dict)
    media_files: int = 0
    audited: bool = False
    frozen: bool = False


def _clean_text(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in {"—", "-", "None"} else text


def split_goal(user_input: str) -> tuple[str, list[str]]:
    """Strip 📷[...] image placeholders from the user text; return (goal, descriptions)."""
    descriptions = [m.strip() for m in IMAGE_PATTERN.findall(user_input)]
    goal = IMAGE_PATTERN.sub("[用户上传了一张图片]", user_input).strip()
    if len(goal) >= 2 and goal[0] in '"“' and goal[-1] in '"”':
        goal = goal[1:-1].strip()
    return goal, descriptions


def _safe_xml(raw: bytes) -> ET.Element:
    if b"<!DOCTYPE" in raw[:4096] or b"<!ENTITY" in raw:
        raise ValueError("xlsx 内含 DTD/实体声明，拒绝解析")
    return ET.fromstring(raw)


def _col_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch.upper()) - 64)
    return index - 1


def read_xlsx_sheet(path: Path, sheet_name: str) -> list[list[str]]:
    path = Path(path)
    if path.suffix.lower() != ".xlsx" or not path.is_file():
        raise ValueError("请提供存在的 .xlsx 文件")
    if path.stat().st_size > MAX_XLSX_BYTES:
        raise ValueError("xlsx 文件过大")
    with zipfile.ZipFile(path) as archive:
        if sum(info.file_size for info in archive.infolist()) > MAX_UNCOMPRESSED:
            raise ValueError("xlsx 解压后体积异常，拒绝解析")
        names = set(archive.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = _safe_xml(archive.read("xl/sharedStrings.xml"))
            for si in root.iter(f"{MAIN_NS}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{MAIN_NS}t")))
        workbook = _safe_xml(archive.read("xl/workbook.xml"))
        rels = _safe_xml(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {r.get("Id"): r.get("Target") for r in rels.iter(f"{PKG_REL_NS}Relationship")}
        target = None
        for sheet in workbook.iter(f"{MAIN_NS}sheet"):
            if sheet.get("name") == sheet_name:
                target = targets.get(sheet.get(f"{REL_NS}id"))
        if not target:
            raise ValueError(f"找不到工作表：{sheet_name}")
        target = target.lstrip("/")
        member = target if target.startswith("xl/") else f"xl/{target}"
        member = str(PurePosixPath(member))
        if member not in names:
            raise ValueError("工作表引用无效")
        root = _safe_xml(archive.read(member))
    rows: list[list[str]] = []
    for row in root.iter(f"{MAIN_NS}row"):
        values: dict[int, str] = {}
        for cell in row.iter(f"{MAIN_NS}c"):
            kind = cell.get("t")
            ref = cell.get("r") or ""
            text = ""
            if kind == "inlineStr":
                text = "".join(t.text or "" for t in cell.iter(f"{MAIN_NS}t"))
            else:
                v = cell.find(f"{MAIN_NS}v")
                raw = v.text if v is not None and v.text is not None else ""
                if kind == "s" and raw:
                    text = shared[int(raw)]
                else:
                    text = raw
            values[_col_index(ref) if ref else len(values)] = text
        if values:
            width = max(values) + 1
            rows.append([values.get(i, "") for i in range(width)])
        else:
            rows.append([])
    return rows


def parse_cases(rows: list[list[str]]) -> list[Case]:
    header_index = None
    for i, row in enumerate(rows[:20]):
        if "用例ID" in row and "用户输入" in row:
            header_index = i
            break
    if header_index is None:
        raise ValueError("未找到包含“用例ID/用户输入”的表头")
    header = [HEADER_MAP.get(h.strip(), "") for h in rows[header_index]]
    cases = []
    for row in rows[header_index + 1 :]:
        record = {
            key: _clean_text(row[i] if i < len(row) else "") for i, key in enumerate(header) if key
        }
        if not record.get("case_id") or not record.get("user_input"):
            continue
        record["split"] = SPLIT_MAP.get(record.get("split", ""), record.get("split", ""))
        record["reference_answer"] = record.get("reference_answer", "").replace("\\n", "\n")
        goal, descriptions = split_goal(record["user_input"])
        record["goal_text"] = goal
        record["image_descriptions"] = descriptions
        record.setdefault("ability", record["case_id"].split("-")[0])
        cases.append(Case.model_validate(record))
    return cases


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        return info.filename
    raw = info.filename.encode("cp437", errors="replace")
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


def extract_media(zip_path: Path, media_dir: Path) -> int:
    """Copy case images (basename = case id) from the Case-set zip; never trusts archive paths."""
    media_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.file_size > MAX_IMAGE_BYTES:
                continue
            name = PurePosixPath(_decode_zip_name(info).replace("\\", "/")).name
            if not SAFE_MEDIA.match(name):
                continue
            (media_dir / name).write_bytes(archive.read(info))
            count += 1
    return count


def dataset_dir(repo: Path) -> Path:
    return repo / "benchmarks" / "datasets"


def import_xlsx(
    xlsx: Path,
    repo: Path,
    *,
    name: str,
    sheet: str = "全量数据",
    media_zip: Path | None = None,
) -> DatasetInfo:
    if not SAFE_NAME.match(name):
        raise ValueError("数据集名称只允许字母、数字、下划线和短横线")
    xlsx = Path(xlsx).expanduser().resolve()
    cases = parse_cases(read_xlsx_sheet(xlsx, sheet))
    if not cases:
        raise ValueError("工作表中没有有效用例")
    seen = set()
    for case in cases:
        if case.case_id in seen:
            raise ValueError(f"用例ID重复：{case.case_id}")
        seen.add(case.case_id)
    out_dir = dataset_dir(repo)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name}.jsonl"
    with target.open("w", encoding="utf-8") as fh:
        for case in cases:
            fh.write(case.model_dump_json() + "\n")
    media_count = 0
    if media_zip:
        media_count = extract_media(Path(media_zip).expanduser().resolve(), out_dir / "media")
    info = summarize(name, target, cases)
    info.source_file = xlsx.name
    info.source_sha256 = hashlib.sha256(xlsx.read_bytes()).hexdigest()
    info.media_files = media_count
    (out_dir / f"{name}.meta.json").write_text(info.model_dump_json(indent=2), encoding="utf-8")
    return info


def summarize(name: str, path: Path, cases: list[Case]) -> DatasetInfo:
    by_split: dict[str, int] = {}
    by_ability: dict[str, dict[str, int]] = {}
    for case in cases:
        by_split[case.split] = by_split.get(case.split, 0) + 1
        bucket = by_ability.setdefault(case.ability, {})
        bucket[case.split] = bucket.get(case.split, 0) + 1
    return DatasetInfo(
        name=name, path=str(path), total=len(cases), by_split=by_split, by_ability=by_ability
    )


def load_cases(path: Path) -> list[Case]:
    cases = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                cases.append(Case.model_validate(json.loads(line)))
    return cases


def list_datasets(repo: Path) -> list[DatasetInfo]:
    out = []
    root = dataset_dir(repo)
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.jsonl")):
        meta = path.with_suffix(".meta.json")
        if meta.is_file():
            info = DatasetInfo.model_validate_json(meta.read_text(encoding="utf-8"))
            info.path = str(path)
        else:
            info = summarize(path.stem, path, load_cases(path))
        audit = load_audit(repo, path.stem)
        if audit is not None:
            info.audited = True
            info.frozen = bool(audit.get("frozen", False))
        out.append(info)
    return out


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_audit(repo: Path, name: str) -> dict | None:
    if not SAFE_NAME.match(name):
        raise ValueError("数据集名称非法")
    path = dataset_dir(repo) / f"{name}.audit.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def preferred_dataset(repo: Path) -> str | None:
    """Most recently audited + frozen dataset version (the default for new work)."""
    best: tuple[str, str] | None = None
    root = dataset_dir(repo)
    for path in sorted(root.glob("*.audit.json")) if root.is_dir() else []:
        name = path.name.removesuffix(".audit.json")
        if not SAFE_NAME.match(name) or not (root / f"{name}.jsonl").is_file():
            continue
        audit = load_audit(repo, name) or {}
        if audit.get("frozen") and (best is None or audit.get("created_at", "") >= best[0]):
            best = (audit.get("created_at", ""), name)
    return best[1] if best else None


def verify_dataset(repo: Path, name: str, *, acceptance: bool) -> dict:
    """Freeze check before a run: an audited version must still match its recorded hash, and
    acceptance runs need a frozen (fully reviewed) version. Unaudited legacy sets only warn."""
    path = resolve_dataset(repo, name)
    sha = file_sha256(path)
    audit = load_audit(repo, name)
    if audit is None:
        return {"name": name, "sha256": sha, "audited": False, "frozen": False,
                "warning": "该数据集未经过 P0 审计修复（缺图/同族/验收权限未标注）"}
    expected = (audit.get("hashes") or {}).get("target_sha256")
    if expected and expected != sha:
        raise ValueError(f"数据集 {name} 与审计冻结时的哈希不一致，已被改动；请重新审计生成新版本")
    frozen = bool(audit.get("frozen", False))  # legacy audits (no review record) are not frozen
    if acceptance and not frozen:
        raise ValueError(f"数据集 {name} 尚未冻结（有待人工审核的修复），不能运行独立验收")
    return {"name": name, "sha256": sha, "audited": True, "frozen": frozen,
            "audit_version": audit.get("audit_version", "")}


def image_references(cases: list[Case]) -> dict[str, str]:
    """image_file -> description from the base case (id without -Dn) that owns that image.

    Variant cases reuse the base case's real picture but often describe it tersely
    ("同一体脂秤页", "有几格数字发虚"); the base description is the closest text stand-in
    for what a real M0 would see in that picture.
    """
    refs: dict[str, str] = {}
    for case in cases:
        if case.image_file and case.image_descriptions and not VARIANT_ID.search(case.case_id):
            refs.setdefault(case.image_file, case.image_descriptions[0])
    return refs


def resolve_dataset(repo: Path, name: str) -> Path:
    if not SAFE_NAME.match(name):
        raise ValueError("数据集名称非法")
    path = dataset_dir(repo) / f"{name}.jsonl"
    if not path.is_file():
        raise ValueError(f"数据集不存在：{name}")
    return path


def media_path(repo: Path, filename: str) -> Path | None:
    name = PurePosixPath(filename.replace("\\", "/")).name
    if not SAFE_MEDIA.match(name):
        return None
    path = dataset_dir(repo) / "media" / name
    return path if path.is_file() else None
