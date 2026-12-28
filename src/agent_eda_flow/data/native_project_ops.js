// Workspace / project operations executed inside an active EasyEDA Pro session.
// Non-destructive guarantee: callers open a fresh/headless or bare GUI session
// rather than mutating the user's active document window.
const args = typeof __args !== 'undefined' ? __args : ((typeof __CLI__ !== 'undefined' && __CLI__.args) || {});
const action = args.action;

async function waitMs(ms) {
    await new Promise(resolve => setTimeout(resolve, ms));
}

async function waitProjectReady(maxRounds = 40, intervalMs = 500) {
    try {
        if (eda.dmt_Project && typeof eda.dmt_Project.waitForReady === 'function') {
            await eda.dmt_Project.waitForReady();
        }
    } catch (e) { /* continue to polling */ }
    for (let i = 0; i < maxRounds; i += 1) {
        const info = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
        if (info && info.uuid) return info;
        await waitMs(intervalMs);
    }
    return null;
}

function findTeamExact(tree, teamHint) {
    const teams = (tree && tree.teams) || [];
    const wanted = String(teamHint || 'Personal').trim().toLowerCase();
    for (const t of teams) {
        if (String(t.uuid || '').toLowerCase() === wanted || String(t.name || '').trim().toLowerCase() === wanted) {
            return t;
        }
    }
    return null;
}

function findTeam(tree, teamHint) {
    const exact = findTeamExact(tree, teamHint);
    if (exact) return exact;
    const teams = (tree && tree.teams) || [];
    return !teamHint ? (teams[0] || null) : null;
}

function findFolderRecursive(folders, folderHint) {
    if (!folderHint) return null;
    const wanted = String(folderHint).trim().toLowerCase();
    const walk = (nodes) => {
        for (const f of (nodes || [])) {
            if (!f) continue;
            if (String(f.uuid || '').toLowerCase() === wanted || String(f.name || '').trim().toLowerCase() === wanted) {
                return f;
            }
            const sub = walk(f.childrenFolders || []);
            if (sub) return sub;
        }
        return null;
    };
    return walk(folders || []);
}

function summarizeFolders(nodes) {
    const out = [];
    for (const f of (nodes || [])) {
        if (!f) continue;
        out.push({
            uuid: f.uuid,
            name: f.name,
            parentFolderUuid: f.parentFolderUuid || null,
            projectCount: (f.projects || []).length,
            projects: (f.projects || []).map(p => ({ uuid: p.uuid, friendlyName: p.friendlyName, name: p.name })),
            childrenFolders: summarizeFolders(f.childrenFolders || []),
        });
    }
    return out;
}

async function resolveTeamAndFolder(teamHint, folderHint, createFolderIfMissing) {
    let tree = null;
    let team = null;
    for (let round = 0; round < 8; round += 1) {
        tree = await eda.dmt_Workspace.getWorkspaceTree().catch(() => null);
        team = findTeamExact(tree, teamHint);
        if (!team && (!teamHint || String(teamHint).trim().toLowerCase() === 'personal')) {
            const personalTree = await eda.dmt_Workspace.getWorkspaceTree('Personal').catch(() => null);
            const personalMatch = findTeamExact(personalTree, teamHint);
            if (personalMatch) {
                tree = personalTree;
                team = personalMatch;
            }
        }
        if (team) break;
        if (round < 7) await waitMs(800);
    }
    if (!team && !teamHint) {
        team = (tree && tree.teams && tree.teams[0]) || null;
    }
    if (!team) {
        const available = ((tree && tree.teams) || []).map(t => t.name || t.uuid).filter(Boolean).join(', ');
        return { error: `Team '${teamHint || 'Personal'}' not found in workspace tree. Available teams: ${available || '(none)'}` };
    }
    let folder = folderHint ? findFolderRecursive(team.folders || [], folderHint) : null;
    if (folderHint && !folder && createFolderIfMissing) {
        const newFid = await eda.dmt_Folder.createFolder(String(folderHint).trim(), team.uuid);
        await waitMs(1500);
        tree = await eda.dmt_Workspace.getWorkspaceTree();
        team = findTeam(tree, team.uuid);
        folder = findFolderRecursive(team?.folders || [], newFid || folderHint);
    }
    if (folderHint && !folder) {
        return {
            error: `Folder '${folderHint}' not found in team '${team.name}'. Available folders: ${(team.folders || []).map(f => f.name).join(', ')}`,
            teamUuid: team.uuid,
            teamName: team.name,
        };
    }
    return {
        tree,
        teamUuid: team.uuid,
        teamName: team.name,
        folderUuid: folder ? folder.uuid : undefined,
        folderName: folder ? folder.name : null,
    };
}

function treeContainsProject(team, projectUuid, folderUuid) {
    if (!team || !projectUuid) return false;
    if (folderUuid) {
        const f = findFolderRecursive(team.folders || [], folderUuid);
        return !!((f && f.projects || []).some(p => p.uuid === projectUuid));
    }
    if ((team.projects || []).some(p => p.uuid === projectUuid)) return true;
    const walk = (nodes) => {
        for (const f of (nodes || [])) {
            if ((f?.projects || []).some(p => p.uuid === projectUuid)) return true;
            if (walk(f?.childrenFolders || [])) return true;
        }
        return false;
    };
    return walk(team.folders || []);
}

