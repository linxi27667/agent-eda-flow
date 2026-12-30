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
                afterLines >= beforeLines &&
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

if (action === 'capture-3d') {
    const waitMs = (ms) => new Promise(resolve => setTimeout(resolve, ms));
    const encodeBlob = async (blob) => {
        if (!blob || !blob.size) return null;
        const bytes = new Uint8Array(await blob.arrayBuffer());
        let binary = '';
        for (let idx = 0; idx < bytes.length; idx += 8192) {
            binary += String.fromCharCode(...bytes.subarray(idx, idx + 8192));
        }
        return { size: blob.size, mime: blob.type || 'image/png', base64: btoa(binary) };
    };
    const requestedViews = Array.isArray(__args.views) && __args.views.length ? __args.views : ['top', 'bottom', 'iso'];
    const canOpen3d = Boolean(eda.dmt_EditorControl && typeof eda.dmt_EditorControl.openPcb3DPreview === 'function');
    const canGetImg = Boolean(eda.dmt_EditorControl && typeof eda.dmt_EditorControl.getCurrentRenderedAreaImage === 'function');
    if (!canOpen3d || !canGetImg) {
        return {
            passed: false,
            status: '3D_UNVERIFIED',
            reason: 'Current EasyEDA Pro runtime lacks openPcb3DPreview or getCurrentRenderedAreaImage API.',
            views: {},
        };
    }
    let origTab = null;
    let origPcbUuid = null;
    let previewTab = null;
    try {
        try {
            const active = await eda.dmt_EditorControl.getSplitScreenTabs?.();
            origTab = active?.[0]?.tabId || null;
        } catch (_e) { origTab = null; }
        try {
            const pcbs = await eda.dmt_Pcb?.getAllPcbsInfo?.();
            origPcbUuid = (Array.isArray(pcbs) && pcbs[0] && pcbs[0].uuid) || null;
        } catch (_e) { origPcbUuid = null; }
        previewTab = await eda.dmt_EditorControl.openPcb3DPreview();
        if (!previewTab) {
            return {
                passed: false,
                status: '3D_UNVERIFIED',
                reason: 'openPcb3DPreview returned undefined (likely headless or locked GUI session).',
                views: {},
            };
        }
        if (typeof eda.dmt_EditorControl.waitForDocumentReady === 'function') {
            try { await eda.dmt_EditorControl.waitForDocumentReady(previewTab); } catch (_e) { /* settle below */ }
        }
        await waitMs(Number(__args.settleMs) || 2500);
        const canCam = Boolean(eda.pcb_3DPreview && typeof eda.pcb_3DPreview.setCamera === 'function');
        const engineInfo = canCam && typeof eda.pcb_3DPreview.getEngineInfo === 'function'
            ? await eda.pcb_3DPreview.getEngineInfo().catch(() => null)
            : null;
        const baseCam = canCam && typeof eda.pcb_3DPreview.getCamera === 'function'
            ? await eda.pcb_3DPreview.getCamera().catch(() => null)
            : null;
        const fallbackCenter = (__args.boardCenterMil && typeof __args.boardCenterMil === 'object')
            ? {
                x: Number(__args.boardCenterMil.x) || 0,
                y: Number(__args.boardCenterMil.y) || 0,
                z: Number(__args.boardCenterMil.z) || -35,
            }
            : { x: 0, y: 0, z: -35 };
        const tgt = (baseCam && baseCam.target && Number.isFinite(Number(baseCam.target.x)))
            ? { x: Number(baseCam.target.x), y: Number(baseCam.target.y), z: Number(baseCam.target.z) }
            : fallbackCenter;
        const baseDist = (baseCam && baseCam.position && Number.isFinite(Number(baseCam.position.x)))
            ? Math.hypot(
                Number(baseCam.position.x) - tgt.x,
                Number(baseCam.position.y) - tgt.y,
                Number(baseCam.position.z) - tgt.z,
            )
            : 0;
        const spanMil = Number(__args.boardSpanMil) || 0;
        const explicitDist = Number(__args.cameraDist);
        const dist = (Number.isFinite(explicitDist) && explicitDist > 0)
            ? explicitDist
            : Math.max(1500, baseDist > 100 ? baseDist * 1.15 : 0, spanMil > 50 ? spanMil * 2.15 : 0);
        const camScale = (Number.isFinite(Number(__args.cameraScale)) && Number(__args.cameraScale) > 0)
            ? Number(__args.cameraScale)
            : 0.25;
        // EasyEDA Pro V4.1.128 3D preview uses mil coordinates with perspective projection (isOrth: false)
        // and argument-less getCurrentRenderedAreaImage() on the active 3D tab.
        const poses = {
            top: { position: { x: tgt.x, y: tgt.y, z: tgt.z + dist }, target: tgt, up: { x: 0, y: 1, z: 0 }, scale: camScale, isOrth: false },
            bottom: { position: { x: tgt.x, y: tgt.y, z: tgt.z - dist }, target: tgt, up: { x: 0, y: 1, z: 0 }, scale: camScale, isOrth: false },
            iso: { position: { x: tgt.x + dist * 0.65, y: tgt.y - dist * 0.65, z: tgt.z + dist * 0.72 }, target: tgt, up: { x: 0, y: 0, z: 1 }, scale: camScale, isOrth: false },
            bottom_iso: { position: { x: tgt.x, y: tgt.y - dist * 0.72, z: tgt.z - dist * 0.72 }, target: tgt, up: { x: 0, y: -0.7071, z: 0.7071 }, scale: camScale, isOrth: false },
        };
        const outViews = {};
        if (!canCam) {
            return {
                passed: false,
                status: '3D_UNVERIFIED',
                reason: 'eda.pcb_3DPreview.setCamera unavailable; cannot deterministically capture top/bottom/iso 3D views.',
                engine: engineInfo,
                views: {},
            };
        }
        for (const vname of requestedViews) {
            const pose = poses[vname];
            if (!pose) continue;
            try {
                await eda.pcb_3DPreview.setCamera(pose);
                await waitMs(Number(__args.poseSettleMs) || 1200);
                const img = await eda.dmt_EditorControl.getCurrentRenderedAreaImage();
                const enc = await encodeBlob(img);
                outViews[vname] = enc || { error: 'empty image blob' };
            } catch (err) {
                outViews[vname] = { error: String((err && err.message) || err) };
            }
        }
        const okViews = Object.entries(outViews).filter(([, v]) => v && v.base64).map(([k]) => k);
        const verified = okViews.includes('top') && okViews.includes('bottom');
        return {
            passed: verified,
            status: verified ? 'VERIFIED' : '3D_UNVERIFIED',
            reason: verified ? null : `Incomplete 3D capture (${okViews.join(',') || 'none'})`,
            engine: engineInfo,
            cameraDistMil: Math.round(dist * 10) / 10,
            cameraTargetMil: tgt,
            views: outViews,
        };
    } catch (err) {
        return {
            passed: false,
            status: '3D_UNVERIFIED',
            reason: String((err && err.message) || err),
            views: {},
        };
    } finally {
        let restored = false;
        if (origTab && typeof eda.dmt_EditorControl.activateDocument === 'function') {
            try {
                await eda.dmt_EditorControl.activateDocument(origTab);
                restored = true;
            } catch (_e) { /* try PCB fallback below */ }
        }
        if (!restored && origPcbUuid && typeof eda.dmt_EditorControl.openDocument === 'function') {
            try { await eda.dmt_EditorControl.openDocument(origPcbUuid); } catch (_e) {}
        }
    }
}

return { passed: false, error: 'Unknown native board verification action.' };
