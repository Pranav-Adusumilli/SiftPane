const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');

const rows = ['Alpha','Bravo','Charlie'].map((name, i)=>({review_version:"rev"+i,workspace_id:"default",event_id:String(i+1).repeat(64),subject:name, sender_name:name+' Person', sender_email:name+'@example.test', body:'Test for '+name, status:'needs_approval', source:'website_form', priority:'high', intent:'client_project', created_at:new Date().toISOString(), decision:{draft_reply:'Hi '+name+', hello',next_action:'Get in touch'}}));
(async ()=>{
 const browser=await chromium.launch({headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1440,height:900}});
 page.setDefaultTimeout(6500);
 let sent=[],errors=[],slow=false, styleMessages=0, otherErrors=0;
 page.on('pageerror',e=>errors.push(e.message));
 page.on('console',m=>{ if (m.text().includes('style-src'))styleMessages++;else if (m.type()==='error'&&!m.text().includes('409'))otherErrors++;});
 await page.route('**/*',async route=>{
  const req=route.request(),u=new URL(req.url()), p=u.pathname;
  if (p==='/app') return route.fulfill({path:'app/ui/index.html',contentType:'text/html',headers:{'Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"}});
  if (['/ui/styles.css','/ui/app.js','/ui/review.js','/ui/favicon.svg'].includes(p))return route.fulfill({path:'app'+p});
  if (p==='/inbox')return route.fulfill({json:{items:rows,total:3}});
  if (p==='/inbox/counts')return route.fulfill({json:{total_events:3,by_status:{needs_approval:3},by_intent:{client_project:3},approval_queue_count:3}});
  if (p==='/connectors')return route.fulfill({json:{items:[],actions_dry_run:true}});
  if (p==='/health')return route.fulfill({json:{status:'ok',actions_dry_run:true}});
  if (p==='/events/stream')return route.fulfill({contentType:'text/event-stream',body:': connected\n\n'});
  if (p.startsWith('/events/')){
   const ev=rows.find(x=>x.event_id===p.split('/')[2]);
   if (req.method()==='POST') {sent.push([ev.subject,req.postDataJSON()]);return route.fulfill({status:409,json:{detail:'offline test'}})}
   if (slow&&ev===rows[1]) await new Promise(r=>setTimeout(r,700));
   return route.fulfill({json:{event:ev,action_options:[{action:'send_email_reply',mode:'simulation',destination:ev.sender_email}],audit_logs:[],action_executions:[]}});
  }
  return route.abort();
 });
 await page.goto('http://siftpane.test/app',{waitUntil:'domcontentloaded'});
 const title=page.locator('.detail-subject');
 await title.waitFor();
 console.log('loaded first subject:',await title.textContent(),'CSP report count',styleMessages);

 await page.locator('#composerTextarea').fill("Alpha edited");
 slow=true;
 await page.locator('.message-row').nth(1).click();
 await page.locator('.message-row').nth(2).click();
 await page.getByRole('heading',{name:'Charlie',exact:true}).waitFor();
 await page.waitForTimeout(850);
 console.log('selected row:',await page.locator('.message-row.selected .row-subject-line').textContent(),'detail:',await title.textContent());
 assert.equal(await title.textContent(),"Charlie");
 await page.locator('.action-preview input').uncheck();
 await page.locator('#detailApproveBtn').click();
 await page.waitForTimeout(150);
 assert.deepEqual(sent,[['Charlie',{review_version:'rev2',draft_reply:'Hi Charlie, hello',actions:[],notes:null}]]);
 await page.locator('.message-row').first().click();
 await page.getByRole('heading',{name:'Alpha',exact:true}).waitFor();
 assert.equal(await page.locator('#composerTextarea').inputValue(),'Alpha edited');
 await page.setViewportSize({width:390,height:844});
 await page.waitForTimeout(300);
 await page.locator('#backToList').click();

 assert.ok((await page.locator('.message-row').first().boundingBox()).y < 350);
 await page.locator('.message-row').first().click();
 await page.locator('#detailApproveBtn').waitFor({state:'visible'});
 await page.locator('#detailApproveBtn').scrollIntoViewIfNeeded();

 assert.equal(await page.locator('body').evaluate(el=>el.scrollWidth),390);
 // Opening a message, rotating and going back must keep the same draft and filters.
 const editor=page.locator('#composerTextarea');
 assert.ok((await editor.boundingBox()).height>=176);
 assert.ok(await editor.evaluate(el=>parseFloat(getComputedStyle(el).fontSize)>=16));
 await page.setViewportSize({width:844,height:390});
 assert.equal(await editor.inputValue(),'Alpha edited');
 assert.ok(await page.locator('#backToList').isVisible());
 await page.locator('#backToList').click();
 assert.ok(await page.locator('#detailPane').isHidden());
 await page.keyboard.press('Control+Enter');
 assert.equal(sent.length,1);
 await page.setViewportSize({width:320,height:568});
 const status=page.locator('#statusFilter');
 assert.equal(await status.locator('option:checked').textContent(),'To review (3)');
 assert.equal((await status.boundingBox()).y,(await page.locator('#intentFilter').boundingBox()).y);
 await status.selectOption('');
 assert.equal(await page.locator('#statusPillBar .active').getAttribute('data-status'),'');
 assert.ok(await page.locator('.main-column').evaluate(el=>el.scrollWidth<=el.clientWidth));
 await page.locator('#openNav').click();
 assert.equal(await page.locator('#openNav').getAttribute('aria-expanded'),'true');
 await page.setViewportSize({width:1280,height:800});
 await page.waitForFunction(()=>!document.querySelector('.main-column').inert);
 assert.ok(await status.isHidden());
 await page.locator('#statusPillBar [data-status="needs_approval"]').click();
 assert.equal(await status.inputValue(),'needs_approval');
 await page.setViewportSize({width:390,height:844});
 assert.deepEqual(errors,[]);
 assert.equal(styleMessages,0);
 assert.equal(otherErrors,0);
 console.log('Phone layout, rotation, navigation and filter checks passed');
 // A revoked authenticated session must not start a reconnect loop.
 let revokedCalls=0;
 await page.route('**/events/stream', route=>{
  if (route.request().headers()['x-api-key']!=='sp_review_revoked') return route.fallback();
  revokedCalls++;
  return route.fulfill({status:401,json:{detail:'Invalid reviewer key'}});
 });
 await page.evaluate(()=>{
  sessionStorage.setItem('siftpane_workspace', JSON.stringify({id:'ws_0123456789abcdef',key:'sp_review_revoked'}));
 });
 await page.setViewportSize({width:1440,height:900});
 await page.reload({waitUntil:'domcontentloaded'});
 await page.getByText(/Workspace access ended/).waitFor();
 assert.equal(await page.textContent('#workspaceIndicatorLabel'),'Default workspace');
 await page.waitForTimeout(2800);
 assert.equal(revokedCalls,1);
 assert.ok(await page.evaluate(()=>!sessionStorage.getItem('siftpane_workspace')));
 assert.deepEqual(errors,[]);
 console.log('revoked reviewer stream requests',revokedCalls);
 } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
