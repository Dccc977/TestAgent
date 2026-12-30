/* Uses the workbench's existing authenticated request helper. */
(()=>{
  let plan=null,busy=false,generation=0,overrides={};
  const el=id=>document.getElementById('schedule-'+id);
  const date=ms=>new Date(ms).toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'});
  function invalidate(){generation++;plan=null;el('apply').disabled=true;}
  for(const input of document.querySelectorAll('#project-schedule input:not(#schedule-linked)'))input.addEventListener('input',invalidate);
  for(const id of ['url','iteration','label'])el(id).addEventListener('input',()=>{overrides={};el('rows').replaceChildren();});
  el('preview').onclick=async()=>{
    if(busy)return;
    busy=true;invalidate();el('status').textContent='正在读取完整迭代、估分并排期…';
    const revision=generation;
    try{
      const body={view_url:el('url').value.trim(),iteration_id:Number(el('iteration').value),iteration_label:el('label').value.trim(),
        start:el('start').value,end:el('end').value,review:el('review').value,remove_person:el('person').value.trim(),overrides};
      const data=await request('/v1/project-schedule/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      if(generation!==revision){el('status').textContent='参数已变化，请重新预览。';return;}
      plan=data;el('rows').replaceChildren();
      for(const item of data.rows){
        const row=document.createElement('tr');row.dataset.id=item.id;
        const q=Object.values(item.schedules).find(x=>x.name==='QA测试');
        const cells=[item.id+' '+item.name,item.basis];
        for(const value of cells){const td=document.createElement('td');td.textContent=value;row.append(td);}
        for(const [key,value]of [['writing',item.writing],['qa',item.qa],['ready',item.ready_date||'']]){
          const td=document.createElement('td'),input=document.createElement('input');input.type=key==='ready'?'date':'number';
          if(key!=='ready'){input.min='0';input.step='0.1';}input.value=value;input.dataset[key]='';
          input.addEventListener('input',()=>{
            invalidate();if(key==='ready')input.dataset.manual='true';
            const ready=row.querySelector('[data-ready]');
            overrides[item.id]={writing:Number(row.querySelector('[data-writing]').value),qa:Number(row.querySelector('[data-qa]').value),
              ready_date:(ready.dataset.manual==='true'||overrides[item.id]?.ready_date)?ready.value||null:null};
          });td.append(input);row.append(td);
        }
        const td=document.createElement('td');td.textContent=date(q.start)+'—'+date(q.end);row.append(td);el('rows').append(row);
      }
      el('status').textContent=`${data.rows.length}条，共${data.total}人天；跳过${data.skipped.length}条。`+
        data.warnings.join('；')+(data.rows.some(r=>r.linked_removals.length)?'；移除人员涉及角色联动，会同步影响评审、发版等节点。':'');
      el('apply').disabled=data.rows.some(r=>!r.ready_date);
    }catch(e){el('status').textContent=typeof e.message==='string'?e.message:'读取失败';}
    finally{busy=false;}
  };
  // Estimate/ready-date edits require another preview; the saved plan is immutable.
  el('apply').onclick=async()=>{
    if(busy||!plan)return;
    busy=true;el('apply').disabled=true;el('status').textContent='正在核对来源并保存，勿重复提交…';
    try{
      const data=await request('/v1/project-schedule/'+plan.id+'/apply?accept_linked='+el('linked').checked,{method:'POST'});
      el('status').textContent=data.state==='completed'?'已保存并回读核对全部排期。':'部分完成，先核对飞书，再重新预览。';
    }catch(e){el('status').textContent=e.message;}
    finally{busy=false;plan=null;}
  };
})();
