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

if (action === 'rebuild-pours') {
    const zones = await eda.pcb_PrimitivePour.getAll();
    let copperRegions = 0;
    let saved = false;
    if (zones.length > 0) {
        const rebuilt = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
        copperRegions = (Array.isArray(rebuilt) ? rebuilt : []).filter(region =>
            region.pourFills?.some(fill => fill.fill === true)).length;
        saved = (await eda.pcb_Document.save()) === true;
    } else {
        saved = true;
    }
    return { passed: saved === true, copperRegions, zones: zones.length, saved };
}

if (action === 'pcb-drc') {
    let copperRegions = 0;
    let zonesCount = 0;
    let saved = false;
    let netlistSynced = false;
    const zones = await eda.pcb_PrimitivePour.getAll();
    zonesCount = zones.length;
    if (__args.rebuildPours !== false && zonesCount > 0) {
        const rebuilt = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
        copperRegions = (Array.isArray(rebuilt) ? rebuilt : []).filter(region =>
            region.pourFills?.some(fill => fill.fill === true)).length;
        saved = (await eda.pcb_Document.save()) === true;
    }
    let passed = await eda.pcb_Drc.check(true, false, false);
    let groups = passed === true ? [] : await eda.pcb_Drc.check(true, false, true);
    if ((groups || []).some(g => g.name === 'Netlist Error') && __args.syncNetlist !== false) {
        const boards = await eda.dmt_Board.getAllBoardsInfo().catch(() => []);
        const schematic = Array.isArray(boards) && boards.length === 1 && boards[0].schematic;
        if (schematic?.uuid) {
            const beforeComps = (await eda.pcb_PrimitiveComponent.getAll()).map(c => [
                c.getState_Designator(),
                c.getState_X(),
                c.getState_Y(),
            ]);
            const beforeLines = (await eda.pcb_PrimitiveLine.getAll()).length;
            const beforeVias = (await eda.pcb_PrimitiveVia.getAll()).length;
            const imp = await eda.pcb_Document.importChanges(schematic.uuid, true);
            await new Promise(resolve => setTimeout(resolve, 600));
            const afterComps = (await eda.pcb_PrimitiveComponent.getAll()).map(c => [
                c.getState_Designator(),
                c.getState_X(),
                c.getState_Y(),
            ]);
            const afterLines = (await eda.pcb_PrimitiveLine.getAll()).length;
            const afterVias = (await eda.pcb_PrimitiveVia.getAll()).length;
            const afterByDes = new Map(afterComps.map(([des, x, y]) => [des, [x, y]]));
            const movedCount = beforeComps.filter(([des, x, y]) => {
                const pos = afterByDes.get(des);
                return !pos || Math.abs(pos[0] - x) > 0.1 || Math.abs(pos[1] - y) > 0.1;
            }).length;
            if (
                imp === true &&
                afterComps.length === beforeComps.length &&
                movedCount === 0 &&
                afterLines === beforeLines &&
                afterVias === beforeVias
            ) {
                if (zonesCount > 0) {
                    const rebuiltAfter = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
                    copperRegions = (Array.isArray(rebuiltAfter) ? rebuiltAfter : []).filter(region =>
                        region.pourFills?.some(fill => fill.fill === true)).length;
                }
                saved = (await eda.pcb_Document.save()) === true;
                netlistSynced = true;
                passed = await eda.pcb_Drc.check(true, false, false);
                groups = passed === true ? [] : await eda.pcb_Drc.check(true, false, true);
            }
        }
    }
    const totalViolations = (groups || []).reduce((acc, g) => acc + Number(g.count || 0), 0);
    return {
        passed: passed === true,
        drcPassed: passed === true,
        zones: zonesCount,
        copperRegions,
        saved,
        netlistSynced,
        totalViolations,
        groups: summarize(groups),
    };
}

if (action === 'export-fab') {
    const encodeFile = async (f) => {
        if (!f || !f.size) return null;
        const bytes = new Uint8Array(await f.arrayBuffer());
        let binary = '';
        for (let idx = 0; idx < bytes.length; idx += 8192) {
            binary += String.fromCharCode(...bytes.subarray(idx, idx + 8192));
        }
        return { name: f.name || null, size: f.size, mime: f.type || null, base64: btoa(binary) };
    };
    if (__args.rebuildPours !== false) {
        const zones = await eda.pcb_PrimitivePour.getAll();
        if (zones.length > 0) {
            await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
            await eda.pcb_Document.save();
        }
    }
    const gerber = await eda.pcb_ManufactureData.getGerberFile(__args.gerberName || 'Gerber').catch(() => null);
    const bom = await eda.pcb_ManufactureData.getBomFile(__args.bomName || 'BOM', 'csv').catch(() => null);
    const cpl = await eda.pcb_ManufactureData.getPickAndPlaceFile(__args.cplName || 'CPL', 'csv').catch(() => null);
    return {
        passed: !!(gerber && gerber.size),
        gerber: await encodeFile(gerber),
        bom: await encodeFile(bom),
        cpl: await encodeFile(cpl),
    };
}

return { passed: false, error: 'Unknown native board verification action.' };
