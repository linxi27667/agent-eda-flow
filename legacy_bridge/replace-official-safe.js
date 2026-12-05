const rows=[];
const pinsOf=async id=>(await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id)).map(p=>({number:p.getState_PinNumber(),x:p.getState_X(),y:p.getState_Y()}));
const match=(a,b)=>a.length===b.length&&a.every(p=>b.some(q=>q.number===p.number&&Math.abs(q.x-p.x)<0.001&&Math.abs(q.y-p.y)<0.001));
for(const item of input.rows){
 const all=await eda.sch_PrimitiveComponent.getAll(undefined,false);
 const matches=all.filter(c=>c.getState_Designator()===item.ref);
 if(matches.length!==1)throw Error('Expected one '+item.ref);
 const old=matches[0],oldId=old.getState_PrimitiveId();
 if(old.getState_SupplierId()===item.lcsc&&!item.force){rows.push({ref:item.ref,status:'already-correct',id:oldId});continue;}
 const device=await eda.lib_Device.get(item.device,item.library);
 if(device?.uuid!==item.device||device.property?.supplierId!==item.lcsc)throw Error('Target library identity mismatch');
 const before=await pinsOf(oldId);
 let c=await eda.sch_PrimitiveComponent.create({libraryUuid:item.library,uuid:item.device},old.getState_X(),old.getState_Y(),undefined,old.getState_Rotation(),old.getState_Mirror(),old.getState_AddIntoBom(),old.getState_AddIntoPcb());
 if(!c)throw Error('Candidate create failed');
 const id=c.getState_PrimitiveId();
 let actual=await pinsOf(id);
 if(!match(before,actual)){
  for(const rotation of [0,90,180,270]){
   await eda.sch_PrimitiveComponent.modify(id,{rotation,x:old.getState_X(),y:old.getState_Y()});
   actual=await pinsOf(id);if(match(before,actual))break;
  }
 }
 if(!match(before,actual)){
  await eda.sch_PrimitiveComponent.delete(id);
  rows.push({ref:item.ref,status:'geometry-rejected-original-preserved',before,candidate:actual});
  continue;
 }
 const props={designator:item.ref,uniqueId:old.getState_UniqueId(),supplier:'LCSC',supplierId:item.lcsc};
 const updated=await eda.sch_PrimitiveComponent.modify(id,props);
 if(!updated||updated.getState_Designator()!==item.ref||updated.getState_UniqueId()!==old.getState_UniqueId()){
  await eda.sch_PrimitiveComponent.delete(id);throw Error('Candidate properties not restored');
 }
 await eda.sch_PrimitiveComponent.delete(oldId);
 const fresh=await eda.sch_PrimitiveComponent.get(id);
 if(!fresh||!match(before,await pinsOf(id)))throw Error('Final replacement readback failed');
 rows.push({ref:item.ref,status:'replaced',oldId,id,lcsc:fresh.getState_SupplierId(),mpn:fresh.getState_ManufacturerId(),footprint:fresh.getState_Footprint(),pins:actual});
}
return {rows,summary:{replaced:rows.filter(r=>r.status==='replaced').length,rejected:rows.filter(r=>r.status.startsWith('geometry')).length}};
