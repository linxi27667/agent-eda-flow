# Wave 8.0 Hot-Pluggable Module Bus & Optional Simulation Architecture (`agent-eda plugin` / `agent-eda sim`)

`agent-eda-flow` keeps its core zero-dependency and its MCP tool surface strictly frozen at **47 tools** (`47/47/47` OpenAI / Anthropic / Gemini schema compliance). All optional analysis, physics simulation, manufacturing cost auditing, MCU firmware bridging, and custom engineering gates are exposed through the **Wave 8.0 Hot-Pluggable Module Bus** (`src/agent_eda_flow/plugins/`).

---

## 1. Why Hot-Pluggable Modules?

- **Zero-Core-Edit Iteration**: Add a brand-new check or domain analyzer as a single drop-in `.py` file under `.agent-eda/plugins/` (or `~/.agent-eda/plugins/` or `pyproject.toml` entry points) — no edits to `cli.py`, `mcp_server.py`, or package reinstall required.
- **Toggle On/Off Per Project, Per User, or Per Call**: Heavy or external-solver modules like SPICE simulation (`sim`) default to `disabled` so everyday drafting stays sub-second, and can be switched on persistently (`plugin enable sim`) or ad-hoc (`--with-plugins sim`).
- **Honest Three-State Contract (`PASS 0 / FAIL 1 / UNMEASURED 2`)**: Missing external solvers (e.g. `ngspice`), missing comparison baselines (e.g. `eco-diff` without `compare_with`), or disabled optional modules never fabricate results — they return `UNMEASURED` (exit code `2`) cleanly.
- **Zero-Black-Box Charter Preserved**: Plugins perform read-only analysis, physics simulation, cost/DFM triage, or report export — never hidden autorouting or auto-placement.

---

## 2. Built-In Hot-Pluggable Modules

| Module Slug | Category | Default | Optional External Solver | What It Does |
| :--- | :--- | :---: | :--- | :--- |
| **`sim`** | `simulation` | `off` (opt-in) | `ngspice` (`ngspice_con`) | Auto-discovers voltage dividers, RC/LC filters, LED/diode current branches, rail decoupling, and PCB trace delay; executes real `ngspice -b` `.op`/`.tran`/`.ac` sweeps and renders a zero-CDN inline SVG Bode/Transient HTML report |
| **`fab-cost`** | `manufacturing` | `on` | none | JLCPCB free-prototyping redline & SMT extended-feeder cost auditor (`fab_cost_audit.py`) |
| **`mcu-pinmux`** | `firmware` | `on` | none | MCU datasheet PinMux/AF, package pin, VCAP & strapping safety validator (`mcu_pinmux_validator.py`) |
| **`eco-diff`** | `review` | `off` | none | Hardware Git revision diff (`--param compare_with=<baseline>`) with Red/Green SVG + high-risk ECO triage |
| **`sipi-thermal`** | `physics` | `off` | none | Schematic power/RC/crystal physics + IPC-2152 trace ampacity & impedance tier audit |

---

## 3. Quick Commands (CLI & 47-Tool MCP)

### 3.1 Toggle & Inspect Modules

```bash
# List all built-in + drop-in modules and their effective enabled state
uv run agent-eda plugin list --project examples/case1-555-typec-breath-led/board_eprj3

# Check environment & solver health (ngspice version, drop-in dirs, load errors)
uv run agent-eda plugin doctor

# Enable or disable a module persistently (project .agent-eda-plugins.json or --scope user)
uv run agent-eda plugin enable sim --project .
uv run agent-eda plugin disable sim --project .

# Run a single module or stage pipeline with per-call overrides
uv run agent-eda plugin run sim examples/case1-555-typec-breath-led/board_eprj3 --param html_out=sim_report.html
uv run agent-eda plugin pipeline examples/case2-4layer-mcu-emc-audit/fixed_board --stage audit --with-plugins sim,fab-cost
```

### 3.2 Dedicated Optional Simulation Shortcut (`agent-eda sim`)

```bash
# Verify whether ngspice is installed on your machine
uv run agent-eda sim --doctor

# Auto-discover subcircuits + run real ngspice + export zero-CDN SVG waveform HTML report
uv run agent-eda sim examples/case1-555-typec-breath-led/board_eprj3 --mode auto --html sim_report.html

# Pure closed-form electrical check without calling ngspice (always returns honest UNMEASURED for SPICE)
uv run agent-eda sim examples/case1-555-typec-breath-led/board_eprj3 --mode analytical
```

### 3.3 One-Command Custom Plugin Iteration (`plugin scaffold`)

```bash
# 1. Generate a ready-to-run drop-in plugin + pytest in 1 second
uv run agent-eda plugin scaffold thermal-guard --target-dir .agent-eda/plugins

# 2. Immediately discovered & executable (zero core edits, live hot-reload on file edit!)
uv run agent-eda plugin list
uv run agent-eda plugin run thermal-guard examples/case1-555-typec-breath-led/board_eprj3
```

### 3.4 Optional Plugins Inside `tapeout-signoff` & 47-Tool MCP

- **CLI**: `uv run agent-eda tapeout-signoff --path <project> --with-plugins sim,fab-cost`
- **MCP (`eda_workflow_check`)**: pass `plugin_action: "list" | "enable" | "disable" | "doctor" | "run" | "pipeline" | "scaffold"`
- **MCP (`eda_export_spice`)**: pass `auto_sim: true`, `sim_mode: "auto" | "spice" | "analytical"`, `html_out: "..."`
- **MCP (`eda_tapeout_signoff`)**: pass `with_plugins: ["sim", "fab-cost"]` / `without_plugins: [...]`

---

## 4. Enablement Precedence & Drop-In Discovery Order

- **Enablement precedence** (highest wins):
  `per-call without_plugins` > `per-call with_plugins` > `<project>/.agent-eda-plugins.json` > `~/.agent-eda/plugins.json` > `PluginSpec.default_enabled`
- **Discovery order** (later overrides earlier by plugin slug):
  1. Built-in adapters (`src/agent_eda_flow/plugins/builtin_adapters.py`)
  2. Installed Python packages declaring `[project.entry-points."agent_eda_flow.plugins"]`
  3. User drop-ins: `~/.agent-eda/plugins/*.py`
  4. Env dirs: `AGENT_EDA_PLUGIN_DIRS` (`;` on Windows / `:` on POSIX)
  5. Project drop-ins: `<project>/.agent-eda/plugins/*.py`
