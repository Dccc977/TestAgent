// Browser-session credentials stay inside the page; never export cookies/tokens.
import fs from 'node:fs/promises';

function buttonRefs(snapshot){
  const result=[],lines=snapshot.split('\n');
  for(let i=0;i<lines.length;i++){
    const hit=lines[i].match(/^(\s*)button[^\n]*\[ref=(\d+)/);if(!hit)continue;
    const label=lines[i].match(/loc=role:button\[name="([^"]+)"\]/)?.[1];
    let text=label;
    for(let j=i+1;!text&&j<lines.length&&lines[j].search(/\S/)>hit[1].length;j++)text=lines[j].match(/text "([^"]+)"/)?.[1];
    if(text)result.push({ref:'@'+hit[2],text});
  }return result;
}

export function normalize(d) {
  return {id:d.work_item_id,name:d.name,description:d.description?.doc_text||'',
    iterations:d.planning_sprint||[],updated:d.updated_at,
    roles:(d.role_owners||[]).map(r=>({role:r.role,owners:r.owners.map(o=>o.username)})),
    nodes:(d.node_schedules||[]).map(n=>({id:n.state_id,name:n.state_name,status:n.status,
      points:n.points,start:n.estimate_start_time,end:n.estimate_end_time,roles:n.roles||[],
      owners:(n.owner_in_charge||[]).map(o=>({key:o.username,name:o.name||o.nickname||''}))}))};
}

