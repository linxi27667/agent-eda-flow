const components=await eda.sch_PrimitiveComponent.getAll(undefined,false);
const parts=[];
for(const c of components){
  const row={id:c.getState_PrimitiveId(),type:c.getState_ComponentType(),ref:c.getState_Designator(),uniqueId:c.getState_UniqueId(),name:c.getState_Name(),net:c.getState_Net(),x:c.getState_X(),y:c.getState_Y(),rotation:c.getState_Rotation(),properties:c.getState_OtherProperty()};
  if(String(row.type)==='part'){
    row.pins=(await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(row.id)).map(p=>({id:p.getState_PrimitiveId(),number:p.getState_PinNumber(),name:p.getState_PinName(),x:p.getState_X(),y:p.getState_Y(),rotation:p.getState_Rotation(),nc:p.getState_NoConnected()}));
  }
  parts.push(row);
}
const wires=(await eda.sch_PrimitiveWire.getAll()).map(w=>({id:w.getState_PrimitiveId(),line:w.getState_Line(),net:w.getState_Net()}));
const attributes=(await eda.sch_PrimitiveAttribute.getAll()).map(a=>({id:a.getState_PrimitiveId(),parentId:a.getState_ParentPrimitiveId(),key:a.getState_Key(),value:a.getState_Value(),x:a.getState_X(),y:a.getState_Y(),rotation:a.getState_Rotation(),valueVisible:a.getState_ValueVisible()}));
return {components:parts,wires,attributes,summary:{components:parts.length,wires:wires.length,attributes:attributes.length}};
