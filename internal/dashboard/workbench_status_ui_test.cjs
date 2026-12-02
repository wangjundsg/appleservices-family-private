const {test}=require('node:test'),assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('../../.tools/js/node_modules/playwright-core');

test('account filters, durable family role and terminal counts agree',async()=>{
 const calls=[],web=path.join(__dirname,'web');
 const server=http.createServer((req,res)=>{
  if(req.url.startsWith('/api/')){
   calls.push(req.url);res.setHeader('Content-Type','application/json');
   const data=req.url.startsWith('/api/workbench/accounts?')?{items:[],total:0,page:1,pages:1,size:20}:req.url==='/api/workbench/profile'?{registration:{},resources:{},backup:{retention:2,intervalMinutes:60}}:req.url==='/api/workbench/proxies'?{subscriptions:[],nodes:[],leases:[]}:[];
   res.end(JSON.stringify(data));return;
  }
  const name=req.url==='/'?'workbench.html':req.url.split('/').pop();
	if(!fs.existsSync(path.join(web,name))){res.writeHead(404);res.end();return;}
  res.setHeader('Content-Type',name.endsWith('.js')?'application/javascript':name.endsWith('.css')?'text/css':'text/html');
  res.end(fs.readFileSync(path.join(web,name),'utf8').replace('{{.Token}}','fixture-token'));
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const page=await browser.newPage();await page.goto('http://127.0.0.1:'+server.address().port);await page.waitForSelector('#filterAccountState');
  await Promise.all([page.waitForResponse(r=>r.url().includes('accountState=disabled')),page.selectOption('#filterAccountState','disabled')]);
  assert.ok(calls.some(url=>url.includes('accountState=disabled')));
  await page.evaluate(()=>{
   accounts=[{id:'fixture',email:'fixture@example.test',activated:true,metadata:{familyRole:'organizer',accountState:'disabled'}}];renderAccounts();
   batches=[{id:'fixture-batch',kind:'family',created_at:1,counts:{needs_review:99},tasks:[{id:'a',ordinal:0,state:'needs_review',reason:'gift_redemption_requires_readback'},{id:'b',ordinal:1,state:'needs_review',recovering:true,reason:'automatic_family_recovery'},{id:'c',ordinal:2,state:'succeeded'}]}];
   renderBatches();
  });
  assert.match(await page.locator('#accountRows').innerText(),/停用/);assert.match(await page.locator('#accountRows').innerText(),/母号/);
  await page.evaluate(()=>navigate());
  const batch=page.locator('#taskBatches .batch');
  assert.match(await batch.locator('.counts').innerText(),/失败\s*1/);assert.match(await batch.locator('.counts').innerText(),/运行中\s*1/);
  assert.doesNotMatch(await batch.innerText(),/待核实|99/);
  assert.equal(await batch.getByRole('button',{name:'重试',exact:true}).count(),0);
 }finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
});
