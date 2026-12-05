import { readFile, writeFile, access } from 'node:fs/promises';
import { resolve } from 'node:path';

const args = Object.fromEntries(process.argv.slice(2).reduce((rows, item, index, list) => {
  if (index % 2 === 0) rows.push([item.replace(/^--/, ''), list[index + 1]]);
  return rows;
}, []));
for (const key of ['project', 'doc', 'code', 'out']) if (!args[key]) throw new Error(`Missing --${key}`);
const output = resolve(args.out);
for (const suffix of ['.request.json', '.response.json']) {
  try { await access(output + suffix); throw new Error(`Refusing overwrite: ${output + suffix}`); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
}
const base = args.url || 'http://127.0.0.1:49620';
const health = await (await fetch(base + '/health')).json();
if (health.service !== 'easyeda-bridge' || !health.edaConnected) throw new Error('Official EDA bridge is not connected');
const windows = await (await fetch(base + '/eda-windows')).json();
const windowId = args.window || (windows.count === 1 ? windows.windows[0].windowId : null);
if (!windowId || !windows.windows.some(window => window.windowId === windowId)) throw new Error('An unambiguous connected --window is required');
const input = args.data ? JSON.parse((await readFile(resolve(args.data), 'utf8')).replace(/^\uFEFF/, '')) : {};
const body = await readFile(resolve(args.code), 'utf8');
const code = `const input=${JSON.stringify(input)};const expectedProject=${JSON.stringify(args.project)};const expectedDoc=${JSON.stringify(args.doc)};const project=await eda.dmt_Project.getCurrentProjectInfo();const before=await eda.dmt_SelectControl.getCurrentDocumentInfo();if(project?.uuid!==expectedProject||before?.uuid!==expectedDoc||before?.parentProjectUuid!==expectedProject)throw new Error('Project/document guard refused');const result=await(async()=>{${body}\n})();const after=await eda.dmt_SelectControl.getCurrentDocumentInfo();if(after?.uuid!==expectedDoc||after?.parentProjectUuid!==expectedProject)throw new Error('Document drift after API call');return{projectUuid:project.uuid,documentBefore:before,documentAfter:after,result};`;
const request = { windowId, code };
await writeFile(output + '.request.json', JSON.stringify(request, null, 2), { flag: 'wx' });
const response = await (await fetch(base + '/execute', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(request), signal: AbortSignal.timeout(35000) })).json();
await writeFile(output + '.response.json', JSON.stringify(response, null, 2), { flag: 'wx' });
if (response.success !== true) throw new Error(`Official API failed; inspect ${output}.response.json: ${JSON.stringify(response.error)}`);
console.log(JSON.stringify({ success: true, windowId, document: args.doc, output: output + '.response.json', summary: response.result?.result?.summary ?? null }));
