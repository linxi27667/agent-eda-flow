# Tapeout Sign-Off Card — `PCB1`

- **Verdict**: `PASS` (`exit_code=0`, `completeness=full`)
- **Gate Summary**: `PASS | lvs=0 err | pcb10=PASS (0 err, 2 warn) | erc=0 | lint=100 | drc=100 (0 err, 0 warn) | netcheck=OK | reload=OK | fresh=True`
- **Tool / Artifact Version**: current `v1.7.0` | artifact `v1.7.0` | fresh=`True` | spec_drift=`False`
- **Spec SHA-256**: `c0afe47a0199bbe1067ff2c65d4a481bc70f96337aa3395fc942f6fafeb7bbc3`
- **Double-Reload Disk Parity**: `True`

## Gate Scorecard

| Gate | Result | Details |
|---|---|---|
| 4-Source / 3D Copper LVS | `PASS` | components=99, fitted=99, dnp=0, internal_lvs=False |
| Schematic ERC (`erc.js`) | `PASS` | errors=0, warnings=0 |
| Schematic Layout Lint (`lint-layout.js`) | `PASS` | score=100/100, errors=0, warnings=0 |
| PCB Physical DRC (`drc.js`) | `PASS` | score=100/100, errors=0, warnings=0 |
| SCH ↔ PCB Netcheck (`netcheck.js`) | `PASS` | netcheck_ok=True |
| PCB 10-Gate EMC / DFM Audit | `PASS` | errors=0, warnings=2 |

## Blocking / Error Findings (0)

- None.