if (action === 'list') {
    const ws = await eda.dmt_Workspace.getCurrentWorkspaceInfo().catch(() => null);
    const tree = await eda.dmt_Workspace.getWorkspaceTree();
    const teams = (tree?.teams || []).map(t => ({
        uuid: t.uuid,
        name: t.name,
        rootProjects: (t.projects || []).map(p => ({ uuid: p.uuid, friendlyName: p.friendlyName, name: p.name })),
        folders: summarizeFolders(t.folders || []),
    }));
    return {
        ok: true,
        workspace: ws ? { uuid: ws.uuid, name: ws.name } : null,
        teams,
    };
}

if (action === 'create') {
    const friendlyName = String(args.friendlyName || '').trim();
    if (!friendlyName) return { ok: false, error: 'friendlyName is required' };
    const ctx = await resolveTeamAndFolder(args.team || 'Personal', args.folder || null, !!args.createFolder);
    if (ctx.error) return { ok: false, ...ctx };

    const safeSlug = args.projectName
        ? String(args.projectName).replace(/[^a-zA-Z0-9-]+/g, '-').replace(/^-+|-+$/g, '')
        : undefined;
    const projectUuid = await eda.dmt_Project.createProject(
        friendlyName,
        safeSlug || undefined,
        ctx.teamUuid,
        ctx.folderUuid,
        args.description || '',
    );
    if (!projectUuid) return { ok: false, error: 'eda.dmt_Project.createProject returned undefined' };
    await waitMs(1500);
    const brief = await eda.dmt_Project.getProjectInfo(projectUuid).catch(() => null);
    const treeAfter = await eda.dmt_Workspace.getWorkspaceTree().catch(() => null);
    const teamAfter = findTeam(treeAfter, ctx.teamUuid);
    const verified = treeContainsProject(teamAfter, projectUuid, ctx.folderUuid);
    return {
        ok: true,
        project_uuid: projectUuid,
        friendly_name: brief?.friendlyName || friendlyName,
        name: brief?.name || safeSlug || null,
        team_uuid: ctx.teamUuid,
        team_name: ctx.teamName,
        folder_uuid: ctx.folderUuid || brief?.folderUuid || null,
        folder_name: ctx.folderName,
        verified_in_workspace_tree: verified,
    };
}

if (action === 'export-epro2') {
    const mountMs = Math.max(20000, Number(args.mountTimeoutMs || 30000));
    const mountRounds = Math.max(40, Math.ceil(mountMs / 500));
    await waitProjectReady(mountRounds, 500);
    if (args.rebuildPours !== false) {
        try {
            let pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
            for (let i = 0; i < mountRounds && (!Array.isArray(pcbs) || pcbs.length === 0); i += 1) {
                await waitMs(500);
                pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
            }
            if (Array.isArray(pcbs) && pcbs.length > 0) {
                await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
                await waitMs(1200);
                const zones = await eda.pcb_PrimitivePour.getAll();
                if (Array.isArray(zones) && zones.length > 0) {
                    await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
                }
                await eda.pcb_Document.save();
                await waitMs(800);
                await waitProjectReady(10, 300);
            }
        } catch (e) { /* best effort on schematic-only projects */ }
    }
    const baseName = String(args.friendlyName || 'project').trim() || 'project';
    let file = null;
    try {
        file = await eda.sys_FileManager.getProjectFile(baseName, undefined, 'epro2');
    } catch (e) {
        file = null;
    }
    if (!file || !file.size) {
        await waitMs(1500);
        await waitProjectReady(10, 300);
        file = await eda.sys_FileManager.getProjectFile(baseName, undefined, 'epro2');
    }
    if (!file || !file.size) {
        return { ok: false, error: 'eda.sys_FileManager.getProjectFile returned empty data' };
    }
    const bytes = new Uint8Array(await file.arrayBuffer());
    let bin = '';
    const CH = 0x8000;
    for (let i = 0; i < bytes.length; i += CH) {
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
    }
    return {
        ok: true,
        name: file.name || `${baseName}.epro2`,
        size: file.size,
        base64: btoa(bin),
    };
}

if (action === 'import-epro2-chunk') {
    const transferId = String(args.transferId || '').trim();
    const index = Number(args.index);
    const total = Number(args.total);
    const chunk = String(args.chunk || '');
    if (!transferId || !Number.isInteger(index) || !Number.isInteger(total) || total < 1) {
        return { ok: false, error: 'transferId, index, total, and chunk are required for import-epro2-chunk' };
    }
    if (!globalThis.__aef_epro2_chunks) globalThis.__aef_epro2_chunks = {};
    if (index === 0 || !Array.isArray(globalThis.__aef_epro2_chunks[transferId])) {
        globalThis.__aef_epro2_chunks[transferId] = new Array(total);
    }
    globalThis.__aef_epro2_chunks[transferId][index] = chunk;
    return { ok: true, transferId, index, total, received: chunk.length };
}

if (action === 'import-epro2') {
    const friendlyName = String(args.friendlyName || '').trim();
    let b64 = String(args.base64 || '');
    const transferId = String(args.transferId || '').trim();
    if (!b64 && transferId && globalThis.__aef_epro2_chunks && Array.isArray(globalThis.__aef_epro2_chunks[transferId])) {
        try {
            b64 = globalThis.__aef_epro2_chunks[transferId].join('');
        } finally {
            delete globalThis.__aef_epro2_chunks[transferId];
        }
    }
    if (!friendlyName || !b64) return { ok: false, error: 'friendlyName and base64 epro2 payload are required' };
    const ctx = await resolveTeamAndFolder(args.team || 'Personal', args.folder || null, !!args.createFolder);
    if (ctx.error) return { ok: false, ...ctx };

    const rawStr = atob(b64);
    const bytes = new Uint8Array(rawStr.length);
    for (let i = 0; i < rawStr.length; i += 1) bytes[i] = rawStr.charCodeAt(i);
    const filename = args.fileName || `${friendlyName}.epro2`;
    const file = new File([bytes], filename, { type: 'application/octet-stream' });

    const saveTo = {
        operation: 'New Project',
        newProjectOwnerTeamUuid: ctx.teamUuid,
        newProjectFriendlyName: friendlyName,
        newProjectDescription: args.description || '',
    };
    if (ctx.folderUuid) saveTo.newProjectOwnerFolderUuid = ctx.folderUuid;

    const imported = await eda.sys_FileManager.importProjectByProjectFile(
        file,
        'JLCEDA Pro',
        {
            importOption: 'ImportDocument',
            associateFootprint: true,
            associate3DModel: true,
        },
        saveTo,
    );
    if (!imported || !imported.uuid) {
        return { ok: false, error: 'eda.sys_FileManager.importProjectByProjectFile returned empty result' };
    }
    let verified = false;
    for (let round = 0; round < 4; round += 1) {
        await waitMs(1200);
        const treeAfter = await eda.dmt_Workspace.getWorkspaceTree().catch(() => null);
        const teamAfter = findTeam(treeAfter, ctx.teamUuid);
        verified = treeContainsProject(teamAfter, imported.uuid, ctx.folderUuid);
        if (verified) break;
    }
    return {
        ok: true,
        project_uuid: imported.uuid,
        friendly_name: imported.friendlyName || friendlyName,
        team_uuid: imported.teamUuid || ctx.teamUuid,
        team_name: ctx.teamName,
        folder_uuid: imported.folderUuid || ctx.folderUuid || null,
        folder_name: ctx.folderName,
        verified_in_workspace_tree: verified,
    };
}

if (action === 'focus-doc') {
    if (args.projectUuid) {
        const targetUuid = String(args.projectUuid);
        const cur = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
        let openedProj = !!(cur && cur.uuid === targetUuid);
        if (!openedProj) {
            for (let r = 0; r < 6; r += 1) {
                const wsInfo = await eda.dmt_Workspace.getCurrentWorkspaceInfo().catch(() => null);
                if (wsInfo && wsInfo.uuid) break;
                if (r < 5) await waitMs(750);
            }
            try {
                openedProj = !!(await eda.dmt_Project.openProject(targetUuid));
            } catch (e) {
                openedProj = false;
            }
            if (!openedProj) {
                await waitMs(1500);
                try {
                    openedProj = !!(await eda.dmt_Project.openProject(targetUuid));
                } catch (e) {
                    openedProj = false;
                }
            }
            await waitMs(1200);
        }
        await waitProjectReady(40, 500);
        const after = await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
        if (!openedProj && (!after || after.uuid !== targetUuid)) {
            return {
                ok: false,
                error: 'eda.dmt_Project.openProject returned false (session may be in offline workspace mode)',
                doc_opened: null,
            };
        }
    } else {
        await waitProjectReady(40, 500);
    }
    const want = String(args.doc || 'pcb').toLowerCase();
    let opened = null;
    if (want === 'pcb') {
        const pcbs = await eda.dmt_Pcb.getAllPcbsInfo().catch(() => []);
        if (Array.isArray(pcbs) && pcbs.length > 0) {
            await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
            await eda.dmt_EditorControl.waitForDocumentReady().catch(() => null);
            opened = { type: 'pcb', name: pcbs[0].name, uuid: pcbs[0].uuid };
        }
    } else if (want === 'sch') {
        const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo().catch(() => []);
        if (Array.isArray(pages) && pages.length > 0) {
            await eda.dmt_EditorControl.openDocument(pages[0].uuid);
            await eda.dmt_EditorControl.waitForDocumentReady().catch(() => null);
            opened = { type: 'sch', name: pages[0].name, uuid: pages[0].uuid };
        }
    }
    return { ok: true, doc_opened: opened };
}

return { ok: false, error: `Unknown native project ops action: ${action}` };
