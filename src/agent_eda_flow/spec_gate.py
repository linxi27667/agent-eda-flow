"""Phase-0 5-Table Hardware Design Spec Freeze Gate & Task Workspace Initializer."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .env_paths import assert_not_inside_obsidian_vault, detect_host_env

REQUIRED_TABLE_HEADINGS = [
    "表 1：核心芯片 Datasheet 五站取数核对表",
    "表 2：整板三级电源树与 LDO 热预算表",
    "表 3：跨电压域与外部端口浪涌耐压级差咬合表",
    "表 4：每颗 IC「六层标准外围壳」防漏件打勾表",
    "表 5：图纸分册、棋盘大格模块与跨页连接符配对表",
]

FORBIDDEN_PLACEHOLDERS = ("待定", "TBD", "TODO", "待确认", "随便", "默认猜")

DESIGN_SPEC_TEMPLATE = """# {board_name} 原理图开画前五表冻结单（Design Spec）

> 生成时间：{created_at}
> 门禁规则：动嘉立创画布前，必须将以下 5 张表中的所有 `[TODO_FILL]` 替换为真实核算参数，且全文不得残留 `待定 / TBD / TODO`；通过 `agent-eda spec-check design-spec.md` 校验返回 `PASS` 后方可放置元件。

## 表 1：核心芯片 Datasheet 五站取数核对表
| 芯片型号 | 外部供电范围/峰值电流 | 逻辑IO电平域 | 片内自生电源脚(禁外灌!) | 启动锁存/禁接特殊脚处理 | 原厂参考图/AN编号 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] |

## 表 2：整板三级电源树与 LDO 热预算表
| 电源轨网名 | 来源与转换芯片 | 输出电压 | 稳态/峰值电流 | 发热功耗 PD 与温升核算 | 储能电容介质/耐压/封装与假负载 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] |

## 表 3：跨电压域与外部端口浪涌耐压级差咬合表
| 端口/跨界信号 | 稳态最高电压 | 串联限流件(耐压>稳态上限) | 并联TVS/ESD型号与结电容Cj | TVS最大钳位残压 VC | 后级串联/并联管与IC极限耐压(必须 > VC!) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] |

## 表 4：每颗 IC「六层标准外围壳」防漏件打勾表
| 芯片位号与型号 | ①去耦与磁珠隔离 | ②复位/锁存/上电安全态下拉 | ③时钟源与负载电容 | ④阻尼/上拉/终端/空闲单元收敛 | ⑤端口专用防护 | ⑥DNP预留与Ø1mm测试点 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] |

## 表 5：图纸分册、棋盘大格模块与跨页连接符配对表
| 页码与图幅 | 页标题 | 本页包含的黑色虚线模块框清单 | 本页发出的跨页网名(OUT/BI) | 对应接收页码(核验零单端!) |
| :---: | :--- | :--- | :--- | :--- |
| [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] | [TODO_FILL] |
"""


def validate_design_spec(spec_path: Path) -> dict[str, Any]:
    if not spec_path.is_file():
        return {"passed": False, "errors": [f"design-spec file not found: {spec_path}"]}

    text = spec_path.read_text(encoding="utf-8")
    errors: list[str] = []
    non_quote_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    body_no_quotes = "\n".join(non_quote_lines)

    if "[TODO_FILL]" in body_no_quotes:
        errors.append("design-spec still contains unfilled '[TODO_FILL]' cells.")

    for bad in FORBIDDEN_PLACEHOLDERS:
        placeholder = rf"(?<![A-Za-z0-9_]){re.escape(bad)}(?![A-Za-z0-9_])" if bad.isascii() else re.escape(bad)
        for idx, ln in enumerate(non_quote_lines, start=1):
            if ln.lstrip().startswith("|") and re.search(placeholder, ln, flags=re.IGNORECASE):
                errors.append(f"Line {idx}: table row contains forbidden placeholder '{bad}': {ln.strip()[:80]}")

    for heading in REQUIRED_TABLE_HEADINGS:
        if heading not in text:
            errors.append(f"Missing required section heading: '{heading}'")
            continue
        sec_after = text.split(heading, 1)[1]
        next_sec = re.split(r"\n##\s+", sec_after, maxsplit=1)[0]
        table_rows = [
            ln.strip()
            for ln in next_sec.splitlines()
            if ln.strip().startswith("|") and not re.match(r"^\|\s*[:\-]+", ln.strip())
        ]
        data_rows = [r for r in table_rows[1:] if not r.startswith("| 例：") and "[TODO_FILL]" not in r]
        if len(data_rows) < 1:
            errors.append(f"Section '{heading}' has 0 real filled data rows.")

    return {
        "passed": len(errors) == 0,
        "spec_path": str(spec_path.resolve()),
        "error_count": len(errors),
        "errors": errors,
    }


def init_task_workspace(board_slug: str, project_uuid: str = "", work_dir: Path | None = None) -> dict[str, Any]:
    env = detect_host_env()
    date_prefix = datetime.now().strftime("%Y%m%d")
    safe_slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "-", board_slug).strip("-") or "board"
    target_dir = work_dir if work_dir is not None else (env.work_root / f"{date_prefix}-{safe_slug}")
    target_dir = assert_not_inside_obsidian_vault(target_dir)

    for sub in ("backups", "dumps", "renders", "scripts", "handoff"):
        (target_dir / sub).mkdir(parents=True, exist_ok=True)

    spec_file = target_dir / "design-spec.md"
    if not spec_file.exists():
        spec_file.write_text(
            DESIGN_SPEC_TEMPLATE.format(
                board_name=board_slug,
                created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
            encoding="utf-8",
        )

    manifest = {
        "board": board_slug,
        "projectUuid": project_uuid,
        "createdAt": datetime.now().isoformat(timespec="seconds"),
        "host": env.hostname,
        "workDir": str(target_dir),
        "designSpec": str(spec_file),
        "subdirs": ["backups", "dumps", "renders", "scripts", "handoff"],
    }
    (target_dir / "task-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest
