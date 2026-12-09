// Called by the vendored headless CLI with the copied PCB already active.
const action = __args.action;

function summarize(groups) {
    return (groups || []).map(group => ({
        category: group.name,
        count: group.count,
        findings: (group.list || []).flatMap(entry => entry.list || []).slice(0, 12).map(entry => ({
            rule: entry.ruleName || entry.errorType,
            message: entry.explanation?.str,
            parameters: entry.explanation?.param,
            objects: [entry.obj1, entry.obj2].filter(Boolean),
        })),
    }));
}

if (action === 'prepare') {
    const groups = await eda.pcb_Drc.check(true, false, true);
    const needsImport = groups.some(group => group.name === 'Netlist Error');
    if (!needsImport) return { passed: true, imported: false };
    const boards = await eda.dmt_Board.getAllBoardsInfo();
    const schematic = boards.length === 1 && boards[0].schematic;
    if (!schematic?.uuid) return { passed: false, error: 'The PCB seed needs a single associated schematic.' };
    const imported = await eda.pcb_Document.importChanges(schematic.uuid, true);
    const saved = imported === true && await eda.pcb_Document.save();
    return { passed: saved === true, imported, saved };
}

if (action === 'finalize') {
    const zones = await eda.pcb_PrimitivePour.getAll();
    const rebuilt = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
    const copperRegions = (Array.isArray(rebuilt) ? rebuilt : []).filter(region =>
        region.pourFills?.some(fill => fill.fill === true)).length;
    const passed = await eda.pcb_Drc.check(true, false, false);
    const groups = passed === true ? [] : await eda.pcb_Drc.check(true, false, true);
    const saved = passed === true && copperRegions === zones.length && await eda.pcb_Document.save();
    return { passed: saved === true, drcPassed: passed, copperRegions, zones: zones.length, saved, groups: summarize(groups) };
}

if (action === 'reopen') {
    const passed = await eda.pcb_Drc.check(true, false, false);
    if (passed !== true) return { passed: false, groups: summarize(await eda.pcb_Drc.check(true, false, true)) };
    const file = await eda.pcb_ManufactureData.getGerberFile('board-plan');
    if (!file || !file.size) return { passed: false, error: 'The client returned an empty Gerber export.' };
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = '';
    for (let idx = 0; idx < bytes.length; idx += 8192) {
        binary += String.fromCharCode(...bytes.subarray(idx, idx + 8192));
    }
    return { passed: true, gerber: btoa(binary) };
}

if (action === 'pcb-drc') {
    const passed = await eda.pcb_Drc.check(true, false, false);
    const groups = passed === true ? [] : await eda.pcb_Drc.check(true, false, true);
    const totalViolations = (groups || []).reduce((acc, g) => acc + Number(g.count || 0), 0);
    return { passed: passed === true, drcPassed: passed === true, totalViolations, groups: summarize(groups) };
}

if (action === 'export-fab') {
    const encodeFile = async (f) => {
        if (!f || !f.size) return null;
        const bytes = new Uint8Array(await f.arrayBuffer());
        let binary = '';
        for (let idx = 0; idx < bytes.length; idx += 8192) {
            binary += String.fromCharCode(...bytes.subarray(idx, idx + 8192));
        }
        return { name: f.name || null, size: f.size, base64: btoa(binary) };
    };
    const gerber = await eda.pcb_ManufactureData.getGerberFile(__args.name || 'fab-export').catch(() => null);
    const bom = await eda.pcb_ManufactureData.getBomFile(__args.name || 'fab-export').catch(() => null);
    const cpl = await eda.pcb_ManufactureData.getPickAndPlaceFile(__args.name || 'fab-export').catch(() => null);
    return {
        passed: !!(gerber && gerber.size),
        gerber: await encodeFile(gerber),
        bom: await encodeFile(bom),
        cpl: await encodeFile(cpl),
    };
}

return { passed: false, error: 'Unknown native board verification action.' };