export async function run(requestFile,resultFile) {
  const input=JSON.parse(await fs.readFile(requestFile,'utf8'));
  const entry=input.space_id?(await listTaskSpaces()).find(s=>s.id===input.space_id):null;
  if(entry&&entry.ownership!=='agent'){
    await fs.writeFile(resultFile,JSON.stringify({error:'浏览器控制权在用户侧，请返回控制权后重试',space_id:entry.id}),'utf8');return;
  }
  const task=entry?await taskSpace(entry.id):await taskSpace('TestAgent 需求测试排期');
  const page=task.page('p1');
  const save=async result=>fs.writeFile(resultFile,JSON.stringify(result),'utf8');
  try {
    await page.cdp('Page.addScriptToEvaluateOnNewDocument',{source:`(${function(){
      window._scheduleBootResponses=[];
      const open=XMLHttpRequest.prototype.open,send=XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open=function(m,u,...a){this._bootUrl=String(u);return open.call(this,m,u,...a)};
      XMLHttpRequest.prototype.send=function(...a){let u=this._bootUrl;this.addEventListener('load',()=>{
        if(u.includes('/search/'))try{window._scheduleBootResponses.push(JSON.parse(this.responseText))}catch{}
      });return send.apply(this,a)};
    }.toString()})()`});
    await page.goto(input.request.view_url);
    await page.waitForSelector('loc=role:button[name='+JSON.stringify(input.request.iteration_label)+']',{state:'visible',timeout:20000});
    await page.waitForFunction(()=>document.body.innerText.includes('筛选'),undefined,{timeout:20000});
    await page.waitForFunction(()=>performance.getEntriesByType('resource').some(r=>
      /\/goapi\/.+(?:projects\/|project_key=)/.test(r.name)),undefined,{timeout:20000});
    const project=await page.evaluate(()=>{
      for(const r of performance.getEntriesByType('resource')){
        const u=new URL(r.name,location.href);if(u.origin!==location.origin||!u.pathname.startsWith('/goapi/'))continue;
        const key=u.searchParams.get('project_key')||u.pathname.match(/\/projects\/([a-zA-Z0-9_-]+)\//)?.[1];
        if(key&&/^[a-f0-9]{24}$/.test(key))return key;
      }return null;
    });
    if(!project||!/^[a-zA-Z0-9_-]+$/.test(project))throw Error('project_missing');
    await page.evaluate(project=>{
      window._scheduleProject=project;
      window._scheduleApi=async(url,method='GET',body)=>{
        const item=document.cookie.split('; ').find(x=>x.startsWith('meego_csrf_token='));
        if(!item)throw Error('login_missing');
    const res=await fetch(url,{method,signal:AbortSignal.timeout(15000),headers:{'content-type':'application/json',
          'x-meego-csrf-token':decodeURIComponent(item.split('=').slice(1).join('='))},
          body:body?JSON.stringify(body):undefined});
        const data=await res.json();
        if(!res.ok||data.code!==0)throw Error('project_request_failed');
        return data.data;
      };
      window._scheduleResponses=[];
      const open=XMLHttpRequest.prototype.open,send=XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open=function(method,url,...args){this._scheduleUrl=String(url);return open.call(this,method,url,...args)};
      XMLHttpRequest.prototype.send=function(...args){const url=this._scheduleUrl;
        this.addEventListener('load',()=>{if(url.includes('/search/general/preference/updateagg/v2')){
          try{window._scheduleResponses.push(JSON.parse(this.responseText))}catch{}}});return send.apply(this,args)};
    },project);
    const read=async id=>page.evaluate(async id=>window._scheduleApi('/goapi/v2/projects/'+window._scheduleProject+'/work_item/story/'+id+'?'),id);
    if(input.action==='read'){
      const snapshot=await page.snapshot();
      const buttons=buttonRefs(snapshot);
      if(!buttons.some(b=>b.text===input.request.iteration_label))throw Error('iteration_filter_missing');
      // Force an observable scope transition, then remove base filters that can hide requirements.
      const other=buttons.find(v=>/^\d{4}$/.test(v.text)&&v.text!==input.request.iteration_label);
      if(!other)throw Error('iteration_filter_missing');
      await page.click(other.ref);
      const selected=buttonRefs(await page.snapshot()).find(b=>b.text===input.request.iteration_label);
      if(!selected)throw Error('iteration_filter_missing');await page.click(selected.ref);
      const current=await page.snapshot();
      const filter=buttonRefs(current).find(b=>b.text.startsWith('筛选'));
      if(!filter)throw Error('filter_missing');
      await page.click(filter.ref);
      // Base filter clear does not remove the selected iteration quick filter.
      const before=await page.evaluate(()=>window._scheduleResponses.length);
      const filterState=await page.evaluate(label=>{
        const ds=[...document.querySelectorAll('[role="dialog"]')];
        const d=ds.find(x=>x.getBoundingClientRect().height>0&&x.textContent.includes('设置筛选条件'));
        const b=d&&[...d.querySelectorAll('button')].find(x=>x.textContent.trim()==='清空全部条件');
        if(b){b.click();return {cleared:true}}
        const prefix='设置筛选条件显示已终止数据且添加筛选条件'+label+'规划迭代存在选项属于';
        return {cleared:false,noBase:!!d&&d.textContent.replace(/\s/g,'').startsWith(prefix)};
      },input.request.iteration_label);
      const cleared=filterState.cleared;
      if(!cleared&&!filterState.noBase)throw Error('incomplete_iteration');
      await page.evaluate(()=>{const b=[...document.querySelectorAll('button')].find(x=>/^筛选/.test(x.textContent.trim())&&x.getBoundingClientRect().height);if(b)b.click()});
      await page.waitForFunction(before=>window._scheduleResponses.length>before,cleared?before:0,{timeout:15000});
      // Wait until the table matches the new iteration. Never accept a partial viewport as complete.
      await page.waitForFunction(iteration=>{
        const r=window._scheduleResponses.at(-1);return r&&JSON.stringify(r).includes(String(iteration));
      },input.request.iteration_id,{timeout:15000});
      const scope=await page.evaluate(iteration=>{
        const text=JSON.stringify(window._scheduleResponses.at(-1));
        const ids=new Set([...text.matchAll(/"(?:work_item_id|storyID)":(\d+)/g)].map(m=>+m[1]));
        const walk=v=>{if(!v||typeof v!=='object')return;
          if((v.work_item_id||v.storyID)&&v.uiDataMap&&JSON.stringify(v.uiDataMap).includes(String(iteration)))ids.add(+(v.work_item_id||v.storyID));
          for(const value of Object.values(v))if(value&&typeof value==='object')walk(value);
        };
        for(const response of window._scheduleBootResponses||[])walk(response);
        const total=document.body.innerText.match(/总研发需求数\s*(\d+)/);
        return {ids:[...ids],total:total?+total[1]:null};
      },input.request.iteration_id);
      const ids=scope.ids.filter(id=>id!==input.request.iteration_id);
      console.log({schedule_scope_total:scope.total,schedule_candidate_count:ids.length});
      if(scope.total===null||ids.length<scope.total||ids.length>1000)throw Error('incomplete_iteration');
      const stories=[];
      for(let i=0;i<ids.length;i+=4){for(const d of await Promise.all(ids.slice(i,i+4).map(id=>read(id).catch(()=>null)))){
        if(d&&Array.isArray(d.planning_sprint)&&d.planning_sprint.includes(input.request.iteration_id))stories.push(normalize(d));
      }}
      if(stories.length!==scope.total)throw Error('incomplete_iteration');
      await save({stories,complete:true,cleared_base_filters:cleared,space_id:task.spaceId});
    }else if(input.action==='apply'){
      const done=[],results=[];
      const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
      // Whole-plan preflight before the first write; recheck each requirement immediately before its write.
      for(const row of input.rows)if(!same(normalize(await read(row.id)),row.snapshot))throw Error('source_changed');
      for(const row of input.rows){
        try {
          const d=await read(row.id);
          if(!same(normalize(d),row.snapshot))throw Error('source_changed');
          const liveQA=d.node_schedules.find(n=>n.state_name==='QA测试');
          if(!liveQA||liveQA.status===3)throw Error('qa_already_passed');
          const schedules={};
          for(const [key,x]of Object.entries(row.schedules)){
            const n=d.node_schedules.find(n=>n.state_id===key);
            if(!n||!['测试用例编写','测试用例评审','QA测试'].includes(n.state_name))throw Error('node_changed');
            schedules[key]={different_schedule:false,schedules:n.schedules.map(s=>({...s,user_key:s.owner.username})),
              schedule:{actual_work_time:n.actual_work_time,estimate_start_time:x.start,estimate_finish_time:x.end,
                points:x.points,construction_period_type:'work_day'}};
          }
          await page.evaluate(async({id,schedules})=>window._scheduleApi('/goapi/v2/projects/'+window._scheduleProject+'/instance/workflow/'+id+'/nodes/schedule','PUT',
            {node_schedules:schedules,no_need_latest_work_item:true}),{id:row.id,schedules});
          if(row.linked_removals.length){
            const patches=row.linked_removals.map(x=>({op:'remove',path:'/role_owners/'+x.role+'/owners/'+x.person}));
            await page.evaluate(async({id,patches})=>window._scheduleApi('/goapi/v3/projects/'+window._scheduleProject+'/work_item/story/'+id,'PATCH',{field_patch:patches}),{id:row.id,patches});
          }
          if(row.direct_removals.length){
            const n=d.node_schedules.find(n=>n.state_name==='测试用例编写');
            await page.evaluate(async({id,key,owners})=>window._scheduleApi('/goapi/v3/projects/'+window._scheduleProject+'/instance/workflow/'+id+'/nodes/'+key+'/owner','PUT',
              {owner_in_charge:owners,remove_task_owner:false,no_need_latest_work_item:true}),
              {id:row.id,key:n.state_id,owners:n.owner_in_charge.map(o=>o.username).filter(o=>!row.direct_removals.includes(o))});
          }
          const latest=normalize(await read(row.id));
          for(const [key,x]of Object.entries(row.schedules)){
            const n=latest.nodes.find(n=>n.id===key);
            if(n.points!==x.points||n.start!==x.start||n.end!==x.end)throw Error('verification_failed');
          }
          const removed=[...row.direct_removals,...row.linked_removals.map(x=>x.person)];
          if(latest.nodes.find(n=>n.name==='测试用例编写').owners.some(o=>removed.includes(o.key)))throw Error('owner_verification_failed');
          done.push(row.id);results.push({id:row.id,status:'verified'});
        }catch{results.push({id:row.id,status:'failed_or_partially_written'});break;}
      }
      await save({status:done.length===input.rows.length?'completed':'partial',verified:done,results,space_id:task.spaceId});
    }else throw Error('invalid_action');
  }catch(error){
    const safe=new Set(['source_changed','incomplete_iteration','wrong_iteration','iteration_filter_missing','project_missing']);
    await save({space_id:task.spaceId,error:safe.has(error.message)?error.message:'浏览器读取未完成；请检查登录、页面或控制权，写入失败须回读后重新预览'});
    // Errors may leave manual login/control pending; do not claim success or retry writes.
  }
}
