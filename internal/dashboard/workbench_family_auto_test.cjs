'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('../../.tools/js/node_modules/playwright-core');
test('family pool starts without selected accounts, reuses uncertain request key and imports private billing',async()=>{
 const calls=[],errors=[],web=path.join(__dirname,'web');let started=false,failOnce=true;
 const server=http.createServer(async(req,res)=>{
  const u=new URL(req.url,'http://localhost');
  if(u.pathname.startsWith('/api/')){
   assert.equal(req.headers['x-app-token'],'fixture-token');let raw='';for await(const c of req)raw+=c;const body=raw?JSON.parse(raw):null;calls.push({path:u.pathname,body});let result={};
   if(u.pathname==='/api/workbench/accounts')result={items:[],page:1,size:20,total:0,pages:1};
   else if(u.pathname==='/api/workbench/profile')result={registration:{},resources:{},backup:{retention:2,intervalMinutes:60}};
   else if(u.pathname==='/api/workbench/family-auto'){
    if(body){if(failOnce){failOnce=false;res.writeHead(503,{'Content-Type':'application/json'});res.end(JSON.stringify({ok:false,reason:'fixture_unconfirmed'}));return;}started=true;result={id:'fixture-plan'};}else result={candidates:8,estimatedGroups:1,cards:30};
   }else if(u.pathname==='/api/workbench/billing')result=body?{added:1,duplicates:1}:{total:2,available:1};
   else if(u.pathname==='/api/workbench/batches')result=started?[{id:'fixture-plan',kind:'family',familyPlanner:true,created_at:1,counts:{waiting:1},tasks:[{id:'fixture-task',ordinal:0,state:'waiting',stage:'family-check',reason:'family_candidates_insufficient'}],candidateChecks:[{email:'fixture@example.test',reason:'worker_unavailable'}]}]:[];
   else if(['/api/workbench/families','/api/workbench/gifts'].includes(u.pathname))result=[];
   else if(u.pathname==='/api/workbench/proxies')result={nodes:[],subscriptions:[]};
   else if(u.pathname==='/api/workbench/backups')result={backups:[]};
   res.setHeader('Content-Type','application/json');res.end(JSON.stringify(result));return;
  }
  const file=u.pathname==='/'?'workbench.html':u.pathname.slice(1);if(!['workbench.html','workbench.js','workbench.css'].includes(file)){res.writeHead(404);res.end();return;}
  res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html');res.end(fs.readFileSync(path.join(web,file),'utf8').replace('__APP_TOKEN__','fixture-token'));
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));const origin='http://127.0.0.1:'+server.address().port;const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const page=await browser.newPage();page.on('pageerror',e=>errors.push(e.message));await page.route('**/*',r=>r.request().url().startsWith(origin)?r.continue():r.abort());
  await page.goto(origin+'/#family');await page.locator('#familyPoolSummary').getByText('候选账号 8 个',{exact:false}).waitFor();
  assert.equal(await page.locator('#familyAutoStart').isEnabled(),true);
  await page.locator('#familyAutoStart').click();await page.locator('#notice').waitFor({state:'visible'});
  await page.locator('#familyAutoStart').click();await page.waitForURL('**/#tasks');
  const starts=calls.filter(c=>c.path==='/api/workbench/family-auto'&&c.body);assert.equal(starts.length,2);assert.deepEqual(starts[0].body,starts[1].body);assert.equal(starts[0].body.groups,1);assert.equal(starts[0].body.accounts,undefined);
  await page.getByText('自动组家核实批次',{exact:true}).waitFor();await page.getByText('候选核实结果',{exact:true}).click();await page.getByText('fixture@example.test',{exact:false}).waitFor();
  await page.locator('nav a[href="#family"]').click();await page.locator('#billingImportOpen').click();await page.locator('#billingProfiles').fill('1 Example Way|Example City|OH|43105|5035550100');await page.locator('#billingImport').click();await page.locator('#billingDialog').waitFor({state:'hidden'});assert.equal(await page.locator('#billingProfiles').inputValue(),'');assert.equal(calls.filter(c=>c.path==='/api/workbench/billing'&&c.body).length,1);
  assert.deepEqual(errors,[]);
 }finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
});
