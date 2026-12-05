const attributes = await eda.sch_PrimitiveAttribute.getAll();
const rows = attributes.map(a => ({id:a.getState_PrimitiveId(),parentId:a.getState_ParentPrimitiveId(),key:a.getState_Key(),value:a.getState_Value(),x:a.getState_X(),y:a.getState_Y(),rotation:a.getState_Rotation(),valueVisible:a.getState_ValueVisible()}));
return {attributes:rows,summary:{attributes:rows.length}};
