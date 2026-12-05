const rows=[];
for(const item of input.rows){
 const matches=(await eda.sch_PrimitiveComponent.getAll(undefined,false)).filter(c=>c.getState_Designator()===item.ref);
 if(matches.length!==1)throw Error('Expected one '+item.ref);
 const c=matches[0],device=await eda.lib_Device.get(item.device,item.library);
 if(device?.uuid!==item.device||device.property?.supplierId!==item.lcsc)throw Error('Target mismatch');
 const footprint=c.getState_Footprint();
 if(footprint?.name!=='C0603')throw Error('Existing footprint must already be C0603');
 const before=(await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(c.getState_PrimitiveId())).map(p=>({number:p.getState_PinNumber(),x:p.getState_X(),y:p.getState_Y()}));
 const p=device.property;
 const excluded=new Set(['Symbol','Footprint','Name','Designator','Unique ID','Manufacturer','Manufacturer Part','Supplier','Supplier Part','Add into BOM','Convert to PCB','Device','Component Type']);
 const otherProperty=Object.fromEntries(Object.entries({...c.getState_OtherProperty(),...p.otherProperty}).filter(([key])=>!excluded.has(key)));
 const updated=await eda.sch_PrimitiveComponent.modify(c.getState_PrimitiveId(),{name:'={Value}',manufacturer:p.manufacturer,manufacturerId:p.manufacturerId,supplier:'LCSC',supplierId:item.lcsc,otherProperty});
 if(updated?.getState_SupplierId()!==item.lcsc||updated.getState_ManufacturerId()!==p.manufacturerId)throw Error('Metadata readback failed');
 const after=(await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(c.getState_PrimitiveId())).map(p=>({number:p.getState_PinNumber(),x:p.getState_X(),y:p.getState_Y()}));
 if(JSON.stringify(before)!==JSON.stringify(after))throw Error('Unexpected geometry drift');
 rows.push({ref:item.ref,id:c.getState_PrimitiveId(),lcsc:item.lcsc,mpn:p.manufacturerId,footprint,mode:'official-standardization-keep-symbol-and-footprint',pins:after});
}
return {rows,summary:{updated:rows.length}};
