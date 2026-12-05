const normalize=s=>s.split(/\|\r?\n/).filter(x=>x.trim()).slice(1).map(raw=>{const at=raw.indexOf('||');return {head:JSON.parse(raw.slice(0,at)),data:raw.slice(at+2)?JSON.parse(raw.slice(at+2)):null};}).map(r=>({id:r.head.id,type:r.head.type,data:r.data}));
const before=await eda.sys_FileManager.getDocumentSource();
if(JSON.stringify(normalize(before))!==JSON.stringify(normalize(input.sourceBefore)))throw new Error('Source drift refused');
if(await eda.sys_FileManager.setDocumentSource(input.sourceAfter)!==true)throw new Error('setDocumentSource returned false');
const after=await eda.sys_FileManager.getDocumentSource();
return {applied:true,source:after,summary:{changes:input.changes.length,bytes:after.length}};
