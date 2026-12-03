'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict'),http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const {chromium}=require('../../.tools/js/node_modules/playwright-core');
test('batch forwarding offers both domains and Outlook and posts selected accounts',async()=>{
 const web=path.join(__dirname,'web'),calls=[];
 const server=http.createServer(async(req,res)=>{
  if(req.url.startsWith('/api/')){
   let raw='';for await(const chunk of req)raw+=chunk;const body=raw?JSON.parse(raw):null;calls.push({url:req.url,body});
   let value=[];
   if(req.url.startsWith('/api/workbench/accounts?'))value={items:[{id:'fixture',email:'fixture@example.test',metadata:{},status:{},activated:true}],page:1,pages:1,total:1,size:20};
   else if(req.url==='/api/workbench/profile')value={registration:{},resources:{},backup:{retention:2,intervalMinutes:60}};
   else if(req.url==='/api/workbench/proxies')value={subscriptions:[],nodes:[],leases:[]};
   else if(req.url==='/api/workbench/forwarding')value=body?{id:'batch-fixture'}:{domain:['first.test','second.test'],outlook:[{address:'owned@outlook.test'}],errors:{}};
   res.setHeader('Content-Type','application/json');res.end(JSON.stringify(value));return;
  }
  const file=path.join(web,req.url==='/'?'workbench.html':path.basename(req.url));if(!fs.existsSync(file)){res.writeHead(404).end();return;}
  res.setHeader('Content-Type',file.endsWith('.js')?'application/javascript':file.endsWith('.css')?'text/css':'text/html');res.end(fs.readFileSync(file,'utf8').replace('{{.Token}}','fixture'));
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
  const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto('http://127.0.0.1:'+server.address().port);await page.getByRole('checkbox',{name:'选择 fixture@example.test',exact:true}).check();
  assert.equal(await page.locator('#autoForward').isChecked(),true);
  await page.locator('#forwardSelected').click();assert.equal(await page.locator('#forwardSource').inputValue(),'auto:');await page.locator('#forwardSource').selectOption('domain:second.test');
  assert.equal(await page.locator('#forwardSource option').count(),4);
  await page.locator('#submitForward').click();await page.waitForFunction(()=>!document.getElementById('forwardDialog').open);
  const sent=calls.find(c=>c.url==='/api/workbench/forwarding'&&c.body);
  assert.deepEqual(sent.body.accounts,['fixture']);assert.equal(sent.body.selector,'second.test');assert.equal(sent.body.provider,'domain');assert.ok(sent.body.requestKey);assert.deepEqual(errors,[]);
 }finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
});
